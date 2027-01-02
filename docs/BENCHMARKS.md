# Bypassarr-rs-chrome Safe Fixture Benchmarks

## Scope

This report measures **ordinary local fixture renders only**. It uses the repository's offline fixtures (`tests/offline.py`) served on loopback inside disposable Docker containers with `--network none`. It makes **no public-network requests** and makes **no claims** about public challenge sites, anti-bot systems, CAPTCHA-protected pages, or third-party services.

Measurements are descriptive (not CI pass/fail thresholds). Correctness is enforced separately by fixture assertions in `tests/offline.py` / `tests/smoke.ps1`; this document records observed latency only.

## Run

- Run date (UTC): 2027-01-01
- Local image: `bypassarr-rs-chrome:local` (`sha256:4ec7d641b225920155cd774cacd975ee7a240e6cfc58694923b354ea8c62c43e`, created 2027-01-01T23:51:45Z)
- Service version / engine (from `/`): `version=0.1.0`, `engine=chrome-cdp-rust`
- Browser (from `/` userAgent): `HeadlessChrome/159.0.0.0` (`Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/159.0.0.0 Safari/537.36`)
- Runner: `tests/benchmark.ps1` (PowerShell) invoking `tests/offline.py --benchmark ...` via a Python sidecar
- Sidecar image: `python:3.13-slim`
- Samples per case: 30 measured samples
- Warm-up per case: 3 requests (discarded from median/p95)
- Timing: `time.perf_counter()` around each successful API request; non-200/malformed responses fail the case and are not counted as samples

## Docker / environment

Each benchmark mode ran one disposable service container with:

- `docker run -d --network none --cap-drop ALL --security-opt no-new-privileges --shm-size 1g --memory 1g --cpus 2`
- Sidecar: `docker run -i --rm --network container:<service-id> --cap-drop ALL --security-opt no-new-privileges --entrypoint python python:3.13-slim - --benchmark ...`
- The runner removed only the exact service container it started (`docker rm -f <id>` in `finally`); sidecar used `--rm`. No broad Docker cleanup.

Common service env:

- `RENDER_ORIGINS=http://127.0.0.1:9021`
- `ALLOW_PRIVATE_URLS=true`
- `CHROME_NO_SANDBOX=true`
- `PORT=8191`
- `WARM_POOL_SIZE=1`

Per-mode env:

| Mode | HTTP_PROBE_FIRST | RESPONSE_CACHE_TTL | Notes |
|---|---:|---:|---|
| browser | `false` | `0` | Chrome-rendered ordinary pages |
| probe | `true` | `0` | Plain HTTP probe eligible page |
| cache | `true` | `60` | Probe enabled + warm cache; fixture request count asserted unchanged after warm-up |

## Results (median / p95, milliseconds)

Values below are the emitted measurements from the final verification run (2027-01-01).

| Case | Mode | What it measures | Samples | Warm-up | Median (ms) | P95 (ms) |
|---|---|---|---:|---:|---:|---:|
| `browser_page` | browser | `/page` (JavaScript page, Chrome render) | 30 | 3 | 119.762 | 151.017 |
| `browser_redirect` | browser | `/redirect` (redirect then JavaScript page, Chrome render) | 30 | 3 | 126.262 | 154.793 |
| `probe_eligible` | probe | `/probe-final` (plain HTTP-probe eligible page) | 30 | 3 | 1.263 | 1.483 |
| `cache_hit` | cache | `/probe-cached` (eligible warm-cache hit) | 30 | 3 | 0.627 | 0.733 |

Cache correctness assertion (from the cache benchmark case): fixture `/probe-cached` request count remained `1` after warm-up filled the cache and during all 30 measured warm-cache hits (plus a final verification read).

## Methodology notes

- Each case uses the same sample/warm-up counts in a run (`--samples 30 --warm-up 3` by default).
- Warm-up requests are executed and validated but excluded from median/p95.
- Median uses `statistics.median`; p95 uses nearest-rank (`ceil(0.95 * n)` over sorted samples).
- The `browser` mode measures `/page` and `/redirect` with browser rendering forced (`HTTP_PROBE_FIRST=false`, `RESPONSE_CACHE_TTL=0`).
- The `probe` mode measures `/probe-final` with probe enabled and cache disabled (`HTTP_PROBE_FIRST=true`, `RESPONSE_CACHE_TTL=0`).
- The `cache` mode measures `/probe-cached` with probe enabled and cache enabled (`HTTP_PROBE_FIRST=true`, `RESPONSE_CACHE_TTL=60`); it asserts the fixture origin request count stops increasing after warm-up.
- No secrets, raw container logs, or public-site data are included in this report.

## Reproduce

```powershell
docker build -t bypassarr-rs-chrome:local .
.\tests\benchmark.ps1
# optional: .\tests\benchmark.ps1 -Samples 30 -Warmup 3 -PythonImage python:3.13-slim
```

The command starts disposable containers, runs only local fixture traffic, and removes the containers it created.