# Cross-fork and related-project public-site benchmark · 2027-01-02

One fresh container per service, sequential runs on the same host, 7 saved public URLs, one request per site. Metrics: image disk size, cgroup idle/peak RAM, container CPU, and per-site solve result/time.

## Results

| Service | Kind | Language · Engine | Disk GB (GiB) | Idle MiB | Peak MiB | CPU s | Solved | Median pass | sc CF challenge | nowsecure.nl | nopecha CF | sc CF login | 2captcha Turnstile | sc Antibot | sannysoft |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Bypassarr (Python + Chrome) | fork | Python 3.13 · Chrome 159 / nodriver | 1.22 (1.13) | 385.8 | 1207.8 | 80.35 | 6/7 | 7.03s | PASS 7.4s | FAIL 19.8s (origin 522) | PASS 6.7s | PASS 6.4s | PASS 16.7s | PASS 7.4s | PASS 3.2s (30/31) |
| Bypassarr Camoufox (Python + Camoufox) | fork | Python 3.13 · Camoufox/Camoucat (Firefox) | 2.28 (2.13) | 598.2 | 1129.3 | 54.81 | 4/7 | 9.34s | FAIL 9.5s (partial/cf_clearance) | FAIL 20.2s (origin 522) | PASS 9.6s | PASS 9.1s | PASS 3.9s | PASS 10.0s | FAIL 2.8s (8/11) |
| Bypassarr-rs (Rust + Camoufox) | fork | Rust · Camoufox via Juggler (Firefox) | 1.44 (1.34) | 7.5 | 743.2 | 48.53 | 4/7 | 5.50s | FAIL 8.4s (partial/cf_clearance) | FAIL 20.9s (origin 522) | PASS 7.8s | FAIL 4.7s (partial/cf_clearance) | PASS 6.0s | PASS 5.0s | PASS 4.5s (28/31) |
| Bypassarr-rs Chrome (Rust + Chrome) | fork | Rust · Chrome via CDP | 1.27 (1.18) | 99.5 | 894.9 | 163.52 | 1/7 | 4.00s | FAIL 60.0s (504 timeout) | FAIL 20.5s (origin 522) | FAIL 57.2s (HTTP 502 [captcha_required]) | FAIL 60.1s (504 timeout) | FAIL 57.1s [no token; turnstile_unsolved] | FAIL 60.0s (504 timeout) | PASS 4.0s (25/31) |
| FlareSolverr (upstream) | related | Python · Chrome / undetected-chromedriver | 1.07 (1.00) | 394.8 | 1322.7 | 187.92 | 1/7 | 7.03s | FAIL 67.2s (HTTP 500 timeout) | FAIL 23.1s (origin 522) | FAIL 66.6s (HTTP 500 timeout) | FAIL 61.4s (HTTP 500 timeout) | FAIL 12.0s (no token) | FAIL 67.1s (HTTP 500 timeout) | PASS 7.0s (30/31) |
| Reclassified FlareSolverr | related | Python · Chrome / nodriver | 1.18 (1.10) | 65.1 | 924.1 | 139.97 | 3/7 | 12.99s | FAIL 60.9s (HTTP 500 timeout) | FAIL 21.3s (origin 522) | FAIL 60.8s (HTTP 500 timeout) | FAIL 2.2s (no marker) | PASS 15.7s | PASS 13.0s | PASS 3.7s (29/31) |
| Byparr | related | Python · Chromium / Invisible Playwright + playwright-captcha | 3.62 (3.38) | 304.6 | 1383.4 | 162.51 | 5/7 | 19.72s | PASS 19.7s | FAIL 23.6s (origin 522) | PASS 22.3s | PASS 19.7s | FAIL 10.0s (no token) | PASS 20.9s | PASS 6.0s (30/31) |
| GoAndBypassCloudflare | related | Go · Camoufox browser pool | 1.56 (1.45) | 426.9 | 900.3 | 40.09 | 5/7 | 5.30s | PASS 5.7s | FAIL 5.6s (empty page) | PASS 6.6s | PASS 5.3s | FAIL 2.5s (no token) | PASS 5.0s | PASS 3.4s (28/31) |
| Obscura-solverr | related | Rust · Obscura 1.1.0 headless engine | 0.26 (0.25) | 3.4 | 198.9 | 20.47 | 1/7 | 1.77s | FAIL 61.5s (solver error) | FAIL 19.4s (origin 522) | FAIL 61.1s (solver error) | FAIL 61.4s (solver error) | FAIL 60.7s (no token / solver error) | FAIL 60.7s (solver error) | PASS 1.8s (25/27) |

## Saved public sites (from `bench/results/challenges/2026-12-30-public-5rounds.jsonl`)

- `sc-cloudflare-challenge` — https://www.scrapingcourse.com/cloudflare-challenge
- `nowsecure.nl` — https://nowsecure.nl/
- `nopecha-cf-demo` — https://nopecha.com/demo/cloudflare
- `sc-cf-antibot` — https://www.scrapingcourse.com/login/cf-antibot
- `2captcha-turnstile` — https://2captcha.com/demo/cloudflare-turnstile (`tabs_till_verify: 1`)
- `sc-antibot-challenge` — https://www.scrapingcourse.com/antibot-challenge
- `bot.sannysoft.com` — https://bot.sannysoft.com/ (`waitInSeconds: 2`)

