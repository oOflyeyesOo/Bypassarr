# Bypassarr

**A FlareSolverr-compatible browser service for Prowlarr and AIOStreams.** Bypassarr accepts the FlareSolverr `/v1` request format and renders pages in a real browser, so existing clients can fetch pages that sit behind Cloudflare challenges without changes on the client side.

![Bypassarr banner: Prowlarr and AIOStreams requests passing through a Cloudflare shield into a real browser](resources/bypassarr-banner.svg)

- **Default edition:** `main` (Python 3.13 + nodriver + Google Chrome), published as `ghcr.io/ooflyeyesoo/bypassarr`.
- **Other editions:** three further branches explore a Firefox engine and two Rust implementations. See [Branches and editions](#branches-and-editions).
- **Compatibility:** Prowlarr connects through its FlareSolverr indexer proxy. AIOStreams connects through Prowlarr or through a FlareSolverr base URL. Both use the `/v1` API.

## Contents

- [Branches and editions](#branches-and-editions)
- [Performance](#performance)
- [Quick start](#quick-start)
- [Connect Prowlarr](#connect-prowlarr)
- [Connect AIOStreams](#connect-aiostreams)
- [Stats dashboard](#stats-dashboard)
- [Settings](#settings)
- [Safety basics](#safety-basics)
- [Troubleshooting](#troubleshooting)
- [API quick start](#api-quick-start)
- [Ecosystem comparison](#ecosystem-comparison)
- [Documentation](#documentation)
- [License and credits](#license-and-credits)

## Branches and editions

All four editions live in [`oOflyeyesOo/Bypassarr`](https://github.com/oOflyeyesOo/Bypassarr). Image sizes come from `docker image inspect`; GB is decimal (1e9 bytes) and GiB is binary (1024^3 bytes).

| Branch | Stack | Browser engine | HTTP endpoints | Architectures | Disk GB (GiB) | Notes |
| --- | --- | --- | --- | --- | ---: | --- |
| [`main`](https://github.com/oOflyeyesOo/Bypassarr/tree/main) | Python 3.13, Bottle + Waitress, nodriver | Google Chrome Stable (amd64) / Chromium (arm64) under Xvfb | `/`, `/health`, `/ready`, `/stats`, `/v1` | amd64, arm64 | 1.22 (1.13) | Default edition and the published image. Full Cloudflare and Turnstile challenge flow, sessions, warm pool, caches, optional CAPTCHA solver. |
| [`camoufox-port`](https://github.com/oOflyeyesOo/Bypassarr/tree/camoufox-port) | Python 3.13, Bottle + Waitress, `camoucat[geoip]==0.5.12` | Camoucat (Firefox) | `/`, `/health`, `/ready`, `/stats`, `/v1`, `/metrics` (opt-in) | amd64 only | 2.28 (2.13) | Firefox-engine port of the Python service. Sessions, warm pool, HTTP probe, caches, Prometheus metrics. |
| [`rs-camoufox`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-camoufox) | Rust 2021, Axum + Tokio, `camoufox-juggler` 0.11 | Camoufox (Firefox) over a direct Juggler pipe | `/`, `/health`, `/v1` (`request.get`; `sessions.list` returns an empty list) | amd64 | 1.44 (1.34) | Minimal Rust Firefox build with no Python or Node.js runtime. No sessions, `/ready`, `/stats` or `/metrics`. The branch has no README of its own. |
| [`rs-chrome`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-chrome) | Rust 2021, Axum + Tokio | Google Chrome Stable (amd64) / Chromium (arm64) over CDP pipes | `/`, `/health`, `/ready`, `/stats`, `/v1`, `/metrics` (separate port, opt-in) | amd64, arm64 | 1.27 (1.18) | Rust Chrome renderer with sessions, POST, headers/cookies, screenshots, a warm pool, response cache, HTTP probe, API token, readiness/stats/metrics endpoints, and Cloudflare/Turnstile challenge solving (`tabs_till_verify`, optional external CAPTCHA solver). Requires an explicit origin allowlist. |

Notes:

- `main` is the default choice for Prowlarr and AIOStreams. Choose another branch only if you want its engine or footprint.
- All four editions include Turnstile click handling; `main`, `camoufox-port` and `rs-chrome` also support optional external CAPTCHA solver configuration. Keep `RENDER_ORIGINS` restricted to the sites you expect to fetch; allowlisting `https://challenges.cloudflare.com` for subresources is handled internally.
- `rs-camoufox` runs its Turnstile click path when `tabs_till_verify` is set in the request.

Clone a specific branch:

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git                                # main
git clone -b camoufox-port https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-camoufox
git clone -b rs-camoufox   https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-rs
git clone -b rs-chrome     https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-rs-chrome
```

## Performance

All numbers below come from the repository's own benchmark records. They are local loopback or single-run measurements on a shared host, not load tests or guarantees for any particular site. Full methodology and raw logs are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

### Headline numbers (published v3.9.3 image, `main`)

| Measurement | Result |
| --- | --- |
| Fastest request with a reused browser session | 41 ms |
| Median request with a reused session (10 samples) | 43 ms, against 866 ms when a fresh browser is launched per request |
| Four concurrent sessions | 200 of 200 correct pages at 13.94 requests per second |
| Two-hour stability run (release candidate) | 10,000 of 10,000 pages verified |

### Local JavaScript rendering: main against other services

Median of three requests per page, in milliseconds, including browser startup. Services ran one at a time with Docker networking disabled, 2 CPUs, 3 GiB RAM and 1 GiB shared memory. Source: [docs/BENCHMARKS.md](docs/BENCHMARKS.md) and `bench/results/2026-12-23-rendering-fresh.jsonl`.

| Service | Render on load | Delayed update | Delayed redirect | Verified |
| :--- | ---: | ---: | ---: | ---: |
| **Bypassarr (`main`)** | **320 ms** | **2,287 ms** | **1,301 ms** | 9 of 9 |
| FlareSolverr (latest) | 2,222 ms | 3,196 ms | 3,260 ms | 9 of 9 |
| Byparr (latest) | 2,138 ms | 2,700 ms | 2,980 ms | 9 of 9 |

The delayed tests requested a one-second wait. The Bypassarr run used `ALLOW_PRIVATE_URLS=true` because the fixtures are served on loopback.

### Local rendering across editions

Each row is one image, run alone with 2 CPUs, 3 GiB RAM and 1 GiB shared memory, against loopback fixtures with 300 measured requests. The Rust runs disabled HTTP probing and clearance replay. Source: [bench/results/rust-comparison.md](bench/results/rust-comparison.md).

| Build | Median (ms) | p95 (ms) | CPU ms per request | Median RAM (MiB) |
| --- | ---: | ---: | ---: | ---: |
| `rs-chrome` (optimized build) | 313 | 460 | 659 | 113 |
| `rs-chrome` (earlier build) | 392 | 605 | 803 | 134 |
| `main` (Python + Chrome) | 488 | 840 | 1,020 | 707 |
| `camoufox-port` (Python + Camoucat) | 460 | 1,839 | 1,064 | 787 |
| `rs-camoufox` (Rust + Camoufox) | 1,388 | 1,673 | 943 | 361 |

These are rendering-only fixtures. They do not test anti-bot or CAPTCHA behaviour, and they should not be read as a language-level comparison because the browser and feature sets differ.

### Public sites: four-fork benchmark, uncached and cached (2027-01-02)

One fresh container per service per mode, run sequentially, 6 saved public challenge pages, `maxTimeout` 60 s. Uncached mode disables caches and sends one request per site; cached/repeat mode enables each service's default cache settings, sends one warm request per site, then immediately repeats the identical request and reports the second request's time. All four forks passed all six sites in both modes. The table shows the median elapsed time across the sites each fork passed.

| Fork | Sites passed | Uncached median | Cached/repeat median | Cached speedup | Disk GB (GiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `main` (Python + Chrome) | 6 of 6 | 9.17 s | 0.53 s | 17.4× | 1.22 (1.13) |
| `camoufox-port` (Python + Camoufox) | 6 of 6 | 9.56 s | 0.44 s | 21.7× | 2.28 (2.13) |
| `rs-camoufox` (Rust + Camoufox) | 6 of 6 | 4.93 s | 0.19 s | 25.9× | 1.44 (1.34) |
| `rs-chrome` (Rust + Chrome) | 6 of 6 | 7.08 s | 0.05 s | 153.9× | 1.27 (1.18) |

Per-site details (including 2captcha Turnstile, idle/peak memory, CPU time and image identities), the cached/repeat table, and two additional Camoufox-based projects measured in the same run (TRAWL 4/6 and Solverr 5/6) are in [bench/results/2027-01-02-cross-fork-public-final.md](bench/results/2027-01-02-cross-fork-public-final.md). Public-site results vary with network conditions and site behaviour. Treat one run as a snapshot; the cached median is dominated by cache-hit sites while slow sites such as sannysoft and 2captcha still run a browser.

## Quick start

The default edition is `main`. Pick one of the two options below.

### Option 1: `docker run`

Starts the published image with shared memory for Chrome (`--shm-size 1g`), bound to loopback only:

```bash
docker run -d --name bypassarr \
  --shm-size 1g --stop-timeout 35 --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8191:8191 \
  -v bypassarr-config:/config \
  --restart unless-stopped \
  ghcr.io/ooflyeyesoo/bypassarr:latest
```

### Option 2: Docker Compose

```yaml
services:
  bypassarr:
    image: ghcr.io/ooflyeyesoo/bypassarr:latest
    container_name: bypassarr
    restart: unless-stopped
    stop_grace_period: 35s
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    shm_size: 1gb
    ports:
      - "127.0.0.1:8191:8191"
    volumes:
      - bypassarr-config:/config

volumes:
  bypassarr-config:
```

To build from source instead, clone `main`, optionally copy `.env.example` to `.env`, and run `docker compose up -d --build`.

### Other branches

Build each branch from its own checkout. Tags below are local names.

```bash
# camoufox-port (amd64 only)
cd bypassarr-camoufox && docker build -t bypassarr-camoufox:local .

# rs-chrome: requires an explicit origin allowlist (see the branch README)
cd bypassarr-rs-chrome && RENDER_ORIGINS=https://example.org docker compose up -d --build
```

`rs-chrome` publishes on `127.0.0.1:8193` by default (`CHROME_PORT` changes it) and refuses to start without `RENDER_ORIGINS` or `ALLOW_ALL_ORIGINS=true`.

### Which URL should clients use?

- From your own computer (browser or curl): `http://127.0.0.1:8191`
- From another container on the same user-defined Docker network: `http://bypassarr:8191` (the Compose service name)

Open `http://127.0.0.1:8191/stats` for request counts, cache hits and recent failures.

## Connect Prowlarr

1. In Prowlarr, go to **Settings > Indexer Proxies > + > FlareSolverr**.
2. Set **Host** to `http://bypassarr:8191` (shared Docker network) or `http://127.0.0.1:8191` (host networking).
3. Add a **Tag**, such as `bypassarr`. Prowlarr only uses a proxy on indexers that carry the same tag.
4. Apply that tag to each indexer that should route through Bypassarr.

`BYPASSARR_API_TOKEN` is unset by default so that Prowlarr and AIOStreams work without extra configuration (see the comment in [.env.example](.env.example)). Set it only if your client can send a bearer token or `X-API-Key` header.

## Connect AIOStreams

For AIOStreams stacks that use Prowlarr, configure the FlareSolverr indexer proxy inside Prowlarr as described above. For AIOStreams setups that set a FlareSolverr URL directly, use the base URL without `/v1`:

- Shared Docker network: `http://bypassarr:8191`
- Shared host network: `http://127.0.0.1:8191`

## Stats dashboard

Open [http://127.0.0.1:8191/stats](http://127.0.0.1:8191/stats) for request counts, cache hits, active browsers, uptime and recent failures. Use `GET /stats?format=json` for the same data as JSON. The dashboard can show target hostnames, so keep it private or set `BYPASSARR_API_TOKEN`.

![Bypassarr stats dashboard with request counts and cache hits](resources/stats-dashboard.png)

## Settings

Defaults suit most installs. Set variables with `docker run -e`, Compose `environment:`, or a `.env` file. [.env.example](.env.example) lists them all with comments. The tables below describe `main`; other branches use their own variable names, which their READMEs document.

### Network and access

| Setting | Default | Purpose |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address and port published by `compose.yaml`. Bind `0.0.0.0` only on a trusted LAN. |
| `BYPASSARR_API_TOKEN` | *(unset)* | Optional bearer token or `X-API-Key` protecting `/v1` and `/stats`. `/health` and `/ready` stay open. |
| `ALLOW_PRIVATE_URLS` | `false` | Allow loopback, private and metadata targets. Enable only for trusted internal targets. |
| `IGNORE_CERTIFICATE_ERRORS` | `false` | Disable browser TLS verification. Prefer installing a trusted CA. |
| `WAITRESS_THREADS` | `max(16, MAX_CONCURRENT_SOLVES * 4)` | HTTP worker threads, so busy solves do not block `/health`, `/ready` or `/stats`. |

### Browser and warm pool

| Setting | Default | Purpose |
| --- | --- | --- |
| `HEADLESS` | `true` | Run Chrome headless. |
| `DISABLE_MEDIA` | `false` | Block media loading (images, CSS, fonts) to save bandwidth and time. |
| `WARM_BROWSER` / `WARM_POOL_SIZE` | `true` / `1` | Keep warm browser processes ready; each request gets a fresh isolated context. |
| `WARM_POOL_RECYCLE_USES` / `WARM_POOL_RECYCLE_SECONDS` / `WARM_POOL_IDLE_TIMEOUT` | `0` / `0` / `0` | Recycling limits that curb long-lived memory growth (`0` disables). |
| `WARM_POOL_PREWARM_USES` | `0` | Start a replacement browser this many uses before the recycle limit. Holds memory for two browsers while it runs. |
| `MAX_CONCURRENT_SOLVES` | auto (by CPU count) | Maximum concurrent browser tasks (`0` disables the limit). Raise it only with spare CPU and RAM. |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge is solved before reading the page. |

### Sessions

| Setting | Default | Purpose |
| --- | --- | --- |
| `MAX_SESSIONS` | `8` | Maximum persistent sessions, including browsers still starting (`0` disables). |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Close inactive sessions after this many seconds (`0` disables). Busy sessions are skipped. |
| `SESSION_MAX_MEMORY_MB` | `2048` | On Linux, restart a session browser whose process tree exceeds this RAM (`0` disables). |

### Caching and HTTP probe

| Setting | Default | Purpose |
| --- | --- | --- |
| `HTTP_PROBE_FIRST` | `false` | Try a plain `curl_cffi` HTTP request before starting Chrome. Pages with no challenge markers are served without a browser. |
| `HTTP_PROBE_TIMEOUT` | `10` | Seconds allowed for the HTTP probe. |
| `PROBE_MAX_BODY_BYTES` | `MAX_RESPONSE_CACHE_BODY_BYTES` (3 MiB) | Body size limit for the probe. Oversized bodies are rejected, not truncated. |
| `CLEARANCE_REPLAY` | `true` | Reuse cached same-origin `cf_clearance` cookies for eligible anonymous GETs. Turning it off also disables replay inside `HTTP_PROBE_FIRST`. |
| `COOKIE_CACHE_TTL` / `COOKIE_CACHE_FILE` | `1800` / *(unset)* | Origin-scoped cookie cache lifetime (`0` disables) and optional JSON persistence path, e.g. `/config/cookie_cache.json`. |
| `RESPONSE_CACHE_TTL` | `1740` | Lifetime of the anonymous GET response cache (`0` disables). |
| `MAX_RESPONSE_CACHE_ENTRIES` / `MAX_RESPONSE_CACHE_BODY_BYTES` | `256` / `3145728` | Entry cap and per-response size cap for the response cache. |
| `TURNSTILE_CACHE_TTL` / `TURNSTILE_CACHE_MAX_ENTRIES` | `240` / `256` | Lifetime and entry cap for the anonymous Turnstile token cache (`0` TTL disables). |

### CAPTCHA and proxy

| Setting | Default | Purpose |
| --- | --- | --- |
| `CAPTCHA_SOLVER` | `none` | External solver fallback: `none`, `capsolver` or `twocaptcha`. |
| `CAPTCHA_API_KEY` / `CAPTCHA_API_URL` | *(unset)* / `https://2captcha.com` | Provider key and base URL. The URL can point to a self-hosted 2captcha-compatible service. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(unset)* | Default outbound proxy. Individual requests can override it. |

### Logging and metrics

| Setting | Default | Purpose |
| --- | --- | --- |
| `LOG_LEVEL` | `info` | Set to `debug` only while troubleshooting. |
| `LOG_FILE` | *(unset)* | Write logs to this path in addition to stdout. |
| `LOG_HTML` | `false` | Log rendered HTML. Keep off outside debugging. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_HOST` / `PROMETHEUS_PORT` | `false` / `127.0.0.1` / `8192` | Expose Prometheus metrics at `/metrics` on the given address. |
| `TZ` | `UTC` | Timezone for log timestamps. |

### Example fast-mode preset

```env
HTTP_PROBE_FIRST=true
WARM_POOL_SIZE=2
COOKIE_CACHE_FILE=/config/cookie_cache.json
DISABLE_MEDIA=true
```

## Safety basics

- **Keep the port private.** Publish only on `127.0.0.1` or an internal Docker network. Set `BYPASSARR_API_TOKEN` if other hosts must reach it.
- **Private and metadata targets are blocked by default.** Loopback, private and cloud-metadata addresses are rejected unless `ALLOW_PRIVATE_URLS=true`.
- **Add network-level egress rules.** DNS can change between validation and connection, so keep internal subnets and metadata endpoints unreachable from the container.
- **Keep secrets out of Git.** Store proxy and API keys in `.env`, which is gitignored. Do not leave `LOG_HTML=true` or `LOG_LEVEL=debug` on permanently.

## Troubleshooting

- **Prowlarr cannot connect.** Inside a container, `127.0.0.1` means that container itself. Use `http://bypassarr:8191` on a shared Docker network.
- **Browser crashes or fails to start.** Confirm `--shm-size 1g` (`shm_size: 1gb` in Compose) is set, then check `docker logs bypassarr`.
- **Port 8191 is already in use.** Change the host-side port (`-p 127.0.0.1:8195:8191`) or set `BYPASSARR_PORT=8195`.
- **Requests queue slowly.** Raise `MAX_CONCURRENT_SOLVES` only if the host has spare CPU and RAM.
- **Intermittent delays on a 2-CPU limit.** See [docs/CPU-BENCHMARKS.md](docs/CPU-BENCHMARKS.md) for CPU placement measurements and an optional Compose override.
- **A challenge fails with a classified error.** Check `/stats` for the failure reason. The reason is reported instead of a generic timeout.

## API quick start

```bash
curl -s -X POST http://127.0.0.1:8191/v1 \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

| Endpoint | Purpose |
| --- | --- |
| `POST /v1` | FlareSolverr-compatible command API (`request.get`, `request.post`, and session commands on `main`). |
| `GET /health` | Liveness check, returns `{"status": "ok"}`. |
| `GET /ready` | Readiness (concurrency, warm pool) without launching a browser. Returns 503 when not ready. |
| `GET /stats` | HTML dashboard. Add `?format=json` for JSON. Protected when `BYPASSARR_API_TOKEN` is set. |
| `GET /` | Version and detected browser user agent. |
| `GET :8192/metrics` | Prometheus metrics, when `PROMETHEUS_ENABLED=true`. |

Run the offline unit tests on `main` (Python 3.13):

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r test-requirements.txt
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
```

Windows PowerShell:

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r test-requirements.txt
$env:PYTHONPATH = 'src'
.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

## Ecosystem comparison

[docs/TOOL-COMPARISON.md](docs/TOOL-COMPARISON.md) compares the four editions with the local container images and external FlareSolverr-style projects that were measured or surveyed. The same data is in [docs/tool-comparison.csv](docs/tool-comparison.csv), which renders as a searchable table on GitHub. Disk sizes and GitHub metadata in those files come from local `docker image inspect` and GitHub API snapshots taken on 2027-01-01. Anti-bot pass rates are kept in the benchmark files, not the comparison tables.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | Benchmark methodology, historical runs and raw log links |
| [bench/results/2027-01-02-cross-fork-public-final.md](bench/results/2027-01-02-cross-fork-public-final.md) | Four-fork public-site benchmark (uncached + cached) with TRAWL and Solverr, 2027-01-02 |
| [bench/results/2027-01-02-cross-fork-public-fixed.md](bench/results/2027-01-02-cross-fork-public-fixed.md) | Earlier four-fork uncached snapshot, 2027-01-02 |
| [bench/results/README.md](bench/results/README.md) | Index of raw benchmark results |
| [bench/results/rust-comparison.md](bench/results/rust-comparison.md) | Local rendering comparison across editions |
| [docs/TOOL-COMPARISON.md](docs/TOOL-COMPARISON.md) and [docs/tool-comparison.csv](docs/tool-comparison.csv) | Edition and ecosystem comparison tables |
| [docs/RELATED-PROJECTS.md](docs/RELATED-PROJECTS.md) | Earlier repository evaluation notes |
| [docs/TESTING.md](docs/TESTING.md) | Offline test inventory and Docker smoke checks |
| [docs/RELEASE.md](docs/RELEASE.md) | Release process, rollback and sizing notes |
| [docs/10K-SOAK.md](docs/10K-SOAK.md), [docs/SERIAL-SOAK.md](docs/SERIAL-SOAK.md), [docs/MEMORY-SOAK.md](docs/MEMORY-SOAK.md), [docs/EXTENDED-MEMORY.md](docs/EXTENDED-MEMORY.md) | Long-running stability and memory measurements |
| [docs/CPU-BENCHMARKS.md](docs/CPU-BENCHMARKS.md), [docs/CONTEXT-BENCHMARKS.md](docs/CONTEXT-BENCHMARKS.md) | CPU placement and browser-context overhead |
| [docs/WINDOW-REUSE.md](docs/WINDOW-REUSE.md), [docs/DOM-ROTATION.md](docs/DOM-ROTATION.md), [docs/ROTATION-TIMINGS.md](docs/ROTATION-TIMINGS.md) | Window reuse and rotation studies |
| [docs/SHARED-FIREFOX.md](docs/SHARED-FIREFOX.md), [docs/FIREFOX-WINDOWS.md](docs/FIREFOX-WINDOWS.md) | Firefox multi-window and memory studies |
| [CHANGELOG.md](CHANGELOG.md) | Release history |
| [docs/UPSTREAM.md](docs/UPSTREAM.md), [docs/UPSTREAM-CHANGELOG.md](docs/UPSTREAM-CHANGELOG.md) | Upstream FlareSolverr history |

## License and credits

Bypassarr's own code is MIT-licensed. See [LICENSE](LICENSE).

`main` depends on [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x, which is licensed under AGPL-3.0. If you distribute Bypassarr together with nodriver, AGPL obligations apply to the combined distributed work.

Credits:

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr), the original `/v1` API that Bypassarr follows.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver), the Chrome DevTools automation library used by `main`.
- [Camoufox](https://github.com/daijro/camoufox) (Camoucat), the Firefox engine used by `camoufox-port`, and `camoufox-juggler`, used by `rs-camoufox`.
- [Byparr](https://github.com/ThePhaseless/Byparr) and [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr), related projects in the FlareSolverr ecosystem that Bypassarr is benchmarked against.
