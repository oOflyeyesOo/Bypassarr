# Bypassarr

**A FlareSolverr-compatible browser service for Prowlarr and AIOStreams — now explored across four repository branches and compared against 39 related projects.**

[Branches](#branches--editions) · [Ecosystem Comparison](#ecosystem-comparison) · [Performance](#performance) · [Quick Start](#quick-start) · [Settings](#settings) · [Docs](#documentation) · [Latest release](https://github.com/oOflyeyesOo/Bypassarr/releases/latest)

![Bypassarr banner: Prowlarr and AIOStreams requests passing through a Cloudflare shield into real Chrome via nodriver](resources/bypassarr-banner.svg)

## What's Inside This Repository

Bypassarr started as a `nodriver` + Chrome fork of FlareSolverr targeting Prowlarr and AIOStreams compatibility. Over multiple iterations we have built and tracked **four distinct editions as branches**, measured **14 local Docker images** with `docker image inspect`, catalogued **39 tools, libraries, and reference repos** with live GitHub metadata, and written extensive local rendering, memory, CPU, and soak benchmarks.

### Key engineering highlights

- **Multiple runtime architectures:** Python 3.13 + `nodriver` + Chrome (`main`), Python 3.13 + `camoucat` Firefox (`camoufox-port`), pure Rust + `camoufox-juggler` (`rs-camoufox`), and pure Rust + Chrome CDP pipes (`rs-chrome`).
- **Smaller container footprints:**
  - `main` drops non-English Chrome locales, Widevine, optimization-guide model, and unused assets (**1.22 GB / 1.13 GiB**).
  - `camoufox-port` strips non-Linux font packs (`M`/`W`/`MW`), Iosevka variants, uBlock addon, ML libraries, and build-time pip (**2.28 GB / 2.13 GiB**).
  - `rs-camoufox` uses `debian:bookworm-slim` (avoiding `trixie`'s `libLLVM19`/`libgallium`/`libz3` chain) with no Python or Node.js runtime (**1.44 GB / 1.34 GiB**).
  - `rs-chrome` ships a single Rust binary plus Chrome/Chromium with no Python or Node.js runtime (**1.26 GB / 1.18 GiB**).
- **Predictable operations & caching:** warm browser pool with optional recycling (`WARM_POOL_SIZE`, `WARM_POOL_RECYCLE_*`, `WARM_POOL_PREWARM_USES`), anonymous response cache with singleflight dedupe, optional persistent `COOKIE_CACHE_FILE`, bounded `PROBE_MAX_BODY_BYTES`, shared redirect timeout budgets, SSRF checks, `/ready`, optional `BYPASSARR_API_TOKEN`, Prometheus `/metrics`, and the built-in `/stats` dashboard.
- **Measured reliability:** 10,000/10,000 verified local pages in the two-hour soak run, dedicated memory/CPU/window-reuse/DOM-rotation measurements, and offline unit + Docker smoke test suites.

---

## Branches & Editions

All four active implementations live as branches in [`oOflyeyesOo/Bypassarr`](https://github.com/oOflyeyesOo/Bypassarr):

| Branch | Runtime | Browser / Engine | API Surface | Arch | Disk (GB / GiB) | Intended Use |
| --- | --- | --- | --- | --- | ---: | --- |
| [`main`](https://github.com/oOflyeyesOo/Bypassarr/tree/main) | Python 3.13 (`trixie-slim`), Bottle/Waitress | Google Chrome Stable (`amd64`) / Debian Chromium (`arm64`) + Xvfb | `/v1`, `/`, `/health`, `/ready`, `/stats` | `amd64` / `arm64` | 1.22 / 1.13 | Default production image for Prowlarr and AIOStreams. |
| [`camoufox-port`](https://github.com/oOflyeyesOo/Bypassarr/tree/camoufox-port) | Python 3.13 (`trixie-slim`), Bottle/Waitress | Camoucat Firefox (`camoucat[geoip]==0.5.12`) | FlareSolverr `/v1` | `amd64` only | 2.28 / 2.13 | Firefox-engine port sharing the Python service layer. |
| [`rs-camoufox`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-camoufox) | Rust 2021 (`debian:bookworm-slim`), Axum/Tokio | Camoufox via `camoufox-juggler` 0.11 (direct pipe) | `/v1`, `/`, `/health` | `amd64` | 1.44 / 1.34 | Pure-Rust orphan branch (no Python or Node.js runtime). |
| [`rs-chrome`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-chrome) | Rust 2021 (`debian:trixie-slim`), Axum/Tokio | Google Chrome Stable (`amd64`) / Debian Chromium (`arm64`) via CDP pipes | `/`, `/health`, `/v1` (anonymous `request.get`, empty `sessions.list`) | `amd64` / `arm64` | 1.26 / 1.18 | Standalone trusted-page renderer only; Chrome sandbox on by default in Compose; no challenge solving or clearance replay. |

```bash
# Clone a specific branch
git clone -b camoufox-port https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-camoufox
git clone -b rs-camoufox   https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-rs
git clone -b rs-chrome     https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-rs-chrome
```

An earlier documentation branch (`docs/solver-footprint`) is also retained on the remote.

---

## Ecosystem Comparison

Full searchable spreadsheet (39 rows × 18 columns, renders natively on GitHub and opens in Excel / Google Sheets): **[`docs/tool-comparison.csv`](docs/tool-comparison.csv)** · Detailed breakdown: **[`docs/TOOL-COMPARISON.md`](docs/TOOL-COMPARISON.md)**

> *All disk sizes come from `docker image inspect` (`Size` in bytes; decimal GB = `1e9`, binary GiB = `1024³`). GitHub stars, last-pushed dates, primary languages, archive flags, and SPDX licenses reflect a live `gh api` snapshot taken on 2027-01-01.*

### Measured container images (all 14 local images)

| Project / Image | Category | Language | Engine | Disk (GB / GiB) | Stars | Last Pushed | License | Notes |
| --- | --- | --- | --- | ---: | ---: | --- | --- | --- |
| [Lightpanda](https://github.com/lightpanda-io/browser) (`nightly`) | Browser engine | Zig | Lightpanda headless | 0.23 / 0.21 | 44,163 | 2027-01-01 | AGPL-3.0 | Smallest browser container measured locally. |
| [obscura-solverr](https://github.com/Rhevin/obscura-solverr) | Server | Rust | Obscura headless | 0.26 / 0.25 | 2 | 2026-12-09 | Apache-2.0 | Smallest FlareSolverr-style server image measured. |
| Bypassarr no-Xvfb (`b981db9336ff`) | Experiment | Python | Chrome (no Xvfb) | 0.96 / 0.90 | — | — | MIT | 2026-12-18 experiment; startup failed without Xvfb, no WebGL; Canvas2D passed. |
| [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) | Server | Python | Chromium | 1.07 / 1.00 | 16,665 | 2026-10-24 | MIT | Upstream `/v1` compatibility target. |
| [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) | Server | Python | Verify upstream | 1.18 / 1.10 | 2 | 2026-12-23 | MIT | Pulled external FlareSolverr-style container. |
| Bypassarr `zen-test` | Experiment | Python | Zendriver + Chrome | 1.21 / 1.12 | — | — | MIT | 2026-12-18 experiment; Zendriver later removed. |
| **Bypassarr (`main`)** | **Local variant** | **Python** | **Chrome / Chromium + Xvfb** | **1.22 / 1.13** | **0** | **2026-12-27\*** | **MIT** | **Primary image (`amd64` / `arm64`).** |
| **Bypassarr (`rs-chrome`)** | **Local variant** | **Rust** | **Chrome / Chromium (CDP pipes)** | **1.26 / 1.18** | **0** | **2027-01-01** | **MIT** | **Trusted-page renderer only; sandboxed by default.** |
| **Bypassarr (`rs-camoufox`)** | **Local variant** | **Rust** | **Camoufox (`juggler` 0.11)** | **1.44 / 1.34** | **0** | **2027-01-01** | **MIT** | **Pure Rust (`bookworm-slim`); no Python/Node.** |
| [GoAndBypassCloudflare](https://github.com/athuld/GoAndBypassCloudflare) | Server | Go | DrissionPage-lineage pool | 1.56 / 1.45 | 411 | 2026-12-29 | MIT | Persistent JSON cookie cache + pooled browsers. |
| `theyka/turnstile_solver` | Server | Python | Verify upstream | 1.70 / 1.58 | — | — | Verify upstream | No matching GitHub repo (404); local startup timed out at 180 s. |
| **Bypassarr (`camoufox-port`)** | **Local variant** | **Python** | **Camoucat Firefox** | **2.28 / 2.13** | **0** | **2026-12-27\*** | **MIT** | **`amd64` only; stripped fonts/uBlock/ML libs.** |
| [Byparr](https://github.com/ThePhaseless/Byparr) | Server | Python | Verify upstream | 3.62 / 3.38 | 2,286 | 2027-01-01 | GPL-3.0 | Largest external server image measured locally. |
| `bypassarr-camouwolf:spike` | Experiment | Python | Camouwolf | 5.45 / 5.08 | — | — | Verify upstream | Local experimental spike only. |

*\*Pre-push `gh api` snapshot date; `main` and `camoufox-port` were pushed on 2027-01-01 alongside `rs-camoufox` and `rs-chrome`.*

### Libraries, runtimes & surveyed GitHub projects

Summary of the remaining 25 entries in [`docs/tool-comparison.csv`](docs/tool-comparison.csv) (no standalone Docker image measured locally):

- **Browser automation & engines:**
  - [nodriver](https://github.com/ultrafunkamsterdam/nodriver) (Python `0.50.99`, 5,201★, AGPL-3.0) — powers `main`.
  - [zendriver](https://github.com/cdpdriver/zendriver) (Python, 1,535★, AGPL-3.0) — evaluated and removed.
  - [Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) (Python/Playwright, 1,640★, Apache-2.0) — heavier Playwright runtime.
  - [Camoufox / camoucat](https://github.com/daijro/camoucat) (C/Python, 15,418★, MPL-2.0) — `daijro/camoufox` redirects to `daijro/camoucat`; powers `camoufox-port`.
  - [Playwright WebKit](https://playwright.dev/) — alternate engine tracked in `bench/stack_bench.py`.
  - [Scrapling](https://github.com/D4Vinci/Scrapling) (Python, 111,275★, BSD-3-Clause) — high-level scraping library, not a `/v1` server.
- **HTTP client libraries (no JS/DOM runtime):**
  - [curl_cffi](https://github.com/lexiforest/curl_cffi) (Python `0.17.1`, 7,074★, MIT) — optional HTTP probe transport in Bypassarr.
  - [primp](https://github.com/deedy5/primp) (Rust/Python, 655★, MIT), [tls-client](https://github.com/FlorianREGAZ/Python-Tls-Client) (Python, 828★, MIT), [cloudscraper](https://github.com/VeNoMouS/cloudscraper) (Python, 6,848★, MIT), and Python stdlib `urllib` (PSF baseline).
- **Surveyed reference repositories:**
  - [B00H0O/cloudflare-solver](https://github.com/B00H0O/cloudflare-solver) (Rust, 44★, MIT), [B00H0O/Cloudflare-challenge](https://github.com/B00H0O/Cloudflare-challenge) (JS, 14★, MIT), [B00H0O/cloudflare-jsd-solver](https://github.com/B00H0O/cloudflare-jsd-solver) (Go, 29★, MIT).
  - [CloudflareBypassForScraping](https://github.com/sarperavci/CloudflareBypassForScraping) (Python, 2,724★, MIT), [camouflare](https://github.com/mehmetcansahin/camouflare) (Python, 9★, Apache-2.0), [icemellow-me/turnstile-solver](https://github.com/icemellow-me/turnstile-solver) (Python, 1★), [Solverr](https://github.com/unseensnick/Solverr) (Python, 26★, GPL-3.0), [playcha](https://github.com/mjlescano/playcha) (Python, 3★).
  - [trawl](https://github.com/germondai/trawl) (TypeScript, 1,477★, AGPL-3.0), [Solvearr](https://github.com/nabil-ak/Solvearr) (Python, 40★, **archived**), [go-camoufox](https://github.com/brainplusplus/go-camoufox) (Go, 7★), [browser_oxide](https://github.com/yfedoseev/browser_oxide) (Rust, 152★, `NOASSERTION`), [scrappey_proxy](https://github.com/AnthonyRAFFY/scrappey_proxy) (Python, 20★, GPL-3.0).

---

## Performance

| **41 ms** | **43 ms** | **13.94 pages/s** | **10,000 of 10,000** |
| :---: | :---: | :---: | :---: |
| Fastest session request | Median session request | Four workers | Pages verified in two hours |

On local pages, reusing a browser cut the median request time from **866 ms to 43 ms**. Timings come from the published v3.9.3 image; the two-hour run used the release candidate.

### JavaScript rendering on local pages

Bypassarr had the **lowest median time in all three tests**. Each service rendered the same isolated local pages three times without a named session. Lower is better.

| Service | Render on load | Delayed update | Delayed redirect | Verified |
| :--- | ---: | ---: | ---: | ---: |
| **Bypassarr v3.9.3** | **899 ms** | **1,793 ms** | **1,797 ms** | 9 of 9 |
| FlareSolverr v3.5.2 | 2,247 ms | 3,163 ms | 3,207 ms | 9 of 9 |
| Byparr | 2,081 ms | 2,634 ms | 4,287 ms | 9 of 9 |

Both delayed tests requested a one-second wait. See [docs/BENCHMARKS.md](docs/BENCHMARKS.md) for test conditions, raw logs, and historical runs (anti-bot/CAPTCHA bypass benchmarks and evasion tuning details are intentionally excluded from this README overview).

---

## Quick Start

### Option 1: Docker (`docker run`)

Starts the published `main` image with shared memory for Chrome (`--shm-size 1g`), bound strictly to loopback (`127.0.0.1:8191`):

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

To build from source, clone the branch you want, optionally copy `.env.example` to `.env`, and run `docker compose up -d --build`.

### Which URL should I use?

- **From your own computer (browser / curl):** `http://127.0.0.1:8191`
- **From another container on the same Docker network:** `http://bypassarr:8191`

Open `http://127.0.0.1:8191/stats` in your browser for request counts, cache hits, uptime, and recent errors.

---

## Connect Prowlarr

1. Go to **Settings → Indexer Proxies → + → FlareSolverr**.
2. Set **Host** to `http://bypassarr:8191` (same Docker Compose network) or `http://127.0.0.1:8191` (host network).
3. Add a **Tag**, such as `bypassarr` *(Prowlarr disables any proxy without a tag)*.
4. Apply that tag to the indexers that should route through Bypassarr.

**Request Timeout** controls how long Bypassarr waits per request (default 60 s, Prowlarr max 180 s).

## Connect AIOStreams

For AIOStreams stacks using Prowlarr, configure the FlareSolverr indexer proxy inside Prowlarr. For AIOStreams All Local, set `FLARESOLVERR_URL` to the base URL without `/v1` (`http://bypassarr:8191` on a shared Docker network, or `http://127.0.0.1:8191` on a shared host network namespace).

---

## Built-in Stats Dashboard

Open [the local dashboard](http://127.0.0.1:8191/stats) for request counts, cache hits, active browsers, and recent errors, or fetch raw JSON with `GET /stats?format=json`. Keep this endpoint private because it can display target hostnames.

![Bypassarr dashboard with request counts, cache hits and browser versions](resources/stats-dashboard.png)

---

## Settings

Defaults work for most installations. Override via `docker run -e ...`, Compose `environment:`, or `.env` (see [.env.example](.env.example) for the full list including `HOST`, `PORT`, `LOG_FILE`, `LOG_HTML`, `SOLVE_WAIT`, `HTTP_PROBE_TIMEOUT`, and `PROBE_MAX_BODY_BYTES`).

| Setting | Default | Purpose |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address/port published by `compose.yaml` (bind `0.0.0.0` only on a trusted LAN) |
| `LOG_LEVEL` | `info` | Set to `debug` while troubleshooting |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | `DISABLE_MEDIA=true` skips images, CSS, and fonts (`blockMedia` alias also supported) |
| `WARM_BROWSER` / `WARM_POOL_SIZE` | `true` / `1` | Keep warm Chrome standby process(es) with a fresh isolated context per request |
| `WARM_POOL_RECYCLE_USES` / `WARM_POOL_RECYCLE_SECONDS` / `WARM_POOL_IDLE_TIMEOUT` | `0` / `0` / `0` | Optional warm-pool recycling limits to curb long-lived memory growth (`0` disables) |
| `WARM_POOL_PREWARM_USES` | `0` | Start a replacement this many uses before the recycle limit (temporarily holds memory for two browsers) |
| `COOKIE_CACHE_TTL` / `COOKIE_CACHE_FILE` | `1800` / *(none)* | Origin-scoped cookie cache TTL (`0` disables) and optional JSON persistence path (e.g. `/config/cookie_cache.json`) |
| `TURNSTILE_CACHE_TTL` / `TURNSTILE_CACHE_MAX_ENTRIES` | `240` / `256` | TTL and entry cap for isolated anonymous token cache (`0` TTL disables) |
| `HTTP_PROBE_FIRST` | `false` | Try a plain `curl_cffi` HTTP request before launching Chrome |
| `CLEARANCE_REPLAY` | `true` | Allow eligible anonymous GETs to reuse cached same-origin credentials; turning it off also disables replay inside `HTTP_PROBE_FIRST` |
| `RESPONSE_CACHE_TTL` / `MAX_RESPONSE_CACHE_ENTRIES` / `MAX_RESPONSE_CACHE_BODY_BYTES` | `300` / `256` / `3145728` | Bounds for the anonymous-GET HTTP response cache (responses fetched with cached credentials are excluded) |
| `PROBE_MAX_BODY_BYTES` | `MAX_RESPONSE_CACHE_BODY_BYTES` (3 MiB) | Strict HTTP probe body cap; rejects oversized bodies instead of truncating JSON/XML feeds |
| `BYPASSARR_API_TOKEN` | *(none)* | Optional bearer / `X-API-Key` token protecting `/v1` and `/stats` (`/health` and `/ready` remain open) |
| `WAITRESS_THREADS` | auto (`max(16, MAX_CONCURRENT_SOLVES * 4)`) | HTTP server threads so active requests do not starve `/health`, `/ready`, `/stats`, or cache hits |
| `MAX_CONCURRENT_SOLVES` | auto (~1 per 3 cores) | Limit concurrent browser tasks (`0` disables) |
| `MAX_SESSIONS` | `8` | Maximum persistent sessions, including starting browsers (`0` disables) |
| `SESSION_MAX_MEMORY_MB` | `2048` | Restart a session browser on Linux when RAM exceeds this ceiling (`0` disables) |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Close inactive sessions after this many seconds (`0` disables); busy sessions are skipped |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(none)* | Default outbound proxy (can be overridden per request) |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` / `CAPTCHA_API_URL` | `none` / *(none)* / `https://2captcha.com` | Optional external provider config |
| `ALLOW_PRIVATE_URLS` | `false` | Allow loopback/private target URLs (trusted networks only) |
| `IGNORE_CERTIFICATE_ERRORS` | `false` | Disable browser TLS verification (prefer installing a trusted CA) |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_HOST` / `PROMETHEUS_PORT` | `false` / `127.0.0.1` / `8192` | Expose Prometheus metrics at `/metrics` |
| `TZ` | `UTC` | Timezone for log timestamps |

### Optional fast-mode preset

```env
HTTP_PROBE_FIRST=true
WARM_POOL_SIZE=2
COOKIE_CACHE_FILE=/config/cookie_cache.json
DISABLE_MEDIA=true
```

---

## Safety Basics

- **Keep it private.** Authentication is opt-in (`BYPASSARR_API_TOKEN`). Leave the service bound to `127.0.0.1` or an internal Docker network rather than exposing port `8191` publicly.
- **Private/metadata URLs are blocked by default.** Targets resolving to loopback, private, or cloud-metadata ranges are rejected unless `ALLOW_PRIVATE_URLS=true`.
- **Enforce egress rules at the network layer.** DNS resolution can change between validation and connection, so keep internal subnets and metadata endpoints unreachable from the container.
- **Keep secrets out of Git.** Store proxy or API keys in `.env` (gitignored), and avoid leaving `LOG_HTML=true` or `LOG_LEVEL=debug` enabled permanently.

---

## Troubleshooting

- **Prowlarr cannot connect:** Inside Docker, `http://127.0.0.1:8191` refers to Prowlarr's own container. Use `http://bypassarr:8191` on a shared Docker network.
- **Intermittent rendering delays under a 2-CPU limit:** See [docs/CPU-BENCHMARKS.md](docs/CPU-BENCHMARKS.md) for CPU affinity measurements and an optional Compose override.
- **Browser crashes or fails to start:** Verify `--shm-size 1g` (`shm_size: 1gb` in Compose) is configured, then check `docker logs bypassarr`.
- **Port 8191 already in use:** Change the host-side mapping (e.g. `-p 127.0.0.1:8195:8191`) or set `BYPASSARR_PORT=8195`.
- **Requests queue slowly:** Increase `MAX_CONCURRENT_SOLVES` only if you have spare CPU and RAM.

---

## API & Developer Quick Start

```bash
curl -s -X POST http://127.0.0.1:8191/v1 \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

| Endpoint | Purpose |
| --- | --- |
| `POST /v1` | FlareSolverr-compatible command API |
| `GET /health` | Basic liveness check (`{"status": "ok"}`) |
| `GET /ready` | Readiness status (event loop, concurrency, warm pool) without launching a browser |
| `GET /stats` | Web dashboard (`?format=json` for raw JSON) |
| `GET /` | Version and detected browser User-Agent |
| `GET :8192/metrics` | Prometheus metrics (`PROMETHEUS_ENABLED=true`) |

Run the offline unit test suite on `main` (Python 3.13):

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r test-requirements.txt
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
```

*(Windows PowerShell: `py -3.13 -m venv .venv`, `.venv\Scripts\python.exe`, and `$env:PYTHONPATH='src'`.)*

---

## Documentation

| Document | Contents |
| --- | --- |
| [docs/TOOL-COMPARISON.md](docs/TOOL-COMPARISON.md) | Structured comparison of all 4 branches, 14 local Docker images, libraries, and 13 reference repos |
| [docs/tool-comparison.csv](docs/tool-comparison.csv) | Spreadsheet export (39 rows × 18 columns; renders as a table on GitHub) |
| [docs/RELATED-PROJECTS.md](docs/RELATED-PROJECTS.md) | Earlier repository evaluation notes and survey log |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) & [bench/results/README.md](bench/results/README.md) | Benchmark history, methodology, and raw logs |
| [docs/10K-SOAK.md](docs/10K-SOAK.md), [docs/MEMORY-SOAK.md](docs/MEMORY-SOAK.md), [docs/SERIAL-SOAK.md](docs/SERIAL-SOAK.md), [docs/EXTENDED-MEMORY.md](docs/EXTENDED-MEMORY.md) | Long-running stability and memory growth measurements |
| [docs/CPU-BENCHMARKS.md](docs/CPU-BENCHMARKS.md) & [docs/CONTEXT-BENCHMARKS.md](docs/CONTEXT-BENCHMARKS.md) | CPU placement and browser-context overhead measurements |
| [docs/WINDOW-REUSE.md](docs/WINDOW-REUSE.md), [docs/DOM-ROTATION.md](docs/DOM-ROTATION.md), [docs/ROTATION-TIMINGS.md](docs/ROTATION-TIMINGS.md) | Window reuse and rotation studies |
| [docs/SHARED-FIREFOX.md](docs/SHARED-FIREFOX.md) & [docs/FIREFOX-WINDOWS.md](docs/FIREFOX-WINDOWS.md) | Firefox multi-window and memory studies |
| [docs/TESTING.md](docs/TESTING.md) | Offline test inventory and Docker smoke checks |
| [docs/RELEASE.md](docs/RELEASE.md) & [CHANGELOG.md](CHANGELOG.md) | Release process, rollback, and upgrade notes |
| [docs/UPSTREAM.md](docs/UPSTREAM.md) & [docs/UPSTREAM-CHANGELOG.md](docs/UPSTREAM-CHANGELOG.md) | Upstream FlareSolverr history |

## License

MIT for Bypassarr's own code — see [LICENSE](LICENSE).

Dependency note on `main`: [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x is licensed under AGPL-3.0. If you distribute Bypassarr together with `nodriver`, AGPL obligations apply to the combined distributed work/service.

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras — original project and API shape.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) — `nodriver` fork Bypassarr's solver is derived from.
- [Byparr](https://github.com/ThePhaseless/Byparr) — related solver in the ecosystem.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) by ultrafunkamsterdam — Chrome DevTools automation.
