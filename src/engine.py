"""Nodriver-shaped adapter over Playwright + Camoucat.

The service was written against nodriver's CDP-based tab/browser objects.
This module keeps that surface (evaluate, query_selector, send, cookies...)
on top of Playwright so the tuned solve loop runs unchanged on Camoufox.
"""
from __future__ import annotations

import asyncio
import base64
import fnmatch
import itertools
import time
from types import SimpleNamespace
from urllib.parse import urlparse

from cdp_shim import fetch as cdp_fetch
from cdp_shim import input_ as cdp_input
from cdp_shim import network as cdp_network
from cdp_shim import page as cdp_page

from camoucat.async_api import AsyncCamoucat

_MOUSE_BUTTONS = {cdp_input.MouseButton.LEFT: 'left',
                  cdp_input.MouseButton.RIGHT: 'right',
                  cdp_input.MouseButton.MIDDLE: 'middle'}


_CHALLENGE_HOSTS = ('challenges.cloudflare.com',)


def _is_challenge_host(url):
    if 'challenges.cloudflare.com' not in url:
        return False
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
        self._ws_guard = None
        self._ws_routes = {}
        self._ws_route_installed = False
        self._routes = {}
        self._route_ids = itertools.count(1)
        self._route_installed = False
        self._blocked_patterns = []
        self._blocked_exts = frozenset()
        self._blocked_globs = []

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
        timeout = 9.0 if await_promise else 3.0
        return await asyncio.wait_for(self._page.evaluate(expression), timeout=timeout)

    async def query_selector(self, selector):
        return await asyncio.wait_for(self._page.query_selector(selector), timeout=3.0)

    async def get_content(self):
        return await asyncio.wait_for(self._page.content(), timeout=5.0)

    async def close(self):
        context = self.context
        try:
            await self._page.close()
        finally:
            self._listeners.clear()
            self._routes.clear()
            self._request_guard = None
            self._ws_guard = None
            self._ws_routes.clear()
            try:
                await context.close()
            except Exception:
                if getattr(self._owner, 'reuse_window', False) is True:
                    raise
            # Keep a failed or cancelled context reachable for slot teardown.
            if context in self._owner.contexts:
                self._owner.contexts.remove(context)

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
        elif event_type is cdp_network.WebSocketCreated:
            self._ws_guard = callback
        elif event_type is cdp_fetch.RequestPaused:
            self._request_guard = callback
        else:
            raise NotImplementedError(f'add_handler({event_type!r})')

    def remove_handler(self, event_type, callback):
        if event_type is cdp_network.WebSocketCreated:
            if self._ws_guard is callback:
                self._ws_guard = None
            return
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
        cmd = next(command)
        method = cmd['method']
        params = cmd.get('params') or {}
        command.close()

        if method == 'Page.navigate':
            target = params['url']
            current = getattr(self._page, 'url', '') or ''
            same_doc = (
                bool(current)
                and '#' in target
                and current.split('#', 1)[0] == target.split('#', 1)[0]
            )
            await self._page.goto(target, wait_until='commit')
            return 'main', (None if same_doc else 'loader'), None
        if method == 'Page.captureScreenshot':
            return base64.b64encode(await self._page.screenshot()).decode()
        if method == 'Page.bringToFront':
            await self._page.bring_to_front()
            return None
        if method == 'Page.getFrameTree':
            return SimpleNamespace(frame=SimpleNamespace(id_='main'))
        if method in ('Page.enable', 'Network.enable', 'Network.setBypassServiceWorker'):
            return None
        if method == 'Network.setBlockedURLs':
            await self._set_blocked_urls(params.get('urls') or [])
            return None
        if method in ('Storage.setCookies', 'Network.setCookies'):
            await self._set_cookies(params.get('cookies') or [])
            return None
        if method == 'Fetch.enable':
            await self._install_route()
            await self._install_ws_route()
            return None
        if method in ('Fetch.failRequest', 'Fetch.continueRequest'):
            ws_route = self._ws_routes.pop(params.get('requestId'), None)
            if ws_route is not None:
                if method == 'Fetch.failRequest':
                    await ws_route.close()
                else:
                    ws_route.connect_to_server()
                return None
            route = self._routes.pop(params.get('requestId'), None)
            if route is not None:
                if method == 'Fetch.failRequest':
                    await route.abort()
                else:
                    await route.continue_()
            return None
        if method == 'Input.dispatchMouseEvent':
            kind = params.get('type_')
            button = _MOUSE_BUTTONS.get(params.get('button'), 'left')
            if kind == 'mouseMoved':
                await self._page.mouse.move(params['x'], params['y'])
            elif kind == 'mousePressed':
                await self._page.mouse.down(button=button)
            elif kind == 'mouseReleased':
                await self._page.mouse.up(button=button)
            return None
        if method == 'Input.dispatchKeyEvent':
            kind = params.get('type_')
            if kind == 'keyDown':
                await self._page.keyboard.down(params['key'])
            elif kind == 'keyUp':
                await self._page.keyboard.up(params['key'])
            return None
        raise NotImplementedError(f'send({method})')

    # -- route-backed operations ---------------------------------------
    async def _install_route(self):
        """Install a single catch-all route handling both URL blocking and SSRF guard."""
        if self._route_installed:
            return

        async def handle(route):
            request = route.request
            if self._blocked_exts or self._blocked_globs:
                url_low = request.url.lower()
                if not _is_challenge_host(url_low):
                    path = url_low.split('?', 1)[0].split('#', 1)[0]
                    dot = path.rfind('.')
                    if (dot != -1 and path[dot + 1:] in self._blocked_exts) or any(
                            fnmatch.fnmatch(url_low, pattern) for pattern in self._blocked_globs):
                        try:
                            await route.abort()
                        except Exception:
                            pass
                        return
            if self._request_guard is None:
                try:
                    await route.continue_()
                except Exception:
                    pass
                return
            request_id = next(self._route_ids)
            self._routes[request_id] = route
            event = SimpleNamespace(
                request=SimpleNamespace(url=request.url),
                resource_type=(cdp_network.ResourceType.DOCUMENT
                               if request.resource_type == 'document'
                               else cdp_network.ResourceType.OTHER),
                frame_id=('main' if request.frame == self._page.main_frame else 'sub'),
                request_id=request_id)
            guard_failed = False
            try:
                await self._request_guard(event)
            except BaseException:
                guard_failed = True
                raise
            finally:
                leftover = self._routes.pop(request_id, None)
                if leftover is not None:
                    try:
                        if guard_failed or self._request_guard is not None:
                            await leftover.abort()
                        else:
                            await leftover.continue_()
                    except Exception:
                        pass

        await self._page.route('**/*', handle)
        self._route_installed = True

    async def _install_ws_route(self):
        """Bridge page.route_web_socket to the WebSocketCreated guard callback.

        The callback decides via Fetch.continueRequest (connect_to_server)
        or Fetch.failRequest (close), mirroring the HTTP route guard. If a
        callback never sends a command, an uneventful guard means allowed.
        """
        if self._ws_route_installed or self._ws_guard is None:
            return
        route_web_socket = getattr(self._page, 'route_web_socket', None)
        if route_web_socket is None:
            return

        async def handle(ws_route):
            if self._ws_guard is None:
                try:
                    ws_route.connect_to_server()
                except Exception:
                    pass
                return
            request_id = next(self._route_ids)
            self._ws_routes[request_id] = ws_route
            event = SimpleNamespace(url=ws_route.url, request_id=request_id)
            guard_failed = False
            try:
                await self._ws_guard(event)
            except BaseException:
                guard_failed = True
                raise
            finally:
                leftover = self._ws_routes.pop(request_id, None)
                if leftover is not None:
                    try:
                        if guard_failed:
                            await leftover.close()
                        else:
                            leftover.connect_to_server()
                    except Exception:
                        pass

        await route_web_socket('**/*', handle)
        self._ws_route_installed = True

    async def _set_blocked_urls(self, urls):
        self._blocked_patterns = list(urls)
        self._blocked_exts = frozenset(
            p.lower()[2:] for p in self._blocked_patterns
            if p.startswith('*.') and '*' not in p[2:] and '?' not in p[2:]
        )
        self._blocked_globs = [
            p.lower() for p in self._blocked_patterns
            if not (p.startswith('*.') and '*' not in p[2:] and '?' not in p[2:])
        ]
        if self._blocked_exts or self._blocked_globs:
            await self._install_route()

    async def get_cookies(self, urls=None):
        """Read cookies scoped to this tab's context (and optional URL list)."""
        raw = await (self.context.cookies(urls) if urls else self.context.cookies())
        out = []
        for cookie in raw:
            same_site = cookie.get('sameSite')
            out.append(SimpleNamespace(
                name=cookie.get('name', ''),
                value=cookie.get('value', ''),
                domain=cookie.get('domain', ''),
                path=cookie.get('path', '/'),
                expires=cookie.get('expires'),
                http_only=bool(cookie.get('httpOnly')),
                secure=bool(cookie.get('secure')),
                same_site=SimpleNamespace(value=same_site) if same_site else None))
        return out

    async def _set_cookies(self, cookies):
        translated = []
        for cookie in cookies:
            entry = {'name': cookie.name, 'value': cookie.value}
            if getattr(cookie, 'domain', None):
                entry['domain'] = cookie.domain
                entry['path'] = cookie.path or '/'
            elif getattr(cookie, 'url', None):
                entry['url'] = cookie.url
            else:
                entry['domain'] = ''
                entry['path'] = cookie.path or '/'
            translated.append(entry)
        await self.context.add_cookies(translated)


