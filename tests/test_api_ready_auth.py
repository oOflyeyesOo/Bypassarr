import json
import os
import unittest
from unittest import mock

from webtest import TestApp

import flaresolverr


class ApiReadyAuthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestApp(flaresolverr.app)

    def test_health_stays_open(self):
        class FakeRes:
            pass
        fake = FakeRes()
        fake.status = 'ok'
        with mock.patch.object(flaresolverr.flaresolverr_service, 'health_endpoint', return_value=fake):
            with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret'}, clear=False):
                res = self.client.get('/health')
        self.assertEqual(res.status_int, 200)

    def test_ready_returns_json_200_when_ready(self):
        with mock.patch.object(flaresolverr.flaresolverr_service, 'readiness_status', create=True, return_value={'ready': True, 'browser': 'ok'}) as m:
            res = self.client.get('/ready')
        self.assertEqual(res.status_int, 200)
        self.assertEqual(res.content_type.split(';')[0], 'application/json')
        self.assertEqual(res.json['ready'], True)
        m.assert_called_once_with()

    def test_ready_returns_503_when_not_ready(self):
        with mock.patch.object(flaresolverr.flaresolverr_service, 'readiness_status', create=True, return_value={'ready': False, 'reason': 'starting'}):
            res = self.client.get('/ready', expect_errors=True)
        self.assertEqual(res.status_int, 503)
        self.assertEqual(res.json['ready'], False)

    def test_ready_handles_non_dict_payload(self):
        with mock.patch.object(flaresolverr.flaresolverr_service, 'readiness_status', create=True, return_value=None):
            res = self.client.get('/ready', expect_errors=True)
        self.assertEqual(res.status_int, 503)
        self.assertEqual(res.json['ready'], False)

    def test_v1_requires_token_when_configured(self):
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret'}, clear=False):
            res = self.client.post_json('/v1', {'cmd': 'sessions.list'}, expect_errors=True)
        self.assertEqual(res.status_int, 401)
        self.assertEqual(res.json.get('message'), 'Unauthorized')
        self.assertNotIn('secret', res.text)

    def test_v1_accepts_bearer_token(self):
        class FakeRes:
            __error_500__ = False
        fake = FakeRes()
        fake.status = 'ok'
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret'}, clear=False):
            with mock.patch.object(flaresolverr.flaresolverr_service, 'controller_v1_endpoint', return_value=fake):
                with mock.patch.object(flaresolverr.flaresolverr_service, 'record_outcome'):
                    res = self.client.post_json('/v1', {'cmd': 'sessions.list'}, headers={'Authorization': 'Bearer secret'})
        self.assertEqual(res.status_int, 200)

    def test_v1_accepts_x_api_key(self):
        class FakeRes:
            __error_500__ = False
        fake = FakeRes()
        fake.status = 'ok'
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret'}, clear=False):
            with mock.patch.object(flaresolverr.flaresolverr_service, 'controller_v1_endpoint', return_value=fake):
                with mock.patch.object(flaresolverr.flaresolverr_service, 'record_outcome'):
                    res = self.client.post_json('/v1', {'cmd': 'sessions.list'}, headers={'X-API-Key': 'secret'})
        self.assertEqual(res.status_int, 200)

    def test_v1_open_when_token_unset(self):
        class FakeRes:
            __error_500__ = False
        fake = FakeRes()
        fake.status = 'ok'
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('BYPASSARR_API_TOKEN', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'controller_v1_endpoint', return_value=fake):
                with mock.patch.object(flaresolverr.flaresolverr_service, 'record_outcome'):
                    res = self.client.post_json('/v1', {'cmd': 'sessions.list'})
        self.assertEqual(res.status_int, 200)

    def test_stats_requires_token_when_configured(self):
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret'}, clear=False):
            res = self.client.get('/stats?format=json', expect_errors=True)
        self.assertEqual(res.status_int, 401)
        self.assertNotIn('secret', res.text)

    def test_ready_stays_open_when_token_configured(self):
        with mock.patch.dict(os.environ, {'BYPASSARR_API_TOKEN': 'secret'}, clear=False):
            with mock.patch.object(flaresolverr.flaresolverr_service, 'readiness_status', create=True, return_value={'ready': True}):
                res = self.client.get('/ready')
        self.assertEqual(res.status_int, 200)

    def test_stats_json_exposes_response_cache_counters(self):
        payload = {
            'uptime_seconds': 1, 'cache_size': 0, 'cache_ttl_seconds': 60,
            'max_concurrent': 0, 'active_solves': 0, 'peak_concurrent': 0,
            'requests': 0, 'cache_hits': 2, 'solved': 0, 'no_challenge': 0,
            'failed': 0, 'failure_reasons': {}, 'recent_failures': [],
            'chrome_version': 'c', 'nodriver_version': 'n', 'flaresolverr_version': 'f',
            'response_cache_hits': 7, 'response_cache_misses': 3,
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('BYPASSARR_API_TOKEN', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'get_stats', return_value=payload):
                res = self.client.get('/stats?format=json')
        self.assertEqual(res.status_int, 200)
        self.assertEqual(res.json['response_cache_hits'], 7)
        self.assertEqual(res.json['response_cache_misses'], 3)

    def test_stats_json_defaults_missing_response_cache_counters(self):
        payload = {
            'uptime_seconds': 1, 'cache_size': 0, 'cache_ttl_seconds': 60,
            'max_concurrent': 0, 'active_solves': 0, 'peak_concurrent': 0,
            'requests': 0, 'cache_hits': 0, 'solved': 0, 'no_challenge': 0,
            'failed': 0, 'failure_reasons': {}, 'recent_failures': [],
            'chrome_version': 'c', 'nodriver_version': 'n', 'flaresolverr_version': 'f',
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('BYPASSARR_API_TOKEN', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'get_stats', return_value=payload):
                res = self.client.get('/stats?format=json')
        self.assertEqual(res.json['response_cache_hits'], 0)
        self.assertEqual(res.json['response_cache_misses'], 0)

    def test_stats_html_shows_response_cache_counters(self):
        payload = {
            'uptime_seconds': 1, 'cache_size': 0, 'cache_ttl_seconds': 60,
            'max_concurrent': 0, 'active_solves': 0, 'peak_concurrent': 0,
            'requests': 0, 'cache_hits': 0, 'solved': 0, 'no_challenge': 0,
            'failed': 0, 'failure_reasons': {}, 'recent_failures': [],
            'chrome_version': 'c', 'nodriver_version': 'n', 'flaresolverr_version': 'f',
            'response_cache_hits': 5, 'response_cache_misses': 9,
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('BYPASSARR_API_TOKEN', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'get_stats', return_value=payload):
                res = self.client.get('/stats')
        self.assertEqual(res.status_int, 200)
        self.assertIn('Response cache hits', res.text)
        self.assertIn('Response cache misses', res.text)
        self.assertIn('>5<', res.text)
        self.assertIn('>9<', res.text)


class WaitressThreadsTests(unittest.TestCase):
    def test_default_threads_scales_with_max_concurrent_solves(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WAITRESS_THREADS', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'MAX_CONCURRENT_SOLVES', 3, create=True):
                self.assertEqual(flaresolverr._get_waitress_threads(), 16)

    def test_default_threads_floor(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WAITRESS_THREADS', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'MAX_CONCURRENT_SOLVES', 1, create=True):
                self.assertEqual(flaresolverr._get_waitress_threads(), 16)

    def test_default_threads_large(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WAITRESS_THREADS', None)
            with mock.patch.object(flaresolverr.flaresolverr_service, 'MAX_CONCURRENT_SOLVES', 10, create=True):
                self.assertEqual(flaresolverr._get_waitress_threads(), 40)

    def test_env_override(self):
        with mock.patch.dict(os.environ, {'WAITRESS_THREADS': '24'}, clear=False):
            self.assertEqual(flaresolverr._get_waitress_threads(), 24)

    def test_invalid_env_falls_back(self):
        with mock.patch.dict(os.environ, {'WAITRESS_THREADS': 'nope'}, clear=False):
            with mock.patch.object(flaresolverr.flaresolverr_service, 'MAX_CONCURRENT_SOLVES', 2, create=True):
                self.assertEqual(flaresolverr._get_waitress_threads(), 16)

    def test_non_positive_env_falls_back(self):
        with mock.patch.dict(os.environ, {'WAITRESS_THREADS': '0'}, clear=False):
            with mock.patch.object(flaresolverr.flaresolverr_service, 'MAX_CONCURRENT_SOLVES', 2, create=True):
                self.assertEqual(flaresolverr._get_waitress_threads(), 16)


if __name__ == '__main__':
    unittest.main()


