# Window reuse memory soak

The [shared Firefox follow-up](SHARED-FIREFOX.md) measures two separate windows in one Firefox parent.

## Decision

The local fork's optional `compose.memory.yaml` uses the 4 MiB profile. It kept most of the window reuse speed gains. The default configuration remains faster at P95 and needs no changes.

The [reverse-order repeat](../bench/results/heap-repeat.jsonl) ran the 4 MiB profile before stock for 120 renders each. Pooling these results with the 360-request runs gives 480 renders per configuration. Both had zero requests at or above one second.

| Camoufox | Peak MiB | Active median MiB | After burst MiB | Median ms | P95 ms | Worst ms |
|---|---:|---:|---:|---:|---:|---:|
| Stock | 1,012 | 855.4 | 831.5 | 245 | 420 | 527 |
| 4 MiB profile | 968 | 814.5 | 780.5 | 247.5 | 436 | 598 |

The savings held in both orders. Median latency changed direction between runs. CPU time per request was 495.8 ms stock and 501.2 ms with the profile. These results cover local JavaScript rendering and do not establish a maximum for arbitrary workloads.

The [first comparison](../bench/results/heap-soak.jsonl) used the same Camoufox image (`239e360f327d`) twice with two Firefox slots, one Playwright driver, rotation and window reuse enabled. Only the allocator environment differed. Chrome (`674282aa313e`) used its normal single slot. The 2 MiB trial ran first, Chrome second and the stock fork last. The [glibc-only trial](../bench/results/glibc-soak.jsonl) and [4 MiB trial](../bench/results/balanced-soak.jsonl) followed. Each ran 360 consecutive local JavaScript renders in a fresh container with CPUs 0 and 1, a two-CPU quota, 3 GiB memory, 1 GiB shared memory and no external network.

## 360 requests per configuration

| Configuration | Peak MiB | Active median MiB | After burst MiB | Median ms | P95 ms | Worst ms | CPU ms/page |
|---|---:|---:|---:|---:|---:|---:|---:|
| Chrome | 400 | 343 | 329 | 401 | 520 | 649 | 788.5 |
| Camoufox stock | 995 | 854 | 823 | 256.5 | 421 | 526 | 504.3 |
| Camoufox glibc only | 984 | 844 | 828 | 244 | 415 | 626 | 493.1 |
| Camoufox glibc + 2 MiB | 971 | 809 | 778 | 291.5 | 494 | 603 | 577.7 |
| Camoufox glibc + 4 MiB | 965 | 819 | 790 | 251 | 451 | 598 | 506.7 |

All 1,800 renders passed. The 4 MiB profile saved 30 MiB at peak and about 35 MiB during rendering against stock. Its median was 5.5 ms faster and P95 was 30 ms slower. The earlier 1,012 MiB peak came from a different run. Each Firefox configuration reached its peak before the first render. The 4 MiB profile rose from 814.7 to 829.4 MiB between the first and last thirds of its samples. Stock rose from 851.0 to 866.9 MiB.

## Why Firefox uses more memory

A separate process snapshot after 16 pages showed about 398 MiB of anonymous proportional memory across the two Firefox parents, 147 MiB in Python and 95 MiB in the shared Playwright driver. Chrome's Python process used 38 MiB. These are point-in-time readings. They exclude file-backed pages and are not the container peak. Two independent Firefox processes allow the pool to serve requests while one browser performs periodic cleanup.

In a standalone Python launch probe, garbage collection alone left anonymous memory unchanged. Returning unused allocator pages to Linux released about 23 MiB. The glibc trials limited allocation arenas to two and set a 128 KiB heap trim threshold. A separate Node option controls the maximum size of a semi-space in the young generation. It does not cap total driver memory.

## Reading the measurements

Peak is the kernel's cgroup high-water mark, including startup. Active memory is the median of 52 cgroup readings taken every seventh request plus the last request. Seven avoids repeatedly sampling the same position in the ten-request rotation. The trend compares the first and last 17 readings. After-burst memory is measured one second after the client exits. CPU time includes the fixture client. P95 is the 342nd sorted request time. The host is shared, and a burst does not predict multi-day retention or workloads with larger pages.

## Reproduction

Run from Bypassarr with the indicated local Docker images available. Save the five JSON lines together to compare them. To repeat the last comparison, run the 4 MiB and stock commands in that order with `--count 120`. In the sibling fork use `docker compose -f compose.yaml -f compose.memory.yaml up -d` to apply the overlay to an existing build. The override supplies its own `NODE_OPTIONS`. Merge any existing custom options first.

```sh
python bench/render_burst.py --count 360 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --compact-heap --node-semi-space-mib 2 239e360f327d
python bench/render_burst.py --count 360 --cpuset 0,1 674282aa313e
python bench/render_burst.py --count 360 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window 239e360f327d
python bench/render_burst.py --count 360 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --compact-heap 239e360f327d
python bench/render_burst.py --count 360 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --compact-heap --node-semi-space-mib 4 239e360f327d
python bench/summarize_burst.py bench/results/heap-soak.jsonl
```

The [short paired trial](../bench/results/allocator-reuse.jsonl) ran the stock configuration first. The [earliest allocator trial](../bench/results/allocator-trial.jsonl) had reuse disabled and is excluded from the window reuse comparison.
