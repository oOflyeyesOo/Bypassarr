"""Tests for the opt-in no-browser HTTP probe (src/flaresolverr_service.py).

Rules under test:

  * a plain 200 page with no challenge markers may skip the browser;
  * a Cloudflare error status, challenge marker or cf-mitigated header
    always falls through to the real browser;
  * requests carrying identity, a session, a wait, a screenshot,
    cookie-only or tabs_till_verify never take the probe.
"""

import socket
import sys
import types
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class LooksLikeChallengeTests(unittest.TestCase):
    def test_plain_page_passes(self):
        self.assertFalse(svc._looks_like_challenge(
            200, '<html><body>hello</body></html>', {'server': 'nginx'}))

    def test_cloudflare_error_status_is_challenge(self):
        self.assertTrue(svc._looks_like_challenge(403, 'denied', {'server': 'cloudflare'}))

    def test_challenge_marker_in_body(self):
        self.assertTrue(svc._looks_like_challenge(
            200, '<title>Just a moment...</title>', {'server': 'cloudflare'}))

    def test_cf_mitigated_header(self):
        self.assertTrue(svc._looks_like_challenge(200, 'ok', {'cf-mitigated': 'challenge'}))

    def test_error_status_falls_through(self):
        self.assertTrue(svc._looks_like_challenge(404, 'not found', {}))


class ProbeAllowedTests(unittest.TestCase):
    def test_plain_get_allowed(self):
        self.assertTrue(svc._probe_allowed(V1RequestBase({'url': 'https://example.com'})))

    def test_identity_fields_block_probe(self):
        cases = ({'session': 's'}, {'proxy': {'url': 'http://p:8080'}},
                 {'cookies': [{'name': 'a', 'value': 'b'}]},
                 {'headers': [{'name': 'a', 'value': 'b'}]},
                 {'userAgent': 'ua'}, {'returnOnlyCookies': True},
                 {'returnScreenshot': True}, {'waitInSeconds': 1},
                 {'tabs_till_verify': 3})
        for case in cases:
            req = V1RequestBase({'url': 'https://example.com', **case})
            self.assertFalse(svc._probe_allowed(req), case)


class ProbeUrllibTests(unittest.TestCase):
    def test_reuse_does_not_retain_headers_or_disable_redirect_checks(self):
        import threading
        import urllib.request

        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.object(svc, '_new_probe_opener', wraps=svc._new_probe_opener) as build, \
                mock.patch('socket.getaddrinfo', return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]), \
                mock.patch.object(urllib.request.OpenerDirector, 'open') as send:
            response = send.return_value.__enter__.return_value
            response.read.return_value = b'ok'
            response.headers.get_content_charset.return_value = 'utf-8'
            svc._probe_fetch_urllib('https://example.com/', {'X-Test': 'first'}, 1)
            svc._probe_fetch_urllib('https://example.org/', {}, 1)
            build.assert_called_once()
            self.assertFalse(send.call_args.args[0].has_header('X-test'))
            handler = next(h for h in svc._probe_worker.opener.handlers
                           if isinstance(h, urllib.request.HTTPRedirectHandler))
            with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
                with self.assertRaisesRegex(Exception, 'invalid_url'):
                    handler.redirect_request(None, None, 302, '', {}, 'http://localhost/')


