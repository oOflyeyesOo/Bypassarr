"""Navigation retry: chrome-error:// or stuck about:blank retries once (200ms backoff), bounded by budget."""

import asyncio
import time
import unittest
from unittest import mock

import flaresolverr_service as svc


class FakeTab:
    def __init__(self, hrefs=None):
        self.hrefs = list(hrefs or [])
        self.eval_calls = 0

    async def evaluate(self, expr):
        self.eval_calls += 1
        if 'location.href' in expr:
            if self.hrefs:
                return self.hrefs.pop(0)
            return 'https://example.com/'
        return None


class NavigationRetryTest(unittest.TestCase):
    def test_retries_once_on_chrome_error_url(self):
        tab = FakeTab(hrefs=['chrome-error://chromewebdata/', 'https://example.com/'])
        calls = []

        async def fake_once(tab_, url):
            calls.append(url)

        with mock.patch.object(svc, '_navigate_once', side_effect=fake_once):
            asyncio.run(svc._navigate(tab, 'https://example.com/', deadline_monotonic=time.monotonic() + 10))

        self.assertEqual(calls, ['https://example.com/', 'https://example.com/'])

    def test_retries_once_on_navigation_exception(self):
        tab = FakeTab(hrefs=['https://example.com/'])
        calls = []

        async def fake_once(tab_, url):
            calls.append(url)
            if len(calls) == 1:
                raise Exception('Browser navigation failed.')

        with mock.patch.object(svc, '_navigate_once', side_effect=fake_once):
            asyncio.run(svc._navigate(tab, 'https://example.com/', deadline_monotonic=time.monotonic() + 10))

        self.assertEqual(len(calls), 2)

    def test_does_not_retry_invalid_url_policy(self):
        tab = FakeTab(hrefs=['about:blank'])
        calls = []

        async def fake_once(tab_, url):
            calls.append(url)
            raise Exception('[invalid_url] Browser navigation blocked by URL policy.')

        with mock.patch.object(svc, '_navigate_once', side_effect=fake_once):
            with self.assertRaises(Exception) as ctx:
                asyncio.run(svc._navigate(tab, 'http://127.0.0.1/', deadline_monotonic=time.monotonic() + 10))
        self.assertIn('invalid_url', str(ctx.exception))
        self.assertEqual(len(calls), 1)

    def test_stuck_about_blank_recovers_without_retry_when_page_loads(self):
        # about:blank initially, then becomes real URL within wait window
        tab = FakeTab(hrefs=['about:blank', 'https://example.com/'])
        calls = []

        async def fake_once(tab_, url):
            calls.append(url)

        real_sleep = asyncio.sleep

        async def fast_sleep(_):
            await real_sleep(0)

        with mock.patch.object(svc, '_navigate_once', side_effect=fake_once), \
             mock.patch.object(svc.asyncio, 'sleep', side_effect=fast_sleep):
            asyncio.run(svc._navigate(tab, 'https://example.com/', deadline_monotonic=time.monotonic() + 10))

        self.assertEqual(len(calls), 1)

    def test_stuck_about_blank_retries_once_when_still_blank(self):
        # stays about:blank during the whole wait window => retry once
        tab = FakeTab(hrefs=['about:blank'] * 50 + ['https://example.com/'])
        calls = []

        async def fake_once(tab_, url):
            calls.append(url)

        real_sleep = asyncio.sleep
        # Make sleeps instant but advance monotonic by patching time.monotonic.
        t = {'now': 1000.0}

        def fake_monotonic():
            return t['now']

        async def fake_sleep(secs):
            t['now'] += max(secs, 0.2)
            await real_sleep(0)

        with mock.patch.object(svc, '_navigate_once', side_effect=fake_once), \
             mock.patch.object(svc.asyncio, 'sleep', side_effect=fake_sleep), \
             mock.patch.object(svc.time, 'monotonic', side_effect=fake_monotonic):
            asyncio.run(svc._navigate(tab, 'https://example.com/', deadline_monotonic=1020.0))

        self.assertEqual(len(calls), 2)

    def test_no_retry_when_budget_exhausted(self):
        tab = FakeTab(hrefs=['chrome-error://chromewebdata/'])
        calls = []

        async def fake_once(tab_, url):
            calls.append(url)

        with mock.patch.object(svc, '_navigate_once', side_effect=fake_once):
            asyncio.run(svc._navigate(tab, 'https://example.com/', deadline_monotonic=time.monotonic() - 1))

        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
