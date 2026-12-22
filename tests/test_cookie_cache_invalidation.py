"""Cookie-cache invalidation when a real solve proves the cached entry stale.

Item 5: when a cached entry existed for an origin but the solve for that origin
had to solve a challenge again (rechallenge/failed reuse), the stale origin
entry must be popped so the next request starts fresh. The anonymous-only write
gate stays unchanged.
"""

import socket
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import ChallengeResolutionT, V1RequestBase

URL = 'https://example.com/path?x=1'
ORIGIN = 'https://example.com:443'

CACHED_COOKIES = [
    {'name': 'cf_clearance', 'value': 'STALE_CACHED', 'domain': '.example.com', 'path': '/'},
]
FRESH_COOKIES = [
    {'name': 'cf_clearance', 'value': 'FRESH_SOLVED', 'domain': '.example.com', 'path': '/'},
]


def _challenge_result(url, cookies, html, message='Challenge solved!', status=200):
    return ChallengeResolutionT({
        'status': 'ok' if status < 400 else 'error',
        'message': message,
        'result': {
            'url': url,
            'status': status,
            'cookies': cookies,
            'userAgent': 'FreshUA/1.0',
            'response': html,
        },
    })


class CookieCacheInvalidationTest(unittest.TestCase):
    def setUp(self):
        self._saved_cache = dict(svc.cookie_cache)
        svc.cookie_cache.clear()
        self._saved_ttl = svc.CACHE_TTL
        svc.CACHE_TTL = 1800
        self.solve_calls = []
        self._dns = mock.patch(
            'socket.getaddrinfo',
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        self._dns.start()

    def tearDown(self):
        self._dns.stop()
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cache)
        svc.CACHE_TTL = self._saved_ttl

    def seed(self):
        svc._cache_cookies(URL, CACHED_COOKIES, 'CachedUA/1.0')
        assert ORIGIN in svc.cookie_cache

    def patch_resolve(self, *, message='Challenge solved!', status=200, cookies=None):
        fresh = FRESH_COOKIES if cookies is None else cookies

        def fake(req, method):
            self.solve_calls.append(method)
            return _challenge_result(req.url, fresh, '<html>ok</html>',
                                     message=message, status=status)

        return mock.patch.object(svc, '_resolve_challenge', side_effect=fake)

    def get(self, **fields):
        fields.setdefault('cmd', 'request.get')
        fields.setdefault('url', URL)
        return svc._cmd_request_get(V1RequestBase(fields))

    def test_stale_cache_popped_when_solve_had_to_rechallenge(self):
        """Cached entry existed but a real solve solved a challenge again => pop stale, store fresh."""
        self.seed()
        # Full GET bypasses cache read, triggers real solve.
        with self.patch_resolve(message='Challenge solved!', status=200):
            res = self.get()  # full GET, no returnOnlyCookies
        self.assertEqual(self.solve_calls, ['GET'])
        # Fresh solve result must be returned, not stale cache.
        self.assertNotIn('cached', res.message)
        # Stale entry must not survive; fresh one was written by the normal write gate.
        entry = svc.cookie_cache.get(ORIGIN)
        self.assertIsNotNone(entry, 'successful anonymous solve should refresh cache')
        self.assertEqual(entry['cookies'][0]['value'], 'FRESH_SOLVED')

    def test_stale_cache_popped_when_solve_fails(self):
        """Cached entry existed but the real solve failed (failed reuse) => pop stale."""
        self.seed()
        failed = _challenge_result(URL, [], '<html>blocked</html>',
                                   message='Error: challenge not solved', status=403)

        def fake(req, method):
            self.solve_calls.append(method)
            return failed

        with mock.patch.object(svc, '_resolve_challenge', side_effect=fake):
            res = self.get()  # full GET triggers real solve
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn(ORIGIN, svc.cookie_cache,
                         'stale cache entry must be popped after failed solve/reuse')

    def test_no_cache_entry_no_pop_error_on_solve(self):
        """No pre-existing cache entry: solve works normally (no KeyError/pop issue)."""
        self.assertNotIn(ORIGIN, svc.cookie_cache)
        with self.patch_resolve(message='Challenge solved!', status=200):
            res = self.get()
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertEqual(res.status, 'ok')
        # normal write gate still stores fresh result
        self.assertIn(ORIGIN, svc.cookie_cache)

    def test_cache_hit_path_not_affected(self):
        """A cookie-only GET served from cache does not trigger solve or pop."""
        self.seed()
        with self.patch_resolve(message='Challenge solved!', status=200):
            res = self.get(returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, [])
        self.assertIn('cached', res.message)
        self.assertIn(ORIGIN, svc.cookie_cache)
        self.assertEqual(svc.cookie_cache[ORIGIN]['cookies'][0]['value'], 'STALE_CACHED')


if __name__ == '__main__':
    unittest.main()
