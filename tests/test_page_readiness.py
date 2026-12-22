"""Page readiness wait before challenge-detection loop (item 7)."""

import asyncio
import time
import unittest
from unittest import mock

import flaresolverr_service as svc


class FakeTab:
    def __init__(self, states):
        # states: sequence of values or exceptions to return/raise from evaluate
        self._states = list(states)
        self.calls = 0

    async def evaluate(self, expr):
        self.calls += 1
        if not self._states:
            return 'complete'
        v = self._states.pop(0)
        if isinstance(v, Exception):
            raise v
        return v


class PageReadinessTest(unittest.TestCase):
    def test_returns_immediately_when_complete(self):
        tab = FakeTab(['complete'])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))
        self.assertEqual(tab.calls, 1)

    def test_polls_until_complete(self):
        tab = FakeTab(['loading', 'interactive', 'complete'])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))
        self.assertEqual(tab.calls, 3)

    def test_bounded_by_max_wait(self):
        tab = FakeTab(['loading'] * 1000)
        start = time.monotonic()
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30, max_wait=0.2))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)
        self.assertGreaterEqual(tab.calls, 1)

    def test_bounded_by_deadline(self):
        tab = FakeTab(['loading'] * 1000)
        start = time.monotonic()
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 0.2, max_wait=5.0))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)

    def test_swallows_detach_errors(self):
        tab = FakeTab([RuntimeError('detached')])
        # Should not raise
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))

    def test_no_hang_when_deadline_passed(self):
        tab = FakeTab(['loading'])
        start = time.monotonic()
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() - 1))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.5)
        self.assertEqual(tab.calls, 0)


if __name__ == '__main__':
    unittest.main()
