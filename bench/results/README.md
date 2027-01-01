# Benchmark Results

[Rust and Python browser comparison](rust-comparison.md) covers four local images and the optimized Rust Chrome rerun, including latency, CPU and memory.

[Direct HTTPS status checks](public-http-2026-12-31.jsonl) record five rounds across seven saved URLs, including UTC start time, HTTP status, redirect host, curl exit code and total milliseconds. See [method and results](../../docs/BENCHMARKS.md#direct-http-checks).

[Five local Docker release rounds](release-local-7706c480b66c.jsonl) include full-suite elapsed time and three JavaScript fixture timings in milliseconds. See the [test conditions](../../docs/BENCHMARKS.md#local-release-candidate--2026-12-31).

The [10,000-page runs](../../docs/10K-SOAK.md) cover the current Chrome service and the shared Firefox parent.

The [sequential soak](../../docs/SERIAL-SOAK.md) compares Firefox window lifetimes and early Chrome replacement on the same CPU pair.

The [3,000-page report](../../docs/EXTENDED-MEMORY.md) tracks browser lifetime and memory by process.

The [shared Firefox report](../../docs/SHARED-FIREFOX.md) compares [one parent, two parents and Chrome](shared-firefox-soak.jsonl) and includes 720-page runs for each browser.

The [memory soak report](../../docs/MEMORY-SOAK.md) covers five 360-request runs with startup, active and post-burst memory measurements.

The [window reuse report](../../docs/WINDOW-REUSE.md) covers [360 final renders](reuse-stagger.jsonl) and a [400-render comparison](reuse-final.jsonl) of five configurations.

See the [Firefox window profile](../../docs/FIREFOX-WINDOWS.md) for the [320-render comparison](window-final.jsonl) and one-second request counts.

See [rotation timing diagnostics](../../docs/ROTATION-TIMINGS.md) for the [extended comparison](rotation-final.jsonl) of Chrome and the fork with shared and independent drivers.

The [latency follow-up](../../docs/LATENCY-FOLLOWUP.md) compares Chrome socket cleanup and shared-driver rotation across [320 local renders](latency-final.jsonl).

The [browser handoff report](../../docs/HANDOFF-PERFORMANCE.md) covers [320 local requests](handoff-long.jsonl) and [public HTML checks](handoff-public.txt).

The [CPU comparison](../../docs/CPU-BENCHMARKS.md) uses [consecutive requests](processing-long.jsonl) and separate diagnostic runs for [Chrome](processing-profile.jsonl) and [Camoufox](processing-fork.jsonl). The diagnostic sub-timings overlap their parent stage.

Sanitized local benchmark records. Single runs are point-in-time observations. Compare medians across repeated runs and note the browser/image build used.

## v3.9.3 candidate

[Read the benchmark summary and comparisons](../../docs/BENCHMARKS.md).

- [Published Docker image](3.9.3-published.txt) includes `fastest_ms`, the quickest verified response in each batch.
- [Candidate load test](3.9.3-load.txt) records time per request in milliseconds. `p50` is the median. `p95` is the time within which 95% of correct requests finished. `seconds` covers the entire batch.
- [Two-hour stability test](3.9.3-soak.jsonl) records 112 snapshots. `verified` counts successful pages since the start. Repeated counts show the same milestone before and after cleanup. `mib` measures container memory in mebibytes, `fds` counts open file descriptors and `sockets` counts Chrome singleton sockets.

## Historical records

Pass counts below include **all services in each file**. Each row of a JSONL file is a separate record.


- [`challenges/`](challenges/) — records from `bench/bench.ps1 -Challenges` against the Scraping Course Cloudflare demos (`cloudflare-challenge`, `cf-antibot`).
- [`stacks/`](stacks/) — records from `bench/stack_bench.py --json <file>` comparing alternate browser stacks.
- [`2026-12-20-soak.jsonl`](2026-12-20-soak.jsonl) — per-batch latency, correctness, and cgroup memory observations from `bench/release.py`. Latencies are milliseconds for each batch, memory includes the client, and warmup and sequential checks are separate from the four-worker measurements.
- [`2026-12-18-local.md`](2026-12-18-local.md) — narrative summary for the 2026-12-18 local container overhead and challenge run.

## Index

### Recent root JSONL records (Dec 22–23, 2026)

| File | Records | Pass | Notes |
| --- | ---: | ---: | --- |
| `2026-12-22-warm-live.jsonl` | 2 | 0/2 | Early warm-browser live demo run (`js_timeout` before readiness fix). |
| `2026-12-22-final-check.jsonl` | 4 | 2/4 | Follow-up live check (`Bypassarr-final-check` 0/2 timeout; `Bypassarr-settled` 2/2 PASS at ~6.1 s). |
| `2026-12-23-baseline-bypassarr.jsonl` | 1 | — | 20 plain `https://example.com` requests (442 ms median, 790 ms p95, 20/20). |
| `2026-12-23-baseline-flaresolverr.jsonl` | 1 | — | 20 plain `https://example.com` requests (1,141 ms median, 1,277 ms p95, 20/20). |
| `2026-12-23-baseline-byparr.jsonl` | 1 | — | 20 plain `https://example.com` requests (2,934 ms median, 3,025 ms p95, 20/20). |
| `2026-12-23-fresh-bypassarr.jsonl` | 2 | 2/2 | Fresh-container public demos (6.37 s / 6.16 s). |
| `2026-12-23-fresh-byparr.jsonl` | 2 | 2/2 | Fresh-container public demos (10.05 s / 7.55 s). |
| `2026-12-23-fresh-flaresolverr.jsonl` | 2 | 2/2 | Fresh-container public demos (11.96 s / 11.90 s). |
| `2026-12-23-rendering-fresh.jsonl` | 9 | 9/9 | Local JS rendering comparison across Bypassarr, FlareSolverr, and Byparr (3 pages × 3 services). |
| `2026-12-23-readiness-fix.jsonl` | 6 | 6/6 | Post-readiness-fix demo runs (5.4–9.6 s across both demos, 3 attempts each). |
| `2026-12-26-burst.jsonl` | 8 | — | 30-request burst comparison (`1b2cfc3e78f2` vs `2e039f3f44ed`, unbound and `--cpuset 0,1`, 240 verified pages). |
| `2026-12-26-baseline-compare.jsonl` | 4 | — | 20-request `example.com` baseline: Bypassarr default (731 ms), Bypassarr `HTTP_PROBE_FIRST=true` (3.8 ms), GoAndBypassCloudflare `b1` (4.5 ms) and `b3` (4.0 ms). |

### `challenges/` (`bench/bench.ps1 -Challenges`)

| File | Records | Pass | Notes |
| --- | ---: | ---: | --- |
| [2026-12-26-local-public.jsonl](challenges/2026-12-26-local-public.jsonl) | 12 | 1 of 12 | Local builds against the current live ScrapingCourse demos: Bypassarr `674282aa313e` 0/6 (`js_timeout` ~57 s), GoAndBypassCloudflare `93fbcfb71167` 1/6 (`cf-antibot` 6.8 s; five `INCONCLUSIVE`). |
| [2026-12-21-suite-repeat3.jsonl](challenges/2026-12-21-suite-repeat3.jsonl) | 24 | 24 of 24 | Four services passed both demos three times each. The file omits build IDs. |
| [2026-12-20-release.jsonl](challenges/2026-12-20-release.jsonl) | 10 | 4/10 | Five images, two demos each. FlareSolverr and Byparr passed both. |
| [2026-12-20-recheck.jsonl](challenges/2026-12-20-recheck.jsonl) | 2 | 1/2 | Bypassarr `8ee164304613` passed the login demo. JavaScript timed out. All three JavaScript attempts passed the following day. |
| [2026-12-20-baseline.jsonl](challenges/2026-12-20-baseline.jsonl) | 2 | 0/2 | Earlier Bypassarr `bcd10addf544` timed out on both. |
| `2026-12-18-bypassarr-challenges.jsonl` | 2 | 2/2 | Initial Bypassarr demo run (`cloudflare-challenge`, `cf-antibot`). |
| `2026-12-18-bypassarr-challenges-latest.jsonl` | 2 | 2/2 | Fresh `bypassarr:latest` build after cache-read gate (`185fe9d`). |
| `2026-12-18-nodriver-challenges-compare.jsonl` | 12 | 12/12 | Repeat comparison run for `nodriver`. |
| `2026-12-18-zen-challenges.jsonl` | 12 | 11/12 | Repeat comparison run for Zendriver (deferred experiment). |
| `2026-12-19-cherrypick-challenges.jsonl` | 15 | 13/15 | Successive local builds; 7/7 on `/cloudflare-challenge`, 6/8 on `/login/cf-antibot`. |
| `2026-12-19-suite-challenges.jsonl` | 8 | 8/8 | Fresh cross-solver suite (`Bypassarr`, `Reclassified`, `Byparr`, `FlareSolverr`), 1 fresh container per solver/demo. |
| `2026-12-21-suite-repeat3.jsonl` | 24 | 24/24 | 3-round apples-to-apples cross-solver suite (`Bypassarr` avg 9.5 s, `Byparr` 9.7 s, `Reclassified` 11.8 s, `FlareSolverr` 12.2 s). |
| `2026-12-30-public-5rounds.jsonl` | 35 | 30/35 | Five rounds across seven sites (`c9999d0`). Five HTTP 522 errors were originally marked as passes. |

### `stacks/` (`bench/stack_bench.py --json`)

| File | Records | Pass | Stacks |
| --- | ---: | ---: | --- |
| `2026-12-18-stack-bench.jsonl` | 20 | 4/20 | `nodriver`, `zendriver` |
| `2026-12-18-stack-bench-rerun.jsonl` | 8 | 3/8 | `camoufox`, `patchright`, `webkit (playwright)`, `zendriver` |
| `2026-12-18-stack-bench-webkit.jsonl` | 2 | 0/2 | `webkit (playwright)` |
| `2026-12-18-lightpanda-fixed.jsonl` | 4 | 0/4 | `lightpanda (docker)` |
| `2026-12-19-http-clients.jsonl` | 30 | 0/30 | `urllib (plain)`, `curl_cffi`, `primp`, `tls-client`, `cloudscraper` (`--repeat 3`) |
| `2026-12-19-headed-browsers.jsonl` | 17 | 11/17 | `--headed --repeat 2`: `patchright` (4/4), `nodriver` (3/4), `zendriver` (2/4), `camoufox` (2/4), `scrapling` (SKIPPED) |

## Schemas

### `challenges/*.jsonl`

| Field | Meaning |
| --- | --- |
| `label` | Human-readable label for the tested solver/build |
| `demo` | Fixed demo page name (`cloudflare-challenge` or `cf-antibot`) |
| `url` | Target demo URL |
| `result` | `PASS` / `INCONCLUSIVE` / `ERROR` / etc. |
| `ms` | Wall-clock time in milliseconds |
| `httpStatus` | API HTTP status returned |
| `pageStatus` | Target page HTTP status |
| `reason` | Sanitized summary reason |
| `measuredAt` | ISO-8601 timestamp |

### `stacks/*.jsonl`

| Field | Meaning |
| --- | --- |
| `stack` | Fetcher name from `STACKS` in `bench/stack_bench.py` |
| `demo` | Fixed public demo page name |
| `run` | 1-based repetition index (`--repeat`) |
| `result` | `PASS` / `BLOCKED` / `INCONCLUSIVE` / `TIMEOUT` / `ERROR` |
| `ms` | Wall time for the fetch, including challenge wait |
| `httpStatus` | Page HTTP status seen by the fetcher (`0` when none) |
| `detail` | Fixed reason label or exception type only (sanitized) |

A `PASS` requires the demo page's own positive marker and no challenge interstitial indicator.
