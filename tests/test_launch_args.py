import os
import unittest
from unittest import mock
from unittest.mock import AsyncMock

import utils


class GetBrowserLaunchArgsTests(unittest.IsolatedAsyncioTestCase):
    async def _capture_args(self, env=None, proxy=None):
        env = {} if env is None else env
        config = mock.Mock()
        browser = mock.Mock()
        browser.start = AsyncMock()
        browser.main_tab = object()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(utils, 'get_config_headless', return_value=True), \
                mock.patch.object(utils, 'get_chrome_exe_path', return_value='/chrome'), \
                mock.patch.object(utils, 'start_xvfb_display'), \
                mock.patch.object(utils.nodriver, 'Config', return_value=config) as cfg, \
                mock.patch.object(utils.nodriver, 'Browser', return_value=browser):
            result_browser, tab = await utils.get_browser(proxy)
        self.assertIs (result_browser, browser)
        self.assertIs(tab, browser.main_tab)
        return cfg.call_args.kwargs['browser_args']

    async def test_window_position_is_set_for_deterministic_geometry(self):
        args = await self._capture_args(env={})
        self.assertIn('--window-size=1920,1080', args)
        self.assertIn('--window-position=0,0', args)
        # position should sit next to size for clarity/determinism
        size_idx = args.index('--window-size=1920,1080')
        self.assertEqual(args[size_idx + 1], '--window-position=0,0')

    async def test_lang_adds_accept_lang_and_ui_lang(self):
        args = await self._capture_args(env={'LANG': 'en_US.UTF-8'})
        self.assertIn('--accept-lang=en_US.UTF-8', args)
        self.assertIn('--lang=en_US.UTF-8', args)

    async def test_lang_unset_omits_locale_args(self):
        args = await self._capture_args(env={})
        self.assertFalse(any(a.startswith('--accept-lang=') for a in args))
        self.assertFalse(any(a.startswith('--lang=') for a in args))

    async def test_authenticated_proxy_disables_extension_and_lna_checks_once(self):
        proxy = {'url': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'}
        with mock.patch.object(utils, 'create_proxy_extension', return_value='/tmp/ext'), \
                mock.patch.object(utils.shutil, 'rmtree'):
            args = await self._capture_args(env={}, proxy=proxy)
        disable_features = [a for a in args if a.startswith('--disable-features=')]
        self.assertEqual(len(disable_features), 1)
        value = disable_features[0].split('=', 1)[1]
        features = value.split(',')
        self.assertIn('DisableLoadExtensionCommandLineSwitch', features)
        self.assertIn('LocalNetworkAccessChecks', features)
        # no duplicate feature names
        self.assertEqual(len(features), len(set(features)))

    async def test_no_proxy_has_no_disable_features_arg(self):
        args = await self._capture_args(env={})
        disable_features = [a for a in args if a.startswith('--disable-features=')]
        self.assertEqual(disable_features, [])


if __name__ == '__main__':
    unittest.main()
