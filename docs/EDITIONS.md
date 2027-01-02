# Editions

All four editions live in [`oOflyeyesOo/Bypassarr`](https://github.com/oOflyeyesOo/Bypassarr) behind the same FlareSolverr-compatible `/v1` API. Image sizes come from `docker image inspect`; GB is decimal (1e9 bytes) and GiB is binary (1024^3 bytes).

| Branch | Stack | Browser engine | HTTP endpoints | Architectures | Disk GB (GiB) | Notes |
| --- | --- | --- | --- | --- | ---: | --- |
| [`main`](https://github.com/oOflyeyesOo/Bypassarr/tree/main) | Python 3.13, Bottle + Waitress, nodriver | Google Chrome Stable (amd64) / Chromium (arm64) under Xvfb | `/`, `/health`, `/ready`, `/stats`, `/v1` | amd64, arm64 | 1.22 (1.13) | Default edition and the published image (`ghcr.io/ooflyeyesoo/bypassarr:latest`). Full Cloudflare and Turnstile challenge flow, sessions, warm pool, caches, optional CAPTCHA solver. |
| [`camoufox-port`](https://github.com/oOflyeyesOo/Bypassarr/tree/camoufox-port) | Python 3.13, Bottle + Waitress, `camoucat[geoip]==0.5.12` | Camoucat (Firefox) | `/`, `/health`, `/ready`, `/stats`, `/v1`, `/metrics` (opt-in) | amd64 only | 2.28 (2.13) | Firefox-engine port of the Python service. Sessions, warm pool, HTTP probe, caches, Prometheus metrics. |
| [`rs-camoufox`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-camoufox) | Rust 2021, Axum + Tokio, `camoufox-juggler` 0.11 | Camoufox (Firefox) over a direct Juggler pipe | `/`, `/health`, `/v1` (`request.get`; `sessions.list` returns an empty list) | amd64 | 1.44 (1.34) | Minimal Rust Firefox build with no Python or Node.js runtime. No sessions, `/ready`, `/stats` or `/metrics`. The branch has no README of its own. |
| [`rs-chrome`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-chrome) | Rust 2021, Axum + Tokio | Google Chrome Stable (amd64) / Chromium (arm64) over CDP pipes | `/`, `/health`, `/ready`, `/stats`, `/v1`, `/metrics` (separate port, opt-in) | amd64, arm64 | 1.27 (1.18) | Rust Chrome renderer with sessions, POST, headers/cookies, screenshots, a warm pool, response cache, HTTP probe, API token, readiness/stats/metrics endpoints, and Cloudflare/Turnstile challenge solving (`tabs_till_verify`, optional external CAPTCHA solver). Requires an explicit origin allowlist. |

## Choosing an edition

- `main` is the default choice for Prowlarr and AIOStreams. Choose another branch only if you want its engine or footprint.
- All four editions include Turnstile click handling; `main`, `camoufox-port` and `rs-chrome` also support optional external CAPTCHA solver configuration. Keep `RENDER_ORIGINS` restricted to the sites you expect to fetch; allowlisting `https://challenges.cloudflare.com` for subresources is handled internally.
- `rs-camoufox` runs its Turnstile click path when `tabs_till_verify` is set in the request.

## Clone

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git                                # main
git clone -b camoufox-port https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-camoufox
git clone -b rs-camoufox   https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-rs
git clone -b rs-chrome     https://github.com/oOflyeyesOo/Bypassarr.git bypassarr-rs-chrome
```

## Build other branches

Build each branch from its own checkout. Tags below are local names.

```bash
# camoufox-port (amd64 only)
cd bypassarr-camoufox && docker build -t bypassarr-camoufox:local .

# rs-chrome: requires an explicit origin allowlist (see the branch README)
cd bypassarr-rs-chrome && RENDER_ORIGINS=https://example.org docker compose up -d --build
```

`rs-chrome` publishes on `127.0.0.1:8193` by default (`CHROME_PORT` changes it) and refuses to start without `RENDER_ORIGINS` or `ALLOW_ALL_ORIGINS=true`.
