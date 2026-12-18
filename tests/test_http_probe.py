"""Tests for the opt-in no-browser HTTP probe (src/flaresolverr_service.py).

Rules under test:

  * a plain 200 page with no challenge markers may skip the browser;
  * a Cloudflare error status, challenge marker or cf-mitigated header
    always falls through to the real browser;
  * requests carrying identity, a session, a wait, a screenshot,
    cookie-only or tabs_till_verify never take the probe.
"""

import unittest

import flaresolverr_service as svc
from dtos import V1RequestBase


class LooksLikeChallengeTests(unittest.TestCase):
    def test_plain_page_passes(self):
        self.assertFalse(svc._looks_like_challenge(
            200, '<html><body>hello</body></html>', {'server': 'nginx'}))

    def test_cloudflare_error_status_is_challenge(self):
        self.assertTrue(svc._looks_like_challenge(403, 'denied', {'server': 'cloudflare'}))

    def test_challenge_marker_in_body(self):
        self.assertTrue(svc._looks_like_challenge(
            200, '<title>Just a moment...</title>', {'server': 'cloudflare'}))

    def test_cf_mitigated_header(self):
        self.assertTrue(svc._looks_like_challenge(200, 'ok', {'cf-mitigated': 'challenge'}))

    def test_error_status_falls_through(self):
        self.assertTrue(svc._looks_like_challenge(404, 'not found', {}))


class ProbeAllowedTests(unittest.TestCase):
    def test_plain_get_allowed(self):
        self.assertTrue(svc._probe_allowed(V1RequestBase({'url': 'https://example.com'})))

    def test_identity_fields_block_probe(self):
        cases = ({'session': 's'}, {'proxy': {'url': 'http://p:8080'}},
                 {'cookies': [{'name': 'a', 'value': 'b'}]},
                 {'headers': [{'name': 'a', 'value': 'b'}]},
                 {'userAgent': 'ua'}, {'returnOnlyCookies': True},
                 {'returnScreenshot': True}, {'waitInSeconds': 1},
                 {'tabs_till_verify': 3})
        for case in cases:
            req = V1RequestBase({'url': 'https://example.com', **case})
            self.assertFalse(svc._probe_allowed(req), case)


if __name__ == '__main__':
    unittest.main()
