import unittest
from unittest import mock
import threading
import os

import flaresolverr_service as svc
from dtos import V1RequestBase, ChallengeResolutionT, STATUS_OK


def _make_res():
    return ChallengeResolutionT({
        'status': STATUS_OK,
        'message': 'ok',
        'result': None,
    })


def _close_coro(coro):
    try:
        coro.close()
    except Exception:
        pass


class ResolveChallengeSemaphoreTest(unittest.TestCase):
    def setUp(self):
        self._orig_sem = svc._solve_semaphore
        self._orig_max = svc.MAX_CONCURRENT_SOLVES

    def tearDown(self):
        svc._solve_semaphore = self._orig_sem
        svc.MAX_CONCURRENT_SOLVES = self._orig_max

    def test_semaphore_released_when_close_browser_raises(self):
        svc.MAX_CONCURRENT_SOLVES = 1
        svc._solve_semaphore = threading.BoundedSemaphore(1)
        browser = object()
        tab = object()
        challenge_res = _make_res()

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == 'get_browser':
                return (browser, tab)
            if name == '_evil_logic_async':
                return challenge_res
            if name == 'close_browser':
                raise RuntimeError('close boom')
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'maxTimeout': 60000})
        with mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async):
            res = svc._resolve_challenge(req, 'GET')
        self.assertEqual(res.status, STATUS_OK)
        # semaphore must be released even though close_browser raised
        acquired = svc._solve_semaphore.acquire(timeout=0.1)
        self.assertTrue(acquired)
        if acquired:
            svc._solve_semaphore.release()

    def test_semaphore_released_when_solve_raises(self):
        svc.MAX_CONCURRENT_SOLVES = 1
        svc._solve_semaphore = threading.BoundedSemaphore(1)
        browser = object()
        tab = object()

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == 'get_browser':
                return (browser, tab)
            if name == '_evil_logic_async':
                raise RuntimeError('solve boom')
            if name == 'close_browser':
                return None
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'maxTimeout': 60000})
        with mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async):
            with self.assertRaises(Exception):
                svc._resolve_challenge(req, 'GET')
        acquired = svc._solve_semaphore.acquire(timeout=0.1)
        self.assertTrue(acquired)
        if acquired:
            svc._solve_semaphore.release()

    def test_solve_timeout_budget_is_bounded(self):
        # ensure run_async for solve is called with a timeout <= remaining budget (not full maxTimeout*2)
        svc.MAX_CONCURRENT_SOLVES = 1
        svc._solve_semaphore = threading.BoundedSemaphore(1)
        browser = object()
        tab = object()
        challenge_res = _make_res()
        seen = {}

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == 'get_browser':
                return (browser, tab)
            if name == '_evil_logic_async':
                seen['timeout'] = timeout
                return challenge_res
            if name == 'close_browser':
                return None
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'maxTimeout': 10000})
        with mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async):
            svc._resolve_challenge(req, 'GET')
        self.assertIn('timeout', seen)
        self.assertLessEqual(seen['timeout'], 10.5)
        self.assertGreaterEqual(seen['timeout'], 0.5)



class MaxConcurrentSolvesConfigTest(unittest.TestCase):
    def test_invalid_value_falls_back(self):
        with mock.patch.dict(os.environ, {'MAX_CONCURRENT_SOLVES': 'nope'}):
            val = svc._max_concurrent_solves()
        self.assertGreaterEqual(val, 1)

    def test_zero_disables(self):
        with mock.patch.dict(os.environ, {'MAX_CONCURRENT_SOLVES': '0'}):
            self.assertEqual(svc._max_concurrent_solves(), 0)

    def test_negative_clamps_to_zero(self):
        with mock.patch.dict(os.environ, {'MAX_CONCURRENT_SOLVES': '-2'}):
            self.assertEqual(svc._max_concurrent_solves(), 0)

    def test_valid_value(self):
        with mock.patch.dict(os.environ, {'MAX_CONCURRENT_SOLVES': '7'}):
            self.assertEqual(svc._max_concurrent_solves(), 7)





if __name__ == '__main__':
    unittest.main()
import types


