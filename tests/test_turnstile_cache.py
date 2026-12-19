"""Tests for the Turnstile token cache (src/flaresolverr_service.py).

Rules under test:

  * a token is served only for the same sitekey and exact origin;
  * entries expire after TURNSTILE_CACHE_TTL;
  * empty sitekeys or tokens are never cached.

Everything runs offline: the cache helpers are pure in-process functions.
"""

import unittest
from unittest import mock

import flaresolverr_service as svc


class TurnstileCacheTests(unittest.TestCase):
    def setUp(self):
        with svc._cache_lock:
            svc._turnstile_tokens.clear()
        self._saved_ttl = svc.TURNSTILE_CACHE_TTL

    def tearDown(self):
        svc.TURNSTILE_CACHE_TTL = self._saved_ttl
        with svc._cache_lock:
            svc._turnstile_tokens.clear()

    def test_same_sitekey_and_origin_hits(self):
        svc._turnstile_cache_put('sitekey-1', 'https://example.com/login?x=1', 'token-1')
        self.assertEqual(
            svc._turnstile_cache_get('sitekey-1', 'https://example.com/other'), 'token-1')

    def test_other_origin_or_sitekey_misses(self):
        svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', 'token-1')
        self.assertIsNone(svc._turnstile_cache_get('sitekey-1', 'https://other.com/a'))
        self.assertIsNone(svc._turnstile_cache_get('sitekey-2', 'https://example.com/a'))

    def test_before_expiry_served(self):
        svc.TURNSTILE_CACHE_TTL = 10
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', 'token-1')
        with mock.patch.object(svc.time, 'monotonic', return_value=1009.9):
            self.assertEqual(
                svc._turnstile_cache_get('sitekey-1', 'https://example.com/a'), 'token-1')

    def test_exactly_at_expiry_not_served_and_deleted(self):
        svc.TURNSTILE_CACHE_TTL = 10
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', 'token-1')
        with mock.patch.object(svc.time, 'monotonic', return_value=1010.0):
            self.assertIsNone(svc._turnstile_cache_get('sitekey-1', 'https://example.com/a'))
        self.assertNotIn(('sitekey-1', 'https://example.com'), svc._turnstile_tokens)

    def test_after_expiry_not_served_and_deleted(self):
        svc.TURNSTILE_CACHE_TTL = 10
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', 'token-1')
        with mock.patch.object(svc.time, 'monotonic', return_value=1011.0):
            self.assertIsNone(svc._turnstile_cache_get('sitekey-1', 'https://example.com/a'))
        self.assertNotIn(('sitekey-1', 'https://example.com'), svc._turnstile_tokens)

    def test_zero_ttl_expires_immediately(self):
        svc.TURNSTILE_CACHE_TTL = 0
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', 'token-1')
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            self.assertIsNone(svc._turnstile_cache_get('sitekey-1', 'https://example.com/a'))
        self.assertNotIn(('sitekey-1', 'https://example.com'), svc._turnstile_tokens)

    def test_wall_clock_jump_does_not_invalidate(self):
        svc.TURNSTILE_CACHE_TTL = 10
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', 'token-1')
        # Wall clock jumps far forward; monotonic stays within TTL.
        with mock.patch.object(svc.time, 'time', return_value=9999999999.0), \
                mock.patch.object(svc.time, 'monotonic', return_value=1005.0):
            self.assertEqual(
                svc._turnstile_cache_get('sitekey-1', 'https://example.com/a'), 'token-1')

    def test_empty_values_are_not_cached(self):
        svc._turnstile_cache_put('', 'https://example.com/a', 'token-1')
        svc._turnstile_cache_put('sitekey-1', 'https://example.com/a', '')
        self.assertIsNone(svc._turnstile_cache_get('', 'https://example.com/a'))
        self.assertIsNone(svc._turnstile_cache_get('sitekey-1', 'https://example.com/a'))


if __name__ == '__main__':
    unittest.main()
