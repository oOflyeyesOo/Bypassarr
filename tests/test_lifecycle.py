import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import flaresolverr_service as svc
import lifecycle
import utils
from dtos import V1RequestBase


class _FakeCookies:
    async def get_all(self):
        return []


class _FakeTab:
    """EngineTab-shaped tab: evaluate/send/close are awaitable."""

    def __init__(self):
        self.evaluate = AsyncMock(return_value=1)
        self.send = AsyncMock()
        self.close = AsyncMock()


class _FakeBrowser:
    """EngineBrowser-shaped fake: stopped property, create_context, cookies, close."""

    def __init__(self, stopped=False, close_side_effect=None):
        self._stopped = stopped
        self.contexts = []
        self.version = 'Firefox/159.0'
        self.cookies = _FakeCookies()
        self.close = AsyncMock(side_effect=close_side_effect)
        self.create_context = AsyncMock(
            side_effect=lambda url='about:blank': _FakeTab())

    @property
    def stopped(self):
        return self._stopped


def _pair():
    return _FakeBrowser(), _FakeTab()


class LifecycleTests(unittest.TestCase):
    def test_async_failure_keeps_original_stage_after_cleanup(self):
        async def fail(*args):
            lifecycle.mark('page_processing')
            raise Exception('[js_timeout] PRIVATE_DETAIL')

        request = V1RequestBase(dict(cmd='request.get', url='https://example.com/PRIVATE_PATH',
                                     maxTimeout=10000))
        with patch.object(svc, '_validate_request_url'), patch.object(svc, 'HTTP_PROBE_FIRST', False), \
                patch.object(utils, 'get_browser', return_value=_pair()), \
                patch.object(svc, '_evil_logic_async', fail), \
                patch.object(utils, 'close_browser', side_effect=RuntimeError('PRIVATE_CLEANUP')), \
                self.assertLogs(level='WARNING') as logs:
            response = svc.controller_v1_endpoint(request)
        self.assertEqual(response.status, 'error')
        summary, = [line for line in logs.output if 'Browser lifecycle' in line]
        self.assertNotIn('PRIVATE', summary)
        self.assertIn('last_stage=page_processing', summary)
        self.assertIn('result=js_timeout', summary)
        self.assertIn('budget_ms=10000', summary)
        self.assertIn('cleanup_failed=True', summary)
        self.assertIn("'cleanup':", summary)
        self.assertNotIn('stages_ms', vars(response))

    def test_timings_survive_loop_handoff_and_reset(self):
        async def work():
            lifecycle.mark('response')

        with patch.object(lifecycle, 'monotonic', side_effect=[0, 1, 3, 4, 7]):
            with lifecycle.track() as trace:
                lifecycle.mark('browser_start')
                utils.run_async(work())
                with lifecycle.cleanup():
                    pass
            lifecycle.mark('after_request')
        self.assertEqual(trace.elapsed, dict(validation=1, browser_start=2, response=1, cleanup=3))
        self.assertEqual(trace.stage, 'response')

    def test_zero_timeout_is_not_an_unlimited_wait(self):
        async def work():
            return 'unexpected'

        with self.assertRaises(TimeoutError):
            utils.run_async(work(), timeout=0)


class BrowserCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_failure_records_failure_without_leaking_detail(self):
        browser = _FakeBrowser(close_side_effect=RuntimeError('PRIVATE_DETAIL'))
        with lifecycle.track() as trace, self.assertLogs(level='WARNING') as logs:
            await utils.close_browser(browser)
        self.assertTrue(trace.cleanup_failed)
        self.assertNotIn('PRIVATE_DETAIL', str(logs.output))
        browser.close.assert_awaited_once()
