"""Tests for the Turnstile owner-form handoff (src/flaresolverr_service.py).

Offline: fake tabs script the evaluate() responses; no browser, no network.
"""

import asyncio
import json
import unittest
from unittest import mock

import flaresolverr_service as svc


class Clock:
    """Deterministic monotonic clock."""

    def __init__(self, start=0.0, step=0.0):
        self.now = start
        self.step = step

    def __call__(self):
        v = self.now
        self.now += self.step
        return v

    def advance(self, secs):
        self.now += secs


class FakeTab:
    """Minimal tab that models URL + turnstile input state + a single owner form.

    states: list of dicts (or callables returning dicts) for the state poll.
            Each dict: {present, attached, value}. Last entry is sticky.
    owner_form: whether the cf-turnstile-response input is inside a form.
    request_submit: 'ok' | 'missing' | 'throw'
    dispatch_cancelled: when fallback dispatch runs, return False (canceled) if True.
    dispatch_throws: dispatchEvent throws.
    """

    def __init__(self, *, url='https://example.test/', urls=None, states=None,
                 owner_form=True, request_submit='ok', dispatch_cancelled=False,
                 dispatch_throws=False):
        self.url = url
        self.urls = list(urls) if urls is not None else None
        self.url_idx = 0
        self.states = list(states) if states is not None else [
            {'present': True, 'attached': True, 'value': 'tok'}
        ]
        self.state_idx = 0
        self.owner_form = owner_form
        self.request_submit = request_submit
        self.dispatch_cancelled = dispatch_cancelled
        self.dispatch_throws = dispatch_throws
        self.evals = []
        self.submit_calls = 0
        self.owner_submitted = 0
        self.event_dispatched = 0

    def _current_url(self):
        if self.urls is None:
            return self.url
        idx = min(self.url_idx, len(self.urls) - 1)
        self.url_idx += 1
        return self.urls[idx]

    async def evaluate(self, script, **kwargs):
        self.evals.append(script)

        # URL read (initial or poll). The state/submit scripts also contain the
        # selector string, so check the specific simple form.
        if script.strip() == "window.location.href":
            return self._current_url()

        # State poll
        if "isConnected" in script and "requestSubmit" not in script:
            idx = min(self.state_idx, len(self.states) - 1)
            st = self.states[idx]
            self.state_idx += 1
            if callable(st):
                st = st()
            return json.dumps(st)

        # Submit attempt (contains the real JS logic shape)
        if "requestSubmit" in script and "dispatchEvent" in script:
            self.submit_calls += 1
            # Simulate the JS: find input -> find owner form -> requestSubmit/fallback
            idx = min(max(self.state_idx - 1, 0), len(self.states) - 1)
            st = self.states[idx] if self.states else {'present': False}
            if callable(st):
                st = {'present': True, 'attached': True, 'value': 'tok'}
            if not st.get('present', True):
                return 'no-input'
            if not self.owner_form:
                return 'no-owner'
            # primary path
            if self.request_submit == 'ok':
                self.owner_submitted += 1
                return 'submitted'
            if self.request_submit in ('throw', 'missing'):
                # fall through to event fallback
                pass
            # fallback: dispatch submit event
            if self.dispatch_throws:
                return 'submit-failed'
            self.event_dispatched += 1
            if self.dispatch_cancelled:
                return 'submit-canceled'
            return 'submitted-event'

        return None


def run(coro):
    return asyncio.run(coro)


