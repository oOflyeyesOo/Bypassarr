"""Tests for the opt-in cached-clearance HTTP replay fast path.

The replay flag applies both standalone and during the optional HTTP probe.
It sends a cached ``cf_clearance`` with its bound User-Agent over plain HTTP,
revalidates redirect targets, falls back to the browser on any challenge or
ambiguous response, and never sends a clearance across cookie boundaries.

Everything here is offline: curl_cffi fetches and browser solves are mocked.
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
CACHED_COOKIES = [
    {'name': 'cf_clearance', 'value': 'CACHED_VALUE', 'domain': '.example.com', 'path': '/'},
]


class ChallengeMarkerTests(unittest.TestCase):
    def test_generic_phrases_do_not_match_on_non_cloudflare_pages(self):
        body = '<html><body>' + ('please wait verify you are human error 1020 ' * 500) + '</body></html>'
        self.assertFalse(svc._looks_like_challenge(200, body, {'server': 'nginx'}))
        self.assertFalse(svc._looks_like_challenge(
            200, '<html><body>You have been blocked? No, just a normal page.</body></html>',
            {'server': 'nginx'}))

    def test_generic_phrases_match_in_title_or_cloudflare_context(self):
        self.assertTrue(svc._looks_like_challenge(
            200, '<html><head><title>Please wait</title></head><body>loading</body></html>',
            {'server': 'nginx'}))
        self.assertTrue(svc._looks_like_challenge(
            200, '<html><body>Verify you are human</body></html>', {'server': 'cloudflare'}))
        self.assertTrue(svc._looks_like_challenge(
            200, '<html><body>checking if the site connection is secure</body></html>',
            {'server': 'nginx'}))

    def test_clearance_rejection_only_on_definite_interstitials(self):
        self.assertFalse(svc._clearance_rejected(
            403, '<html>denied</html>', {'server': 'cloudflare'}))
        self.assertFalse(svc._clearance_rejected(500, '<html>oops</html>', {'server': 'nginx'}))
        self.assertTrue(svc._clearance_rejected(
            403, '<title>Just a moment...</title>', {'server': 'cloudflare'}))
        self.assertTrue(svc._clearance_rejected(
            200, '<html><body>please wait</body></html>', {'server': 'cloudflare'}))
        self.assertTrue(svc._clearance_rejected(
            200, '<html><title>Verify you are human</title></html>', {'server': 'nginx'}))


class CookieHeaderTests(unittest.TestCase):
    def test_path_matching(self):
        self.assertTrue(svc._cookie_path_matches('/', '/anything'))
        self.assertTrue(svc._cookie_path_matches('/admin', '/admin'))
        self.assertTrue(svc._cookie_path_matches('/admin', '/admin/panel'))
        self.assertFalse(svc._cookie_path_matches('/admin', '/administrator'))
        self.assertFalse(svc._cookie_path_matches('/admin', '/other'))

    def test_expiry(self):
        self.assertFalse(svc._cookie_expired({}, now=1000))
        self.assertFalse(svc._cookie_expired({'expires': -1}, now=1000))
        self.assertFalse(svc._cookie_expired({'expires': 2000}, now=1000))
        self.assertTrue(svc._cookie_expired({'expires': 999}, now=1000))
        self.assertTrue(svc._cookie_expired({'expires': 'not-a-number'}, now=1000))

    def test_host_domain_and_secure_matching(self):
        cookies = [
            {'name': 'cf_clearance', 'value': 'DOMAIN', 'domain': '.example.com', 'path': '/'},
            {'name': 'cf_clearance', 'value': 'HOST', 'domain': 'other.example.org', 'path': '/'},
        ]
        self.assertEqual(svc._cached_cookie_header('https://example.com/', cookies, now=1000),
                         'cf_clearance=DOMAIN')
        self.assertEqual(
            svc._cached_cookie_header('https://sub.example.com/', cookies, now=1000),
            'cf_clearance=DOMAIN')
        self.assertEqual(
            svc._cached_cookie_header('https://other.example.org/', cookies, now=1000),
            'cf_clearance=HOST')
        self.assertEqual(
            svc._cached_cookie_header('https://other.example.org/x', cookies, now=1000),
            'cf_clearance=HOST')
        self.assertEqual(
            svc._cached_cookie_header('https://sub.other.example.org/', cookies, now=1000),
            '')

        secure = [{'name': 'cf_clearance', 'value': 'S', 'domain': 'example.com', 'path': '/',
                   'secure': True}]
        self.assertEqual(svc._cached_cookie_header('http://example.com/', secure, now=1000), '')
        self.assertEqual(svc._cached_cookie_header('https://example.com/', secure, now=1000),
                         'cf_clearance=S')

    def test_origin_restriction_blocks_other_port_scheme_and_subdomain(self):
        cookies = [
            {'name': 'cf_clearance', 'value': 'V', 'domain': '.example.com', 'path': '/'},
        ]
        origin = 'https://example.com:443'
        self.assertEqual(
            svc._cached_cookie_header('https://example.com/x', cookies, now=1000, origin=origin),
            'cf_clearance=V')
        self.assertEqual(
            svc._cached_cookie_header('https://example.com:8443/x', cookies, now=1000,
                                      origin=origin), '')
        self.assertEqual(
            svc._cached_cookie_header('http://example.com/x', cookies, now=1000, origin=origin),
            '')
        self.assertEqual(
            svc._cached_cookie_header('https://sub.example.com/x', cookies, now=1000,
                                      origin=origin), '')

    def test_only_unexpired_matching_cf_clearance_is_sent(self):
        cookies = [
            {'name': 'session', 'value': 'private', 'domain': '.example.com', 'path': '/'},
            {'name': 'cf_clearance', 'value': 'OLD', 'domain': '.example.com', 'path': '/',
             'expires': 1},
            {'name': 'cf_clearance', 'value': 'ADMIN', 'domain': '.example.com', 'path': '/admin'},
            {'name': 'cf_clearance', 'value': 'ROOT', 'domain': '.example.com', 'path': '/',
             'expires': 5000},
        ]
        self.assertEqual(
            svc._cached_cookie_header('https://example.com/admin/x', cookies, now=1000),
            'cf_clearance=ADMIN; cf_clearance=ROOT')
        self.assertEqual(
            svc._cached_cookie_header('https://example.com/other', cookies, now=1000),
            'cf_clearance=ROOT')
        self.assertEqual(
            svc._cached_cookie_header('https://example.com/', cookies, now=6000), '')

    def test_rejects_malformed_or_injecting_cookies(self):
        bad = [
            [{'name': 'cf_clearance', 'value': 'a; b', 'domain': 'example.com', 'path': '/'}],
            [{'name': 'cf_clearance', 'value': 'a\r\nX: y', 'domain': 'example.com', 'path': '/'}],
            [{'name': 'cf_clearance\r\n', 'value': 'v', 'domain': 'example.com', 'path': '/'}],
            [{'name': 'cf_clearance', 'value': 123, 'domain': 'example.com', 'path': '/'}],
            [{'name': 'cf_clearance', 'value': 'v', 'domain': '', 'path': '/'}],
        ]
        for cookies in bad:
            self.assertEqual(
                svc._cached_cookie_header('https://example.com/', cookies, now=1000), '', cookies)
        self.assertEqual(
            svc._cached_cookie_header('ftp://example.com/', CACHED_COOKIES, now=1000), '')


class ClearanceReplayTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(svc, 'CLEARANCE_REPLAY', True))
        self._saved_probe_first = svc.HTTP_PROBE_FIRST
        self._saved_cookie_cache = dict(svc.cookie_cache)
        self._saved_response_cache = dict(svc.response_cache)
        svc.HTTP_PROBE_FIRST = True
        svc.cookie_cache.clear()
        svc.response_cache.clear()
        self._dns = mock.patch(
            'socket.getaddrinfo',
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        self._dns.start()

    def tearDown(self):
        self._dns.stop()
        svc.HTTP_PROBE_FIRST = self._saved_probe_first
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cookie_cache)
        svc.response_cache.clear()
        svc.response_cache.update(self._saved_response_cache)

    def seed(self, url=URL, cookies=None, user_agent='CachedUA/1.0'):
        svc._cache_cookies(url, cookies if cookies is not None else CACHED_COOKIES, user_agent)

    def req(self, **fields):
        fields.setdefault('cmd', 'request.get')
        fields.setdefault('url', URL)
        return V1RequestBase(fields)

    def test_replay_uses_cached_ua_and_cookie_and_returns_fresh_response(self):
        self.seed()
        fetch = mock.patch.object(
            svc, '_probe_fetch_curl_cffi',
            return_value=(200, '<html>REPLAYED</html>', {'server': 'nginx'}, URL,
                          ['session=fresh; Path=/']),
        )
        with fetch as fetch_mock, mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}):
            res = svc._probe_without_browser(self.req())

        self.assertIsNotNone(res)
        self.assertEqual(res.status, 'ok')
        self.assertEqual(res.message, 'Challenge not detected! (cached clearance)')
        self.assertEqual(res.solution.response, '<html>REPLAYED</html>')
        self.assertEqual(res.solution.userAgent, 'CachedUA/1.0')
        self.assertEqual(res.solution.cookies[0]['name'], 'session')
        args, kwargs = fetch_mock.call_args
        self.assertEqual(args[0], URL)
        self.assertEqual(args[1]['User-Agent'], 'CachedUA/1.0')
        self.assertEqual(kwargs['cookies'], CACHED_COOKIES)
        self.assertEqual(kwargs['cookie_origin'], 'https://example.com:443')

    def test_replay_rejects_challenge_and_pops_stale_clearance(self):
        self.seed()
        with mock.patch.object(
                svc, '_probe_fetch_curl_cffi',
                return_value=(403, '<title>Just a moment...</title>', {'server': 'cloudflare'},
                              URL, [])) as fetch_mock, \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}):
            res = svc._probe_without_browser(self.req())
        self.assertIsNone(res)
        self.assertIsNone(svc._get_cached_cookies(URL))
        # A rejected replay goes straight to the browser; no second plain fetch.
        fetch_mock.assert_called_once()

    def test_replay_generic_errors_preserve_cache_and_skip_second_probe(self):
        cases = (
            (404, '<html>not found</html>', {'server': 'nginx'}),
            (500, '<html>server error</html>', {'server': 'nginx'}),
            (200, '', {'server': 'nginx'}),
            (403, '<html>denied</html>', {'server': 'cloudflare'}),
        )
        for status, body, headers in cases:
            with self.subTest(status=status, body=body[:20]):
                svc.cookie_cache.clear()
                self.seed()
                with mock.patch.object(
                        svc, '_probe_fetch_curl_cffi',
                        return_value=(status, body, headers, URL, [])) as fetch_mock, \
                        mock.patch.object(svc, '_probe_fetch_urllib') as urllib_mock, \
                        mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}):
                    res = svc._probe_without_browser(self.req())
                self.assertIsNone(res)
                self.assertIsNotNone(svc._get_cached_cookies(URL))
                fetch_mock.assert_called_once()
                urllib_mock.assert_not_called()

    def test_replay_challenge_does_not_pop_replaced_entry(self):
        self.seed()
        origin, _ = svc._origin_and_host(URL)
        old_timestamp = svc._get_cached_cookies(URL)['timestamp']

        def fake_fetch(*args, **kwargs):
            # Simulate a concurrent browser solve replacing the entry.
            with svc._cache_lock:
                svc.cookie_cache[origin]['user_agent'] = 'NewUA/2.0'
                svc.cookie_cache[origin]['timestamp'] = old_timestamp + 1
            return (403, '<title>Just a moment...</title>', {'server': 'cloudflare'}, URL, [])

        with mock.patch.object(svc, '_probe_fetch_curl_cffi', side_effect=fake_fetch), \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}):
            res = svc._probe_without_browser(self.req())
        self.assertIsNone(res)
        cached = svc._get_cached_cookies(URL)
        self.assertIsNotNone(cached)
        self.assertEqual(cached['user_agent'], 'NewUA/2.0')

    def test_replay_transport_error_preserves_cache(self):
        self.seed()
        with mock.patch.object(svc, '_probe_fetch_curl_cffi',
                               side_effect=OSError('network down')) as fetch_mock, \
                mock.patch.object(svc, '_probe_fetch_urllib') as urllib_mock, \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}):
            res = svc._probe_without_browser(self.req())
        self.assertIsNone(res)
        self.assertIsNotNone(svc._get_cached_cookies(URL))
        fetch_mock.assert_called_once()
        urllib_mock.assert_not_called()

    def test_replay_skipped_when_curl_cffi_missing(self):
        self.seed()
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc, '_probe_fetch_curl_cffi') as curl_mock, \
                mock.patch.object(svc, '_probe_fetch_urllib', return_value=(
                    200, '<html>urllib</html>', {'server': 'nginx'}, URL, [])) as urllib_mock:
            res = svc._probe_without_browser(self.req())
        self.assertIsNotNone(res)
        self.assertEqual(res.message, 'Challenge not detected! (no browser needed)')
        curl_mock.assert_not_called()
        urllib_mock.assert_called_once()
        self.assertIsNotNone(svc._get_cached_cookies(URL))

    def test_cookie_header_is_recomputed_for_each_redirect_hop(self):
        calls = []

        class _FakeHeaders(dict):
            def get_list(self, name):
                return []

        class _FakeResp:
            def __init__(self, status_code, headers, url, text=''):
                self.status_code = status_code
                self.headers = _FakeHeaders(headers)
                self.url = url
                self.text = text
                self.encoding = 'utf-8'

            def iter_content(self, chunk_size=65536):
                if self.text:
                    yield self.text.encode('utf-8')

            def close(self):
                pass

        class _FakeSession:
            def __init__(self):
                self.cookies = mock.Mock()
                self.trust_env = True

            def get(self, url, **kwargs):
                calls.append((url, kwargs))
                if len(calls) == 1:
                    return _FakeResp(302, {'Location': 'https://other.example.net/final'}, url)
                return _FakeResp(200, {'server': 'nginx'}, url, '<html>ok</html>')

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg,
                                              'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', True), \
                mock.patch.object(svc, '_validate_request_url') as validate:
            status, body, headers, final_url, raw = svc._probe_fetch_curl_cffi(
                'https://example.com/start', {'User-Agent': 'UA'}, 1, cookies=CACHED_COOKIES)

        self.assertEqual(status, 200)
        self.assertEqual(final_url, 'https://other.example.net/final')
        validate.assert_called_once_with('https://other.example.net/final')
        self.assertEqual(calls[0][1]['headers'].get('Cookie'), 'cf_clearance=CACHED_VALUE')
        self.assertNotIn('Cookie', calls[1][1]['headers'])

    def test_credential_fetch_fails_closed_without_dns_pinning(self):
        calls = []

        class _FakeSession:
            def __init__(self):
                self.cookies = mock.Mock()
                self.trust_env = True

            def get(self, url, **kwargs):
                calls.append((url, kwargs))
                raise AssertionError('must not send credentials without pinning')

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg,
                                              'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            with self.assertRaisesRegex(Exception, 'DNS pinning unavailable'):
                svc._probe_fetch_curl_cffi(
                    'https://example.com/start', {'User-Agent': 'UA'}, 1,
                    cookies=CACHED_COOKIES, cookie_origin='https://example.com:443')
        self.assertEqual(calls, [])

    def test_credential_fetch_blocks_private_redirect_and_cleans_pin(self):
        calls = []
        RESOLVE = 10203

        class _FakeResp:
            status_code = 302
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
                self.curl_options = {}

            def get(self, url, **kwargs):
                calls.append((url, kwargs))
                return _FakeResp()

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_curl_opt = types.SimpleNamespace(RESOLVE=RESOLVE)
        fake_pkg = types.SimpleNamespace(requests=fake_requests, CurlOpt=fake_curl_opt)
        sessions = []

        def make_session():
            session = _FakeSession()
            sessions.append(session)
            return session

        fake_requests.Session = make_session
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg,
                                              'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch.object(svc, '_resolve_pinned_ips',
                                  return_value=('example.com', 443, ['93.184.216.34'])), \
                mock.patch.object(svc, '_validate_request_url',
                                  side_effect=Exception('[invalid_url] private')):
            with self.assertRaisesRegex(Exception, 'invalid_url'):
                svc._probe_fetch_curl_cffi(
                    'https://example.com/start', {'User-Agent': 'UA'}, 1,
                    cookies=CACHED_COOKIES, cookie_origin='https://example.com:443')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]['headers'].get('Cookie'), 'cf_clearance=CACHED_VALUE')
        self.assertEqual(sessions[0].curl_options, {})

    def test_probe_respects_replay_opt_out(self):
        self.seed()
        svc.CLEARANCE_REPLAY = False
        with mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                mock.patch.object(svc, '_cached_clearance_replay', return_value=None) as replay, \
                mock.patch.object(svc, '_probe_fetch_curl_cffi',
                                  return_value=(200, 'ok', {}, URL, [])) as fetch:
            svc._cmd_request_get(self.req())
        replay.assert_not_called()
        fetch.assert_called_once()
        self.assertNotIn('cookies', fetch.call_args.kwargs)
        self.assertNotIn('Cookie', fetch.call_args.args[1])

    def test_full_get_with_both_flags_disabled_never_uses_or_pops_cache(self):
        self.seed()
        svc.HTTP_PROBE_FIRST = False
        svc.CLEARANCE_REPLAY = False
        self.enterContext(mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}))
        browser_result = ChallengeResolutionT({
            'status': 'ok',
            'message': 'Challenge not detected!',
            'result': {
                'url': URL,
                'status': 200,
                'cookies': [],
                'userAgent': 'FreshUA/1.0',
                'response': '<html>BROWSER</html>',
            },
        })
        with mock.patch.object(svc, '_probe_fetch_curl_cffi') as fetch_mock, \
                mock.patch.object(svc, '_resolve_challenge',
                                  return_value=browser_result) as solve_mock:
            res = svc._cmd_request_get(self.req())
        self.assertEqual(res.solution.response, '<html>BROWSER</html>')
        fetch_mock.assert_not_called()
        solve_mock.assert_called_once()
        self.assertIsNotNone(svc._get_cached_cookies(URL))

    def test_full_get_uses_replay_skips_browser_and_counts_cache_hit(self):
        self.seed()
        browser = mock.patch.object(svc, '_resolve_challenge')
        before = svc._metrics['cache_hits']
        with mock.patch.object(
                svc, '_probe_fetch_curl_cffi',
                return_value=(200, '<html>FAST</html>', {'server': 'nginx'}, URL, [])), \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                browser as solve_mock:
            res = svc._cmd_request_get(self.req())
        solve_mock.assert_not_called()
        self.assertEqual(res.solution.response, '<html>FAST</html>')
        self.assertEqual(res.solution.userAgent, 'CachedUA/1.0')
        self.assertIn('cached clearance', res.message)
        svc.record_outcome(res, URL)
        self.assertEqual(svc._metrics['cache_hits'], before + 1)

    def test_credentialed_body_is_not_shared_as_anonymous_html(self):
        self.seed()
        with mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                mock.patch.object(svc, '_probe_fetch_curl_cffi',
                                  return_value=(200, '<html>private</html>', {}, URL, [])), \
                mock.patch.object(svc, '_cache_response') as cache:
            result = svc._cmd_request_get(self.req())
        self.assertEqual(result.solution.response, '<html>private</html>')
        cache.assert_not_called()

    def test_stale_replay_falls_back_to_browser_and_repopulates(self):
        self.seed()
        fresh_cookies = [
            {'name': 'cf_clearance', 'value': 'FRESH_VALUE', 'domain': '.example.com', 'path': '/'},
        ]
        browser_result = ChallengeResolutionT({
            'status': 'ok',
            'message': 'Challenge not detected!',
            'result': {
                'url': URL,
                'status': 200,
                'cookies': fresh_cookies,
                'userAgent': 'FreshUA/1.0',
                'response': '<html>BROWSER</html>',
            },
        })
        solve_calls = []

        def fake_solve(req, method):
            solve_calls.append(method)
            return browser_result

        with mock.patch.object(
                svc, '_probe_fetch_curl_cffi',
                return_value=(403, '<title>Just a moment...</title>', {'server': 'cloudflare'},
                              URL, [])), \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                mock.patch.object(svc, '_resolve_challenge', side_effect=fake_solve):
            res = svc._cmd_request_get(self.req())
        self.assertEqual(solve_calls, ['GET'])
        self.assertEqual(res.solution.response, '<html>BROWSER</html>')
        cached = svc._get_cached_cookies(URL)
        self.assertEqual(cached['cookies'][0]['value'], 'FRESH_VALUE')


class StandaloneClearanceReplayToggleTests(unittest.TestCase):
    def setUp(self):
        self._orig_cache = svc.cookie_cache.copy()
        svc.cookie_cache.clear()
        svc._cache_cookies(URL, CACHED_COOKIES, 'CachedUA/1.0')

    def tearDown(self):
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._orig_cache)

    def test_clearance_replay_runs_without_http_probe_first(self):
        with mock.patch.object(svc, 'HTTP_PROBE_FIRST', False), \
                mock.patch.object(svc, 'CLEARANCE_REPLAY', True), \
                mock.patch.object(
                    svc, '_probe_fetch_curl_cffi',
                    return_value=(200, '<html>REPLAYED</html>', {'server': 'cloudflare'},
                                  URL, [])), \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                mock.patch.object(svc, '_resolve_challenge') as mock_solve:
            res = svc._cmd_request_get(V1RequestBase({'cmd': 'request.get', 'url': URL, 'maxTimeout': 5000}))
        self.assertEqual(res.status, 'ok')
        self.assertEqual(res.solution.response, '<html>REPLAYED</html>')
        self.assertEqual(res.message, 'Challenge not detected! (cached clearance)')
        mock_solve.assert_not_called()

    def test_clearance_replay_rejected_falls_back_to_browser(self):
        browser_result = ChallengeResolutionT({
            'status': 'ok',
            'message': 'Challenge solved!',
            'result': {
                'url': URL,
                'status': 200,
                'cookies': [{'name': 'cf_clearance', 'value': 'NEW', 'domain': '.example.com', 'path': '/'}],
                'userAgent': 'FreshUA/1.0',
                'response': '<html>BROWSER</html>',
            },
        })
        with mock.patch.object(svc, 'HTTP_PROBE_FIRST', False), \
                mock.patch.object(svc, 'CLEARANCE_REPLAY', True), \
                mock.patch.object(
                    svc, '_probe_fetch_curl_cffi',
                    return_value=(403, '<title>Just a moment...</title>', {'server': 'cloudflare'},
                                  URL, [])), \
                mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                mock.patch.object(svc, '_resolve_challenge', return_value=browser_result) as mock_solve:
            res = svc._cmd_request_get(V1RequestBase({'cmd': 'request.get', 'url': URL, 'maxTimeout': 5000}))
        mock_solve.assert_called_once()
        self.assertEqual(res.solution.response, '<html>BROWSER</html>')


class SpaShellDetectionTests(unittest.TestCase):
    def test_detects_empty_react_root_shell(self):
        html = '<html><body><div id="root"></div><script src="/bundle.js"></script></body></html>'
        self.assertTrue(svc._looks_like_spa_shell(html, {'content-type': 'text/html; charset=utf-8'}))

    def test_detects_enable_javascript_phrase(self):
        html = '<html><body><noscript>You need to enable JavaScript to run this app.</noscript><script src="/app.js"></script></body></html>'
        self.assertTrue(svc._looks_like_spa_shell(html, {'content-type': 'text/html'}))

    def test_ignores_server_rendered_html_with_root_div(self):
        body_text = 'Search results for movies and series. ' * 10
        html = f'<html><body><div id="app">{body_text}</div><script src="/app.js"></script></body></html>'
        self.assertFalse(svc._looks_like_spa_shell(html, {'content-type': 'text/html'}))

    def test_ignores_xml_and_json_responses(self):
        payload = '<rss><div id="root"></div><script></script></rss>'
        self.assertFalse(svc._looks_like_spa_shell(payload, {'content-type': 'application/xml'}))
        self.assertFalse(svc._looks_like_spa_shell('{"ok":true}', {'content-type': 'application/json'}))

    def test_spa_replay_falls_back_to_browser_without_evicting_clearance(self):
        orig = svc.cookie_cache.copy()
        svc.cookie_cache.clear()
        svc._cache_cookies(URL, CACHED_COOKIES, 'CachedUA/1.0')
        try:
            spa_html = '<html><body><div id="__next"></div><script src="/_next/static/app.js"></script></body></html>'
            browser_result = ChallengeResolutionT({
                'status': 'ok',
                'message': 'Challenge not detected!',
                'result': {
                    'url': URL,
                    'status': 200,
                    'cookies': CACHED_COOKIES,
                    'userAgent': 'CachedUA/1.0',
                    'response': '<html><body>Rendered content</body></html>',
                },
            })
            with mock.patch.object(svc, 'HTTP_PROBE_FIRST', False), \
                    mock.patch.object(svc, 'CLEARANCE_REPLAY', True), \
                    mock.patch.object(
                        svc, '_probe_fetch_curl_cffi',
                        return_value=(200, spa_html, {'content-type': 'text/html'}, URL, [])), \
                    mock.patch.dict(sys.modules, {'curl_cffi': types.SimpleNamespace()}), \
                    mock.patch.object(svc, '_resolve_challenge', return_value=browser_result) as mock_solve:
                res = svc._cmd_request_get(V1RequestBase({'cmd': 'request.get', 'url': URL, 'maxTimeout': 5000}))
            mock_solve.assert_called_once()
            self.assertEqual(res.solution.response, '<html><body>Rendered content</body></html>')
            self.assertIsNotNone(svc._get_cached_cookies(URL))
        finally:
            svc.cookie_cache.clear()
            svc.cookie_cache.update(orig)


if __name__ == '__main__':
    unittest.main()
