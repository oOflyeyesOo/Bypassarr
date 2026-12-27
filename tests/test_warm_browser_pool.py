"""Unit tests for warm browser pool sizing, recycling, proxy support, and DEBUG guard."""
import asyncio
import logging
import os
import time
import unittest
from unittest import mock

import warm_browser


def setUpModule():
    unittest.enterModuleContext(mock.patch.object(
        warm_browser, '_open_context', new=lambda browser: browser.create_context()))


class _FakeTab:
    def __init__(self):
        self.closed = False
        self.evals = []

    async def evaluate(self, expr):
        self.evals.append(expr)
        if expr == '1':
            return 1
        if expr == 'document.visibilityState':
            return 'visible'
        return None

    async def send(self, _cmd):
        return None

    async def close(self):
        self.closed = True


class _FakeBrowser:
    def __init__(self, stopped=False):
        self.stopped = stopped

    async def create_context(self, url='about:blank', new_window=False):
        return _FakeTab()


async def _drain_tasks():
    pending = set(warm_browser._closing) | set(warm_browser._recycling) | set(warm_browser._preparing)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class WarmBrowserConfigTest(unittest.TestCase):
    def test_target_size_defaults_to_one(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WARM_BROWSER', None)
            os.environ.pop('WARM_POOL_SIZE', None)
            os.environ.pop('MAX_CONCURRENT_SOLVES', None)
            self.assertTrue(warm_browser.enabled())
            self.assertEqual(warm_browser.target_size(), 1)

    def test_target_size_bounded_by_max_concurrent_solves(self):
        with mock.patch.dict(os.environ, {
            'WARM_BROWSER': 'true',
            'WARM_POOL_SIZE': '5',
            'MAX_CONCURRENT_SOLVES': '2',
        }):
            self.assertEqual(warm_browser.target_size(), 2)

    def test_target_size_zero_disables_pool(self):
        with mock.patch.dict(os.environ, {'WARM_BROWSER': 'true', 'WARM_POOL_SIZE': '0'}):
            self.assertEqual(warm_browser.target_size(), 0)
            self.assertFalse(warm_browser.enabled())

    def test_invalid_pool_size_warns_and_falls_back(self):
        with mock.patch.dict(os.environ, {'WARM_POOL_SIZE': 'nope'}), \
                self.assertLogs(level='WARNING'):
            self.assertEqual(warm_browser.target_size(), 1)

    def test_invalid_recycle_limits_warn_and_disable(self):
        with mock.patch.dict(os.environ, {
            'WARM_POOL_RECYCLE_USES': '-1',
            'WARM_POOL_RECYCLE_SECONDS': 'abc',
            'WARM_POOL_IDLE_TIMEOUT': '-5',
        }), self.assertLogs(level='WARNING'):
            self.assertEqual(warm_browser._recycle_uses_limit(), 0)
            self.assertEqual(warm_browser._recycle_seconds_limit(), 0)
            self.assertEqual(warm_browser._idle_timeout_limit(), 0)


class WarmBrowserBehaviorTest(unittest.IsolatedAsyncioTestCase):
    async def test_visibility_failure_keeps_the_checked_browser(self):
        standby = warm_browser.Standby()
        browser, tab = _FakeBrowser(), _FakeTab()
        standby.browser = browser
        standby.ready = (browser, tab)
        tab.evaluate = mock.AsyncMock(side_effect=[1, RuntimeError('diagnostic failed')])
        with mock.patch.object(logging.getLogger(), 'isEnabledFor', return_value=True), \
                mock.patch.object(warm_browser.utils, 'get_browser', new=mock.AsyncMock()) as cold:
            self.assertEqual(await standby.take(), (browser, tab))
            self.assertEqual(tab.evaluate.await_count, 2)
            cold.assert_not_awaited()
        await _drain_tasks()

    async def test_visibility_state_not_evaluated_below_debug(self):
        standby = warm_browser.Standby()
        b, t = _FakeBrowser(), _FakeTab()
        standby.browser = b
        standby.ready = (b, t)
        standby.worker = mock.Mock()
        root_logger = logging.getLogger()
        old_level = root_logger.level
        root_logger.setLevel(logging.INFO)
        try:
            with mock.patch.object(warm_browser.utils, 'get_browser', new=mock.AsyncMock(return_value=(_FakeBrowser(), _FakeTab()))), \
                    mock.patch.object(warm_browser.utils, 'close_browser', new=mock.AsyncMock()):
                got = await standby.take()
            await _drain_tasks()
        finally:
            root_logger.setLevel(old_level)
        self.assertIs(got[0], b)
        self.assertNotIn('document.visibilityState', t.evals)

    async def test_visibility_state_evaluated_at_debug(self):
        standby = warm_browser.Standby()
        b, t = _FakeBrowser(), _FakeTab()
        standby.browser = b
        standby.ready = (b, t)
        standby.worker = mock.Mock()
        root_logger = logging.getLogger()
        old_level = root_logger.level
        root_logger.setLevel(logging.DEBUG)
        try:
            with mock.patch.object(warm_browser.utils, 'get_browser', new=mock.AsyncMock(return_value=(_FakeBrowser(), _FakeTab()))), \
                    mock.patch.object(warm_browser.utils, 'close_browser', new=mock.AsyncMock()):
                await standby.take()
            await _drain_tasks()
        finally:
            root_logger.setLevel(old_level)
        self.assertIn('document.visibilityState', t.evals)

    async def test_recycle_by_uses_discards_browser(self):
        standby = warm_browser.Standby()
        b, t = _FakeBrowser(), _FakeTab()
        standby.browser = b
        standby.ready = (b, t)
        standby.worker = mock.Mock()
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        close_mock = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_USES': '1'}), \
                mock.patch.object(warm_browser.utils, 'close_browser', new=close_mock):
            taken_b, taken_t = await standby.take()
            await standby.release(taken_b, taken_t, poisoned=False)
            await _drain_tasks()
        close_mock.assert_awaited_once_with(b)
        self.assertIsNone(standby.browser)
        self.assertTrue(standby.refill.is_set())

    async def test_recycle_by_age_discards_browser(self):
        standby = warm_browser.Standby()
        b, t = _FakeBrowser(), _FakeTab()
        standby.browser = b
        standby.ready = (b, t)
        standby.created_at = time.monotonic() - 10.0
        standby.worker = mock.Mock()
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        close_mock = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'WARM_POOL_RECYCLE_SECONDS': '5'}), \
                mock.patch.object(warm_browser.utils, 'close_browser', new=close_mock):
            taken_b, taken_t = await standby.take()
            await standby.release(taken_b, taken_t, poisoned=False)
            await _drain_tasks()
        close_mock.assert_awaited_once_with(b)
        self.assertIsNone(standby.browser)

    async def test_idle_timeout_discards_on_take(self):
        standby = warm_browser.Standby()
        stale_b, stale_t = _FakeBrowser(), _FakeTab()
        fresh_b, fresh_t = _FakeBrowser(), _FakeTab()
        standby.browser = stale_b
        standby.ready = (stale_b, stale_t)
        standby.last_used_at = time.monotonic() - 10.0
        standby.worker = mock.Mock()
        standby.refill = asyncio.Event()
        standby.ready_event = asyncio.Event()
        close_mock = mock.AsyncMock()
        get_mock = mock.AsyncMock(return_value=(fresh_b, fresh_t))
        with mock.patch.dict(os.environ, {'WARM_POOL_IDLE_TIMEOUT': '5'}), \
                mock.patch.object(warm_browser.utils, 'close_browser', new=close_mock), \
                mock.patch.object(warm_browser.utils, 'get_browser', new=get_mock):
            got_b, got_t = await standby.take()
            await _drain_tasks()
        close_mock.assert_awaited_once_with(stale_b)
        self.assertIs(got_b, fresh_b)
        self.assertIs(got_t, fresh_t)

    async def test_proxy_matching_uses_pool_and_mismatch_bypasses(self):
        standby = warm_browser.Standby()
        standby.worker = mock.Mock()
        standby.take = mock.AsyncMock(return_value=('pooled', 'tab'))
        pool = warm_browser.WarmPool(standby)
        get_mock = mock.AsyncMock(return_value=('direct', 'tab'))
        env = {'PROXY_URL': 'http://proxy:8080', 'PROXY_USERNAME': 'u', 'PROXY_PASSWORD': 'p'}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(warm_browser, '_standby', standby), \
                mock.patch.object(warm_browser, '_warm_pool', pool), \
                mock.patch.object(warm_browser.utils, 'get_browser', new=get_mock):
            r1 = await warm_browser.acquire({'url': 'http://proxy:8080', 'username': 'u', 'password': 'p'})
            r2 = await warm_browser.acquire({'url': 'http://other:9090'})
        self.assertEqual(r1, ('pooled', 'tab'))
        self.assertEqual(r2, ('direct', 'tab'))
        standby.take.assert_awaited_once()
        get_mock.assert_awaited_once_with({'url': 'http://other:9090'})

    async def test_pool_ready_count_tracks_multiple_slots(self):
        s1, s2 = warm_browser.Standby(), warm_browser.Standby()
        s1.ready = (_FakeBrowser(), _FakeTab())
        s2.ready = (_FakeBrowser(), _FakeTab())
        s2.busy = True
        pool = warm_browser.WarmPool(s1)
        pool._slots.append(s2)
        with mock.patch.object(warm_browser, '_standby', s1), \
                mock.patch.object(warm_browser, '_warm_pool', pool):
            self.assertEqual(warm_browser.ready_count(), 1)
            s2.busy = False
            self.assertEqual(warm_browser.ready_count(), 2)


if __name__ == '__main__':
    unittest.main()
