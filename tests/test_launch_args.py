import os
import unittest
from unittest import mock
from unittest.mock import AsyncMock

import utils


class GetBrowserLaunchOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def _capture(self, env=None, proxy=None):
        browser = mock.Mock()
        browser.start = AsyncMock()
        browser.main_tab = object()
        with mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch.object(utils, 'get_config_headless', return_value=True), \
                mock.patch.object(utils, 'EngineBrowser', return_value=browser) as ctor:
            result, tab = await utils.get_browser(proxy)
        self.assertIs(result, browser)
        self.assertIs(tab, browser.main_tab)
        return ctor.call_args.kwargs

    async def test_headless_is_passed(self):
        self.assertTrue((await self._capture())['headless'])

    async def test_lang_maps_to_locale(self):
        kwargs = await self._capture(env={'LANG': 'en_US.UTF-8'})
        self.assertEqual(kwargs['launch_options']['locale'], 'en_US.UTF-8')

    async def test_no_lang_omits_locale(self):
        self.assertNotIn('locale', (await self._capture())['launch_options'])

    async def test_proxy_maps_credentials_to_playwright_dict(self):
        proxy = {'url': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'}
        kwargs = await self._capture(proxy=proxy)
        self.assertEqual(kwargs['launch_options']['proxy'], {
            'server': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'})

    async def test_no_proxy_adds_no_proxy_option(self):
        self.assertNotIn('proxy', (await self._capture())['launch_options'])

    async def test_ignore_certificate_errors_maps_to_context_option(self):
        kwargs = await self._capture(env={'IGNORE_CERTIFICATE_ERRORS': 'true'})
        self.assertTrue(kwargs['context_options']['ignore_https_errors'])

    async def test_main_world_eval_enabled(self):
        self.assertTrue((await self._capture())['launch_options']['main_world_eval'])

    def test_chrome_only_helpers_are_gone(self):
        self.assertFalse(hasattr(utils, 'create_proxy_extension'))
