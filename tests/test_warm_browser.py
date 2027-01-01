"""Offline tests for the warm browser standby pool."""
import asyncio
import contextlib
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, 'src')

import warm_browser


class _FakeCookies:
    async def get_all(self):
        return []


class _FakeTab:
    """EngineTab-shaped tab: evaluate/send/close are awaitable."""

    def __init__(self, value=1):
        self.close = mock.AsyncMock()
        self.send = mock.AsyncMock()
        self.evaluate = mock.AsyncMock(return_value=value)


def _tab(value=1):
    return _FakeTab(value)


class _FakeBrowser:
    """EngineBrowser-shaped fake: stopped property, create_context, cookies, close."""

    def __init__(self, stopped=False):
        self._stopped = stopped
        self.contexts = []
        self.version = 'Firefox/159.0'
        self.cookies = _FakeCookies()
        self.close = mock.AsyncMock()
        self.create_context = mock.AsyncMock(
            side_effect=lambda url='about:blank': _tab())

    @property
    def stopped(self):
        return self._stopped


def _browser(stopped=False):
    return _FakeBrowser(stopped=stopped)


def _pair(stopped=False, evaluate=None):
    browser = _browser(stopped=stopped)
    tab = _tab()
    if evaluate is not None:
        tab.evaluate = evaluate
    return browser, tab


class TakeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.standby = warm_browser.Standby()
        patcher = mock.patch.object(warm_browser, '_standby', self.standby)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.browser = _browser()
        self.tab = _tab()
        self.get_browser = mock.AsyncMock(return_value=(self.browser, self.tab))
        self.close_browser = mock.AsyncMock()
        for name, value in (('get_browser', self.get_browser),
                            ('close_browser', self.close_browser)):
            p = mock.patch.object(warm_browser.utils, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(warm_browser.lifecycle, 'mark')
        self.mark = p.start()
        self.addCleanup(p.stop)

    async def _drain(self):
        for _ in range(10):
            await asyncio.sleep(0)

    async def test_no_standby_launches_directly(self):
        result = await self.standby.take()
        self.assertEqual(result, self.get_browser.return_value)
        self.get_browser.assert_awaited_once()
        self.close_browser.assert_not_awaited()

    async def test_healthy_standby_reused_and_records_handoff(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        result = await self.standby.take()
        self.assertEqual(result, (browser, ready_tab))
        self.assertIsNone(self.standby.ready)
        self.assertIn(id(browser), self.standby.handoff)
        self.get_browser.assert_not_awaited()
        self.close_browser.assert_not_awaited()
        browser.create_context.assert_not_awaited()
        ready_tab.close.assert_not_awaited()

    async def test_release_recycles_same_browser(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.standby.worker = object()

        taken_browser, taken_tab = await self.standby.take()
        result = await self.standby.release(taken_browser, taken_tab)
        self.assertTrue(result)
        await self._drain()

        self.close_browser.assert_not_awaited()
        taken_tab.close.assert_awaited_once()
        # prepare() may have created a context during the solve; release uses it
        # or falls back to recycle. Either way the same browser gets a ready tab.
        self.assertGreaterEqual(browser.create_context.await_count, 1)
        self.assertIsNotNone(self.standby.ready)
        new_browser, new_tab = self.standby.ready
        self.assertIs(new_browser, browser)
        self.assertIsNot(new_tab, taken_tab)

    async def test_recycled_tab_is_reused_on_next_take(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.standby.worker = object()

        b1, t1 = await self.standby.take()
        self.assertTrue(await self.standby.release(b1, t1))
        await self._drain()
        b2, t2 = await self.standby.take()
        self.assertIs(b2, browser)
        self.assertIsNot(t2, t1)
        self.get_browser.assert_not_awaited()
        self.close_browser.assert_not_awaited()

    async def test_release_non_pool_browser_returns_false(self):
        browser = _browser()
        tab = _tab()
        result = await self.standby.release(browser, tab)
        self.assertFalse(result)
        await self._drain()
        self.close_browser.assert_not_awaited()
        tab.close.assert_not_awaited()

    async def test_dead_standby_discarded(self):
        browser = _browser(stopped=True)
        tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        result = await self.standby.take()
        await self._drain()
        self.close_browser.assert_awaited_once_with(browser)
        self.assertEqual(result, self.get_browser.return_value)
        self.assertIsNone(self.standby.browser)
        self.assertTrue(self.standby.refill.is_set())

    async def test_unresponsive_standby_discarded(self):
        browser = _browser()
        tab = _tab()
        tab.evaluate = mock.AsyncMock(side_effect=RuntimeError('gone'))
        self.standby.browser = browser
        self.standby.ready = (browser, tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        await self.standby.take()
        await self._drain()
        self.close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(self.standby.browser)

    async def test_wrong_probe_answer_discards(self):
        browser = _browser()
        tab = _tab(value=0)
        self.standby.browser = browser
        self.standby.ready = (browser, tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        await self.standby.take()
        await self._drain()
        self.close_browser.assert_awaited_once_with(browser)
        self.get_browser.assert_awaited_once()


    async def test_prepared_during_solve_handoff_instant(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.standby.worker = object()

        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0):
            b1, t1 = await self.standby.take()
            # let prepare() finish during the "solve"
            await self._drain()
            prepared = self.standby.prepared
            self.assertIsNotNone(prepared)
            create_count = browser.create_context.await_count
            self.assertEqual(create_count, 1)  # only prepare()

            result = await self.standby.release(b1, t1)
            self.assertTrue(result)
            await self._drain()

            # release used prepared - no extra create_context
            self.assertEqual(browser.create_context.await_count, create_count)
            self.assertEqual(self.standby.ready, (browser, prepared))
            self.assertFalse(self.standby.busy)

            # next request gets it immediately, no create_context on request path
            b2, t2 = await self.standby.take()
            self.assertIs(b2, browser)
            self.assertIs(t2, prepared)
            self.assertEqual(browser.create_context.await_count, create_count)
            await self._drain()
            self.assertEqual(browser.create_context.await_count, create_count + 1)

    async def test_busy_gating_blocks_concurrent_take(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.standby.worker = object()

        b1, t1 = await self.standby.take()
        # while busy, no ready is handed out; second take waits then falls back
        with mock.patch.object(warm_browser, 'STANDBY_WAIT_SECONDS', 0.01):
            b2, t2 = await self.standby.take()
        self.assertIs(b1, browser)
        self.assertIsNot(b2, browser)
        self.assertEqual(self.get_browser.await_count, 1)
        self.assertIn(id(browser), self.standby.handoff)

    async def test_prepare_failure_falls_back_to_recycle(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.standby.worker = object()

        # make prepare fail, then recycle succeed
        browser.create_context = mock.AsyncMock(side_effect=[RuntimeError('prep boom'), _tab()])
        b1, t1 = await self.standby.take()
        await self._drain()  # prepare attempted and failed
        self.assertIsNone(self.standby.prepared)

        result = await self.standby.release(b1, t1)
        self.assertTrue(result)
        await self._drain()

        # fallback recycle created a fresh context
        self.assertIsNotNone(self.standby.ready)
        b2, t2 = self.standby.ready
        self.assertIs(b2, browser)
        self.assertFalse(self.standby.busy)
        self.close_browser.assert_not_awaited()
    async def test_concurrent_take_never_hands_out_same_browser(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        with mock.patch.object(warm_browser, 'STANDBY_WAIT_SECONDS', 0.01):
            first, second = await asyncio.gather(self.standby.take(), self.standby.take())
        self.assertIs(first[0], browser)
        self.assertIs(second, self.get_browser.return_value)
        self.assertIsNot(first[0], second[0])

    async def test_take_waits_for_inflight_launch(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.launching = True
        self.standby.ready_event = asyncio.Event()
        self.standby.refill = asyncio.Event()

        async def publish():
            await asyncio.sleep(0.01)
            self.standby.browser = browser
            self.standby.ready = (browser, ready_tab)
            self.standby.launching = False
            self.standby.ready_event.set()

        task = asyncio.create_task(self.standby.take())
        await publish()
        result = await task
        self.assertEqual(result, (browser, ready_tab))
        self.get_browser.assert_not_awaited()

    async def test_take_falls_back_when_launch_stalls(self):
        with mock.patch.object(warm_browser, 'STANDBY_WAIT_SECONDS', 0.01):
            self.standby.launching = True
            self.standby.ready_event = asyncio.Event()
            result = await self.standby.take()
        self.assertEqual(result, self.get_browser.return_value)
        self.get_browser.assert_awaited_once()

    async def test_cancellation_does_not_interrupt_standby_cleanup(self):
        started = asyncio.Event()
        close_release = asyncio.Event()
        closed = []

        async def hanging_evaluate(_):
            started.set()
            await asyncio.Event().wait()

        async def slow_close(browser):
            await close_release.wait()
            closed.append(browser)

        browser = _browser()
        tab = _tab()
        tab.evaluate = hanging_evaluate
        self.standby.browser = browser
        self.standby.ready = (browser, tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.close_browser.side_effect = slow_close

        task = asyncio.create_task(self.standby.take())
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        close_release.set()
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(closed, [browser])
        self.assertEqual(warm_browser._closing, set())
        self.assertIsNone(self.standby.browser)
        self.assertTrue(self.standby.refill.is_set())

    async def test_acquire_bypasses_standby_with_proxy(self):
        # A non-global proxy never draws the global standby: the first
        # request launches fresh (once) and seeds a proxy-keyed standby.
        proxy = {'url': 'http://proxy:8080'}
        self.standby.browser = _browser()
        self.standby.ready = (self.standby.browser, _tab())
        self.standby.worker = object()
        try:
            await warm_browser.acquire(proxy)
            self.get_browser.assert_awaited_once_with(proxy)
            self.assertIsNotNone(self.standby.ready)
        finally:
            await warm_browser._stop_proxy_standbys()

    async def test_acquire_uses_standby_when_running(self):
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        self.standby.refill = asyncio.Event()
        self.standby.ready_event = asyncio.Event()
        self.standby.worker = object()
        result = await warm_browser.acquire(None)
        self.assertIs(result[0], browser)

    async def test_acquire_reuses_keyed_standby_for_same_proxy(self):
        pool_patch = mock.patch.object(warm_browser, '_pool', None)
        pool_patch.start()
        self.addCleanup(pool_patch.stop)
        proxy_patch = mock.patch.object(warm_browser, '_global_proxy', None)
        proxy_patch.start()
        self.addCleanup(proxy_patch.stop)
        self.standby.worker = object()
        proxy = {'url': 'http://proxy-keyed:8080'}
        try:
            first_browser, first_tab = await warm_browser.acquire(proxy)
            self.get_browser.assert_awaited_once_with(proxy)
            self.assertTrue(await warm_browser.release(first_browser, first_tab))
            await self._drain()
            second_browser, second_tab = await warm_browser.acquire(proxy)
            self.get_browser.assert_awaited_once_with(proxy)
            self.assertIs(second_browser, first_browser)
            self.assertIsNot(second_tab, first_tab)
        finally:
            await warm_browser._stop_proxy_standbys()

    async def test_proxy_standby_cap_evicts_lru(self):
        pool_patch = mock.patch.object(warm_browser, '_pool', None)
        pool_patch.start()
        self.addCleanup(pool_patch.stop)
        proxy_patch = mock.patch.object(warm_browser, '_global_proxy', None)
        proxy_patch.start()
        self.addCleanup(proxy_patch.stop)
        self.standby.worker = object()

        async def launch(proxy=None):
            return _browser(), _tab()

        self.get_browser.side_effect = launch
        try:
            acquired = []
            for index in range(5):
                proxy = {'url': 'http://proxy-%d:8080' % index}
                browser, tab = await warm_browser.acquire(proxy)
                acquired.append(browser)
                self.assertTrue(await warm_browser.release(browser, tab))
                await self._drain()
            self.assertEqual(len(warm_browser._proxy_standbys), 4)
            self.assertNotIn(
                warm_browser._proxy_key({'url': 'http://proxy-0:8080'}),
                warm_browser._proxy_standbys)
            self.close_browser.assert_any_await(acquired[0])
        finally:
            await warm_browser._stop_proxy_standbys()



class FillTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.standby = warm_browser.Standby()
        self.browser = _browser()
        self.tab = _tab()
        self.get_browser = mock.AsyncMock(return_value=(self.browser, self.tab))
        self.close_browser = mock.AsyncMock()
        for name, value in (('get_browser', self.get_browser),
                            ('close_browser', self.close_browser)):
            p = mock.patch.object(warm_browser.utils, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def test_fill_publishes_one_standby(self):
        self.standby.refill = asyncio.Event()
        self.standby.refill.set()
        worker = asyncio.create_task(self.standby._fill())
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertIsNotNone(self.standby.ready)
        browser, tab = self.standby.ready
        self.assertIs(browser, self.browser)
        self.assertIs(tab, self.tab)
        self.browser.create_context.assert_not_awaited()
        self.assertFalse(self.standby.refill.is_set())
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker

    async def test_start_is_idempotent(self):
        await self.standby.start()
        worker = self.standby.worker
        await self.standby.start()
        self.assertIs(self.standby.worker, worker)
        for _ in range(5):
            await asyncio.sleep(0)
        self.get_browser.assert_awaited_once()
        await self.standby.stop()

    async def test_stop_closes_standby_and_stops_worker(self):
        self.standby.refill = asyncio.Event()
        self.standby.worker = asyncio.create_task(self.standby._fill())
        await asyncio.sleep(0)
        browser = _browser()
        ready_tab = _tab()
        self.standby.browser = browser
        self.standby.ready = (browser, ready_tab)
        await self.standby.stop()
        ready_tab.close.assert_awaited_once()
        self.close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(self.standby.ready)
        self.assertIsNone(self.standby.browser)
        self.assertIsNone(self.standby.worker)

    async def test_failure_does_not_publish_and_waits_before_retry(self):
        self.get_browser.side_effect = RuntimeError('boom')
        self.standby.refill = asyncio.Event()
        self.standby.refill.set()
        with self.assertLogs(level='WARNING') as logs:
            worker = asyncio.create_task(self.standby._fill())
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertIsNone(self.standby.ready)
            self.assertEqual(self.get_browser.await_count, 1)
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        self.assertNotIn('boom', '\n'.join(logs.output))

    async def test_fill_reuses_existing_browser_process(self):
        self.standby.refill = asyncio.Event()
        self.standby.refill.set()
        worker = asyncio.create_task(self.standby._fill())
        for _ in range(5):
            await asyncio.sleep(0)
        self.standby.ready = None
        self.standby.refill.set()
        for _ in range(5):
            await asyncio.sleep(0)
        self.get_browser.assert_awaited_once()
        self.assertIs(self.standby.browser, self.browser)
        self.assertIsNotNone(self.standby.ready)
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


class ReleaseFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_recycle_failure_discards_and_refills(self):
        standby = warm_browser.Standby()
        browser = _browser()
        ready_tab = _tab()
        standby.browser = browser
        standby.ready = (browser, ready_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        close_browser = mock.AsyncMock()
        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            browser.create_context = mock.AsyncMock(side_effect=RuntimeError('ctx boom'))
            result = await standby.release(b, t)
            self.assertTrue(result)
            for _ in range(10):
                await asyncio.sleep(0)
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertTrue(standby.refill.is_set())


class PoisonedReleaseTest(unittest.IsolatedAsyncioTestCase):
    async def _drain(self):
        for _ in range(10):
            await asyncio.sleep(0)

    async def test_poisoned_release_discards_and_refills(self):
        standby = warm_browser.Standby()
        browser = _browser()
        ready_tab = _tab()
        standby.browser = browser
        standby.ready = (browser, ready_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        close_browser = mock.AsyncMock()
        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            result = await standby.release(b, t, poisoned=True)
            self.assertTrue(result)
            await self._drain()

        close_browser.assert_awaited_once_with(browser)
        t.close.assert_awaited_once()
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertFalse(standby.busy)
        self.assertTrue(standby.refill.is_set())
        self.assertEqual(standby.handoff, {})

    async def test_normal_release_still_recycles_after_poisoned_api(self):
        standby = warm_browser.Standby()
        browser = _browser()
        ready_tab = _tab()
        standby.browser = browser
        standby.ready = (browser, ready_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        close_browser = mock.AsyncMock()
        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            result = await standby.release(b, t, poisoned=False)
            self.assertTrue(result)
            await self._drain()

        close_browser.assert_not_awaited()
        t.close.assert_awaited_once()
        self.assertIs(standby.browser, browser)
        self.assertIsNotNone(standby.ready)
        self.assertIs(standby.ready[0], browser)
        self.assertIsNot(standby.ready[1], t)
        self.assertFalse(standby.busy)

    async def test_poisoned_release_does_not_leak_prepared_tab(self):
        standby = warm_browser.Standby()
        browser = _browser()
        ready_tab = _tab()
        standby.browser = browser
        standby.ready = (browser, ready_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        close_browser = mock.AsyncMock()
        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            await self._drain()  # let prepare() finish during the "solve"
            prepared = standby.prepared
            self.assertIsNotNone(prepared)

            result = await standby.release(b, t, poisoned=True)
            self.assertTrue(result)
            await self._drain()

        prepared.close.assert_awaited_once()
        t.close.assert_awaited_once()
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.prepared)
        self.assertIsNone(standby.ready)
        self.assertIsNone(standby.browser)
        self.assertFalse(standby.busy)
        self.assertTrue(standby.refill.is_set())

    async def test_poisoned_release_without_prepared_tab_discards_and_refills(self):
        standby = warm_browser.Standby()
        browser = _browser()
        ready_tab = _tab()
        standby.browser = browser
        standby.ready = (browser, ready_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        close_browser = mock.AsyncMock()
        # Make prepare block forever so poisoned release happens with no prepared tab.
        never = asyncio.Event()

        async def blocked_context(url='about:blank'):
            await never.wait()

        browser.create_context = mock.AsyncMock(side_effect=blocked_context)
        with mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            # prepare is in flight but has not produced a tab
            self.assertIsNone(standby.prepared)
            result = await standby.release(b, t, poisoned=True)
            self.assertTrue(result)
            await self._drain()
            never.set()
            await self._drain()

        close_browser.assert_awaited_once_with(browser)
        t.close.assert_awaited_once()
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertFalse(standby.busy)
        self.assertTrue(standby.refill.is_set())

    async def test_module_release_forwards_poisoned(self):
        standby = warm_browser.Standby()
        browser = _browser()
        ready_tab = _tab()
        standby.browser = browser
        standby.ready = (browser, ready_tab)
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        close_browser = mock.AsyncMock()
        with mock.patch.object(warm_browser, '_standby', standby), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            result = await warm_browser.release(b, t, poisoned=True)
            self.assertTrue(result)
            await self._drain()

        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertTrue(standby.refill.is_set())


class PoolRecycleConfigTest(unittest.TestCase):
    def test_recycle_limits_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in ('WARM_POOL_RECYCLE_USES', 'WARM_POOL_RECYCLE_SECONDS',
                        'WARM_POOL_IDLE_TIMEOUT'):
                os.environ.pop(key, None)
            self.assertEqual(warm_browser._pool_recycle_uses(), 0)
            self.assertEqual(warm_browser._pool_recycle_seconds(), 0)
            self.assertEqual(warm_browser._pool_idle_timeout(), 0)

    def test_recycle_limits_parse_and_clamp(self):
        env = {'WARM_POOL_RECYCLE_USES': '3',
               'WARM_POOL_RECYCLE_SECONDS': '120.5',
               'WARM_POOL_IDLE_TIMEOUT': '-5'}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(warm_browser._pool_recycle_uses(), 3)
            self.assertEqual(warm_browser._pool_recycle_seconds(), 120.5)
            self.assertEqual(warm_browser._pool_idle_timeout(), 0)

    def test_recycle_limits_invalid_values_are_off(self):
        env = {'WARM_POOL_RECYCLE_USES': 'banana',
               'WARM_POOL_RECYCLE_SECONDS': 'banana',
               'WARM_POOL_IDLE_TIMEOUT': ''}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(warm_browser._pool_recycle_uses(), 0)
            self.assertEqual(warm_browser._pool_recycle_seconds(), 0)
            self.assertEqual(warm_browser._pool_idle_timeout(), 0)


class PoolRecycleUsesTest(unittest.IsolatedAsyncioTestCase):
    async def _drain(self):
        for _ in range(10):
            await asyncio.sleep(0)

    def _standby_with(self, browser):
        standby = warm_browser.Standby()
        standby.browser = browser
        standby.ready = (browser, _tab())
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        return standby

    async def test_uses_limit_retires_browser_on_release(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_USES': '1'}), \
             mock.patch.object(warm_browser, 'PREPARE_DELAY_SECONDS', 0), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            self.assertEqual(standby.browser_uses, 1)
            await self._drain()  # let prepare() finish during the "solve"
            prepared = standby.prepared
            self.assertIsNotNone(prepared)
            self.assertTrue(await standby.release(b, t))
            await self._drain()
        close_browser.assert_awaited_once_with(browser)
        prepared.close.assert_awaited_once()
        t.close.assert_awaited_once()
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertIsNone(standby.prepared)
        self.assertFalse(standby.busy)
        self.assertTrue(standby.refill.is_set())

    async def test_uses_below_limit_keeps_browser_then_retires_at_limit(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_USES': '2'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            self.assertTrue(await standby.release(b, t))
            await self._drain()
            close_browser.assert_not_awaited()
            self.assertIs(standby.browser, browser)
            self.assertIsNotNone(standby.ready)

            b, t = await standby.take()
            self.assertIs(b, browser)
            self.assertEqual(standby.browser_uses, 2)
            self.assertTrue(await standby.release(b, t))
            await self._drain()
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertTrue(standby.refill.is_set())

    async def test_take_retires_entry_already_at_uses_limit(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        direct = (_browser(), _tab())
        get_browser = mock.AsyncMock(return_value=direct)
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_USES': '10'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.utils, 'get_browser', get_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            self.assertTrue(await standby.release(b, t))
            await self._drain()
            self.assertIs(standby.browser, browser)
            self.assertIsNotNone(standby.ready)
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_USES': '1'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.utils, 'get_browser', get_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            result = await standby.take()
            await self._drain()
        self.assertEqual(result, direct)
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertTrue(standby.refill.is_set())


class PoolRecycleAgeIdleTest(unittest.IsolatedAsyncioTestCase):
    async def _drain(self):
        for _ in range(10):
            await asyncio.sleep(0)

    def _standby_with(self, browser):
        standby = warm_browser.Standby()
        standby.browser = browser
        standby.ready = (browser, _tab())
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        standby.worker = object()
        return standby

    async def test_age_limit_retires_browser_on_release(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_SECONDS': '100'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            standby.browser_created_at -= 200  # process aged during the solve
            self.assertTrue(await standby.release(b, t))
            await self._drain()
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertTrue(standby.refill.is_set())

    async def test_age_below_limit_keeps_browser_on_release(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_SECONDS': '100'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            standby.browser_created_at -= 10
            self.assertTrue(await standby.release(b, t))
            await self._drain()
        close_browser.assert_not_awaited()
        self.assertIs(standby.browser, browser)
        self.assertIsNotNone(standby.ready)
        self.assertIs(standby.ready[0], browser)

    async def test_age_limit_retires_ready_entry_on_take(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        direct = (_browser(), _tab())
        get_browser = mock.AsyncMock(return_value=direct)
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_SECONDS': '100'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.utils, 'get_browser', get_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            self.assertTrue(await standby.release(b, t))
            await self._drain()
            self.assertIs(standby.ready[0], browser)
            standby.browser_created_at -= 200  # ready entry sat past its age limit
            result = await standby.take()
            await self._drain()
        self.assertEqual(result, direct)
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertTrue(standby.refill.is_set())

    async def test_idle_timeout_retires_ready_entry_on_take(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        direct = (_browser(), _tab())
        get_browser = mock.AsyncMock(return_value=direct)
        with mock.patch.dict(os.environ, {'WARM_POOL_IDLE_TIMEOUT': '100'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.utils, 'get_browser', get_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            self.assertTrue(await standby.release(b, t))
            await self._drain()
            self.assertIs(standby.ready[0], browser)
            self.assertIsNotNone(standby.ready_since)
            standby.ready_since -= 200  # standby sat idle past the timeout
            result = await standby.take()
            await self._drain()
        self.assertEqual(result, direct)
        close_browser.assert_awaited_once_with(browser)
        self.assertIsNone(standby.browser)
        self.assertIsNone(standby.ready)
        self.assertTrue(standby.refill.is_set())

    async def test_idle_below_timeout_hands_out_normally(self):
        browser = _browser()
        standby = self._standby_with(browser)
        close_browser = mock.AsyncMock()
        get_browser = mock.AsyncMock(return_value=(_browser(), _tab()))
        with mock.patch.dict(os.environ, {'WARM_POOL_IDLE_TIMEOUT': '100'}), \
             mock.patch.object(warm_browser.utils, 'close_browser', close_browser), \
             mock.patch.object(warm_browser.utils, 'get_browser', get_browser), \
             mock.patch.object(warm_browser.lifecycle, 'mark'):
            b, t = await standby.take()
            self.assertTrue(await standby.release(b, t))
            await self._drain()
            standby.ready_since -= 10
            b2, t2 = await standby.take()
        self.assertIs(b2, browser)
        self.assertEqual(standby.browser_uses, 2)
        get_browser.assert_not_awaited()
        close_browser.assert_not_awaited()

    async def test_fill_publishes_ready_with_age_and_idle_stamps(self):
        standby = warm_browser.Standby()
        browser = _browser()
        get_browser = mock.AsyncMock(return_value=(browser, _tab()))
        with mock.patch.object(warm_browser.utils, 'get_browser', get_browser):
            standby.refill = asyncio.Event()
            standby.refill.set()
            worker = asyncio.create_task(standby._fill())
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertIsNotNone(standby.ready)
            self.assertIsNotNone(standby.browser_created_at)
            self.assertIsNotNone(standby.ready_since)
            self.assertGreaterEqual(standby.ready_since, standby.browser_created_at)
            self.assertEqual(standby.browser_uses, 0)
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker


class RunningGateTest(unittest.TestCase):
    def setUp(self):
        self.standby = warm_browser.Standby()
        self.standby.start = mock.AsyncMock()
        self.standby.stop = mock.AsyncMock()
        p = mock.patch.object(warm_browser, '_standby', self.standby)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(warm_browser.utils, 'run_async',
                              side_effect=lambda coro, timeout=None: asyncio.run(coro))
        p.start()
        self.addCleanup(p.stop)

    def _run(self, warm=None, proxy=''):
        env = {'PROXY_URL': proxy}
        if warm is not None:
            env['WARM_BROWSER'] = warm
        with mock.patch.dict(os.environ, env):
            if warm is None:
                os.environ.pop('WARM_BROWSER', None)
            with warm_browser.running():
                pass

    def test_enabled_by_default(self):
        self._run()
        self.standby.start.assert_awaited_once()
        self.standby.stop.assert_awaited_once()

    def test_explicit_false_disables(self):
        self._run(warm='false')
        self.standby.start.assert_not_awaited()
        self.standby.stop.assert_not_awaited()

    def test_enabled_when_proxy_url_set(self):
        self._run(proxy='http://proxy:8080')
        self.standby.start.assert_awaited_once()
        self.standby.stop.assert_awaited_once()


class SessionsDoNotUseStandbyTest(unittest.TestCase):
    def test_session_creation_launches_directly(self):
        import sessions
        storage = sessions.SessionsStorage()
        with mock.patch.object(sessions.utils, 'get_browser', new=mock.Mock()) as get_browser, \
             mock.patch.object(sessions.utils, 'run_async', return_value=(_browser(), _tab())), \
             mock.patch.object(warm_browser, 'acquire') as acquire:
            storage.create('s1')
        get_browser.assert_called_once()
        acquire.assert_not_called()

    def test_borrow_for_session_detaches_and_refills(self):
        async def run():
            slot = warm_browser.Standby()
            browser, tab = _browser(), _tab()
            slot.worker = mock.Mock()
            slot.refill = asyncio.Event()
            slot.ready_event = asyncio.Event()
            slot.seed(browser, tab)
            slot.ready_event.set()
            got = await slot.borrow_for_session()
            self.assertEqual(got, (browser, tab))
            self.assertIsNone(slot.browser)
            self.assertIsNone(slot.ready)
            self.assertFalse(slot.busy)
            self.assertEqual(slot.handoff, {})
            self.assertTrue(slot.refill.is_set())
            # Second borrow while empty returns None without waiting.
            self.assertIsNone(await slot.borrow_for_session())
        asyncio.run(run())

    def test_has_ready_for_session_respects_proxy_and_busy(self):
        slot = warm_browser.Standby()
        slot.worker = mock.Mock()
        slot.seed(_browser(), _tab())
        with mock.patch.object(warm_browser, '_pool', None), \
             mock.patch.object(warm_browser, '_standby', slot), \
             mock.patch.object(warm_browser, '_global_proxy', None):
            self.assertTrue(warm_browser.has_ready_for_session(None))
            self.assertFalse(warm_browser.has_ready_for_session({'url': 'http://other:8080'}))
            slot.busy = True
            self.assertFalse(warm_browser.has_ready_for_session(None))


if __name__ == '__main__':
    unittest.main()