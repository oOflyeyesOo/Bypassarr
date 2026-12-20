# Bypassarr

![Bypassarr banner: Prowlarr and AIOStreams requests passing through a Cloudflare shield into real Chrome via nodriver](resources/bypassarr-banner.svg)

## FlareSolverr-compatible Cloudflare bypass proxy, powered by real Chrome

Bypassarr is a self-hosted proxy you run alongside Prowlarr, AIOStreams, or any other FlareSolverr client. Point an existing FlareSolverr URL at Bypassarr and keep the rest of your stack unchanged: it serves the same `/v1` JSON API while driving real Google Chrome over CDP via `nodriver`, with no Selenium layer in the solve path.

One Docker container handles challenge solving, persistent browser sessions, clearance caching, and an optional stats dashboard, with loopback-first defaults out of the box.

### What Bypassarr makes possible

- **Drop into Prowlarr or AIOStreams.** Serves `request.get`, `request.post`, `sessions.create`, `sessions.list`, and `sessions.destroy` on `/v1` with FlareSolverr-compatible responses.
- **Solve with real Chrome, not Selenium.** Uses `nodriver` over Chrome DevTools Protocol directly (Google Chrome on `amd64`, Debian Chromium on `arm64`).
- **Reuse clearances and tokens.** Caches `cf_clearance` cookies per origin for eligible anonymous cookie-only reads (`COOKIE_CACHE_TTL`) and Turnstile tokens per sitekey/origin (`TURNSTILE_CACHE_TTL`).
- **Skip the browser when a page is open.** Opt-in `HTTP_PROBE_FIRST` tries a plain HTTP GET first and only launches Chrome when a challenge is actually present.
- **Route through proxies or external solvers.** Supports global or per-request HTTP/HTTPS/SOCKS proxies, plus optional `capsolver` and `twocaptcha` hooks.
- **Keep operations predictable.** Enforces a concurrency cap (`MAX_CONCURRENT_SOLVES`), Linux session-memory recycling (`SESSION_MAX_MEMORY_MB`), SSRF URL validation, `/health`, `/stats`, and optional Prometheus metrics.

