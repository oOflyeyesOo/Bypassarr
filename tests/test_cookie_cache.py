"""Regression tests for the /v1 cookie cache (src/flaresolverr_service.py).

Rules under test:

  * a cache entry may only stand in for an explicit, literal-boolean
    ``returnOnlyCookies`` GET that carries no identity of its own;
  * a full GET always runs for real and a POST is never suppressed;
  * entries are keyed by exact origin; URLs with userinfo are rejected
    outright; only ``cf_clearance`` cookies for that host are stored, so
    private session cookies never enter the shared cache;
  * cookie dicts are deep-copied on write and on read, so no caller can
    mutate a stored entry, including nested structures;
  * session / proxy / cookies / headers / userAgent requests neither read
    nor write the cache, so personalized requests never populate it;
  * stats (``record_outcome`` / ``get_stats``) take the same lock as the
    cache - one lock guards all shared state.

Everything runs offline: ``_resolve_challenge`` is mocked, so no browser is
launched and no network call is made.
"""

import socket
import threading
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import ChallengeResolutionT, V1RequestBase, V1ResponseBase

URL = 'https://example.com/path?x=1'
ORIGIN = 'https://example.com:443'
CREDENTIALED_URL = 'https://user:pass@example.com/path?x=1'

CACHED_COOKIES = [
    {'name': 'cf_clearance', 'value': 'CACHED_VALUE', 'domain': '.example.com', 'path': '/'},
]
FRESH_COOKIES = [
    {'name': 'cf_clearance', 'value': 'FRESH_VALUE', 'domain': '.example.com', 'path': '/'},
    {'name': 'session', 'value': 'FRESH_SESSION', 'domain': 'example.com', 'path': '/'},
]

# Every way a caller can carry its own identity into /v1.
IDENTITY_FIELDS = {
    'session': {'session': 'sess-1'},
    'proxy': {'proxy': {'url': 'http://proxy.local:8080'}},
    'cookies': {'cookies': [{'name': 'sid', 'value': 'mine', 'domain': 'example.com'}]},
    'headers': {'headers': [{'name': 'Authorization', 'value': 'Bearer mine'}]},
    'userAgent': {'userAgent': 'CallerUA/1.0'},
}


def _challenge_result(url, cookies, html):
    return ChallengeResolutionT({
        'status': 'ok',
        'message': 'Challenge not detected!',
        'result': {
            'url': url,
            'status': 200,
            'cookies': cookies,
            'userAgent': 'FreshUA/1.0',
            'response': html,
        },
    })