## Method and notes

- **Runtime:** Linux Docker containers limited to 2 CPUs, 3 GiB RAM, 1 GiB shared memory; one fresh container per service; services run sequentially. Client requests originate on the host on 2027-01-02 UTC against the 7 saved public URLs (one GET per site, `maxTimeout: 60000`, client timeout 80 s).
- **Caches:** disabled where configurable (Bypassarr/Bypassarr-camoufox: `COOKIE_CACHE_TTL=0`, `RESPONSE_CACHE_TTL=0`, `CLEARANCE_REPLAY=false`, `HTTP_PROBE_FIRST=false`, `TURNSTILE_CACHE_TTL=0`; Bypassarr-rs and Reclassified: cache TTLs 0; GoAndBypassCloudflare: `CF_CACHE_ENABLED=false`, `CF_BROWSERS=1`; rs-chrome: cache/TTL 0, `ALLOW_ALL_ORIGINS=true`).
- **PASS rule:** API status `ok` + `solution.status` 200 + no challenge/block marker + site-specific positive marker. `2captcha` Turnstile requires a Turnstile token (solution field or rendered hidden input value); `bot.sannysoft.com` requires at least 24 passed checks (render count shown in cell; the saved suite recorded 24/25).
- **Idle architecture:** Bypassarr, Bypassarr-camoufox and rs-chrome have a warm browser ready after `/ready`; Bypassarr-rs launches Camoufox lazily on the first request; FlareSolverr/Reclassified/Byparr/Obscura idle is the API process only (browsers start per request).
- **Idle MiB:** median of 5 cgroup v2 `memory.current` samples ~8–13 s after `/ready`/HTTP readiness (warm pools were allowed to become ready first). **Peak MiB:** cgroup v2 `memory.peak` high-water mark after the 7-site run (includes idle + browser startup + requests). **CPU s:** cgroup `cpu.stat` `usage_usec` delta over the 7-site run. Client container/host is outside the measured cgroup.
- **Disk size:** local Docker image size from `docker image inspect` (`Size` bytes); GB = 1e9 bytes, GiB = 2^30 bytes.
- **Median pass:** median of the per-site elapsed times that passed; services with few/no passes have a noisy or absent median — use the per-site cells.
- **nowsecure.nl:** origin currently returns HTTP 522 (Cloudflare origin timeout) on 2027-01-02; all services fail this site and its time is error latency, not solve speed.
- **Partial/cf_clearance:** Bypassarr Camoufox (sc CF challenge) and Bypassarr-rs (sc CF challenge, sc CF login) returned HTTP 200 with `cf_clearance` set but a truncated/head-only page lacking the expected final marker; classified FAIL by the marker rule.
- **Single pass per site on a shared host; public-site network behavior varies. Not a load test.**
- **Not benchmarked:** `lightpanda/browser:nightly` (Zig engine, 0.23 GB — browser/CDP engine, not a FlareSolverr/challenge-solver API) and `theyka/turnstile_solver:latest` (Python, 1.70 GB — XRDP desktop Turnstile Solver app, exposes port 3389/RDP, no HTTP solver API). `Bypassarr-clean:latest` is an older snapshot copy of Bypassarr and not a separate current fork.

### Image identities

- **Bypassarr (Python + Chrome)** — `bypassarr:latest` (`sha256:432ae9781292`, built 2027-01-01T16:02:43.92229463Z)
- **Bypassarr Camoufox (Python + Camoufox)** — `bypassarr-camoufox:perf` (`sha256:f4f46366dbb7`, built 2027-01-01T15:45:45.474004725Z)
- **Bypassarr-rs (Rust + Camoufox)** — `bypassarr-rs:latest` (`sha256:1db1823540ce`, built 2027-01-01T15:49:07.123443991Z)
- **Bypassarr-rs Chrome (Rust + Chrome)** — `bypassarr-rs-chrome:local` (`sha256:4ec7d641b225`, built 2027-01-01T23:51:45.839718836Z)
- **FlareSolverr (upstream)** — `flaresolverr/flaresolverr:latest` (`sha256:c80ae007ce2c`, built 2026-09-12T01:25:17.172725816Z)
- **Reclassified FlareSolverr** — `ghcr.io/reclassified/flaresolverr:latest` (`sha256:586e9790eb5b`, built 2026-12-08T00:37:19.651733325Z)
- **Byparr** — `ghcr.io/thephaseless/byparr:latest` (`sha256:c66fa161187b`, built 2026-11-05T16:18:19.619861335Z)
- **GoAndBypassCloudflare** — `ghcr.io/athuld/goandbypasscloudflare:latest` (`sha256:13ca1d0df6d5`, built 2026-12-29T11:30:48.61431681Z)
- **Obscura-solverr** — `ghcr.io/rhevin/obscura-solverr:latest` (`sha256:01f88428c639`, built 2026-08-25T09:33:23.390305666Z)

