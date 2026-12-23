"""Tests for the pierced-DOM Turnstile widget finder.

The widget iframe can live in a closed shadow root, where page JS
(document.querySelector) cannot see it; the DOM domain with pierce=True can.
These tests run offline against a fake tab.
"""

import asyncio
import unittest
from unittest import mock

import flaresolverr_service as svc


def node(node_name, node_id, children=(), shadow_roots=(), attributes=None):
    data = {'nodeId': node_id, 'backendNodeId': node_id, 'nodeType': 1,
            'nodeName': node_name, 'localName': node_name.lower(), 'nodeValue': '',
            'attributes': attributes or []}
    if children:
        data['children'] = list(children)
    if shadow_roots:
        data['shadowRoots'] = list(shadow_roots)
    return data


def widget_tree():
    iframe = node('IFRAME', 7, attributes=[
        'src', 'https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile'])
    host = node('DIV', 2, shadow_roots=[iframe])
    return {'root': node('#document', 1, children=[host])}


BOX = {'content': [10, 20, 110, 20, 110, 60, 10, 60],
       'padding': [10, 20, 110, 20, 110, 60, 10, 60],
       'border': [10, 20, 110, 20, 110, 60, 10, 60],
       'margin': [10, 20, 110, 20, 110, 60, 10, 60],
       'width': 100, 'height': 40}


class FakeTab:
    def __init__(self, doc):
        self.doc = doc
        self.sent = []

    async def evaluate(self, script, **kwargs):
        return None

    async def send(self, cmd):
        # nodriver cdp commands are generators: the first yield carries the
        # full command dict, the parsed result comes back through StopIteration.
        cmd_dict = next(cmd)
        method = cmd_dict['method']
        if method == 'DOM.getDocument':
            self.sent.append('GetDocumentParams')
            result = self.doc  # {'root': ...}
        elif method == 'DOM.getBoxModel':
            self.sent.append('GetBoxModelParams')
            result = {'model': BOX}
        else:
            self.sent.append('Input')
            result = {}
        try:
            cmd.send(result)
        except StopIteration as stop:
            return stop.value
        return result


class WidgetFinderTest(unittest.TestCase):
    def test_finds_iframe_in_closed_shadow_root(self):
        x, y = asyncio.run(svc._turnstile_iframe_box_pierced(FakeTab(widget_tree())))
        self.assertEqual((x, y), (40.0, 40.0))

    def test_returns_none_without_widget(self):
        doc = {'root': node('#document', 1)}
        self.assertIsNone(asyncio.run(svc._turnstile_iframe_box_pierced(FakeTab(doc))))

    def test_click_falls_back_to_pierced_dom(self):
        tab = FakeTab(widget_tree())
        clock = iter([0.0, 0.5])
        with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()), \
                mock.patch.object(svc.time, 'time', new=lambda: next(clock, 100.0)):
            self.assertTrue(asyncio.run(svc._click_turnstile_checkbox_async(tab)))
        self.assertIn('GetBoxModelParams', tab.sent)
        # 6 Bezier mouseMoved steps + mousePressed + mouseReleased
        self.assertEqual(tab.sent.count('Input'), 8)

    def test_uses_frame_element_rect_when_available(self):
        class FrameTab(FakeTab):
            async def turnstile_iframe_rect(self):
                return 10, 20, 100, 40

        self.assertEqual(asyncio.run(svc._turnstile_iframe_box_pierced(FrameTab({}))),
                         (40.0, 40.0))

    def test_falls_back_to_dom_when_frame_rect_raises(self):
        class BrokenTab(FakeTab):
            async def turnstile_iframe_rect(self):
                raise RuntimeError('no frames')

        x, y = asyncio.run(svc._turnstile_iframe_box_pierced(BrokenTab(widget_tree())))
        self.assertEqual((x, y), (40.0, 40.0))

    def test_click_prefers_real_checkbox_center(self):
        class CheckboxTab(FakeTab):
            async def turnstile_checkbox_center(self):
                return 40.0, 40.0

        tab = CheckboxTab({})
        with mock.patch.object(svc.asyncio, 'sleep', new=mock.AsyncMock()):
            self.assertTrue(asyncio.run(svc._click_turnstile_checkbox_async(tab)))
        self.assertNotIn('GetDocumentParams', tab.sent)
        self.assertNotIn('GetBoxModelParams', tab.sent)
        self.assertEqual(tab.sent.count('Input'), 8)


if __name__ == '__main__':
    unittest.main()
