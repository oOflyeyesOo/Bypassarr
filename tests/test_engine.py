import unittest
from types import SimpleNamespace

from nodriver.cdp import fetch as cdp_fetch
from nodriver.cdp import network as cdp_network
from nodriver.cdp import page as cdp_page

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
        self.events = []
        self.listeners = {}
        self.route_handlers = []
        self.screenshot_bytes = b'shot'

    def on(self, event, callback):
        self.events.append(('on', event, callback))
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.events.append(('remove', event, callback))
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


class FakeFrame:
    def __init__(self, url='', parent_frame=None):
        self.url = url
        self.parent_frame = parent_frame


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
