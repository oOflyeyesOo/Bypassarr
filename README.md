# Bypassarr

**A fast, drop-in FlareSolverr replacement for Prowlarr, AIOStreams, and self-hosted media stacks.** Bypassarr clears Cloudflare and Turnstile challenges in real browsers behind the same `/v1` API your apps already expect.

**Four editions. One API. All four clear 6/6 in our public challenge suite.**

![Bypassarr banner: Prowlarr and AIOStreams requests passing through a Cloudflare shield into a real browser](resources/bypassarr-banner.svg)

## Why Bypassarr

- **Drop-in compatible.** Speaks the FlareSolverr `/v1` request format, so Prowlarr and AIOStreams connect with no client-side changes.
- **Fast by design.** Warm browser pool, isolated contexts per request, session reuse, optional no-browser HTTP probe, response/cookie/clearance caches and Turnstile token cache.
- **Real browser solving.** Chrome and Camoufox (Firefox) editions with full challenge flow, Turnstile click handling, `cf_clearance` replay and optional external CAPTCHA fallback.
- **Choose your stack.** Python Chrome, Python Camoufox, Rust Camoufox and Rust Chrome — from the published multi-arch image to a lean single-binary Rust build.
- **Built for operators.** Sessions, `/health`, `/ready`, stats dashboard, optional Prometheus metrics, API token protection and private/metadata URL blocking.
- **Container ready.** Published image at `ghcr.io/ooflyeyesoo/bypassarr:latest`, loopback-first defaults and hardened run flags.

## Performance

### Public challenge suite — four editions (2027-01-02)

Fresh container per edition per mode, six saved public challenge pages, `maxTimeout` 60 s. **Uncached:** caches disabled, one request per page. **Cached/repeat:** default caches enabled, one warm request followed immediately by an identical repeat; the table reports the repeat request.

