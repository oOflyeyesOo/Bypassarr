"""Offline HTTP transport limits, with no dependency on an installed curl client."""
import sys
import threading
import types
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class ProbeLimitTests(unittest.TestCase):
    url = 'https://example.invalid/'

    def setUp(self):
        self.enterContext(mock.patch.object(svc, '_probe_worker', threading.local()))
        self.enterContext(mock.patch.object(svc, '_PROBE_MAX_BODY_BYTES', 4))
        self.enterContext(mock.patch.object(svc, '_validate_request_url'))
        self.enterContext(mock.patch.object(svc, 'CLEARANCE_REPLAY', False))
        self.session = mock.Mock(curl_options={})
        pkg = types.SimpleNamespace(requests=types.SimpleNamespace(Session=lambda: self.session),
                                    CurlOpt=types.SimpleNamespace(TIMEOUT_MS=155))
        self.enterContext(mock.patch.dict(sys.modules, {'curl_cffi': pkg}))
        self.now = 100.0
        self.enterContext(mock.patch.object(svc, 'time', types.SimpleNamespace(monotonic=lambda: self.now)))

    def response(self, *chunks, redirect=False):
        res = mock.Mock(status_code=302 if redirect else 200, url=self.url,
                        headers={'location': '/next'} if redirect else {}, encoding='utf-8')
        res.iter_content.return_value = chunks
        return res

    def test_curl_rejects_overflow_and_closes_response(self):
        response = self.response(b'1234', b'5')
        self.session.get.return_value = response
        self.assertIsNone(svc._probe_without_browser(V1RequestBase({'url': self.url})))
        self.session.get.assert_called_once()
        response.close.assert_called_once()

    def test_redirect_spends_one_budget_and_exact_cap_is_complete(self):
        limits = []
        def send(url, **kwargs):
            limits.append(self.session.curl_options.get(155))
            self.now += 0.25
            return self.response(b'12', b'34', redirect=url == self.url)
        self.session.get.side_effect = send
        self.assertEqual(svc._probe_fetch_curl_cffi(self.url, {}, 1)[1], '1234')
        self.assertEqual([c.kwargs['timeout'] for c in self.session.get.call_args_list], [1, .75])
        self.assertEqual(limits, [1000, 750])
        self.assertNotIn(155, self.session.curl_options)

    def test_failed_transfer_restores_session_timeout(self):
        self.session.curl_options[155] = 5000
        self.session.get.side_effect = OSError('interrupted')
        with self.assertRaises(OSError):
            svc._probe_fetch_curl_cffi(self.url, {}, 1)
        self.assertEqual(self.session.curl_options[155], 5000)

    def test_urllib_redirect_uses_remainder_after_validation(self):
        import urllib.request
        handler = next(h for h in svc._new_probe_opener().handlers
                       if isinstance(h, urllib.request.HTTPRedirectHandler))
        request = urllib.request.Request(self.url)
        request._probe_deadline = 101
        self.now = 100.75
        redirected = handler.redirect_request(request, None, 302, '', {}, self.url + 'next')
        self.assertEqual(request.timeout, .25)
        self.assertEqual(redirected._probe_deadline, 101)
        self.now = 101
        with self.assertRaises(TimeoutError):
            handler.redirect_request(redirected, None, 302, '', {}, self.url + 'last')

    def test_expired_redirect_cannot_start_another_request(self):
        response = self.response(redirect=True)
        self.session.get.return_value = response
        svc._validate_request_url.side_effect = lambda url: setattr(self, 'now', 101)
        with self.assertRaises(TimeoutError):
            svc._probe_fetch_curl_cffi(self.url, {}, 1)
        self.session.get.assert_called_once()
        response.close.assert_called_once()

    def test_body_arriving_after_deadline_is_rejected(self):
        response = self.response()
        def stream():
            self.now += 2
            yield b'123'
        response.iter_content.return_value = stream()
        self.session.get.return_value = response
        with self.assertRaises(TimeoutError):
            svc._probe_fetch_curl_cffi(self.url, {}, 1)
        response.close.assert_called_once()

    def test_urllib_enforces_the_same_cap(self):
        opener = svc._probe_worker.opener = mock.MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.headers.get_content_charset.return_value = 'utf-8'
        response.read.return_value = b'1234'
        self.assertEqual(svc._probe_fetch_urllib(self.url, {}, 1)[1], '1234')
        response.read.return_value = b'12345'
        with self.assertRaises(ValueError):
            svc._probe_fetch_urllib(self.url, {}, 1)
        response.read.assert_called_with(5)
