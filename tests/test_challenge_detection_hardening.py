"""Challenge detection hardening: stripped inactive HTML, broadened titles, passive markers."""

import asyncio
import unittest

import flaresolverr_service as svc


class FakeTab:
    def __init__(self, title='', html='', scripts=None, eval_map=None):
        self.title = title
        self.html = html
        self.scripts = scripts or []
        self.eval_map = eval_map or {}

    async def evaluate(self, expr):
        for key, val in self.eval_map.items():
            if key in expr:
                return val() if callable(val) else val
        if 'document.title' in expr and 'outerHTML' not in expr:
            return self.title
        if 'outerHTML' in expr:
            # Return the JSON shape used by _has_active_challenge_markers
            import json, re
            raw = self.html
            strip = lambda html: re.sub(r'<(style|noscript|template|textarea)\b[^>]*>[\s\S]*?</\1>', ' ', re.sub(r'<!--[\s\S]*?-->', ' ', html), flags=re.I)
            strip2 = lambda html: re.sub(r'<(style|noscript|textarea)\b[^>]*/>', ' ', strip(html), flags=re.I)
            active = strip2(raw)
            lower = active.lower()
            structural_markers = [
                'just a moment','attention required','checking your browser',
                'verify you are human','please wait','ddos-guard','cf-browser-verification',
                'cf-error-details','cf-challenge-running','cf-please-wait',
                'challenge-spinner','challenge-form','challenge-body-text'
            ]
            script_markers = [
                '_cf_chl_opt','challenge-platform','challenges.cloudflare.com','turnstile','cf-challenge'
            ]
            has_passive = '__cf$cv$params' in lower or 'jsd/main.js' in lower
            for_active = re.sub(r'[^\s"\'<>]*jsd/main\.js[^\s"\'<>]*', ' ', lower)
            has_structural = any(m in for_active for m in structural_markers)
            has_script_marker = any(m in for_active for m in script_markers)
            near_empty = len(active) < 3000
            return json.dumps({
                'hasStructural': has_structural,
                'hasScriptMarker': has_script_marker,
                'hasPassive': has_passive,
                'nearEmpty': near_empty,
                'len': len(active),
            })
        if 'document.scripts' in expr or '_challenge_scripts_gone' in expr:
            bad = any(('jsd' not in s and ('challenge-platform' in s or 'orchestrate' in s)) for s in self.scripts)
            return (not bad)
        return None


class TitleMatchingTest(unittest.TestCase):
    def test_broad_title_markers(self):
        for title in [
            'Just a moment...',
            'Please wait while we check your browser',
            'Checking your browser before accessing',
            'Attention Required! | Cloudflare',
            'Verify you are human',
            'Access denied',
            'Access denied | example.com used Cloudflare to restrict access',
        ]:
            self.assertTrue(svc._title_looks_like_challenge(title), title)

    def test_normal_title_not_challenge(self):
        self.assertFalse(svc._title_looks_like_challenge('Example Domain'))
        self.assertFalse(svc._title_looks_like_challenge(''))


class StripInactiveHtmlTest(unittest.TestCase):
    def test_strips_comments_template_noscript_textarea_style(self):
        html = """
        <html><body>
        <!-- cf-challenge -->
        <template>_cf_chl_opt</template>
        <noscript>checking your browser</noscript>
        <textarea>challenge-platform</textarea>
        <style>turnstile</style>
        <script>__CF$cv$params</script>
        <div>real content</div>
        </body></html>
        """
        stripped = svc._strip_inactive_html(html)
        lower = stripped.lower()
        for marker in ['cf-challenge', '_cf_chl_opt', 'checking your browser', 'challenge-platform', 'turnstile']:
            self.assertNotIn(marker, lower)
        self.assertIn('__cf$cv$params', lower)
        self.assertIn('real content', lower)


