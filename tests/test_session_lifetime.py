import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sessions import Session, SessionsStorage


class _FakeCookies:
    async def get_all(self):
        return []


class _FakeTab:
    """EngineTab-shaped tab: evaluate/send/close are awaitable."""

    def __init__(self):
        self.evaluate = mock.AsyncMock(return_value=1)
        self.send = mock.AsyncMock()
        self.close = mock.AsyncMock()


class _FakeBrowser:
    """EngineBrowser-shaped fake: stopped property, create_context, cookies, close."""

    def __init__(self, stopped=False):
        self._stopped = stopped
        self._process_pid = None
        self.contexts = []
        self.version = 'Firefox/159.0'
        self.cookies = _FakeCookies()
        self.close = mock.AsyncMock()
        self.create_context = mock.AsyncMock(
            side_effect=lambda url='about:blank': _FakeTab())

    @property
    def stopped(self):
        return self._stopped


def _tab():
    return _FakeTab()


def _browser():
    return _FakeBrowser()


def _pair():
    return _browser(), _tab()


class SessionLifetimeTests(unittest.TestCase):
    def test_lifetime_uses_current_time_minus_created_at(self):
        created = datetime(2026, 1, 1, 12, 0, 0)
        session = Session(session_id='s1', browser=_browser(), tab=_tab(), created_at=created)
        fixed_now = datetime(2026, 1, 1, 12, 0, 30)

        with mock.patch('sessions.datetime') as mock_datetime:
            mock_datetime.now.return_value = fixed_now
            lifetime = session.lifetime()

        self.assertEqual(lifetime, timedelta(seconds=30))

    def test_lifetime_zero_when_same_time(self):
        created = datetime(2026, 1, 1, 12, 0, 0)
        session = Session(session_id='s1', browser=_browser(), tab=_tab(), created_at=created)

        with mock.patch('sessions.datetime') as mock_datetime:
            mock_datetime.now.return_value = created
            lifetime = session.lifetime()

        self.assertEqual(lifetime, timedelta(0))


class SessionCapacityTests(unittest.TestCase):
    @mock.patch('sessions.MAX_SESSIONS', 1)
    def test_reservation_counts_during_startup_and_releases_after_destroy(self):
        storage = SessionsStorage()

        def launch(coro, timeout=None):
            coro.close()
            with self.assertRaisesRegex(RuntimeError, 'limit reached'):
                storage.create('other')
            return _pair()

        with mock.patch('sessions.utils.run_async', side_effect=launch):
            storage.create('first')
            with self.assertRaisesRegex(RuntimeError, 'limit reached'):
                storage.get('other')
        with mock.patch.object(storage, '_is_alive', return_value=True), \
                mock.patch.object(storage, '_over_memory_limit', return_value=False):
            self.assertFalse(storage.get('first')[1])
        with mock.patch('sessions.utils.close_browser', new_callable=mock.AsyncMock):
            storage.destroy('first')
        with mock.patch('sessions.utils.run_async', side_effect=launch):
            self.assertTrue(storage.create('other-id')[1])

    @mock.patch('sessions.MAX_SESSIONS', 1)
    def test_failed_startup_returns_capacity(self):
        storage = SessionsStorage()
        with mock.patch('sessions.utils.get_browser', new_callable=mock.AsyncMock) as start:
            start.side_effect = [TimeoutError(), _pair()]
            with self.assertRaises(TimeoutError):
                storage.create('failed')
            storage.get('recovered')
        self.assertEqual(storage.session_ids(), ['recovered'])

    @mock.patch('sessions.MAX_SESSIONS', 0)
    def test_zero_disables_limit(self):
        storage = SessionsStorage()
        with mock.patch('sessions.utils.get_browser', new_callable=mock.AsyncMock,
                        return_value=_pair()):
            for index in range(10):
                storage.create(str(index))
        self.assertEqual(len(storage.session_ids()), 10)


class SessionIdleReapTests(unittest.TestCase):
    def test_disabled_reaper_starts_no_worker(self):
        with mock.patch('sessions.SESSION_IDLE_TTL_SECONDS', 0), \
                mock.patch('sessions.threading.Thread') as thread:
            with SessionsStorage().idle_reaper():
                thread.assert_not_called()

    def test_reaper_stops_when_server_exits(self):
        storage = SessionsStorage()
        ready = threading.Event()
        workers = []

        def sweep():
            workers.append(threading.current_thread())
            ready.set()

        with mock.patch('sessions.SESSION_IDLE_TTL_SECONDS', 0.01), \
                mock.patch.object(storage, 'reap_idle', side_effect=sweep):
            with storage.idle_reaper():
                self.assertTrue(ready.wait(timeout=2))
            self.assertFalse(workers[0].is_alive())

    def test_reap_idle_destroys_only_expired_sessions(self):
        storage = SessionsStorage()
        now = time.monotonic()
        old = Session(session_id='old', browser=_browser(), tab=_tab(),
                      created_at=datetime.now(), last_used_at=now - 100)
        fresh = Session(session_id='fresh', browser=_browser(), tab=_tab(),
                        created_at=datetime.now(), last_used_at=now)
        storage.sessions = {'old': old, 'fresh': fresh}

        with mock.patch('sessions.utils.close_browser', new_callable=mock.AsyncMock) as close:
            removed = storage.reap_idle(max_idle_seconds=60)

        self.assertEqual(removed, 1)
        close.assert_awaited_once_with(old.browser)
        self.assertEqual(storage.sessions, {'fresh': fresh})

    def test_recheck_after_snapshot(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                storage = SessionsStorage()
                old = Session('s', _browser(), _tab(), datetime.now(),
                              last_used_at=time.monotonic() - 100)
                storage.sessions['s'] = old

                def on_lookup(sid):
                    if replace:
                        storage.sessions[sid] = Session(sid, _browser(), _tab(), datetime.now(),
                                                        last_used_at=old.last_used_at)
                    else:
                        old.last_used_at = time.monotonic()
                    return old.lock

                with mock.patch.object(storage, '_id_lock', side_effect=on_lookup):
                    self.assertEqual(storage.reap_idle(60), 0)
                self.assertIn('s', storage.sessions)

    def test_reap_idle_disabled_when_zero(self):
        storage = SessionsStorage()
        old = Session(session_id='old', browser=_browser(), tab=_tab(),
                      created_at=datetime.now(), last_used_at=time.monotonic() - 9999)
        storage.sessions = {'old': old}
        with mock.patch.object(storage, 'destroy') as mock_destroy:
            self.assertEqual(storage.reap_idle(max_idle_seconds=0), 0)
        mock_destroy.assert_not_called()

    def test_reap_idle_skips_busy_session(self):
        storage = SessionsStorage()
        busy = Session(session_id='busy', browser=_browser(), tab=_tab(),
                       created_at=datetime.now(), last_used_at=time.monotonic() - 100)
        storage.sessions = {'busy': busy}
        lock = storage._id_lock('busy')
        ready = threading.Event()
        release = threading.Event()

        def _hold():
            with lock:
                ready.set()
                release.wait(timeout=2)

        t = threading.Thread(target=_hold)
        t.start()
        ready.wait(timeout=2)
        try:
            self.assertEqual(storage.reap_idle(max_idle_seconds=60), 0)
            self.assertIn('busy', storage.sessions)
        finally:
            release.set()
            t.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
