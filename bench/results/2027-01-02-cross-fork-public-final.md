# Cross-fork and related-project public-site benchmark (uncached + cached) · 2027-01-02

Final refresh after the challenge-flow speedups. One fresh container per service per mode, sequential runs, 6 saved public URLs, one request per site in uncached mode; cached/repeat mode runs one warm request followed immediately by a second identical request with cache defaults enabled. Metrics include image disk size, cgroup memory/CPU, per-site result/time, and cached/repeat timings.

## Summary

| Service | Kind | Language · Engine | Disk GB (GiB) | Uncached Solved | Uncached median | Cached Solved | Cached/repeat median | Cached speedup | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Bypassarr (Python + Chrome) | fork | Python 3.13 · Chrome 159 / nodriver | 1.22 (1.13) | 6/6 | 9.17s | 6/6 | 0.53s | 17.43x | caches disabled; warm pool=1 |
| Bypassarr Camoufox (Python + Camoufox) | fork | Python 3.13 · Camoufox/Camoucat (Firefox) | 2.28 (2.13) | 6/6 | 9.56s | 6/6 | 0.44s | 21.69x | caches disabled; warm pool=1 |
| Bypassarr-rs (Rust + Camoufox) | fork | Rust · Camoufox via Juggler (Firefox) | 1.44 (1.34) | 6/6 | 4.93s | 6/6 | 0.19s | 25.95x | caches disabled; browser/tab prewarmed at startup |
| Bypassarr-rs Chrome (Rust + Chrome) | fork | Rust · Chrome via CDP | 1.27 (1.18) | 6/6 | 7.08s | 6/6 | 0.05s | 153.89x | caches disabled; warm pool=1; all public origins allowed |
| TRAWL | related | TypeScript · Camoufox browser pool | 3.55 (3.30) | 4/6 | 6.22s | 4/6 | 1.07s | 5.82x | Camoufox pool=1; embedded Turnstile solving enabled for 2captcha |
| Solverr (Camoufox/Chrome) | related | Python · Camoufox + Chrome fallback | 3.10 (2.89) | 5/6 | 15.79s | 5/6 | 15.00s | 1.05x | automatic Camoufox/Chrome engine fallback; FlareSolverr /v1; passthrough response cache |
| FlareSolverr (upstream) | related | Python · Chrome / undetected-chromedriver | 1.07 (1.00) | 1/6 | 7.03s | — | — | — | fresh browser per request (upstream default) |
| Reclassified FlareSolverr | related | Python · Chrome / nodriver | 1.18 (1.10) | 3/6 | 12.99s | — | — | — | community FlareSolverr fork (nodriver); cookie cache disabled |
| Byparr | related | Python · Chromium / Invisible Playwright + playwright-captcha | 3.62 (3.38) | 5/6 | 19.72s | — | — | — | Playwright browser per request; GeoIP download at startup |
| GoAndBypassCloudflare | related | Go · Camoufox browser pool | 1.56 (1.45) | 5/6 | 5.30s | 4/6 | 0.01s | 883.83x | caches disabled; browser pool=1 |
| Obscura-solverr | related | Rust · Obscura 1.1.0 headless engine | 0.26 (0.25) | 1/6 | 1.77s | — | — | — | FlareSolverr API subcommand; stealth engine |

## Per-site results · uncached

