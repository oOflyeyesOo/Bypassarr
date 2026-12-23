# Camoufox Port Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace Bypassarr's Chrome/nodriver engine with a Playwright/Camoucat adapter so the service, sessions and warm pool run unchanged on Camoufox.

**Architecture:** One adapter module (`src/engine.py`) exposes the nodriver-shaped surface the service already uses; `src/utils.py` builds Camoucat launch options on top of it. The adapter is proven by unit tests with fake Playwright objects plus one browser-gated end-to-end smoke test. Follow-up plans cover the solve-loop native rewrites + challenge benchmark, then Docker packaging and publishing.

**Tech Stack:** Python 3.13, Camoucat 0.5.12 (Camoufox Firefox build v159.0-beta.48), Playwright 1.62.0, Bottle, unittest.

**Spec:** `docs/superpowers/specs/2026-12-22-camoufox-port-design.md`

## Global Constraints

- All work happens in the worktree `C:\Users\oofly\Bypassarr-camoufox` on branch `camoufox-port`; the `main` checkout is never touched.
- Python 3.11-3.14. Run tests with the existing venv from the worktree root:
  `$env:PYTHONPATH = 'src'; C:\Users\oofly\Bypassarr\.venv\Scripts\python.exe -m unittest <module> -v`
- Installed engine versions: camoucat 0.5.12, camoucore 0.8.3, Playwright 1.62.0, browser v159.0-beta.48 (official/stable).
- No CDP. Firefox only. `page.evaluate` runs in the isolated world; `'mw:'` expressions need `main_world_eval=True` in launch options.
- `nodriver` stays installed as the source of the CDP command/datatype classes the shim dispatches on - it is never used to launch a browser.
- Every browser launch uses one pinned identity (fixed fingerprint config/seed, OS, locale, screen); no per-launch re-randomization.
- Docker target is Linux amd64 only (packaged in a later plan).
- Tests are `unittest` style; CI runs `PYTHONPATH=src python -m unittest discover -s tests -t .`

## Review Focus

Five inputs/conditions the spec implies and this plan's tests must pin:

1. An authenticated proxy URL - credentials must land in Playwright's proxy dict as `username`/`password`, never inline in `server`.
2. `IGNORE_CERTIFICATE_ERRORS=true` - belongs on the BrowserContext (`ignore_https_errors`), not on launch; the wrong guess silently breaks self-signed indexers.
3. A context closed while the cookie jar enumerates it - skipped, never raised.
4. A CDP command the service still issues but the shim does not map - `send()` raises `NotImplementedError` naming it; never a silent no-op.
5. Closing the same browser twice (warm-pool recycle + session destroy) - `close()` is idempotent.

## File Structure

- Create `src/engine.py` - Camoucat lifecycle, tab facade, command dispatch, cookie jar.
- Create `tests/test_engine.py` - adapter unit tests with fake Playwright objects.
- Modify `src/utils.py` - `get_browser`/`close_browser`/`get_user_agent` on the engine; delete Chrome launch args, proxy extension, Xvfb.
- Modify `requirements.txt` - add `camoucat[geoip]`, drop `xvfbwrapper`.
- Modify `tests/test_launch_args.py` - rewritten for engine launch options.
- Modify `tests/test_proxy_credentials.py` - proxy dict mapping instead of extension contents.
- Modify `tests/test_warm_browser.py`, `tests/test_session_lifetime.py`, `tests/test_lifecycle.py` - engine-shaped fakes only, behavioral assertions unchanged.
- Create `tests/test_engine_smoke.py` - browser-gated end-to-end `/v1` smoke.

---

### Task 1: EngineTab page operations

**Files:**
- Create: `src/engine.py`
- Create: `tests/test_engine.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `class EngineTab: __init__(self, owner, page)`, `@property context` (returns `page.context`), `async def get(self, url) -> EngineTab`, `async def evaluate(self, expression, await_promise=False)`, `async def query_selector(self, selector)`, `async def get_content(self) -> str`, `async def close(self) -> None`. In tests: `FakePage` and `FakeContext` helpers that later tasks extend.

- [ ] **Step 1: Write the failing tests** in `tests/test_engine.py`

```python
import unittest
from types import SimpleNamespace

