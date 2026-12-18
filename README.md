# Bypassarr

A FlareSolverr-compatible Cloudflare bypass proxy for AIOStreams, Prowlarr and anything else that expects a FlareSolverr URL. [nodriver](https://github.com/ultrafunkamsterdam/nodriver) drives a real Chrome.

Forked from the [Reclassified nodriver fork of FlareSolverr](https://github.com/Reclassified/FlareSolverr) (MIT), itself a fork of [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras.

## Live challenge results (single runs)

| Target | Bypassarr | Reclassified | Byparr | FlareSolverr |
| --- | --- | --- | --- | --- |
| `/cloudflare-challenge` | 12.176 s | 11.798 s | 9.841 s | 12.274 s |
| `/login/cf-antibot` GET (email and password fields, no login) | 11.729 s | 11.756 s | 7.498 s | 12.312 s |

One sample per solver and demo, measured 2026-12-17 against Scraping Course's public Cloudflare demos; all eight passed (HTTP 200, expected content present). Bypassarr is the local build and the peers are local `latest` tags. Single runs are not averages and not proof of general success - different hosts, targets and network conditions will give different results.

### Historical note (same-container sequence)

An earlier run reused one container for the challenge page and then `/login/cf-antibot`: Bypassarr and Reclassified returned an empty body despite HTTP 200, though fresh retests of both passed. A rebuilt local two-path Docker fixture passes, but that is not a live same-container retest.

## Reproduce locally

```bash
docker build -t bypassarr:latest .
docker pull ghcr.io/reclassified/flaresolverr:latest
docker pull ghcr.io/thephaseless/byparr:latest
docker pull ghcr.io/flaresolverr/flaresolverr:latest
pwsh bench/run-local.ps1 -All -Challenges
```

`-Challenges` sends one GET per fixed ScrapingCourse demo to a fresh container for every solver and demo, with no warmup and no retries - not the same-container sequence in the historical note. The pulls are the exact preset refs from `bench/run-local.ps1`; do not use its `-Pull` switch, which would also replace the local `bypassarr:latest` build.

## Quick start

Docker, a free host port (`8191` by default), and roughly 0.5 GB of RAM plus 3 cores per concurrent browser solve.

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git
cd Bypassarr
cp .env.example .env          # optional (Windows: Copy-Item .env.example .env)
docker compose up -d --build
```

It is up at `http://127.0.0.1:8191` on the host: compose builds the image from this checkout, publishes loopback by default (`BYPASSARR_BIND=127.0.0.1`, `BYPASSARR_PORT=8191`), and keeps `/config` in the named `config` volume. From another container on the same compose network, use `http://bypassarr:8191`.

Without compose, build and run the image directly:

```bash
docker build -t bypassarr:latest .
docker run -d --name bypassarr --shm-size 1g -p 127.0.0.1:8191:8191 bypassarr:latest
```

## Use it from Prowlarr

Prowlarr calls it through **Indexer Proxies**, scoped per indexer by tags:

1. **Settings -> Indexer Proxies -> + -> FlareSolverr**.
2. **Host**: `http://bypassarr:8191` when Prowlarr is on the same compose network (recommended). `http://127.0.0.1:8191` only works for a native Prowlarr on the same host - not from another container. Over the LAN, set `BYPASSARR_BIND` to a LAN address and allow the port in your firewall.
3. **Tags**: add a tag such as `bypassarr`. A FlareSolverr proxy with no tags is disabled.
4. Add the same tag to every indexer that should use it (indexer -> Tags).

Prowlarr routes through the proxy only when it detects Cloudflare, and only for indexers sharing the tag. The advanced **Request Timeout** is the FlareSolverr `maxTimeout` (default 60 s, maximum 180 s).

## AIOStreams compatibility

AIOStreams can reach Bypassarr at `http://bypassarr:8191` wherever it configures a FlareSolverr URL. Same API, same commands, nothing extra to configure.

## What it does

- **FlareSolverr API on 8191** - `POST /v1` with `request.get`, `request.post`, `sessions.create`, `sessions.list` and `sessions.destroy`, plus `GET /health` and `GET /stats`.
- **Real Chrome, no Selenium** - nodriver drives Chrome over CDP directly.
- **Cookie reuse** - only `cf_clearance` is shared, per origin, on eligible anonymous cookie-only reads, for `COOKIE_CACHE_TTL` seconds; a hit returns cookies, not a full page.
- **Concurrency cap** - `MAX_CONCURRENT_SOLVES` bounds simultaneous browser solves (default ~1 per 3 cores; `0` disables it).
- **Proxy and captcha hooks** - a per-request `proxy` object or `PROXY_URL` for everything; Capsolver and 2Captcha for challenge types that need one.
- **Observability** - the `/stats` dashboard (`?format=json` for JSON) and a Prometheus endpoint on `8192` when `PROMETHEUS_ENABLED=true`.
- **Multi-arch** - Google Chrome on amd64, Debian Chromium on arm64.

## Footprint

Image sizes measured 2026-12-17 from local amd64 images (`docker image ls`). They move with the Chrome release baked in, so treat them as a snapshot, not a guarantee.

| Solver | Image size | What it runs |
| --- | --- | --- |
| Bypassarr (this checkout) | 1.20 GB | Google Chrome + nodriver, Python 3.13 |
| FlareSolverr | 1.07 GB | Debian Chromium + Selenium, Python 3.11 |
| Reclassified | 1.18 GB | Google Chrome + nodriver, Python 3.13 |
| Byparr | 3.62 GB | patched Firefox + Playwright, Python 3.14 |
| ObscuraSolverr | 265 MB | one Rust binary, own V8-based engine, no Chrome/Firefox |

Byparr is several times larger because it bundles a patched Firefox plus the Playwright stack. ObscuraSolverr is the smallest because it ships no browser binaries at all - but its own README says it does not yet solve Cloudflare managed challenges (Turnstile interstitials), so small does not mean it works everywhere. Bypassarr drives a real Chrome, which is what the challenge pages are built to run in.

## Local latency

Warm local fixture (a cookie-setting page served on loopback, no Cloudflare challenge), 2026-12-17, one container per solver, 11 requests, median of the last 10 in ms. "Session" reuses one named browser session; "no session" lets the service do whatever it does per request.

| Solver | No session | Reused session |
| --- | --- | --- |
| Bypassarr | 439 | 46 |
| FlareSolverr | 1021 | 122 |
| Byparr | 2248 | 2215 |
| Reclassified | fails on the 2nd request | 48 |
| ObscuraSolverr | 12 | session create fails (HTTP 502) |

An older Bypassarr build from before the same-host fix failed on the 2nd request exactly like Reclassified. These are local fixture numbers, not live-solve numbers: on a real challenge the Cloudflare wait dominates, which is why the live table above is much closer between solvers. ObscuraSolverr's 12 ms is real but it does not solve managed challenges.

## API

```bash
curl -s -X POST http://localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

The response is FlareSolverr's JSON: `status`, `message` and a `solution` with the page (`url`, `status`, `headers`, `response`, `cookies`, `userAgent`), plus start/end timestamps and the version. Sessions work the same way: create one with `sessions.create` and a name, pass `"session": "<name>"` to `request.get`, then `sessions.destroy`.

## Configuration

| Variable | Default | What it does |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address and port compose publishes. Set `BYPASSARR_BIND=0.0.0.0` only on a trusted network. |
| `HOST` / `PORT` | `0.0.0.0` / `8191` | Where the API listens inside the container. |
| `LOG_LEVEL` / `LOG_FILE` / `LOG_HTML` | `info` / none / `false` | Log verbosity, optional log file, dump challenge HTML. |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Run Chrome headless; skip images and media. |
| `COOKIE_CACHE_TTL` | `1800` | Seconds `cf_clearance` is reused per origin for eligible anonymous cookie-only reads. |
| `TURNSTILE_CACHE_TTL` | `240` | Seconds a solved Turnstile token is reused for the same sitekey and origin; `0` disables. Tokens are single-use, so a cached one only helps callers that have not consumed it yet. |
| `MAX_CONCURRENT_SOLVES` | ~1 per 3 cores | Cap on simultaneous browser solves; `0` disables the cap. |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge clears. |
| `HTTP_PROBE_FIRST` / `HTTP_PROBE_TIMEOUT` | `false` / `10` | Try a plain HTTP GET first and skip the browser when the page has no Cloudflare challenge. Faster for static pages; the response is not JavaScript-rendered, and requests with a session, proxy, cookies, headers, wait, screenshot, `tabs_till_verify` or cookie-only mode always use the browser. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | - | Outbound proxy for every request (a per-request `proxy` object overrides it). |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` | `none` / - | `capsolver` or `twocaptcha` when a challenge needs one. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_PORT` | `false` / `8192` | Prometheus metrics endpoint. |

## Security

The compose default publishes `127.0.0.1:8191` - loopback only. Keep it on loopback or a trusted LAN: the API has no authentication, so do not expose it to the internet. If you need it from another machine, set `BYPASSARR_BIND` to a LAN address (or put it behind a reverse proxy you control). Keep captcha and proxy credentials in `.env`, never committed.

## Troubleshooting

- **Challenges time out** - raise `maxTimeout` (Prowlarr's proxy timeout is capped at 180 s) and check that the container can reach the target.
- **Solves queue up** - you are at the concurrency cap; raise `MAX_CONCURRENT_SOLVES` only if the host has the cores and RAM.
- **Chrome fails to start** - give the container `--shm-size 1g` (compose does) and check `docker logs bypassarr`.
- **Port 8191 is taken** - set `BYPASSARR_PORT` in `.env`.

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras - the API shape and the original project.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) - the nodriver fork Bypassarr's solver comes from (v3.9.0).
- [Byparr](https://github.com/ThePhaseless/Byparr) - the other solver in the lineage.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) by ultrafunkamsterdam - the browser automation underneath.

The name "bypassarr" is just the bypass arrangement for an AIOStreams stack.

## License

MIT, the same as FlareSolverr. See [LICENSE](LICENSE), which keeps the upstream copyright notices.