class CookieJar:
    """browser.cookies.get_all() over every open Playwright context."""

    def __init__(self, owner):
        self._owner = owner

    async def get_all(self, urls=None):
        cookies = []
        for context in list(self._owner.contexts):
            try:
                raw = await (context.cookies(urls) if urls else context.cookies())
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
        self.reuse_window = self._launch_options.get('firefox_user_prefs', {}).get(
            'bypassarr.reuseWindow', False)
        self._shared_slot = None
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

    @property
    def _process_pid(self):
        """PID of this browser's Playwright Node driver (parent of the Camoucat subtree)."""
        browser = self._browser
        if browser is None:
            return None
        try:
            impl = getattr(browser, '_impl_obj', None)
            conn = getattr(impl, '_connection', None)
            transport = getattr(conn, '_transport', None)
            proc = getattr(transport, '_proc', None)
            pid = getattr(proc, 'pid', None)
            return int(pid) if isinstance(pid, int) and pid > 0 else None
        except Exception:
            return None

    async def start(self, *, shared_driver=False):
        factory = AsyncCamoucat
        shared = shared_driver and self.reuse_window and self._launch_options[
            'firefox_user_prefs'].get('bypassarr.shareBrowser', False)
        if shared_driver:
            from rotation_driver import rotation_driver
            factory = rotation_driver.share if shared else rotation_driver.launch
        self._launch_cm = factory(headless=self._headless, **self._launch_options)
        opened = await self._launch_cm.__aenter__()
        if shared:
            self._browser, self._shared_slot = opened
        else:
            self._browser = opened
        try:
            self._main_tab = await self.create_context()
        except BaseException:
            await self.close()
            raise
        return self

    async def create_context(self, url='about:blank', proxy=None):
        opts = dict(self._context_options)
        if proxy is not None:
            opts['proxy'] = proxy
        started = time.monotonic()
        context = await self._browser.new_context(**opts)
        created = time.monotonic()
        self.contexts.append(context)
        try:
            if self._shared_slot is not None:
                # Inert routing label read by the pinned adapter before any page opens.
                await context.add_init_script(script=f'/*BypassarrWindow:{self._shared_slot}*/')
            tab = EngineTab(self, await context.new_page())
            tab.preparation_times = (created - started, time.monotonic() - created)
            if url and url != 'about:blank':
                await tab.get(url)
            return tab
        except BaseException:
            try:
                await context.close()
            except Exception:
                if self._shared_slot is not None:
                    await self.close()
                    raise
            if context in self.contexts:
                self.contexts.remove(context)
            raise

    async def close(self):
        if self._browser is None:
            return
        browser, self._browser = self._browser, None
        contexts, self.contexts = self.contexts, []
        self._main_tab = None
        try:
            if self._shared_slot is None:
                await browser.close()
            else:
                self._shared_slot = None
                try:
                    for context in contexts:
                        await asyncio.wait_for(context.close(), timeout=3)
                except BaseException:
                    # Never hand a window with uncertain ownership to a new lease.
                    if browser.is_connected():
                        await browser.close()
                    raise
        finally:
            if self._launch_cm is not None:
                launch_cm, self._launch_cm = self._launch_cm, None
                await launch_cm.__aexit__(None, None, None)
