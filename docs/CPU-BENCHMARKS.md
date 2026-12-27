# CPU cost and consecutive page latency

For the newer Chrome snapshot and Camoufox rotation runs, see [DOM reads and browser cleanup](DOM-ROTATION.md).

**All 360 local JavaScript responses passed.** On current Chrome, limiting the two-CPU container to logical CPUs 0 and 1 reduced CPU time per request by 27%, the 95th percentile by 24% and the slowest observed response by 22%. Both 30-request pairs improved on those three measures. CPU throttling occurred in 355 of 397 scheduling periods without affinity and 3 of 319 with it.

| Build | CPU placement | Median (ms) | P95 (ms) | Slowest (ms) | CPU (ms/page) | Processing median (ms) |
|---|---|---:|---:|---:|---:|---:|
| Chrome, deferred replacement | Host scheduler | 497 | 964 | 1,312 | 1,223.6 | 125.5 |
| Chrome, deferred replacement | CPUs 0,1 | **443.5** | 736 | 1,023 | **893.7** | 76 |
| Chrome, immediate replacement | Host scheduler | 504 | 671 | 818 | 1,053.2 | 143 |
| Chrome, immediate replacement | CPUs 0,1 | 516.5 | **635** | **694** | 983.8 | 124.5 |
| Camoufox fork | Host scheduler | 588.5 | 1,686 | 2,579 | 1,365.1 | **19.5** |
| Camoufox fork | CPUs 0,1 | 494.5 | 1,673 | 2,172 | 1,057.7 | 20 |

Each row pools two batches of 30 requests. The second pass reversed the order of images and configurations. P95 is the 57th response after sorting 60 times from fastest to slowest. These are measured maxima on one shared machine, not latency bounds.

Current Chrome (`8194d132146d`) had the lowest median and CPU cost with affinity. Earlier Chrome (`5b65d715011a`) had the lowest P95 and maximum. On the fork (`2d65bbc2a612`), requests 11 and 21 in all four batches exceeded 1.6 seconds. Their lifecycle logs place most of that delay in the standby check. The underlying cause remains unconfirmed.

## Why page processing differs

The [earlier comparison](CONTEXT-BENCHMARKS.md) measured 161 ms for Chrome and 36 ms for Camoufox on three ready pages. To separate browser calls from the rest of the stage, the diagnostic runner times top-level browser methods inside a disposable process. It records elapsed time only. Each engine rendered 12 consecutive local JavaScript pages.

| Median time (ms) | Chrome | Camoufox |
|---|---:|---:|
| Whole page-processing stage | 108 | 15 |
| Time inside selector lookups | 96 | 0 |
| Time inside evaluation calls | 9 | 14.5 |

The largest difference was time spent in DOM lookups. The installed Nodriver implementation retrieves a full document tree for a top-level selector query. The fork uses a Playwright adapter. A zero means no measurable time in the wrapped method on the median request. The individual medians need not add up. These measurements include scheduling delays and do not measure CPU consumption by individual methods.

## Optional configuration for a two-CPU budget

The [Compose override](../compose.cpu-pair.yaml) pairs a two-CPU quota with a set of two logical CPUs. The container can spread work across those two CPUs without using up its quota in an early burst across many cores. Other workloads can still use those CPUs. Choose two available logical CPU IDs on the Docker host. The default is `0,1`. Set `BYPASSARR_CPUSET` in `.env` to select a different pair.

```sh
docker compose -f compose.yaml -f compose.cpu-pair.yaml config --quiet
docker compose -f compose.yaml -f compose.cpu-pair.yaml up -d --build
```

To revert, run `docker compose -f compose.yaml up -d`. The base configuration has no CPU limit. The comparison below holds the quota at two CPUs for both configurations. It does not establish that limiting an unrestricted service improves performance.

## Method

The runner uses Linux cgroup v2, 3 GiB of memory, 1 GiB of shared memory, debug lifecycle logs, one service at a time and no external network. Each fresh container gets three seconds after HTTP startup. The fixture sends sequential anonymous requests without a pause. Each response must contain the rendered JavaScript result, the expected final URL and HTTP 200. An invalid response or missing trace fails the batch.

CPU time includes the service, its browser, the in-container client and one second after the last request for replacement work. CPU milliseconds per page can exceed wall time because several threads can run at once. A throttled period is a quota interval in which the kernel limited CPU execution. It does not measure the duration of a stall.

Run from the repository root with the corresponding local images available. Replace the short Docker image IDs with local tags as needed.

