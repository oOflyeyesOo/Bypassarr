"""Run via docker exec -i in a dedicated server with ALLOW_PRIVATE_URLS=true."""
import json
import os
import re
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_hex
from threading import Thread
from time import monotonic, sleep
from urllib.request import ProxyHandler, Request, build_opener


API = 'http://127.0.0.1:8191'
client = build_opener(ProxyHandler({}))


def call(cmd, **fields):
    data = json.dumps(dict(cmd=cmd, maxTimeout=20000, **fields)).encode()
    headers = {'Content-Type': 'application/json'}
    token = os.getenv('BYPASSARR_API_TOKEN', '').strip()
    if token:
        headers['Authorization'] = 'Bearer ' + token
    with client.open(Request(API + '/v1', data, headers), timeout=30) as response:
        reply = json.load(response)
    assert reply['status'] == 'ok', cmd
    return reply


def wait_for_slot():
    expected = int(os.getenv('WARM_POOL_SIZE', '1'))
    deadline = monotonic() + 15
    while monotonic() < deadline:
        with client.open(API + '/ready', timeout=3) as response:
            pool = json.load(response)['warm_pool']
        assert pool['enabled'] and pool.get('target', pool.get('size')) == expected, pool
        if pool['ready'] == expected:
            return
        sleep(0.05)
    raise RuntimeError('Warm slot never became ready')


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if not re.fullmatch(r'/[a-f0-9]{16}', self.path):
            self.send_error(404)
            return
        marker = self.path[1:]
        cookie = SimpleCookie(self.headers.get('Cookie', '')).get('isolation')
        self.server.received[marker] = cookie.value if cookie else '-'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b"""<!doctype html><body><main>pending</main><script>
        function readState() {
            const cookie = document.cookie.split('; ').find(x => x.startsWith('isolation='));
            return [cookie ? cookie.split('=')[1] : '-',
                    localStorage.getItem('isolation') || '-',
                    sessionStorage.getItem('isolation') || '-'].join('|');
        }
        const before = readState();
        const value = location.pathname.slice(1);
        document.cookie = 'isolation=' + value + '; Path=/';
        localStorage.setItem('isolation', value);
        sessionStorage.setItem('isolation', value);
        document.querySelector('main').textContent = before + ':' + readState();
        </script></body>""")


def verify(server, previous='-', **fields):
    wait_for_slot()
    marker = token_hex(8)
    url = f'http://127.0.0.1:{server.server_port}/{marker}'
    page = call('request.get', url=url, **fields)['solution']
    assert page['status'] == 200 and page['url'] == url
    assert [c['value'] for c in page['cookies'] if c['name'] == 'isolation'] == [marker], 'Wrong API cookie'
    assert server.received.pop(marker) == previous, 'Unexpected incoming HTTP cookie'
    expected = '|'.join([previous] * 3) + ':' + '|'.join([marker] * 3)
    assert f'<main>{expected}</main>' in page['response'], 'Unexpected browser storage state'
    return marker


if __name__ == '__main__':
    with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as server:
        server.received = {}
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            wait_for_slot()
            sid = call('sessions.create')['session']
            try:
                prior = verify(server, session=sid)
                checks = 12 * int(os.getenv('WARM_POOL_SIZE', '1'))
                for _ in range(checks):
                    verify(server)
                verify(server, previous=prior, session=sid)
            finally:
                call('sessions.destroy', session=sid)
            verify(server)
            wait_for_slot()
            print(f'Verified {checks + 1} isolated anonymous requests and named session persistence '
                  'for HTTP cookies, document.cookie, localStorage and sessionStorage')
        finally:
            server.shutdown()
