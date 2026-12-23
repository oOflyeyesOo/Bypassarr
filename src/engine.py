"""Nodriver-shaped adapter over Playwright + Camoucat.

The service was written against nodriver's CDP-based tab/browser objects.
This module keeps that surface (evaluate, query_selector, send, cookies...)
on top of Playwright so the tuned solve loop runs unchanged on Camoufox.
"""
from __future__ import annotations

from types import SimpleNamespace

from nodriver.cdp import fetch as cdp_fetch
from nodriver.cdp import network as cdp_network
from nodriver.cdp import page as cdp_page


class EngineTab:
    """Tab facade over a Playwright Page."""

    def __init__(self, owner, page):
        self._owner = owner
        self._page = page
        self._listeners = []
        self._request_guard = None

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

    # -- event plumbing ------------------------------------------------
    def add_handler(self, event_type, callback):
        if event_type is cdp_page.FrameNavigated:
            def listener(frame):
                callback(SimpleNamespace(frame=SimpleNamespace(
                    parent_id=None if frame.parent_frame is None else 'sub',
                    url=frame.url or '')))
            self._page.on('framenavigated', listener)
            self._listeners.append((event_type, callback, 'framenavigated', listener))
        elif event_type is cdp_page.DomContentEventFired:
            def listener():
                callback(SimpleNamespace(timestamp=0))
            self._page.on('domcontentloaded', listener)
            self._listeners.append((event_type, callback, 'domcontentloaded', listener))
        elif event_type is cdp_network.ResponseReceived:
            def listener(response):
                callback(SimpleNamespace(
                    frame_id=('main' if response.frame == self._page.main_frame else 'sub'),
                    type_=(cdp_network.ResourceType.DOCUMENT
                           if response.request.resource_type == 'document'
                           else cdp_network.ResourceType.OTHER),
                    response=SimpleNamespace(url=response.url, status=response.status)))
            self._page.on('response', listener)
            self._listeners.append((event_type, callback, 'response', listener))
        elif event_type is cdp_fetch.RequestPaused:
            self._request_guard = callback
        else:
            raise NotImplementedError(f'add_handler({event_type!r})')

    def remove_handler(self, event_type, callback):
        if event_type is cdp_fetch.RequestPaused:
            if self._request_guard is callback:
                self._request_guard = None
            return
        for entry in list(self._listeners):
            if entry[0] is event_type and entry[1] is callback:
                self._page.remove_listener(entry[2], entry[3])
                self._listeners.remove(entry)