| Service | Kind | Language · Engine | Disk GB (GiB) | Idle MiB | Peak MiB | CPU s | Solved | Median pass | sc CF challenge | nopecha CF | sc CF login | 2captcha Turnstile | sc Antibot | sannysoft |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Bypassarr (Python + Chrome) | fork | Python 3.13 · Chrome 159 / nodriver | 1.22 (1.13) | 683.8 | 1118.4 | 74.22 | 6/6 | 9.17s | PASS 10.0s | PASS 9.2s | PASS 9.0s | PASS 10.0s | PASS 9.2s | PASS 3.3s (30/31) |
| Bypassarr Camoufox (Python + Camoufox) | fork | Python 3.13 · Camoufox/Camoucat (Firefox) | 2.28 (2.13) | 524.8 | 1203.7 | 61.13 | 6/6 | 9.56s | PASS 10.3s | PASS 10.1s | PASS 9.0s | PASS 5.1s | PASS 10.3s | PASS 2.9s (28/31) |
| Bypassarr-rs (Rust + Camoufox) | fork | Rust · Camoufox via Juggler (Firefox) | 1.44 (1.34) | 305.4 | 898.3 | 32.54 | 6/6 | 4.93s | PASS 5.7s | PASS 13.1s | PASS 1.1s | PASS 5.9s | PASS 1.3s | PASS 4.1s (28/31) |
| Bypassarr-rs Chrome (Rust + Chrome) | fork | Rust · Chrome via CDP | 1.27 (1.18) | 236.5 | 570.1 | 64.04 | 6/6 | 7.08s | PASS 6.7s | PASS 7.0s | PASS 7.2s | PASS 9.7s | PASS 7.2s | PASS 2.9s (30/31) |
| TRAWL | related | TypeScript · Camoufox browser pool | 3.55 (3.30) | 379.0 | 2070.2 | 54.04 | 4/6 | 6.22s | PASS 26.1s | PASS 10.8s | PASS 1.6s | FAIL 0.5s (no token) | PASS 1.2s | FAIL 0.2s (0/8) |
| Solverr (Camoufox/Chrome) | related | Python · Camoufox + Chrome fallback | 3.10 (2.89) | 195.6 | 884.7 | 117.40 | 5/6 | 15.79s | PASS 15.8s | PASS 16.7s | PASS 15.0s | FAIL 23.7s (no token) | PASS 15.8s | PASS 8.0s (31/31) |
| FlareSolverr (upstream) | related | Python · Chrome / undetected-chromedriver | 1.07 (1.00) | 394.8 | 1322.7 | 187.92 | 1/6 | 7.03s | FAIL 67.2s (HTTP 500 timeout) | FAIL 66.6s (HTTP 500 timeout) | FAIL 61.4s (HTTP 500 timeout) | FAIL 12.0s (no token) | FAIL 67.1s (HTTP 500 timeout) | PASS 7.0s (30/31) |
| Reclassified FlareSolverr | related | Python · Chrome / nodriver | 1.18 (1.10) | 65.1 | 924.1 | 139.97 | 3/6 | 12.99s | FAIL 60.9s (HTTP 500 timeout) | FAIL 60.8s (HTTP 500 timeout) | FAIL 2.2s (no marker) | PASS 15.7s | PASS 13.0s | PASS 3.7s (29/31) |
| Byparr | related | Python · Chromium / Invisible Playwright + playwright-captcha | 3.62 (3.38) | 304.6 | 1383.4 | 162.51 | 5/6 | 19.72s | PASS 19.7s | PASS 22.3s | PASS 19.7s | FAIL 10.0s (no token) | PASS 20.9s | PASS 6.0s (30/31) |
| GoAndBypassCloudflare | related | Go · Camoufox browser pool | 1.56 (1.45) | 426.9 | 900.3 | 40.09 | 5/6 | 5.30s | PASS 5.7s | PASS 6.6s | PASS 5.3s | FAIL 2.5s (no token) | PASS 5.0s | PASS 3.4s (28/31) |
| Obscura-solverr | related | Rust · Obscura 1.1.0 headless engine | 0.26 (0.25) | 3.4 | 198.9 | 20.47 | 1/6 | 1.77s | FAIL 61.5s (solver error) | FAIL 61.1s (solver error) | FAIL 61.4s (solver error) | FAIL 60.7s (no token / solver error) | FAIL 60.7s (solver error) | PASS 1.8s (25/27) |

## Per-site results · cached/repeat

Timings below are the second identical request in the same container after one warm request; `[cache]` marks a response/message indicating a cache hit, `[repeat]` marks no explicit cache-hit signal. Services without a cache configuration are omitted.