class ActiveMarkerDecisionTest(unittest.TestCase):
    def test_active_marker_detected_in_visible_html(self):
        # Broad cf-challenge is a script-y/remnant marker: counts only when near-empty.
        tab = FakeTab(title='OK', html='<html><body><div>cf-challenge</div></body></html>', scripts=[])
        self.assertTrue(asyncio.run(svc._has_active_challenge_markers(tab)))

    def test_passive_marker_ignored_when_body_not_near_empty(self):
        body = 'x' * 4000
        html = f'<html><body><script src="/cdn-cgi/challenge-platform/h/b/jsd/main.js"></script><div>{body}</div></body></html>'
        tab = FakeTab(title='OK', html=html, scripts=[])
        self.assertFalse(asyncio.run(svc._has_active_challenge_markers(tab)))

    def test_passive_marker_counts_when_body_near_empty(self):
        html = '<html><body><script>var __CF$cv$params={};</script></body></html>'
        tab = FakeTab(title='OK', html=html, scripts=[])
        self.assertTrue(asyncio.run(svc._has_active_challenge_markers(tab)))

    def test_inactive_html_marker_does_not_trigger(self):
        html = '<html><body><!-- cf-challenge --><template>cf-challenge</template><textarea>cf-challenge</textarea><noscript>cf-challenge</noscript><div>hello</div></body></html>'
        tab = FakeTab(title='OK', html=html, scripts=[])
        self.assertFalse(asyncio.run(svc._has_active_challenge_markers(tab)))

    def test_cleared_page_with_cf_remnants_not_challenge(self):
        # Regression: a cleared page with leftover CF script/remnant markers must not be
        # treated as a live interstitial. This was the post-solve false positive.
        body = ('real page content ' * 200)  # makes stripped body > 3000 chars
        html = (
            '<html><head>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
            '<script>window._cf_chl_opt={cvId: "2"};</script>'
            '<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>'
            '</head><body>'
            f'<main>{body}</main>'
            '<div id="content">Cloudflare Challenge - ScrapingCourse.com</div>'
            '</body></html>'
        )
        tab = FakeTab(title='Cloudflare Challenge - ScrapingCourse.com', html=html, scripts=[])
        self.assertFalse(asyncio.run(svc._has_active_challenge_markers(tab)))

    def test_script_marker_near_empty_still_detected(self):
        # Real interstitial pages are small; script-y markers must still count then.
        html = '<html><body><script>window._cf_chl_opt={};</script><div id="challenge">wait</div></body></html>'
        tab = FakeTab(title='Just a moment...', html=html, scripts=[])
        self.assertTrue(asyncio.run(svc._has_active_challenge_markers(tab)))

    def test_structural_interstitial_marker_detected_even_when_large(self):
        body = ('padding ' * 600)
        html = f'<html><body><div id="cf-challenge-running">running</div><div>{body}</div></body></html>'
        tab = FakeTab(title='Just a moment...', html=html, scripts=[])
        self.assertTrue(asyncio.run(svc._has_active_challenge_markers(tab)))


class PageIsChallengeHardeningTest(unittest.TestCase):
    def test_broadened_title_detected(self):
        tab = FakeTab(title='Checking your browser before accessing example.com', html='<html></html>', scripts=[])
        tab.eval_map = {'[...document.scripts]': True}
        self.assertTrue(asyncio.run(svc._page_is_challenge(tab)))

    def test_existing_exact_title_still_detected(self):
        tab = FakeTab(title='Just a moment...', html='<html></html>', scripts=[])
        tab.eval_map = {'[...document.scripts]': True}
        self.assertTrue(asyncio.run(svc._page_is_challenge(tab)))

    def test_cleared_page_with_remnants_not_challenge(self):
        # Regression for the post-solve false positive: scripts gone, normal-ish title,
        # but leftover CF remnants in a full-size page => NOT a challenge.
        body = ('real content ' * 250)
        html = (
            '<html><head>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
            '<script>window._cf_chl_opt={cvId: "2"};</script>'
            '</head><body>'
            f'<main>{body}</main>'
            '</body></html>'
        )
        # scripts_gone: no bad challenge-platform/orchestrate scripts (turnstile src is not matched)
        tab = FakeTab(title='Cloudflare Challenge - ScrapingCourse.com', html=html, scripts=[])
        tab.eval_map = {'[...document.scripts]': True}
        self.assertFalse(asyncio.run(svc._page_is_challenge(tab)))

    def test_real_interstitial_still_detected_by_structural_marker(self):
        body = ('padding ' * 600)
        html = f'<html><body><div id="cf-challenge-running"></div><div>{body}</div></body></html>'
        tab = FakeTab(title='Just a moment...', html=html, scripts=['https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'])
        # scripts_gone will be False because of orchestrate script, and title is challenge
        self.assertTrue(asyncio.run(svc._page_is_challenge(tab)))


if __name__ == '__main__':
    unittest.main()