class ProbeCurlCffiTests(unittest.TestCase):
    def test_uses_curl_cffi_when_installed_and_validates_redirects(self):
        calls = []

        class _FakeHeaders(dict):
            def get_list(self, name):
                return ['cf_clearance=abc; Path=/; Secure'] if name == 'set-cookie' else []

        class _FakeResp:
            def __init__(self, status_code, text, headers, url):
                self.status_code = status_code
                self.text = text
                self.headers = _FakeHeaders(headers)
                self.url = url

        def _fake_get(url, **kwargs):
            calls.append((url, kwargs))
            if len(calls) == 1:
                return _FakeResp(302, '', {'Location': 'https://example.com/final'}, url)
            return _FakeResp(200, '<html>ok</html>', {'server': 'nginx'}, url)

        fake_requests = types.SimpleNamespace(get=_fake_get)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, '_validate_request_url') as mock_validate, \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            res = svc._probe_without_browser(V1RequestBase({'url': 'https://example.com/start'}))

        self.assertIsNotNone(res)
        self.assertEqual(res.solution.status, 200)
        self.assertEqual(res.solution.url, 'https://example.com/final')
        self.assertEqual(res.solution.cookies[0]['name'], 'cf_clearance')
        self.assertEqual(
            [call.args[0] for call in mock_validate.call_args_list],
            ['https://example.com/start', 'https://example.com/final'])
        self.assertEqual(calls[0][1]['impersonate'], 'firefox')
        self.assertFalse(calls[0][1]['allow_redirects'])

    def test_probe_impersonation_matches_firefox_engine(self):
        self.assertEqual(svc.HTTP_PROBE_IMPERSONATE, 'firefox')
        try:
            from curl_cffi.requests.impersonate import BrowserTypeLiteral
        except ImportError:
            return
        import typing
        self.assertIn(svc.HTTP_PROBE_IMPERSONATE, typing.get_args(BrowserTypeLiteral))

    def test_curl_cffi_blocks_private_redirect(self):
        class _FakeResp:
            status_code = 302
            text = ''
            headers = {'Location': 'http://127.0.0.1/secret'}
            url = 'https://example.com/start'

        fake_requests = types.SimpleNamespace(get=lambda url, **kwargs: _FakeResp())
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch('socket.getaddrinfo', return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]), \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            res = svc._probe_without_browser(V1RequestBase({'url': 'https://example.com/start'}))

        self.assertIsNone(res)

    def test_falls_back_to_urllib_when_curl_cffi_missing(self):
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc, '_probe_fetch_urllib', return_value=(
                    200, '<html>urllib ok</html>', {'server': 'nginx'}, 'https://example.com/', []
                )) as mock_urllib, \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            res = svc._probe_without_browser(V1RequestBase({'url': 'https://example.com/'}))

        self.assertIsNotNone(res)
        self.assertEqual(res.solution.response, '<html>urllib ok</html>')
        mock_urllib.assert_called_once()


