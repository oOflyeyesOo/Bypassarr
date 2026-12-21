"""Tests for per-session lock serialization (src/sessions.py / flaresolverr_service.py)."""
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import flaresolverr_service as svc
import sessions
from dtos import V1RequestBase, ChallengeResolutionT, STATUS_OK


class _Tab:
    pass


class _Browser:
    stopped = False
    _process_pid = None


def _make_session():
    return sessions.Session('s1', _Browser(), _Tab(), datetime.now())


def _res():
    return ChallengeResolutionT({'status': STATUS_OK, 'message': 'ok', 'result': None})


def _close_coro(coro):
    try:
        coro.close()
    except Exception:
        pass


class SessionLockSerializationTest(unittest.TestCase):
    def test_timed_out_destroy_never_closes_a_busy_session_later(self):
        storage = sessions.SessionsStorage()
        session = _make_session()
        storage.sessions['s1'] = session
        session.lock = storage._id_lock('s1')
        req = V1RequestBase({'cmd': 'sessions.destroy', 'session': 's1', 'maxTimeout': 50})
        results = []

        with mock.patch.object(svc, 'SESSIONS_STORAGE', storage), \
                mock.patch.object(sessions.utils, 'close_browser') as close, \
                self.assertLogs(level='INFO') as logs:
            worker = threading.Thread(target=lambda: results.append(svc.controller_v1_endpoint(req)))
            with session.lock:
                worker.start()
                worker.join(timeout=1)
                finished = not worker.is_alive()
            worker.join(timeout=1)
            self.assertTrue(finished)
            self.assertIn('[timeout]', results[0].message)
            self.assertIn('last_stage=session_destroy', str(logs.output))
            self.assertIs(storage.sessions['s1'], session)
            close.assert_not_called()
            self.assertTrue(storage.destroy('s1'))
            close.assert_awaited_once_with(session.browser)

    def test_busy_session_lookup_respects_request_timeout(self):
        storage = sessions.SessionsStorage()
        req = V1RequestBase({'session': 's1', 'maxTimeout': 50})
        errors = []

        def worker():
            try:
                svc._resolve_challenge(req, 'GET')
            except Exception as exc:
                errors.append(str(exc))

        with mock.patch.object(svc, 'SESSIONS_STORAGE', storage), \
                mock.patch.object(storage, '_create_locked') as create:
            thread = threading.Thread(target=worker)
            with storage._id_lock('s1'):
                thread.start()
                thread.join(timeout=1)
                finished = not thread.is_alive()
            thread.join(timeout=1)
            self.assertTrue(finished)
            create.assert_not_called()
            self.assertIn('Timeout', errors[0])

    def test_concurrent_solves_on_same_session_do_not_overlap(self):
        session = _make_session()
        events = []
        lock = threading.Lock()
        start_barrier = threading.Barrier(2)

        def fake_run_async(coro, timeout=None):
            name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
            _close_coro(coro)
            if name == '_evil_logic_async':
                with lock:
                    events.append(('start', time.monotonic()))
                time.sleep(0.1)
                with lock:
                    events.append(('end', time.monotonic()))
                return _res()
            if name == 'close_browser':
                return None
            return None

        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com',
                             'maxTimeout': 60000, 'session': 's1'})

        with mock.patch.object(svc, 'SESSIONS_STORAGE') as storage, \
             mock.patch.object(svc.utils, 'run_async', side_effect=fake_run_async):
            storage.get.return_value = (session, False)
            storage.sessions = {'s1': session}

            results = []

            def worker():
                start_barrier.wait(timeout=2)
                try:
                    results.append(svc._resolve_challenge(req, 'GET'))
                except Exception as e:
                    results.append(e)

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start(); t2.start()
            t1.join(timeout=5); t2.join(timeout=5)

        self.assertEqual(len(results), 2)
        for r in results:
            self.assertIsInstance(r, ChallengeResolutionT)
        starts = [t for kind, t in events if kind == 'start']
        ends = [t for kind, t in events if kind == 'end']
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(ends), 2)
        timeline = sorted(events, key=lambda x: x[1])
        kinds = [k for k, _ in timeline]
        self.assertEqual(kinds, ['start', 'end', 'start', 'end'])


class SessionDestroyCloseFailureTest(unittest.TestCase):
    def test_destroy_returns_true_and_removes_session_when_close_raises(self):
        storage = sessions.SessionsStorage()
        session = _make_session()
        storage.sessions['s1'] = session
        storage._id_locks['s1'] = session.lock

        def fake_run_async(coro, timeout=None):
            try:
                coro.close()
            except Exception:
                pass
            raise RuntimeError('close failed')

        with mock.patch.object(sessions.utils, 'close_browser', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(sessions.utils, 'run_async', side_effect=fake_run_async):
            result = storage.destroy('s1')

        self.assertTrue(result)
        self.assertNotIn('s1', storage.sessions)


class SessionDestroyWaitsForLockTest(unittest.TestCase):
    def test_destroy_waits_for_session_lock(self):
        storage = sessions.SessionsStorage()
        session = _make_session()
        storage.sessions['s1'] = session
        storage._id_locks['s1'] = session.lock

        entered = threading.Event()
        release = threading.Event()

        def hold_lock():
            with session.locked():
                entered.set()
                release.wait(timeout=2)

        t = threading.Thread(target=hold_lock)
        t.start()
        self.assertTrue(entered.wait(timeout=2))

        destroy_result = {}

        def do_destroy():
            def fake_run_async(coro, timeout=None):
                try:
                    coro.close()
                except Exception:
                    pass
                return None

            with mock.patch.object(sessions.utils, 'close_browser', new=mock.AsyncMock(return_value=None)), \
                 mock.patch.object(sessions.utils, 'run_async', side_effect=fake_run_async):
                destroy_result['ok'] = storage.destroy('s1')

        t2 = threading.Thread(target=do_destroy)
        t2.start()
        time.sleep(0.05)
        self.assertNotIn('ok', destroy_result)  # blocked
        release.set()
        t2.join(timeout=2)
        t.join(timeout=2)
        self.assertTrue(destroy_result.get('ok'))


class SessionLifecycleTest(unittest.TestCase):
    def test_unused_ids_do_not_retain_locks(self):
        import gc
        storage = sessions.SessionsStorage()
        self.assertFalse(storage.destroy('missing'))
        gc.collect()
        self.assertNotIn('missing', storage._id_locks)

    def test_waiter_keeps_same_lock_across_replacement(self):
        storage = sessions.SessionsStorage()
        with mock.patch.object(sessions.utils, 'get_browser', new=mock.Mock()), \
             mock.patch.object(sessions.utils, 'close_browser', new=mock.Mock()), \
             mock.patch.object(sessions.utils, 'run_async', return_value=(object(), object())):
            first, _ = storage.create('s1')
            waiter_lock = storage._id_lock('s1')
            self.assertIs(first.lock, waiter_lock)
            del first
            self.assertTrue(storage.destroy('s1'))
            replacement, _ = storage.create('s1')
            self.assertIs(replacement.lock, waiter_lock)

    def test_failed_cleanup_does_not_log_id_or_exception(self):
        storage = sessions.SessionsStorage()
        storage.sessions['private-id'] = _make_session()
        with mock.patch.object(sessions.utils, 'close_browser', new=mock.Mock(
                side_effect=RuntimeError('private-detail'))), self.assertLogs(level='WARNING') as logs:
            self.assertTrue(storage.destroy('private-id'))
        self.assertNotIn('private-id', '\n'.join(logs.output))
        self.assertNotIn('private-detail', '\n'.join(logs.output))


if __name__ == '__main__':
    unittest.main()
