# Bypassarr

A FlareSolverr-compatible Cloudflare bypass proxy. It exposes the same `/v1` API shape used by Prowlarr, AIOStreams, and other FlareSolverr clients, while driving a real Chrome browser with [nodriver](https://github.com/ultrafunkamsterdam/nodriver).

Forked from the [Reclassified nodriver fork of FlareSolverr](https://github.com/Reclassified/FlareSolverr) (MIT), itself a fork of [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras.

## Benchmarks

These are point-in-time observations, not guarantees. Cloudflare behavior, target site state, IP reputation, network path, and browser version all change results. A single passing run proves only that a specific build passed that specific target at that time.

### Live Cloudflare demo results (2026-12-19, local Docker build)

Targets are Scraping Course public Cloudflare testing demos. Each row is one fresh container/request path measurement recorded by `bench/bench.ps1` (single run per row, no average).

| Label | Demo | Result | Time | Notes |
| --- | --- | --- | ---: | --- |
| Bypassarr-cherrypick3 | `/cloudflare-challenge` | PASS | 6962 ms | HTTP 200, expected content present |
| Bypassarr-cherrypick3 | `/login/cf-antibot` | PASS | 6910 ms | HTTP 200, expected content present |
| Bypassarr-batchA | `/cloudflare-challenge` | PASS | 6936 ms | HTTP 200, expected content present |
| Bypassarr-batchA | `/login/cf-antibot` | PASS | 6938 ms | HTTP 200, expected content present |
| Bypassarr-batchB | `/cloudflare-challenge` | PASS | 7014 ms | HTTP 200, expected content present |
| Bypassarr-batchB | `/login/cf-antibot` | PASS | 6934 ms | HTTP 200, expected content present |
| Bypassarr-c2-final | `/cloudflare-challenge` | PASS | 8707 ms | HTTP 200, expected content present |
| Bypassarr-c2-final | `/login/cf-antibot` | PASS | 7399 ms | HTTP 200, expected content present |
| Bypassarr-harden-final | `/cloudflare-challenge` | PASS | 7298 ms | HTTP 200, expected content present |
| Bypassarr-harden-final | `/login/cf-antibot` | PASS | 6920 ms | HTTP 200, expected content present |

Observed failures in the same log (kept for honesty): one earlier `cf-antibot` run returned `API_ERROR` (HTTP 500 from solver, 60.3 s) before later passing runs. Repeated runs matter; do not treat a lucky pass as proof.

### Embedded Turnstile observation (2026-12-19)

On a local rebuilt image, the 2captcha Cloudflare Turnstile demo returned a solved token (21 chars) in about 10.9 s with `tabs_till_verify=0`. Interactive Turnstile widget demos are not scored by page HTML alone; the token is in the `cf-turnstile-response` DOM value and widget state may be inside an iframe.

### Historical cross-solver snapshot (2026-12-17, single runs)

One sample per solver and demo, measured 2026-12-17 against the same Scraping Course demos. All eight passed (HTTP 200, expected content present). Bypassarr was the local build; peers were local `latest` tags.

| Target | Bypassarr | Reclassified | Byparr | FlareSolverr |
| --- | ---: | ---: | ---: | ---: |
| `/cloudflare-challenge` | 12.176 s | 11.798 s | 9.841 s | 12.274 s |
| `/login/cf-antibot` GET | 11.729 s | 11.756 s | 7.498 s | 12.312 s |

Single runs are not averages. Different hosts, targets, and network conditions produce different results.

### Historical same-container note

An earlier run reused one container for the challenge page and then `/login/cf-antibot`: Bypassarr and Reclassified returned an empty body despite HTTP 200, though fresh retests of both passed. Treat same-container reuse as a separate validation case from fresh-container solves.

### Local latency (warm fixture, not a Cloudflare solve)

Warm local fixture (cookie-setting page on loopback, no Cloudflare challenge), 2026-12-17, one container per solver, 11 requests, median of the last 10 in ms. "Session" reuses one named browser session; "no session" lets the service create work per request.

| Solver | No session | Reused session |
| --- | ---: | ---: |
| Bypassarr | 439 | 46 |
| FlareSolverr | 1021 | 122 |
| Byparr | 2248 | 2215 |
| Reclassified | fails on 2nd request | 48 |
| ObscuraSolverr | 12 | session create fails (HTTP 502) |

These numbers measure local overhead, not Cloudflare solve time. On a real challenge, Cloudflare wait dominates.

### Image footprint snapshot (2026-12-17, local amd64)

Docker image sizes move with the baked-in Chrome release.

| Solver | Image size | Runtime |
| --- | ---: | --- |
| Bypassarr (this repo) | 1.20 GB | Google Chrome + nodriver, Python 3.13 |
| FlareSolverr | 1.07 GB | Debian Chromium + Selenium, Python 3.11 |
| Reclassified | 1.18 GB | Google Chrome + nodriver, Python 3.13 |
| Byparr | 3.62 GB | patched Firefox + Playwright, Python 3.14 |
| ObscuraSolverr | 265 MB | Rust binary, no bundled browser |

Smaller is not automatically better: ObscuraSolverr is small because it ships no browser, but its own README says it does not yet solve Cloudflare managed challenges (Turnstile interstitials).

### Reproduce benchmarks

```bash
docker build -t bypassarr:latest .
docker pull ghcr.io/reclassified/flaresolverr:latest
docker pull ghcr.io/thephaseless/byparr:latest
docker pull ghcr.io/flaresolverr/flaresolverr:latest
pwsh bench/run-local.ps1 -All -Challenges
```

`-Challenges` sends one GET per fixed Scraping Course demo to a fresh container for every solver and demo, with no warmup and no retries. The pulls use the exact preset refs from `bench/run-local.ps1`; do not use `-Pull`, which would replace the local `bypassarr:latest` build.

For the FlareSolverr-compatible single-solver harness:

```powershell
./bench/bench.ps1 -Url 'http://127.0.0.1:8191/v1' -Challenges -Label 'Bypassarr-local'
```

## Quick start

Requirements: Docker, a free host port (`8191` by default), and roughly 0.5 GB RAM plus 3 cores per concurrent browser solve.

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git
cd Bypassarr
cp .env.example .env          # optional (Windows: Copy-Item .env.example .env)
docker compose up -d --build
```

The API is available at `http://127.0.0.1:8191` on the host. Compose builds from this checkout, publishes loopback by default (`BYPASSARR_BIND=127.0.0.1`, `BYPASSARR_PORT=8191`), and keeps `/config` in the named `config` volume. From another container on the same compose network, use `http://bypassarr:8191`.

Without compose:

```bash
docker build -t bypassarr:latest .
docker run -d --name bypassarr --shm-size 1g -p 127.0.0.1:8191:8191 bypassarr:latest
```

## Use it from Prowlarr

Prowlarr calls it through **Indexer Proxies**, scoped per indexer by tags:

1. **Settings -> Indexer Proxies -> + -> FlareSolverr**.
2. **Host**: `http://bypassarr:8191` when Prowlarr is on the same compose network (recommended). `http://127.0.0.1:8191` only works for a native Prowlarr on the same host, not from another container. Over the LAN, set `BYPASSARR_BIND` to a LAN address and allow the port in your firewall.
3. **Tags**: add a tag such as `bypassarr`. A FlareSolverr proxy with no tags is disabled.
4. Add the same tag to every indexer that should use it.

Prowlarr routes through the proxy only when it detects Cloudflare, and only for indexers sharing the tag. The advanced **Request Timeout** is the FlareSolverr `maxTimeout` (default 60 s, maximum 180 s).

## AIOStreams compatibility

AIOStreams can point at Bypassarr wherever it expects a FlareSolverr URL, for example `http://bypassarr:8191`. It uses the same FlareSolverr API commands.

## What it does

- **FlareSolverr API on 8191** - `POST /v1` with `request.get`, `request.post`, `sessions.create`, `sessions.list`, and `sessions.destroy`, plus `GET /health` and `GET /stats`.
- **Real Chrome, no Selenium** - nodriver drives Chrome over CDP directly.
- **Cookie reuse** - only `cf_clearance` is shared, per origin, on eligible anonymous cookie-only reads, for `COOKIE_CACHE_TTL` seconds; a hit returns cookies, not a full page.
- **Turnstile token reuse** - solved Turnstile tokens can be reused for the same sitekey/origin for `TURNSTILE_CACHE_TTL` seconds (`0` disables).
- **Concurrency cap** - `MAX_CONCURRENT_SOLVES` bounds simultaneous browser solves (default ~1 per 3 cores; `0` disables it).
- **Session reuse** - persistent sessions can keep a browser/tab warm for repeated requests.
- **Proxy and captcha hooks** - a per-request `proxy` object or `PROXY_URL` for everything; Capsolver and 2Captcha for challenge types that need one.
- **Observability** - `/stats` (`?format=json` for JSON) and an optional Prometheus endpoint on `8192` when `PROMETHEUS_ENABLED=true`.

## API

```bash
curl -s -X POST http://localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

The response follows FlareSolverr's JSON shape: `status`, `message`, and a `solution` (`url`, `status`, `headers`, `response`, `cookies`, `userAgent`), plus timestamps and version. Create a session with `sessions.create`, pass `"session": "<name>"` to reuse it, then destroy it with `sessions.destroy`.

## Configuration

| Variable | Default | What it does |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address and port compose publishes. Set `BYPASSARR_BIND=0.0.0.0` only on a trusted network. |
| `HOST` / `PORT` | `0.0.0.0` / `8191` | Where the API listens inside the container. |
| `LOG_LEVEL` / `LOG_FILE` / `LOG_HTML` | `info` / none / `false` | Log verbosity, optional log file, and optional HTML dumps for debugging. |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Run Chrome headless; skip images and media. |
| `COOKIE_CACHE_TTL` | `1800` | Seconds `cf_clearance` is reused per origin for eligible anonymous cookie-only reads. |
| `TURNSTILE_CACHE_TTL` | `240` | Seconds a solved Turnstile token is reused for the same sitekey and origin; `0` disables. |
| `MAX_CONCURRENT_SOLVES` | ~1 per 3 cores | Cap on simultaneous browser solves; `0` disables the cap. |
| `SESSION_MAX_MEMORY_MB` | `2048` | RSS ceiling (MB) for a session's Chrome process subtree on Linux; exceeding it recreates the session browser; `0` disables. |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge clears. |
| `HTTP_PROBE_FIRST` / `HTTP_PROBE_TIMEOUT` | `false` / `10` | Try a plain HTTP GET first and skip the browser when the page has no Cloudflare challenge. Not for JS-rendered pages; session/proxy/cookies/headers/wait/screenshot/tabs_till_verify/cookie-only requests still use the browser. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | - | Outbound proxy for every request (a per-request `proxy` object overrides it). |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` | `none` / - | `capsolver` or `twocaptcha` when a challenge needs one. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_PORT` | `false` / `8192` | Prometheus metrics endpoint. |
| `IGNORE_CERTIFICATE_ERRORS` | `true` | Chrome ignores certificate errors unless set to `false`. Useful behind MITM proxies/corporate CAs, but weaker TLS verification. |

## Security

- The API has **no authentication**. Keep the default loopback bind, or expose it only on a trusted network.
- Do not publish it to the internet. If you need LAN access, set `BYPASSARR_BIND` deliberately and firewall the port.
- Keep captcha and proxy credentials in `.env` (never committed).
- `LOG_HTML=true` and debug logging can expose sensitive page content; use only for troubleshooting.
- `/stats` and the optional Prometheus endpoint expose operational metadata and should also be treated as trusted-network surfaces.

## Troubleshooting

- **Challenges time out** - raise `maxTimeout` (Prowlarr's proxy timeout is capped at 180 s) and confirm the container can reach the target.
- **Solves queue up** - you hit `MAX_CONCURRENT_SOLVES`; raise it only if the host has enough CPU/RAM.
- **Chrome fails to start** - run with `--shm-size 1g` (compose does) and inspect `docker logs bypassarr`.
- **Port 8191 is taken** - set `BYPASSARR_PORT`.
- **Need compatibility details** - see [docs/TESTING.md](docs/TESTING.md) and [docs/UPSTREAM.md](docs/UPSTREAM.md).

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras - original project and API shape.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) - nodriver fork Bypassarr's solver comes from.
- [Byparr](https://github.com/ThePhaseless/Byparr) - related solver in the ecosystem.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) by ultrafunkamsterdam - browser automation.

## License

MIT for Bypassarr's own code. See [LICENSE](LICENSE).

Dependency note: [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x is AGPL-3.0. When distributing Bypassarr together with nodriver, AGPL obligations apply to the combined distributed work/service.
