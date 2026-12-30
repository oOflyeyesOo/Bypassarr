"""Managed Turnstile solve-loop pacing and late-widget detection."""

import asyncio
import time
import unittest
from unittest import mock

import flaresolverr_service as svc
from dtos import V1RequestBase


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def time(self):
        return self.t

    def monotonic(self):
        return self.t

    async def sleep(self, secs):
        self.t += max(float(secs), 0.0)


class FakeTab:
    _document_status = 200

    def __init__(self, title_fn=None):
        self._title_fn = title_fn or (lambda: 'Just a moment...')

    @property
    def title(self):
        return self._title_fn()

    async def evaluate(self, expr):
        s = str(expr)
        if 'document.title' in s and 'outerHTML' not in s:
            return self.title
        if 'window.location.href' in s:
            return 'https://example.com/'
        if 'outerHTML' in s:
            return '{"rs":"complete","title":"Just a moment...","len":10,"hasMarker":true}'
        return ''

    async def query_selector(self, selector):
        return None

    async def get_content(self):
        return '<html></html>'

    async def send(self, *a, **k):
        return None

    async def find(self, *a, **k):
        return None


class FakeBrowser:
    pass


def _request(max_timeout=60000):
    return V1RequestBase({
        'cmd': 'request.get',
        'url': 'https://example.com/',
        'maxTimeout': max_timeout,
    })


