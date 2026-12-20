<div align="center">

# Bypassarr

**FlareSolverr-compatible Cloudflare bypass proxy powered by real Chrome**

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2ea44f.svg" alt="License: MIT"></a>
  <a href="https://github.com/oOflyeyesOo/Bypassarr/pkgs/container/bypassarr"><img src="https://img.shields.io/badge/docker-ghcr.io%2Fooflyeyesoo%2Fbypassarr-2496ED?logo=docker&logoColor=white" alt="Docker image"></a>
  <a href="#api"><img src="https://img.shields.io/badge/API-FlareSolverr_compatible-f97316" alt="FlareSolverr compatible API"></a>
</p>

<p>
  <a href="#benchmarks">Benchmarks</a> &middot;
  <a href="#quick-start">Quick start</a> &middot;
  <a href="#use-it-from-prowlarr">Prowlarr</a> &middot;
  <a href="#api">API</a> &middot;
  <a href="#configuration">Configuration</a> &middot;
  <a href="#security">Security</a>
</p>

</div>

Bypassarr exposes the same `/v1` API Prowlarr, AIOStreams, and other FlareSolverr clients expect. Point an existing FlareSolverr URL at Bypassarr and keep the rest of the stack unchanged.

## Live benchmark snapshot (Scraping Course demos, 2026-12-19 local Docker builds)

Sanitized aggregate from 15 records across successive local builds (not one build). Times shown for passing checks only.

| Target | Recorded result | Pass time | Notes |
| --- | --- | ---: | --- |
| `/cloudflare-challenge` | 7/7 PASS | 6.9–8.7 s | Expected content returned. |
| `/login/cf-antibot` | 6/8 passed | 6.9–7.4 s | One HTTP 500 after 60.3 s; one inconclusive content check. |

The last two runs each shared one container across both demos. Same-container reuse is a separate validation case from fresh-container solves.

## What you get

<table>
<tr>
<td><strong>Drop-in API</strong><br/>Use existing FlareSolverr clients with <code>request.get</code>, <code>request.post</code> and session commands on <code>/v1</code>.</td>
<td><strong>Real Chrome</strong><br/>nodriver drives Chrome over CDP directly, with no Selenium layer in the solve path.</td>
</tr>
<tr>
<td><strong>Proxy workflows</strong><br/>Per-request proxy, persistent sessions, optional captcha-solver hooks, and Prometheus metrics.</td>
<td><strong>Operational controls</strong><br/>Concurrency cap, Linux session-memory recycling, health/stats endpoints, and loopback-first Docker defaults.</td>
</tr>
</table>

## Benchmarks

Point-in-time observations, not guarantees. Cloudflare behavior, target state, IP reputation, network path, and browser version all change results.

### Historical cross-solver snapshot (2026-12-17, single runs)

One sample per solver/demo against the same Scraping Course demos. All recorded runs passed (HTTP 200, expected content present). Bypassarr was a local build; peers were locally available `latest` images.

| Target | Bypassarr | Reclassified | Byparr | FlareSolverr |
| --- | ---: | ---: | ---: | ---: |
| `/cloudflare-challenge` | 12.2 s | 11.8 s | 9.8 s | 12.3 s |
| `/login/cf-antibot` GET | 11.7 s | 11.8 s | 7.5 s | 12.3 s |

### Local overhead (warm fixture, not a Cloudflare solve)

Warm loopback cookie-setting page, 2026-12-17, one container per solver, 11 requests, median of last 10.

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

Smaller is not automatically better: ObscuraSolverr ships no browser and its README states it does not yet solve Cloudflare managed challenges (Turnstile interstitials).

**Historical same-container caveat (2026-12-17):** one earlier run reused one container for challenge then `/login/cf-antibot`; Bypassarr and Reclassified returned an empty body despite HTTP 200, while fresh retests passed. **Limits:** single samples/aggregates are not averages or guarantees; do not load-test public sites.

### Reproduce locally

```bash
docker build -t bypassarr:latest .
docker pull ghcr.io/reclassified/flaresolverr:latest
docker pull ghcr.io/thephaseless/byparr:latest
docker pull ghcr.io/flaresolverr/flaresolverr:latest
pwsh bench/run-local.ps1 -All -Challenges
```

`-Challenges` sends one GET per fixed demo to a fresh container per solver/demo (no warmup, no retries). Do not use `-Pull`, which would replace the local `bypassarr:latest` build.

## Quick start

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git
cd Bypassarr
cp .env.example .env          # optional (Windows: Copy-Item .env.example .env)
docker compose up -d --build
```

API: `http://127.0.0.1:8191` on the host. Compose publishes loopback by default (`BYPASSARR_BIND=127.0.0.1`, `BYPASSARR_PORT=8191`) and stores `/config` in a named volume. From another container on the same compose network, use `http://bypassarr:8191`.

Without compose: `docker run -d --name bypassarr --shm-size 1g -p 127.0.0.1:8191:8191 bypassarr:latest` (after building).

## Use it from Prowlarr

Prowlarr calls Bypassarr through **Indexer Proxies**, scoped per indexer by tags:

