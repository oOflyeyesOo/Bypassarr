"""Offline CPU and request latency comparison, one fresh service per sample."""
import argparse
import ast
import json
from pathlib import Path
import re
import subprocess
import time

from render_local import docker


# Instrument only the disposable server. Never log browser arguments or DOM data.
PROFILE = """
import lifecycle, runpy, time, importlib.util
if importlib.util.find_spec('engine'):
    from engine import EngineTab as Tab
else:
    from nodriver.core.tab import Tab
def wrap(name, method):
    async def timed(self, *args, **kwargs):
        t = lifecycle._current.get()
        if not t or t.stage != 'page_processing' or getattr(t, 'profiling', False):
            return await method(self, *args, **kwargs)
        t.profiling = True
        start = time.perf_counter()
        try:
            return await method(self, *args, **kwargs)
        finally:
            t.profiling = False
            key = 'within_' + name
            t.elapsed[key] = t.elapsed.get(key, 0) + time.perf_counter() - start
    return timed
for name in ('query_selector', 'evaluate', 'get_content'):
    if hasattr(Tab, name):
        setattr(Tab, name, wrap(name, getattr(Tab, name)))
runpy.run_path('flaresolverr.py', run_name='__main__')
"""


def counters(cid):
    data = docker('exec', cid, 'cat', '/sys/fs/cgroup/cpu.stat')
    return {k: int(v) for k, v in (line.split() for line in data.splitlines())}


def sample(image, count, profile, cpuset=None, pool_size=1, rotate=False, shared_driver=False):
    digest = docker('image', 'inspect', '--format', '{{.Id}}', image)
    command = ['python', '-c', PROFILE] if profile else []
    affinity = ['--cpuset-cpus', cpuset] if cpuset else []
    cid = docker('run', '-d', '--network', 'none', '--cpus', '2', '--memory', '3g',
                 '--shm-size', '1g', '-e', 'ALLOW_PRIVATE_URLS=true', '-e', 'LOG_LEVEL=debug',
                 '-e', f'WARM_POOL_SIZE={pool_size}', '-e', f'WARM_POOL_ROTATE={str(rotate).lower()}',
                 '-e', f'WARM_POOL_SHARE_DRIVER={str(shared_driver).lower()}',
                 *affinity, digest, *command)
    try:
        docker('exec', cid, 'python', '-c', """
import time, urllib.request
for attempt in range(30):
    try:
        with urllib.request.urlopen('http://127.0.0.1:8191/', timeout=2):
            break
    except OSError:
        if attempt == 29:
            raise
        time.sleep(1)
""")
        time.sleep(3 if pool_size == 1 else 8)
        script = (Path(__file__).resolve().parents[1] / 'tests/docker_javascript.py').read_bytes()
        before = counters(cid)
        out = docker('exec', '-i', cid, 'python', '-', '--ready-burst', str(count),
                     data=script, timeout=30 + 20 * count)
        time.sleep(1)  # include final replacement work
        after = counters(cid)
        current = int(docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.current'))
        peak = int(docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.peak'))
        times = [int(ms) for ms in re.findall(r'^/ready (\d+) ms rendered True final_url True status 200',
                                               out, re.MULTILINE)]
        logs = subprocess.run(['docker', 'logs', cid], capture_output=True, check=True)
        stages = [ast.literal_eval(line.split('stages_ms=')[1])
                  for line in (logs.stdout + logs.stderr).decode(errors='replace').splitlines()
                  if 'Browser lifecycle result=ok' in line and 'stages_ms=' in line]
        if len(times) != count or len(stages) != count:
            raise RuntimeError(f'{image}: expected {count}, got {len(times)} pages and {len(stages)} traces')
        print(json.dumps(dict(image=image, digest=digest, profiled=profile, ready_ms=times,
                              pool_size=pool_size, rotate=rotate, shared_driver=shared_driver,
                              after_mib=round(current / 1048576),
                              cpuset=cpuset, throttled_periods=after['nr_throttled'] - before['nr_throttled'],
                              periods=after['nr_periods'] - before['nr_periods'],
                              cpu_seconds=(after['usage_usec'] - before['usage_usec']) / 1e6,
                              peak_mib=round(peak/1048576),
                              stages_ms=stages)), flush=True)
    finally:
        docker('stop', '-t', '35', cid)
        docker('rm', cid)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('images', nargs='+')
    parser.add_argument('--count', type=int, default=30)
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--pool-size', type=int, choices=range(1, 9), default=1)
    parser.add_argument('--rotate', action='store_true')
    parser.add_argument('--shared-driver', action='store_true')
    parser.add_argument('--cpuset', help='Optional Docker CPU list, for example 0,1')
    parser.add_argument('--compare-affinity', action='store_true',
                        help='Run unpinned and pinned pairs in both orders')
    args = parser.parse_args()
    if args.shared_driver and (not args.rotate or args.pool_size < 2):
        parser.error('--shared-driver requires --rotate and at least two slots')
    if args.count < 1:
        parser.error('--count must be positive')
    if args.compare_affinity and not args.cpuset:
        parser.error('--compare-affinity requires --cpuset')
    runs = [(image, args.cpuset) for image in args.images]
    if args.compare_affinity:
        pairs = [(image, cpus) for image in args.images for cpus in (None, args.cpuset)]
        runs = pairs + pairs[::-1]
    for image, cpus in runs:
        sample(image, args.count, args.profile, cpus, args.pool_size, args.rotate, args.shared_driver)
