import unittest
from datetime import datetime, timedelta
from unittest import mock

from sessions import Session


class SessionLifetimeTests(unittest.TestCase):
    def test_lifetime_uses_current_time_minus_created_at(self):
        created = datetime(2026, 1, 1, 12, 0, 0)
        session = Session(session_id='s1', browser=object(), tab=object(), created_at=created)
        fixed_now = datetime(2026, 1, 1, 12, 0, 30)

        with mock.patch('sessions.datetime') as mock_datetime:
            mock_datetime.now.return_value = fixed_now
            lifetime = session.lifetime()

        self.assertEqual(lifetime, timedelta(seconds=30))

    def test_lifetime_zero_when_same_time(self):
        created = datetime(2026, 1, 1, 12, 0, 0)
        session = Session(session_id='s1', browser=object(), tab=object(), created_at=created)

        with mock.patch('sessions.datetime') as mock_datetime:
            mock_datetime.now.return_value = created
            lifetime = session.lifetime()

        self.assertEqual(lifetime, timedelta(0))


from sessions import Session, SessionsStorage
import threading
import time


class SessionIdleReapTests(unittest.TestCase):
    def test_reap_idle_destroys_only_expired_sessions(self):
        storage = SessionsStorage()
        now = time.monotonic()
        old = Session(session_id='old', browser=object(), tab=object(),
                      created_at=datetime.now(), last_used_at=now - 100)
        fresh = Session(session_id='fresh', browser=object(), tab=object(),
                        created_at=datetime.now(), last_used_at=now)
        storage.sessions = {'old': old, 'fresh': fresh}

        with mock.patch.object(storage, 'destroy', return_value=True) as mock_destroy:
            removed = storage.reap_idle(max_idle_seconds=60)

        self.assertEqual(removed, 1)
        mock_destroy.assert_called_once()
        self.assertEqual(mock_destroy.call_args.args[0], 'old')

    def test_reap_idle_disabled_when_zero(self):
        storage = SessionsStorage()
        old = Session(session_id='old', browser=object(), tab=object(),
                      created_at=datetime.now(), last_used_at=time.monotonic() - 9999)
        storage.sessions = {'old': old}
        with mock.patch.object(storage, 'destroy') as mock_destroy:
            self.assertEqual(storage.reap_idle(max_idle_seconds=0), 0)
        mock_destroy.assert_not_called()

    def test_reap_idle_skips_busy_session(self):
        storage = SessionsStorage()
        busy = Session(session_id='busy', browser=object(), tab=object(),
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
