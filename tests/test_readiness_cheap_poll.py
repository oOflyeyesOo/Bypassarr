"""Cheap readiness polling: title + stripped HTML scan, length-stable, capped."""

import asyncio
import time
import unittest

import flaresolverr_service as svc


class FakeTab:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0
        self.exprs = []

    async def evaluate(self, expr):
        self.calls += 1
        self.exprs.append(expr)
        if not self._responses:
            return '{"rs":"complete","title":"","len":0,"hasMarker":false}'
        v = self._responses.pop(0)
        if isinstance(v, Exception):
            raise v
        return v


class CheapReadinessPollTest(unittest.TestCase):
    def test_complete_returns_immediately(self):
        tab = FakeTab(['{"rs":"complete","title":"ok","len":100,"hasMarker":false}'])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))
        self.assertEqual(tab.calls, 1)

    def test_length_stable_two_rounds_returns(self):
        # baseline + 2 stable rounds (same length) => return
        tab = FakeTab([
            '{"rs":"loading","title":"","len":50,"hasMarker":false}',  # baseline
            '{"rs":"loading","title":"","len":50,"hasMarker":false}',  # stable 1
            '{"rs":"loading","title":"","len":50,"hasMarker":false}',  # stable 2 -> return
        ])
        start = time.monotonic()
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30, max_wait=2.0))
        elapsed = time.monotonic() - start
        self.assertEqual(tab.calls, 3)
        self.assertLess(elapsed, 1.5)

    def test_length_changes_resets_stability(self):
        tab = FakeTab([
            '{"rs":"loading","title":"","len":10,"hasMarker":false}',
            '{"rs":"loading","title":"","len":20,"hasMarker":false}',  # changed
            '{"rs":"loading","title":"","len":20,"hasMarker":false}',  # stable 1
            '{"rs":"loading","title":"","len":20,"hasMarker":false}',  # stable 2 -> return
        ])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30, max_wait=2.0))
        self.assertEqual(tab.calls, 4)

    def test_capped_by_remaining_deadline(self):
        tab = FakeTab(['{"rs":"loading","title":"","len":1,"hasMarker":false}'] * 1000)
        start = time.monotonic()
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 0.25, max_wait=5.0))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)
        self.assertGreaterEqual(tab.calls, 1)

    def test_capped_by_max_wait(self):
        tab = FakeTab(['{"rs":"loading","title":"","len":1,"hasMarker":false}'] * 1000)
        start = time.monotonic()
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30, max_wait=0.25))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)

    def test_single_evaluate_contains_title_and_stripped_scan(self):
        # The readiness probe should fetch title/readyState/length/markers in one evaluate.
        tab = FakeTab(['{"rs":"complete","title":"Just a moment...","len":10,"hasMarker":true}'])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))
        self.assertEqual(tab.calls, 1)
        expr = tab.exprs[0]
        self.assertIn('document.title', expr)
        self.assertIn('readyState', expr)
        self.assertIn('outerHTML', expr)
        # stripped scan removes noisy blocks before looking for markers
        self.assertIn('noscript', expr.lower())
        self.assertIn('template', expr.lower())
        self.assertIn('replace', expr)

    def test_detach_error_swallowed(self):
        tab = FakeTab([RuntimeError('detached')])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))  # no raise

    def test_plain_complete_string_compat(self):
        # Back-compat with existing plain readyState string responses.
        tab = FakeTab(['complete'])
        asyncio.run(svc._wait_page_ready(tab, deadline=time.monotonic() + 30))
        self.assertEqual(tab.calls, 1)


if __name__ == '__main__':
    unittest.main()
