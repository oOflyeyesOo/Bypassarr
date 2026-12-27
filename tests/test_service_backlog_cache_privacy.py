import unittest
from unittest import mock
import sys

import flaresolverr_service as svc
from dtos import V1RequestBase


class ResponseCachePrivacyTests(unittest.TestCase):
    def setUp(self):
        self._saved_probe_first = svc.HTTP_PROBE_FIRST
        self._saved_cache = dict(svc.response_cache)
        self._saved_max_body = svc.MAX_RESPONSE_CACHE_BODY_BYTES
        svc.HTTP_PROBE_FIRST = True
        svc.response_cache.clear()
        svc.cookie_cache.clear()
        self.probe_calls = []
        self._dns = mock.patch('socket.getaddrinfo', return_value=[(2,1,6,'',('93.184.216.34',0))])
        self._dns.start()

    def tearDown(self):
        self._dns.stop()
        svc.HTTP_PROBE_FIRST = self._saved_probe_first
        svc.MAX_RESPONSE_CACHE_BODY_BYTES = self._saved_max_body
        svc.response_cache.clear()
        svc.response_cache.update(self._saved_cache)

    def get(self, **fields):
        fields.setdefault('cmd', 'request.get')
        fields.setdefault('url', 'https://example.com/')
        return svc._cmd_request_get(V1RequestBase(fields))

    def patch_probe(self, result):
        def fake(*args, **kwargs):
            self.probe_calls.append(1)
            return result
        return mock.patch.object(svc, '_probe_fetch_urllib', side_effect=fake)

    def _run(self, probe):
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc, '_validate_request_url'), \
                self.patch_probe(probe), \
                mock.patch.object(svc, '_resolve_challenge') as solve:
            solve.side_effect = RuntimeError('browser solve should not run')
            self.get()

    def test_set_cookie_header_not_cached(self):
        probe = (200, '<html>ok</html>', {'content-type': 'text/html', 'set-cookie': 'a=b'}, 'https://example.com/', [])
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc, '_validate_request_url'), \
                self.patch_probe(probe), \
                mock.patch.object(svc, '_resolve_challenge') as solve:
            solve.side_effect = RuntimeError('browser solve should not run')
            self.get()
            self.get()
        # not cached => probe called twice (singleflight doesn't apply because no cacheable result)
        self.assertEqual(len(self.probe_calls), 2)
        self.assertEqual(len(svc.response_cache), 0)

    def test_cache_control_private_not_cached(self):
        probe = (200, '<html>ok</html>', {'content-type': 'text/html', 'cache-control': 'private, max-age=0'}, 'https://example.com/', [])
        self._run(probe)
        self.assertEqual(len(svc.response_cache), 0)

    def test_vary_star_not_cached(self):
        probe = (200, '<html>ok</html>', {'content-type': 'text/html', 'vary': '*'}, 'https://example.com/', [])
        self._run(probe)
        self.assertEqual(len(svc.response_cache), 0)

    def test_vary_other_than_accept_encoding_not_cached(self):
        probe = (200, '<html>ok</html>', {'content-type': 'text/html', 'vary': 'User-Agent'}, 'https://example.com/', [])
        self._run(probe)
        self.assertEqual(len(svc.response_cache), 0)

    def test_vary_accept_encoding_is_cacheable(self):
        probe = (200, '<html>ok</html>', {'content-type': 'text/html', 'vary': 'Accept-Encoding'}, 'https://example.com/', [])
        with mock.patch.dict(sys.modules, {'curl_cffi': None}), \
                mock.patch.object(svc, '_validate_request_url'), \
                self.patch_probe(probe):
            res = self.get()
        self.assertEqual(len(svc.response_cache), 1)
        self.assertEqual(res.solution.cookies, [])


if __name__ == '__main__':
    unittest.main()
