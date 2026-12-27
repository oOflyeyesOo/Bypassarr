"""Tests for the bounded anonymous-GET response cache (src/flaresolverr_service.py).

Offline only: probe fetches and browser solves are mocked.
"""
import socket
import sys
import threading
import types
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import ChallengeResolutionT, V1RequestBase

URL = 'https://example.com/path?x=1'
ORIGIN = 'https://example.com:443'


def _probe_page(url=URL, status=200, body='<html><body>ok</body></html>',
                headers=None, cookies=None, final_url=None):
    headers = {} if headers is None else dict(headers)
    cookies = [] if cookies is None else list(cookies)
    return (status, body, headers, final_url or url, cookies)


def _challenge_result(url, status=200, cookies=None, html='<html>real</html>', message='Challenge not detected!'):
    return ChallengeResolutionT({
        'status': 'ok',
        'message': message,
        'result': {
            'url': url,
            'status': status,
            'cookies': cookies or [],
            'userAgent': 'FreshUA/1.0',
            'response': html,
        },
    })


class ResponseCacheTest(unittest.TestCase):
    def setUp(self):
        self._saved_probe_first = svc.HTTP_PROBE_FIRST
        self._saved_cache = dict(getattr(svc, 'response_cache', {}))
        self._saved_ttl = getattr(svc, 'RESPONSE_CACHE_TTL', 300)
        self._saved_max = getattr(svc, 'MAX_RESPONSE_CACHE_ENTRIES', 256)
        self._saved_max_bytes = getattr(svc, 'MAX_RESPONSE_CACHE_BODY_BYTES', 3 * 1024 * 1024)
        self._saved_cookie_cache = dict(svc.cookie_cache)
        svc.HTTP_PROBE_FIRST = True
        svc.response_cache.clear()
        svc.cookie_cache.clear()
        svc.RESPONSE_CACHE_TTL = 300
        svc.MAX_RESPONSE_CACHE_ENTRIES = 256
        svc.MAX_RESPONSE_CACHE_BODY_BYTES = 3 * 1024 * 1024
        self.solve_calls = []
        self.probe_calls = []
        self._dns = mock.patch(
            'socket.getaddrinfo',
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        self._dns.start()

    def tearDown(self):
        self._dns.stop()
        svc.HTTP_PROBE_FIRST = self._saved_probe_first
        svc.response_cache.clear()
        svc.response_cache.update(self._saved_cache)
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cookie_cache)
        svc.RESPONSE_CACHE_TTL = self._saved_ttl
        svc.MAX_RESPONSE_CACHE_ENTRIES = self._saved_max
        svc.MAX_RESPONSE_CACHE_BODY_BYTES = self._saved_max_bytes

    def get(self, **fields):
        fields.setdefault('cmd', 'request.get')
        fields.setdefault('url', URL)
        return svc._cmd_request_get(V1RequestBase(fields))

    def post(self, **fields):
        fields.setdefault('cmd', 'request.post')
        fields.setdefault('url', URL)
        fields.setdefault('postData', 'a=b')
        return svc._cmd_request_post(V1RequestBase(fields))

    def patch_probe(self, result=None, side_effect=None):
        def fake(*args, **kwargs):
            self.probe_calls.append(args[0] if args else kwargs.get('url'))
            if side_effect is not None:
                if isinstance(side_effect, Exception):
                    raise side_effect
                return side_effect(*args, **kwargs)
            return result
        return mock.patch.object(svc, '_probe_fetch_urllib', side_effect=fake)

    def patch_resolve(self, result=None, side_effect=None):
        def fake(req, method):
            self.solve_calls.append((method, req.url))
            if side_effect is not None:
                if isinstance(side_effect, Exception):
                    raise side_effect
                return side_effect(req, method)
            return result
        return mock.patch.object(svc, '_resolve_challenge', side_effect=fake)

    def assert_cached_response(self, res):
        self.assertEqual(res.status, 'ok')
        self.assertEqual(res.message, 'Challenge not detected! (cached response)')
        self.assertEqual(res.solution.status, 200)
        self.assertEqual(res.solution.response, '<html><body>ok</body></html>')

    def test_eligible_anonymous_get_caches_probe_result(self):
        probe = _probe_page()
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
            first = self.get()
            second = self.get()
        self.assertEqual(first.status, 'ok')
        self.assertEqual(first.solution.response, '<html><body>ok</body></html>')
        self.assertEqual(len(self.probe_calls), 1)
        self.assertEqual(self.solve_calls, [])
        self.assert_cached_response(second)

    def test_never_read_or_write_for_excluded_requests(self):
        probe = _probe_page()
        cases = [
            ('session', {'session': 's'}),
            ('proxy', {'proxy': {'url': 'http://proxy.local:8080'}}),
            ('cookies', {'cookies': [{'name': 'a', 'value': 'b'}]}),
            ('headers', {'headers': [{'name': 'X-Test', 'value': '1'}]}),
            ('userAgent', {'userAgent': 'UA/1.0'}),
            ('returnScreenshot', {'returnScreenshot': True}),
            ('waitInSeconds', {'waitInSeconds': 1}),
            ('tabs_till_verify', {'tabs_till_verify': 2}),
            ('returnOnlyCookies', {'returnOnlyCookies': True}),
        ]
        for name, extra in cases:
            with self.subTest(field=name):
                svc.response_cache.clear()
                self.probe_calls = []
                self.solve_calls = []
                with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                        self.patch_probe(probe), self.patch_resolve(_challenge_result(URL, message='Challenge solved!')):
                    self.get()  # seed one valid cache entry
                    self.assertEqual(len(svc.response_cache), 1, name)
                    res = self.get(**extra)
                self.assertNotEqual(res.message, 'Challenge not detected! (cached response)', name)
                self.assertEqual(len(svc.response_cache), 1, name)
        # POST never reads/writes
        svc.response_cache.clear()
        self.probe_calls = []
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
            self.get()  # seed
            self.assertEqual(len(svc.response_cache), 1)
            self.probe_calls = []
            res = self.post()
            self.post()
        self.assertNotEqual(res.message, 'Challenge not detected! (cached response)')
        self.assertEqual(len(svc.response_cache), 1)
        self.assertEqual(self.probe_calls, [])

    def test_unadmitted_responses_not_cached(self):
        cases = [
            ('challenge_marker', _probe_page(body='<title>Just a moment...</title>')),
            ('cf_403', _probe_page(status=403, headers={'server': 'cloudflare', 'content-type': 'text/html'}, body='<html>blocked</html>')),
            ('status_429', _probe_page(status=429, headers={'server': 'cloudflare', 'content-type': 'text/html'}, body='<html>slow</html>')),
            ('status_503', _probe_page(status=503, headers={'server': 'cloudflare', 'content-type': 'text/html'}, body='<html>wait</html>')),
            ('non_200', _probe_page(status=404, headers={'content-type': 'text/html'}, body='<html>nope</html>')),
            ('oversized', _probe_page(body='x' * 64)),
            ('non_html_content_type', _probe_page(headers={'content-type': 'application/json'}, body='{"ok":true}')),
            ('empty_body', _probe_page(body='')),
        ]
        for name, probe in cases:
            with self.subTest(case=name):
                svc.response_cache.clear()
                self.probe_calls = []
                self.solve_calls = []
                saved_max = svc.MAX_RESPONSE_CACHE_BODY_BYTES
                if name == 'oversized':
                    svc.MAX_RESPONSE_CACHE_BODY_BYTES = 16
                try:
                    with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                            self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
                        self.get()
                finally:
                    svc.MAX_RESPONSE_CACHE_BODY_BYTES = saved_max
                self.assertEqual(len(svc.response_cache), 0, name)

    def test_ttl_expiry(self):
        probe = _probe_page()
        now = [1000.0]
        with mock.patch.object(svc.time, 'monotonic', side_effect=lambda: now[0]), \
                mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
            self.get()
            self.assertEqual(len(self.probe_calls), 1)
            now[0] += svc.RESPONSE_CACHE_TTL + 1
            res = self.get()
        self.assertEqual(len(self.probe_calls), 2)
        self.assertEqual(res.solution.response, '<html><body>ok</body></html>')

    def test_lru_eviction_and_size_cap(self):
        svc.MAX_RESPONSE_CACHE_ENTRIES = 2
        def probe_for(url):
            return _probe_page(url=url, final_url=url, body=f'<html>{url}</html>', headers={'content-type': 'text/html'})
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='UA/1.0'):
            for n in range(3):
                url = f'https://example.com/p{n}'
                with self.patch_probe(probe_for(url)), self.patch_resolve(_challenge_result(url)):
                    self.get(url=url)
            self.assertNotIn(svc._response_cache_key('https://example.com/p0'), svc.response_cache)
            self.assertIn(svc._response_cache_key('https://example.com/p1'), svc.response_cache)
            self.assertIn(svc._response_cache_key('https://example.com/p2'), svc.response_cache)

    def test_deep_copy_prevents_mutation(self):
        probe = _probe_page(headers={'content-type': 'text/html', 'x-arr': '1'})
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
            first = self.get()
        first.solution.headers.append('bad: x')
        second = self.get()
        self.assert_cached_response(second)
        # Cookies from probe responses must never be stored or replayed.
        self.assertEqual(second.solution.cookies, [])
        self.assertNotIn('bad: x', second.solution.headers)

    def test_redirect_target_revalidated(self):
        # probe_without_browser validates redirects; a private redirect must not be cached and must fall through.
        class _FakeResp:
            status_code = 302
            text = ''
            headers = {'Location': 'http://127.0.0.1/secret'}
            url = 'https://example.com/start'

            def iter_content(self, chunk_size=65536):
                return iter(())

            def close(self):
                pass

        class _FakeSession:
            def __init__(self):
                self.cookies = mock.Mock()
                self.trust_env = True

            def get(self, url, **kwargs):
                return _FakeResp()

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'), \
                self.patch_resolve(_challenge_result('https://example.com/start')):
            res = self.get(url='https://example.com/start')
        self.assertEqual(len(svc.response_cache), 0)
        self.assertEqual(len(self.solve_calls), 1)
        self.assertNotIn('cached response', res.message)

    def test_stale_solve_failure_pops_url_entry(self):
        probe = _probe_page()
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
            self.get()
        self.assertEqual(len(svc.response_cache), 1)
        # Force a path that goes to solve: make cache read miss by TTL? no, we want to test pop on stale solve.
        # Simulate: entry exists but we take solve path (e.g. cookie-only not set, response cache rechecked inside lock; we need to bypass response cache hit).
        # We'll seed directly and then call with a request that is not response-cache-eligible? No, ineligible won't pop.
        # Instead, disable probe-first so no probe, seed a stale entry, then make solve fail and ensure pop happens.
        svc.HTTP_PROBE_FIRST = False
        svc.response_cache.clear()
        # seed an entry manually
        svc._cache_response(URL, _probe_page(), 'UA/1.0')
        self.assertEqual(len(svc.response_cache), 1)
        failed = _challenge_result(URL, status=403, message='Challenge detected but could not be solved!')
        failed.status = 'error'
        with mock.patch.object(svc.utils, 'get_user_agent', return_value='UA/1.0'), \
                self.patch_resolve(failed):
            res = self.get()
        self.assertEqual(res.status, 'error')
        self.assertEqual(len(svc.response_cache), 0)

    def test_hit_miss_counters_and_message(self):
        probe = _probe_page()
        with mock.patch.object(svc, '_metrics', dict(svc._metrics)), \
                mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(probe), self.patch_resolve(_challenge_result(URL)):
            svc._metrics['response_cache_hits'] = 0
            svc._metrics['response_cache_misses'] = 0
            self.get()
            self.get()
            self.assertEqual(svc._metrics.get('response_cache_misses', 0), 1)
            self.assertEqual(svc._metrics.get('response_cache_hits', 0), 1)

    def test_ssrf_private_url_never_cached(self):
        # probe_without_browser will not be called because validation fails earlier? For GET, _validate_request_url is called.
        svc.HTTP_PROBE_FIRST = True
        with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                self.patch_probe(_probe_page(url='http://127.0.0.1/')), \
                self.patch_resolve(_challenge_result('http://127.0.0.1/')):
            with self.assertRaises(Exception):
                self.get(url='http://127.0.0.1/')
        self.assertEqual(len(svc.response_cache), 0)


if __name__ == '__main__':
    unittest.main()
