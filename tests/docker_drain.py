"""Run only in the dedicated smoke container. Request shutdown mid-response."""
import json
import os
from pathlib import Path
import signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.request import Request, urlopen


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/drain':
            os.kill(1, signal.SIGTERM)
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(b'<html><body>completed during shutdown</body></html>')


if __name__ == '__main__':
    assert Path('/.dockerenv').exists() and Path('/proc/1/comm').read_text().strip() == 'dumb-init'
    server = ThreadingHTTPServer(('127.0.0.1', 0), Page)
    Thread(target=server.serve_forever, daemon=True).start()
    payload = dict(cmd='request.get', url=f'http://127.0.0.1:{server.server_port}/drain',
                   waitInSeconds=1, maxTimeout=12000, session='drain-test')
    req = Request('http://127.0.0.1:8191/v1', json.dumps(payload).encode(),
                  {'Content-Type': 'application/json'})
    with urlopen(req, timeout=16) as response:
        reply = json.load(response)
    assert reply['status'] == 'ok' and 'completed during shutdown' in reply['solution']['response']
    print('Verified in-flight response completed on SIGTERM', flush=True)
