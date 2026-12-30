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
RELEASE_TIMEOUT_SECONDS = 15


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


async def _open_context(browser, background=True):
    """Create and own the entire context, even if attaching the page fails."""
    ctx = await browser.send(target.create_browser_context(dispose_on_detach=True))
    try:
        # A fresh context has no window for a new tab. Keep prepared windows
        # in the background during active solves; idle fills can foreground.
        # Only size/focus the foreground standby window: giving a background
        # window an explicit 1920x1080 geometry under Xvfb makes it overlap the
        # active solve window and steals real X11 clicks from xdotool.
        target_kwargs = {'browser_context_id': ctx, 'new_window': True,
                         'background': background}
        if not background:
            target_kwargs.update(left=0, top=0, width=1920, height=1080)
        tid = await browser.send(target.create_target('about:blank', **target_kwargs))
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
        self.successor = None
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

    async def _new_context_tab(self, background=True):
        return await _open_context(self.browser, background=background)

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
                tab = await self._new_context_tab(background=False)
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
        if self.successor is not None:
            self.successor.cancel()
            await asyncio.gather(self.successor, return_exceptions=True)
            self.successor = None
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

    def _retire_browser(self, browser, reset_stats=False, force_discard=False, wake_ready=True):
        """Clear slot ownership, discard browser if owned/forced, and wake refill."""
        owned = self.browser is browser
        self.busy = False
        if reset_stats:
            self.uses = 0
            self.created_at = None
            self.last_used_at = None
        if owned:
            self.browser = None
            self.ready = None
        if owned or force_discard:
            _discard(browser)
        if (owned or force_discard) and self.refill is not None and self.worker is not None:
            self.refill.set()
        if wake_ready and self.ready_event is not None:
            self.ready_event.set()

    def _drop_pool_handoff(self, browser):
        if self.prepare_task is not None:
            self.prepare_task.cancel()
            self.prepare_task = None
        if self.successor is not None:
            self.successor.cancel()
            self.successor = None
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

    def _start_successor(self, owner):
        lead = _parse_int_env('WARM_POOL_PREWARM_USES')
        if not lead or self.worker is None or self.ready_event is None:
            return
        limit = _recycle_uses_limit()
        if 0 < lead < limit and self.uses == limit - lead:
            if self.successor is None or self.successor.done():
                self.successor = asyncio.create_task(self._prepare_successor(owner))

    async def _prepare_successor(self, owner):
        """Replace an idle slot early. The normal recycle limit remains a fallback."""
        candidate = None
        try:
            async with asyncio.timeout(15):
                candidate, _ = await self._launch_browser()
                tab = await _open_context(candidate)
                while self.browser is owner and self.busy:
                    if self.ready_event.is_set():
                        return  # inconsistent slot state, leave recovery to the worker
                    await self.ready_event.wait()
                # No awaits between verifying ownership and swapping the ready pair.
                if (self.worker is None or self.browser is not owner or not self.ready
                        or self.ready[0] is not owner or candidate.stopped):
                    return
                old_browser, old_tab = self.ready
                self.ready = candidate, tab
                self.browser = candidate
                candidate = None
                self._reset_recycle_stats()
                if self.ready_event is not None:
                    self.ready_event.set()
                try:
                    with contextlib.suppress(Exception):
                        await _dispose(old_browser, old_tab)
                finally:
                    _discard(old_browser)
                logging.debug('Standby replacement ready')
        except Exception as exc:
            logging.warning('Standby replacement failed (%s)', type(exc).__name__)
        finally:
            if candidate is not None:
                _discard(candidate)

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
                self._start_successor(browser)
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
                self._retire_browser(browser, force_discard=True)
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
            self._retire_browser(browser)

    async def _finish_release(self, browser, tab, poisoned=False):
        # A cancelled driver operation bypasses except Exception. Never leave
        # the slot busy forever, or publish a tab from an incomplete teardown.
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT_SECONDS):
                await self._release_context(browser, tab, poisoned)
        except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
            if self.browser is browser:
                logging.warning('Standby release interrupted (%s), retiring browser',
                                type(exc).__name__)
                self._drop_pool_handoff(browser)
                _discard(browser)
            else:
                # The browser was replaced while its release was in flight;
                # still dispose the tab/context or it leaks with the old owner.
                async def _dispose_orphan():
                    with contextlib.suppress(Exception):
                        await _dispose(browser, tab)
                cleanup = asyncio.ensure_future(_dispose_orphan())
                _closing.add(cleanup)
                cleanup.add_done_callback(_closing.discard)
            if isinstance(exc, asyncio.CancelledError):
                raise

    async def _release_context(self, browser, tab, poisoned):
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
                self._retire_browser(browser, reset_stats=True, force_discard=True)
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
                self._retire_browser(browser)
        except Exception as exc:
            logging.warning('Standby recycle failed (%s)', type(exc).__name__)
            if task is not None and not task.done():
                task.cancel()
            self.prepared = None
            if prepared is not None:
                with contextlib.suppress(Exception):
                    await _dispose(browser, prepared)
                prepared = None
            self._retire_browser(browser, force_discard=poisoned,
                                 wake_ready=poisoned or (self.browser is browser))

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
