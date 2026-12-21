"""Tests for the per-origin solve lock (src/flaresolverr_service.py).

Rules under test:

  * concurrent solves for one origin are serialized, while different
    origins do not block each other;
  * a request that waited for the lock re-checks the cookie cache first,
    so it does not launch a second browser for an origin that was just
    solved;
  * a request whose budget runs out while waiting proceeds unlocked
    instead of hanging (the global solve semaphore still bounds it).

Everything runs offline: ``_resolve_challenge`` is mocked.
"""

import threading
import time
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase

URL = 'https://example.com/path?x=1'
ORIGIN = 'https://example.com:443'
CACHED = {
    'cookies': [{'name': 'cf_clearance', 'value': 'CACHED_VALUE',
                 'domain': '.example.com', 'path': '/'}],
    'user_agent': 'CachedUA/1.0',
}


class OriginSolveLockTest(unittest.TestCase):
    def test_failed_acquire_does_not_leak_origin(self):
        with self.assertRaises(OverflowError):
            with svc._origin_solve_lock(URL, threading.TIMEOUT_MAX * 2):
                self.fail('invalid timeout accepted')
        self.assertNotIn(ORIGIN, svc._origin_locks)

    def test_same_origin_is_serialized(self):
        order = []
        first_in = threading.Event()
        release = threading.Event()
        waiter_attempted = threading.Event()
        threads = []

        def first():
            with svc._origin_solve_lock(URL, 5):
                order.append('first-in')
                first_in.set()
                self.assertTrue(release.wait(timeout=5), 'release was not signaled')

        def second():
            self.assertTrue(first_in.wait(timeout=5), 'first worker did not enter')
            waiter_attempted.set()
            with svc._origin_solve_lock(URL, 5):
                order.append('second-in')

        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for t in threads:
            t.start()
        try:
            self.assertTrue(first_in.wait(timeout=5))
            self.assertTrue(waiter_attempted.wait(timeout=5))

            # Wait until the second thread has registered as a participant (bounded
            # failure bound). Once registered while first still holds the lock, it
            # cannot enter the critical section until release.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with svc._origin_locks_guard:
                    entry = svc._origin_locks.get(ORIGIN)
                    participants = entry[1] if entry is not None else 0
                if participants == 2:
                    break
                time.sleep(0.01)
            else:
                self.fail('second worker did not attempt the origin lock in time')

            self.assertEqual(order, ['first-in'])
            with svc._origin_locks_guard:
                entry = svc._origin_locks.get(ORIGIN)
                self.assertIsNotNone(entry)
                self.assertEqual(entry[1], 2)
        finally:
            release.set()

        for t in threads:
            t.join(timeout=5)
            self.assertFalse(t.is_alive(), 'worker thread did not finish')

        self.assertEqual(order, ['first-in', 'second-in'])
        with svc._origin_locks_guard:
            self.assertNotIn(ORIGIN, svc._origin_locks)

    def test_different_origins_do_not_block(self):
        held = threading.Event()
        release = threading.Event()

        def hold():
            with svc._origin_solve_lock('https://a.example/', 5):
                held.set()
                release.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        self.assertTrue(held.wait(5))
        start = time.monotonic()
        with svc._origin_solve_lock('https://b.example/', 5):
            pass
        self.assertLess(time.monotonic() - start, 1.0)
        release.set()
        t.join(5)

    def test_spent_budget_proceeds_unlocked(self):
        with svc._origin_solve_lock(URL, 5):
            start = time.monotonic()
            with svc._origin_solve_lock(URL, 0.1):
                pass
            elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.09)
        self.assertLess(elapsed, 1.0)

    @mock.patch('socket.getaddrinfo', return_value=[
        (2, 1, 6, '', ('93.184.216.34', 0))])
    def test_get_rechecks_cache_after_waiting(self, _dns):
        req = V1RequestBase({
            'cmd': 'request.get',
            'url': URL,
            'returnOnlyCookies': True,
            'maxTimeout': 60000,
        })
        with mock.patch.object(svc, '_get_cached_cookies',
                               side_effect=[None, CACHED]), \
                mock.patch.object(svc, '_resolve_challenge') as solve:
            res = svc._cmd_request_get(req)
        solve.assert_not_called()
        self.assertEqual(res.message, 'Challenge not detected! (cached)')
        self.assertEqual(res.solution.cookies[0]['value'], 'CACHED_VALUE')


if __name__ == '__main__':
    unittest.main()