class CookieCacheTest(unittest.TestCase):
    def test_upstream_failure_is_not_cached(self):
        failed = _challenge_result(URL, FRESH_COOKIES, 'Not found')
        failed.result.status = 404
        with mock.patch.object(svc, '_resolve_challenge', return_value=failed):
            self.assertEqual(self.get().solution.status, 404)
        self.assertIsNone(svc._get_cached_cookies(URL))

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

    # -- helpers ------------------------------------------------------
    def seed(self, url=URL, cookies=None, user_agent='CachedUA/1.0'):
        svc._cache_cookies(url, cookies if cookies is not None else CACHED_COOKIES,
                           user_agent)

    def patch_resolve(self, cookies=None, html='<html>FULL_PAGE</html>'):
        fresh = FRESH_COOKIES if cookies is None else cookies

        def fake(req, method):
            self.solve_calls.append(method)
            return _challenge_result(req.url, fresh, html)

        return mock.patch.object(svc, '_resolve_challenge', side_effect=fake)

    def get(self, **fields):
        fields.setdefault('cmd', 'request.get')
        fields.setdefault('url', URL)
        return svc._cmd_request_get(V1RequestBase(fields))

    def post(self, **fields):
        fields.setdefault('cmd', 'request.post')
        fields.setdefault('url', URL)
        fields.setdefault('postData', 'user=bob&pass=secret')
        return svc._cmd_request_post(V1RequestBase(fields))

    # -- a full GET and a POST are never served from the cache ---------
    def test_full_get_is_never_served_from_cache(self):
        self.seed()
        with self.patch_resolve():
            res = self.get()          # no returnOnlyCookies
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn('cached', res.message)
        self.assertEqual(res.solution.response, '<html>FULL_PAGE</html>')

    def test_cookie_only_get_uses_cache(self):
        self.seed()
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, [])     # no browser work at all
        self.assertEqual(res.status, 'ok')
        self.assertEqual(res.message, 'Challenge not detected! (cached)')
        self.assertEqual(res.solution.cookies[0]['value'], 'CACHED_VALUE')
        self.assertEqual(res.solution.url, URL)
        self.assertEqual(res.solution.userAgent, 'CachedUA/1.0')

    def test_post_is_never_suppressed_by_cache(self):
        self.seed()
        with self.patch_resolve():
            res = self.post()
        self.assertEqual(self.solve_calls, ['POST'])
        self.assertNotIn('cached', res.message)
        self.assertEqual(res.solution.response, '<html>FULL_PAGE</html>')

    def test_post_never_populates_cache(self):
        with self.patch_resolve():
            self.post()
        self.assertEqual(svc.cookie_cache, {})

    def test_full_get_populates_cache(self):
        with self.patch_resolve():
            self.get()
        entry = svc._get_cached_cookies(URL)
        self.assertIsNotNone(entry)
        # Only the clearance cookie is shared; the session cookie that came
        # back with the same response stays out of the cache.
        self.assertEqual([c['name'] for c in entry['cookies']], ['cf_clearance'])
        self.assertEqual(entry['cookies'][0]['value'], 'FRESH_VALUE')

    def test_cookie_only_get_without_entry_runs_for_real(self):
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn('cached', res.message)
        self.assertEqual(res.solution.response, '<html>FULL_PAGE</html>')

    def test_screenshot_request_is_never_served_from_cache(self):
        self.seed()
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True, returnScreenshot=True)
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn('cached', res.message)

    # -- literal boolean required for a cache read --------------------
    def test_only_literal_boolean_true_reads_cache(self):
        for truthy in ('true', 'True', 1, '1'):
            with self.subTest(returnOnlyCookies=truthy):
                svc.cookie_cache.clear()
                self.solve_calls = []
                self.seed()
                with self.patch_resolve():
                    res = self.get(returnOnlyCookies=truthy)
                self.assertEqual(self.solve_calls, ['GET'],
                                 'truthy %r must run for real' % (truthy,))
                self.assertNotIn('cached', res.message, repr(truthy))
        # ...while the literal boolean still hits the cache.
        svc.cookie_cache.clear()
        self.solve_calls = []
        self.seed()
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, [])
        self.assertIn('cached', res.message)

    # -- personalized requests neither read nor write ------------------
    def test_identity_requests_never_read_cache(self):
        for name, extra in IDENTITY_FIELDS.items():
            with self.subTest(field=name):
                svc.cookie_cache.clear()
                self.solve_calls = []
                self.seed()
                with self.patch_resolve():
                    res = self.get(returnOnlyCookies=True, **extra)
                self.assertEqual(self.solve_calls, ['GET'], name)
                self.assertNotIn('cached', res.message, name)

    def test_identity_requests_never_write_cache(self):
        for name, extra in IDENTITY_FIELDS.items():
            with self.subTest(field=name):
                svc.cookie_cache.clear()
                self.solve_calls = []
                with self.patch_resolve():
                    self.get(**extra)               # full GET with identity
                self.assertEqual(svc.cookie_cache, {}, name)

    # -- origin isolation ---------------------------------------------
    def test_no_cross_origin_reuse(self):
        self.seed(url='https://a.example.com/')
        cases = [
            ('https://b.example.com/x', False),
            ('http://a.example.com/x', False),
            ('https://a.example.com:8443/x', False),
            ('https://a.example.com/x', True),
        ]
        for url, expect_hit in cases:
            with self.subTest(url=url):
                self.solve_calls = []
                with self.patch_resolve():
                    res = self.get(url=url, returnOnlyCookies=True)
                if expect_hit:
                    self.assertEqual(self.solve_calls, [])
                    self.assertIn('cached', res.message)
                else:
                    self.assertEqual(self.solve_calls, ['GET'])
                    self.assertNotIn('cached', res.message)

    # -- URL credentials never map to a cache key ----------------------
    def test_url_credentials_rejected(self):
        # 1) a credentialed URL has no usable cache key...
        self.assertEqual(svc._origin_and_host(CREDENTIALED_URL), (None, None))
        # 2) ...so it can never write...
        svc._cache_cookies(CREDENTIALED_URL, CACHED_COOKIES, 'UA')
        self.assertEqual(svc.cookie_cache, {})
        # 3) ...and never reads, even when the plain origin has an entry.
        self.seed()
        before_keys = set(svc.cookie_cache)
        with self.patch_resolve():
            res = self.get(url=CREDENTIALED_URL, returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn('cached', res.message)
        # the credentialed run must not have added or replaced an entry
        self.assertEqual(set(svc.cookie_cache), before_keys)

    # -- only cf_clearance is shared -----------------------------------
    def test_only_cf_clearance_is_shared(self):
        svc._cache_cookies('https://example.com/', [
            {'name': 'cf_clearance', 'value': 'V1', 'domain': 'example.com'},
            {'name': 'evil', 'value': 'V2', 'domain': '.evil.com'},
            {'name': 'sub-clearance', 'value': 'V3', 'domain': '.example.com'},
            {'name': 'nodomain', 'value': 'V4', 'domain': ''},
        ], 'UA')
        entry = svc.cookie_cache.get(ORIGIN)
        self.assertIsNotNone(entry)
        self.assertEqual([c['name'] for c in entry['cookies']], ['cf_clearance'])

    def test_private_session_cookies_excluded(self):
        # An anonymous GET can still carry URL credentials or a signed link
        # and come back with the target's session cookies.  Those identify
        # one caller; a shared cache must drop them even though the domain
        # matches.
        svc._cache_cookies(URL, [
            {'name': 'cf_clearance', 'value': 'CLEAR', 'domain': '.example.com'},
            {'name': 'connect.sid', 'value': 'PRIVATE_SESSION', 'domain': 'example.com'},
            {'name': 'PHPSESSID', 'value': 'PRIVATE_SESSION_2', 'domain': '.example.com'},
            {'name': 'auth', 'value': 'PRIVATE_SESSION_3', 'domain': 'example.com'},
        ], 'UA')
        entry = svc.cookie_cache.get(ORIGIN)
        self.assertIsNotNone(entry)
        self.assertEqual([c['name'] for c in entry['cookies']], ['cf_clearance'])
        self.assertNotIn('PRIVATE_SESSION', str(entry))
        served = svc._get_cached_cookies(URL)
        self.assertNotIn('PRIVATE_SESSION', str(served))

        # A jar with no cf_clearance at all stores nothing, and the next
        # cookie-only GET runs for real instead of reporting a cache hit.
        svc.cookie_cache.clear()
        svc._cache_cookies(URL, [
            {'name': 'sid', 'value': 'PRIVATE_ONLY', 'domain': 'example.com'},
        ], 'UA')
        self.assertEqual(svc.cookie_cache, {})
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn('cached', res.message)

    # -- deep copies on write and read ---------------------------------
    def test_read_copy_is_deep(self):
        svc._cache_cookies(URL, [{
            'name': 'cf_clearance',
            'value': 'V',
            'domain': '.example.com',
            'partitionKey': {'topLevelSite': 'https://example.com'},
        }], 'UA')
        first = svc._get_cached_cookies(URL)
        self.assertIsNotNone(first)
        # mutate a nested structure and the list itself
        first['cookies'][0]['partitionKey']['topLevelSite'] = 'https://evil.com'
        first['cookies'].append({'name': 'cf_clearance', 'value': 'x',
                                 'domain': 'example.com'})
        second = svc._get_cached_cookies(URL)
        self.assertEqual(len(second['cookies']), 1)
        self.assertEqual(second['cookies'][0]['partitionKey']['topLevelSite'],
                         'https://example.com')
        stored = svc.cookie_cache[ORIGIN]['cookies'][0]
        self.assertEqual(stored['partitionKey']['topLevelSite'],
                         'https://example.com')

    def test_write_copy_is_deep(self):
        payload = [{
            'name': 'cf_clearance', 'value': 'V', 'domain': '.example.com',
            'meta': {'note': 'original'},
        }]
        svc._cache_cookies(URL, payload, 'UA')
        # the caller keeps its request objects; mutating them later must
        # not reach the stored entry
        payload[0]['meta']['note'] = 'mutated'
        payload.append({'name': 'cf_clearance', 'value': 'evil',
                        'domain': 'example.com'})
        stored = svc.cookie_cache[ORIGIN]['cookies']
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['meta']['note'], 'original')
        self.assertEqual(stored[0]['value'], 'V')

    # -- lifetime / safety --------------------------------------------
    def test_expired_entry_not_served(self):
        self.seed()
        svc.cookie_cache[ORIGIN]['timestamp'] -= svc.CACHE_TTL + 1
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True)
        self.assertEqual(self.solve_calls, ['GET'])
        self.assertNotIn('cached', res.message)

    def test_cached_entry_cannot_be_mutated_by_callers(self):
        self.seed()
        first = svc._get_cached_cookies(URL)
        first['cookies'].append({'name': 'evil', 'value': 'x', 'domain': 'example.com'})
        second = svc._get_cached_cookies(URL)
        self.assertEqual(len(second['cookies']), 1)

    def test_unusable_urls_never_cached(self):
        svc._cache_cookies('', CACHED_COOKIES, 'UA')
        svc._cache_cookies('not-a-url', CACHED_COOKIES, 'UA')
        self.assertEqual(svc.cookie_cache, {})
        self.assertIsNone(svc._get_cached_cookies(''))
        self.assertIsNone(svc._get_cached_cookies('not-a-url'))

    def test_empty_cookie_set_not_cached(self):
        svc._cache_cookies(URL, [], 'UA')
        self.assertEqual(svc.cookie_cache, {})

    def test_cache_hit_still_counts_as_cache_hit(self):
        self.seed()
        with self.patch_resolve():
            res = self.get(returnOnlyCookies=True)
        before = svc._metrics['cache_hits']
        svc.record_outcome(res, URL)
        self.assertEqual(svc._metrics['cache_hits'], before + 1)


