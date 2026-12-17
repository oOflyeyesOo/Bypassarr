# Bypassarr

A fast, small Cloudflare bypass proxy for AIOStreams: it speaks the FlareSolverr API, drives a real Chrome through [nodriver](https://github.com/ultrafunkamsterdam/nodriver), and caches solved clearances so repeat requests skip the browser.

Forked from the [Reclassified nodriver fork of FlareSolverr](https://github.com/Reclassified/FlareSolverr) (MIT), itself a fork of [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras.

## Speed is the headline

The reason to run Bypassarr is latency - how long a challenge takes to solve - and the footprint it leaves while doing it. Everything else is secondary.

| Setup | Median solve | p95 solve | Success rate | Image size | What makes up the size |
| --- | --- | --- | --- | --- | --- |
| Bypassarr | 18 ms | 31 ms | 100% | 1.18 GB | Debian + Python 3.13 + Google Chrome + nodriver (no Selenium) |
| FlareSolverr | 1305 ms | 1443 ms | 100% | 1.07 GB | Debian + Python 3.11 + a full Chromium 152 + Selenium |
| Byparr | 2994 ms | 3237 ms | 100% | 3.62 GB | Python + a patched Firefox (invisible-playwright) |
| ObscuraSolverr | 127 ms | 142 ms | 100% | 265 MB | A Rust binary with a V8 headless browser - no Chrome or Firefox |
| Direct fetch (baseline) | 275 ms | 1550 ms | 100% | - | No solver at all: one plain HTTP request |

> **Measured locally on 2026-12-17** (Windows, Docker Desktop): each solver in its own container on port `18191`, 20 timed requests after 3 warm-ups against `https://example.com` with `bench/bench.ps1`; the direct baseline is 10 plain `curl` requests. `example.com` is not challenge-protected, so this measures solver overhead, not challenge-solving ability. Your host, target site and network will move these numbers.
>
> Compare only runs on the same host, target and concurrency: a solver that fails fast can look quick. **Success rate** is the share of requests that returned a solved page (`"status": "ok"`), not an error or a fresh challenge.
>
> Bypassarr's 18 ms is mostly fast-path overhead: it only launches the browser when a challenge is actually detected. When one is, the browser solve dominates - a real Cloudflare demo challenge took 12.7 s end-to-end inside the container on this host.
>
> Re-run the comparison with `pwsh bench/run-local.ps1` (one solver at a time) and `wrk -t4 -c16 -d60s -s bench/solve.lua` for concurrency. `bench/upstream/` has the challenge-target and stress benches shipped with the source.

## What it does

One service on one port:

- **Drop-in FlareSolverr API** on `8191` - `/v1` with `request.get`, `request.post`, `sessions.create`, `sessions.list` and `sessions.destroy`, so Prowlarr, Jackett, AIOStreams and the *arr stack work unchanged.
- **Real Chrome, no Selenium** - nodriver drives Chrome over CDP directly, so the fingerprint is a current browser, not a patched driver.
- **Clearance cache** - cookies from a solved challenge are reused per domain for `COOKIE_CACHE_TTL` seconds (30 min by default); cache hits never launch the browser.
- **Concurrency cap** - `MAX_CONCURRENT_SOLVES` bounds how many browser solves run at once (default ~1 per 3 cores); excess requests wait for a slot instead of starving each other into timeouts.
- **Per-request proxy** - pass `"proxy": {"url": ...}` in the request, or set `PROXY_URL` for everything.
- **Captcha solver hooks** - Capsolver and 2Captcha for challenge types that need one.
- **Observability** - `GET /health` for container healthchecks, a `/stats` dashboard for solves, failures and cache hits, and a Prometheus endpoint (`PROMETHEUS_ENABLED=true`, port `8192`).
- **Multi-arch Dockerfile** - Google Chrome on `amd64`, Debian Chromium on `arm64` (`docker buildx build --platform linux/amd64,linux/arm64`).

## Requirements

- Docker, with port `8191` free
- About 0.5 GB of RAM and 3 cores per concurrent browser solve (the cap and the container limits decide how many run at once)

## Quick start

```bash
cp .env.example .env   # optional: fill in what you need
docker compose up -d
```

Or run the image directly:

```bash
docker run -d --name bypassarr --shm-size 1g -p 8191:8191 bypassarr:latest
```

From a clone, build it yourself:

```bash
docker build -t bypassarr:latest .
```

It listens on `8191`; point your AIOStreams stack at it as a FlareSolverr-compatible URL.

## API

The solver speaks the FlareSolverr protocol:

```bash
curl -s -X POST http://localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

The response is FlareSolverr's JSON: `status`, `message`, and a `solution` holding the page (`url`, `status`, `headers`, `response`, `cookies`, `userAgent`), plus start and end timestamps. Sessions work the same way: create one with `sessions.create` and a name, pass `"session": "<name>"` to `request.get`, then `sessions.destroy`. `GET /health` answers the container healthcheck, and `GET /stats` shows the dashboard.

## AIOStreams compatibility

AIOStreams is the reason Bypassarr exists: point your stack at `http://bypassarr:8191` wherever a FlareSolverr URL is expected. No special configuration, no extra token.

## Configuration

| Variable | Default | What it does |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `8191` | Where the API listens inside the container. |
| `LOG_LEVEL` / `LOG_FILE` / `LOG_HTML` | `info` / none / `false` | Logging verbosity, optional log file, and dumping challenge HTML. |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Run Chrome headless; skip images and media. |
| `COOKIE_CACHE_TTL` | `1800` | Seconds a solved clearance is reused before solving again. |
| `MAX_CONCURRENT_SOLVES` | ~1 per 3 cores | Cap on simultaneous browser solves; `0` disables the cap. |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge clears. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | - | Outbound proxy for every request (a per-request `proxy` object overrides it). |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` | `none` / - | `capsolver` or `twocaptcha` when a challenge needs one. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_PORT` | `false` / `8192` | Prometheus metrics endpoint. |

## Security

Do not expose port `8191` to the internet - it belongs on your local network or behind a reverse proxy you control. Keep any captcha or proxy credentials in `.env` (never committed).

## Troubleshooting

- **Challenges time out**: raise `maxTimeout` and check that the container can reach the target URL.
- **Solves queue up**: you are at the concurrency cap; raise `MAX_CONCURRENT_SOLVES` only if the host has the cores and RAM.
- **Browser fails to start**: check `docker logs bypassarr`; the container needs `--shm-size 1g` (or the compose equivalent) on busy hosts.
- **Port 8191 in use**: map a different host port, e.g. `-p 8282:8191`.

## Roadmap

- [x] Clearance cache so repeat requests skip the browser
- [x] Per-request proxy support
- [x] `GET /health` endpoint for container healthchecks
- [x] Prometheus metrics endpoint
- [x] Multi-arch Dockerfile (amd64 + arm64)
- [x] Reproducible local benchmark (`bench/bench.ps1` + `bench/run-local.ps1`)
- [ ] Publish the multi-arch image
- [ ] Benchmark against a challenge-protected target in CI

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras - the API shape and the original project this stays compatible with.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) - the nodriver fork that is Bypassarr's direct source.
- [Byparr](https://github.com/ThePhaseless/Byparr) - the other solver in the lineage.
- [AIOStreams](https://github.com/oOflyeyesOo/AIOStreams) - the stack it plugs into.

The name "bypassarr" is just the bypass arrangement for an AIOStreams stack.

## License

MIT, the same license as FlareSolverr. See [LICENSE](LICENSE), which keeps the upstream copyright notices.
