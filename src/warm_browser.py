"""One disposable, never-visited browser, owned by the browser event loop."""
import asyncio
import contextlib
import logging
import os
import time

import lifecycle
import utils
from nodriver.cdp import page


_closing = set()
_recycling = set()
_preparing = set()

# How long a request waits for an already-running standby launch.
STANDBY_WAIT_SECONDS = 1.0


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


def _discard(browser):
    """Close a standby browser in the background.

    A cancelled request must not interrupt the cleanup half way: the close
    runs as its own task, so a second cancellation cannot leak Chrome.
    """
    task = asyncio.ensure_future(utils.close_browser(browser))
    _closing.add(task)
    task.add_done_callback(_closing.discard)


class Standby:
    def __init__(self):
        self.browser = None
        self.ready = None
        self.prepared = None
        self.busy = False
        self.worker = None
        self.refill = None
        self.ready_event = None
        self.launching = False
        self.handoff = {}
        self.browser_created_at = None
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

    async def start(self):
        if self.worker is None:
            self.refill = asyncio.Event()
            self.refill.set()
            self.worker = asyncio.create_task(self._fill())

    async def _new_context_tab(self):
        return await self.browser.create_context(url='about:blank')

    async def _fill(self):
        while True:
            await self.refill.wait()
            self.refill.clear()
            self.launching = True
            self.ready_event = asyncio.Event()
            try:
                if self.browser is None or self.browser.stopped:
                    browser, _ = await asyncio.wait_for(utils.get_browser(), timeout=30)
                    self.browser = browser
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
        self.busy = False
        if prepared is not None:
            task = asyncio.ensure_future(prepared.close())
            _closing.add(task)
            task.add_done_callback(_closing.discard)
        if self.refill is not None:
            self.refill.set()
            if self.ready_event is not None:
                self.ready_event.set()

    async def _prepare(self, browser):
        try:
            if self.browser is not browser or browser.stopped or self.worker is None or not self.busy:
                return
            tab = await self._new_context_tab()
            if self.browser is not browser or self.worker is None or not self.busy or self.prepared is not None:
                with contextlib.suppress(Exception):
                    await tab.close()
                return
            self.prepared = tab
        except Exception:
            # A failed prepare must not leak a context or kill the browser;
            # release() will fall back to recycle/refill.
            return

    def _start_prepare(self, browser):
        task = asyncio.ensure_future(self._prepare(browser))
        _preparing.add(task)
        task.add_done_callback(_preparing.discard)

    async def take(self):
        if self.ready is not None and not self.busy \
                and self._should_recycle(self.ready[0], idle=True):
            logging.debug('Recycling expired standby browser')
            browser = self.ready[0]
            self._drop_pool_handoff(browser)
            await utils.close_browser(browser)
            lifecycle.mark('browser_start')
            return await utils.get_browser()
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
            return await utils.get_browser()
        browser, tab = pair
        self.handoff[id(browser)] = {'tab': tab}
        self.busy = True
        self._track_browser(browser)
        self.browser_uses += 1
        self.ready_since = None
        if self.ready_event is not None:
            self.ready_event.clear()
        self._start_prepare(browser)
        lifecycle.mark('standby_check')
        try:
            if not browser.stopped and await asyncio.wait_for(tab.evaluate('1'), timeout=0.5) == 1:
                with contextlib.suppress(Exception):
                    await tab.send(page.bring_to_front())
                logging.debug('Standby tab visibility=%s',
                              await tab.evaluate('document.visibilityState'))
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
        return await utils.get_browser()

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
        prepared = self.prepared
        self.prepared = None
        try:
            with contextlib.suppress(Exception):
                await tab.close()
            if poisoned:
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
            if self.browser is browser and not browser.stopped and prepared is not None:
                self.ready = (browser, prepared)
                self._record_ready(browser)
                self.busy = False
                logging.debug('Standby browser ready')
                if self.ready_event is not None:
                    self.ready_event.set()
                return
            # Prepared missing/failed or browser lost: fall back.
            if prepared is not None:
                with contextlib.suppress(Exception):
                    await prepared.close()
                prepared = None
            self.busy = False
            if self.browser is browser and not browser.stopped and self.worker is not None:
                await self._recycle(browser, None)
            elif self.browser is browser:
                self.browser = None
                self.ready = None
                _discard(browser)
                if self.refill is not None and self.worker is not None:
                    self.refill.set()
                    if self.ready_event is not None:
                        self.ready_event.set()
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


_standby = Standby()


def acquire(proxy):
    if proxy or _standby.worker is None:
        return utils.get_browser(proxy)
    return _standby.take()


def release(browser, tab, poisoned=False):
    return _standby.release(browser, tab, poisoned=poisoned)


@contextlib.contextmanager
def running():
    if os.environ.get('WARM_BROWSER', 'true').lower() == 'false' or os.environ.get('PROXY_URL'):
        yield
        return
    utils.run_async(_standby.start())
    try:
        yield
    finally:
        utils.run_async(_standby.stop())