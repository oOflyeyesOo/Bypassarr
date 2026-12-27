"""Tests for the opt-in no-browser HTTP probe (src/flaresolverr_service.py).

Rules under test:

  * a plain 200 page with no challenge markers may skip the browser;
  * a Cloudflare error status, challenge marker or cf-mitigated header
    always falls through to the real browser;
  * requests carrying identity, a session, a wait, a screenshot,
    cookie-only or tabs_till_verify never take the probe.
"""

import sys
import threading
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
                    return _FakeResp(302, '', {'Location': 'https://example.com/final'}, url)
                return _FakeResp(200, '<html>ok</html>', {'server': 'nginx'}, url)

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_pkg = types.SimpleNamespace(requests=fake_requests)
        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc, '_validate_request_url') as mock_validate, \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            res = svc._probe_without_browser(V1RequestBase({'url': 'https://example.com/start'}))

        self.assertIsNotNone(res)
        self.assertEqual(res.solution.status, 200)
        self.assertEqual(res.solution.url, 'https://example.com/final')
        self.assertEqual(res.solution.cookies[0]['name'], 'cf_clearance')
        mock_validate.assert_called_once_with('https://example.com/final')
        self.assertEqual(calls[0][1]['impersonate'], 'chrome')
        self.assertFalse(calls[0][1]['allow_redirects'])

    def test_curl_cffi_blocks_private_redirect(self):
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
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            res = svc._probe_without_browser(V1RequestBase({'url': 'https://example.com/start'}))

        self.assertIsNone(res)

    def test_curl_cffi_pins_and_clears_resolved_ips(self):
        import ipaddress

        RESOLVE = 10203
        seen_resolve = []
        cleared_resolve = []

        class _FakeCurl:
            def setopt(self, opt, val):
                if opt == RESOLVE:
                    cleared_resolve.append(val)

        class _FakeResp:
            status_code = 200
            headers = {'server': 'nginx'}
            url = 'https://pinned.example/'
            encoding = 'utf-8'

            def iter_content(self, chunk_size=65536):
                yield b'<html>ok</html>'

            def close(self):
                pass

        class _FakeSession:
            def __init__(self):
                self.cookies = mock.Mock()
                self.trust_env = True
                self.curl_options = {}
                self.curl = _FakeCurl()

            def get(self, url, **kwargs):
                seen_resolve.append(list(self.curl_options.get(RESOLVE, [])))
                return _FakeResp()

        fake_requests = types.SimpleNamespace(Session=_FakeSession)
        fake_curl_opt = types.SimpleNamespace(RESOLVE=RESOLVE)
        fake_pkg = types.SimpleNamespace(requests=fake_requests, CurlOpt=fake_curl_opt)

        with mock.patch.object(svc, '_probe_worker', threading.local()), \
                mock.patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                mock.patch.dict(sys.modules, {'curl_cffi': fake_pkg, 'curl_cffi.requests': fake_requests}), \
                mock.patch.object(svc.utils, 'get_user_agent', return_value='TestUA/1.0'):
            svc._dns_cache_put(
                'pinned.example',
                (ipaddress.ip_address('93.184.216.34'), ipaddress.ip_address('2606:2800:220:1:248:1893:25c8:1946')),
                None,
            )
            try:
                res = svc._probe_without_browser(V1RequestBase({'url': 'https://pinned.example/'}))
            finally:
                with svc._dns_cache_lock:
                    svc._dns_cache.pop('pinned.example', None)

        self.assertIsNotNone(res)
        self.assertEqual(seen_resolve, [['pinned.example:443:93.184.216.34,[2606:2800:220:1:248:1893:25c8:1946]']])
        self.assertEqual(cleared_resolve, [['-pinned.example:443']])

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


if __name__ == '__main__':
    unittest.main()
