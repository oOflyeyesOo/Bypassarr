"""Passive CF artifact grace: wait briefly for cf_clearance before 'not detected'."""

import asyncio
import time
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class FakeTab:
    def __init__(self, title='Example Domain', url='https://example.com/'):
        self.title = title
        self.url = url
        self._document_status = 200

    async def evaluate(self, expr):
        if 'window.location.href' in expr:
            return self.url
        if 'document.title' in expr:
            return self.title
        if 'outerHTML' in expr:
            return '{"hasActive":false,"hasPassive":false,"len":100}'
        return None

    async def get_content(self):
        return '<html></html>'

    async def query_selector(self, sel):
        return None

    async def send(self, *a, **k):
        return None


class FakeBrowser:
    cookies = type('C', (), {'get_all': staticmethod(lambda: asyncio.sleep(0, result=[]))})()


class PassiveArtifactGraceTest(unittest.TestCase):
    def test_has_passive_cf_artifacts_true_for_window_opt(self):
        class T:
            async def evaluate(self, expr):
                return True
        self.assertTrue(asyncio.run(svc._has_passive_cf_artifacts(T())))

    def test_has_passive_cf_artifacts_false_on_error(self):
        class T:
            async def evaluate(self, expr):
                raise RuntimeError('boom')
        self.assertFalse(asyncio.run(svc._has_passive_cf_artifacts(T())))

    def test_passive_artifacts_waits_for_clearance_then_reports_solved(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'maxTimeout': 60000})
        tab = FakeTab(title='Example Domain')
        browser = FakeBrowser()

        calls = {'n': 0}

        async def fake_has_clearance(browser_, url, tab_=None):
            calls['n'] += 1
            return calls['n'] >= 2  # appears on second poll

        async def fake_selector_match(tab_):
            return None

        async def fake_scripts_gone(tab_):
            return True

        async def fake_has_passive(tab_):
            return True

        slept = []

        real_sleep = asyncio.sleep

        async def fake_sleep(s):
            slept.append(s)
            await real_sleep(0)

        with mock.patch.object(svc, '_guard_browser_requests', new=mock.AsyncMock()), \
             mock.patch.object(svc, '_navigate', new=mock.AsyncMock()), \
             mock.patch.object(svc, '_wait_page_ready', new=mock.AsyncMock()), \
             mock.patch.object(svc, '_challenge_selector_match', side_effect=fake_selector_match), \
             mock.patch.object(svc, '_challenge_scripts_gone', side_effect=fake_scripts_gone), \
             mock.patch.object(svc, '_has_passive_cf_artifacts', side_effect=fake_has_passive), \
             mock.patch.object(svc, '_has_cf_clearance', side_effect=fake_has_clearance), \
             mock.patch.object(svc, '_post_request_async', new=mock.AsyncMock()), \
             mock.patch.object(svc.utils, 'get_config_log_html', return_value=False), \
             mock.patch.object(svc.utils, 'get_config_disable_media', return_value=False), \
             mock.patch.object(svc.utils, 'get_user_agent', return_value='TestAgent'), \
             mock.patch.object(svc.lifecycle, 'mark', lambda *a, **k: None), \
             mock.patch.object(svc, 'SOLVE_WAIT', 0), \
             mock.patch.object(svc.asyncio, 'sleep', side_effect=fake_sleep):
            res = asyncio.run(svc._evil_logic_async(req, browser, tab, 'GET'))

        self.assertEqual(res.message, 'Challenge solved!')
        self.assertTrue(any(abs(s - 0.15) < 0.05 for s in slept), slept)

    def test_no_artifacts_returns_not_detected_without_wait(self):
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'maxTimeout': 60000})
        tab = FakeTab(title='Example Domain')
        browser = FakeBrowser()

        with mock.patch.object(svc, '_guard_browser_requests', new=mock.AsyncMock()), \
             mock.patch.object(svc, '_navigate', new=mock.AsyncMock()), \
             mock.patch.object(svc, '_wait_page_ready', new=mock.AsyncMock()), \
             mock.patch.object(svc, '_challenge_selector_match', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(svc, '_challenge_scripts_gone', new=mock.AsyncMock(return_value=True)), \
             mock.patch.object(svc, '_has_passive_cf_artifacts', new=mock.AsyncMock(return_value=False)), \
             mock.patch.object(svc, '_has_cf_clearance', new=mock.AsyncMock(return_value=False)), \
             mock.patch.object(svc.utils, 'get_config_log_html', return_value=False), \
             mock.patch.object(svc.utils, 'get_config_disable_media', return_value=False), \
             mock.patch.object(svc.utils, 'get_user_agent', return_value='TestAgent'), \
             mock.patch.object(svc.lifecycle, 'mark', lambda *a, **k: None), \
             mock.patch.object(svc, 'SOLVE_WAIT', 0):
            res = asyncio.run(svc._evil_logic_async(req, browser, tab, 'GET'))

        self.assertEqual(res.message, 'Challenge not detected!')


if __name__ == '__main__':
    unittest.main()
