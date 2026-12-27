import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase, V1ResponseBase, ChallengeResolutionResultT, STATUS_OK


class ServiceBacklogTests(unittest.TestCase):
    def setUp(self):
        self._saved_cookie_cache = dict(svc.cookie_cache)
        self._saved_turnstile = dict(svc._turnstile_tokens)
        self._saved_turnstile_ttl = svc.TURNSTILE_CACHE_TTL
        self._saved_turnstile_max = svc.TURNSTILE_CACHE_MAX_ENTRIES
        self._saved_response_cache = dict(svc.response_cache)
        self._saved_http_probe_first = svc.HTTP_PROBE_FIRST
        self._saved_dns_cache = dict(getattr(svc, '_dns_cache', {}))
        self._saved_dns_ttl = getattr(svc, '_DNS_CACHE_TTL', 45)
        self._saved_cookie_file = getattr(svc, 'COOKIE_CACHE_FILE', None)
        svc.cookie_cache.clear()
        svc._turnstile_tokens.clear()
        svc.response_cache.clear()
        svc._dns_cache.clear()
        svc._probe_inflight.clear()
        svc.HTTP_PROBE_FIRST = True
        svc.TURNSTILE_CACHE_TTL = 240
        svc.TURNSTILE_CACHE_MAX_ENTRIES = 256
        svc.COOKIE_CACHE_FILE = None

    def tearDown(self):
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cookie_cache)
        svc._turnstile_tokens.clear()
        svc._turnstile_tokens.update(self._saved_turnstile)
        svc.TURNSTILE_CACHE_TTL = self._saved_turnstile_ttl
        svc.TURNSTILE_CACHE_MAX_ENTRIES = self._saved_turnstile_max
        svc.response_cache.clear()
        svc.response_cache.update(self._saved_response_cache)
        svc.HTTP_PROBE_FIRST = self._saved_http_probe_first
        svc._dns_cache.clear()
        svc._dns_cache.update(self._saved_dns_cache)
        svc._DNS_CACHE_TTL = self._saved_dns_ttl
        svc.COOKIE_CACHE_FILE = self._saved_cookie_file
        svc._probe_inflight.clear()

    def test_turnstile_cache_isolated_for_non_anonymous_request(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'session': 's1'})
        svc._turnstile_cache_put('sk', 'https://example.com/a', 'tok', req=req)
        self.assertIsNone(svc._turnstile_cache_get('sk', 'https://example.com/a', req=req))
        anon = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/'})
        svc._turnstile_cache_put('sk', 'https://example.com/a', 'tok2', req=anon)
        self.assertEqual(svc._turnstile_cache_get('sk', 'https://example.com/a', req=anon), 'tok2')

    def test_turnstile_cache_bounds(self):
        svc.TURNSTILE_CACHE_MAX_ENTRIES = 2
        anon = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/'})
        svc._turnstile_cache_put('k1', 'https://example.com/1', 't1', req=anon)
        svc._turnstile_cache_put('k2', 'https://example.com/2', 't2', req=anon)
        svc._turnstile_cache_put('k3', 'https://example.com/3', 't3', req=anon)
        self.assertIsNone(svc._turnstile_cache_get('k1', 'https://example.com/1', req=anon))
        self.assertEqual(svc._turnstile_cache_get('k2', 'https://example.com/2', req=anon), 't2')
        self.assertEqual(svc._turnstile_cache_get('k3', 'https://example.com/3', req=anon), 't3')

    def test_probe_singleflight_coalesces_concurrent_misses(self):
        url = 'https://example.com/path'
        calls = []
        started = threading.Event()
        release = threading.Event()

        def fake_probe(req):
            calls.append(req.url)
            started.set()
            release.wait(timeout=2)
            res = V1ResponseBase({})
            res.status = STATUS_OK
            res.message = 'Challenge not detected! (no browser needed)'
            r = ChallengeResolutionResultT({})
            r.url = url
            r.status = 200
            r.headers = ['content-type: text/html']
            r.response = '<html>ok</html>'
            r.cookies = []
            r.userAgent = 'UA'
            res.solution = r
            return res

        results = []
        errors = []
        dummy = mock.Mock()
        dummy.status = 'ok'
        dummy.message = 'ok'
        dummy.result = mock.Mock(status=200, cookies=[], userAgent='UA', response='<html></html>', url=url, headers=[])

        def worker():
            try:
                req = V1RequestBase({'cmd': 'request.get', 'url': url, 'maxTimeout': 60000})
                res = svc._cmd_request_get(req)
                results.append(res.message)
            except Exception as e:
                errors.append(e)

        with mock.patch.object(svc, '_validate_request_url'), \
             mock.patch.object(svc, '_response_cache_ua', return_value='UA'), \
             mock.patch.object(svc, '_probe_without_browser', side_effect=fake_probe), \
             mock.patch.object(svc, '_resolve_challenge', return_value=dummy):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            self.assertTrue(started.wait(timeout=2))
            t2.start()
            time.sleep(0.05)
            release.set()
            t1.join(timeout=2)
            t2.join(timeout=2)

        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 2)

    def test_dns_cache_skips_repeated_getaddrinfo_in_guard(self):
        svc._dns_cache.clear()
        with mock.patch('socket.getaddrinfo', return_value=[(2,1,6,'',('93.184.216.34',0))]) as gai:
            svc._assert_safe_hostname('example.com', 'invalid_url')
            svc._assert_safe_hostname('example.com', 'invalid_url')
        self.assertEqual(gai.call_count, 1)
        self.assertTrue(svc._dns_cache_host_known_safe('https://example.com/path'))

    def test_cookie_cache_disk_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'cookies.json')
            svc.COOKIE_CACHE_FILE = path
            svc.cookie_cache.clear()
            svc._cache_cookies('https://example.com/x', [
                {'name': 'cf_clearance', 'value': 'abc', 'domain': '.example.com', 'path': '/', 'expires': -1}
            ], 'UA1')
            self.assertTrue(os.path.exists(path))
            svc.cookie_cache.clear()
            svc._load_cookie_cache_from_disk()
            cached = svc._get_cached_cookies('https://example.com/other')
            self.assertIsNotNone(cached)
            self.assertEqual(cached['cookies'][0]['value'], 'abc')

    def test_cookie_cache_disk_rejects_expired(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'cookies.json')
            svc.COOKIE_CACHE_FILE = path
            payload = {
                'version': 1,
                'entries': [{
                    'origin': 'https://example.com:443',
                    'host': 'example.com',
                    'cookies': [{'name': 'cf_clearance', 'value': 'abc', 'domain': '.example.com'}],
                    'user_agent': 'UA1',
                    'expires_at': time.time() - 5,
                }]
            }
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(payload, f)
            svc.cookie_cache.clear()
            svc._load_cookie_cache_from_disk()
            self.assertIsNone(svc._get_cached_cookies('https://example.com/other'))

    def test_readiness_status_shape(self):
        st = svc.readiness_status()
        self.assertIsInstance(st, dict)
        for k in ('ready', 'event_loop_running', 'active_solves', 'max_concurrent_solves', 'warm_pool'):
            self.assertIn(k, st)
        self.assertIn('enabled', st['warm_pool'])
        self.assertIn('target', st['warm_pool'])
        self.assertIn('ready', st['warm_pool'])


if __name__ == '__main__':
    unittest.main()
