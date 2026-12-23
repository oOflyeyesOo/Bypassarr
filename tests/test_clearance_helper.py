"""Offline tests for _has_cf_clearance (the clearance-cookie exit signal)."""
import json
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
    def __init__(self, title, html):
        self._title = title
        self._html = html

    async def evaluate(self, expression, **kwargs):
        if 'JSON.stringify' in expression and 'outerHTML' in expression:
            return json.dumps({'title': self._title, 'html': self._html})
        raise AssertionError('unexpected evaluate: %s' % expression)


_BENIGN_HTML = ('<html><head><title>Example Domain</title></head><body>'
                '<h1>Example Domain</h1><p>This domain is for use in examples.</p>'
                '</body></html>')


class PageIsChallengeTest(unittest.IsolatedAsyncioTestCase):
    async def test_interstitial_title_is_challenge(self):
        self.assertTrue(await svc._page_is_challenge(
            _ChallengeTab('Just a moment...', _BENIGN_HTML)))

    async def test_active_orchestrate_script_is_challenge(self):
        html = ('<html><head><script src="https://challenges.cloudflare.com/'
                'cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=1">'
                '</script></head><body></body></html>')
        self.assertTrue(await svc._page_is_challenge(
            _ChallengeTab('Example', html)))

    async def test_normal_page_is_not_challenge(self):
        self.assertFalse(await svc._page_is_challenge(
            _ChallengeTab('Example', _BENIGN_HTML)))

    async def test_evaluate_failure_is_not_challenge(self):
        class _BrokenTab:
            async def evaluate(self, expression, **kwargs):
                raise RuntimeError('detached')

        self.assertFalse(await svc._page_is_challenge(_BrokenTab()))


class HtmlChallengeClassifierTest(unittest.TestCase):
    def test_interstitial_title_matches_case_insensitively(self):
        self.assertTrue(svc._html_is_challenge('  just a moment... ', _BENIGN_HTML))

    def test_ddos_guard_title_matches(self):
        self.assertTrue(svc._html_is_challenge('DDoS-Guard', _BENIGN_HTML))

    def test_go_solver_title_variants_match(self):
        for title in ('Please wait',
                      'Checking your browser before accessing example.com.',
                      'Attention Required! | Cloudflare',
                      'Verify you are human',
                      'Access denied'):
            with self.subTest(title=title):
                self.assertTrue(svc._html_is_challenge(title, _BENIGN_HTML))

    def test_go_solver_unconditional_block_and_phrase_markers(self):
        for phrase in ('Sorry, you have been blocked',
                       'Please complete the captcha',
                       'Enable JavaScript and cookies to continue'):
            with self.subTest(phrase=phrase):
                html = '<html><body><p>%s</p></body></html>' % phrase
                self.assertTrue(svc._html_is_challenge('Example', html))

    def test_go_solver_false_positive_vectors(self):
        big = 'content ' * 500
        vectors = {
            'turnstile docs mention': '<html><body><p>Turnstile widget docs</p></body></html>',
            'turnstile response input only': (
                '<html><body><input name="cf-turnstile-response"></body></html>'),
            'cv params on big page': (
                '<html><head><script>window.__CF$cv$params={}</script></head><body>'
                + big + '</body></html>'),
            'chl_opt docs text on big page': (
                '<html><body>' + big + ' cf_chl_opt docs</body></html>'),
            'chl_opt inside template on big page': (
                '<html><body><template>window._cf_chl_opt = {}</template>'
                + big + '</body></html>'),
        }
        for name, html in vectors.items():
            with self.subTest(name=name):
                self.assertFalse(svc._html_is_challenge('Example', html))

    def test_normal_page_is_not_challenge(self):
        self.assertFalse(svc._html_is_challenge('Example Domain', _BENIGN_HTML))

    def test_active_orchestrate_script_is_challenge(self):
        html = ('<html><head><script src="https://challenges.cloudflare.com/'
                'cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=1">'
                '</script></head><body></body></html>')
        self.assertTrue(svc._html_is_challenge('Example', html))

    def test_active_platform_iframe_is_challenge(self):
        html = ('<html><body><iframe src="https://challenges.cloudflare.com/'
                'cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1">'
                '</iframe></body></html>')
        self.assertTrue(svc._html_is_challenge('Example', html))

    def test_inline_cf_chl_opt_is_challenge(self):
        html = ('<html><head><script>window._cf_chl_opt = {"cvId": "3"};'
                '</script></head><body>wait</body></html>')
        self.assertTrue(svc._html_is_challenge('Example', html))

    def test_active_challenge_id_is_challenge(self):
        html = ('<html><body><div id="challenge-running">One moment...</div>'
                '</body></html>')
        self.assertTrue(svc._html_is_challenge('Example', html))

    def test_turnstile_wrapper_is_challenge_but_embedded_widget_is_not(self):
        wrapper = '<html><body><div id="turnstile-wrapper"></div></body></html>'
        self.assertTrue(svc._html_is_challenge('Example', wrapper))
        widget = ('<html><body><form><div class="cf-turnstile" data-sitekey="k">'
                  '</div></form><script src="https://challenges.cloudflare.com/'
                  'turnstile/v0/api.js"></script></body></html>')
        self.assertFalse(svc._html_is_challenge('Example', widget))

    def test_noise_blocks_are_stripped_before_marker_search(self):
        html = ('<html><head><style>.challenge-running{width:100%}</style>'
                '<title>Example</title></head><body>'
                '<!-- _cf_chl_opt = {} challenge-platform orchestrate -->'
                '<noscript><div id="challenge-running">Checking your browser</div></noscript>'
                '<template><div class="cf-error-details">Just a moment...</div></template>'
                '<textarea>_cf_chl_opt = {}</textarea>'
                '<p>Normal content here.</p></body></html>')
        self.assertFalse(svc._html_is_challenge('Example', html))

    def test_jsd_telemetry_on_tiny_page_is_challenge(self):
        html = ('<html><head><script src="https://challenges.cloudflare.com/'
                'cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></head>'
                '<body></body></html>')
        self.assertTrue(svc._html_is_challenge('Example', html))

    def test_jsd_telemetry_on_content_page_is_not_challenge(self):
        body = '<p>' + ('Real content paragraph. ' * 200) + '</p>'
        html = ('<html><head><script src="https://challenges.cloudflare.com/'
                'cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></head>'
                '<body>' + body + '</body></html>')
        self.assertFalse(svc._html_is_challenge('Example', html))

    def test_cv_params_telemetry_only_counts_on_tiny_page(self):
        tiny = ('<html><head><script>window.__CF$cv$params={r:"1",t:"2"};'
                '</script></head><body></body></html>')
        self.assertTrue(svc._html_is_challenge('Example', tiny))
        big = ('<html><head><script>window.__CF$cv$params={r:"1",t:"2"};'
               '</script></head><body><p>' + ('Real content. ' * 300)
               + '</p></body></html>')
        self.assertFalse(svc._html_is_challenge('Example', big))

    def test_small_interstitial_phrase_is_challenge(self):
        html = ('<html><body><p>Checking your browser before accessing the site.'
                '</p></body></html>')
        self.assertTrue(svc._html_is_challenge('Example', html))

    def test_phrase_in_large_article_is_not_challenge(self):
        html = ('<html><body><h1>Just a moment</h1><p>'
                + ('This is a normal article body. ' * 200)
                + '</p></body></html>')
        self.assertFalse(svc._html_is_challenge('Example', html))


if __name__ == '__main__':
    unittest.main()
