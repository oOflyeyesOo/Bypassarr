"""Summarize render_burst.py JSONL without averaging percentiles."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
from statistics import median


def rotation_summary(stages):
    # Preparation may start during an earlier request. Only the two queue
    # stages are additive. Legacy images lack these markers altogether.
    metrics = {}
    for name in ('preferred_wait', 'pool_wait', 'background_context', 'background_page'):
        values = [s[name] for s in stages if name in s]
        if values:
            metrics[name] = values
    if not metrics:
        return None
    metrics['slot_wait'] = [s.get('preferred_wait', 0) + s.get('pool_wait', 0) for s in stages]
    return {key: dict(samples=len(values), median=median(values), maximum=max(values),
                      p95=sorted(values)[math.ceil(len(values) * 0.95) - 1])
            for key, values in metrics.items()}


def process_trends(runs):
    """Compare like portions of each run, excluding startup and legacy samples."""
    early, late = [], []
    for run in runs:
        snapshots = [s['processes'] for s in run.get('memory_samples', [])
                     if s['request'] and s.get('processes')]
        third = len(snapshots) // 3
        if third:
            early.extend(snapshots[:third])
            late.extend(snapshots[-third:])
    if not early:
        return None

    def typical(samples, name):
        values = [s.get(name, {}).get('anon_kib', 0) for s in samples]
        return round(median(values) / 1024, 1)

    names = sorted({name for s in early + late for name in s})
    return {name: dict(first_third=typical(early, name), last_third=typical(late, name))
            for name in names}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        if not row['ready_ms'] or len(row['ready_ms']) != len(row['stages_ms']):
            raise ValueError('Expected a lifecycle trace for every validated request')
        key = (row['digest'], row.get('cpuset'), row['profiled'],
               row.get('pool_size', 1), row.get('rotate', False), row.get('shared_driver', False),
               row.get('reuse_window', False), row.get('shared_browser', False),
               tuple(row.get('settings', ())))
        groups[key].append(row)
    for (digest, cpuset, profiled, pool_size, rotate, shared, reuse, browser, settings), runs in groups.items():
        active, early, middle, late = [], [], [], []
        for run in runs:
            samples = [s['current_mib'] for s in run.get('memory_samples', []) if s['request']]
            active.extend(samples)
            # Compare within bursts so a fresh container cannot reset a trend.
            third = len(samples) // 3
            if third:
                early.extend(samples[:third])
                middle.extend(samples[third:-third])
                late.extend(samples[-third:])
        trend = dict(first_third=median(early), last_third=median(late)) if early else None
        times = sorted(t for r in runs for t in r['ready_ms'])
        stages = [s for r in runs for s in r['stages_ms']]
        n = len(times)
        # Retain the original batch and position so the slowest request can
        # be compared with nearby handoffs even when the times are sorted.
        slowest = next(
            dict(batch=b, request=i, stages_ms=trace)
            for b, run in enumerate(runs, 1)
            for i, (elapsed, trace) in enumerate(zip(run['ready_ms'], run['stages_ms']), 1)
            if elapsed == times[-1]
        )
        yield dict(image=digest.removeprefix('sha256:')[:12], cpuset=cpuset or 'unbound',
                   profiled=profiled, pool_size=pool_size, rotate=rotate, shared_driver=shared,
                   reuse_window=reuse, shared_browser=browser, requests=n, median_ms=median(times),
                   requests_gt_500ms=sum(t > 500 for t in times),
                   requests_ge_1s=sum(t >= 1000 for t in times),
                   p95_ms=times[math.ceil(n * 0.95) - 1],
                   p99_ms=times[math.ceil(n * 0.99) - 1], max_ms=times[-1], slowest=slowest,
                   cpu_ms_per_request=round(1000 * sum(r['cpu_seconds'] for r in runs) / n, 1),
                   peak_mib=max(r['peak_mib'] for r in runs),
                   settings=list(settings), active_mib_median=median(active) if active else None,
                   memory_trend_mib=trend,
                   middle_third_mib=median(middle) if middle else None,
                   requests_without_standby_check=sum('standby_check' not in s for s in stages),
                   standby_replacements=total(runs, 'standby_replacements'),
                   process_anon_mib=process_trends(runs),
                   after_mib_median=(median(r['after_mib'] for r in runs)
                                     if all('after_mib' in r for r in runs) else None),
                   processing_ms=median(s['page_processing'] for s in stages),
                   rotation_ms=rotation_summary(stages),
                   throttled_periods=total(runs, 'throttled_periods'),
                   periods=total(runs, 'periods'))


def total(runs, field):
    if all(field in run for run in runs):
        return sum(run[field] for run in runs)
    return None


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('file', type=Path)
    args = parser.parse_args()
    with args.file.open(encoding='utf-8-sig') as source:
        for group in summarize(json.loads(line) for line in source if line.strip()):
            print(json.dumps(group))
