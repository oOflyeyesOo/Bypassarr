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


if __name__ == '__main__':
    unittest.main()