1. **Settings -> Indexer Proxies -> + -> FlareSolverr**.
2. **Host**: `http://bypassarr:8191` when Prowlarr is on the same compose network (recommended). `http://127.0.0.1:8191` works only for native Prowlarr on the same host, not from another container.
3. **Tags**: add a tag such as `bypassarr` (a proxy with no tags is disabled), then add the same tag to indexers that should use it.

Prowlarr routes through the proxy only when it detects Cloudflare and the indexer shares the tag. The advanced **Request Timeout** is the FlareSolverr `maxTimeout` (default 60 s, maximum 180 s).

## AIOStreams compatibility

AIOStreams can point at Bypassarr wherever it expects a FlareSolverr URL (for example `http://bypassarr:8191`), using the same API commands.

## API

```bash
curl -s -X POST http://localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

Response follows FlareSolverr's JSON shape (`status`, `message`, `solution` with `url/status/headers/response/cookies/userAgent`, plus timestamps/version). `GET /health` returns health; `GET /stats` returns a dashboard (`?format=json` for JSON).

## Configuration

| Variable | Default | What it does |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host bind/port published by compose. Set `BYPASSARR_BIND=0.0.0.0` only on a trusted network. |
| `HOST` / `PORT` | `0.0.0.0` / `8191` | Listen address inside the container. |
| `LOG_LEVEL` / `LOG_FILE` / `LOG_HTML` | `info` / none / `false` | Log verbosity, optional file, optional HTML dumps for debugging. |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Run Chrome headless; skip images/media. |
| `COOKIE_CACHE_TTL` | `1800` | Seconds to reuse `cf_clearance` per origin for eligible anonymous cookie-only reads. |
| `TURNSTILE_CACHE_TTL` | `240` | Seconds to reuse a solved Turnstile token for the same sitekey/origin; `0` disables. |
| `ALLOW_PRIVATE_URLS` | `false` | Allow target/proxy URLs that resolve to private, loopback, link-local or metadata addresses. Enable only for trusted callers/local fixtures. |
| `MAX_CONCURRENT_SOLVES` | ~1 per 3 cores | Cap on simultaneous browser solves; `0` disables. |
| `SESSION_MAX_MEMORY_MB` | `2048` | Linux RSS ceiling (MB) for a session Chrome subtree; exceeding it recreates the browser; `0` disables. |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge clears. |
| `HTTP_PROBE_FIRST` / `HTTP_PROBE_TIMEOUT` | `false` / `10` | Try a plain HTTP GET first; skip browser only when no Cloudflare challenge is detected. Not for JS-rendered pages; session/proxy/cookies/headers/wait/screenshot/tabs/cookie-only requests still use browser. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | - | Default outbound proxy (per-request `proxy` overrides). |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` | `none` / - | `capsolver` or `twocaptcha` when a challenge needs one. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_PORT` | `false` / `8192` | Prometheus metrics endpoint. |
| `IGNORE_CERTIFICATE_ERRORS` | `true` | Chrome ignores certificate errors unless set to `false` (weaker TLS verification). |

Compose note: `.env` is read by Docker Compose for substitution, but it does NOT inject unlisted vars into `compose.yaml`. To set unlisted app vars such as `SESSION_MAX_MEMORY_MB` or `IGNORE_CERTIFICATE_ERRORS`, add them to the service `environment:` block (or use `docker run -e`).

## Security

- The API has **no authentication**. Keep the default loopback bind, or expose it only on a trusted network.
- By default, target and proxy URLs that resolve to private, loopback, link-local or metadata addresses are rejected. Set `ALLOW_PRIVATE_URLS=true` only when you fully trust callers and need local/internal targets. DNS rebinding/redirect-based SSRF is still possible, so keep the service on a trusted network.
- Do not publish it to the internet. For LAN access, set `BYPASSARR_BIND` deliberately and firewall the port.
- Keep captcha/proxy credentials in `.env` (never committed). `LOG_HTML=true`/debug logging can expose sensitive page content.
- `/stats` and the optional Prometheus endpoint expose operational metadata and should also be trusted-network only.

## Troubleshooting

- **Challenges time out** - raise `maxTimeout` (Prowlarr caps proxy timeout at 180 s) and confirm the container can reach the target.
- **Solves queue up** - `MAX_CONCURRENT_SOLVES` is limiting concurrency; raise only with enough host CPU/RAM.
- **Chrome fails to start** - run with `--shm-size 1g` (compose does) and inspect `docker compose logs bypassarr`.
- **Port 8191 is taken** - set `BYPASSARR_PORT`.
- **Compatibility details** - see [docs/TESTING.md](docs/TESTING.md) and [docs/UPSTREAM.md](docs/UPSTREAM.md).

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras - original project and API shape.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) - nodriver fork Bypassarr's solver comes from.
- [Byparr](https://github.com/ThePhaseless/Byparr) - related solver in the ecosystem.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) by ultrafunkamsterdam - browser automation.

## License

MIT for Bypassarr's own code. See [LICENSE](LICENSE).

Dependency note: [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x is AGPL-3.0. When distributing Bypassarr together with nodriver, AGPL obligations apply to the combined distributed work/service.