| Edition | Stack | Sites passed | Uncached median | Cached/repeat median | Cached speedup | Disk GB (GiB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| **`main`** (default) | Python 3.13 + Chrome | **6/6** | **9.17 s** | 0.53 s | 17.4× | 1.22 (1.13) |
| **`camoufox-port`** | Python 3.13 + Camoufox | **6/6** | **9.56 s** | 0.44 s | 21.7× | 2.28 (2.13) |
| **`rs-camoufox`** | Rust + Camoufox | **6/6** | **4.93 s** | 0.19 s | 25.9× | 1.44 (1.34) |
| **`rs-chrome`** | Rust + Chrome | **6/6** | **7.08 s** | **0.05 s** | **153.9×** | 1.27 (1.18) |

All four editions cleared **6/6 in both modes** — the only services in the full 11-service run to pass every challenge. Here is how the rest of the field did in the same run:

| Project | Engine | Uncached | Uncached median | Cached/repeat | Disk GB (GiB) |
| --- | --- | ---: | ---: | ---: | ---: |
| **Bypassarr (4 editions)** | Chrome + Camoufox | **6/6 each** | **4.93–9.56 s** | **6/6 · 0.05–0.53 s** | 1.22–2.28 |
| GoAndBypassCloudflare | Go + Camoufox | 5/6 | 5.30 s | 4/6 · 0.01 s | 1.56 (1.45) |
| Solverr | Python + Camoufox/Chrome | 5/6 | 15.79 s | 5/6 · 15.00 s | 3.10 (2.89) |
| Byparr | Python + Chromium | 5/6 | 19.72 s | — | 3.62 (3.38) |
| TRAWL | TypeScript + Camoufox | 4/6 | 6.22 s | 4/6 · 1.07 s | 3.55 (3.30) |
| Reclassified FlareSolverr | Python + Chrome | 3/6 | 12.99 s | — | 1.18 (1.10) |
| FlareSolverr (upstream) | Python + Chrome | 1/6 | 7.03 s | — | 1.07 (1.00) |
| Obscura-solverr | Rust + Obscura | 1/6 | 1.77 s | — | 0.26 (0.25) |

### Local JavaScript rendering (median ms, includes browser startup)

Three local fixtures, median of three requests per fixture, services run one at a time with Docker networking disabled and 2 CPUs / 3 GiB RAM:

| Service | Render on load | Delayed update | Delayed redirect | Verified |
| --- | ---: | ---: | ---: | ---: |
| **Bypassarr (`main`)** | **320 ms** | **2,287 ms** | **1,301 ms** | **9 of 9** |
| FlareSolverr (latest) | 2,222 ms | 3,196 ms | 3,260 ms | 9 of 9 |
| Byparr (latest) | 2,138 ms | 2,700 ms | 2,980 ms | 9 of 9 |

### Local rendering across editions (300 measured requests per build)

Each image run alone against loopback rendering fixtures; Rust runs disabled HTTP probing and clearance replay. Rendering-only results — they do not cover anti-bot or CAPTCHA behavior.

| Build | Median | p95 | CPU ms/request | Median RAM (MiB) |
| --- | ---: | ---: | ---: | ---: |
| `rs-chrome` (optimized) | **313 ms** | **460 ms** | **659** | **113** |
| `rs-chrome` (earlier build) | 392 ms | 605 ms | 803 | 134 |
| `main` (Python + Chrome) | 488 ms | 840 ms | 1,020 | 707 |
| `camoufox-port` (Python + Camoufox) | 460 ms | 1,839 ms | 1,064 | 787 |
| `rs-camoufox` (Rust + Camoufox) | 1,388 ms | 1,673 ms | 943 | 361 |

### Local service benchmarks (`main`)

| Measurement | Result |
| --- | --- |
| Reused-session request (median) | **43 ms** (fastest 41 ms) vs 866 ms launching a browser per request |
| Four concurrent sessions | **200/200** verified pages at **13.94 req/s** |
| Two-hour stability soak | **10,000/10,000** pages verified |

Full per-site results, cached table, methodology, memory/CPU figures and raw data are in [bench/results/2027-01-02-cross-fork-public-final.md](bench/results/2027-01-02-cross-fork-public-final.md), [bench/results/rust-comparison.md](bench/results/rust-comparison.md) and [docs/BENCHMARKS.md](docs/BENCHMARKS.md). Public challenge timings vary with network conditions and site behavior; treat single runs as snapshots.

## Pick your edition

| Branch | Runtime | Engine | Platforms | Disk GB (GiB) | Highlights |
| --- | --- | --- | --- | ---: | --- |
| [`main`](https://github.com/oOflyeyesOo/Bypassarr/tree/main) | Python 3.13 + nodriver | Chrome / Chromium | amd64, arm64 | 1.22 (1.13) | Default, published image; full feature set |
| [`camoufox-port`](https://github.com/oOflyeyesOo/Bypassarr/tree/camoufox-port) | Python 3.13 + Camoucat | Camoufox (Firefox) | amd64 | 2.28 (2.13) | Python service features on Firefox; Prometheus metrics |
| [`rs-camoufox`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-camoufox) | Rust + `camoufox-juggler` | Camoufox (Firefox) | amd64 | 1.44 (1.34) | Fastest uncached median; no Python or Node.js runtime |
| [`rs-chrome`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-chrome) | Rust + CDP | Chrome / Chromium | amd64, arm64 | 1.27 (1.18) | Fastest cached/repeat median; full Rust Chrome feature set |

All editions include Turnstile click handling; `main`, `camoufox-port` and `rs-chrome` also support optional external CAPTCHA solvers. Feature matrix, endpoint differences, clone commands and build instructions are in [docs/EDITIONS.md](docs/EDITIONS.md).

## Quick start

Start the published `main` image with loopback-only port binding and persistent config:

```bash
docker run -d --name bypassarr \
  --shm-size 1g --stop-timeout 35 --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8191:8191 \
  -v bypassarr-config:/config \
  --restart unless-stopped \
  ghcr.io/ooflyeyesoo/bypassarr:latest
```

Using Compose? Clone the repo and run `docker compose up -d --build` (or point the service at the published image in [compose.yaml](compose.yaml)). All environment variables are documented in [docs/CONFIGURATION.md](docs/CONFIGURATION.md) and [`.env.example`](.env.example).

### Connect Prowlarr or AIOStreams

- **Prowlarr:** Settings → Indexer Proxies → `+` → FlareSolverr → URL `http://bypassarr:8191` (shared Docker network) or `http://127.0.0.1:8191`; add a tag and apply it to the indexers that should route through Bypassarr.
- **AIOStreams:** use the Prowlarr proxy, or set the FlareSolverr base URL directly to `http://bypassarr:8191` (no `/v1`).
- **Stats dashboard:** open `http://127.0.0.1:8191/stats` for request counts, cache hits, active browsers and recent failures.

![Bypassarr stats dashboard with request counts and cache hits](resources/stats-dashboard.png)

API endpoints, curl examples, API token notes and client URLs are in [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md).

## Documentation

- [docs/BENCHMARKS.md](docs/BENCHMARKS.md) — methodology, local rendering and stability results, historical runs
- [bench/results/2027-01-02-cross-fork-public-final.md](bench/results/2027-01-02-cross-fork-public-final.md) — full four-edition public benchmark with related projects, uncached and cached
- [docs/CONFIGURATION.md](docs/CONFIGURATION.md) — every setting for warm pool, sessions, caches, CAPTCHA, proxy, logging and metrics
- [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) — Prowlarr, AIOStreams, stats dashboard and `/v1` API quick start
- [docs/EDITIONS.md](docs/EDITIONS.md) — branch comparison, endpoints, clone and build commands
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — common fixes and safety checklist
- [docs/TOOL-COMPARISON.md](docs/TOOL-COMPARISON.md) and [docs/tool-comparison.csv](docs/tool-comparison.csv) — local image and ecosystem comparison tables
- [docs/TESTING.md](docs/TESTING.md) — offline test suite, Docker smoke checks and validation guides
- [CHANGELOG.md](CHANGELOG.md) — release history
- More benchmark studies and engineering notes live in [`docs/`](docs/)

## License and credits

Bypassarr's own code is MIT-licensed. See [LICENSE](LICENSE).

`main` depends on [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x under AGPL-3.0; AGPL obligations apply to combined distributed works that include nodriver.

Credits: [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) for the `/v1` API Bypassarr follows; [nodriver](https://github.com/ultrafunkamsterdam/nodriver) for Chrome automation; [Camoufox](https://github.com/daijro/camoufox) (Camoucat) and `camoufox-juggler` for the Firefox engine; [Byparr](https://github.com/ThePhaseless/Byparr) and [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) as related projects in the ecosystem.
