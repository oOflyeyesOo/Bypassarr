"""Offline tests for the optional sequential browser rotation policy."""
import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, 'src')
import warm_browser as warm


class RotationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.dict(os.environ, WARM_POOL_ROTATE='true'):
            self.pool = warm.StandbyPool(2)
        for i, slot in enumerate(self.pool.slots):
            slot.ready = (object(), object())
            slot.take = AsyncMock(return_value=i)
            slot._should_recycle = lambda *a, **kw: False
            slot.ready_event = asyncio.Event()

    async def test_tenth_lease_moves_next_checkout_to_other_process(self):
        seen = []
        for _ in range(23):
            idx = await self.pool.take()
            seen.append(idx)
            self.pool.slots[idx].browser_uses += 1
        self.assertEqual(seen, [0]*10 + [1]*10 + [0]*3)

    async def test_live_request_never_blocks_available_slot(self):
        slot = self.pool.slots[0]
        slot.busy = True
        slot.browser_uses = 3
        slot.handoff[1] = {}
        self.assertEqual(await asyncio.wait_for(self.pool.take(), 0.2), 1)

    async def test_finishing_slot_can_signal_readiness(self):
        slot = self.pool.slots[0]
        slot.busy = True
        slot.browser_uses = 3
        self.pool.slots[1].busy = True
        with warm.lifecycle.track() as trace:
            checkout = asyncio.create_task(self.pool.take())
        await asyncio.sleep(0)
        self.assertFalse(checkout.done())
        peer = self.pool.slots[1]
        peer.busy = False
        peer.ready_event.set()
        self.assertEqual(await checkout, 1)
        self.assertNotIn('preferred_wait', trace.elapsed)
        self.assertGreater(trace.elapsed.get('pool_wait', 0), 0)

    async def test_received_tab_times_are_background_only(self):
        from types import SimpleNamespace
        slot = self.pool.slots[0]
        del slot.take
        tab = SimpleNamespace(evaluate=AsyncMock(return_value=1), send=AsyncMock(),
                              preparation_times=(0.02, 0.3))
        browser = SimpleNamespace(stopped=False)
        slot.seed(browser, tab)
        slot.browser_uses = 9
        with warm.lifecycle.track() as trace:
            await self.pool.take()
            self.assertEqual(trace.stage, 'standby_check')
            self.assertEqual(trace.elapsed.get('background_context'), 0.02)
            self.assertEqual(trace.elapsed.get('background_page'), 0.3)

    async def test_preferred_wait_does_not_switch_to_idle_peer_during_prepare(self):
        slot = self.pool.slots[0]
        slot.busy = True
        slot.browser_uses = 3
        with warm.lifecycle.track() as trace:
            checkout = asyncio.create_task(self.pool.take())
            await asyncio.sleep(0)
            self.assertFalse(checkout.done())
            slot.busy = False
            slot.ready_event.set()
            self.assertEqual(await checkout, 0)
            self.assertGreater(trace.elapsed.get('preferred_wait', 0), 0)

    def test_default_policy_uses_round_robin(self):
        with patch.dict(os.environ, WARM_POOL_ROTATE='false'):
            self.assertEqual(warm.StandbyPool(2)._rotation_cursor(0), 1)

    async def test_rotation_releases_old_window_during_pending_prepare(self):
        from types import SimpleNamespace
        slot = self.pool.slots[0]
        slot.ready = None
        slot.browser = browser = SimpleNamespace(stopped=False)
        slot.worker = object()
        slot.busy = True
        slot.browser_uses = 1
        closed = asyncio.Event()
        tab = SimpleNamespace(close=AsyncMock(side_effect=closed.set))
        fresh = object()
        finish = asyncio.Event()

        async def prepare():
            await finish.wait()
            slot.prepared = fresh

        slot._prepare_task = asyncio.create_task(prepare())
        task = asyncio.create_task(slot._finish_release(browser, tab))
        try:
            await asyncio.wait_for(closed.wait(), 0.3)
            self.assertIsNone(slot.ready)
        finally:
            finish.set()
            await task
        tab.close.assert_awaited_once()
        self.assertIs(slot.ready[1], fresh)

    async def test_rotation_allows_response_to_finish_then_wakes_prepare(self):
        from types import SimpleNamespace
        slot = self.pool.slots[0]
        slot.ready = None
        slot.worker = object()
        slot.busy = True
        created = asyncio.Event()
        async def create_context(url):
            created.set()
            return object()

        browser = SimpleNamespace(stopped=False, create_context=create_context)
        slot.browser = browser
        slot._start_prepare(browser)
        task = slot._prepare_task
        try:
            await asyncio.sleep(0.25)
            self.assertFalse(created.is_set())
        finally:
            slot._prepare_now.set()
            await asyncio.wait_for(task, 0.3)
        self.assertTrue(created.is_set())

    async def test_reuse_does_not_change_tabs_until_release(self):
        from types import SimpleNamespace
        slot = self.pool.slots[0]
        slot.ready = None
        slot.worker = object()
        slot.busy = True
        slot.browser_uses = 1
        fresh = object()
        created, closing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def create_context(url):
            created.set()
            return fresh

        async def close():
            closing.set()
            await finish.wait()

        slot.browser = browser = SimpleNamespace(stopped=False, reuse_window=True,
                                                create_context=create_context)
        with patch.object(warm, 'ROTATION_PREPARE_DELAY_SECONDS', 0):
            slot._start_prepare(browser)
            await asyncio.sleep(0)
            self.assertFalse(created.is_set())
            task = asyncio.create_task(slot._finish_release(browser, SimpleNamespace(close=close)))
            try:
                await asyncio.wait_for(closing.wait(), 1)
                self.assertTrue(created.is_set())
                self.assertIsNone(slot.ready)
            finally:
                finish.set()
                await task
        self.assertIs(slot.ready[1], fresh)

    async def test_reuse_discards_browser_after_context_close_failure(self):
        from types import SimpleNamespace
        for has_fresh in (False, True):
            slot = self.pool.slots[int(has_fresh)]
            slot.ready = None
            slot.busy = True
            slot.worker = object()
            slot.browser_uses = 1 if has_fresh else 10
            browser = SimpleNamespace(stopped=False, reuse_window=True, create_context=AsyncMock())
            slot.browser = browser
            fresh = SimpleNamespace(close=AsyncMock())
            slot.prepared = fresh if has_fresh else None
            old = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError('close failed')))
            with patch.object(warm, '_discard') as discard:
                await slot._finish_release(browser, old)
                self.assertIsNone(slot.browser)
                self.assertIsNone(slot.ready)
                self.assertFalse(slot.busy)
                discard.assert_called_once_with(browser)
                browser.create_context.assert_not_awaited()
                if has_fresh:
                    fresh.close.assert_awaited_once()

    async def test_refilling_peer_does_not_strand_the_other_slots_tenth_lease(self):
        from types import SimpleNamespace
        active, retiring = self.pool.slots
        for slot in self.pool.slots:
            slot.browser = SimpleNamespace(reuse_window=True)
            slot.busy = True
        active.browser_uses = 9
        retiring.browser_uses = 10
        checkout = asyncio.create_task(self.pool.take())
        await asyncio.sleep(0)
        retiring.busy = False
        retiring.ready_event.set()
        # A completed refill must stay available for the upcoming purge.
        await asyncio.sleep(0.03)
        active.busy = False
        active.ready_event.set()
        self.assertEqual(await checkout, 0)
        self.assertEqual(await self.pool.take(), 1)

    async def test_tenth_close_finishes_before_refill(self):
        from types import SimpleNamespace
        slot = self.pool.slots[0]
        del slot.take
        first = SimpleNamespace(evaluate=AsyncMock(return_value=1), send=AsyncMock())
        fresh = SimpleNamespace(close=AsyncMock())
        browser = SimpleNamespace(stopped=False, create_context=AsyncMock(return_value=fresh))
        slot._track_browser(browser)
        slot.browser = browser
        slot.ready = (browser, first)
        slot.worker = object()
        slot.browser_uses = 9
        started, finish = asyncio.Event(), asyncio.Event()
        async def close():
            started.set()
            await finish.wait()
        first.close = close
        await slot.take()
        self.assertIsNone(slot._prepare_task)
        await slot.release(browser, first)
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.assertIsNone(slot.ready)
            browser.create_context.assert_not_awaited()
        finally:
            finish.set()
        await asyncio.wait_for(slot.ready_event.wait(), 1)
        self.assertIs(slot.ready[1], fresh)
