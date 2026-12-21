"""Offline tests for session liveness probing and recreation."""
import os
import sys
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, 'src')

import sessions


class _Tab:
    def __init__(self, alive=True):
        self._alive = alive

    async def evaluate(self, expression, **kwargs):
        if not self._alive:
            raise RuntimeError('browser closed')
        return 1


def _browser(stopped=False):
    return types.SimpleNamespace(stopped=stopped, stop=lambda: None)


def _session(browser, tab):
    return sessions.Session('s1', browser, tab, datetime.now())


class IsAliveTest(unittest.IsolatedAsyncioTestCase):
    def test_live_session(self):
        self.assertTrue(sessions.SessionsStorage._is_alive(_session(_browser(), _Tab())))

    def test_dead_tab(self):
        self.assertFalse(sessions.SessionsStorage._is_alive(
            _session(_browser(), _Tab(alive=False))))

    def test_stopped_browser(self):
        self.assertFalse(sessions.SessionsStorage._is_alive(
            _session(_browser(stopped=True), _Tab())))

    def test_memory_ceiling_disabled(self):
        with mock.patch.object(sessions, 'SESSION_MAX_MEMORY_MB', 0):
            self.assertFalse(sessions.SessionsStorage._over_memory_limit(
                _session(_browser(), _Tab())))


class CreateRecreatesDeadSessionTest(unittest.TestCase):
    def test_expired_probe_does_not_destroy_session(self):
        storage = sessions.SessionsStorage()
        live = _session(_browser(), _Tab())
        storage.sessions['s1'] = live
        with mock.patch.object(sessions, 'time') as clock, \
                mock.patch.object(storage, '_is_alive', return_value=False), \
                mock.patch.object(storage, 'destroy') as destroy, \
                mock.patch.object(sessions.utils, 'get_browser', new=mock.Mock(side_effect=AssertionError)):
            clock.monotonic.side_effect = [0, 0, 2]
            with self.assertRaises(TimeoutError):
                storage.get('s1', deadline=1)
            destroy.assert_not_called()
            self.assertIs(storage.sessions['s1'], live)

    def test_create_replaces_dead_session(self):
        storage = sessions.SessionsStorage()
        storage.sessions['s1'] = _session(_browser(), _Tab(alive=False))
        fresh_browser, fresh_tab = _browser(), _Tab()
        with mock.patch.object(sessions.utils, 'get_browser',
                               new=mock.AsyncMock(return_value=(fresh_browser, fresh_tab))):
            session, fresh = storage.create('s1')
        self.assertTrue(fresh)
        self.assertIs(session.browser, fresh_browser)

    def test_create_reuses_live_session(self):
        storage = sessions.SessionsStorage()
        live = _session(_browser(), _Tab())
        storage.sessions['s1'] = live
        session, fresh = storage.create('s1')
        self.assertFalse(fresh)
        self.assertIs(session, live)


PROXY = {'url': 'http://proxy.example:8080', 'username': 'u', 'password': 'p'}


class ProxyPreservationTest(unittest.TestCase):
    def test_dead_recreate_preserves_proxy(self):
        storage = sessions.SessionsStorage()
        dead = _session(_browser(), _Tab(alive=False))
        dead.proxy = PROXY
        storage.sessions['s1'] = dead
        fresh_browser, fresh_tab = _browser(), _Tab()
        get_browser = mock.AsyncMock(return_value=(fresh_browser, fresh_tab))
        with mock.patch.object(sessions.utils, 'get_browser', new=get_browser):
            session, fresh = storage.create('s1')
        self.assertTrue(fresh)
        self.assertEqual(get_browser.call_args.args[0], PROXY)
        self.assertEqual(session.proxy, PROXY)

    def test_ttl_recreate_preserves_proxy(self):
        storage = sessions.SessionsStorage()
        live = _session(_browser(), _Tab())
        live.proxy = PROXY
        storage.sessions['s1'] = live
        fresh_browser, fresh_tab = _browser(), _Tab()
        get_browser = mock.AsyncMock(return_value=(fresh_browser, fresh_tab))
        with mock.patch.object(sessions.utils, 'get_browser', new=get_browser):
            session, fresh = storage.get('s1', ttl=timedelta(seconds=-1))
        self.assertTrue(fresh)
        self.assertEqual(session.proxy, PROXY)


class MemoryCeilingConfigTest(unittest.TestCase):
    def test_invalid_env_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {'SESSION_MAX_MEMORY_MB': 'abc'}):
            self.assertEqual(sessions._session_max_memory_mb(), 2048)

    def test_zero_disables_and_valid_value_parses(self):
        with mock.patch.dict(os.environ, {'SESSION_MAX_MEMORY_MB': '0'}):
            self.assertEqual(sessions._session_max_memory_mb(), 0)
        with mock.patch.dict(os.environ, {'SESSION_MAX_MEMORY_MB': '512'}):
            self.assertEqual(sessions._session_max_memory_mb(), 512)


class ProbeTimeoutTest(unittest.TestCase):
    def test_is_alive_uses_timeout(self):
        seen = {}

        class SlowTab:
            async def evaluate(self, expression, **kwargs):
                return 1

        def fake_run_async(coro, timeout=None):
            seen['timeout'] = timeout
            try:
                coro.close()
            except Exception:
                pass
            return 1

        with mock.patch.object(sessions.utils, 'run_async', side_effect=fake_run_async):
            sessions.SessionsStorage._is_alive(_session(_browser(), SlowTab()), timeout=1.5)
        self.assertEqual(seen['timeout'], 1.5)

    def test_get_passes_liveness_timeout(self):
        storage = sessions.SessionsStorage()
        live = _session(_browser(), _Tab())
        storage.sessions['s1'] = live
        seen = {}
        with mock.patch.object(sessions.SessionsStorage, '_is_alive',
                               side_effect=lambda session, timeout=5: seen.setdefault('timeout', timeout) or True):
            storage.get('s1', liveness_timeout=2.0)
        self.assertEqual(seen['timeout'], 2.0)


if __name__ == '__main__':
    unittest.main()