class TurnstileOwnerFormSubmitTest(unittest.TestCase):
    def test_submits_owner_form_not_unrelated_first_form(self):
        # JS must target the containing form, never the first unrelated form.
        tab = FakeTab(owner_form=True, request_submit='ok')
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=0.0))
        self.assertEqual(res, 'submitted')
        self.assertEqual(tab.owner_submitted, 1)
        self.assertEqual(tab.event_dispatched, 0)
        # The emitted JS proves owner-form lookup and primary requestSubmit path.
        submit_script = [s for s in tab.evals if 'requestSubmit' in s and 'dispatchEvent' in s][0]
        self.assertIn("el.form || (el.closest ? el.closest('form') : null)", submit_script)
        self.assertIn("form.requestSubmit()", submit_script)
        self.assertNotIn("form.submit()", submit_script)
        self.assertNotIn("document.forms[0]", submit_script)
        self.assertNotIn("querySelector('form')?.submit()", submit_script)

    def test_no_owner_form_submits_nothing(self):
        tab = FakeTab(owner_form=False)
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=0.0))
        self.assertEqual(res, 'no-owner')
        self.assertEqual(tab.owner_submitted, 0)
        self.assertEqual(tab.event_dispatched, 0)
        self.assertEqual(tab.submit_calls, 1)

    def test_detached_input_before_fallback_proceeds_without_submit(self):
        tab = FakeTab(states=[{'present': True, 'attached': False, 'value': 'tok'}])
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=3.0))
        self.assertEqual(res, 'proceeded')
        self.assertEqual(tab.submit_calls, 0)

    def test_url_change_proceeds_without_submit(self):
        tab = FakeTab(urls=['https://example.test/', 'https://example.test/',
                            'https://example.test/passed'])
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=3.0))
        self.assertEqual(res, 'proceeded')
        self.assertEqual(tab.submit_calls, 0)

    def test_consumed_empty_value_proceeds_without_submit(self):
        tab = FakeTab(states=[{'present': True, 'attached': True, 'value': ''}])
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=3.0))
        self.assertEqual(res, 'proceeded')
        self.assertEqual(tab.submit_calls, 0)

    def test_request_submit_missing_dispatches_event_on_owner_only(self):
        tab = FakeTab(owner_form=True, request_submit='missing', dispatch_cancelled=False)
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=0.0))
        self.assertEqual(res, 'submitted')
        self.assertEqual(tab.owner_submitted, 0)
        self.assertEqual(tab.event_dispatched, 1)

    def test_request_submit_throws_falls_back_to_event_no_crash(self):
        tab = FakeTab(owner_form=True, request_submit='throw', dispatch_cancelled=False)
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=0.0))
        self.assertEqual(res, 'submitted')
        self.assertEqual(tab.event_dispatched, 1)

    def test_canceled_submit_event_returns_cleanly(self):
        tab = FakeTab(owner_form=True, request_submit='missing', dispatch_cancelled=True)
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=0.0))
        self.assertEqual(res, 'submitted')
        self.assertEqual(tab.event_dispatched, 1)

    def test_exhausted_budget_returns_budget_without_submit(self):
        tab = FakeTab(owner_form=True, request_submit='ok')
        # deadline_mono already in the past
        with mock.patch.object(svc.time, 'monotonic', new=Clock(start=100.0)):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=50.0, max_wait=3.0))
        self.assertEqual(res, 'budget')
        self.assertEqual(tab.submit_calls, 0)
        self.assertEqual(tab.owner_submitted, 0)

    def test_exhausted_budget_during_poll_returns_budget_without_submit(self):
        # First poll sees token still present, then budget expires.
        tab = FakeTab(states=[
            {'present': True, 'attached': True, 'value': 'tok'},
            {'present': True, 'attached': True, 'value': 'tok'},
        ])

        async def advance_sleep(_secs):
            clock.advance(10.0)  # push past deadline_mono

        clock = Clock(start=0.0)
        with mock.patch.object(svc.time, 'monotonic', new=clock):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock(side_effect=advance_sleep)):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=1.0, max_wait=3.0))
        self.assertEqual(res, 'budget')
        self.assertEqual(tab.submit_calls, 0)

    def test_owner_form_found_among_multiple_forms_only_owner_submitted(self):
        # The helper's JS finds the form containing the input (el.form/closest),
        # not an unrelated first form. Functional fake models only the owner form.
        tab = FakeTab(owner_form=True, request_submit='ok')
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=0.0))
        self.assertEqual(res, 'submitted')
        self.assertEqual(tab.owner_submitted, 1)
        submit_script = [s for s in tab.evals if 'requestSubmit' in s and 'dispatchEvent' in s][0]
        self.assertNotIn('forms[0]', submit_script)
        self.assertNotIn("querySelector('form')", submit_script)

    def test_input_missing_before_submit_treated_as_proceeded(self):
        # present=false on first poll => page already moved on.
        tab = FakeTab(states=[{'present': False, 'attached': False, 'value': ''}])
        with mock.patch.object(svc.time, 'monotonic', new=Clock()):
            with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
                res = run(svc._submit_turnstile_owner_form_async(
                    tab, deadline_mono=100.0, max_wait=3.0))
        self.assertEqual(res, 'proceeded')
        self.assertEqual(tab.submit_calls, 0)


if __name__ == '__main__':
    unittest.main()
