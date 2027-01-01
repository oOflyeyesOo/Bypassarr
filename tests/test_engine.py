import base64
import unittest
from types import SimpleNamespace
from unittest import mock

import engine as engine_module
from cdp_shim import fetch as cdp_fetch
from cdp_shim import input_ as cdp_input
from cdp_shim import network as cdp_network
from cdp_shim import page as cdp_page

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

    async def new_page(self):
        page = FakePage()
        page.context = self
        return page

    async def close(self):
        self.closed = True


class FakeMouse:
    def __init__(self):
        self.calls = []

    async def move(self, x, y):
        self.calls.append(('move', x, y))

    async def down(self, button='left'):
        self.calls.append(('down', button))

    async def up(self, button='left'):
        self.calls.append(('up', button))


class FakeKeyboard:
    def __init__(self):
        self.calls = []

    async def down(self, key):
        self.calls.append(('down', key))

    async def up(self, key):
        self.calls.append(('up', key))


class FakeLocator:
    def __init__(self, page):
        self._page = page
        self.first = self

    async def click(self):
        self._page.calls.append(('click',))


class FakePage:
    def __init__(self):
        self.context = FakeContext()
        self.main_frame = object()
        self.calls = []
        self.events = []
        self.listeners = {}
        self.route_handlers = []
        self.ws_route_handlers = []
        self.screenshot_bytes = b'shot'
        self.mouse = FakeMouse()
        self.keyboard = FakeKeyboard()
        self.frames = []

    def on(self, event, callback):
        self.events.append(('on', event, callback))
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.events.append(('remove', event, callback))
        self.listeners[event].remove(callback)

    async def route(self, pattern, handler):
        self.route_handlers.append(handler)

    async def route_web_socket(self, pattern, handler):
        self.ws_route_handlers.append(handler)

    async def goto(self, url, wait_until=None):
        self.calls.append(('goto', url, wait_until))

    async def evaluate(self, expression):
        self.calls.append(('evaluate', expression))
        return 'eval-result'

    async def query_selector(self, selector):
        self.calls.append(('query_selector', selector))
        return 'element'

    def get_by_text(self, text, exact=False):
        self.calls.append(('get_by_text', text))
        return FakeLocator(self)

    async def content(self):
        return '<html>content</html>'

    async def screenshot(self):
        return self.screenshot_bytes

    async def bring_to_front(self):
        self.calls.append(('bring_to_front',))

    async def close(self):
        self.calls.append(('close',))


class FakeElement:
    def __init__(self, box):
        self.box = box

    async def bounding_box(self):
        return self.box


class FakeCheckbox:
    def __init__(self, box=None, disabled=False, aria_checked=None, present=True):
        self.box = box
        self.disabled = disabled
        self.aria_checked = aria_checked
        self.present = present
        self.first = self

    async def count(self):
        return 1 if self.present else 0

    async def is_disabled(self):
        return self.disabled

    async def get_attribute(self, name):
        return self.aria_checked if name == 'aria-checked' else None

    async def bounding_box(self):
        return self.box


class FakeFrame:
    def __init__(self, url='', parent_frame=None, element=None, checkbox=None):
        self.url = url
        self.parent_frame = parent_frame
        self.element = element
        self.checkbox = checkbox
        self.locator_selectors = []

    async def frame_element(self):
        return self.element

    def locator(self, selector):
        self.locator_selectors.append(selector)
        return self.checkbox or FakeCheckbox(present=False)


class FakeResponse:
    def __init__(self, url, status=200, resource_type='document', frame=None):
        self.url = url
        self.status = status
        self.request = SimpleNamespace(resource_type=resource_type)
        self.frame = frame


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


class EngineTabHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_navigated_reports_main_frame(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        events = []
        tab.add_handler(cdp_page.FrameNavigated, events.append)
        page.listeners['framenavigated'][0](FakeFrame(url='https://site.test/'))
        self.assertIsNone(events[-1].frame.parent_id)
        self.assertEqual(events[-1].frame.url, 'https://site.test/')

    async def test_frame_navigated_reports_child_frame(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        events = []
        tab.add_handler(cdp_page.FrameNavigated, events.append)
        page.listeners['framenavigated'][0](
            FakeFrame(url='https://cdn.test/x.js', parent_frame=object()))
        self.assertEqual(events[-1].frame.parent_id, 'sub')

    async def test_dom_content_event_fires_callback(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        events = []
        tab.add_handler(cdp_page.DomContentEventFired, events.append)
        page.listeners['domcontentloaded'][0]()
        self.assertEqual(len(events), 1)

    async def test_response_received_maps_main_document(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        events = []
        tab.add_handler(cdp_network.ResponseReceived, events.append)
        page.listeners['response'][0](
            FakeResponse('https://site.test/', frame=page.main_frame))
        event = events[-1]
        self.assertEqual(event.frame_id, 'main')
        self.assertIs(event.type_, cdp_network.ResourceType.DOCUMENT)
        self.assertEqual(event.response.url, 'https://site.test/')
        self.assertEqual(event.response.status, 200)

    async def test_response_received_maps_subresource(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)
        events = []
        tab.add_handler(cdp_network.ResponseReceived, events.append)
        page.listeners['response'][0](
            FakeResponse('https://cdn.test/x.png', resource_type='image', frame=object()))
        event = events[-1]
        self.assertEqual(event.frame_id, 'sub')
        self.assertIs(event.type_, cdp_network.ResourceType.OTHER)

    async def test_request_paused_stores_and_clears_guard(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)

        def guard(event):
            pass

        tab.add_handler(cdp_fetch.RequestPaused, guard)
        self.assertIs(tab._request_guard, guard)
        tab.remove_handler(cdp_fetch.RequestPaused, guard)
        self.assertIsNone(tab._request_guard)

    async def test_remove_handler_removes_listener(self):
        page = FakePage()
        tab = EngineTab(SimpleNamespace(contexts=[]), page)

        def callback(event):
            pass

        tab.add_handler(cdp_page.FrameNavigated, callback)
        tab.remove_handler(cdp_page.FrameNavigated, callback)
        self.assertEqual(page.listeners['framenavigated'], [])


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
        self.assertFalse(cookies[0].http_only)
        self.assertIsNone(cookies[0].same_site)

    async def test_cookie_jar_preserves_fields_the_service_serializes(self):
        browser = engine_module.EngineBrowser()
        await browser.start()
        live = await browser.create_context()
        live.context.cookies_value = [{
            'name': 'cf_clearance', 'value': 'v', 'domain': '.site.test', 'path': '/',
            'expires': 9, 'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}]
        cookie = (await browser.cookies.get_all())[0]
        self.assertTrue(cookie.http_only)
        self.assertTrue(cookie.secure)
        self.assertEqual(cookie.same_site.value, 'Lax')


class EngineTabTurnstileTests(unittest.IsolatedAsyncioTestCase):
    def make_tab(self):
        return EngineTab(SimpleNamespace(contexts=[]), FakePage())

    async def test_turnstile_iframe_rect_reads_frame_element_box(self):
        tab = self.make_tab()
        tab._page.frames = [
            FakeFrame('https://example.test/'),
            FakeFrame('https://challenges.cloudflare.com/turnstile',
                      element=FakeElement({'x': 10, 'y': 20, 'width': 100, 'height': 40}))]
        self.assertEqual(await tab.turnstile_iframe_rect(), (10, 20, 100, 40))

    async def test_turnstile_iframe_rect_none_without_matching_frame(self):
        tab = self.make_tab()
        tab._page.frames = [FakeFrame('https://example.test/')]
        self.assertIsNone(await tab.turnstile_iframe_rect())

    async def test_turnstile_checkbox_center_reads_checkbox_box(self):
        tab = self.make_tab()
        frame = FakeFrame('https://challenges.cloudflare.com/turnstile',
                          checkbox=FakeCheckbox(
                              {'x': 12, 'y': 20, 'width': 24, 'height': 20}))
        tab._page.frames = [FakeFrame('https://example.test/'), frame]
        self.assertEqual(await tab.turnstile_checkbox_center(), (24.0, 30.0))
        self.assertEqual(frame.locator_selectors, ['input[type=checkbox]'])

    async def test_turnstile_checkbox_center_skips_disabled_or_checked(self):
        tab = self.make_tab()
        for checkbox in (FakeCheckbox(disabled=True),
                         FakeCheckbox(aria_checked='true'),
                         FakeCheckbox(present=False)):
            frame = FakeFrame('https://challenges.cloudflare.com/turnstile',
                              checkbox=checkbox)
            tab._page.frames = [frame]
            self.assertIsNone(await tab.turnstile_checkbox_center())


class FakeRoute:
    def __init__(self, url):
        self.request = SimpleNamespace(url=url, resource_type='document', frame=None)
        self.actions = []

    async def abort(self):
        self.actions.append('abort')

    async def continue_(self):
        self.actions.append('continue')

    async def fallback(self):
        self.actions.append('fallback')


class FakeWsRoute:
    def __init__(self, url):
        self.url = url
        self.actions = []

    async def close(self):
        self.actions.append('close')

    def connect_to_server(self):
        self.actions.append('connect')
        return self


class EngineTabSendTests(unittest.IsolatedAsyncioTestCase):
    def make_tab(self):
        return EngineTab(SimpleNamespace(contexts=[]), FakePage())

    async def test_send_navigate_returns_loader_tuple(self):
        tab = self.make_tab()
        result = await tab.send(cdp_page.navigate('https://site.test/'))
        self.assertEqual(result, ('main', 'loader', None))
        self.assertIn(('goto', 'https://site.test/', 'commit'), tab._page.calls)

    async def test_send_bring_to_front(self):
        tab = self.make_tab()
        self.assertIsNone(await tab.send(cdp_page.bring_to_front()))
        self.assertIn(('bring_to_front',), tab._page.calls)

    async def test_send_capture_screenshot_returns_base64(self):
        tab = self.make_tab()
        tab._page.screenshot_bytes = b'shot'
        result = await tab.send(cdp_page.capture_screenshot())
        self.assertEqual(result, base64.b64encode(b'shot').decode())

    async def test_send_get_frame_tree(self):
        tab = self.make_tab()
        result = await tab.send(cdp_page.get_frame_tree())
        self.assertEqual(result.frame.id_, 'main')

    async def test_send_blocked_urls_aborts_only_matching(self):
        tab = self.make_tab()
        await tab.send(cdp_network.set_blocked_ur_ls(['*.png']))
        handler = tab._page.route_handlers[0]
        blocked = FakeRoute('https://cdn.test/a.png')
        allowed = FakeRoute('https://cdn.test/a.js')
        await handler(blocked)
        await handler(allowed)
        self.assertEqual(blocked.actions, ['abort'])
        self.assertEqual(allowed.actions, ['continue'])

    async def test_send_set_cookies_adds_to_context(self):
        tab = self.make_tab()
        await tab.send(cdp_network.set_cookies([
            cdp_network.CookieParam(name='cf_clearance', value='x',
                                    url='https://site.test/', path='/')]))
        self.assertEqual(tab._page.context.added_cookies, [
            {'name': 'cf_clearance', 'value': 'x',
             'url': 'https://site.test/'}])

    async def test_send_fetch_routes_continue_or_fail(self):
        tab = self.make_tab()
        handled = []

        async def guard(event):
            handled.append(event)
            if len(handled) == 1:
                await tab.send(cdp_fetch.continue_request(event.request_id))
            else:
                await tab.send(cdp_fetch.fail_request(
                    event.request_id, cdp_network.ErrorReason.BLOCKED_BY_CLIENT))

        tab.add_handler(cdp_fetch.RequestPaused, guard)
        await tab.send(cdp_fetch.enable())
        handler = tab._page.route_handlers[0]
        first = FakeRoute('https://site.test/')
        second = FakeRoute('https://site.test/bad')
        await handler(first)
        await handler(second)
        self.assertEqual(first.actions, ['continue'])
        self.assertEqual(second.actions, ['abort'])

    async def test_send_fetch_routes_websocket_continue_or_fail(self):
        tab = self.make_tab()
        handled = []

        async def guard(event):
            handled.append(event)
            if len(handled) == 1:
                await tab.send(cdp_fetch.continue_request(event.request_id))
            else:
                await tab.send(cdp_fetch.fail_request(
                    event.request_id, cdp_network.ErrorReason.BLOCKED_BY_CLIENT))

        tab.add_handler(cdp_network.WebSocketCreated, guard)
        await tab.send(cdp_fetch.enable())
        handler = tab._page.ws_route_handlers[0]
        first = FakeWsRoute('wss://site.test/socket')
        second = FakeWsRoute('wss://site.test/bad')
        await handler(first)
        await handler(second)
        self.assertEqual([event.url for event in handled],
                         ['wss://site.test/socket', 'wss://site.test/bad'])
        self.assertEqual(first.actions, ['connect'])
        self.assertEqual(second.actions, ['close'])

    async def test_blocked_urls_never_block_cloudflare_challenge(self):
        tab = self.make_tab()
        await tab.send(cdp_network.set_blocked_ur_ls(['*.css']))
        handler = tab._page.route_handlers[0]
        challenge = FakeRoute('https://challenges.cloudflare.com/cdn-cgi/styles/cf.css')
        media = FakeRoute('https://site.test/styles.css')
        await handler(challenge)
        await handler(media)
        self.assertEqual(challenge.actions, ['continue'])
        self.assertEqual(media.actions, ['abort'])

    async def test_send_fetch_without_guard_continues_route(self):
        tab = self.make_tab()
        await tab.send(cdp_fetch.enable())
        route = FakeRoute('https://site.test/')
        await tab._page.route_handlers[0](route)
        self.assertEqual(route.actions, ['continue'])

    async def test_mouse_events_map(self):
        tab = self.make_tab()
        await tab.send(cdp_input.dispatch_mouse_event(
            'mouseMoved', x=10, y=20, button=cdp_input.MouseButton.NONE))
        await tab.send(cdp_input.dispatch_mouse_event(
            'mousePressed', x=10, y=20, button=cdp_input.MouseButton.LEFT, click_count=1))
        await tab.send(cdp_input.dispatch_mouse_event(
            'mouseReleased', x=10, y=20, button=cdp_input.MouseButton.LEFT, click_count=1))
        self.assertEqual(tab._page.mouse.calls,
                         [('move', 10, 20), ('down', 'left'), ('up', 'left')])

    async def test_key_events_map(self):
        tab = self.make_tab()
        await tab.send(cdp_input.dispatch_key_event('keyDown', key='Tab'))
        await tab.send(cdp_input.dispatch_key_event('keyUp', key='Tab'))
        self.assertEqual(tab._page.keyboard.calls, [('down', 'Tab'), ('up', 'Tab')])

    async def test_unsupported_command_raises(self):
        tab = self.make_tab()
        with self.assertRaises(NotImplementedError):
            await tab.send(cdp_page.reload())

    async def test_find_returns_element_with_click(self):
        tab = self.make_tab()
        element = await tab.find('Verify you are human', best_match=True, timeout=1)
        await element.click()
        self.assertIn(('get_by_text', 'Verify you are human'), tab._page.calls)
        self.assertIn(('click',), tab._page.calls)

    def test_engine_browser_process_pid(self):
        br = engine_module.EngineBrowser()
        self.assertIsNone(br._process_pid)
        proc = SimpleNamespace(pid=4321)
        br._browser = SimpleNamespace(
            _impl_obj=SimpleNamespace(
                _connection=SimpleNamespace(
                    _transport=SimpleNamespace(_proc=proc)
                )
            )
        )
        self.assertEqual(br._process_pid, 4321)
        proc.pid = 0
        self.assertIsNone(br._process_pid)
        br._browser = SimpleNamespace()
        self.assertIsNone(br._process_pid)
