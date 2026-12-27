"""Disposable, never-visited warm browser pool owned by the browser event loop."""
import asyncio
import contextlib
import logging
import os
import time

import lifecycle
import utils
from nodriver.cdp import page, target


_closing = set()
_recycling = set()
_preparing = set()

# How long a request waits for an already-running standby launch.
STANDBY_WAIT_SECONDS = 1.0
# Let short pages finish before a second renderer competes for CPU.
# Release wakes preparation immediately, even on sub-100 ms requests.
PREPARE_DELAY_SECONDS = 0.75


def _parse_int_env(name, default=0, minimum=0):
    """Parse a non-negative integer env var, warning and falling back on invalid."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logging.warning('Invalid %s=%r; using %s', name, raw, default)
        return default
    if value < minimum:
        logging.warning('Invalid %s=%r (must be >= %s); using %s', name, raw, minimum, default)
        return default
    return value


def _global_proxy():
    """Return configured global proxy dict from env, or None if unset."""
    url = (os.environ.get('PROXY_URL') or '').strip()
    if not url:
        return None
    proxy = {'url': url}
    username = os.environ.get('PROXY_USERNAME')
    password = os.environ.get('PROXY_PASSWORD')
    if username and password:
        proxy['username'] = username
        proxy['password'] = password
    return proxy


def _proxy_identity(proxy):
    """Normalize a proxy dict/None into a comparable tuple."""
    if not proxy:
        return None
    if isinstance(proxy, dict):
        return (
            (proxy.get('url') or '').strip(),
            proxy.get('username') or '',
            proxy.get('password') or '',
        )
    return (str(proxy).strip(), '', '')


def _proxies_match(req_proxy, global_proxy):
    return _proxy_identity(req_proxy) == _proxy_identity(global_proxy)


def enabled() -> bool:
    """Return whether warm browser pooling is enabled by configuration."""
    if os.environ.get('WARM_BROWSER', 'true').lower() == 'false':
        return False
    return target_size() > 0


def target_size() -> int:
    """Return configured warm pool size, bounded by MAX_CONCURRENT_SOLVES."""
    if os.environ.get('WARM_BROWSER', 'true').lower() == 'false':
        return 0
    size = _parse_int_env('WARM_POOL_SIZE', default=1, minimum=0)
    max_concurrent = _parse_int_env('MAX_CONCURRENT_SOLVES', default=0, minimum=0)
    if max_concurrent > 0 and size > max_concurrent:
        return max_concurrent
    return size


def _recycle_uses_limit() -> int:
    return _parse_int_env('WARM_POOL_RECYCLE_USES', default=0, minimum=0)


def _recycle_seconds_limit() -> int:
    return _parse_int_env('WARM_POOL_RECYCLE_SECONDS', default=0, minimum=0)


def _idle_timeout_limit() -> int:
    return _parse_int_env('WARM_POOL_IDLE_TIMEOUT', default=0, minimum=0)


def _discard(browser):
    """Close a standby browser in the background.

    A cancelled request must not interrupt the cleanup half way: the close
    runs as its own task, so a second cancellation cannot leak Chrome.
    """
    task = asyncio.ensure_future(utils.close_browser(browser))
    _closing.add(task)
    task.add_done_callback(_closing.discard)


async def _open_context(browser):
    """Create and own the entire context, even if attaching the page fails."""
    ctx = await browser.send(target.create_browser_context(dispose_on_detach=True))
    try:
        # A fresh context has no window for a new tab. Keep its new window
        # in the background until checkout. Match by target ID, never order.
        tid = await browser.send(target.create_target(
            'about:blank', browser_context_id=ctx, new_window=True, background=True))
        await browser.update_targets()
        tab = next((t for t in browser.targets if t.target.target_id == tid), None)
        if tab is None or tab.target.browser_context_id != ctx:
            raise RuntimeError('Standby target unavailable or in the wrong context')
        tab._standby_context = ctx
        return tab
    except (Exception, asyncio.CancelledError):
        await browser.send(target.dispose_browser_context(ctx))
        raise


async def _dispose(browser, tab):
    if tab is None:
        return
    ctx = vars(tab).get('_standby_context')
    if ctx is None:
        await tab.close()
    else:
        # Closing the main tab alone can leave storage, workers and popups.
        try:
            await asyncio.wait_for(browser.send(target.dispose_browser_context(ctx)), timeout=3)
        finally:
            # Nodriver connects each attached tab to the browser endpoint.
            # Target disposal does not terminate that socket or its listener.
            socket = vars(tab).get('socket')
            if socket is not None and socket is not getattr(browser, 'socket', None):
                await asyncio.wait_for(tab.aclose(), timeout=2)


class Standby:
    def __init__(self):
        self.browser = None
        self.ready = None
        self.prepared = None
        self.prepare_task = None
        self.prepare_now = None
        self.busy = False
        self.worker = None
        self.refill = None
        self.ready_event = None
        self.launching = False
        self.handoff = {}
        self.uses = 0
        self.created_at = None
        self.last_used_at = None

    def _reset_recycle_stats(self):
        now = time.monotonic()
        self.uses = 0
        self.created_at = now
        self.last_used_at = now

    def _should_recycle_on_release(self) -> bool:
        max_uses = _recycle_uses_limit()
        if max_uses > 0 and self.uses >= max_uses:
            return True
        max_age = _recycle_seconds_limit()
        if max_age > 0 and self.created_at is not None and (time.monotonic() - self.created_at) >= max_age:
            return True
        return False

    def _is_idle_expired(self) -> bool:
        idle_limit = _idle_timeout_limit()
        if idle_limit <= 0 or self.last_used_at is None:
            return False
        return (time.monotonic() - self.last_used_at) >= idle_limit

    async def _launch_browser(self):
        proxy = _global_proxy()
        if proxy is not None:
            return await asyncio.wait_for(utils.get_browser(proxy), timeout=30)
        return await asyncio.wait_for(utils.get_browser(), timeout=30)

    async def _launch_browser_direct(self):
        proxy = _global_proxy()
        if proxy is not None:
            return await utils.get_browser(proxy)
        return await utils.get_browser()

    async def start(self):
        if self.worker is None:
            self.refill = asyncio.Event()
            self.refill.set()
            self.worker = asyncio.create_task(self._fill())

    async def _new_context_tab(self):
        return await _open_context(self.browser)

    async def _fill(self):
        while True:
            await self.refill.wait()
            self.refill.clear()
            self.launching = True
            self.ready_event = asyncio.Event()
            try:
                if self.browser is None or self.browser.stopped:
                    browser, _ = await self._launch_browser()
                    self.browser = browser
                    self._reset_recycle_stats()
                tab = await self._new_context_tab()
                self.ready = (self.browser, tab)
                logging.debug('Standby browser ready')
            except Exception as exc:
                logging.warning('Standby launch failed (%s)', type(exc).__name__)
                browser = self.browser
                self.browser = None
                self.ready = None
                self.prepared = None
                self.busy = False
                self.launching = False
                self.created_at = None
                self.last_used_at = None
                self.uses = 0
                self.ready_event.set()
                if browser is not None:
                    _discard(browser)
                await asyncio.sleep(10)
                self.refill.set()
            else:
                self.launching = False
                self.ready_event.set()

    async def stop(self):
        if self.worker is None:
            return
        worker, self.worker = self.worker, None
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        if self.prepare_task is not None:
            self.prepare_task.cancel()
            await asyncio.gather(self.prepare_task, return_exceptions=True)
            self.prepare_task = None
        ready = self.ready
        self.ready = None
        prepared = self.prepared
        self.prepared = None
        browser = self.browser
        self.browser = None
        self.busy = False
        self.uses = 0
        self.created_at = None
        self.last_used_at = None
        self.handoff.clear()
        for tab in (prepared, ready[1] if ready is not None else None):
            if tab is not None:
                with contextlib.suppress(Exception):
                    await _dispose(browser, tab)
        if browser is not None:
            await utils.close_browser(browser)

    def _take_ready(self):
        # There is no await between reading and clearing the slot. No request
        # can borrow the same browser, and no used browser ever returns here.
        if self.busy:
            return None
        pair, self.ready = self.ready, None
        return pair

    def _drop_pool_handoff(self, browser):
        if self.prepare_task is not None:
            self.prepare_task.cancel()
            self.prepare_task = None
        self.handoff.pop(id(browser), None)
        if self.browser is browser:
            self.browser = None
        self.ready = None
        prepared = self.prepared
        self.prepared = None
        self.busy = False
        if prepared is not None:
            task = asyncio.ensure_future(_dispose(browser, prepared))
            _closing.add(task)
            task.add_done_callback(_closing.discard)
        if self.refill is not None:
            self.refill.set()
            if self.ready_event is not None:
                self.ready_event.set()

    async def _prepare(self, browser, wake=None):
        try:
            if wake is not None and PREPARE_DELAY_SECONDS > 0:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wake.wait(), PREPARE_DELAY_SECONDS)
            if self.browser is not browser or browser.stopped or self.worker is None or not self.busy:
                return
            tab = await self._new_context_tab()
            if self.browser is not browser or self.worker is None or not self.busy or self.prepared is not None:
                with contextlib.suppress(Exception):
                    await _dispose(browser, tab)
                return
            self.prepared = tab
        except Exception:
            # A failed prepare must not leak a context or kill the browser;
            # release() will fall back to recycle/refill.
            return

    def _start_prepare(self, browser):
        self.prepare_now = asyncio.Event()
        task = asyncio.ensure_future(self._prepare(browser, self.prepare_now))
        self.prepare_task = task
        _preparing.add(task)
        task.add_done_callback(_preparing.discard)

    async def take(self):
        pair = self._take_ready()
        if pair is None and (self.launching or self.busy) and self.ready_event is not None:
            # A standby launch/recycle is already in flight: wait for it briefly
            # instead of starting a second Chrome in parallel.
            event = self.ready_event
            try:
                await asyncio.wait_for(event.wait(), STANDBY_WAIT_SECONDS)
            except asyncio.TimeoutError:
                pass
            pair = self._take_ready()
        if pair is None:
            lifecycle.mark('browser_start')
            return await self._launch_browser_direct()
        browser, tab = pair
        if self._is_idle_expired():
            logging.debug('Discarding idle-expired standby browser')
            self.handoff[id(browser)] = {'tab': tab}
            self._drop_pool_handoff(browser)
            await utils.close_browser(browser)
            lifecycle.mark('browser_start')
            return await self._launch_browser_direct()
        self.handoff[id(browser)] = {'tab': tab}
        self.busy = True
        self.uses += 1
        self.last_used_at = time.monotonic()
        if self.ready_event is not None:
            self.ready_event.clear()
        lifecycle.mark('standby_check')
        try:
            # The first evaluation also attaches to the renderer. Avoid
            # launching a competing renderer until this one is responsive.
            if not browser.stopped and await asyncio.wait_for(tab.evaluate('1'), timeout=2) == 1:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(tab.send(page.bring_to_front()), timeout=0.5)
                if logging.getLogger().isEnabledFor(logging.DEBUG):
                    # A diagnostic failure must not discard a healthy browser.
                    with contextlib.suppress(Exception):
                        visibility = await asyncio.wait_for(
                            tab.evaluate('document.visibilityState'), timeout=0.1)
                        logging.debug('Standby tab visibility=%s', visibility)
                self._start_prepare(browser)
                return pair
        except asyncio.CancelledError:
            self._drop_pool_handoff(browser)
            _discard(browser)
            raise
        except Exception:
            pass
        logging.debug('Discarding unavailable standby browser')
        self._drop_pool_handoff(browser)
        await utils.close_browser(browser)
        lifecycle.mark('browser_start')
        return await self._launch_browser_direct()

    async def _recycle(self, browser, tab, poisoned=False):
        try:
            with contextlib.suppress(Exception):
                if tab is not None:
                    await _dispose(browser, tab)
            if poisoned:
                self.busy = False
                if self.browser is browser:
                    self.browser = None
                    self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                if self.ready_event is not None:
                    self.ready_event.set()
                return
            if self.browser is not browser or browser.stopped or self.worker is None:
                return
            fresh = await self._new_context_tab()
            if self.browser is not browser or self.worker is None:
                with contextlib.suppress(Exception):
                    await _dispose(browser, fresh)
                return
            self.ready = (browser, fresh)
            self.busy = False
            logging.debug('Standby browser ready')
            if self.ready_event is not None:
                self.ready_event.set()
        except Exception as exc:
            logging.warning('Standby recycle failed (%s)', type(exc).__name__)
            if self.browser is browser:
                self.browser = None
                self.ready = None
                self.busy = False
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                    if self.ready_event is not None:
                        self.ready_event.set()

    async def _finish_release(self, browser, tab, poisoned=False):
        prepared = None
        task, self.prepare_task = self.prepare_task, None
        try:
            retire = poisoned or self._should_recycle_on_release()
            if task is not None and retire:
                task.cancel()
            elif task is not None and self.prepare_now is not None:
                self.prepare_now.set()
            await _dispose(browser, tab)
            # Preparation can finish during disposal. Join it before deciding
            # whether another replacement is needed.
            if task is not None and not task.done():
                if retire:
                    await asyncio.gather(task, return_exceptions=True)
                else:
                    await asyncio.wait_for(task, timeout=5)
            prepared, self.prepared = self.prepared, None
            if retire:
                if not poisoned:
                    logging.debug('Recycling standby browser after reaching limit (uses=%d)', self.uses)
                if prepared is not None:
                    with contextlib.suppress(Exception):
                        await _dispose(browser, prepared)
                    prepared = None
                self.busy = False
                self.uses = 0
                self.created_at = None
                self.last_used_at = None
                if self.browser is browser:
                    self.browser = None
                    self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                if self.ready_event is not None:
                    self.ready_event.set()
                return
            if self.browser is browser and not browser.stopped and prepared is not None:
                self.ready = (browser, prepared)
                self.busy = False
                logging.debug('Standby browser ready')
                if self.ready_event is not None:
                    self.ready_event.set()
                return
            # Prepared missing/failed or browser lost: fall back.
            if prepared is not None:
                with contextlib.suppress(Exception):
                    await _dispose(browser, prepared)
                prepared = None
            if self.browser is browser and not browser.stopped and self.worker is not None:
                await self._recycle(browser, None)
            elif self.browser is browser:
                self.busy = False
                self.browser = None
                self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                    if self.ready_event is not None:
                        self.ready_event.set()
        except Exception as exc:
            logging.warning('Standby recycle failed (%s)', type(exc).__name__)
            if task is not None and not task.done():
                task.cancel()
            self.prepared = None
            self.busy = False
            if prepared is not None:
                with contextlib.suppress(Exception):
                    await _dispose(browser, prepared)
                prepared = None
            if poisoned:
                if self.browser is browser:
                    self.browser = None
                    self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                if self.ready_event is not None:
                    self.ready_event.set()
                return
            if self.browser is browser:
                self.browser = None
                self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                    if self.ready_event is not None:
                        self.ready_event.set()

    async def release(self, browser, tab, poisoned=False):
        info = self.handoff.pop(id(browser), None)
        if info is None:
            return False
        task = asyncio.ensure_future(self._finish_release(browser, tab, poisoned=poisoned))
        _recycling.add(task)
        task.add_done_callback(_recycling.discard)
        return True


class WarmPool:
    """Manages N Standby slots, keeping slot 0 aliased as `_standby`."""

    def __init__(self, primary: Standby):
        self._slots = [primary]

    def _resize_to(self, size: int):
        target = max(1, int(size))
        while len(self._slots) < target:
            self._slots.append(Standby())
        if len(self._slots) > target:
            self._slots = self._slots[:target]

    def slots(self):
        return list(self._slots)

    def any_running(self) -> bool:
        return any(slot.worker is not None for slot in self._slots)

    def ready_count(self) -> int:
        return sum(1 for slot in self._slots if slot.ready is not None and not slot.busy)

    async def start(self):
        desired = target_size()
        if desired <= 0:
            return
        self._resize_to(desired)
        await asyncio.gather(*(slot.start() for slot in self._slots))

    async def stop(self):
        slots = list(self._slots)
        await asyncio.gather(*(slot.stop() for slot in slots))
        self._slots = [self._slots[0]]

    async def take(self):
        # First pass: take any immediately ready, non-busy slot.
        for slot in self._slots:
            if slot.worker is not None and slot.ready is not None and not slot.busy:
                return await slot.take()
        # Second pass: delegate to first running slot (handles wait-for-inflight/fallback).
        for slot in self._slots:
            if slot.worker is not None:
                return await slot.take()
        lifecycle.mark('browser_start')
        proxy = _global_proxy()
        if proxy is not None:
            return await utils.get_browser(proxy)
        return await utils.get_browser()

    async def release(self, browser, tab, poisoned=False):
        for slot in self._slots:
            if await slot.release(browser, tab, poisoned=poisoned):
                return True
        return False


_standby = Standby()
_warm_pool = WarmPool(_standby)


def ready_count() -> int:
    """Return the number of warm standby browsers currently ready."""
    if _warm_pool._slots and _warm_pool._slots[0] is not _standby:
        return sum(1 for slot in (_standby, *_warm_pool._slots[1:]) if slot.ready is not None and not slot.busy)
    return _warm_pool.ready_count()


def acquire(proxy):
    if not _proxies_match(proxy, _global_proxy()):
        return utils.get_browser(proxy)
    if _standby.worker is None and not _warm_pool.any_running():
        return utils.get_browser(proxy)
    if len(_warm_pool._slots) <= 1:
        return _standby.take()
    return _warm_pool.take()


def release(browser, tab, poisoned=False):
    if len(_warm_pool._slots) <= 1:
        return _standby.release(browser, tab, poisoned=poisoned)
    return _warm_pool.release(browser, tab, poisoned=poisoned)


@contextlib.contextmanager
def running():
    if not enabled():
        yield
        return
    if _warm_pool._slots[0] is not _standby:
        _warm_pool._slots[0] = _standby
    desired = target_size()
    if desired <= 1:
        utils.run_async(_standby.start())
        try:
            yield
        finally:
            utils.run_async(_standby.stop())
    else:
        utils.run_async(_warm_pool.start())
        try:
            yield
        finally:
            utils.run_async(_warm_pool.stop())
