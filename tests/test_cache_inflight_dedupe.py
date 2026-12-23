"""Inflight dedupe + cache invalidation (item 3).

- After waiting for origin lock, re-check cookie cache before solving.
- Invalidate cached origin entry when solve ends non-ok/403-style or cached
  cookie clearly failed (rechallenge/failed reuse).
"""

import socket
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import ChallengeResolutionT, V1RequestBase

URL = 'https://example.com/path?x=1'
ORIGIN = 'https://example.com:443'
CACHED = {
    'cookies': [{'name': 'cf_clearance', 'value': 'CACHED', 'domain': '.example.com', 'path': '/'}],
    'user_agent': 'CachedUA/1.0',
}


def _result(status_code=200, message='Challenge not detected!', cookies=None):
    return ChallengeResolutionT({
        'status': 'ok' if status_code < 400 else 'error',
        'message': message,
        'result': {
            'url': URL,
            'status': status_code,
            'cookies': cookies or [{'name': 'cf_clearance', 'value': 'NEW', 'domain': '.example.com'}],
            'userAgent': 'UA',
            'response': '<html></html>',
        },
    })


class InflightDedupeTest(unittest.TestCase):
    def setUp(self):
        self._saved_cache = dict(svc.cookie_cache)
        svc.cookie_cache.clear()
        self._saved_ttl = svc.CACHE_TTL
        svc.CACHE_TTL = 1800
        self._dns = mock.patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 0))])
        self._dns.start()

    def tearDown(self):
        self._dns.stop()
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cache)
        svc.CACHE_TTL = self._saved_ttl

    def test_recheck_cache_after_lock_skips_solve(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': URL, 'returnOnlyCookies': True, 'maxTimeout': 60000})
        # First check (before lock) misses; second (after lock) hits => no solve.
        with mock.patch.object(svc, '_get_cached_cookies', side_effect=[None, CACHED]), \
             mock.patch.object(svc, '_resolve_challenge') as solve:
            res = svc._cmd_request_get(req)
        solve.assert_not_called()
        self.assertIn('cached', res.message)

    def test_invalidate_on_non_ok_403_style_outcome(self):
        svc._cache_cookies(URL, CACHED['cookies'], 'CachedUA')
        self.assertIn(ORIGIN, svc.cookie_cache)
        req = V1RequestBase({'cmd': 'request.get', 'url': URL, 'maxTimeout': 60000})
        with mock.patch.object(svc, '_resolve_challenge', return_value=_result(status_code=403, message='Error: blocked')):
            res = svc._cmd_request_get(req)
        self.assertNotIn(ORIGIN, svc.cookie_cache)

    def test_invalidate_on_non_ok_status(self):
        svc._cache_cookies(URL, CACHED['cookies'], 'CachedUA')
        req = V1RequestBase({'cmd': 'request.get', 'url': URL, 'maxTimeout': 60000})
        failed = ChallengeResolutionT({'status': 'error', 'message': 'Error: boom', 'result': None})
        with mock.patch.object(svc, '_resolve_challenge', return_value=failed):
            svc._cmd_request_get(req)
        self.assertNotIn(ORIGIN, svc.cookie_cache)

    def test_rechallenge_repopulates_with_fresh_cookie(self):
        svc._cache_cookies(URL, CACHED['cookies'], 'CachedUA')
        req = V1RequestBase({'cmd': 'request.get', 'url': URL, 'maxTimeout': 60000})
        fresh = [{'name': 'cf_clearance', 'value': 'FRESH', 'domain': '.example.com', 'path': '/'}]
        with mock.patch.object(svc, '_resolve_challenge', return_value=_result(status_code=200, message='Challenge solved!', cookies=fresh)):
            svc._cmd_request_get(req)
        self.assertIn(ORIGIN, svc.cookie_cache)
        self.assertEqual(svc.cookie_cache[ORIGIN]['cookies'][0]['value'], 'FRESH')


if __name__ == '__main__':
    unittest.main()
