"""Nodriver-shaped adapter over Playwright + Camoucat.

The service was written against nodriver's CDP-based tab/browser objects.
This module keeps that surface (evaluate, query_selector, send, cookies...)
on top of Playwright so the tuned solve loop runs unchanged on Camoufox.
"""
from __future__ import annotations

import base64
import fnmatch
import itertools
from types import SimpleNamespace
from urllib.parse import urlparse

from nodriver.cdp import fetch as cdp_fetch
from nodriver.cdp import input_ as cdp_input
from nodriver.cdp import network as cdp_network
from nodriver.cdp import page as cdp_page

from camoucat.async_api import AsyncCamoucat

_MOUSE_BUTTONS = {cdp_input.MouseButton.LEFT: 'left',
                  cdp_input.MouseButton.RIGHT: 'right',
                  cdp_input.MouseButton.MIDDLE: 'middle'}


def _module_stem(command):
    filename = getattr(getattr(command, 'gi_code', None), 'co_filename', '') or ''
    return filename.replace('\\', '/').rsplit('/', 1)[-1].removesuffix('.py')


_CHALLENGE_HOSTS = ('challenges.cloudflare.com',)


def _is_challenge_host(url):
    host = urlparse(url).hostname or ''
    return any(host == name or host.endswith('.' + name) for name in _CHALLENGE_HOSTS)


class _EngineElement:
    def __init__(self, locator):
        self._locator = locator

    async def click(self):
        await self._locator.click()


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

    async def find(self, text, best_match=False, timeout=10):
        return _EngineElement(self._page.get_by_text(text, exact=False).first)

    async def turnstile_iframe_rect(self, host='challenges.cloudflare.com'):
        """Bounding box of the Turnstile iframe via the frame tree.

        The frame tree reaches iframes inside closed shadow roots, which DOM
        queries cannot see. Returns (x, y, width, height) or None.
        """
        for frame in self._page.frames:
            if host in (frame.url or ''):
                element = await frame.frame_element()
                box = await element.bounding_box()
                if box is not None:
                    return box['x'], box['y'], box['width'], box['height']
        return None

    async def turnstile_checkbox_center(self, host='challenges.cloudflare.com'):
        """Centre of the real checkbox input inside the Turnstile frame.

        Playwright reports locator boxes in main-frame viewport coordinates
        even for out-of-process iframes, so the clicked point is the control
        itself rather than an edge estimate. Returns (x, y) or None when the
        checkbox is missing, disabled, or already checked.
        """
        for frame in self._page.frames:
            if host not in (frame.url or ''):
                continue
            locator = frame.locator('input[type=checkbox]')
            if await locator.count() == 0:
                continue
            first = locator.first
            if (await first.is_disabled()
                    or await first.get_attribute('aria-checked') == 'true'):
                return None
            box = await first.bounding_box()
            if box:
                return (box['x'] + box['width'] / 2,
                        box['y'] + box['height'] / 2)
        return None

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
            patterns = args.get('url_patterns') or args.get('urls') or []
            await self._set_blocked_urls(patterns)
            return None
        if name == 'set_cookies' and stem in ('storage', 'network'):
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
            kind = args.get('type_')
            button = _MOUSE_BUTTONS.get(args.get('button'), 'left')
            if kind == 'mouseMoved':
                await self._page.mouse.move(args['x'], args['y'])
            elif kind == 'mousePressed':
                await self._page.mouse.down(button=button)
            elif kind == 'mouseReleased':
                await self._page.mouse.up(button=button)
            return None
        if stem == 'input_' and name == 'dispatch_key_event':
            kind = args.get('type_')
            if kind == 'keyDown':
                await self._page.keyboard.down(args['key'])
            elif kind == 'keyUp':
                await self._page.keyboard.up(args['key'])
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
                if self._request_guard is not None:
                    await self._request_guard(event)
            finally:
                leftover = self._routes.pop(request_id, None)
                if leftover is not None:
                    await leftover.continue_()

        await self._page.route('**/*', handle)

    async def _set_blocked_urls(self, urls):
        self._blocked_patterns = list(urls)
        if self._block_route_installed:
            return
        self._block_route_installed = True

        async def handle(route):
            url = route.request.url.lower()
            if not _is_challenge_host(url) and any(
                    fnmatch.fnmatch(url, pattern.lower()) for pattern in self._blocked_patterns):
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


class CookieJar:
    """browser.cookies.get_all() over every open Playwright context."""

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
                same_site = cookie.get('sameSite')
                cookies.append(SimpleNamespace(
                    name=cookie.get('name', ''),
                    value=cookie.get('value', ''),
                    domain=cookie.get('domain', ''),
                    path=cookie.get('path', '/'),
                    expires=cookie.get('expires'),
                    http_only=bool(cookie.get('httpOnly')),
                    secure=bool(cookie.get('secure')),
                    same_site=SimpleNamespace(value=same_site) if same_site else None))
        return cookies


class EngineBrowser:
    """Browser facade over a Camoucat launch and its Playwright contexts."""

    def __init__(self, headless=True, launch_options=None, context_options=None):
        self._headless = headless
        self._launch_options = dict(launch_options or {})
        self._context_options = dict(context_options or {})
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

    @property
    def version(self):
        return self._browser.version if self._browser is not None else None

    async def start(self):
        self._launch_cm = AsyncCamoucat(headless=self._headless, **self._launch_options)
        self._browser = await self._launch_cm.__aenter__()
        self._main_tab = await self.create_context()
        return self

    async def create_context(self, url='about:blank'):
        context = await self._browser.new_context(**self._context_options)
        self.contexts.append(context)
        tab = EngineTab(self, await context.new_page())
        if url and url != 'about:blank':
            await tab.get(url)
        return tab

    async def close(self):
        if self._browser is None:
            return
        browser, self._browser = self._browser, None
        try:
            await browser.close()
        finally:
            if self._launch_cm is not None:
                launch_cm, self._launch_cm = self._launch_cm, None
                await launch_cm.__aexit__(None, None, None)