| Service | Kind | Language · Engine | Disk GB (GiB) | Cached Solved | Cached median | sc CF challenge | nopecha CF | sc CF login | 2captcha Turnstile | sc Antibot | sannysoft |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Bypassarr (Python + Chrome) | fork | Python 3.13 · Chrome 159 / nodriver | 1.22 (1.13) | 6/6 | 0.53s | PASS 0.5s [cache] | PASS 0.6s [cache] | PASS 0.2s [cache] | PASS 6.2s [repeat] | PASS 0.2s [cache] | PASS 2.6s (30/31) [repeat] |
| Bypassarr Camoufox (Python + Camoufox) | fork | Python 3.13 · Camoufox/Camoucat (Firefox) | 2.28 (2.13) | 6/6 | 0.44s | PASS 0.3s [cache] | PASS 0.6s [cache] | PASS 0.1s [cache] | PASS 5.8s [repeat] | PASS 0.2s [cache] | PASS 2.8s (28/31) [repeat] |
| Bypassarr-rs (Rust + Camoufox) | fork | Rust · Camoufox via Juggler (Firefox) | 1.44 (1.34) | 6/6 | 0.19s | PASS 0.2s [cache] | PASS 0.7s [cache] | PASS 0.1s [cache] | PASS 0.1s [repeat] | PASS 0.1s [cache] | PASS 2.9s (28/31) [repeat] |
| Bypassarr-rs Chrome (Rust + Chrome) | fork | Rust · Chrome via CDP | 1.27 (1.18) | 6/6 | 0.05s | PASS 0.0s [cache] | PASS 0.1s [cache] | PASS 0.0s [cache] | PASS 11.5s [repeat] | PASS 0.0s [cache] | PASS 2.5s (30/31) [repeat] |
| TRAWL | related | TypeScript · Camoufox browser pool | 3.55 (3.30) | 4/6 | 1.07s | PASS 1.4s [repeat] | PASS 0.6s [repeat] | PASS 1.1s [repeat] | FAIL 0.3s (no token) | PASS 1.0s [repeat] | FAIL 0.1s (0/8) |
| Solverr (Camoufox/Chrome) | related | Python · Camoufox + Chrome fallback | 3.10 (2.89) | 5/6 | 15.00s | PASS 14.9s [repeat] | PASS 15.6s [repeat] | PASS 15.0s [repeat] | FAIL 27.6s (no token) | PASS 25.4s [repeat] | PASS 7.6s (31/31) [repeat] |
| GoAndBypassCloudflare | related | Go · Camoufox browser pool | 1.56 (1.45) | 4/6 | 0.01s | PASS 0.0s [repeat] | PASS 0.0s [repeat] | PASS 0.0s [repeat] | FAIL 0.0s (no token) | PASS 0.0s [repeat] | FAIL 2.4s (0/8) |

## Saved public sites (from `bench/results/challenges/2026-12-30-public-5rounds.jsonl`)

- `sc-cloudflare-challenge` — https://www.scrapingcourse.com/cloudflare-challenge
- `nopecha-cf-demo` — https://nopecha.com/demo/cloudflare
- `sc-cf-antibot` — https://www.scrapingcourse.com/login/cf-antibot
- `2captcha-turnstile` — https://2captcha.com/demo/cloudflare-turnstile (`tabs_till_verify: 1`)
- `sc-antibot-challenge` — https://www.scrapingcourse.com/antibot-challenge
- `bot.sannysoft.com` — https://bot.sannysoft.com/ (`waitInSeconds: 2`)

## Method and notes