class ProbeInitialUrlValidationTests(unittest.TestCase):
    _PRIVATE_HOSTS = ('probe-private.example', 'probe-curl-private.example')

    def setUp(self):
        for host in self._PRIVATE_HOSTS:
            svc._DNS_CACHE.pop(host, None)
            self.addCleanup(svc._DNS_CACHE.pop, host, None)

    @staticmethod
    def _private_getaddrinfo(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.9', 0))]

    def test_urllib_probe_rejects_private_resolving_initial_url(self):
        with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch('socket.getaddrinfo', side_effect=self._private_getaddrinfo), \
                mock.patch.object(svc, '_new_probe_opener') as build_opener:
            with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                svc._probe_fetch_urllib('https://probe-private.example/', {}, 1)
        build_opener.assert_not_called()

    def test_curl_cffi_probe_rejects_private_resolving_initial_url(self):
        calls = []
        fake_requests = types.SimpleNamespace(get=lambda url, **kwargs: calls.append(url))
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch('socket.getaddrinfo', side_effect=self._private_getaddrinfo):
            with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                svc._probe_fetch_curl_cffi('https://probe-curl-private.example/', {}, 1)
        self.assertEqual(calls, [])

    def test_probes_reject_private_ip_literal_initial_url(self):
        with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                svc._probe_fetch_urllib('http://127.0.0.1:8191/', {}, 1)
            with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                svc._probe_fetch_curl_cffi('http://127.0.0.1:8191/', {}, 1)

    def test_resolve_probe_pin_checks_mixed_and_formats_ipv6(self):
        import socket
        with mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            self.assertIsNone(svc._resolve_probe_pin('https://93.184.216.34/'))
            with mock.patch('socket.getaddrinfo', return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.1', 443)),
            ]):
                with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                    svc._resolve_probe_pin('https://mixed.example/')
            with mock.patch('socket.getaddrinfo', return_value=[
                (socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2606:2800:220:1:248:1893:25c8:1946', 443, 0, 0)),
            ]):
                self.assertEqual(
                    svc._resolve_probe_pin('https://ipv6.example/'),
                    ('ipv6.example', 443, '[2606:2800:220:1:248:1893:25c8:1946]'),
                )

    def test_curl_cffi_probe_pins_and_unpins_resolve(self):
        import socket
        setopt_calls = []

        class FakeCurlOpt:
            RESOLVE = 10203

        class FakeCurl:
            def setopt(self, opt, value):
                setopt_calls.append((opt, list(value)))

        class FakeResp:
            status_code = 200
            headers = {'content-type': 'text/html'}
            url = 'https://pinned.example/'
            text = '<html>ok</html>'

            def iter_content(self, chunk_size=65536):
                return [b'<html>ok</html>']

            def close(self):
                pass

        class FakeSession:
            def __init__(self):
                self.curl = FakeCurl()
                self.cookies = types.SimpleNamespace(clear=lambda: None)

            def get(self, url, **kwargs):
                return FakeResp()

        fake_requests = types.SimpleNamespace(Session=FakeSession, get=None)
        fake_pkg = types.SimpleNamespace(requests=fake_requests, CurlOpt=FakeCurlOpt)
        if hasattr(svc._probe_worker, 'cffi_session'):
            delattr(svc._probe_worker, 'cffi_session')
        with mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch('socket.getaddrinfo', return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443)),
                ]):
            status, body, *_ = svc._probe_fetch_curl_cffi('https://pinned.example/', {}, 2)
        if hasattr(svc._probe_worker, 'cffi_session'):
            delattr(svc._probe_worker, 'cffi_session')
        self.assertEqual(status, 200)
        self.assertEqual(body, '<html>ok</html>')
        self.assertEqual(setopt_calls, [
            (10203, ['+pinned.example:443:93.184.216.34']),
            (10203, ['-pinned.example:443']),
        ])


class SpaShellAndReplayTests(unittest.TestCase):
    def test_detects_empty_spa_root_shell(self):
        html = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
        self.assertTrue(svc._looks_like_spa_shell(html, {'content-type': 'text/html; charset=utf-8'}))

    def test_ignores_non_html_content(self):
        xml = '<rss><script>x</script><div id="root"></div></rss>'
        self.assertFalse(svc._looks_like_spa_shell(xml, {'content-type': 'application/xml'}))

    def test_allows_rendered_html_with_text(self):
        content = ' '.join(['rendered'] * 40)
        html = f'<html><body><div id="root"><p>{content}</p></div><script src="/app.js"></script></body></html>'
        self.assertFalse(svc._looks_like_spa_shell(html, {'content-type': 'text/html'}))

    def test_clearance_replay_false_suppresses_cached_cookie_in_probe(self):
        with mock.patch.object(svc, 'CLEARANCE_REPLAY', False), \
                mock.patch.object(svc, '_cached_clearance_header', return_value='cf_clearance=secret') as mock_hdr, \
                mock.patch.object(svc, '_probe_fetch_urllib', return_value=(
                    200, '<html>ok</html>', {'server': 'nginx'}, 'https://example.com/', []
                )), \
                mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            res = svc._probe_without_browser(V1RequestBase({'url': 'https://example.com/'}))
        self.assertIsNotNone(res)
        self.assertNotIsInstance(res, svc._CredentialedProbeResponse)
        mock_hdr.assert_not_called()

    def test_probe_remaining_rejects_exhausted_deadline(self):
        import time
        with self.assertRaises(TimeoutError):
            svc._probe_remaining(time.monotonic() - 0.1)


if __name__ == '__main__':
    unittest.main()
