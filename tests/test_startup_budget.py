import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

import flaresolverr_service as svc
import sessions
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
    """EngineBrowser-shaped fake whose launch can be cancelled mid-start."""

    def __init__(self, headless=True, launch_options=None, context_options=None):
        self.headless = headless
        self.launch_options = launch_options or {}
        self.context_options = context_options or {}
        self.contexts = []
        self.version = 'Firefox/159.0'
        self.main_tab = _FakeTab()
        self.cookies = _FakeCookies()
        self._stopped = True
        self.close = AsyncMock()
        self.start = AsyncMock(side_effect=asyncio.CancelledError)

    @property
    def stopped(self):
        return self._stopped

    async def create_context(self, url='about:blank'):
        return _FakeTab()


class StartupTimeoutTests(unittest.TestCase):
    def test_failed_probe_does_not_restart_the_request_budget(self):
        req = V1RequestBase({'url': 'https://1.1.1.1/', 'maxTimeout': 10000})
        with patch.object(svc, 'HTTP_PROBE_FIRST', True), \
                patch.object(svc, '_probe_without_browser', return_value=None), \
                patch.object(svc, 'time') as clock, patch.object(svc, '_resolve_challenge') as solve:
            clock.monotonic.side_effect = [0, 11, 11]
            with self.assertRaisesRegex(Exception, 'budget exhausted'):
                svc._cmd_request_get(req)
            solve.assert_not_called()

    def test_stalled_launch_is_cancelled_for_all_paths(self):
        cancelled = []

        async def stall(proxy=None):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

        storage = sessions.SessionsStorage()
        with patch.object(svc, 'SESSIONS_STORAGE', storage), patch.object(utils, 'get_browser', stall):
            for session in (None, 'named'):
                req = V1RequestBase({'session': session, 'maxTimeout': 50})
                with self.assertRaisesRegex(Exception, 'Timeout after'):
                    svc._resolve_challenge(req, 'GET')
            with self.assertRaisesRegex(Exception, 'Session startup timed out'):
                svc._cmd_sessions_create(V1RequestBase({'maxTimeout': 50}))
        self.assertEqual(len(cancelled), 3)
        self.assertEqual(storage.session_ids(), [])

    def test_expired_deadline_does_not_start_browser(self):
        with patch.object(utils, 'get_browser') as launch:
            with self.assertRaises(TimeoutError):
                sessions.SessionsStorage().create('expired', deadline=time.monotonic() - 1)
            launch.assert_not_called()


class PartialLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_closes_partial_browser(self):
        proxy = dict(url='http://example.com:8080', username='test', password='test')
        fake = _FakeBrowser()
        with patch.object(utils, 'get_config_headless', return_value=False), \
                patch.object(utils, 'EngineBrowser', return_value=fake) as ctor, \
                patch.object(utils, 'close_browser', new_callable=AsyncMock) as close:
            with self.assertRaises(asyncio.CancelledError):
                await utils.get_browser(proxy)
            close.assert_awaited_once_with(fake)
        fake.start.assert_awaited_once()
        self.assertFalse(ctor.call_args.kwargs['headless'])
        self.assertEqual(ctor.call_args.kwargs['launch_options']['proxy'], {
            'server': 'http://example.com:8080', 'username': 'test', 'password': 'test'})