**Jump to:** [Quick start](#quick-start) · [Use it with Prowlarr](#use-it-with-prowlarr) · [Use it with AIOStreams](#use-it-with-aiostreams) · [API](#api) · [Benchmarks](#benchmarks) · [Settings](#settings) · [Security](#security) · [Run from source](#run-from-source) · [Troubleshooting](#troubleshooting) · [Reference](#reference)

## Quick start

The quickest way to run Bypassarr is with the published Docker image. It binds to loopback (`127.0.0.1:8191`) by default and uses `--shm-size 1g` so Chrome has enough shared memory:

```bash
docker run -d --name bypassarr \
  --shm-size 1g \
  -p 127.0.0.1:8191:8191 \
  -v bypassarr-config:/config \
  --restart unless-stopped \
  ghcr.io/ooflyeyesoo/bypassarr:latest
```

Prefer Docker Compose (building from this repository)?

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git
cd Bypassarr
cp .env.example .env          # optional (Windows: Copy-Item .env.example .env)
docker compose up -d --build
```

The API listens on `http://127.0.0.1:8191` on the host. From another container on the same Compose network, use `http://bypassarr:8191`.

### Use it with Prowlarr

Prowlarr routes through Bypassarr using **Indexer Proxies**, scoped per indexer by tags:

1. Open **Settings → Indexer Proxies → + → FlareSolverr**.
2. Set **Host** to `http://bypassarr:8191` if Prowlarr runs on the same Compose network (recommended). Use `http://127.0.0.1:8191` only when Prowlarr runs directly on the same host.
3. Add a **Tag** such as `bypassarr` (a proxy with no tags is disabled), then add that same tag to each indexer that needs Cloudflare solving.

Prowlarr sends requests through the proxy only when it detects a challenge and the indexer shares the tag. **Request Timeout** maps to FlareSolverr's `maxTimeout` (default 60 s, max 180 s).

### Use it with AIOStreams

Point AIOStreams at Bypassarr wherever it expects a FlareSolverr URL (for example `http://bypassarr:8191` on the same Docker network, or `http://127.0.0.1:8191` on the host). All standard `/v1` commands work out of the box.

## API

Send commands to `POST /v1`:

```bash
curl -s -X POST http://127.0.0.1:8191/v1 \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

Responses follow FlareSolverr's JSON shape (`status`, `message`, `solution` with `url`, `status`, `headers`, `response`, `cookies`, and `userAgent`, plus timestamps and `version`).

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Welcome message, version, and detected Chrome User-Agent |
| `GET /health` | Lightweight healthcheck (`{"status": "ok"}`) |
| `POST /v1` | FlareSolverr-compatible command endpoint (`request.get`, `request.post`, `sessions.create`, `sessions.list`, `sessions.destroy`) |
| `GET /stats` | Built-in HTML dashboard (`?format=json` for JSON): request counts, cache hit rate, uptime, concurrency, and recent failures |
| `GET :8192/metrics` | Optional Prometheus exporter when `PROMETHEUS_ENABLED=true` |

## Benchmarks

These are point-in-time observations, not guarantees. Cloudflare behavior, target state, IP reputation, network path, and browser version all affect real-world results.

### Live benchmark snapshot (Scraping Course demos, 2026-12-19 local Docker builds)

Sanitized aggregate from 15 records across successive local builds (not a single build). Pass times cover passing checks only:

| Target | Recorded result | Pass time | Notes |
| --- | --- | ---: | --- |
| `/cloudflare-challenge` | 7/7 PASS | 6.9–8.7 s | Expected content returned. |
| `/login/cf-antibot` | 6/8 passed | 6.9–7.4 s | One HTTP 500 after 60.3 s; one inconclusive content check. |

The last two runs each shared one container across both demos. Same-container reuse is a separate validation case from fresh-container solves.

### Historical cross-solver snapshot (2026-12-17, single runs)

One sample per solver/demo against the same Scraping Course demos. All recorded runs passed (HTTP 200, expected content present). Bypassarr was a local build; peers were locally available `latest` images.

| Target | Bypassarr | Reclassified | Byparr | FlareSolverr |
| --- | ---: | ---: | ---: | ---: |
| `/cloudflare-challenge` | 12.2 s | 11.8 s | 9.8 s | 12.3 s |
| `/login/cf-antibot` GET | 11.7 s | 11.8 s | 7.5 s | 12.3 s |

### Local overhead (warm fixture, not a Cloudflare solve)

Warm loopback cookie-setting page, 2026-12-17, one container per solver, 11 requests, median of last 10:

| Solver | No session | Reused browser session |
| --- | ---: | ---: |
| Bypassarr | 439 ms | 46 ms |
| FlareSolverr | 1021 ms | 122 ms |
| Byparr | 2248 ms | 2215 ms |
| Reclassified | fails on 2nd request | 48 ms |
| ObscuraSolverr | 12 ms | session create fails (HTTP 502) |

### Image footprint snapshot (2026-12-17, local amd64)

| Solver | Image size | Runtime |
| --- | ---: | --- |
| Bypassarr (this repo) | 1.20 GB | Google Chrome + nodriver, Python 3.13 |
| FlareSolverr | 1.07 GB | Debian Chromium + Selenium, Python 3.11 |
| Reclassified | 1.18 GB | Google Chrome + nodriver, Python 3.13 |
| Byparr | 3.62 GB | patched Firefox + Playwright, Python 3.14 |
| ObscuraSolverr | 265 MB | Rust binary, no bundled browser |

Smaller is not automatically better: ObscuraSolverr ships no browser and its README notes it does not yet solve Cloudflare managed challenges (Turnstile interstitials).

> **Historical same-container caveat (2026-12-17):** one earlier run reused one container for `/cloudflare-challenge` then `/login/cf-antibot`; Bypassarr and Reclassified returned an empty body despite HTTP 200, while fresh retests passed. Single samples and aggregates are not guarantees; do not load-test public sites.

### Reproduce locally

```bash
docker build -t bypassarr:latest .
docker pull ghcr.io/reclassified/flaresolverr:latest
docker pull ghcr.io/thephaseless/byparr:latest
docker pull ghcr.io/flaresolverr/flaresolverr:latest
pwsh bench/run-local.ps1 -All -Challenges
```

`-Challenges` sends one GET per fixed demo to a fresh container per solver/demo (no warmup, no retries). Omit `-Pull` so your local `bypassarr:latest` build is not replaced.

## Settings

Defaults work for most installations. Copy `.env.example` to `.env` to override any of the variables below when using `compose.yaml`:

| Variable | Default | When to change it |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host bind/port published by Compose. Set `BYPASSARR_BIND=0.0.0.0` only on a trusted network |
| `HOST` / `PORT` | `0.0.0.0` / `8191` | Listen address inside the container |
| `TZ` | `UTC` | Container timezone |
| `LOG_LEVEL` / `LOG_FILE` / `LOG_HTML` | `info` / *(none)* / `false` | Log verbosity, optional log file path, or HTML dumps for debugging |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Run Chrome headless; skip images, CSS, and fonts |
| `COOKIE_CACHE_TTL` | `1800` | Seconds to reuse `cf_clearance` per origin for eligible anonymous cookie-only reads |
| `TURNSTILE_CACHE_TTL` | `240` | Seconds to reuse a solved Turnstile token for the same sitekey/origin; `0` disables |
| `ALLOW_PRIVATE_URLS` | `false` | Allow target/proxy URLs resolving to private, loopback, link-local, or metadata addresses. Enable only for trusted callers or local fixtures |
| `MAX_CONCURRENT_SOLVES` | ~1 per 3 cores | Cap on simultaneous browser solves; `0` disables |
| `SESSION_MAX_MEMORY_MB` | `2048` | Linux RSS ceiling (MB) for a session Chrome subtree; exceeding it recreates the browser; `0` disables |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge clears |
| `HTTP_PROBE_FIRST` / `HTTP_PROBE_TIMEOUT` | `false` / `10` | Try a plain HTTP GET first and skip Chrome if no challenge is detected. Not for JS-rendered pages; session, proxy, cookie, header, wait, screenshot, tab, and cookie-only requests still use Chrome |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(none)* | Default outbound proxy (per-request `proxy` overrides) |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` | `none` / *(none)* | `capsolver` or `twocaptcha` when a challenge needs an external solver |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_PORT` | `false` / `8192` | Enable Prometheus metrics on `/metrics` |
| `IGNORE_CERTIFICATE_ERRORS` | `true` | Pass `--ignore-certificate-errors` to Chrome; set `false` for stricter TLS verification |

## Security

- **No built-in API authentication.** Keep the default `127.0.0.1` loopback bind, or expose Bypassarr only on a trusted private network behind a firewall.
- **SSRF protection is on by default.** Target and proxy URLs that resolve to private, loopback, link-local, or cloud-metadata addresses are rejected unless `ALLOW_PRIVATE_URLS=true` is explicitly set. Browser-driven navigation can still follow redirects or hit DNS rebinding TOCTOU windows, so keep the service on a trusted network.
- **Protect credentials and logs.** Keep proxy and captcha keys in `.env` (never committed). Avoid leaving `LOG_HTML=true` or `LOG_LEVEL=debug` enabled in production if pages contain sensitive data.
- **Operational endpoints.** `/stats` and the optional Prometheus `/metrics` port expose runtime metadata and should also be restricted to trusted networks.

## Run from source

Bypassarr targets Python 3.13 (matching the Docker image). Create a virtual environment once, install dependencies, and run the offline test suite:

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r test-requirements.txt
$env:PYTHONPATH='src'; .venv\Scripts\python.exe -m unittest discover -s tests -t .
```

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r test-requirements.txt
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
```

Start the server locally with `.venv\Scripts\python.exe src/flaresolverr.py` (or `.venv/bin/python src/flaresolverr.py` on Linux/macOS), provided Chrome or Chromium is installed on the host.

## Troubleshooting

- **Challenges time out:** raise `maxTimeout` in the request (Prowlarr caps proxy timeout at 180 s) and verify the container has outbound network access to the target.
- **Solves queue up:** `MAX_CONCURRENT_SOLVES` is limiting concurrency; raise it only if the host has enough CPU and RAM for additional Chrome instances.
- **Chrome fails to start:** make sure `--shm-size 1g` is set (included in `compose.yaml`), then inspect `docker compose logs bypassarr`.
- **Port 8191 is already in use:** set `BYPASSARR_PORT` in `.env` (or change `-p 127.0.0.1:<port>:8191`).
- **Private or local URLs are rejected:** set `ALLOW_PRIVATE_URLS=true` only when testing local fixtures or trusted internal targets.

## Reference

- [compose.yaml](compose.yaml) — Docker Compose service definition.
- [.env.example](.env.example) — environment variable template.
- [docs/TESTING.md](docs/TESTING.md) — offline test inventory and Docker smoke checks.
- [docs/UPSTREAM.md](docs/UPSTREAM.md) and [docs/UPSTREAM-CHANGELOG.md](docs/UPSTREAM-CHANGELOG.md) — upstream FlareSolverr background and changelog.
- [LICENSE](LICENSE) — MIT license text.

## License

MIT for Bypassarr's own code. See [LICENSE](LICENSE).

Dependency note: [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x is licensed under AGPL-3.0. When distributing Bypassarr together with `nodriver`, AGPL obligations apply to the combined distributed work/service.

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras — original project and API shape.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) — `nodriver` fork Bypassarr's solver is derived from.
- [Byparr](https://github.com/ThePhaseless/Byparr) — related solver in the ecosystem.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) by ultrafunkamsterdam — CDP browser automation.
