"""Paced loopback-only soak. Run alongside release.py in an isolated Linux container."""
import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from release import Page, ThreadingHTTPServer, call


def sample(start, verified):
    root = Path('/sys/fs/cgroup')
    cpu = dict(line.split() for line in (root / 'cpu.stat').read_text().splitlines())
    memory = dict(line.split() for line in (root / 'memory.stat').read_text().splitlines())
    sockets = sum(1 for _ in Path('/tmp').glob('*/SingletonSocket') if _.is_socket() and not _.is_symlink())
    processes = zombies = fds = 0
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            state = (proc / 'stat').read_text().rsplit(')', 1)[1].split()[0]
            processes += 1
            zombies += state == 'Z'
            fds += len(list((proc / 'fd').iterdir()))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    print(json.dumps(dict(elapsed=round(time.monotonic() - start, 2), verified=verified,
                          mib=round(int((root / 'memory.current').read_text()) / 1048576),
                          anonymous_mib=round(int(memory['anon']) / 1048576, 2),
                          file_mib=round(int(memory['file']) / 1048576, 2),
                          sockets=sockets,
                          peak_mib=round(int((root / 'memory.peak').read_text()) / 1048576),
                          cpu_seconds=round(int(cpu['usage_usec']) / 1e6, 2),
                          processes=processes, zombies=zombies, fds=fds)), flush=True)


def run(batches, seconds):
    servers = [ThreadingHTTPServer(('127.0.0.1', 0), Page) for _ in range(4)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    sessions = []
    start = time.monotonic()
    verified = 0

    def fetch(index):
        path = f'/{time.monotonic_ns()}-{index}'
        url = f'http://127.0.0.1:{servers[index].server_port}{path}'
        page = call('request.get', url=url, session=sessions[index])['solution']
        if page['status'] != 200 or f'fixture:{path}!' not in page['response']:
            raise RuntimeError('Incorrect response')

    def close_sessions():
        while sessions:
            call('sessions.destroy', session=sessions.pop())
        if call('sessions.list')['sessions']:
            raise RuntimeError('Session leak')

    if call('sessions.list')['sessions']:
        raise RuntimeError('Use a dedicated empty instance')
    try:
        sample(start, verified)
        with ThreadPoolExecutor(4) as pool:
            for batch in range(batches):
                if batch % 250 == 0:
                    for _ in servers:
                        sessions.append(call('sessions.create')['session'])
                list(pool.map(fetch, range(4)))
                verified += 4
                if verified % 100 == 0:
                    sample(start, verified)
                if verified % 1000 == 0:
                    close_sessions()
                    sample(start, verified)
                time.sleep(max(0, start + (batch + 1) * seconds / batches - time.monotonic()))
    finally:
        close_sessions()
        for server in servers:
            server.shutdown()
            server.server_close()
        sample(start, verified)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--batches', type=int, default=2500)
    parser.add_argument('--seconds', type=int, default=7200)
    args = parser.parse_args()
    if args.batches < 1 or args.seconds < 0:
        parser.error('Use positive batches and nonnegative seconds')
    run(args.batches, args.seconds)