- **Runtime:** Linux Docker containers limited to 2 CPUs, 3 GiB RAM, 1 GiB shared memory; one fresh container per service per mode; services run sequentially. Client requests originate on the host on 2027-01-02 UTC against the 6 saved public URLs (one GET per site in uncached mode, `maxTimeout: 60000`, client timeout 80 s).
- **Uncached mode:** caches disabled where configurable (Bypassarr/Bypassarr-camoufox: `COOKIE_CACHE_TTL=0`, `RESPONSE_CACHE_TTL=0`, `CLEARANCE_REPLAY=false`, `HTTP_PROBE_FIRST=false`, `TURNSTILE_CACHE_TTL=0`; Bypassarr-rs and Reclassified: cache TTLs 0; GoAndBypassCloudflare: `CF_CACHE_ENABLED=false`, `CF_BROWSERS=1`; rs-chrome: cache/TTL 0, `ALLOW_ALL_ORIGINS=true`).
- **Cached/repeat mode:** fresh container with each service's default cache configuration enabled (no cache-disable variables). For each site the harness sends a warm request, then an identical second request; the cached table reports the second request's result and time. Warm request timings (`warmMs`) are preserved in the JSONL. `[cache]` means the JSON response `message` indicated a cache hit (`cached`, `served from cache`); otherwise a passing cell is marked `[repeat]`. Solverr was measured with its default `PASSTHROUGH_CACHE_TTL`; TRAWL's repeat path reuses its warm pool/session cache without an explicit cache-hit message.
- **PASS rule:** API status `ok` + `solution.status` 200 + no challenge/block marker + site-specific positive marker. `2captcha` Turnstile requires a Turnstile token (solution field or rendered hidden input value); `bot.sannysoft.com` requires at least 24 passed checks (render count shown in cell).
- **Idle architecture:** Bypassarr, Bypassarr-camoufox, Bypassarr-rs Chrome, TRAWL and Solverr keep warm browser/process state; Bypassarr-rs now warms Camoufox and a reusable tab during startup; FlareSolverr/Reclassified/Byparr/Obscura idle is the API process only (browsers start per request).
- **Idle MiB:** median of 5 cgroup v2 `memory.current` samples ~8–13 s after `/ready`/HTTP readiness. **Peak MiB:** cgroup v2 `memory.peak` high-water mark after the site run. **CPU s:** cgroup `cpu.stat` `usage_usec` delta over the site run. Cached mode CPU/peak include the warm request plus the cached/repeat request.
- **Disk size:** local Docker image size from `docker image inspect` (`Size` bytes); GB = 1e9 bytes, GiB = 2^30 bytes.
- **Speedups and 2captcha:** Python Chrome now uses a cached URL-policy fast path and blocks non-challenge image/font/media requests during the embedded Turnstile path, cutting the 2captcha host-page DCL stall; Python Camoufox bounds Turnstile locator calls and shortens click/poll cooldowns; Rust Camoufox prewarms its browser/tab and tightens detection/click polling; Rust Chrome adds a navigated-frame-tree checkbox lookup and trims click delays. All four forks pass all 6 sites.
- **New Camoufox-based projects:** TRAWL, Solverr (Camoufox/Chrome) are included as related-project rows (TRAWL ran with `solveEmbeddedCaptchas: true` for the 2captcha site).
- **Single pass per site on a shared host; public-site network behavior varies. Not a load test.**
- **Not benchmarked:** `lightpanda/browser:nightly` (browser/CDP engine, not a solver API) and `theyka/turnstile_solver:latest` (XRDP desktop Turnstile Solver app, no HTTP solver API). `Bypassarr-clean:latest` is an older snapshot copy of Bypassarr.

### Image identities

- **Bypassarr (Python + Chrome)** — `bypassarr:latest` (`sha256:b8fe737ea839`, built 2027-01-02T07:04:50.036728053Z)
- **Bypassarr Camoufox (Python + Camoufox)** — `bypassarr-camoufox:perf` (`sha256:eee5eb80f233`, built 2027-01-02T08:33:48.19579804Z)
- **Bypassarr-rs (Rust + Camoufox)** — `bypassarr-rs:latest` (`sha256:91cda58b1643`, built 2027-01-02T08:00:05.171635496Z)
- **Bypassarr-rs Chrome (Rust + Chrome)** — `bypassarr-rs-chrome:local` (`sha256:a0254233004d`, built 2027-01-02T08:34:05.902224742Z)
- **TRAWL** — `ghcr.io/germondai/trawl:2.1.0` (`sha256:d7fedd0172e3`, built 2026-12-30T18:51:15.441349597Z)
- **Solverr (Camoufox/Chrome)** — `ghcr.io/unseensnick/solverr:latest` (`sha256:302c396f081e`, built 2026-12-31T14:54:34.23466832Z)
- **FlareSolverr (upstream)** — `flaresolverr/flaresolverr:latest` (`sha256:c80ae007ce2c`, built 2026-09-12T01:25:17.172725816Z)
- **Reclassified FlareSolverr** — `ghcr.io/reclassified/flaresolverr:latest` (`sha256:586e9790eb5b`, built 2026-12-08T00:37:19.651733325Z)
- **Byparr** — `ghcr.io/thephaseless/byparr:latest` (`sha256:c66fa161187b`, built 2026-11-05T16:18:19.619861335Z)
- **GoAndBypassCloudflare** — `ghcr.io/athuld/goandbypasscloudflare:latest` (`sha256:13ca1d0df6d5`, built 2026-12-29T11:30:48.61431681Z)
- **Obscura-solverr** — `ghcr.io/rhevin/obscura-solverr:latest` (`sha256:01f88428c639`, built 2026-08-25T09:33:23.390305666Z)

