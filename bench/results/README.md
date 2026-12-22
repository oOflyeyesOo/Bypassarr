# Benchmark Results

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

### `challenges/` (`bench/bench.ps1 -Challenges`)

| File | Records | Pass | Notes |
| --- | ---: | ---: | --- |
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
