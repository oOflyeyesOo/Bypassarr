import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

import utils


class GetBrowserLaunchOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def _capture(self, env=None, proxy=None, exit_geo=None):
        browser = mock.Mock()
        browser.start = AsyncMock()
        browser.main_tab = object()
        with mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch.object(utils, 'get_config_headless', return_value=True), \
                mock.patch.object(utils, '_pinned_exit_geo', return_value=exit_geo) as self._exit_geo_mock, \
                mock.patch.object(utils, '_fingerprint_path',
                                  return_value=Path(tempfile.gettempdir()) / 'bypassarr-test-fingerprint.json'), \
                mock.patch.object(utils, '_generate_fingerprint', return_value={}), \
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

    async def test_firefox_tuning_prefs(self):
        prefs = (await self._capture())['launch_options']['firefox_user_prefs']
        self.assertFalse(prefs['dom.security.https_first'])
        self.assertFalse(prefs['browser.tabs.remote.useCrossOriginOpenerPolicy'])
        self.assertFalse(prefs['browser.tabs.remote.useCrossOriginEmbedderPolicy'])

    async def test_excludes_ublock_origin_addon(self):
        from camoucat import DefaultAddons
        kwargs = await self._capture()
        self.assertEqual(kwargs['launch_options']['exclude_addons'], [DefaultAddons.UBO])

    def test_chrome_only_helpers_are_gone(self):
        self.assertFalse(hasattr(utils, 'create_proxy_extension'))

    async def test_fingerprint_is_pinned(self):
        with mock.patch.object(utils, '_pinned_fingerprint', return_value={'fp': 1}):
            kwargs = await self._capture()
        self.assertEqual(kwargs['launch_options']['fingerprint'], {'fp': 1})

    async def test_proxy_geo_pins_exit_ip_and_locale(self):
        geo = {'ip': '203.0.113.10', 'timezone': 'Europe/Berlin',
               'locale': 'de-DE', 'latitude': 52.5, 'longitude': 13.4}
        kwargs = await self._capture(
            proxy={'url': 'http://proxy.example.com:8080'}, exit_geo=geo)
        self.assertEqual(kwargs['launch_options']['geoip'], '203.0.113.10')
        self.assertEqual(kwargs['launch_options']['locale'], 'de-DE')

    async def test_lang_wins_over_geo_locale_but_keeps_geoip(self):
        geo = {'ip': '203.0.113.10', 'locale': 'de-DE'}
        kwargs = await self._capture(
            env={'LANG': 'en_US.UTF-8'},
            proxy={'url': 'http://proxy.example.com:8080'}, exit_geo=geo)
        self.assertEqual(kwargs['launch_options']['locale'], 'en_US.UTF-8')
        self.assertEqual(kwargs['launch_options']['geoip'], '203.0.113.10')

    async def test_proxy_geo_lookup_failure_fails_open(self):
        kwargs = await self._capture(
            proxy={'url': 'http://proxy.example.com:8080'}, exit_geo=None)
        self.assertIs(kwargs['launch_options']['geoip'], False)
        self.assertNotIn('locale', kwargs['launch_options'])

    async def test_no_proxy_skips_geo_resolution(self):
        kwargs = await self._capture()
        self._exit_geo_mock.assert_not_called()
        self.assertNotIn('geoip', kwargs['launch_options'])

    async def test_geoip_env_disables_resolution(self):
        geo = {'ip': '203.0.113.10', 'locale': 'de-DE'}
        kwargs = await self._capture(
            env={'GEOIP': 'false'},
            proxy={'url': 'http://proxy.example.com:8080'}, exit_geo=geo)
        self._exit_geo_mock.assert_not_called()
        self.assertIs(kwargs['launch_options']['geoip'], False)
        self.assertNotIn('locale', kwargs['launch_options'])

    async def test_localhost_proxy_skips_geo_resolution(self):
        kwargs = await self._capture(
            proxy={'url': 'http://127.0.0.1:8080'},
            exit_geo={'ip': '203.0.113.10', 'locale': 'de-DE'})
        self._exit_geo_mock.assert_not_called()
        self.assertIs(kwargs['launch_options']['geoip'], False)
        self.assertNotIn('locale', kwargs['launch_options'])


