"""Spike: nodriver-shaped compatibility shim over Playwright + Camoucat.

Throwaway comparison code for deciding the port style - not wired into the
service.  The goal is to run the *real* Bypassarr solve-loop helpers
(_navigate, _wait_page_ready, _has_cf_clearance) unmodified on top of it.
"""
from __future__ import annotations

import base64
import fnmatch
import itertools
from types import SimpleNamespace

from camoucat.async_api import AsyncCamoucat
from nodriver.cdp import fetch as cdp_fetch
from nodriver.cdp import input_ as cdp_input
from nodriver.cdp import network as cdp_network
from nodriver.cdp import page as cdp_page
from nodriver.cdp import storage as cdp_storage


def _module_stem(command) -> str:
    filename = getattr(getattr(command, 'gi_code', None), 'co_filename', '') or ''
    return filename.replace('\\', '/').rsplit('/', 1)[-1].removesuffix('.py')


class CookieJar:
    def __init__(self, owner):
        self._owner = owner

    async def get_all(self):
        cookies = []
        for context in list(self._owner.contexts):
            try:
                raw = await context.cookies()
            except Exception:
                continue
            for cookie in raw:
                cookies.append(SimpleNamespace(
                    name=cookie.get('name', ''),
                    value=cookie.get('value', ''),
                    domain=cookie.get('domain', ''),
                    path=cookie.get('path', '/'),
                    expires=cookie.get('expires')))
        return cookies


class EngineBrowser:
    """Browser facade with the handful of nodriver attributes we use."""

    def __init__(self, headless=True, launch_options=None):
        self._headless = headless
        self._launch_options = dict(launch_options or {})
        self._launch_cm = None
        self._browser = None
        self._main_tab = None
        self.contexts = []
        self.cookies = CookieJar(self)

    @property
    def stopped(self):
        return self._browser is None or not self._browser.is_connected()

    @property
    def main_tab(self):
        return self._main_tab

    async def start(self):
        self._launch_cm = AsyncCamoucat(headless=self._headless, **self._launch_options)
        self._browser = await self._launch_cm.__aenter__()
        page = await self._browser.new_page()
        self.contexts.append(page.context)
        self._main_tab = EngineTab(self, page)
        return self

    async def create_context(self, url='about:blank'):
        context = await self._browser.new_context()
        self.contexts.append(context)
        tab = EngineTab(self, await context.new_page())
        if url and url != 'about:blank':
            await tab.get(url)
        return tab

    async def close(self):
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._launch_cm is not None:
            await self._launch_cm.__aexit__(None, None, None)


_MOUSE_BUTTONS = {cdp_input.MouseButton.LEFT: 'left',
                  cdp_input.MouseButton.RIGHT: 'right',
                  cdp_input.MouseButton.MIDDLE: 'middle'}


class EngineTab:
    """Tab facade over a Playwright Page."""

    def __init__(self, owner, page):
        self._owner = owner
        self._page = page
        self._listeners = []
        self._request_guard = None
        self._routes = {}
        self._route_ids = itertools.count(1)
        self._route_installed = False
        self._block_route_installed = False
        self._blocked_patterns = []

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

    # -- event plumbing -------------------------------------------------
    def add_handler(self, event_type, callback):
        if event_type is cdp_page.FrameNavigated:
            def listener(frame):
                callback(SimpleNamespace(frame=SimpleNamespace(
                    parent_id=None if frame.parent_frame is None else 'sub',
                    url=frame.url or '')))
            self._page.on('framenavigated', listener)
            self._listeners.append((event_type, callback, 'framenavigated', listener))
        elif event_type is cdp_page.DomContentEventFired:
            def listener(_):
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

    # -- command translation -------------------------------------------
    async def send(self, command):
        stem = _module_stem(command)
        name = getattr(getattr(command, 'gi_code', None), 'co_qualname', '')
        args = command.gi_frame.f_locals if getattr(command, 'gi_frame', None) else {}

        if stem == 'page' and name == 'navigate':
            await self._page.goto(args['url'], wait_until='commit')
            return 'main', 'loader', None
        if stem == 'page' and name == 'capture_screenshot':
            return base64.b64encode(await self._page.screenshot()).decode()
        if stem == 'page' and name == 'bring_to_front':
            await self._page.bring_to_front()
            return None
        if stem == 'page' and name == 'get_frame_tree':
            return SimpleNamespace(frame=SimpleNamespace(id_='main'))
        if stem == 'page' and name == 'enable':
            return None
        if stem == 'network' and name == 'enable':
            return None
        if stem == 'network' and name == 'set_bypass_service_worker':
            return None
        if stem == 'network' and name == 'set_blocked_ur_ls':
            await self._set_blocked(args.get('urls') or [])
            return None
        if stem == 'storage' and name == 'set_cookies':
            await self._set_cookies(args.get('cookies') or [])
            return None
        if stem == 'fetch' and name == 'enable':
            await self._install_route()
            return None
        if stem == 'fetch' and name in ('fail_request', 'continue_request'):
            route = self._routes.pop(args.get('request_id'), None)
            if route is not None:
                if name == 'fail_request':
                    await route.abort()
                else:
                    await route.continue_()
            return None
        if stem == 'input_' and name == 'dispatch_mouse_event':
            kind, x, y = args.get('type_'), args.get('x'), args.get('y')
            button = _MOUSE_BUTTONS.get(args.get('button'), 'left')
            if kind == 'mouseMoved':
                await self._page.mouse.move(x, y)
            elif kind == 'mousePressed':
                await self._page.mouse.down(button=button)
            elif kind == 'mouseReleased':
                await self._page.mouse.up(button=button)
            return None
        raise NotImplementedError(f'send({stem}.{name})')

    # -- route-backed operations ---------------------------------------
    async def _install_route(self):
        if self._route_installed:
            return
        self._route_installed = True

        async def handle(route):
            request = route.request
            request_id = next(self._route_ids)
            self._routes[request_id] = route
            event = SimpleNamespace(
                request=SimpleNamespace(url=request.url),
                resource_type=(cdp_network.ResourceType.DOCUMENT
                               if request.resource_type == 'document'
                               else cdp_network.ResourceType.OTHER),
                frame_id=('main' if request.frame == self._page.main_frame else 'sub'),
                request_id=request_id)
            try:
                await self._request_guard(event)
            finally:
                leftover = self._routes.pop(request_id, None)
                if leftover is not None:
                    await leftover.continue_()

        await self._page.route('**/*', handle)

    async def _set_blocked(self, urls):
        self._blocked_patterns = list(urls)
        if self._block_route_installed:
            return
        self._block_route_installed = True

        async def handle(route):
            url = route.request.url.lower()
            if any(fnmatch.fnmatch(url, pattern.lower()) for pattern in self._blocked_patterns):
                await route.abort()
            else:
                await route.fallback()

        await self._page.route('**/*', handle)

    async def _set_cookies(self, cookies):
        translated = []
        for cookie in cookies:
            entry = {'name': cookie.name, 'value': cookie.value,
                     'path': cookie.path or '/'}
            if getattr(cookie, 'url', None):
                entry['url'] = cookie.url
            else:
                entry['domain'] = cookie.domain or ''
            translated.append(entry)
        await self.context.add_cookies(translated)
