"""One disposable, never-visited browser, owned by the browser event loop."""
import asyncio
import collections
import contextlib
import logging
import os
import time

import lifecycle
import utils
from cdp_shim import page


_closing = set()
_recycling = set()
_preparing = set()

# How long a request waits for an already-running standby launch or release.
STANDBY_WAIT_SECONDS = 2.0
# Health-check timeout on a warm tab before declaring the browser dead.
STANDBY_CHECK_TIMEOUT = 2.0
CAMOUCAT_PURGE_INTERVAL = 10
# Opening a page creates a full Firefox window. Give an active rotating
# request time to finish before launching a competing window.
# _finish_release() wakes the event immediately once the response is sent.
PREPARE_DELAY_SECONDS = float(os.environ.get('WARM_PREPARE_DELAY_SECONDS') or '0.15')
ROTATION_PREPARE_DELAY_SECONDS = float(os.environ.get('WARM_PREPARE_DELAY_SECONDS') or '0.75')


def _pool_recycle_value(name, cast):
    # Mirrors sessions._session_max_memory_mb(): a non-numeric value never
    # aborts startup, it warns and disables that limit. 0 disables it.
    raw = os.environ.get(name)
    if raw is None or raw == '':
        return 0
    try:
        return max(0, cast(raw))
    except ValueError:
        logging.warning('Invalid %s=%r; warm-pool recycling disabled', name, raw)
        return 0


def _pool_recycle_uses():
    """Max pool handouts per browser process; 0 (default) never recycles."""
    return _pool_recycle_value('WARM_POOL_RECYCLE_USES', int)


def _pool_recycle_seconds():
    """Max browser-process age (seconds) before recycling; 0 = off."""
    return _pool_recycle_value('WARM_POOL_RECYCLE_SECONDS', float)


def _pool_idle_timeout():
    """Max seconds a ready standby may sit idle before recycling; 0 = off."""
    return _pool_recycle_value('WARM_POOL_IDLE_TIMEOUT', float)


def _pool_size():
    """Number of warm standby browser slots (default 1, clamped 1..8)."""
    raw = os.environ.get('WARM_POOL_SIZE')
    if raw is None or raw == '':
        return 1
    try:
        value = int(raw)
    except ValueError:
        logging.warning('Invalid WARM_POOL_SIZE=%r; using default 1', raw)
        return 1
    return max(1, min(8, value))


def _discard(browser):
    """Close a standby browser in the background.

    A cancelled request must not interrupt the cleanup half way: the close
    runs as its own task, so a second cancellation cannot leak Chrome.
    """
    task = asyncio.ensure_future(utils.close_browser(browser))
    _closing.add(task)
    task.add_done_callback(_closing.discard)


def _close_tab_bg(tab):
    """Close a finished tab/context in the background so next request starts immediately."""
    if tab is None:
        return

    async def _run():
        with contextlib.suppress(Exception):
            await tab.close()

    task = asyncio.ensure_future(_run())
    _closing.add(task)
    task.add_done_callback(_closing.discard)


