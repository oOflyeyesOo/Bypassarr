"""Unit tests for scoping returned cookies to the requested page (item 6).

Mirrors Byparr PR #409: only cookies applicable to the requested (and final
redirect) URL host should be returned, so unrelated third-party cookies do not
break clients.
"""

import unittest

import flaresolverr_service as svc


class CookieScopeTest(unittest.TestCase):
    def test_keeps_cookies_for_requested_host_and_dot_domain(self):
        cookies = [
            {'name': 'cf_clearance', 'value': 'ok', 'domain': '.example.com'},
            {'name': 'session', 'value': 's1', 'domain': 'example.com'},
            {'name': '__cf_bm', 'value': 'bm', 'domain': '.example.com'},
        ]
        out = svc._filter_cookies_for_urls(cookies, 'https://example.com/path')
        self.assertEqual([c['name'] for c in out], ['cf_clearance', 'session', '__cf_bm'])

    def test_drops_unrelated_third_party_cookies(self):
        cookies = [
            {'name': 'cf_clearance', 'value': 'ok', 'domain': '.example.com'},
            {'name': 'RedirectDomains', 'value': 'iqoption.com,fxclube.com', 'domain': '.iqoption.net'},
            {'name': '_ga', 'value': 'GA1', 'domain': '.google.com'},
        ]
        out = svc._filter_cookies_for_urls(cookies, 'https://example.com/path')
        self.assertEqual([c['name'] for c in out], ['cf_clearance'])
        self.assertNotIn('iqoption.com,fxclube.com', str(out))

    def test_keeps_subdomain_match_for_domain_cookie(self):
        cookies = [
            {'name': 'cf_clearance', 'value': 'ok', 'domain': '.example.com'},
        ]
        out = svc._filter_cookies_for_urls(cookies, 'https://sub.example.com/')
        self.assertEqual(len(out), 1)

    def test_host_only_cookie_does_not_match_subdomain(self):
        # No leading dot => host-only cookie.
        cookies = [
            {'name': 'hostonly', 'value': 'v', 'domain': 'example.com'},
        ]
        out = svc._filter_cookies_for_urls(cookies, 'https://sub.example.com/')
        self.assertEqual(out, [])

    def test_host_only_cookie_matches_exact_host(self):
        cookies = [
            {'name': 'hostonly', 'value': 'v', 'domain': 'example.com'},
        ]
        out = svc._filter_cookies_for_urls(cookies, 'https://example.com/')
        self.assertEqual([c['name'] for c in out], ['hostonly'])

    def test_redirect_final_url_host_is_kept(self):
        # Cookie set on landing host should not be dropped when redirect moved the page.
        cookies = [
            {'name': 'cf_clearance', 'value': 'ok', 'domain': '.landing.com'},
            {'name': 'sess', 'value': '1', 'domain': '.final.com'},
            {'name': 'evil', 'value': 'x', 'domain': '.other.com'},
        ]
        out = svc._filter_cookies_for_urls(
            cookies,
            'https://landing.com/start',
            'https://final.com/arrived',
        )
        self.assertEqual({c['name'] for c in out}, {'cf_clearance', 'sess'})

    def test_empty_domain_cookie_dropped(self):
        cookies = [{'name': 'nodomain', 'value': 'x', 'domain': ''}]
        out = svc._filter_cookies_for_urls(cookies, 'https://example.com/')
        self.assertEqual(out, [])

    def test_no_urls_returns_empty(self):
        cookies = [{'name': 'cf_clearance', 'value': 'ok', 'domain': '.example.com'}]
        self.assertEqual(svc._filter_cookies_for_urls(cookies), [])

    def test_none_cookies_returns_empty(self):
        self.assertEqual(svc._filter_cookies_for_urls(None, 'https://example.com/'), [])


if __name__ == '__main__':
    unittest.main()
