"""Offline tests for _has_cf_clearance (the clearance-cookie exit signal)."""
import sys
import types
import unittest

sys.path.insert(0, 'src')

import flaresolverr_service as svc


def _cookie(name='cf_clearance', value='tok', domain='.example.com', expires=1899999999):
    return types.SimpleNamespace(name=name, value=value, domain=domain, expires=expires)


class _Cookies:
    def __init__(self, cookies):
        self._cookies = cookies

    async def get_all(self):
        return self._cookies


class _Browser:
    def __init__(self, cookies):
        self.cookies = _Cookies(cookies)


class HasCfClearanceTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_clearance_matches_host(self):
        browser = _Browser([_cookie()])
        self.assertTrue(await svc._has_cf_clearance(browser, 'https://example.com/page'))
        self.assertTrue(await svc._has_cf_clearance(browser, 'https://sub.example.com/page'))

    async def test_expired_clearance_does_not_count(self):
        browser = _Browser([_cookie(expires=1)])
        self.assertFalse(await svc._has_cf_clearance(browser, 'https://example.com/page'))

    async def test_other_domain_does_not_count(self):
        browser = _Browser([_cookie(domain='.other.com')])
        self.assertFalse(await svc._has_cf_clearance(browser, 'https://example.com/page'))

    async def test_other_cookie_name_does_not_count(self):
        browser = _Browser([_cookie(name='cf_chl_rc_ni')])
        self.assertFalse(await svc._has_cf_clearance(browser, 'https://example.com/page'))

    async def test_empty_value_and_bad_url_do_not_count(self):
        browser = _Browser([_cookie(value='')])
        self.assertFalse(await svc._has_cf_clearance(browser, 'https://example.com/page'))
        self.assertFalse(await svc._has_cf_clearance(_Browser([_cookie()]), 'not-a-url'))

    async def test_empty_domain_does_not_count(self):
        browser = _Browser([_cookie(domain='')])
        self.assertFalse(await svc._has_cf_clearance(browser, 'https://example.com/page'))

    async def test_host_only_cookie_covers_only_its_exact_host(self):
        browser = _Browser([_cookie(domain='example.com')])
        self.assertTrue(await svc._has_cf_clearance(browser, 'https://example.com/page'))
        self.assertFalse(await svc._has_cf_clearance(browser, 'https://sub.example.com/page'))


class _ChallengeTab:
    def __init__(self, title, scripts_gone):
        self._title = title
        self._scripts_gone = scripts_gone

    async def evaluate(self, expression, **kwargs):
        if 'document.title' in expression:
            return self._title
        return self._scripts_gone


class PageIsChallengeTest(unittest.IsolatedAsyncioTestCase):
    async def test_interstitial_title_is_challenge(self):
        self.assertTrue(await svc._page_is_challenge(
            _ChallengeTab('Just a moment...', True)))

    async def test_active_orchestrate_script_is_challenge(self):
        self.assertTrue(await svc._page_is_challenge(
            _ChallengeTab('Example', False)))

    async def test_normal_page_is_not_challenge(self):
        self.assertFalse(await svc._page_is_challenge(
            _ChallengeTab('Example', True)))


class IsolatedContextCookiesTest(unittest.IsolatedAsyncioTestCase):
    async def test_isolated_tab_reads_from_its_own_context(self):
        calls = []

        class _IsolatedTab:
            def __init__(self):
                self._standby_context = 'ctx-123'

        class _DefaultBrowser:
            def __init__(self):
                self.cookies = self

            async def get_all(self):
                raise AssertionError('Should not read default browser context cookies')

            async def send(self, command):
                calls.append(command)
                return [_cookie(name='cf_clearance', value='isolated-token')]

        self.assertTrue(await svc._has_cf_clearance(
            _DefaultBrowser(), 'https://example.com/page', _IsolatedTab()))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].gi_frame.f_locals['browser_context_id'], 'ctx-123')

    async def test_isolated_tab_sets_cookies_in_its_own_context(self):
        calls = []

        class _IsolatedTab:
            def __init__(self):
                self._standby_context = 'ctx-456'

            async def send(self, command):
                raise AssertionError('Should not send browserContextId on a tab target')

        class _DefaultBrowser:
            async def send(self, command):
                calls.append(command)

        await svc._set_context_cookies(_DefaultBrowser(), _IsolatedTab(), ['p1'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].gi_frame.f_locals['browser_context_id'], 'ctx-456')


if __name__ == '__main__':
    unittest.main()
