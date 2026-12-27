import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nodriver.cdp.browser import BrowserContextID
from nodriver.cdp.target import TargetID

import warm_browser as warm


class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_disposal_failure_still_closes_per_tab_transport(self):
        browser = SimpleNamespace(socket=object(), send=AsyncMock(side_effect=RuntimeError('lost')))
        tab = SimpleNamespace(_standby_context=BrowserContextID('owned'),
                              socket=object(), aclose=AsyncMock())
        with self.assertRaisesRegex(RuntimeError, 'lost'):
            await warm._dispose(browser, tab)
        tab.aclose.assert_awaited_once()

    async def test_disposal_never_closes_browser_transport(self):
        browser = SimpleNamespace(socket=object(), send=AsyncMock())
        tab = SimpleNamespace(_standby_context=BrowserContextID('owned'),
                              socket=browser.socket, aclose=AsyncMock())
        await warm._dispose(browser, tab)
        tab.aclose.assert_not_awaited()

    async def test_short_request_wakes_deferred_preparation_on_release(self):
        slot = warm.Standby()
        slot.browser = browser = SimpleNamespace(stopped=False)
        slot.worker = object()
        slot.busy = True
        with patch.object(warm, 'PREPARE_DELAY_SECONDS', 60), patch.object(
                slot, '_new_context_tab', new_callable=AsyncMock) as create:
            slot._start_prepare(browser)
            await asyncio.sleep(0)
            create.assert_not_awaited()
            await asyncio.wait_for(slot._finish_release(browser, SimpleNamespace(close=AsyncMock())), 1)
            create.assert_awaited_once()
            self.assertIs(slot.ready[1], create.return_value)

    async def test_background_window_disposes_only_its_context(self):
        ctx = BrowserContextID('isolated')
        tid = TargetID('blank')
        tab = SimpleNamespace(target=SimpleNamespace(target_id=tid, browser_context_id=ctx))
        browser = SimpleNamespace(send=AsyncMock(side_effect=[ctx, tid, None]),
                                  update_targets=AsyncMock(), targets=[tab])
        self.assertIs(await warm._open_context(browser), tab)
        await warm._dispose(browser, tab)
        commands = [next(c.args[0]) for c in browser.send.await_args_list]
        params = commands[1]['params']
        self.assertTrue(params['newWindow'] and params['background'])
        self.assertEqual(params['browserContextId'], 'isolated')
        self.assertEqual(commands[2], dict(method='Target.disposeBrowserContext',
                                          params=dict(browserContextId='isolated')))

    async def test_failed_window_still_disposes_allocated_context(self):
        browser = SimpleNamespace(send=AsyncMock(side_effect=[
            BrowserContextID('owned'), RuntimeError('window failed'), None]))
        with self.assertRaisesRegex(RuntimeError, 'window failed'):
            await warm._open_context(browser)
        self.assertEqual(next(browser.send.await_args.args[0])['method'], 'Target.disposeBrowserContext')

    async def test_inflight_prepare_is_joined_even_when_release_starts_first(self):
        slot = warm.Standby()
        browser = SimpleNamespace(stopped=False)
        slot.browser = browser
        slot.busy = True
        slot.worker = object()
        started, finish = asyncio.Event(), asyncio.Event()
        new_tab = SimpleNamespace(close=AsyncMock())

        async def create():
            started.set()
            await finish.wait()
            return new_tab

        with patch.object(slot, '_new_context_tab', side_effect=create) as launch:
            slot._start_prepare(browser)
            await started.wait()
            release = asyncio.create_task(slot._finish_release(browser, SimpleNamespace(close=AsyncMock())))
            await asyncio.sleep(0)
            finish.set()
            await asyncio.wait_for(release, 2)
            launch.assert_awaited_once()
            self.assertIs(slot.ready[1], new_tab)
            self.assertIsNone(slot.prepared)
            self.assertFalse(slot.busy)
