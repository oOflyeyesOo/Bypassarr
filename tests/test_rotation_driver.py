"""Ownership and recovery for the rotating pool's optional shared driver."""
import asyncio
from types import SimpleNamespace
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, 'src')
import engine
import rotation_driver as rd
import warm_browser


class SharedDriverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.group = rd.RotationDriver()
        self.driver = SimpleNamespace(stop=AsyncMock())
        self.start = AsyncMock(return_value=self.driver)
        self.enterContext(patch.object(rd, 'async_playwright',
                                       return_value=SimpleNamespace(start=self.start)))
        self.enterContext(patch.object(rd, 'rotation_driver', self.group))

    async def test_closed_tab_history_only_disabled_for_shared_windows(self):
        import utils
        env = dict(WARM_POOL_SHARE_BROWSER='true', WARM_POOL_REUSE_WINDOW='true',
                   WARM_POOL_SIZE='2', WARM_POOL_ROTATE='true', WARM_POOL_SHARE_DRIVER='true')
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch.object(utils.Path, 'is_file', return_value=True))
        self.enterContext(patch.object(utils, '_prime_headless_gpu_probe'))
        self.enterContext(patch.object(utils, '_pinned_fingerprint', return_value={}))
        make = self.enterContext(patch.object(utils, 'EngineBrowser', return_value=AsyncMock()))
        for shared in (True, False):
            await utils.get_browser(shared_driver=shared)
            prefs = make.call_args.kwargs['launch_options']['firefox_user_prefs']
            for kind in ('tabs', 'windows'):
                key = f'browser.sessionstore.max_{kind}_undo'
                if shared:
                    self.assertEqual(prefs[key], 0)
                else:
                    self.assertNotIn(key, prefs)

    async def test_slot_close_leaves_sibling_and_its_context_alive(self):
        opts = {'firefox_user_prefs': {'bypassarr.reuseWindow': True,
                                       'bypassarr.shareBrowser': True}}
        first, second = (engine.EngineBrowser(launch_options=opts) for _ in range(2))
        impl = AsyncMock()
        impl.is_connected = lambda: True
        first_ctx, second_ctx = AsyncMock(), AsyncMock()
        impl.new_context.side_effect = [first_ctx, second_ctx]
        with patch.object(rd, 'AsyncNewBrowser', return_value=impl) as launch:
            await first.start(shared_driver=True)
            await second.start(shared_driver=True)
            try:
                self.assertEqual(launch.await_count, 1)
                self.assertNotEqual(first_ctx.add_init_script.await_args,
                                    second_ctx.add_init_script.await_args)
                await first.close()
                first_ctx.close.assert_awaited_once()
                second_ctx.close.assert_not_awaited()
                impl.close.assert_not_awaited()
            finally:
                await first.close()
                await second.close()
        impl.close.assert_awaited_once()
        self.driver.stop.assert_awaited_once()

    async def test_failed_context_close_remains_owned_until_slot_shutdown(self):
        browser = engine.EngineBrowser(launch_options={'firefox_user_prefs': {
            'bypassarr.reuseWindow': True, 'bypassarr.shareBrowser': True}})
        impl, context = AsyncMock(), AsyncMock()
        impl.is_connected = lambda: True
        impl.new_context.return_value = context
        page = context.new_page.return_value
        page.context = context
        context.close.side_effect = [RuntimeError('not closed'), None]
        with patch.object(rd, 'AsyncNewBrowser', return_value=impl):
            await browser.start(shared_driver=True)
            try:
                with self.assertRaises(RuntimeError):
                    await browser.main_tab.close()
                self.assertIn(context, browser.contexts)
            finally:
                await browser.close()
            self.assertEqual(context.close.await_count, 2)

    async def test_separate_browsers_and_last_user_shutdown(self):
        first, second = engine.EngineBrowser(), engine.EngineBrowser()
        a, b = AsyncMock(), AsyncMock()
        with patch.object(rd, 'AsyncNewBrowser', side_effect=[a, b]) as launch:
            await asyncio.gather(first.start(shared_driver=True), second.start(shared_driver=True))
            self.assertEqual(launch.await_count, 2)
            self.start.assert_awaited_once()
            await first.close()
            await first.close()
            a.close.assert_awaited_once()
            b.close.assert_not_awaited()
            self.driver.stop.assert_not_awaited()
            await second.close()
            b.close.assert_awaited_once()
            self.driver.stop.assert_awaited_once()
            self.assertIsNone(self.group.driver)

    async def test_two_windows_reject_third_owner_and_unrelated_proxy(self):
        impl = AsyncMock()
        impl.is_connected = lambda: True
        with patch.object(rd, 'AsyncNewBrowser', return_value=impl):
            async with self.group.share(proxy=None) as (first, index):
                with self.assertRaisesRegex(RuntimeError, 'proxies'):
                    async with self.group.share(proxy={'server': 'http://other.invalid'}):
                        self.fail('foreign proxy joined pool')
                async with self.group.share(proxy=None) as (second, sibling):
                    self.assertIs(first, second)
                    self.assertNotEqual(index, sibling)
                    with self.assertRaisesRegex(RuntimeError, 'leased'):
                        async with self.group.share():
                            self.fail('third window owner')
                async with self.group.share() as (_, replacement):
                    self.assertEqual(replacement, sibling)
        impl.close.assert_awaited_once()

    async def test_cancelled_launch_releases_its_lease_only(self):
        with patch.object(rd, 'AsyncNewBrowser', side_effect=[object(), asyncio.CancelledError()]):
            async with self.group.launch():
                with self.assertRaises(asyncio.CancelledError):
                    async with self.group.launch():
                        self.fail('Launch should have been cancelled')
                self.assertEqual(self.group.users, 1)
                self.driver.stop.assert_not_awaited()
        self.driver.stop.assert_awaited_once()

    async def test_browser_close_failure_still_stops_driver(self):
        browser = engine.EngineBrowser()
        impl = AsyncMock()
        impl.close.side_effect = RuntimeError('exited')
        with patch.object(rd, 'AsyncNewBrowser', return_value=impl):
            await browser.start(shared_driver=True)
            with self.assertRaises(RuntimeError):
                await browser.close()
        self.driver.stop.assert_awaited_once()

    async def test_persistent_sessions_cannot_borrow_shared_driver(self):
        with patch.dict(os.environ, WARM_POOL_SIZE='2', WARM_POOL_ROTATE='true',
                        WARM_POOL_SHARE_DRIVER='true'):
            pool = warm_browser.StandbyPool(2)
            pool.slots[0].worker = object()
            pool.slots[0].ready = (object(), object())
            with patch.object(warm_browser, '_pool', pool), patch.object(warm_browser, '_global_proxy', None):
                self.assertFalse(warm_browser.has_ready_for_session(None))
                self.assertIsNone(await warm_browser.acquire_for_session(None))
