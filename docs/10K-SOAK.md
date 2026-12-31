# 10,000 requests per browser

Firefox ran first. After that container exited, Chrome was built from this checkout and tested on the same CPU pair. Each fresh container had two CPUs pinned to 0 and 1, 3 GiB RAM, 1 GiB shared memory and no external networking. Every request had to return the expected local JavaScript marker, URL, HTTP status and lifecycle trace. These are sequential requests and do not measure concurrent or external workloads.

| Build | Median ms | P95 ms | P99 ms | Worst ms | ≥1 s | Active median MiB | Peak MiB | After burst MiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [Camoufox](../bench/results/serial-fox-250-10000.jsonl) `9cef07e9265e` | 211 | 283 | 560 | 1,001 | 1 | 722.4 | 820 | 683 |
| [Chrome](../bench/results/serial-chrome-10000.jsonl) `a84cc9cbb38d` | 377 | 448 | 512 | 1,099 | 3 | 348.7 | 647 | 320 |

## Chrome pool routing

Commit `824edad` replaced anonymous pool acquisition and release with unconditional launch and close because of concerns about stale browser state. Startup and readiness still maintained the pool. Anonymous requests now acquire through the pool and release their lease after use. Each warm checkout receives a separate unused context. Errors retire the affected browser. Independent launches are closed directly. Named sessions retain their own browser. Set `WARM_BROWSER=false` when a separate process per anonymous request is required.

Unlike the [3,000-request comparison](SERIAL-SOAK.md), this run used the current service code. The single Chrome slot had a 700-use retirement limit and a six-use lead for optional early replacement. These settings are explicit overrides. All 10,000 traces contained a standby check. There were 14 successful early replacements. Requests 4,179, 6,964 and 8,356 took 1,019, 1,099 and 1,002 ms. The slowest spent 469 ms in browser startup or acquisition and 270 ms checking standby readiness. A separate test observed three handoffs and verified 13 anonymous storage checks and named-session persistence.

## Firefox parent growth

The fork ran two rotating slots with a shared driver and parent, a new context per request and staggered window replacement every 250 opens. Every sampled parent PID was 31. All 10,000 requests had rotation checkout records. The only one-second request was page 2,202. It spent 603 ms waiting for the preferred slot and 127 ms waiting for any slot.

Container memory was sampled every seven requests and at completion. Startup was excluded from the medians. The container's first, middle and last third medians were 682.5, 724.0 and 747.4 MiB. The parent's anonymous RSS rose from 337.8 to 385.1 MiB between the first and last thirds. The earlier 31.5 MiB figure measured shorter thirds of a 3,000-page run. These values describe different intervals.

| Pages | Container MiB | Parent anonymous MiB | Driver anonymous MiB | Python anonymous MiB | Parent threads | Open descriptors |
|---|---:|---:|---:|---:|---:|---:|
| 1–1,000 | 653.0 | 316.2 | 72.3 | 144.1 | 79.5 | 133.5 |
| 2,001–3,000 | 694.2 | 344.8 | 72.4 | 151.3 | 77 | 129 |
| 4,001–5,000 | 719.4 | 357.4 | 83.7 | 152.0 | 79 | 129.5 |
| 7,001–8,000 | 741.7 | 382.3 | 84.4 | 152.3 | 79 | 134 |
| 9,001–10,000 | 754.1 | 389.6 | 84.5 | 152.3 | 77.5 | 134 |

These are block medians. Process diagnostics were sampled every 70 pages. Anonymous memory in named mappings stayed at 7.8 MiB. Anonymous memory in unnamed mappings rose from 309.3 to 382.9 MiB across the first and last 1,000-page blocks. Thread and descriptor counts did not show comparable growth. Python and driver memory stabilized earlier. This localizes the sustained increase to Firefox's anonymous allocations. The OS counters alone cannot distinguish retained live objects from allocator capacity.

## Separate Firefox cleanup probe

The [diagnostic](../bench/firefox_memory.py) alternated two slots on a local page. At each checkpoint it opened a new Firefox memory report page, triggered full minimization, waited three seconds and sampled the parent again. This changes the workload and pauses rendering, so these [measurements](../bench/results/firefox-minimize.jsonl) are separate from the soak.

| Pages | Parent before MiB | Parent after MiB | Reclaimed MiB | Firefox explicit MB |
|---|---:|---:|---:|---:|
| 20 | 395.0 | 214.9 | 180.1 | 257.33 |
| 500 | 324.9 | 253.7 | 71.2 | 281.40 |
| 1,000 | 305.0 | 266.9 | 38.1 | 285.62 |
| 1,500 | 345.0 | 270.8 | 74.2 | 288.21 |
| 2,000 | 317.4 | 276.7 | 40.7 | 291.17 |

Between 500 and 2,000 pages, anonymous RSS after minimization rose 23.0 MiB. Firefox reported 9.77 MB more explicit allocations, including 2.94 MB of unclassified heap, 1.87 MB of non-window JavaScript and 0.61 MB of window objects. Graphics stayed at 97.70 MB. The metrics use different accounting and cannot be subtracted to identify a leak. Some memory is reclaimable and some persists. No specific retained object was established, so the fork retains its existing cleanup policy.

## Reproduction

Run each command separately with the corresponding local images available. The Firefox fork needs the optional window adapter. Chrome was built with the repository Dockerfile.

```sh
python bench/render_burst.py --count 10000 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --shared-browser --compact-heap --node-semi-space-mib 4 9cef07e9265e
python bench/render_burst.py --count 10000 --cpuset 0,1 --recycle-uses 700 --prewarm-uses 6 a84cc9cbb38d
python bench/summarize_burst.py bench/results/serial-fox-250-10000.jsonl
python bench/summarize_burst.py bench/results/serial-chrome-10000.jsonl
docker run --rm -i --network none --cpus 2 --cpuset-cpus 0,1 --memory 3g --shm-size 1g -e WARM_POOL_SIZE=2 -e WARM_POOL_ROTATE=true -e WARM_POOL_SHARE_DRIVER=true -e WARM_POOL_REUSE_WINDOW=true -e WARM_POOL_SHARE_BROWSER=true -e MALLOC_ARENA_MAX=2 -e MALLOC_TRIM_THRESHOLD_=131072 -e NODE_OPTIONS=--max-semi-space-size=4 9cef07e9265e python - < bench/firefox_memory.py
```