class _FakeLock:
    def __init__(self, acquire_result=True):
        self.acquires = []
        self.releases = 0
        self.acquire_result = acquire_result

    def acquire(self, timeout=None):
        self.acquires.append(timeout)
        return self.acquire_result

    def release(self):
        self.releases += 1


class _Clock:
    def __init__(self, values):
        self._values = list(values)
        self._i = 0

    def __call__(self):
        if self._i < len(self._values):
            v = self._values[self._i]
            self._i += 1
            return v
        return self._values[-1]


class ResolveChallengeSessionBudgetTest(unittest.TestCase):
    def setUp(self):
        self._orig_sem = svc._solve_semaphore
        self._orig_max = svc.MAX_CONCURRENT_SOLVES

    def tearDown(self):
        svc._solve_semaphore = self._orig_sem
        svc.MAX_CONCURRENT_SOLVES = self._orig_max

    def test_stale_session_retry_rechecks_budget_and_recomputes_timeout(self):
        svc.MAX_CONCURRENT_SOLVES = 0
        svc._solve_semaphore = None
        browser = object()
        tab = object()
        challenge_res = _make_res()
        lock1 = _FakeLock()
        lock2 = _FakeLock()
        session1 = types.SimpleNamespace(browser=browser, tab=tab, lock=lock1,
                                         lifetime=lambda: 0)
        session2 = types.SimpleNamespace(browser=browser, tab=tab, lock=lock2,
                                         lifetime=lambda: 0)
        sessions_map = {'s1': session2}  # stale on first check
        storage = types.SimpleNamespace(
            get=mock.Mock(side_effect=[(session1, False), (session2, False)]),
            sessions=sessions_map,
        )
        # started, sem-check, remaining-calc, pre-get1, post-get1/lock1, pre-get2,
        # post-get2/lock2, pre-solve recompute, ...
        mono = _Clock([0.0, 1.0, 1.0, 4.0, 4.0, 4.0])
        seen = {}

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == '_evil_logic_async':
                seen['timeout'] = timeout
                return challenge_res
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com',
                             'maxTimeout': 10000, 'session': 's1'})
        with mock.patch.object(svc, 'SESSIONS_STORAGE', storage), \
             mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async), \
             mock.patch.object(svc.time, 'monotonic', side_effect=mono):
            res = svc._resolve_challenge(req, 'GET')

        self.assertEqual(res.status, STATUS_OK)
        self.assertEqual(storage.get.call_count, 2)
        self.assertEqual(lock1.releases, 1)
        self.assertEqual(lock2.releases, 1)
        self.assertEqual(session2.last_used_at, 4.0)
        self.assertTrue(lock1.acquires, 'lock1.acquire was not called')
        self.assertTrue(lock2.acquires, 'lock2.acquire was not called')
        self.assertIsNotNone(lock1.acquires[0], 'session lock acquire must be bounded by timeout')
        self.assertIsNotNone(lock2.acquires[0], 'session lock acquire must be bounded by timeout')
        self.assertGreater(lock1.acquires[0], 0)
        self.assertGreater(lock2.acquires[0], 0)
        self.assertIn('timeout', seen)
        # recomputed after session wait: 10s budget minus >=4s elapsed => <=6s (not original ~10s)
        self.assertLessEqual(seen['timeout'], 6.5)
        self.assertGreaterEqual(seen['timeout'], 0.5)

    def test_session_lock_acquire_timeout_fails_promptly(self):
        svc.MAX_CONCURRENT_SOLVES = 0
        svc._solve_semaphore = None
        browser = object()
        tab = object()
        lock = _FakeLock(acquire_result=False)
        session = types.SimpleNamespace(browser=browser, tab=tab, lock=lock,
                                        lifetime=lambda: 0)
        storage = types.SimpleNamespace(
            get=mock.Mock(return_value=(session, False)),
            sessions={'s1': session},
        )
        mono = _Clock([0.0, 0.1, 0.1, 0.1])
        seen = {}

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == '_evil_logic_async':
                seen['ran'] = True
                return _make_res()
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com',
                             'maxTimeout': 10000, 'session': 's1'})
        with mock.patch.object(svc, 'SESSIONS_STORAGE', storage), \
             mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async), \
             mock.patch.object(svc.time, 'monotonic', side_effect=mono):
            with self.assertRaises(Exception) as ctx:
                svc._resolve_challenge(req, 'GET')

        self.assertNotIn('ran', seen)
        self.assertTrue(lock.acquires)
        self.assertIsNotNone(lock.acquires[0])
        msg = str(ctx.exception).lower()
        self.assertTrue('busy' in msg or 'timeout' in msg or 'exhaust' in msg)

    def test_budget_exhausted_before_session_get_fails_promptly(self):
        svc.MAX_CONCURRENT_SOLVES = 0
        svc._solve_semaphore = None
        storage = types.SimpleNamespace(get=mock.Mock(), sessions={})
        # started=0, sem elapsed=0, remaining calc=0, pre-get budget check=10.1 (exhausted for 10s timeout)
        mono = _Clock([0.0, 10.1, 10.1, 10.1])

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com',
                             'maxTimeout': 10000, 'session': 's1'})
        with mock.patch.object(svc, 'SESSIONS_STORAGE', storage), \
             mock.patch.object(svc.time, 'monotonic', side_effect=mono):
            with self.assertRaises(Exception) as ctx:
                svc._resolve_challenge(req, 'GET')

        storage.get.assert_not_called()
        msg = str(ctx.exception).lower()
        self.assertTrue('busy' in msg or 'timeout' in msg or 'exhaust' in msg)

    def test_non_session_recomputes_timeout_after_browser_startup(self):
        svc.MAX_CONCURRENT_SOLVES = 0
        svc._solve_semaphore = None
        browser = object()
        tab = object()
        challenge_res = _make_res()
        seen = {}
        # started=0, pre-browser/startup check=0.0, post-startup recompute=3.0
        mono = _Clock([0.0, 0.0, 3.0, 3.0])

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == 'get_browser':
                return (browser, tab)
            if name == '_evil_logic_async':
                seen['timeout'] = timeout
                return challenge_res
            if name == 'close_browser':
                return None
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'maxTimeout': 10000})
        with mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async), \
             mock.patch.object(svc.time, 'monotonic', side_effect=mono):
            res = svc._resolve_challenge(req, 'GET')

        self.assertEqual(res.status, STATUS_OK)
        self.assertIn('timeout', seen)
        # 10s budget minus 3s elapsed = 7s max, not original 10s
        self.assertLessEqual(seen['timeout'], 7.5)
        self.assertGreaterEqual(seen['timeout'], 0.5)

    def test_session_storage_timeout_uses_request_timeout_message(self):
        svc.MAX_CONCURRENT_SOLVES = 0
        svc._solve_semaphore = None
        storage = types.SimpleNamespace(get=mock.Mock(side_effect=TimeoutError('boom')), sessions={})
        mono = _Clock([0.0, 1.0, 1.0, 1.0])
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com',
                             'maxTimeout': 10000, 'session': 's1'})
        with mock.patch.object(svc, 'SESSIONS_STORAGE', storage), \
             mock.patch.object(svc.time, 'monotonic', side_effect=mono):
            with self.assertRaises(Exception) as ctx:
                svc._resolve_challenge(req, 'GET')
        self.assertIn('Timeout after 10.0 seconds', str(ctx.exception))
        self.assertIn('[timeout]', str(ctx.exception))

    def test_sub_half_second_budget_is_not_inflated(self):
        svc.MAX_CONCURRENT_SOLVES = 0
        svc._solve_semaphore = None
        browser = object()
        tab = object()
        seen = {}
        mono = _Clock([0.0, 0.0, 9.7, 9.7])  # 0.3s remaining at solve

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == 'get_browser':
                return (browser, tab)
            if name == '_evil_logic_async':
                seen['timeout'] = timeout
                return _make_res()
            if name == 'close_browser':
                return None
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com', 'maxTimeout': 10000})
        with mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async), \
             mock.patch.object(svc.time, 'monotonic', side_effect=mono):
            svc._resolve_challenge(req, 'GET')
        self.assertIn('timeout', seen)
        self.assertAlmostEqual(seen['timeout'], 0.3, delta=0.05)

if __name__ == '__main__':
    unittest.main()
