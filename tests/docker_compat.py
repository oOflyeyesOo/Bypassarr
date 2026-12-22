"""HTTP boundary, isolation and crash recovery checks for a disposable Linux server."""
import json
import os
import signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def post(data, status=200):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    req = Request('http://127.0.0.1:8191/v1', body, {'Content-Type': 'application/json'})
    try:
        resp = urlopen(req, timeout=35)
    except HTTPError as exc:
        resp = exc
    with resp:
        assert resp.status == status, (status, resp.status)
        if status == 413:
            return
        reply = json.load(resp)
        if status == 200:
            assert reply['status'] == 'ok' and reply['version']
            assert reply['startTimestamp'] <= reply['endTimestamp']
        return reply


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        if self.path == '/set':
            self.send_header('Set-Cookie', 'private=fixture; Path=/')
        self.end_headers()
        marker = 'present' if 'private=fixture' in self.headers.get('Cookie', '') else 'absent'
        self.wfile.write(f'<html><body>cookie:{marker}</body></html>'.encode())


def browsers():
    result = set()
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = path.read_bytes().split(b'\0')
            name = (path.parent / 'comm').read_text().strip()
        except (ProcessLookupError, FileNotFoundError):
            continue
        if (name in ('chrome', 'chromium')
                and any(arg.startswith(b'--user-data-dir=') for arg in args)
                and not any(arg.startswith(b'--type=') for arg in args)):
            result.add(int(path.parent.name))
    return result


if __name__ == '__main__':
    assert Path('/.dockerenv').exists() and os.getuid() != 0
    body = b'{"cmd":"sessions.list"}'.ljust(102400)
    assert post(body)['sessions'] == []
    post(body + b' ', 413)
    post(b'{', 400)
    for invalid in ({'session': True}, {'cookies': [{}]}, {'maxTimeout': 'bad'},
                    {'proxy': {'url': 'file:///invalid'}}):
        assert post(dict(cmd='request.get', url='http://127.0.0.1/', **invalid),
                    500)['status'] == 'error'
    print('Verified request boundaries and malformed parameters')

    with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        for command, extra in [('request.get', {}), ('request.post', {'postData': 'a=b'})]:
            failure = post(dict(cmd=command, url=base, maxTimeout=2000, **extra), 500)
            assert 'More than 4 seconds must remain' in failure['message']
            assert 'earlier solve' not in failure['message']
        baseline = browsers()
        sid = post(dict(cmd='sessions.create'))['session']
        try:
            def page(path, **extra):
                solution = post(dict(cmd='request.get', url=base + path, proxy={},
                                     maxTimeout='20000', **extra))['solution']
                assert solution['status'] == 200 and solution['userAgent']
                assert isinstance(solution['cookies'], list)
                return solution['response']

            page('/set', session=sid)
            assert 'cookie:present' in page('/same', session=sid)
            assert 'cookie:absent' in page('/separate')
            # Leave enough budget for admission so the timeout occurs inside
            # the requested page wait, after the session is locked.
            timed_out = post(dict(cmd='request.get', url=base + '/wait',
                                  session=sid, waitInSeconds=10, maxTimeout=5500), 500)
            assert 'timeout' in timed_out['message'].lower()
            assert 'cookie:present' in page('/after-timeout', session=sid)
            print('Verified timeout and session recovery')
            owned = browsers() - baseline
            assert len(owned) == 1, len(owned)
            os.kill(owned.pop(), signal.SIGKILL)
            assert 'cookie:absent' in page('/recovered', session=sid)
            print('Verified cookie isolation and recovery after browser exit')
        finally:
            post(dict(cmd='sessions.destroy', session=sid))
            server.shutdown()
    assert post(body)['sessions'] == []