class Standby:
    def __init__(self, proxy=None):
        self.proxy = proxy
        self.browser = None
        self.ready = None
        self.prepared = None
        self._prepare_task = None
        self._prepare_now = None
        self.busy = False
        self.worker = None
        self.refill = None
        self.ready_event = None
        self.launching = False
        self.handoff = {}
        self.browser_created_at = None
        self._rotate = False
        self.browser_uses = 0
        self.ready_since = None
        self._stats_browser = None

    def _track_browser(self, browser):
        if self._stats_browser is not browser:
            self._stats_browser = browser
            self.browser_created_at = time.monotonic()
            self.browser_uses = 0
            self.ready_since = None

    def _record_ready(self, browser):
        self._track_browser(browser)
        self.ready_since = time.monotonic()

    def _should_recycle(self, browser, idle=False):
        uses = _pool_recycle_uses()
        seconds = _pool_recycle_seconds()
        timeout = _pool_idle_timeout() if idle else 0
        if not (uses or seconds or timeout) or self.browser is not browser:
            return False
        self._track_browser(browser)
        if uses and self.browser_uses >= uses:
            return True
        now = time.monotonic()
        if seconds and self.browser_created_at is not None \
                and now - self.browser_created_at >= seconds:
            return True
        if timeout:
            # A ready entry with no idle stamp was just observed; start its
            # idle clock now instead of retiring an entry of unknown age.
            if self.ready_since is None:
                self.ready_since = now
            elif now - self.ready_since >= timeout:
                return True
        return False

    def seed(self, browser, tab):
        """Adopt an already-launched browser/tab as the initial ready standby."""
        self.browser = browser
        self.ready = (browser, tab)
        self._record_ready(browser)
        self.busy = False
        self.launching = False

    async def _launch_browser(self, *, refill=False):
        # Direct fallback requests are not window leases. The group may
        # already have two owners while a failed slot is being retired.
        if self._rotate and utils.share_rotation_driver() and (
                refill or os.getenv('WARM_POOL_SHARE_BROWSER', 'false').lower() != 'true'):
            return await utils.get_browser(self.proxy, shared_driver=True)
        if self.proxy is not None:
            return await utils.get_browser(self.proxy)
        return await utils.get_browser()

    async def start(self):
        if self.worker is None:
            self.refill = asyncio.Event()
            if self.ready_event is None:
                self.ready_event = asyncio.Event()
            if self.ready is None:
                self.refill.set()
            else:
                self.ready_event.set()
            self.worker = asyncio.create_task(self._fill())

    async def _new_context_tab(self):
        return await self.browser.create_context(url='about:blank')

    async def _fill(self):
        while True:
            await self.refill.wait()
            self.refill.clear()
            self.launching = True
            if self.ready_event is None:
                self.ready_event = asyncio.Event()
            else:
                self.ready_event.clear()
            try:
                tab = None
                if self.browser is None or self.browser.stopped:
                    browser, tab = await asyncio.wait_for(self._launch_browser(refill=True), timeout=30)
                    self.browser = browser
                if tab is None:
                    tab = await self._new_context_tab()
                self.ready = (self.browser, tab)
                self._record_ready(self.browser)
                logging.debug('Standby browser ready')
            except Exception as exc:
                logging.warning('Standby launch failed (%s)', type(exc).__name__)
                browser = self.browser
                self.browser = None
                self.ready = None
                self.prepared = None
                self.busy = False
                self.launching = False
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
        ready = self.ready
        self.ready = None
        prepared = self.prepared
        self.prepared = None
        prep_task, self._prepare_task = self._prepare_task, None
        if prep_task is not None and not prep_task.done():
            prep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await prep_task
        browser = self.browser
        self.browser = None
        self.busy = False
        self.handoff.clear()
        self._stats_browser = None
        self.browser_created_at = None
        self.browser_uses = 0
        self.ready_since = None
        for tab in (prepared, ready[1] if ready is not None else None):
            if tab is not None:
                with contextlib.suppress(Exception):
                    await tab.close()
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
        self.handoff.pop(id(browser), None)
        if self.browser is browser:
            self.browser = None
        self.ready = None
        prepared = self.prepared
        self.prepared = None
        prep_task, self._prepare_task = self._prepare_task, None
        if prep_task is not None and not prep_task.done():
            prep_task.cancel()
        self._prepare_now = None
        self.busy = False
        if prepared is not None:
            task = asyncio.ensure_future(prepared.close())
            _closing.add(task)
            task.add_done_callback(_closing.discard)
        if self.refill is not None:
            self.refill.set()
            if self.ready_event is not None:
                self.ready_event.set()

    async def _prepare(self, browser, active_tab=None):
        try:
            delay = max(0.0, ROTATION_PREPARE_DELAY_SECONDS if self._rotate else PREPARE_DELAY_SECONDS)
            # A new tab becomes selected in the same window. Never change
            # the active request's focus, even after a long navigation.
            if getattr(browser, 'reuse_window', False) is True and self._prepare_now is not None:
                await self._prepare_now.wait()
            elif delay > 0 and self._prepare_now is not None:
                try:
                    await asyncio.wait_for(self._prepare_now.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            if self.browser is not browser or browser.stopped or self.worker is None or not self.busy:
                return
            tab = await self._new_context_tab()
            if active_tab is not None and self.browser is browser and not browser.stopped:
                # Opening the next context/window can take foreground from the
                # active request's window; restore focus so page scripts (e.g.
                # async fingerprint work) do not stall while the request runs.
                with contextlib.suppress(Exception):
                    await active_tab.send(page.bring_to_front())
            if self.browser is not browser or self.worker is None or not self.busy or self.prepared is not None:
                with contextlib.suppress(Exception):
                    await tab.close()
                return
            self.prepared = tab
        except Exception:
            # A failed prepare must not leak a context or kill the browser;
            # release() will fall back to recycle/refill.
            return
        finally:
            if self._prepare_task is asyncio.current_task():
                self._prepare_task = None

    def _start_prepare(self, browser, active_tab=None):
        if active_tab is None:
            active_tab = getattr(self, '_active_tab', None)
        self._prepare_now = asyncio.Event()
        task = asyncio.ensure_future(self._prepare(browser, active_tab))
        self._prepare_task = task
        _preparing.add(task)
        task.add_done_callback(_preparing.discard)

    async def take(self):
        if self.ready is not None and not self.busy \
                and self._should_recycle(self.ready[0], idle=True):
            logging.debug('Recycling expired standby browser')
            browser = self.ready[0]
            self._drop_pool_handoff(browser)
            _discard(browser)
            lifecycle.mark('browser_start')
            return await self._launch_browser()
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
            return await self._launch_browser()
        browser, tab = pair
        lifecycle.record_preparation(tab)
        self.handoff[id(browser)] = {'tab': tab}
        self.busy = True
        self._track_browser(browser)
        self.browser_uses += 1
        if self._rotate:
            logging.debug('Rotation checkout slot=%d lease=%d', getattr(self, '_slot_index', 0), self.browser_uses)
        self.ready_since = None
        if self.ready_event is not None:
            self.ready_event.clear()
        lifecycle.mark('standby_check')
        try:
            # Check responsiveness BEFORE starting _prepare(): calling
            # browser.new_context() concurrently contends with Firefox's parent
            # process and inflates standby_check from ~12 ms to 250-1400+ ms.
            if not browser.stopped and await asyncio.wait_for(tab.evaluate('1'), timeout=STANDBY_CHECK_TIMEOUT) == 1:
                with contextlib.suppress(Exception):
                    await tab.send(page.bring_to_front())
                if logging.getLogger().isEnabledFor(logging.DEBUG):
                    with contextlib.suppress(Exception):
                        vis = await asyncio.wait_for(tab.evaluate('document.visibilityState'), timeout=0.5)
                        logging.debug('Standby tab visibility=%s', vis)
                # Independent browsers close before refill on purge boundaries.
                # A shared parent needs both native windows to stay alive.
                if (not self._rotate or self.browser_uses % CAMOUCAT_PURGE_INTERVAL
                        or getattr(browser, '_shared_slot', None) in (0, 1)):
                    self._active_tab = tab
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
        _discard(browser)
        lifecycle.mark('browser_start')
        return await self._launch_browser()

    async def borrow_for_session(self):
        """Detach an immediately ready, healthy browser for permanent session use.

        Returns None without waiting when no warm browser is idle and ready.
        Triggers a background refill so subsequent requests keep a warm slot.
        """
        if self.worker is None or self.busy or self.ready is None:
            return None
        if self._should_recycle(self.ready[0], idle=True):
            browser = self.ready[0]
            self._drop_pool_handoff(browser)
            _discard(browser)
            return None
        pair = self._take_ready()
        if pair is None:
            return None
        browser, tab = pair
        self.busy = True
        if self.ready_event is not None:
            self.ready_event.clear()
        lifecycle.mark('standby_check')
        try:
            if not browser.stopped and await asyncio.wait_for(
                tab.evaluate('1'), timeout=STANDBY_CHECK_TIMEOUT
            ) == 1:
                self._drop_pool_handoff(browser)
                self._stats_browser = None
                self.browser_created_at = None
                self.browser_uses = 0
                self.ready_since = None
                return pair
        except asyncio.CancelledError:
            self._drop_pool_handoff(browser)
            _discard(browser)
            raise
        except Exception:
            pass
        logging.debug('Discarding unavailable standby browser')
        self._drop_pool_handoff(browser)
        _discard(browser)
        return None

    async def _recycle(self, browser, tab, poisoned=False):
        try:
            with contextlib.suppress(Exception):
                if tab is not None:
                    await tab.close()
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
                if self.browser is browser and browser.stopped:
                    self.browser = None
                    self.ready = None
                    self.busy = False
                    _discard(browser)
                    if self.refill is not None and self.worker is not None:
                        self.refill.set()
                    if self.ready_event is not None:
                        self.ready_event.set()
                return
            fresh = await self._new_context_tab()
            if self.browser is not browser or self.worker is None:
                with contextlib.suppress(Exception):
                    await fresh.close()
                return
            self.ready = (browser, fresh)
            self._record_ready(browser)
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
        if not poisoned and self._should_recycle(browser):
            poisoned = True
        prep_task, self._prepare_task = self._prepare_task, None
        prep_now, self._prepare_now = self._prepare_now, None
        if not poisoned and prep_now is not None:
            prep_now.set()
        if not poisoned and self.prepared is None and prep_task is not None and not prep_task.done():
            # A rotating slot opens a full new Firefox window. Start closing
            # the old window before publishing the next one so its close
            # does not compete with the next checkout's health check.
            # Reuse needs the previous window until the new tab is attached.
            reuse = getattr(browser, 'reuse_window', False) is True
            if self._rotate and not reuse and self.browser_uses % CAMOUCAT_PURGE_INTERVAL:
                _close_tab_bg(tab)
                tab = None
            # Wait briefly for the in-flight context prepare instead of
            # discarding it and creating a duplicate context.
            try:
                await asyncio.wait_for(asyncio.shield(prep_task), timeout=STANDBY_WAIT_SECONDS)
            except (asyncio.TimeoutError, Exception):
                # Never leave an orphaned prepare task running against a later request's slot.
                if not prep_task.done():
                    prep_task.cancel()
        elif poisoned and prep_task is not None and not prep_task.done():
            prep_task.cancel()
        prepared = self.prepared
        self.prepared = None
        try:
            if poisoned:
                with contextlib.suppress(Exception):
                    await tab.close()
                if prepared is not None:
                    with contextlib.suppress(Exception):
                        await prepared.close()
                    prepared = None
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
            if getattr(browser, 'reuse_window', False) is True and tab is not None:
                # Retire the entire context before publishing or refilling,
                # including at the tenth close and after failed preparation.
                await asyncio.wait_for(tab.close(), timeout=STANDBY_WAIT_SECONDS)
                tab = None
                if self.worker is None and prepared is not None:
                    await prepared.close()
                    return
            if self.browser is browser and not browser.stopped and prepared is not None:
                self.ready = (browser, prepared)
                self._record_ready(browser)
                self.busy = False
                logging.debug('Standby browser ready')
                if self.ready_event is not None:
                    self.ready_event.set()
                _close_tab_bg(tab)
                return
            if tab is not None:
                with contextlib.suppress(Exception):
                    await tab.close()
            # Prepared missing/failed or browser lost: fall back.
            if prepared is not None:
                with contextlib.suppress(Exception):
                    await prepared.close()
                prepared = None
            if self.browser is browser and not browser.stopped and self.worker is not None:
                self.launching = True
                try:
                    await self._recycle(browser, None)
                finally:
                    self.launching = False
                    self.busy = False
            elif self.browser is browser:
                self.busy = False
                self.browser = None
                self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                    if self.ready_event is not None:
                        self.ready_event.set()
            else:
                self.busy = False
        except Exception as exc:
            logging.warning('Standby recycle failed (%s)', type(exc).__name__)
            self.busy = False
            if prepared is not None:
                with contextlib.suppress(Exception):
                    await prepared.close()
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

    def status(self):
        return {
            'enabled': self.worker is not None,
            'size': 1,
            'ready': 1 if self.ready is not None and not self.busy else 0,
            'busy': 1 if self.busy else 0,
            'launching': 1 if self.launching else 0,
        }


class StandbyPool:
    """N independent Standby browser slots for concurrent warm handoffs."""

    def __init__(self, size, proxy=None):
        self.proxy = proxy
        self.slots = [Standby(proxy=proxy) for _ in range(max(1, int(size)))]
        self._cursor = 0
        self._rotate = len(self.slots) > 1 and os.getenv("WARM_POOL_ROTATE", "false").lower() == "true"
        for index, slot in enumerate(self.slots):
            slot._rotate = self._rotate
            slot._slot_index = index

    @property
    def worker(self):
        return next((s.worker for s in self.slots if s.worker is not None), None)

    async def start(self):
        for slot in self.slots:
            await slot.start()

    async def stop(self):
        await asyncio.gather(*(slot.stop() for slot in self.slots), return_exceptions=True)

    def _rotation_cursor(self, idx):
        # Camoucat 159 TargetRegistry schedules process-wide memory cleanup
        # on every tenth page close. Count before checkout. Extra pages
        # can shift that boundary, so this is only a scheduling hint.
        if self._rotate and (self.slots[idx].browser_uses + 1) % CAMOUCAT_PURGE_INTERVAL:
            return idx
        return (idx + 1) % len(self.slots)

    async def take(self):
        n = len(self.slots)
        preferred = self.slots[self._cursor]
        # If a purge refill wins the race with a regular release, switching
        # can strand a ninth lease and put both slots into cleanup together.
        # Keep the refilled window in reserve for the scheduled rotation.
        remaining = STANDBY_WAIT_SECONDS
        reserve = (getattr(preferred.browser, 'reuse_window', False) is True
                   and any(s is not preferred and s.busy and not s.handoff and s.browser_uses
                           and s.browser_uses % CAMOUCAT_PURGE_INTERVAL == 0 for s in self.slots))
        if (self._rotate and preferred.busy and not preferred.handoff
                and preferred.ready_event is not None and preferred.browser_uses % CAMOUCAT_PURGE_INTERVAL
                and (reserve or any(s.ready is not None and not s.busy for s in self.slots))):
            started = time.monotonic()
            lifecycle.mark('preferred_wait')
            try:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(preferred.ready_event.wait(), timeout=min(0.6, remaining))
            finally:
                remaining = max(0.0, remaining - (time.monotonic() - started))
                lifecycle.mark('browser_start')
        # Fast path: grab the first immediately ready, non-expired slot.
        for offset in range(n):
            idx = (self._cursor + offset) % n
            slot = self.slots[idx]
            if slot.ready is not None and not slot.busy:
                if slot._should_recycle(slot.ready[0], idle=True):
                    browser = slot.ready[0]
                    slot._drop_pool_handoff(browser)
                    _discard(browser)
                    continue
                self._cursor = self._rotation_cursor(idx)
                return await slot.take()
        # All slots are launching or busy: wait for the FIRST slot to become ready
        # instead of blocking behind one potentially slower slot.
        waiters = [
            asyncio.ensure_future(slot.ready_event.wait())
            for slot in self.slots
            if (slot.launching or slot.busy) and slot.ready_event is not None
        ]
        if waiters:
            lifecycle.mark('pool_wait')
            try:
                done, pending = await asyncio.wait(
                    waiters, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
            except asyncio.CancelledError:
                for task in waiters:
                    task.cancel()
                raise
            finally:
                lifecycle.mark('browser_start')
            for offset in range(n):
                idx = (self._cursor + offset) % n
                slot = self.slots[idx]
                if slot.ready is not None and not slot.busy:
                    self._cursor = self._rotation_cursor(idx)
                    return await slot.take()
        # Pool-level wait timed out (or no waiters): launch directly instead of
        # double-waiting another STANDBY_WAIT_SECONDS inside slot.take().
        lifecycle.mark('browser_start')
        return await (utils.get_browser(self.proxy) if self.proxy is not None else utils.get_browser())

    async def release(self, browser, tab, poisoned=False):
        for slot in self.slots:
            if await slot.release(browser, tab, poisoned=poisoned):
                return True
        return False

    async def borrow_for_session(self):
        n = len(self.slots)
        for offset in range(n):
            idx = (self._cursor + offset) % n
            slot = self.slots[idx]
            if slot.ready is not None and not slot.busy:
                pair = await slot.borrow_for_session()
                if pair is not None:
                    self._cursor = (idx + 1) % n
                    return pair
        return None

    def status(self):
        stats = [slot.status() for slot in self.slots]
        return {
            'enabled': any(s['enabled'] for s in stats),
            'size': len(stats),
            'ready': sum(s['ready'] for s in stats),
            'busy': sum(s['busy'] for s in stats),
            'launching': sum(s['launching'] for s in stats),
        }


_standby = Standby()
_pool = None
_global_proxy = None
_pending_seed = None
_MAX_PROXY_STANDBYS = 4
_proxy_standbys = collections.OrderedDict()  # proxy key -> Standby, LRU order


def _env_global_proxy():
    url = os.environ.get('PROXY_URL')
    if not url:
        return None
    proxy = {'url': url}
    username = os.environ.get('PROXY_USERNAME')
    password = os.environ.get('PROXY_PASSWORD')
    if username is not None or password is not None:
        proxy['username'] = username
        proxy['password'] = password
    return proxy


def _proxy_matches(a, b):
    if not a and not b:
        return True
    if not a or not b:
        return False
    return (a.get('url') == b.get('url')
            and a.get('username') == b.get('username')
            and a.get('password') == b.get('password'))


def seed(browser, tab, proxy=None):
    """Stash a pre-launched browser/tab to skip a duplicate boot on startup."""
    global _pending_seed
    if _pending_seed is not None:
        prev_browser, _, _ = _pending_seed
        _pending_seed = None
        if prev_browser is not None:
            utils.run_async(utils.close_browser(prev_browser))
    _pending_seed = (browser, tab, proxy)


def _active_pool():
    return _pool if _pool is not None else _standby


def _proxy_key(proxy):
    if not proxy:
        return None
    return (proxy.get('url'), proxy.get('username'), proxy.get('password'))


async def _acquire_proxy_standby(proxy):
    """Reuse (or create) a warm standby launched with this exact proxy.

    Runs on the browser loop (via run_async in the caller), so dict and
    standby mutations here cannot race take()/release() of other requests.
    The first request for a proxy pays the same fresh launch as before; it
    is seeded into a proxy-keyed standby so the next request reuses it.
    """
    key = _proxy_key(proxy)
    standby = _proxy_standbys.get(key)
    if standby is not None:
        _proxy_standbys.move_to_end(key)
        if standby.worker is None:
            await standby.start()
        return await standby.take()
    if len(_proxy_standbys) >= _MAX_PROXY_STANDBYS:
        evict_key = next(
            (k for k, slot in _proxy_standbys.items() if not slot.busy), None)
        if evict_key is None:
            return await utils.get_browser(proxy)
        evicted = _proxy_standbys.pop(evict_key)
        await evicted.stop()
    standby = Standby(proxy=dict(proxy) if isinstance(proxy, dict) else proxy)
    _proxy_standbys[key] = standby
    browser, tab = await utils.get_browser(proxy)
    standby.seed(browser, tab)
    await standby.start()
    return await standby.take()


async def _stop_proxy_standbys():
    standbys = list(_proxy_standbys.values())
    _proxy_standbys.clear()
    if standbys:
        await asyncio.gather(
            *(slot.stop() for slot in standbys), return_exceptions=True)


def acquire(proxy):
    pool = _active_pool()
    if pool.worker is None:
        return utils.get_browser(proxy)
    if _proxy_matches(proxy, _global_proxy):
        return pool.take()
    return _acquire_proxy_standby(proxy)


def has_ready_for_session(proxy) -> bool:
    """Cheap sync peek: True when an idle ready standby matches ``proxy``."""
    pool = _active_pool()
    if pool.worker is not None and _proxy_matches(proxy, _global_proxy):
        if isinstance(pool, StandbyPool) and pool._rotate and utils.share_rotation_driver():
            return False
        slots = pool.slots if isinstance(pool, StandbyPool) else (pool,)
        return any(s.worker is not None and not s.busy and s.ready is not None for s in slots)
    standby = _proxy_standbys.get(_proxy_key(proxy))
    return bool(standby is not None and standby.worker is not None
                and not standby.busy and standby.ready is not None)


async def acquire_for_session(proxy):
    """Borrow an idle ready standby browser for a new persistent session, else None."""
    pool = _active_pool()
    if pool.worker is not None and _proxy_matches(proxy, _global_proxy):
        # Named sessions account for their own driver process subtree.
        if isinstance(pool, StandbyPool) and pool._rotate and utils.share_rotation_driver():
            return None
        return await pool.borrow_for_session()
    standby = _proxy_standbys.get(_proxy_key(proxy))
    if standby is not None and standby.worker is not None:
        return await standby.borrow_for_session()
    return None


async def release(browser, tab, poisoned=False):
    if await _active_pool().release(browser, tab, poisoned=poisoned):
        return True
    for standby in list(_proxy_standbys.values()):
        if await standby.release(browser, tab, poisoned=poisoned):
            return True
    return False


def status():
    return _active_pool().status()


@contextlib.contextmanager
def running():
    global _pool, _global_proxy, _pending_seed
    if os.environ.get('WARM_BROWSER', 'true').lower() == 'false':
        if _pending_seed is not None:
            browser, _, _ = _pending_seed
            _pending_seed = None
            utils.run_async(utils.close_browser(browser))
        yield
        return
    _global_proxy = _env_global_proxy()
    size = _pool_size()
    if size > 1:
        pool = StandbyPool(size, proxy=_global_proxy)
        _pool = pool
    else:
        _standby.proxy = _global_proxy
        pool = _standby
        _pool = None
    if _pending_seed is not None:
        browser, tab, seed_proxy = _pending_seed
        _pending_seed = None
        if _proxy_matches(seed_proxy, _global_proxy):
            target = pool.slots[0] if isinstance(pool, StandbyPool) else pool
            target.seed(browser, tab)
        else:
            utils.run_async(utils.close_browser(browser))
    try:
        utils.run_async(pool.start())
        yield
    finally:
        try:
            try:
                utils.run_async(pool.stop())
            finally:
                utils.run_async(_stop_proxy_standbys())
        finally:
            _proxy_standbys.clear()
            _pool = None
            _global_proxy = None
            _standby.proxy = None