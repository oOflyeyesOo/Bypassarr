"""Compare local images with tests/docker_javascript.py in isolated containers."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time


def docker(*args, data=None, timeout=100):
    return subprocess.run(['docker', *args], input=data, capture_output=True,
                          timeout=timeout, check=True).stdout.decode().strip()


def resource_sample(cid):
    cpu = docker('exec', cid, 'cat', '/sys/fs/cgroup/cpu.stat')
    micros = int(dict(line.split() for line in cpu.splitlines())['usage_usec'])
    peak = int(docker('exec', cid, 'cat', '/sys/fs/cgroup/memory.peak'))
    return micros, peak


def measure(image, client, rounds):
    identity = docker('image', 'inspect', '--format', '{{.Id}}', image)
    cid = docker('run', '-d', '--network', 'none', '--cpus', '2', '--memory', '3g',
                 '--shm-size', '1g', '-e', 'ALLOW_PRIVATE_URLS=true', '-e', 'LOG_LEVEL=debug',
                 identity)
    try:
        for _ in range(60):
            try:
                docker('run', '--rm', '--network', 'container:' + cid, client, 'curl',
                       '-fs', '--max-time', '2', 'http://127.0.0.1:8191/')
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        else:
            raise RuntimeError(f'{image} did not start')
        time.sleep(2)
        script = (Path(__file__).resolve().parents[1] / 'tests/docker_javascript.py').read_bytes()
        for n in range(1, rounds + 1):
            start_cpu, _ = resource_sample(cid)
            try:
                output = docker('run', '--rm', '-i', '--network', 'container:' + cid,
                                client, 'python', '-', data=script, timeout=130)
                ok = True
            except subprocess.CalledProcessError as exc:
                output = exc.stdout.decode()
                ok = False
            rows = re.findall(r'^/(ready|delayed|redirect) ([0-9]+) ms rendered True final_url True status 200',
                              output, re.MULTILINE)
            values = {key + '_ms': int(ms) for key, ms in rows}
            if not ok or len(values) != 3:
                print(image, output[:600], file=sys.stderr)
            end_cpu, peak = resource_sample(cid)
            print(json.dumps(dict(image=image, digest=identity, round=n,
                                  cpu_seconds=round((end_cpu - start_cpu) / 1e6, 3),
                                  peak_mib=round(peak / 1048576),
                                  ok=ok and len(values) == 3, **values)), flush=True)
            if not rows:
                break
    finally:
        logs = subprocess.run(['docker', 'logs', cid], capture_output=True, text=True,
                              errors='replace')
        for line in (logs.stdout + logs.stderr).splitlines():
            if 'Browser lifecycle result=' in line:
                print(image, line.split('Browser lifecycle ')[-1], file=sys.stderr)
            elif 'Standby launch failed' in line or 'Browser startup setup_ms=' in line:
                print(image, re.split(r'(?=Standby launch failed|Browser startup setup_ms=)', line)[-1],
                      file=sys.stderr)
        docker('stop', '-t', '35', cid)
        docker('rm', cid)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('images', nargs='+')
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--client', default='ghcr.io/ooflyeyesoo/bypassarr:3.9.3')
    args = parser.parse_args()
    for image in args.images:
        measure(image, args.client, args.rounds)