from engine import EngineTab


class FakeContext:
    def __init__(self):
        self.cookies_value = []
        self.closed = False

    async def cookies(self):
        if self.closed:
            raise RuntimeError('closed')
        return self.cookies_value

    async def add_cookies(self, entries):
        self.added_cookies = entries

    async def close(self):
        self.closed = True


class FakePage:
    def __init__(self):
        self.context = FakeContext()
        self.main_frame = object()
        self.calls = []
        self.listeners = {}
        self.route_handlers = []
        self.screenshot_bytes = b'shot'

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    async def route(self, pattern, handler):
        self.route_handlers.append(handler)

    async def goto(self, url, wait_until=None):
        self.calls.append(('goto', url, wait_until))

    async def evaluate(self, expression):
        self.calls.append(('evaluate', expression))
        return 'eval-result'

    async def query_selector(self, selector):
        self.calls.append(('query_selector', selector))
        return 'element'

    async def content(self):
        return '<html>content</html>'

    async def screenshot(self):
        return self.screenshot_bytes

    async def bring_to_front(self):
        self.calls.append(('bring_to_front',))

    async def close(self):
        self.calls.append(('close',))


class EngineTabPageOpsTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_navigates_and_returns_tab(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        self.assertIs(await tab.get('https://site.test/'), tab)
        self.assertIn(('goto', 'https://site.test/', 'domcontentloaded'), page.calls)

    async def test_evaluate_and_query_selector_delegate(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        self.assertEqual(await tab.evaluate('document.title'), 'eval-result')
        self.assertEqual(await tab.query_selector('h1'), 'element')

    async def test_get_content_and_close_delegate(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        self.assertEqual(await tab.get_content(), '<html>content</html>')
        await tab.close()
        self.assertIn(('close',), page.calls)
```

- [ ] **Step 2: Run to verify it fails**

`$env:PYTHONPATH = 'src'; C:\Users\oofly\Bypassarr\.venv\Scripts\python.exe -m unittest tests.test_engine -v`
Expected: FAIL/ERROR with `ModuleNotFoundError: No module named 'engine'`.

- [ ] **Step 3: Implement** `src/engine.py` with module docstring ("nodriver-shaped adapter over Playwright/Camoucat"), `EngineTab` holding `_owner` and `_page`, the five methods above (get uses `wait_until='domcontentloaded'`; close closes the page and then its context, swallowing context-close errors).

- [ ] **Step 4: Run to verify it passes**

Same command. Expected: 3 tests OK.

- [ ] **Step 5: Commit**

```
git add src/engine.py tests/test_engine.py
git commit -m "Add engine tab page operations"
```

---

### Task 2: EngineTab event handlers

**Files:**
- Modify: `src/engine.py`, `tests/test_engine.py`

**Interfaces:**
- Consumes: `EngineTab` from Task 1.
- Produces: `add_handler(self, event_type, callback)` and `remove_handler(self, event_type, callback)` supporting `nodriver.cdp.page.FrameNavigated`, `page.DomContentEventFired`, `network.ResponseReceived`, `fetch.RequestPaused`. Frame navigations invoke `callback(SimpleNamespace(frame=SimpleNamespace(parent_id, url)))`; DOM content invokes `callback(SimpleNamespace(timestamp=0))`; responses invoke `callback(SimpleNamespace(frame_id, type_, response=SimpleNamespace(url, status)))`; a `RequestPaused` handler is stored as `_request_guard`.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_engine.py`)

```python
from nodriver.cdp import fetch, network, page as cdp_page

class EngineTabHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_navigated_invokes_callback_with_parent_and_url(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        events = []
        tab.add_handler(cdp_page.FrameNavigated, events.append)
        listener = fpage.listeners['framenavigated'][0]
        frame = SimpleNamespace(parent_frame=None, url='https://site.test/')
        listener(frame)
        self.assertEqual(events[0].frame.url, 'https://site.test/')
        self.assertIsNone(events[0].frame.parent_id)

    async def test_dom_content_and_response_events_map(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        dom, responses = [], []
        tab.add_handler(cdp_page.DomContentEventFired, dom.append)
        tab.add_handler(network.ResponseReceived, responses.append)
        fpage.listeners['domcontentloaded'][0]()
        response = SimpleNamespace(frame=fpage.main_frame, url='https://site.test/',
                                   status=200,
                                   request=SimpleNamespace(resource_type='document'))
        fpage.listeners['response'][0](response)
        self.assertEqual(len(dom), 1)
        self.assertEqual(responses[0].frame_id, 'main')
        self.assertIs(responses[0].type_, network.ResourceType.DOCUMENT)

    async def test_request_paused_registers_and_removes_guard(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        guard = object()
        tab.add_handler(fetch.RequestPaused, guard)
        self.assertIs(tab._request_guard, guard)
        tab.remove_handler(fetch.RequestPaused, guard)
        self.assertIsNone(tab._request_guard)

    async def test_remove_handler_removes_listener(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        callback = lambda event: None
        tab.add_handler(cdp_page.FrameNavigated, callback)
        tab.remove_handler(cdp_page.FrameNavigated, callback)
        self.assertEqual(fpage.listeners['framenavigated'], [])
```

- [ ] **Step 2: Run to verify it fails**

`... -m unittest tests.test_engine.EngineTabHandlerTests -v` - Expected: ERROR (`AttributeError: 'EngineTab' object has no attribute 'add_handler'`).

- [ ] **Step 3: Implement** `add_handler`/`remove_handler` in `src/engine.py` using `is` comparisons against the imported event classes and a `_listeners` list of `(event_type, callback, playwright_event, listener)` tuples so removal is exact. Unknown event types raise `NotImplementedError`.

- [ ] **Step 4: Run to verify it passes**

`... -m unittest tests.test_engine -v` - Expected: all 7 tests OK.

- [ ] **Step 5: Commit**

```
git add src/engine.py tests/test_engine.py
git commit -m "Map nodriver events to playwright listeners"
```

---

### Task 3: EngineTab command dispatch

**Files:**
- Modify: `src/engine.py`, `tests/test_engine.py`

**Interfaces:**
- Consumes: `EngineTab`, handlers from Tasks 1-2.
- Produces: `async def send(self, command)`. Dispatch keys off the command generator's module file stem and qualname. Supported: `page`: navigate -> `('main', 'loader', None)` after `goto(url, wait_until='commit')`, capture_screenshot -> base64 str, bring_to_front, get_frame_tree -> `SimpleNamespace(frame=SimpleNamespace(id_='main'))`, enable (no-op); `network`: enable, set_bypass_service_worker (no-ops), set_blocked_ur_ls(urls); `storage`: set_cookies(cookies); `fetch`: enable (install route), fail_request/continue_request (abort/continue the stored route); `input_`: dispatch_mouse_event (move/down/up). Anything else raises `NotImplementedError` naming `<stem>.<qualname>`.

- [ ] **Step 1: Write the failing tests** (append)

```python
import base64
from nodriver.cdp import input_ as cdp_input, storage

class FakeRoute:
    def __init__(self, url='https://site.test/', resource_type='document', frame=None):
        self.request = SimpleNamespace(url=url, resource_type=resource_type, frame=frame)
        self.actions = []

    async def abort(self):
        self.actions.append('abort')

    async def continue_(self):
        self.actions.append('continue')

    async def fallback(self):
        self.actions.append('fallback')


class EngineTabSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigate_maps_to_goto_commit(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        result = await tab.send(cdp_page.navigate('https://site.test/'))
        self.assertEqual(result, ('main', 'loader', None))
        self.assertIn(('goto', 'https://site.test/', 'commit'), fpage.calls)

    async def test_screenshot_returns_base64(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        self.assertEqual(base64.b64decode(await tab.send(cdp_page.capture_screenshot())), b'shot')

    async def test_set_cookies_translates_url_and_domain(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        await tab.send(storage.set_cookies([
            storage.CookieParam(name='a', value='1', url='https://site.test/'),
            storage.CookieParam(name='b', value='2', domain='.site.test', path='/x'),
        ]))
        self.assertEqual(fpage.context.added_cookies, [
            {'name': 'a', 'value': '1', 'path': '/', 'url': 'https://site.test/'},
            {'name': 'b', 'value': '2', 'path': '/x', 'domain': '.site.test'},
        ])

    async def test_fetch_interception_routes_requests(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        seen = []

        async def guard(event):
            seen.append(event)
            await tab.send(fetch.fail_request(event.request_id))

        tab.add_handler(fetch.RequestPaused, guard)
        await tab.send(fetch.enable())
        route = FakeRoute(frame=fpage.main_frame)
        await fpage.route_handlers[0](route)
        self.assertEqual(seen[0].request.url, 'https://site.test/')
        self.assertEqual(route.actions, ['abort'])

    async def test_blocked_urls_abort_matching_and_fallback_others(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        await tab.send(network.set_blocked_ur_ls(['*.png']))
        blocked = FakeRoute(url='https://site.test/a.png')
        allowed = FakeRoute(url='https://site.test/a.js')
        await fpage.route_handlers[0](blocked)
        await fpage.route_handlers[0](allowed)
        self.assertEqual(blocked.actions, ['abort'])
        self.assertEqual(allowed.actions, ['fallback'])

    async def test_mouse_events_map(self):
        fpage = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), fpage)
        for kind in ('mouseMoved', 'mousePressed', 'mouseReleased'):
            await tab.send(cdp_input.dispatch_mouse_event(
                type_=kind, x=10, y=20, button=cdp_input.MouseButton.LEFT))
        self.assertEqual(fpage.mouse_calls, [
            ('move', 10, 20), ('down', 'left'), ('up', 'left')])

    async def test_unsupported_command_raises(self):
        from nodriver.cdp import dom
        tab = EngineTab(SimpleNamespace(contexts=[]), FakePage())
        with self.assertRaisesRegex(NotImplementedError, 'dom.get_document'):
            await tab.send(dom.get_document())
```

(The `FakePage` grows a `mouse` object whose async `move(x, y)`, `down(button)`, `up(button)` append `('move', x, y)`, `('down', button)`, `('up', button)` to `self.mouse_calls`; add it in this step.)

- [ ] **Step 2: Run to verify it fails**

`... -m unittest tests.test_engine.EngineTabSendTests -v` - Expected: ERROR (`AttributeError: 'EngineTab' object has no attribute 'send'`).

- [ ] **Step 3: Implement** `send`, `_module_stem(command)`, `_install_route()` (single `page.route('**/*')` handler: build event, await `_request_guard`, then continue any leftover route so a paused request never hangs), `_set_blocked(urls)` (route handler: fnmatch abort, else `fallback()`), and `_set_cookies(cookies)`.

- [ ] **Step 4: Run to verify it passes**

`... -m unittest tests.test_engine -v` - Expected: all tests OK.

- [ ] **Step 5: Commit**

```
git add src/engine.py tests/test_engine.py
git commit -m "Translate the cdp commands the service issues"
```

---

### Task 4: EngineBrowser lifecycle and cookie jar

**Files:**
- Modify: `src/engine.py`, `tests/test_engine.py`

**Interfaces:**
- Consumes: `EngineTab` from Tasks 1-3.
- Produces: `class CookieJar: __init__(owner)`, `async def get_all(self) -> list`; `class EngineBrowser: __init__(self, headless=True, launch_options=None, context_options=None)`, `async def start(self) -> EngineBrowser`, `@property stopped`, `@property main_tab`, `@property version`, `async def create_context(self, url='about:blank') -> EngineTab`, `async def close(self) -> None`, attribute `cookies`. `start` enters `AsyncCamoucat(headless=..., **launch_options)`, creates one context with `context_options`, one page; `create_context` makes a new context + page and navigates when `url != 'about:blank'`; `stopped` is `not browser.is_connected()`; `close` is idempotent and exits the context manager exactly once.

- [ ] **Step 1: Write the failing tests** (append)

```python
import engine as engine_module

class FakeBrowser:
    def __init__(self):
        self.connected = True
        self.contexts = []
        self.close_calls = 0
        self.version = 'Firefox/159.0'

    def is_connected(self):
        return self.connected

    async def new_context(self, **kwargs):
        context = FakeContext()
        context.options = kwargs
        self.contexts.append(context)
        return context

    async def close(self):
        self.close_calls += 1
        self.connected = False


class FakeCamoucat:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.browser = FakeBrowser()
        self.exited = 0
        FakeCamoucat.instances.append(self)

    async def __aenter__(self):
        return self.browser

    async def __aexit__(self, *exc):
        self.exited += 1


class EngineBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeCamoucat.instances = []
        self.patch = mock.patch.object(engine_module, 'AsyncCamoucat', FakeCamoucat)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    async def test_start_passes_options_and_creates_main_tab(self):
        browser = engine_module.EngineBrowser(
            headless=False, launch_options={'locale': 'en-US'},
            context_options={'ignore_https_errors': True})
        await browser.start()
        launch = FakeCamoucat.instances[0]
        self.assertEqual(launch.kwargs, {'headless': False, 'locale': 'en-US'})
        self.assertIsNotNone(browser.main_tab)
        self.assertEqual(launch.browser.contexts[0].options, {'ignore_https_errors': True})

    async def test_stopped_mirrors_connection(self):
        browser = engine_module.EngineBrowser()
        await browser.start()
        self.assertFalse(browser.stopped)
        await browser.close()
        self.assertTrue(browser.stopped)

    async def test_create_context_navigates_only_for_real_urls(self):
        browser = engine_module.EngineBrowser()
        await browser.start()
        tab = await browser.create_context()
        self.assertEqual(tab._page.calls, [])
        tab = await browser.create_context(url='https://site.test/')
        self.assertIn(('goto', 'https://site.test/', 'domcontentloaded'), tab._page.calls)

    async def test_close_is_idempotent(self):
        browser = engine_module.EngineBrowser()
        await browser.start()
        await browser.close()
        await browser.close()
        self.assertEqual(FakeCamoucat.instances[0].browser.close_calls, 1)
        self.assertEqual(FakeCamoucat.instances[0].exited, 1)

    async def test_cookie_jar_aggregates_and_skips_closed_contexts(self):
        browser = engine_module.EngineBrowser()
        await browser.start()
        live = await browser.create_context()
        live.context.cookies_value = [{'name': 'cf_clearance', 'value': 'v',
                                       'domain': '.site.test', 'path': '/', 'expires': 9}]
        dead = await browser.create_context()
        dead.context.closed = True
        cookies = await browser.cookies.get_all()
        self.assertEqual([cookie.name for cookie in cookies], ['cf_clearance'])
        self.assertEqual(cookies[0].domain, '.site.test')
```

(`FakePage` needs `context` assigned in its constructor - `FakeContext.new_page` is added here returning a `FakePage` whose `context` is the creating context. Add `from unittest import mock` at the top.)

- [ ] **Step 2: Run to verify it fails**

`... -m unittest tests.test_engine.EngineBrowserTests -v` - Expected: ERROR (`AttributeError: ... 'EngineBrowser'`).

- [ ] **Step 3: Implement** `CookieJar` (iterate `list(owner.contexts)`, skip contexts whose `cookies()` raises, convert dicts to `SimpleNamespace(name, value, domain, path, expires)`) and `EngineBrowser` as specified. `close` guards on `_browser is None` after the first call.

- [ ] **Step 4: Run to verify it passes**

`... -m unittest tests.test_engine -v` - Expected: all tests OK.

- [ ] **Step 5: Commit**

```
git add src/engine.py tests/test_engine.py
git commit -m "Add engine browser lifecycle and cookie jar"
```

---

### Task 5: Launch configuration in utils

**Files:**
- Modify: `src/utils.py`, `requirements.txt`
- Modify: `tests/test_launch_args.py`, `tests/test_proxy_credentials.py`

**Interfaces:**
- Consumes: `EngineBrowser` from Task 4.
- Produces: `def _playwright_proxy(proxy: dict) -> dict` returning `{'server': proxy['url'], 'username': ..., 'password': ...}` (credential keys omitted when absent); `async def get_browser(proxy: dict = None) -> tuple[EngineBrowser, EngineTab]`; `async def close_browser(browser: EngineBrowser) -> None`; `def get_user_agent() -> str` (unchanged signature, uses `browser.version`). `get_browser` maps: `HEADLESS` -> `headless`; `LANG` -> `launch_options['locale']`; `USER_AGENT` global -> `launch_options['firefox_user_prefs']['general.useragent.override']`; `IGNORE_CERTIFICATE_ERRORS` -> `context_options['ignore_https_errors']`; proxy -> `launch_options['proxy']`; `context_options['viewport'] = {'width': 1920, 'height': 1080}`; `launch_options['main_world_eval'] = True`.

- [ ] **Step 1: Rewrite the failing tests**

`tests/test_launch_args.py` becomes:

```python
import os
import unittest
from unittest import mock
from unittest.mock import AsyncMock

import utils


class GetBrowserLaunchOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def _capture(self, env=None, proxy=None):
        browser = mock.Mock()
        browser.start = AsyncMock()
        browser.main_tab = object()
        with mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch.object(utils, 'get_config_headless', return_value=True), \
                mock.patch.object(utils, 'EngineBrowser', return_value=browser) as ctor:
            result, tab = await utils.get_browser(proxy)
        self.assertIs(result, browser)
        self.assertIs(tab, browser.main_tab)
        return ctor.call_args.kwargs

    async def test_headless_is_passed(self):
        self.assertTrue((await self._capture())['headless'])

    async def test_lang_maps_to_locale(self):
        kwargs = await self._capture(env={'LANG': 'en_US.UTF-8'})
        self.assertEqual(kwargs['launch_options']['locale'], 'en_US.UTF-8')

    async def test_no_lang_omits_locale(self):
        self.assertNotIn('locale', (await self._capture())['launch_options'])

    async def test_proxy_maps_credentials_to_playwright_dict(self):
        proxy = {'url': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'}
        kwargs = await self._capture(proxy=proxy)
        self.assertEqual(kwargs['launch_options']['proxy'], {
            'server': 'http://proxy.example.com:8080', 'username': 'u', 'password': 'p'})

    async def test_no_proxy_adds_no_proxy_option(self):
        self.assertNotIn('proxy', (await self._capture())['launch_options'])

    async def test_ignore_certificate_errors_maps_to_context_option(self):
        kwargs = await self._capture(env={'IGNORE_CERTIFICATE_ERRORS': 'true'})
        self.assertTrue(kwargs['context_options']['ignore_https_errors'])

    async def test_main_world_eval_enabled(self):
        self.assertTrue((await self._capture())['launch_options']['main_world_eval'])

    def test_chrome_only_helpers_are_gone(self):
        self.assertFalse(hasattr(utils, 'create_proxy_extension'))
```

`tests/test_proxy_credentials.py`: keep its existing credential-parsing tests that do not touch Chrome internals; replace any extension/file assertions with `_playwright_proxy` mapping assertions (same proxy dict as above, plus a proxy without credentials omitting username/password).

- [ ] **Step 2: Run to verify it fails**

`... -m unittest tests.test_launch_args -v` - Expected: FAIL (`ModuleNotFoundError`/`AttributeError: EngineBrowser`).

- [ ] **Step 3: Implement** in `src/utils.py`: add `from engine import EngineBrowser`; `_playwright_proxy`; rewrite `get_browser` to build options and return `(browser, browser.main_tab)`; `close_browser` awaits `browser.close()`; `get_user_agent` reads `browser.version` instead of `get_version()`/navigator UA. Delete `create_proxy_extension` and the Chrome arg list. Before deleting `get_chrome_exe_path`/`start_xvfb_display`, run `grep -rn "get_chrome_exe_path\|start_xvfb_display" src tests bench`; delete only if nothing outside `utils.py` uses them, otherwise keep a thin compatibility function. In `requirements.txt`: add `camoucat[geoip]==0.5.12`, remove `xvfbwrapper`; keep `nodriver`.

- [ ] **Step 4: Run to verify it passes**

`... -m unittest tests.test_launch_args tests.test_proxy_credentials -v` - Expected: all tests OK.

- [ ] **Step 5: Commit**

```
git add src/utils.py requirements.txt tests/test_launch_args.py tests/test_proxy_credentials.py
git commit -m "Launch camoucat from utils with playwright options"
```

---

### Task 6: Sessions and warm pool compatibility

**Files:**
- Modify: `tests/test_warm_browser.py`, `tests/test_session_lifetime.py`, `tests/test_lifecycle.py` (fakes only)
- Modify: `src/engine.py` only if a fake reveals a missing mapping

**Interfaces:**
- Consumes: `EngineBrowser`/`EngineTab`, `utils.get_browser`/`close_browser`.
- Produces: unchanged `sessions.SessionsStorage` and `warm_browser.Standby` behavior on the new engine surface (`browser.stopped`, `browser.create_context(url=...)`, `tab.evaluate('1')`, `tab.send(page.bring_to_front())`, `utils.close_browser`).

- [ ] **Step 1: Run the affected suites against the current code to see the real failures**

`$env:PYTHONPATH = 'src'; C:\Users\oofly\Bypassarr\.venv\Scripts\python.exe -m unittest tests.test_warm_browser tests.test_session_lifetime tests.test_lifecycle -v`
Expected: failures/errors only where fakes emulate nodriver internals (`nodriver.Browser`, CDP tab objects).

- [ ] **Step 2: Adapt the fakes** - replace nodriver browser/tab mocks with `EngineBrowser`-shaped fakes (`stopped` property, `create_context` AsyncMock, `cookies.get_all`); keep every behavioral assertion (pool refill, discard on failed take, recycle, idle reap, memory ceiling with a fake pid) unchanged.

- [ ] **Step 3: Run to verify they pass**

Same command. Expected: OK. If a failure points at a real adapter gap (e.g. `send(bring_to_front)`), fix `src/engine.py` and add a regression test to `tests/test_engine.py`.

- [ ] **Step 4: Run the whole suite**

`$env:PYTHONPATH = 'src'; C:\Users\oofly\Bypassarr\.venv\Scripts\python.exe -m unittest discover -s tests -t .`
Expected: no new failures versus the recorded baseline of the untouched `main` checkout (run the same command there first and note the baseline).

- [ ] **Step 5: Commit**

```
git add tests/test_warm_browser.py tests/test_session_lifetime.py tests/test_lifecycle.py src/engine.py
git commit -m "Run sessions and warm pool on the engine fakes"
```

---

### Task 7: End-to-end smoke on the real browser

**Files:**
- Create: `tests/test_engine_smoke.py`

**Interfaces:**
- Consumes: everything above.
- Produces: a browser-gated `/v1` test: `RUN_BROWSER_TESTS=1` runs it, otherwise skipped.

- [ ] **Step 1: Write the failing/gated test**

```python
import os
import unittest

from webtest import TestApp

import flaresolverr
from dtos import STATUS_OK

BROWSER_TESTS = os.environ.get('RUN_BROWSER_TESTS') == '1'


@unittest.skipUnless(BROWSER_TESTS, 'set RUN_BROWSER_TESTS=1 to run browser smoke tests')
class EngineSmokeTests(unittest.TestCase):
    def test_v1_get_public_page(self):
        app = TestApp(flaresolverr.app)
        res = app.post_json('/v1', {'cmd': 'request.get', 'url': 'https://example.com/'})
        self.assertEqual(res.status_code, 200)
        body = res.json
        self.assertEqual(body['status'], STATUS_OK)
        self.assertIn('Example Domain', body['solution']['response'])
        self.assertGreater(len(body['solution']['userAgent']), 0)
```

- [ ] **Step 2: Run it with the browser enabled**

`$env:RUN_BROWSER_TESTS = '1'; $env:PYTHONPATH = 'src'; C:\Users\oofly\Bypassarr\.venv\Scripts\python.exe -m unittest tests.test_engine_smoke -v`
Expected: PASS (launch is multi-second; allow a generous timeout). First run FAILS until the engine and utils wiring are complete.

- [ ] **Step 3: Fix whatever the real browser exposes** (launch options, context creation, handler mapping) in `src/engine.py`/`src/utils.py`, keeping unit tests green.

- [ ] **Step 4: Re-run both**

`... -m unittest tests.test_engine_smoke -v` and the full non-browser suite. Expected: smoke PASS, suite unchanged.

- [ ] **Step 5: Commit**

```
git add tests/test_engine_smoke.py src/engine.py src/utils.py
git commit -m "Smoke the service end to end on camoucat"
```