class OriginAndHostTest(unittest.TestCase):
    def test_ipv6_origin_keeps_brackets(self):
        self.assertEqual(svc._origin_and_host('https://[2001:db8::1]:8443/a'),
                         ('https://[2001:db8::1]:8443', '2001:db8::1'))

    def test_https_default_port(self):
        self.assertEqual(
            svc._origin_and_host('https://Example.com/a'),
            ('https://example.com:443', 'example.com'))

    def test_http_default_port(self):
        self.assertEqual(
            svc._origin_and_host('http://example.com/'),
            ('http://example.com:80', 'example.com'))

    def test_explicit_port_kept(self):
        self.assertEqual(
            svc._origin_and_host('https://a.example.com:8443/x'),
            ('https://a.example.com:8443', 'a.example.com'))

    def test_userinfo_rejected(self):
        # Credentials in the target URL must never map to a cache key, not
        # even to the plain origin they point at.
        self.assertEqual(svc._origin_and_host('http://u:p@a.example.com/'),
                         (None, None))
        self.assertEqual(svc._origin_and_host('http://alice@example.com/'),
                         (None, None))
        self.assertEqual(
            svc._origin_and_host('https://user:pass@example.com:8443/'),
            (None, None))

    def test_non_default_scheme_kept(self):
        self.assertEqual(
            svc._origin_and_host('ftp://files.example.com/'),
            ('ftp://files.example.com', 'files.example.com'))

    def test_unusable_urls(self):
        self.assertEqual(svc._origin_and_host(''), (None, None))
        self.assertEqual(svc._origin_and_host(None), (None, None))
        self.assertEqual(svc._origin_and_host('no-scheme'), (None, None))
        self.assertEqual(svc._origin_and_host('http://'), (None, None))


