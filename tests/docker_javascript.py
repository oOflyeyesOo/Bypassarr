"""Plain JavaScript rendering contract. Run with Docker networking disabled."""
import argparse
import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/favicon.ico':
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        script = {
            '/ready': "document.addEventListener('DOMContentLoaded', render)",
            '/delayed': "setTimeout(render, 250)",
            '/redirect': "setTimeout(() => location.replace('/ready'), 250)",
        }[self.path]
        self.wfile.write(f"""<!doctype html><body><main>pending</main><script>
          function render() {{
            document.querySelector('main').textContent = 'rendered-' + (6 * 7);
          }}
          {script}
        </script></body>""".encode())


def process_memory():
    """Group anonymous RSS by process name. These are not additive cgroup totals."""
    groups = {}
    for status in Path('/proc').glob('[0-9]*/status'):
        try:
            fields = dict(line.split(':', 1) for line in status.read_text().splitlines() if ':' in line)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # A child can exit while /proc is being read.
        if 'RssAnon' not in fields:
            continue
        group = groups.setdefault(fields['Name'].strip(), dict(count=0, anon_kib=0))
        group['count'] += 1
        group['anon_kib'] += int(fields['RssAnon'].split()[0])
        if fields['Name'].strip() == 'camoucat-bin':
            group.update(pid=int(fields['Pid']), threads=int(fields['Threads']),
                         data_kib=int(fields['VmData'].split()[0]))
            try:
                group['fds'] = sum(1 for _ in (status.parent / 'fd').iterdir())
                # Collect sizes only. Never store mapped paths or addresses.
                buckets = {}
                with (status.parent / 'smaps').open() as regions:
                    for line in regions:
                        parts = line.split()
                        if not parts:
                            continue
                        if '-' in parts[0] and not parts[0].endswith(':'):
                            kind = 'unnamed' if len(parts) == 5 else 'named'
                        elif parts[0] == 'Anonymous:':
                            buckets[kind] = buckets.get(kind, 0) + int(parts[1])
                group['anonymous_kib'] = buckets
            except OSError:
                pass  # Some kernels restrict smaps even for the same user.
    return groups


def memory_sample(request):
    root = Path('/sys/fs/cgroup')
    stat = dict(line.split() for line in (root / 'memory.stat').read_text().splitlines())
    values = {k: int(stat[k]) for k in ('anon', 'file', 'kernel')}
    for key in ('current', 'peak'):
        values[key] = int((root / ('memory.' + key)).read_text())
    detail = {'processes': process_memory()} if request % 70 == 0 else {}
    print('MEMORY', json.dumps(dict(request=request, **detail, **{
        k + '_mib': round(v / 1048576, 1) for k, v in values.items()
    })), flush=True)


def api(payload):
    req = Request('http://127.0.0.1:8191/v1', json.dumps(payload).encode(),
                  {'Content-Type': 'application/json'})
    with urlopen(req, timeout=20) as response:
        return json.load(response)


def check(base, path, wait, session=None):
    payload = dict(cmd='request.get', url=base + path, maxTimeout=15000, waitInSeconds=wait)
    if session:
        payload['session'] = session
    start = monotonic()
    result = api(payload)
    page = result.get('solution') or {}
    target = '/ready' if path == '/redirect' else path
    rendered = 'rendered-42' in (page.get('response') or '')
    final_url = page.get('url') == base + target
    print(path, round((monotonic() - start) * 1000), 'ms',
          'rendered', rendered, 'final_url', final_url, 'status', page.get('status'), flush=True)
    return result.get('status') == 'ok' and page.get('status') == 200 and rendered and final_url


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--memory-every', type=int, default=0)
    parser.add_argument('--ready-burst', type=int, default=0,
                        help='Run this many consecutive ready pages instead of the mixed workload')
    parser.add_argument('--reuse', action='store_true', help='Create one session for all three pages')
    args = parser.parse_args()
    for attempt in range(40):
        try:
            with urlopen('http://127.0.0.1:8191/', timeout=2):
                break
        except OSError:
            if attempt == 39:
                raise
            sleep(1)
    with ThreadingHTTPServer(('127.0.0.1', 0), Page) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        session = None
        try:
            if args.reuse:
                session = api(dict(cmd='sessions.create'))['session']
                if not session:
                    raise RuntimeError('Missing session identifier')
            base = f'http://127.0.0.1:{server.server_port}'
            failures = 0
            if args.ready_burst < 0:
                parser.error('--ready-burst must be nonnegative')
            cases = (('/ready', 0), ('/delayed', 1), ('/redirect', 1))
            if args.ready_burst:
                cases = (('/ready', 0),) * args.ready_burst
            if args.memory_every:
                memory_sample(0)
            for index, (path, wait) in enumerate(cases, 1):
                try:
                    if not check(base, path, wait, session):
                        failures += 1
                except HTTPError as exc:
                    with exc:
                        body = exc.read(4096)
                        try:
                            message = json.loads(body).get('message')
                        except (ValueError, AttributeError):
                            message = None
                        print(path, 'HTTP', exc.code, str(message or exc.reason)[:150])
                    failures += 1
                except (OSError, ValueError) as exc:
                    print(path, type(exc).__name__)
                    failures += 1
                if args.memory_every and (index % args.memory_every == 0 or index == len(cases)):
                    memory_sample(index)
            if failures:
                raise SystemExit(f'{failures} JavaScript checks failed')
        finally:
            server.shutdown()
            if session and api(dict(cmd='sessions.destroy', session=session))['status'] != 'ok':
                raise RuntimeError('Session cleanup failed')
