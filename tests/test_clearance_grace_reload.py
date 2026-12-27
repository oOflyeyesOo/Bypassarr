"""Clearance grace and stale-clearance recovery in the solve loop (item 2)."""

import asyncio
import time
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class FakeTab:
    def __init__(self, titles=None):
        self._titles = list(titles or [])
        self.navigations = []
        self._main_frame = 'm'

    async def evaluate(self, expr):
        s = str(expr)
        if 'document.title' in s:
            if self._titles:
                if len(self._titles) > 1:
                    return self._titles.pop(0)
                return self._titles[0]
            return 'Just a moment...'
        if "input[name='cf-turnstile-response']" in s:
            return ''
        if 'document.readyState' in s or 'outerHTML' in s:
            return '{"rs":"complete","title":"","len":1,"hasMarker":false}'
        if 'window.location.href' in s:
            return 'https://example.com/'
        return ''

    async def query_selector(self, selector):
        return None

    async def get_content(self):
        return '<html>ok</html>'

    async def send(self, *a, **k):
        return None

    async def find(self, *a, **k):
        return None


class FakeBrowser:
    def __init__(self, cookies=None):
        self.cookies = self
        self._cookies = list(cookies or [])

    async def get_all(self):
        return list(self._cookies)


def _cf_cookie(value='tok', domain='.example.com'):
    return type('C', (), {
        'name': 'cf_clearance', 'value': value, 'domain': domain,
        'expires': time.time() + 3600,
    })()


class ClearanceGraceTest(unittest.TestCase):
    def test_grace_waits_for_clearance_after_selectors_gone(self):
        # Challenge initially detected by title. Title then changes and
        # selectors/scripts are gone, but clearance is not present yet.
        # The loop should wait (grace) and break once clearance appears.
        tab = FakeTab(titles=['Just a moment...', 'Example Domain'])
        browser = FakeBrowser(cookies=[])
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'maxTimeout': 30000})

        clearance_calls = {'n': 0}

        async def fake_has_clearance(browser_, url, tab_=None):
            clearance_calls['n'] += 1
            return clearance_calls['n'] >= 3

        async def fake_navigate(tab_, url):
            tab_.navigations.append(url)

        tab._document_status = 200
        with mock.patch.object(svc, '_challenge_selector_match', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(svc, '_challenge_scripts_gone', new=mock.AsyncMock(return_value=True)), \
             mock.patch.object(svc, '_challenge_selectors_absent', new=mock.AsyncMock(return_value=True)), \
             mock.patch.object(svc, '_has_cf_clearance', new=fake_has_clearance), \
             mock.patch.object(svc, '_wait_page_ready', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(svc, '_navigate', new=fake_navigate), \
             mock.patch.object(svc, '_guard_browser_requests', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(svc.utils, 'get_config_log_html', return_value=False), \
             mock.patch.object(svc.utils, 'get_config_disable_media', return_value=False), \
             mock.patch.object(svc.utils, 'get_user_agent', return_value='UA'):
            res = asyncio.run(svc._evil_logic_async(req, browser, tab, 'GET'))

        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertIn('Challenge solved', res.message)
        self.assertGreaterEqual(clearance_calls['n'], 3)

    def test_stale_clearance_persists_then_reload_once(self):
        # Clearance exists but title stays as challenge. After ~5s the code
        # should reload the tab ONCE and continue (then solve when title changes).
        tab = FakeTab(titles=['Just a moment...'])  # stays challenge until reload
        browser = FakeBrowser(cookies=[_cf_cookie()])
        req = V1RequestBase({'cmd': 'request.get', 'url': 'https://example.com/', 'maxTimeout': 60000})

        nav = []

        async def fake_navigate(tab_, url):
            nav.append(url)
            tab_._titles[:] = ['Example Domain']

        async def fake_has_clearance(browser_, url, tab_=None):
            return True

        mono = {'t': 1000.0}
        wall = {'t': 1000000.0}

        def fake_monotonic():
            mono['t'] += 0.2
            return mono['t']

        def fake_time():
            wall['t'] += 0.2
            return wall['t']

        async def fake_sleep(secs):
            step = max(float(secs), 0.2)
            mono['t'] += step
            wall['t'] += step

        tab._document_status = 200
        with mock.patch.object(svc, '_challenge_selector_match', new=mock.AsyncMock(return_value='#cf-challenge-running')), \
             mock.patch.object(svc, '_challenge_scripts_gone', new=mock.AsyncMock(return_value=True)), \
             mock.patch.object(svc, '_challenge_selectors_absent', new=mock.AsyncMock(return_value=True)), \
             mock.patch.object(svc, '_has_cf_clearance', new=fake_has_clearance), \
             mock.patch.object(svc, '_wait_page_ready', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(svc, '_navigate', new=fake_navigate), \
             mock.patch.object(svc, '_guard_browser_requests', new=mock.AsyncMock(return_value=None)), \
             mock.patch.object(svc.utils, 'get_config_log_html', return_value=False), \
             mock.patch.object(svc.utils, 'get_config_disable_media', return_value=False), \
             mock.patch.object(svc.utils, 'get_user_agent', return_value='UA'), \
             mock.patch.object(svc, 'SHORT_TIMEOUT', 0), \
             mock.patch.object(svc.time, 'monotonic', side_effect=fake_monotonic), \
             mock.patch.object(svc.time, 'time', side_effect=fake_time), \
             mock.patch('asyncio.sleep', new=fake_sleep):
            res = asyncio.run(svc._evil_logic_async(req, browser, tab, 'GET'))

        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertIn('Challenge solved', res.message)
        self.assertGreaterEqual(len(nav), 1)
        self.assertEqual(nav[0], 'https://example.com/')
