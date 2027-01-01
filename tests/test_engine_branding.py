"""Offline tests for engine branding in versions, stats JSON and the dashboard."""

import os
import unittest
from unittest import mock

import flaresolverr
import flaresolverr_service as svc
import utils
from bottle_plugins.error_plugin import error_plugin
from bottle_plugins.logger_plugin import logger_plugin
from webtest import TestApp

_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))


def _app():
    global _PLUGINS_INSTALLED
    if not _PLUGINS_INSTALLED:
        flaresolverr.app.install(logger_plugin)
        flaresolverr.app.install(error_plugin)
        _PLUGINS_INSTALLED = True
    return TestApp(flaresolverr.app)


_PLUGINS_INSTALLED = False


class EngineVersionTests(unittest.TestCase):
    def test_engine_version_reports_camoucat_and_chrome_alias_matches(self):
        with mock.patch.object(utils, 'ENGINE_VERSION', None), \
                mock.patch('importlib.metadata.version', return_value='0.5.12'):
            self.assertEqual(utils.get_engine_version(), 'camoucat 0.5.12')
            self.assertEqual(utils.get_chrome_version(), utils.get_engine_version())


class StatsBrandingTests(unittest.TestCase):
    def test_stats_json_exposes_engine_truth_and_compat_key(self):
        with mock.patch.object(svc.utils, 'get_engine_version', return_value='camoucat 0.5.12'), \
                mock.patch.object(svc.utils, 'get_flaresolverr_version', return_value='3.13.0'):
            stats = svc.get_stats()
        self.assertEqual(stats['engine_version'], 'camoucat 0.5.12')
        self.assertEqual(stats['chrome_version'], 'camoucat 0.5.12')
        self.assertNotIn('nodriver_version', stats)
        self.assertEqual(stats['flaresolverr_version'], '3.13.0')

    def test_dashboard_labels_camoucat_engine_without_chrome_or_nodriver(self):
        with mock.patch.object(svc.utils, 'get_engine_version', return_value='camoucat 0.5.12'), \
                mock.patch.object(svc.utils, 'get_flaresolverr_version', return_value='3.13.0'):
            html = _app().get('/stats').text
            data = _app().get('/stats?format=json').json
        self.assertIn('Camoucat', html)
        self.assertIn('camoucat 0.5.12', html)
        self.assertNotIn('Chrome', html)
        self.assertNotIn('nodriver', html)
        self.assertEqual(data['engine_version'], 'camoucat 0.5.12')
        self.assertEqual(data['chrome_version'], 'camoucat 0.5.12')


class SmokeScriptBrandingTests(unittest.TestCase):
    def test_live_smoke_scripts_expect_firefox_user_agent(self):
        for name in ('tests.py', 'tests_sites.py'):
            path = os.path.join(_ROOT, 'src', name)
            with open(path, encoding='utf-8') as fh:
                text = fh.read()
            self.assertIn('assertIn("Firefox/",', text, name)
            self.assertNotIn('assertIn("Chrome/",', text, name)


if __name__ == '__main__':
    unittest.main()
