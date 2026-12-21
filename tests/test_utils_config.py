import os
import unittest
from unittest import mock

import utils


class EventLoopStartupTests(unittest.TestCase):
    def test_failed_thread_start_allows_retry(self):
        with mock.patch.object(utils, '_loop', None), \
                mock.patch.object(utils, '_loop_thread', None), \
                mock.patch.object(utils, 'asyncio') as aio, \
                mock.patch.object(utils, 'threading') as threads:
            first, second = mock.Mock(), mock.Mock()
            aio.new_event_loop.side_effect = [first, second]
            threads.Thread.return_value.start.side_effect = [RuntimeError, None]
            with self.assertRaises(RuntimeError):
                utils._ensure_event_loop()
            first.close.assert_called_once()
            self.assertIsNone(utils._loop)
            utils._ensure_event_loop()
            utils._ensure_event_loop()
            self.assertIs(utils._loop, second)
            self.assertEqual(threads.Thread.call_count, 2)


class UtilsConfigTests(unittest.TestCase):
    def test_get_config_log_html_default_false(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(utils.get_config_log_html())

    def test_get_config_log_html_env_overrides(self):
        with mock.patch.dict(os.environ, {'LOG_HTML': 'true'}, clear=True):
            self.assertTrue(utils.get_config_log_html())
        with mock.patch.dict(os.environ, {'LOG_HTML': 'TRUE'}, clear=True):
            self.assertTrue(utils.get_config_log_html())
        with mock.patch.dict(os.environ, {'LOG_HTML': 'false'}, clear=True):
            self.assertFalse(utils.get_config_log_html())
        with mock.patch.dict(os.environ, {'LOG_HTML': '1'}, clear=True):
            self.assertFalse(utils.get_config_log_html())

    def test_get_config_headless_default_true(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(utils.get_config_headless())

    def test_get_config_headless_env_overrides(self):
        with mock.patch.dict(os.environ, {'HEADLESS': 'false'}, clear=True):
            self.assertFalse(utils.get_config_headless())
        with mock.patch.dict(os.environ, {'HEADLESS': 'FALSE'}, clear=True):
            self.assertFalse(utils.get_config_headless())
        with mock.patch.dict(os.environ, {'HEADLESS': 'true'}, clear=True):
            self.assertTrue(utils.get_config_headless())
        with mock.patch.dict(os.environ, {'HEADLESS': '0'}, clear=True):
            self.assertFalse(utils.get_config_headless())

    def test_get_config_disable_media_default_false(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(utils.get_config_disable_media())

    def test_get_config_disable_media_env_overrides(self):
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'true'}, clear=True):
            self.assertTrue(utils.get_config_disable_media())
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'True'}, clear=True):
            self.assertTrue(utils.get_config_disable_media())
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'false'}, clear=True):
            self.assertFalse(utils.get_config_disable_media())
        with mock.patch.dict(os.environ, {'DISABLE_MEDIA': 'yes'}, clear=True):
            self.assertFalse(utils.get_config_disable_media())


class GetUserAgentTests(unittest.TestCase):
    def setUp(self):
        self._orig_ua = utils.USER_AGENT
        utils.USER_AGENT = None

    def tearDown(self):
        utils.USER_AGENT = self._orig_ua

    def test_prefers_browser_get_version_and_strips_headless(self):
        browser = object()
        tab = mock.MagicMock()
        tab.send.return_value = 'send_coro'

        def _fake_run(coro, timeout=None):
            if coro == 'browser_coro':
                self.assertEqual(timeout, 60)
                return browser, tab
            if coro == 'send_coro':
                return ('1.3', 'Chrome/159.0', 'rev', 'Mozilla/5.0 HeadlessChrome/159.0', 'V8')
            return None

        close_mock = mock.Mock(return_value='close_coro')
        with mock.patch.object(utils, 'get_browser', new=lambda: 'browser_coro'), \
                mock.patch.object(utils, 'close_browser', new=close_mock), \
                mock.patch.object(utils, 'run_async', side_effect=_fake_run):
            ua = utils.get_user_agent()

        self.assertEqual(ua, 'Mozilla/5.0 Chrome/159.0')
        tab.evaluate.assert_not_called()
        close_mock.assert_called_once_with(browser)

    def test_falls_back_to_navigator_user_agent_on_cdp_error(self):
        browser = object()
        tab = mock.MagicMock()
        tab.send.return_value = 'send_coro'
        tab.evaluate.return_value = 'eval_coro'

        def _fake_run(coro, timeout=None):
            if coro == 'browser_coro':
                return browser, tab
            if coro == 'send_coro':
                raise RuntimeError('cdp unsupported')
            if coro == 'eval_coro':
                return 'Mozilla/5.0 HeadlessChrome/158.0'
            return None

        close_mock = mock.Mock(return_value='close_coro')
        with mock.patch.object(utils, 'get_browser', new=lambda: 'browser_coro'), \
                mock.patch.object(utils, 'close_browser', new=close_mock), \
                mock.patch.object(utils, 'run_async', side_effect=_fake_run):
            ua = utils.get_user_agent()

        self.assertEqual(ua, 'Mozilla/5.0 Chrome/158.0')
        tab.evaluate.assert_called_once_with('navigator.userAgent')
        close_mock.assert_called_once_with(browser)

    def test_get_browser_error_is_not_masked_by_unbound_local(self):
        with mock.patch.object(utils, 'get_browser', new=lambda: 'browser_coro'), \
                mock.patch.object(utils, 'run_async', side_effect=RuntimeError('launch boom')):
            with self.assertRaises(Exception) as ctx:
                utils.get_user_agent()
        self.assertIn('launch boom', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