class _RecordingLock(object):
    """Wraps a real lock and counts entries, to prove a path takes it."""

    def __init__(self):
        self._lock = threading.Lock()
        self.entered = 0

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        return self._lock.release()

    def __enter__(self):
        self.acquire()
        self.entered += 1

    def __exit__(self, *exc):
        self.release()
        return False


class CookieCacheExpiryTest(unittest.TestCase):
    # Expiry uses monotonic time; wall-clock jumps must not invalidate entries.

    def setUp(self):
        self._saved_cache = dict(svc.cookie_cache)
        svc.cookie_cache.clear()
        self._saved_ttl = svc.CACHE_TTL
        svc.CACHE_TTL = 10

    def tearDown(self):
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cache)
        svc.CACHE_TTL = self._saved_ttl

    def seed(self, t=1000.0):
        with mock.patch.object(svc.time, 'monotonic', return_value=t):
            svc._cache_cookies(URL, CACHED_COOKIES, 'CachedUA/1.0')

    def test_before_expiry_served(self):
        self.seed(t=1000.0)
        with mock.patch.object(svc.time, 'monotonic', return_value=1009.9):
            entry = svc._get_cached_cookies(URL)
        self.assertIsNotNone(entry)
        self.assertEqual(entry['cookies'][0]['value'], 'CACHED_VALUE')

    def test_exactly_at_expiry_not_served_and_deleted(self):
        self.seed(t=1000.0)
        with mock.patch.object(svc.time, 'monotonic', return_value=1010.0):
            entry = svc._get_cached_cookies(URL)
        self.assertIsNone(entry)
        self.assertNotIn(ORIGIN, svc.cookie_cache)

    def test_after_expiry_not_served_and_deleted(self):
        self.seed(t=1000.0)
        with mock.patch.object(svc.time, 'monotonic', return_value=1011.0):
            entry = svc._get_cached_cookies(URL)
        self.assertIsNone(entry)
        self.assertNotIn(ORIGIN, svc.cookie_cache)

    def test_zero_ttl_expires_immediately(self):
        svc.CACHE_TTL = 0
        self.seed(t=1000.0)
        with mock.patch.object(svc.time, 'monotonic', return_value=1000.0):
            entry = svc._get_cached_cookies(URL)
        self.assertIsNone(entry)
        self.assertNotIn(ORIGIN, svc.cookie_cache)

    def test_wall_clock_jump_does_not_invalidate(self):
        self.seed(t=1000.0)
        # Wall clock jumps far forward; monotonic stays within TTL.
        with mock.patch.object(svc.time, 'time', return_value=9999999999.0), \
                mock.patch.object(svc.time, 'monotonic', return_value=1005.0):
            entry = svc._get_cached_cookies(URL)
        self.assertIsNotNone(entry)
        self.assertEqual(entry['cookies'][0]['value'], 'CACHED_VALUE')
        self.assertIn(ORIGIN, svc.cookie_cache)


