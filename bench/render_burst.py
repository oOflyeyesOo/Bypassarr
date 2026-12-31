"""Offline CPU and request latency comparison, one fresh service per sample."""
import argparse
import ast
import json
from pathlib import Path
import re
import subprocess
import time

from render_local import docker

COMPACT_HEAP = ('MALLOC_ARENA_MAX=2', 'MALLOC_TRIM_THRESHOLD_=131072')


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


def sample(image, count, profile, cpuset=None, pool_size=1, rotate=False, shared_driver=False,
           reuse_window=False, compact_heap=False, node_semi_space_mib=None, shared_browser=False,
           recycle_uses=None, prewarm_uses=None):
    if shared_browser and not (reuse_window and pool_size == 2):
        raise ValueError('Shared Firefox requires two slots and window reuse')
    if reuse_window and not (shared_driver and rotate and pool_size > 1):
        raise ValueError('Window reuse requires shared-driver rotation with at least two slots')
    digest = docker('image', 'inspect', '--format', '{{.Id}}', image)
    command = ['python', '-c', PROFILE] if profile else []
    affinity = ['--cpuset-cpus', cpuset] if cpuset else []
    settings = COMPACT_HEAP if compact_heap else ()
    if recycle_uses is not None:
        if recycle_uses < 0:
            raise ValueError('Recycle limit must be nonnegative')
        settings += (f'WARM_POOL_RECYCLE_USES={recycle_uses}',)
    if prewarm_uses is not None:
        if not recycle_uses or not 0 < prewarm_uses < recycle_uses:
            raise ValueError('Prewarm lead must be positive and below the recycle limit')
        settings += (f'WARM_POOL_PREWARM_USES={prewarm_uses}',)
    if node_semi_space_mib is not None:
        if node_semi_space_mib not in (2, 4):
            raise ValueError('Use a tested Node semi-space size of 2 or 4 MiB')
        settings += (f'NODE_OPTIONS=--max-semi-space-size={node_semi_space_mib}',)
    environment = [arg for setting in settings for arg in ('-e', setting)]
    # Preserve the earliest lifecycle records through long debug runs.
    cid = docker('run', '-d', '--network', 'none', '--cpus', '2', '--memory', '3g',
                 '--log-driver', 'local', '--log-opt', 'max-size=256m', '--log-opt', 'max-file=2',
                 '--shm-size', '1g', '-e', 'ALLOW_PRIVATE_URLS=true', '-e', 'LOG_LEVEL=debug',
                 '-e', f'WARM_POOL_SIZE={pool_size}', '-e', f'WARM_POOL_ROTATE={str(rotate).lower()}',
                 '-e', f'WARM_POOL_SHARE_DRIVER={str(shared_driver).lower()}',
                 '-e', f'WARM_POOL_REUSE_WINDOW={str(reuse_window).lower()}',
                 '-e', f'WARM_POOL_SHARE_BROWSER={str(shared_browser).lower()}',
                 *environment, *affinity, digest, *command)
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
        if reuse_window:
            parents = int(docker('exec', cid, 'python', '-c', """
from pathlib import Path
names = []
for p in Path('/proc').glob('[0-9]*/comm'):
    try:
        names.append(p.read_text().strip())
    except FileNotFoundError:
        pass
print(names.count('camoucat-bin'))
"""))
            if parents != (1 if shared_browser else pool_size):
                raise RuntimeError(f'{image}: unexpected Firefox parent count {parents}')
        script = (Path(__file__).resolve().parents[1] / 'tests/docker_javascript.py').read_bytes()
        before = counters(cid)
        # Sample out of phase with the ten-lease Firefox rotation.
        out = docker('exec', '-i', cid, 'python', '-', '--ready-burst', str(count), '--memory-every', '7',
                     data=script, timeout=30 + 20 * count)
        samples = [json.loads(line[7:]) for line in out.splitlines() if line.startswith('MEMORY ')]
        if not samples or samples[0]['request'] != 0 or samples[-1]['request'] != count:
            raise RuntimeError(f'{image}: incomplete memory samples')
        time.sleep(1)  # include final replacement work
        after = counters(cid)
        current = int(docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.current'))
        peak = int(docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.peak'))
        times = [int(ms) for ms in re.findall(r'^/ready (\d+) ms rendered True final_url True status 200',
                                               out, re.MULTILINE)]
        logs = subprocess.run(['docker', 'logs', cid], capture_output=True, check=True)
        checkouts = re.findall(rb'Rotation checkout slot=(\d+) lease=(\d+)', logs.stdout + logs.stderr)
        replacements = sum(stream.count(b'Standby replacement ready')
                           for stream in (logs.stdout, logs.stderr))
        if checkouts and len(checkouts) != count:
            raise RuntimeError(f'{image}: {len(checkouts)} slot checkouts for {count} pages')
        stages = [ast.literal_eval(line.split('stages_ms=')[1])
                  for line in (logs.stdout + logs.stderr).decode(errors='replace').splitlines()
                  if 'Browser lifecycle result=ok' in line and 'stages_ms=' in line]
        if len(times) != count or len(stages) != count:
            raise RuntimeError(f'{image}: expected {count}, got {len(times)} pages and {len(stages)} traces')
        print(json.dumps(dict(image=image, digest=digest, profiled=profile, ready_ms=times,
                              pool_size=pool_size, rotate=rotate, shared_driver=shared_driver,
                              reuse_window=reuse_window,
                              shared_browser=shared_browser, firefox_parents=parents if reuse_window else None,
                              standby_replacements=replacements,
                              settings=settings,
                              memory_samples=samples,
                              checkouts=[dict(slot=int(i), lease=int(n)) for i, n in checkouts],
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
    parser.add_argument('--reuse-window', action='store_true')
    parser.add_argument('--shared-browser', action='store_true')
    parser.add_argument('--recycle-uses', type=int, help='Retire each warm slot after N uses (0 disables)')
    parser.add_argument('--prewarm-uses', type=int, help='Launch replacement this many uses before retiring')
    parser.add_argument('--compact-heap', action='store_true',
                        help='Limit glibc arena count and trim unused heap pages sooner')
    parser.add_argument('--node-semi-space-mib', type=int, choices=(2, 4),
                        help='Set the Playwright Node driver semi-space in MiB')
    parser.add_argument('--cpuset', help='Optional Docker CPU list, for example 0,1')
    parser.add_argument('--compare-affinity', action='store_true',
                        help='Run unpinned and pinned pairs in both orders')
    args = parser.parse_args()
    if args.shared_browser and not (args.reuse_window and args.pool_size == 2):
        parser.error('--shared-browser requires --pool-size 2 --reuse-window')
    if args.reuse_window and not args.shared_driver:
        parser.error('--reuse-window requires --shared-driver')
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
        sample(image, args.count, args.profile, cpus, args.pool_size, args.rotate, args.shared_driver,
               args.reuse_window, args.compact_heap, args.node_semi_space_mib, args.shared_browser,
               args.recycle_uses, args.prewarm_uses)