```sh
python bench/render_burst.py --count 12 --profile 8194d132146d 2d65bbc2a612
python bench/render_burst.py --count 30 --cpuset 0,1 --compare-affinity 8194d132146d 2d65bbc2a612 5b65d715011a > burst.jsonl
python bench/summarize_burst.py burst.jsonl
python tests/smoke.py 8194d132146d --cpuset 0,1
```

Raw records include [Chrome profiling](../bench/results/processing-profile.jsonl), [fork profiling](../bench/results/processing-fork.jsonl) and [the longer uninstrumented comparison](../bench/results/processing-long.jsonl).

## Follow-up · Replacing DOM-tree selector queries with JS batches

Eliminating `nodriver`'s full-document `query_selector()` calls across `_evil_logic_async()` (now using `_page_snapshot_async()`), `_challenge_selector_match()`, `_challenge_selectors_absent()`, `_classify_challenge()`, and `_turnstile_selector_match()` removed selector lookup overhead completely (`54.5 ms → 0 ms` median on 12-page profiled bursts with `--cpuset 0,1`).

Re-running `bench/render_burst.py --count 30 --cpuset 0,1 --compare-affinity` against the pre-change image (`1b2cfc3e78f2` vs `2e039f3f44ed`, 60 requests per row, 240 total verified pages):

| Build | CPU placement | Median (ms) | P95 (ms) | Slowest (ms) | CPU (ms/page) | Peak (MiB) | Processing median (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| Before (`1b2cfc3e78f2`) | Host scheduler | 492.0 | 735 | 1,111 | 1,080.4 | 453 | 122.5 |
| Before (`1b2cfc3e78f2`) | CPUs 0,1 | 426.0 | 540 | 847 | 849.7 | 434 | 77.0 |
| **After (`2e039f3f44ed`)** | Host scheduler | **412.0** | **611** | **879** | **955.1** | **425** | **12.0** |
| **After (`2e039f3f44ed`)** | CPUs 0,1 | **383.0** | **520** | **556** | **774.9** | **395** | **22.0** |

Raw records: [2026-12-26-burst.jsonl](../bench/results/2026-12-26-burst.jsonl).

Remaining median stage times on `2e039f3f44ed` (`--cpuset 0,1`): `browser_start` **152.5 ms** (waiting for the single warm slot's replacement context on back-to-back requests), `standby_check` **111.0 ms** (`evaluate('1')` + `bring_to_front()`), `document_ready` **41.0 ms**, `navigation` **23.0 ms**, `page_processing` **22.0 ms**, `tab_setup` **10.5 ms**, `response` **7.0 ms**, `cleanup` **1.0 ms**.

## Follow-up · Head-to-head vs `GoAndBypassCloudflare`

`ghcr.io/athuld/goandbypasscloudflare:latest` supports loopback fixtures via its built-in `CF_SSRF_ALLOW_CIDRS=127.0.0.0/8` env var (no binary patch needed). Three rounds of `tests/docker_javascript.py` (`--network none --cpus 2 --memory 3g --shm-size 1g`):

| Service | `/ready` median | `/delayed` (1 s wait) | `/redirect` (1 s wait) | Verified | End MemUsage |
|---|---:|---:|---:|---:|---:|
| **Bypassarr (`2e039f3f44ed`)** | **54 ms** (52–92) | **1,467 ms** (PASS) | **1,111 ms** (PASS) | **9 of 9** | **400.4 MiB** |
| GoAndBypassCloudflare (`CF_BROWSERS=1`) | 772 ms (598–1,029) | 1,009 ms (FAIL) | 1,005 ms (FAIL) | 3 of 9 | 464.6 MiB |
| GoAndBypassCloudflare (`CF_BROWSERS=3`) | 1,539 ms (1,497–1,887) | 1,007 ms (FAIL) | 1,006 ms (FAIL) | 3 of 9 | 1.159 GiB |

`GoAndBypassCloudflare` returned HTTP 200 in ~1.0 s on `/delayed` and `/redirect` without rendering the delayed DOM marker or following the redirect (`rendered False`, `final_url False`).

20-request `https://example.com` baseline (3 warm-up, [2026-12-26-baseline-compare.jsonl](../bench/results/2026-12-26-baseline-compare.jsonl)):

| Service / Mode | Median | P95 | Success |
|---|---:|---:|---:|
| **Bypassarr (`HTTP_PROBE_FIRST=true`)** | **3.8 ms** | 58.1 ms | 20 of 20 |
| GoAndBypassCloudflare (`CF_BROWSERS=3`) | 4.0 ms | 17.6 ms | 20 of 20 |
| GoAndBypassCloudflare (`CF_BROWSERS=1`) | 4.5 ms | 13.2 ms | 20 of 20 |
| Bypassarr default (live Chrome every request) | 731.0 ms | 971.9 ms | 20 of 20 |
