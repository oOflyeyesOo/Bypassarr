"""Minimal CDP event/command shim replacing nodriver.cdp.

All command helpers are single-yield generators yielding
``{'method': '<Domain>.<cmd>', 'params': {...}}`` so callers that advance the
generator (``EngineTab.send`` and offline test fakes) keep one contract.
"""
from dataclasses import dataclass
from enum import Enum
from types import SimpleNamespace
from typing import Optional


@dataclass
class CookieParam:
    name: str
    value: str
    url: Optional[str] = None
    domain: Optional[str] = None
    path: Optional[str] = None


def _cmd(method, **params):
    return (yield {'method': method, 'params': params})


def _node(raw):
    return SimpleNamespace(
        node_name=raw['nodeName'],
        node_id=raw['nodeId'],
        attributes=raw.get('attributes'),
        children=[_node(c) for c in raw.get('children') or ()],
        shadow_roots=[_node(s) for s in raw.get('shadowRoots') or ()],
    )


class dom:
    @staticmethod
    def get_document(depth=-1, pierce=True):
        res = yield {'method': 'DOM.getDocument', 'params': {'depth': depth, 'pierce': pierce}}
        return _node(res['root'])

    @staticmethod
    def get_box_model(node_id=None):
        res = yield {'method': 'DOM.getBoxModel', 'params': {'nodeId': node_id}}
        return SimpleNamespace(content=res['model']['content'])


class fetch:
    class RequestPaused:
        pass

    @staticmethod
    def enable():
        return _cmd('Fetch.enable')

    @staticmethod
    def continue_request(request_id):
        return _cmd('Fetch.continueRequest', requestId=request_id)

    @staticmethod
    def fail_request(request_id, error_reason):
        return _cmd('Fetch.failRequest', requestId=request_id, errorReason=error_reason)


class input_:
    class MouseButton(str, Enum):
        NONE = 'none'
        LEFT = 'left'
        RIGHT = 'right'
        MIDDLE = 'middle'

    @staticmethod
    def dispatch_mouse_event(type_, x, y, button=None, click_count=None):
        return _cmd('Input.dispatchMouseEvent', type_=type_, x=x, y=y, button=button, clickCount=click_count)

    @staticmethod
    def dispatch_key_event(type_, key=None, code=None, windows_virtual_key_code=None, native_virtual_key_code=None):
        return _cmd('Input.dispatchKeyEvent', type_=type_, key=key, code=code,
                    windowsVirtualKeyCode=windows_virtual_key_code, nativeVirtualKeyCode=native_virtual_key_code)


class network:
    class ResponseReceived:
        pass

    class WebSocketCreated:
        pass

    class ResourceType(str, Enum):
        DOCUMENT = 'Document'
        OTHER = 'Other'

    class ErrorReason(str, Enum):
        BLOCKED_BY_CLIENT = 'BlockedByClient'

    CookieParam = CookieParam

    @staticmethod
    def enable():
        return _cmd('Network.enable')

    @staticmethod
    def set_bypass_service_worker(bypass):
        return _cmd('Network.setBypassServiceWorker', bypass=bypass)

    @staticmethod
    def set_blocked_ur_ls(urls=None):
        return _cmd('Network.setBlockedURLs', urls=list(urls or ()))

    @staticmethod
    def set_cookies(cookies):
        return _cmd('Network.setCookies', cookies=list(cookies))


class page:
    class FrameNavigated:
        pass

    class DomContentEventFired:
        pass

    @staticmethod
    def enable():
        return _cmd('Page.enable')

    @staticmethod
    def navigate(url):
        return _cmd('Page.navigate', url=url)

    @staticmethod
    def bring_to_front():
        return _cmd('Page.bringToFront')

    @staticmethod
    def capture_screenshot():
        return _cmd('Page.captureScreenshot')

    @staticmethod
    def get_frame_tree():
        return _cmd('Page.getFrameTree')

    @staticmethod
    def reload():
        return _cmd('Page.reload')


class storage:
    @staticmethod
    def set_cookies(cookies):
        return _cmd('Storage.setCookies', cookies=list(cookies))
