"""Run inside a disposable, otherwise idle server with SESSION_IDLE_TTL_SECONDS=2."""
import json
import os
from pathlib import Path
import time
from urllib.request import Request, urlopen
from uuid import UUID


def call(cmd):
    request = Request('http://127.0.0.1:8191/v1', json.dumps({'cmd': cmd}).encode(),
                      {'Content-Type': 'application/json'})
    with urlopen(request, timeout=15) as response:
        result = json.load(response)
    assert result['status'] == 'ok'
    return result


def browser_pids():
    pids = set()
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = path.read_bytes().split(b'\0')
        except ProcessLookupError:
            continue
        except FileNotFoundError:
            continue
        if any(arg.startswith(b'--user-data-dir=') for arg in args):
            pids.add(path.parent.name)
    return pids


if __name__ == '__main__':
    assert os.environ.get('SESSION_IDLE_TTL_SECONDS') == '2'
    assert call('sessions.list')['sessions'] == []
    baseline = browser_pids()
    sid = call('sessions.create')['session']
    assert UUID(sid).version == 4
    spawned = browser_pids() - baseline
    assert spawned and call('sessions.list')['sessions'] == [sid]
    for pid in spawned:
        args = Path('/proc', pid, 'cmdline').read_bytes().split(b'\0')
        assert b'--ignore-certificate-errors' not in args
    time.sleep(6)
    assert not (spawned & browser_pids()), 'Idle browser still running without traffic'
    assert call('sessions.list')['sessions'] == []
    print('Verified idle browser exit and session removal without new requests')
