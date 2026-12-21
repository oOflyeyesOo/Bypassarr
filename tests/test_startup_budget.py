import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

import flaresolverr_service as svc
import sessions
import utils
from dtos import V1RequestBase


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
    async def test_cancellation_closes_partial_browser_and_cleans_proxy_files(self):
        proxy = dict(url='http://example.com:8080', username='test', password='test')
        with patch.object(utils, 'get_config_headless', return_value=False), \
                patch.object(utils, 'get_chrome_exe_path', return_value='/chrome'), \
                patch.object(utils, 'create_proxy_extension', return_value='fake-dir'), \
                patch.object(utils.shutil, 'rmtree') as remove, \
                patch.object(utils.nodriver, 'Config'), patch.object(utils.nodriver, 'Browser') as factory, \
                patch.object(utils, 'close_browser') as close:
            factory.return_value.start = AsyncMock(side_effect=asyncio.CancelledError)
            with self.assertRaises(asyncio.CancelledError):
                await utils.get_browser(proxy)
            close.assert_awaited_once_with(factory.return_value)
            remove.assert_called_once_with('fake-dir', ignore_errors=True)
