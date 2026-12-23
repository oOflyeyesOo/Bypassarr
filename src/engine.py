"""Nodriver-shaped adapter over Playwright + Camoucat.

The service was written against nodriver's CDP-based tab/browser objects.
This module keeps that surface (evaluate, query_selector, send, cookies...)
on top of Playwright so the tuned solve loop runs unchanged on Camoufox.
"""
from __future__ import annotations


class EngineTab:
    """Tab facade over a Playwright Page."""

    def __init__(self, owner, page):
        self._owner = owner
        self._page = page

    @property
    def context(self):
        return self._page.context

    async def get(self, url):
        await self._page.goto(url, wait_until='domcontentloaded')
        return self

    async def evaluate(self, expression, await_promise=False):
        return await self._page.evaluate(expression)

    async def query_selector(self, selector):
        return await self._page.query_selector(selector)

    async def get_content(self):
        return await self._page.content()

    async def close(self):
        await self._page.close()
        try:
            await self.context.close()
        except Exception:
            pass
