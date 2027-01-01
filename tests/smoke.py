"""Run the release checks against a local Docker image without publishing ports."""
import argparse
import contextlib
from pathlib import Path
import subprocess


def docker(*args, data=None, timeout=120):
    return subprocess.run(['docker', *args], input=data, check=True, timeout=timeout,
                          stdout=subprocess.PIPE).stdout.decode().strip()


def ready(cid):
    probe = (
        "import sys, time, urllib.request\n"
        "for _ in range(21):\n"
        "    try:\n"
        "        with urllib.request.urlopen('http://127.0.0.1:8191/health', timeout=2) as r:\n"
        "            if r.status == 200:\n"
        "                print(r.read().decode().strip())\n"
        "                sys.exit(0)\n"
        "    except Exception:\n"
        "        time.sleep(1)\n"
        "sys.exit(1)\n"
    )
    print(docker('exec', cid, 'python', '-c', probe))
    assert docker('exec', cid, 'id', '-u') != '0'


@contextlib.contextmanager
def server(image, *options):
    cid = docker('run', '-d', '--network', 'none', '--shm-size', '1g',
                 '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                 '--cpus', '2', *options, image)
    try:
        ready(cid)
        yield cid
    except Exception:
        print(docker('logs', '--tail', '25', cid))
        raise
    finally:
        docker('stop', '-t', '35', cid)
        docker('rm', cid)


def check(cid, script):
    data = Path(__file__).with_name(script).read_bytes()
    print(script, flush=True)
    print(docker('exec', '-i', cid, 'python', '-', data=data), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('image')
    image = parser.parse_args().image
    with server(image, '-e', 'ALLOW_PRIVATE_URLS=true', '--memory', '1g') as cid:
        for script in ('test_cookie_cache.py', 'test_log_redact.py', 'docker_pages.py',
                       'docker_javascript.py', 'docker_compat.py'):
            check(cid, script)
        assert 'oom_kill 0' in docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.events').splitlines()
        check(cid, 'docker_drain.py')
        assert docker('wait', cid, timeout=35) == '0'
        docker('start', cid)
        ready(cid)
    with server(image, '-e', 'SESSION_IDLE_TTL_SECONDS=2') as cid:
        check(cid, 'docker_idle.py')
        check(cid, 'docker_guard.py')
