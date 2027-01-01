"""Run the release checks against a local Docker image without publishing ports."""
import argparse
import contextlib
from pathlib import Path
import subprocess


def docker(*args, data=None, timeout=120):
    return subprocess.run(['docker', *args], input=data, check=True, timeout=timeout,
                          stdout=subprocess.PIPE).stdout.decode().strip()


def ready(cid):
    print(docker('exec', cid, 'curl', '--retry', '20', '--retry-delay', '1',
                 '--retry-connrefused', '-fs', 'http://127.0.0.1:8191/health'))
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
    parser.add_argument('--cpuset', help='Optional logical CPU list for Docker, e.g. 0,1')
    args = parser.parse_args()
    affinity = ['--cpuset-cpus', args.cpuset] if args.cpuset else []
    with server(args.image, *affinity, '-e', 'ALLOW_PRIVATE_URLS=true', '--memory', '1g') as cid:
        for script in ('test_cookie_cache.py', 'test_log_redact.py', 'docker_probe_limits.py',
                       'docker_pages.py',
                       'docker_javascript.py', 'docker_compat.py', 'docker_context_isolation.py'):
            check(cid, script)
        assert 'oom_kill 0' in docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.events').splitlines()
        check(cid, 'docker_drain.py')
        assert docker('wait', cid, timeout=35) == '0'
        docker('start', cid)
        ready(cid)
    with server(args.image, *affinity, '-e', 'SESSION_IDLE_TTL_SECONDS=2') as cid:
        check(cid, 'docker_idle.py')
        check(cid, 'docker_guard.py')
        check(cid, 'docker_context_cleanup.py')