class StatsLockTest(unittest.TestCase):
    # Stats and the cache must share exactly one lock.

    def setUp(self):
        self._saved_cache = dict(svc.cookie_cache)
        svc.cookie_cache.clear()
        self._saved_lock = svc._cache_lock
        self.rec = _RecordingLock()
        svc._cache_lock = self.rec

    def tearDown(self):
        svc._cache_lock = self._saved_lock
        svc.cookie_cache.clear()
        svc.cookie_cache.update(self._saved_cache)

    def test_cache_ops_take_the_lock(self):
        self.rec.entered = 0
        svc._cache_cookies(URL, CACHED_COOKIES, 'UA')
        self.assertGreaterEqual(self.rec.entered, 1,
                                '_cache_cookies must take _cache_lock')
        self.rec.entered = 0
        svc._get_cached_cookies(URL)
        self.assertGreaterEqual(self.rec.entered, 1,
                                '_get_cached_cookies must take _cache_lock')

    def test_record_outcome_takes_the_lock(self):
        before_requests = svc._metrics['requests']
        self.rec.entered = 0
        svc.record_outcome(
            V1ResponseBase({'status': 'error',
                            'message': 'timeout for https://example.com/?k=SECRET'}),
            'https://example.com/?k=SECRET')
        self.assertGreaterEqual(self.rec.entered, 1,
                                'record_outcome must take _cache_lock')
        self.assertEqual(svc._metrics['requests'], before_requests + 1)

    def test_get_stats_takes_the_lock(self):
        self.rec.entered = 0
        with mock.patch.object(svc.utils, 'get_flaresolverr_version',
                               return_value='v'), \
             mock.patch.object(svc.utils, 'get_chrome_version',
                               return_value='c'), \
             mock.patch.object(svc.utils, 'get_nodriver_version',
                               return_value='n'):
            stats = svc.get_stats()
        self.assertGreaterEqual(self.rec.entered, 1,
                                'get_stats must take _cache_lock')
        self.assertEqual(stats['cache_size'], 0)

    def test_one_lock_for_all_shared_state(self):
        # cache, stats writer and stats reader all enter the SAME object
        self.rec.entered = 0
        svc._cache_cookies(URL, CACHED_COOKIES, 'UA')
        cache_entries = self.rec.entered

        self.rec.entered = 0
        with mock.patch.object(svc.utils, 'get_flaresolverr_version',
                               return_value='v'), \
             mock.patch.object(svc.utils, 'get_chrome_version',
                               return_value='c'), \
             mock.patch.object(svc.utils, 'get_nodriver_version',
                               return_value='n'):
            svc.get_stats()
        stats_entries = self.rec.entered

        self.rec.entered = 0
        svc.record_outcome(V1ResponseBase({'status': 'ok', 'message': 'solved'}),
                           URL)
        outcome_entries = self.rec.entered

        self.assertGreaterEqual(cache_entries, 1)
        self.assertGreaterEqual(stats_entries, 1)
        self.assertGreaterEqual(outcome_entries, 1)
        self.assertIs(svc._cache_lock, self.rec)
        # no second metrics lock may exist beside it
        self.assertFalse(hasattr(svc, '_concurrency_lock'))


if __name__ == '__main__':
    unittest.main()
