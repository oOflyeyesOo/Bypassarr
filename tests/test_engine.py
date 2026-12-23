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
