"""Tests for the bounded Turnstile token loop (src/flaresolverr_service.py).

Rules under test:

  * a new token in the response input ends the loop and is cached;
  * once the deadline passes the loop raises a classified
    [turnstile_unsolved] error instead of relying on the outer
    maxTimeout cancellation;
  * a token that appears on the final check is still returned.

Everything runs offline: click_verify_async is mocked and the tab is a
minimal fake.
"""

import asyncio
import time
import unittest
from unittest import mock

import flaresolverr_service as svc


class FakeTab:
    """Minimal Tab stand-in: token reads are served from a scripted list."""

    def __init__(self, tokens, sitekey=''):
        self.tokens = list(tokens)
        self.sitekey = sitekey

    async def evaluate(self, script, **kwargs):
        if 'data-sitekey' in script:
            return self.sitekey
        if 'cf-turnstile-response' in script:
            return self.tokens.pop(0) if self.tokens else ''
        return None  # focus reset and other scripts


class TurnstileTokenLoopTest(unittest.TestCase):
    def run_loop(self, tab, url, deadline=None):
        return asyncio.run(svc._get_turnstile_token_async(
            tab, tabs=0, url=url, deadline=deadline))

    def test_new_token_is_returned_and_cached(self):
        url = 'https://loop-one.example/'
        with mock.patch.object(svc, 'click_verify_async', new=mock.AsyncMock()):
            self.assertEqual(
                self.run_loop(FakeTab(['', 'TOKEN-A'], sitekey='test-sitekey'), url),
                'TOKEN-A')
        self.assertEqual(svc._turnstile_cache_get('test-sitekey', url), 'TOKEN-A')

    def test_deadline_raises_classified_error_without_clicking(self):
        click = mock.AsyncMock()
        with mock.patch.object(svc, 'click_verify_async', new=click):
            with self.assertRaises(Exception) as ctx:
                self.run_loop(FakeTab(['']), 'https://loop-two.example/',
                              deadline=time.time() - 1)
        click.assert_not_called()
        self.assertIn('[turnstile_unsolved]', str(ctx.exception))

    def test_token_found_on_final_check_is_returned(self):
        with mock.patch.object(svc, 'click_verify_async', new=mock.AsyncMock()):
            token = self.run_loop(FakeTab(['', 'TOKEN-LAST']),
                                  'https://loop-three.example/',
                                  deadline=time.time() - 1)
        self.assertEqual(token, 'TOKEN-LAST')


if __name__ == '__main__':
    unittest.main()
