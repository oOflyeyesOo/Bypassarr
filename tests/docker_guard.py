"""Exercise Chrome interception with only two exact fixture URLs allowed."""
import asyncio
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

import flaresolverr_service as svc
import utils


async def verify_startup_cancellation():
    started = asyncio.Event()
    original = utils.nodriver.Browser.start
    partial = []

    async def stall(browser):
        await original(browser)
        partial.append(browser)
        started.set()
        await asyncio.Event().wait()

    with patch.object(utils.nodriver.Browser, 'start', stall):
        launch = asyncio.create_task(utils.get_browser())
        try:
            await started.wait()
        finally:
            launch.cancel()
            try:
                await launch
            except asyncio.CancelledError:
                pass
    browser, = partial
    assert browser.stopped
    assert browser not in utils.nodriver.util.get_registered_instances()
    assert not Path(browser.config.user_data_dir).exists()
    print('Verified cancellation cleans up a partially started Chrome process')


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        received.append(self.path)
        if self.path == '/redirect':
            self.send_response(302)
            self.send_header('Location', '/private')
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(b'<html><body>allowed<img src="/private"></body></html>')


async def verify(base):
    await verify_startup_cancellation()
    validate = svc._validate_request_url
    checked = []

    def policy(url):
        checked.append(url)
        if url not in (base + '/page', base + '/redirect'):
            validate(url)

    browser, tab = await utils.get_browser()
    profile = Path(browser.config.user_data_dir)
    socket_link = profile / 'SingletonSocket'
    socket_dir = socket_link.readlink().parent if socket_link.is_symlink() else None
    try:
        with patch.object(svc, 'ALLOW_PRIVATE_URLS', False), \
             patch.object(svc, '_try_validate_cached_url', return_value=None), \
             patch.object(svc, '_validate_request_url', policy):
            await svc._guard_browser_requests(tab)
            await svc._navigate(tab, base + '/page')
            await asyncio.sleep(.3)
            assert 'allowed' in await tab.get_content()
            assert base + '/private' in checked and '/private' not in received
            await svc._guard_browser_requests(tab)
            try:
                await svc._navigate(tab, base + '/redirect')
            except Exception as exc:
                assert '[invalid_url]' in str(exc), str(exc)
            else:
                raise AssertionError('Redirect was not rejected')
            await asyncio.sleep(.3)
            assert '/redirect' in received and '/private' not in received
            assert tab._blocked_document
            assert len(tab.handlers[svc.cdp_fetch.RequestPaused]) == 1
    finally:
        await utils.close_browser(browser)
    assert browser not in utils.nodriver.util.get_registered_instances()
    assert not profile.exists()
    if socket_dir is not None:
        assert not socket_dir.exists(), 'Chrome singleton socket directory leaked'
    print('Verified subresource and redirect blocking, handler reuse and browser cleanup')


received = []
with ThreadingHTTPServer(('127.0.0.1', 0), Page) as server:
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        asyncio.run(asyncio.wait_for(verify(f'http://127.0.0.1:{server.server_port}'), 25))
    finally:
        server.shutdown()
