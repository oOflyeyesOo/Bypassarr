"""Offline tests for URL and proxy validation (SSRF hardening)."""
import asyncio
import socket
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, 'src')

import flaresolverr_service as svc


def _fake_getaddrinfo_public(host, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]


def _fake_getaddrinfo_private(host, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]


class ValidateRequestUrlTest(unittest.TestCase):
    def test_accepts_public_http_and_https(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
             patch('socket.getaddrinfo', side_effect=_fake_getaddrinfo_public):
            svc._validate_request_url('https://example.com/path?q=1')
            svc._validate_request_url('http://1.1.1.1:8080/page')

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

    def test_rejects_private_and_local_destinations_by_default(self):
        blocked = (
            'http://127.0.0.1:8191/page',
            'http://localhost/admin',
            'http://[::1]:8191/',
            'http://169.254.169.254/latest/meta-data/',
            'http://10.0.0.1/',
            'http://192.168.1.2/',
            'http://172.16.0.5/',
            'http://100.64.0.1/',
            'http://0.0.0.0/',
            'http://224.0.0.1/',
            'http://[ff02::1]/',
            'http://[fd00::1]/',
            'http://[fe80::1]/',
        )
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            for url in blocked:
                with self.subTest(url=url):
                    with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                        svc._validate_request_url(url)

    def test_rejects_hostname_resolving_to_private_ip(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
             patch('socket.getaddrinfo', side_effect=_fake_getaddrinfo_private):
            with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                svc._validate_request_url('https://public-looking.example/path')

    def test_rejects_unresolvable_hostname(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
             patch('socket.getaddrinfo', side_effect=socket.gaierror('nope')):
            with self.assertRaisesRegex(Exception, r'\[invalid_url\]'):
                svc._validate_request_url('https://does-not-exist.invalid/')

    def test_allow_private_urls_escape_hatch(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', True):
            svc._validate_request_url('http://127.0.0.1:8191/page')
            svc._validate_request_url('http://localhost/admin')


class ValidateProxyTest(unittest.TestCase):
    def test_accepts_supported_schemes(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
             patch('socket.getaddrinfo', side_effect=_fake_getaddrinfo_public):
            for url in ('http://proxy.example:8080', 'https://proxy.example:8080',
                        'socks4://proxy.example:1080', 'socks5://proxy.example:1080'):
                svc._validate_proxy({'url': url})

    def test_no_proxy_is_fine(self):
        svc._validate_proxy(None)

    def test_rejects_other_schemes_and_missing_url(self):
        with self.assertRaises(Exception):
            svc._validate_proxy({'url': 'ftp://proxy:21'})
        with self.assertRaises(Exception):
            svc._validate_proxy({'username': 'u', 'password': 'p'})

    def test_rejects_private_proxy_destinations_by_default(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            with self.assertRaisesRegex(Exception, r'\[invalid_proxy\]'):
                svc._validate_proxy({'url': 'http://127.0.0.1:8080'})
            with self.assertRaisesRegex(Exception, r'\[invalid_proxy\]'):
                svc._validate_proxy({'url': 'socks5://localhost:1080'})


class CommandValidationTest(unittest.TestCase):
    def test_post_rejects_non_string_body_before_solving(self):
        for body in ({'q': 'anime'}, [], 1, False):
            req = svc.V1RequestBase({'cmd': 'request.post', 'url': 'https://1.1.1.1/',
                                     'postData': body})
            with self.subTest(body=body), patch.object(svc, '_resolve_challenge') as solve:
                with self.assertRaisesRegex(Exception, "'postData' must be a string"):
                    svc._controller_v1_handler(req)
                solve.assert_not_called()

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
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
             patch('socket.getaddrinfo', side_effect=_fake_getaddrinfo_public):
            svc._validate_proxy({'url': 'socks5://[2001:4860:4860::8888]:1080'})
            svc._validate_request_url('https://example.com/a b')


class WebSocketGuardTests(unittest.IsolatedAsyncioTestCase):
    class _FakeTab:
        def __init__(self):
            self._navigation_enabled = True
            self._main_frame = 'main'
            self.handlers = {}
            self.sent = []

        def add_handler(self, event_type, callback):
            self.handlers[event_type] = callback

        def remove_handler(self, event_type, callback):
            if self.handlers.get(event_type) is callback:
                del self.handlers[event_type]

        async def send(self, command):
            self.sent.append(list(command))

    async def _guarded_tab(self):
        tab = self._FakeTab()
        await svc._guard_browser_requests(tab)
        return tab

    async def test_websocket_to_private_ip_is_failed(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            tab = await self._guarded_tab()
            handler = tab.handlers[svc.cdp_network.WebSocketCreated]
            await handler(SimpleNamespace(
                url='ws://127.0.0.1:9000/socket', request_id='ws-1'))
        self.assertEqual(tab.sent[-1], [{
            'method': 'Fetch.failRequest',
            'params': {'requestId': 'ws-1', 'errorReason': 'BlockedByClient'}}])

    async def test_websocket_to_public_ip_continues(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False):
            tab = await self._guarded_tab()
            handler = tab.handlers[svc.cdp_network.WebSocketCreated]
            await handler(SimpleNamespace(
                url='wss://[2606:4700:4700::1111]/socket', request_id='ws-2'))
        self.assertEqual(tab.sent[-1], [{
            'method': 'Fetch.continueRequest',
            'params': {'requestId': 'ws-2'}}])

    async def test_websocket_hostname_resolving_private_is_failed(self):
        host = 'ws-private.example'
        svc._DNS_CACHE.pop(host, None)
        self.addCleanup(svc._DNS_CACHE.pop, host, None)

        def private_getaddrinfo(name, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.9', 0))]

        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
                patch('socket.getaddrinfo', side_effect=private_getaddrinfo):
            tab = await self._guarded_tab()
            handler = tab.handlers[svc.cdp_network.WebSocketCreated]
            await handler(SimpleNamespace(
                url='wss://ws-private.example/socket', request_id='ws-3'))
        self.assertEqual(tab.sent[-1][0]['method'], 'Fetch.failRequest')

    async def test_no_websocket_guard_when_private_urls_allowed(self):
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', True):
            tab = await self._guarded_tab()
        self.assertNotIn(svc.cdp_network.WebSocketCreated, tab.handlers)


if __name__ == '__main__':
    unittest.main()
