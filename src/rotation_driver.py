"""Manage optional driver and browser sharing for rotating anonymous slots."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from camoucat.async_api import AsyncNewBrowser
from playwright.async_api import async_playwright


class RotationDriver:
    """One browser loop owns this group. By default each lease launches its own Firefox."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.driver = None
        self.users = 0
        self.process_lock = asyncio.Lock()
        self.process = None

    @asynccontextmanager
    async def share(self, **options):
        """Lease one of two windows. A stale lease only releases its own generation."""
        async with self.process_lock:
            group = self.process
            if group is None or not group.browser.is_connected():
                lease = self.launch(**options)
                browser = await lease.__aenter__()
                group = SimpleNamespace(browser=browser, lease=lease, slots=set(),
                                        proxy=options.get('proxy'))
                self.process = group
            if group.proxy != options.get('proxy'):
                raise RuntimeError('Cannot share a Firefox process across proxies')
            available = {0, 1} - group.slots
            if not available:
                raise RuntimeError('Both Firefox windows are already leased')
            slot = min(available)
            group.slots.add(slot)
        try:
            yield group.browser, slot
        finally:
            async with self.process_lock:
                group.slots.remove(slot)
                if not group.slots:
                    if self.process is group:
                        self.process = None
                    try:
                        await group.browser.close()
                    finally:
                        await group.lease.__aexit__(None, None, None)

    @asynccontextmanager
    async def launch(self, **options):
        async with self.lock:
            if self.driver is None:
                self.driver = await async_playwright().start()
            driver = self.driver
            self.users += 1
        try:
            # EngineBrowser closes its own browser before returning this lease.
            yield await AsyncNewBrowser(driver, **options)
        finally:
            async with self.lock:
                self.users -= 1
                if not self.users:
                    self.driver = None
                    await driver.stop()


rotation_driver = RotationDriver()