class PinnedFingerprintTests(unittest.TestCase):
    def test_reuses_saved_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'fingerprint.json'
            path.write_text(json.dumps({'navigator': {'userAgent': 'pinned'}}))
            with mock.patch.object(utils, '_fingerprint_path', return_value=path):
                self.assertEqual(utils._pinned_fingerprint(),
                                 {'navigator': {'userAgent': 'pinned'}})
                self.assertEqual(utils._pinned_fingerprint(),
                                 {'navigator': {'userAgent': 'pinned'}})

    def test_generates_and_persists_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'fingerprint.json'
            with mock.patch.object(utils, '_fingerprint_path', return_value=path), \
                    mock.patch.object(utils, '_generate_fingerprint',
                                      return_value={'fp': 1}) as generate:
                self.assertEqual(utils._pinned_fingerprint(), {'fp': 1})
                self.assertEqual(utils._pinned_fingerprint(), {'fp': 1})
            generate.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), {'fp': 1})


class GeoLaunchOptionsTests(unittest.TestCase):
    def test_geo_dict_maps_ip_and_locale_without_lang(self):
        opts = utils._geo_launch_options(
            {'ip': '203.0.113.10', 'locale': 'de-DE'}, language=None)
        self.assertEqual(opts, {'geoip': '203.0.113.10', 'locale': 'de-DE'})

    def test_lang_wins_over_geo_locale(self):
        opts = utils._geo_launch_options(
            {'ip': '203.0.113.10', 'locale': 'de-DE'}, language='en_US.UTF-8')
        self.assertEqual(opts, {'geoip': '203.0.113.10'})

    def test_missing_geo_fails_open_with_geoip_false(self):
        self.assertEqual(utils._geo_launch_options(None, language=None),
                         {'geoip': False})

    def test_locale_only_geo_still_suppresses_auto_geoip(self):
        opts = utils._geo_launch_options({'locale': 'de-DE'}, language=None)
        self.assertEqual(opts, {'geoip': False, 'locale': 'de-DE'})


class PinnedExitGeoTests(unittest.TestCase):
    def setUp(self):
        utils._EXIT_GEO_CACHE.clear()
        self.addCleanup(utils._EXIT_GEO_CACHE.clear)

    def test_pinned_per_proxy_and_reused(self):
        geo = {'ip': '203.0.113.10', 'locale': 'de-DE', 'timezone': 'Europe/Berlin'}
        proxy = {'url': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'}
        with mock.patch.object(utils, '_resolve_exit_geo', return_value=dict(geo)) as resolve:
            self.assertEqual(utils._pinned_exit_geo(proxy), geo)
            self.assertEqual(utils._pinned_exit_geo(proxy), geo)
            resolve.assert_called_once_with(proxy)
            other = dict(proxy, url='http://other.example.com:8080')
            self.assertEqual(utils._pinned_exit_geo(other), geo)
            self.assertEqual(resolve.call_count, 2)

    def test_returned_dict_mutation_does_not_poison_cache(self):
        geo = {'ip': '203.0.113.10', 'locale': 'de-DE'}
        proxy = {'url': 'http://proxy.example.com:8080'}
        with mock.patch.object(utils, '_resolve_exit_geo', return_value=dict(geo)):
            utils._pinned_exit_geo(proxy)['locale'] = 'xx-XX'
            self.assertEqual(utils._pinned_exit_geo(proxy), geo)

    def test_failures_are_not_cached(self):
        geo = {'ip': '203.0.113.10', 'locale': 'de-DE'}
        proxy = {'url': 'http://proxy.example.com:8080'}
        with mock.patch.object(utils, '_resolve_exit_geo',
                               side_effect=[None, dict(geo)]) as resolve:
            self.assertIsNone(utils._pinned_exit_geo(proxy))
            self.assertEqual(utils._pinned_exit_geo(proxy), geo)
            self.assertEqual(resolve.call_count, 2)


class ResolveExitGeoTests(unittest.TestCase):
    def test_resolver_maps_exit_ip_through_proxy(self):
        fake = SimpleNamespace(
            locale=SimpleNamespace(language='de', script=None, region='DE'),
            timezone='Europe/Berlin', latitude=52.5, longitude=13.4)
        proxy = {'url': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'}
        with mock.patch('camoucore.ip.public_ip', return_value='203.0.113.10') as public_ip, \
                mock.patch('camoucore.geolocation.get_geolocation', return_value=fake) as get_geo:
            geo = utils._resolve_exit_geo(proxy)
        self.assertEqual(geo, {'ip': '203.0.113.10', 'timezone': 'Europe/Berlin',
                               'locale': 'de-DE', 'latitude': 52.5, 'longitude': 13.4})
        self.assertTrue(public_ip.call_args.args[0].startswith('http://u:p@proxy.example.com:8080'))
        get_geo.assert_called_once_with('203.0.113.10')

    def test_resolver_fails_open_on_lookup_error(self):
        with mock.patch('camoucore.ip.public_ip', side_effect=RuntimeError('boom')):
            self.assertIsNone(utils._resolve_exit_geo({'url': 'http://proxy.example.com:8080'}))
