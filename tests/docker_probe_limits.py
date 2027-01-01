"""Exercise both installed HTTP transports on loopback in an offline container."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import sleep

from curl_cffi.requests.exceptions import Timeout

import flaresolverr_service as svc


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            if self.path.startswith('/slow'):
                sleep(0.3)
            if self.path in ('/redirect', '/slow-redirect'):
                self.send_response(302)
                self.send_header('Location', '/slow-end' if self.path == '/slow-redirect' else '/ok')
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'12345' if self.path == '/large' else b'1234')
        except (BrokenPipeError, ConnectionResetError):
            pass  # Client timed out while this fixture was sleeping.


def verify(fetch, base):
    assert fetch(base + '/redirect', {}, 2)[1] == '1234'
    try:
        fetch(base + '/large', {}, 2)
    except ValueError as exc:
        assert 'byte limit' in str(exc)
    else:
        raise AssertionError('Oversized response returned as a complete page')
    try:
        fetch(base + '/slow-redirect', {}, 0.45)
    except (TimeoutError, Timeout):
        pass
    else:
        raise AssertionError('Redirect received a fresh timeout')
    assert fetch(base + '/ok', {}, 2)[1] == '1234'


if __name__ == '__main__':
    svc.ALLOW_PRIVATE_URLS = True
    svc._PROBE_MAX_BODY_BYTES = 4
    with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            for transport in (svc._probe_fetch_urllib, svc._probe_fetch_curl_cffi):
                verify(transport, f'http://127.0.0.1:{server.server_port}')
                print(transport.__name__, 'verified body cap, redirect timeout and reuse')
        finally:
            server.shutdown()
