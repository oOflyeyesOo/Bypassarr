"""Offline tests for URL and proxy validation (SSRF hardening)."""
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, 'src')

import flaresolverr_service as svc


class ValidateRequestUrlTest(unittest.TestCase):
    def test_accepts_http_and_https(self):
        svc._validate_request_url('http://127.0.0.1:8191/page')
        svc._validate_request_url('https://example.com')

    def test_rejects_other_schemes(self):
        for url in ('file:///etc/passwd', 'data:text/html,hi', 'ftp://example.com',
                    'javascript:alert(1)'):
            with self.assertRaises(Exception):
                svc._validate_request_url(url)

    def test_rejects_missing_host(self):
        with self.assertRaises(Exception):
            svc._validate_request_url('http://')
        with self.assertRaises(Exception):
            svc._validate_request_url(None)


class ValidateProxyTest(unittest.TestCase):
    def test_accepts_supported_schemes(self):
        for url in ('http://proxy:8080', 'https://proxy:8080',
                    'socks4://proxy:1080', 'socks5://proxy:1080'):
            svc._validate_proxy({'url': url})

    def test_no_proxy_is_fine(self):
        svc._validate_proxy(None)

    def test_rejects_other_schemes_and_missing_url(self):
        with self.assertRaises(Exception):
            svc._validate_proxy({'url': 'ftp://proxy:21'})
        with self.assertRaises(Exception):
            svc._validate_proxy({'username': 'u', 'password': 'p'})


class CommandValidationTest(unittest.TestCase):
    def test_post_requires_url_before_solving(self):
        req = svc.V1RequestBase({'cmd': 'request.post', 'postData': 'a=b'})
        with patch.object(svc, '_resolve_challenge') as solve:
            with self.assertRaisesRegex(Exception, "'url' is mandatory"):
                svc._controller_v1_handler(req)
            solve.assert_not_called()

    def test_session_creation_checks_proxy_before_allocating_browser(self):
        req = svc.V1RequestBase({'cmd': 'sessions.create', 'proxy': {'url': 'ftp://proxy'}})
        with patch.object(svc.SESSIONS_STORAGE, 'create') as create:
            with self.assertRaisesRegex(Exception, r'\[invalid_proxy\]'):
                svc._controller_v1_handler(req)
            create.assert_not_called()

    def test_malformed_authorities_are_classified(self):
        for url in ('http://:8080', 'https://[bad', 'http://bad host',
                    'https://host:abc', 'http://host:65536', 123,
                    'http://exa\tmple.com', 'http://example.com/\npath', 'http://exa\x00mple.com'):
            with self.subTest(url=url):
                with self.assertRaisesRegex(Exception, r'\[invalid_proxy\]'):
                    svc._validate_proxy({'url': url})
                with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                    svc._validate_request_url(url)

    def test_ipv6_and_path_spaces(self):
        svc._validate_proxy({'url': 'socks5://[::1]:1080'})
        svc._validate_request_url('https://[::1]:443/a b')


if __name__ == '__main__':
    unittest.main()