class ManagedTurnstileLoopTest(unittest.TestCase):
    def _run_loop(self, tab, clock, *, classify='js', token_side_effect=None,
                  click_state=None, click_side_effect=None, clearance_fn=None,
                  navigate_fn=None, selectors_absent=True, event_hook_id=None,
                  event_state_fn=None, page_is_challenge_fn=None,
                  hook_calls=None):
        nav = []

        async def default_navigate(tab_, url):
            nav.append(url)

        async def default_clearance(browser_, url, tab_=None):
            return False

        remove_hook = mock.AsyncMock()
        if hook_calls is not None:
            hook_calls['remove'] = remove_hook

        patches = [
            mock.patch.object(svc, '_guard_browser_requests', new=mock.AsyncMock()),
            mock.patch.object(svc, '_page_snapshot_async', new=mock.AsyncMock(return_value={
                'title': 'Just a moment...', 'deniedSel': None, 'challengeSel': None})),
            mock.patch.object(svc, '_classify_challenge', new=mock.AsyncMock(return_value=classify)),
            mock.patch.object(svc, '_wait_page_ready', new=mock.AsyncMock()),
            mock.patch.object(svc, '_navigate', new=mock.AsyncMock(side_effect=navigate_fn or default_navigate)),
            mock.patch.object(svc, '_page_is_challenge', new=mock.AsyncMock(
                side_effect=page_is_challenge_fn or (lambda tab_: False))),
            mock.patch.object(svc, '_install_turnstile_event_hook', new=mock.AsyncMock(
                return_value=event_hook_id)),
            mock.patch.object(svc, '_remove_turnstile_event_hook', new=remove_hook),
            mock.patch.object(svc, '_turnstile_event_state', new=mock.AsyncMock(
                side_effect=event_state_fn or (lambda tab_: None))),
            mock.patch.object(svc, '_challenge_selectors_absent', new=mock.AsyncMock(return_value=selectors_absent)),
            mock.patch.object(svc, '_challenge_scripts_gone', new=mock.AsyncMock(return_value=True)),
            mock.patch.object(svc, '_has_cf_clearance', new=mock.AsyncMock(side_effect=clearance_fn or default_clearance)),
            mock.patch.object(svc, '_read_turnstile_token', new=mock.AsyncMock(side_effect=token_side_effect or (lambda tab_: ''))),
            mock.patch.object(svc, '_turnstile_click_state', new=mock.AsyncMock(
                side_effect=click_state or (lambda tab_: (True, False)))),
            mock.patch.object(svc, 'click_verify_async', new=mock.AsyncMock(
                side_effect=click_side_effect or (lambda tab_: False))),
            mock.patch.object(svc.utils, 'get_config_log_html', return_value=False),
            mock.patch.object(svc.utils, 'get_config_disable_media', return_value=False),
            mock.patch.object(svc.utils, 'get_user_agent', return_value='UA'),
            mock.patch.object(svc, 'SOLVE_WAIT', 0),
            mock.patch.object(svc, 'SHORT_TIMEOUT', 0),
            mock.patch.object(svc.time, 'time', side_effect=clock.time),
            mock.patch.object(svc.time, 'monotonic', side_effect=clock.monotonic),
            mock.patch('asyncio.sleep', new=clock.sleep),
        ]
        for p in patches:
            p.start()
        try:
            res = asyncio.run(svc._evil_logic_async(_request(), FakeBrowser(), tab, 'GET'))
        finally:
            for p in reversed(patches):
                p.stop()
        return res, nav

    def test_first_click_waits_for_widget_and_verification_guard(self):
        clock = FakeClock()
        clicked = {'solved': False}
        click_times = []

        tab = FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...')

        def click_state(tab_):
            # Widget is present, but the page is verifying until 6s.
            return True, clock.t < 1006.0

        def click(tab_):
            click_times.append(clock.t)
            clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        res, _ = self._run_loop(
            tab, clock,
            click_state=click_state,
            click_side_effect=click,
            clearance_fn=clearance,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 1)
        self.assertGreaterEqual(click_times[0], 1006.0)
        self.assertLess(click_times[0], 1008.0)

    def test_retry_click_waits_full_retry_delay(self):
        clock = FakeClock()
        clicked = {'count': 0, 'solved': False}
        click_times = []

        tab = FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...')

        def click(tab_):
            click_times.append(clock.t)
            clicked['count'] += 1
            if clicked['count'] >= 2:
                clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        res, _ = self._run_loop(
            tab, clock,
            click_side_effect=click,
            clearance_fn=clearance,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 2)
        self.assertGreaterEqual(click_times[0], 1000.0 + svc.TURNSTILE_CLICK_FIRST_DELAY)
        self.assertGreaterEqual(click_times[1] - click_times[0], svc.TURNSTILE_CLICK_RETRY_DELAY - 0.1)

    def test_token_checked_when_initial_classification_is_js(self):
        clock = FakeClock()
        # Title already cleared when the loop starts; token detection must
        # still run even though initial classification labelled it plain JS.
        titles = ['Example Domain']
        tokens = ['TOKEN-XYZ']
        title_calls = {'n': 0}
        token_calls = {'n': 0}

        class SequenceTab(FakeTab):
            async def evaluate(self, expr):
                s = str(expr)
                if 'document.title' in s and 'outerHTML' not in s:
                    idx = min(title_calls['n'], len(titles) - 1)
                    title_calls['n'] += 1
                    return titles[idx]
                return await super().evaluate(expr)

        def read_token(tab_):
            idx = min(token_calls['n'], len(tokens) - 1)
            token_calls['n'] += 1
            return tokens[idx]

        res, _ = self._run_loop(
            SequenceTab(), clock,
            classify=svc.CHALLENGE_TYPE_JS,
            token_side_effect=read_token,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertIn('Challenge solved', res.message)
        self.assertEqual(token_calls['n'], 1)

    def test_token_input_not_queried_while_challenge_title_active(self):
        clock = FakeClock()
        clicked = {'clicked': False, 'solved_at': None}

        def title_fn():
            if clicked['solved_at'] is not None and clock.t >= clicked['solved_at']:
                return 'Example Domain'
            return 'Just a moment...'

        def click(tab_):
            clicked['clicked'] = True
            clicked['solved_at'] = 1011.0
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['clicked']

        token_times = []

        def read_token(tab_):
            token_times.append(clock.t)
            return 'TOKEN-XYZ'

        res, _ = self._run_loop(
            FakeTab(title_fn=title_fn), clock,
            token_side_effect=read_token,
            click_side_effect=click,
            clearance_fn=clearance,
            selectors_absent=False,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertTrue(clicked['clicked'])
        # cf-turnstile-response must not be read until the interstitial title
        # is gone; Cloudflare aborts verification if page JS touches it early.
        self.assertEqual(len(token_times), 1)
        self.assertGreaterEqual(token_times[0], 1011.0)

    def test_stale_clearance_reload_does_not_interrupt_verification(self):
        clock = FakeClock()
        clicked = {'solved': False, 'clicked': False}
        nav = []

        def title_fn():
            # Verification completes 7s after the click (~11s from loop start).
            return 'Example Domain' if clock.t >= 1011.0 else 'Just a moment...'

        tab = FakeTab(title_fn=title_fn)

        def click(tab_):
            clicked['clicked'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['clicked']

        async def navigate(tab_, url):
            nav.append(url)

        res, _ = self._run_loop(
            tab, clock,
            click_side_effect=click,
            clearance_fn=clearance,
            navigate_fn=navigate,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertTrue(clicked['clicked'])
        # Initial navigation only: no stale-clearance reload mid-verification
        # and no redundant post-solve re-navigation when the page is already
        # clear.
        self.assertEqual(nav, ['https://example.com/'])

    def test_post_solve_renavigates_when_page_is_still_a_challenge(self):
        clock = FakeClock()
        clicked = {'solved': False, 'clicked': False}
        nav = []
        state = {'renavigated': False}

        def title_fn():
            return 'Example Domain' if clock.t >= 1011.0 else 'Just a moment...'

        def click(tab_):
            clicked['clicked'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['clicked']

        async def navigate(tab_, url):
            nav.append(url)
            if len(nav) > 1:
                state['renavigated'] = True

        res, _ = self._run_loop(
            FakeTab(title_fn=title_fn), clock,
            click_side_effect=click,
            clearance_fn=clearance,
            navigate_fn=navigate,
            page_is_challenge_fn=lambda tab_: not state['renavigated'],
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(nav, ['https://example.com/', 'https://example.com/'])

    def test_interactive_begin_clicks_before_fallback_and_cleans_hook(self):
        clock = FakeClock()
        clicked = {'solved': False}
        click_times = []
        hooks = {}

        def click(tab_):
            click_times.append(clock.t)
            clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        def event_state(tab_):
            return {'begin': clock.t >= 1005.5, 'end': False, 'complete': False}

        res, _ = self._run_loop(
            FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...'),
            clock,
            click_side_effect=click,
            clearance_fn=clearance,
            event_hook_id='hook-1',
            event_state_fn=event_state,
            hook_calls=hooks,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 1)
        self.assertGreaterEqual(click_times[0], 1005.5)
        self.assertLess(click_times[0], 1000.0 + svc.TURNSTILE_INTERACTIVE_FALLBACK_DELAY)
        hooks['remove'].assert_awaited_once_with(mock.ANY, 'hook-1')

    def test_interactive_begin_short_retry_then_interactive_end_stretches_retry(self):
        clock = FakeClock()
        clicked = {'count': 0, 'solved': False}
        click_times = []

        def click(tab_):
            click_times.append(clock.t)
            clicked['count'] += 1
            if clicked['count'] >= 2:
                clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        def event_state(tab_):
            begin = clock.t >= 1005.5
            end = clicked['count'] > 0 and clock.t >= click_times[0] + 0.3
            return {'begin': begin, 'end': end, 'complete': False}

        res, _ = self._run_loop(
            FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...'),
            clock,
            click_side_effect=click,
            clearance_fn=clearance,
            event_hook_id='hook-1',
            event_state_fn=event_state,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 2)
        self.assertGreaterEqual(click_times[0], 1005.5)
        self.assertGreaterEqual(
            click_times[1] - click_times[0],
            svc.TURNSTILE_CLICK_RETRY_DELAY - 0.2)

    def test_late_interactive_begin_clicks_immediately_after_fallback_click(self):
        clock = FakeClock()
        clicked = {'count': 0, 'solved': False}
        click_times = []

        def click(tab_):
            click_times.append(clock.t)
            clicked['count'] += 1
            if clicked['count'] >= 2:
                clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        begin_at = 1000.0 + svc.TURNSTILE_INTERACTIVE_FALLBACK_DELAY + 1.5

        def event_state(tab_):
            return {'begin': clock.t >= begin_at, 'end': False, 'complete': False}

        res, _ = self._run_loop(
            FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...'),
            clock,
            click_side_effect=click,
            clearance_fn=clearance,
            event_hook_id='hook-1',
            event_state_fn=event_state,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 2)
        # First click was the fallback while the widget was still initializing;
        # the late interactiveBegin must trigger a prompt second click instead
        # of waiting out the full retry delay.
        self.assertGreaterEqual(
            click_times[0],
            1000.0 + svc.TURNSTILE_INTERACTIVE_FALLBACK_DELAY - 0.1)
        self.assertGreaterEqual(click_times[1], begin_at)
        self.assertLess(click_times[1], begin_at + 0.6)
        self.assertLess(
            click_times[1] - click_times[0],
            svc.TURNSTILE_CLICK_RETRY_DELAY - 1.0)

    def test_post_solve_skips_renavigation_when_settle_window_clears(self):
        clock = FakeClock()
        clicked = {'solved': False}
        checks = {'n': 0}
        nav = []

        async def navigate(tab_, url):
            nav.append(url)

        def click(tab_):
            clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        def page_is_challenge(tab_):
            checks['n'] += 1
            return checks['n'] <= 2

        res, _ = self._run_loop(
            FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...'),
            clock,
            click_side_effect=click,
            clearance_fn=clearance,
            navigate_fn=navigate,
            page_is_challenge_fn=page_is_challenge,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(nav, ['https://example.com/'])
        self.assertEqual(checks['n'], 3)

    def test_event_gate_short_retry_when_click_not_dispatched(self):
        clock = FakeClock()
        clicked = {'count': 0, 'solved': False}
        click_times = []

        def click(tab_):
            click_times.append(clock.t)
            clicked['count'] += 1
            if clicked['count'] >= 2:
                clicked['solved'] = True
                return True
            return False

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        def event_state(tab_):
            return {'begin': True, 'end': False, 'complete': False}

        res, _ = self._run_loop(
            FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...'),
            clock,
            click_side_effect=click,
            clearance_fn=clearance,
            event_hook_id='hook-1',
            event_state_fn=event_state,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 2)
        self.assertGreaterEqual(
            click_times[1] - click_times[0],
            svc.TURNSTILE_INTERACTIVE_RETRY_DELAY - 0.2)
        self.assertLess(
            click_times[1] - click_times[0],
            svc.TURNSTILE_CLICK_RETRY_DELAY - 1.0)

    def test_event_hook_helpers_store_and_clear_script_id(self):
        tab = FakeTab()
        sent = []

        async def send(obj):
            sent.append(obj)
            return 'hook-9'

        tab.send = send
        script_id = asyncio.run(svc._install_turnstile_event_hook(tab))
        self.assertEqual(script_id, 'hook-9')
        self.assertEqual(getattr(tab, '_turnstile_event_script_id', None), 'hook-9')
        asyncio.run(svc._remove_turnstile_event_hook(tab, script_id))
        self.assertIsNone(getattr(tab, '_turnstile_event_script_id', None))
        self.assertEqual(len(sent), 2)

    def test_evil_logic_wrapper_removes_leaked_hook_on_exception(self):
        tab = FakeTab()
        tab._turnstile_event_script_id = 'hook-1'
        remove = mock.AsyncMock()
        boom = mock.AsyncMock(side_effect=RuntimeError('boom'))
        with mock.patch.object(svc, '_evil_logic_impl', new=boom), \
                mock.patch.object(svc, '_remove_turnstile_event_hook', new=remove):
            with self.assertRaises(RuntimeError):
                asyncio.run(svc._evil_logic_async(_request(), FakeBrowser(), tab, 'GET'))
        remove.assert_awaited_once_with(tab, 'hook-1')

    def test_fallback_click_uses_long_retry_when_no_interactive_events(self):
        clock = FakeClock()
        clicked = {'count': 0, 'solved': False}
        click_times = []

        def click(tab_):
            click_times.append(clock.t)
            clicked['count'] += 1
            if clicked['count'] >= 2:
                clicked['solved'] = True
            return True

        def clearance(browser_, url, tab_=None):
            return clicked['solved']

        res, _ = self._run_loop(
            FakeTab(title_fn=lambda: 'Example Domain' if clicked['solved'] else 'Just a moment...'),
            clock,
            click_side_effect=click,
            clearance_fn=clearance,
            event_hook_id='hook-1',
            event_state_fn=lambda tab_: None,
        )
        self.assertEqual(res.status, svc.STATUS_OK)
        self.assertEqual(len(click_times), 2)
        self.assertGreaterEqual(
            click_times[0],
            1000.0 + svc.TURNSTILE_INTERACTIVE_FALLBACK_DELAY - 0.1)
        self.assertGreaterEqual(
            click_times[1] - click_times[0],
            svc.TURNSTILE_CLICK_RETRY_DELAY - 0.1)


if __name__ == '__main__':
    unittest.main()
