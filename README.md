# Bypassarr

**A FlareSolverr-compatible browser service for Prowlarr and AIOStreams.** Run Chrome in one Docker container and connect through the familiar `/v1` API.

[Quick start](#quick-start) · [Prowlarr](#connect-prowlarr) · [AIOStreams](#connect-aiostreams) · [Benchmarks](docs/BENCHMARKS.md) · [Latest release](https://github.com/oOflyeyesOo/Bypassarr/releases/latest)

## Performance

| **41 ms** | **43 ms** | **13.94 pages/s** | **10,000 of 10,000** |
| :---: | :---: | :---: | :---: |
| Fastest session request | Median session request | Four workers | Pages verified in two hours |

On local pages, reusing a browser cut the median request time from **866 ms to 43 ms**. The timings come from the published v3.9.3 image. The two-hour run used the release candidate.

### JavaScript rendering on local pages

Bypassarr had the **lowest median time in all three tests**. Each service rendered the same pages three times without a named session. Lower times are better.

| Service | Render on load | Delayed update | Delayed redirect | Verified |
| :--- | ---: | ---: | ---: | ---: |
| **Bypassarr v3.9.3** | **899 ms** | **1,793 ms** | **1,797 ms** | 9 of 9 |
| FlareSolverr v3.5.2 | 2,247 ms | 3,163 ms | 3,207 ms | 9 of 9 |
| Byparr | 2,081 ms | 2,634 ms | 4,287 ms | 9 of 9 |

Both delayed tests requested a one-second wait. These numbers measure local rendering in isolated containers. In the [earlier public demo comparison](docs/BENCHMARKS.md#public-demo-comparison), Byparr had the lowest medians. [See test conditions and raw timings](docs/BENCHMARKS.md#local-javascript-rendering).

![Bypassarr banner: Prowlarr and AIOStreams requests passing through a Cloudflare shield into real Chrome via nodriver](resources/bypassarr-banner.svg)

## Why Bypassarr

- **Keep your existing clients.** Use the FlareSolverr API for GET, POST and named sessions. The release candidate passed a Prowlarr registration and search test with a synthetic indexer.
- **Reuse Chrome across requests.** Named sessions preserve cookies and browser state. Idle cleanup closes unused browsers after 30 minutes by default.
- **Control resource use.** Set limits for concurrent work and persistent sessions. Bypassarr recreates crashed session browsers and checks session memory on Linux.
- **Monitor one container.** Check `/health`, open the [stats dashboard](#built-in-stats-dashboard) or enable Prometheus metrics. The container runs as a non-root user.

[Settings](#settings) · [Safety basics](#safety-basics) · [Troubleshooting](#troubleshooting) · [Upgrade notes](CHANGELOG.md) · [Rollback](docs/RELEASE.md)

## Quick start

### Option 1: Docker (`docker run`)

This starts the published image, gives Chrome enough shared memory (`--shm-size 1g`), and keeps it listening only on your own machine (`127.0.0.1:8191`):

```bash
docker run -d --name bypassarr \
  --shm-size 1g --stop-timeout 35 --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8191:8191 \
  -v bypassarr-config:/config \
  --restart unless-stopped \
  ghcr.io/ooflyeyesoo/bypassarr:latest
```

### Option 2: Docker Compose

If you prefer Compose (for example, to run Bypassarr on the same Docker network as Prowlarr or AIOStreams):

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

To build from source instead, clone this repo, optionally copy `.env.example` to `.env`, and run `docker compose up -d --build`.

### Which URL should I use?

- **From your own computer (browser / curl):** `http://127.0.0.1:8191`
- **From another container on the same Docker network:** `http://bypassarr:8191`

Open `http://127.0.0.1:8191/stats` in your browser to see request counts, cache hits, uptime, and recent errors.

## Connect Prowlarr

1. Open Prowlarr and go to **Settings → Indexer Proxies → + → FlareSolverr**.
2. Set **Host** to `http://bypassarr:8191` (if Prowlarr is in the same Docker Compose network) or `http://127.0.0.1:8191` (if Prowlarr runs directly on your machine).
3. Add a **Tag**, such as `bypassarr`. *(Prowlarr disables any proxy that doesn't have a tag.)*
4. Add that same tag to each indexer that needs Cloudflare solving.

**Request Timeout** controls how long Bypassarr waits on a challenge (default 60 s, Prowlarr max 180 s).

## Connect AIOStreams

For AIOStreams stacks that use Prowlarr, configure the FlareSolverr indexer proxy in Prowlarr. The AIOStreams All Local bootstrap reads `FLARESOLVERR_URL`. Use `http://bypassarr:8191` when both services share a Docker network and Bypassarr has that service name. Use `http://127.0.0.1:8191` only when the client and solver share a host network namespace. Supply the base URL without `/v1`.

## Built-in stats dashboard

Open [the local dashboard](http://127.0.0.1:8191/stats) for request counts, cache hits, active browsers and recent errors. For automation use `GET /stats?format=json`. Keep this unauthenticated endpoint private because it can show target hostnames.

![Bypassarr dashboard with request counts, cache hits and browser versions](resources/stats-dashboard.png)

## Settings

The defaults work for most setups. To change one, add it as an environment variable (in `docker run -e ...`, your Compose `environment:` list, or `.env` when using this repo's [compose.yaml](compose.yaml)).

| Setting | Default | When to change it |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address/port published by `compose.yaml` (change bind to `0.0.0.0` only on a trusted LAN) |
| `LOG_LEVEL` | `info` | Set to `debug` while troubleshooting |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Set `DISABLE_MEDIA=true` to skip loading images, CSS, and fonts (`blockMedia` request alias also supported) |
| `WARM_BROWSER` / `WARM_POOL_SIZE` | `true` / `1` | Keep warm Chrome standby process(es) ready with a fresh isolated context per request (bounded by `MAX_CONCURRENT_SOLVES`) |
| `WARM_POOL_RECYCLE_USES` / `WARM_POOL_RECYCLE_SECONDS` / `WARM_POOL_IDLE_TIMEOUT` | `0` / `0` / `0` | Optional warm-pool recycling limits to curb long-lived browser memory growth (`0` disables) |
| `WARM_POOL_PREWARM_USES` | `0` | Start a replacement this many uses before the recycle limit. For example, use `6` with `WARM_POOL_RECYCLE_USES=700`. Requires temporary memory for two browsers. A zero lead or a lead at least as large as the limit disables early replacement. |
| `COOKIE_CACHE_TTL` | `1800` | Seconds to cache `cf_clearance` cookies per site (`0` disables) |
| `COOKIE_CACHE_FILE` | *(none)* | Optional path (e.g. `/config/cookie_cache.json`) to persist anonymous origin-scoped cookie cache entries across restarts |
| `TURNSTILE_CACHE_TTL` / `TURNSTILE_CACHE_MAX_ENTRIES` | `240` / `256` | Seconds and entry cap for cached anonymous Turnstile tokens (`0` TTL disables) |
| `HTTP_PROBE_FIRST` | `false` | Try a plain HTTP request (`curl_cffi` with Chrome TLS fingerprint) first and skip Chrome when there's no Cloudflare challenge |
| `CLEARANCE_REPLAY` | `true` | Replay cached `cf_clearance` cookies via `curl_cffi` on repeat anonymous GETs (zero overhead on cold hits; auto-falls back to Chrome on challenges or empty SPA shells) |
| `RESPONSE_CACHE_TTL` / `MAX_RESPONSE_CACHE_ENTRIES` / `MAX_RESPONSE_CACHE_BODY_BYTES` | `300` / `256` / `3145728` | Bounds for the anonymous-GET HTTP response cache used with `HTTP_PROBE_FIRST` |
| `BYPASSARR_API_TOKEN` | *(none)* | Optional bearer / `X-API-Key` token required on `/v1` and `/stats` (keeps `/health` and `/ready` open; leave unset for drop-in Prowlarr compatibility) |
| `WAITRESS_THREADS` | auto (`max(16, MAX_CONCURRENT_SOLVES * 4)`) | HTTP server worker threads so blocked solves don't starve `/health`, `/ready`, `/stats`, or cache hits |
| `MAX_CONCURRENT_SOLVES` | auto (~1 per 3 cores) | Limit how many Chrome instances solve at the same time (`0` disables) |
| `MAX_SESSIONS` | `8` | Maximum persistent sessions, including browsers starting up. Existing sessions can still be reused at capacity. Set `0` to disable. |
| `SESSION_MAX_MEMORY_MB` | `2048` | Restart a session browser on Linux if its RAM exceeds this ceiling (`0` disables) |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Seconds of inactivity after use before the server closes a session and discards its browser state (`0` disables). The server checks every 60 seconds or once per TTL, whichever is shorter. Busy sessions are skipped. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(none)* | Default outbound proxy (can still be overridden per request; warm pool stays active for the global proxy) |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` / `CAPTCHA_API_URL` | `none` / *(none)* / `https://2captcha.com` | Optional `capsolver` or `twocaptcha` fallback for tough challenges (`CAPTCHA_API_URL` overrides the 2captcha-compatible base URL) |
| `ALLOW_PRIVATE_URLS` | `false` | Allow local/private network target URLs (enable only on a trusted network) |
| `IGNORE_CERTIFICATE_ERRORS` | `false` | Setting `true` disables browser certificate checks. Prefer installing a trusted CA. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_HOST` / `PROMETHEUS_PORT` | `false` / `127.0.0.1` / `8192` | Turn on Prometheus metrics at `/metrics` |
| `TZ` | `UTC` | Timezone for log timestamps |

*(Extra advanced variables — `HOST`, `PORT`, `LOG_FILE`, `LOG_HTML`, `SOLVE_WAIT`, `HTTP_PROBE_TIMEOUT`, and `PROBE_MAX_BODY_BYTES` — are listed in [.env.example](.env.example).)*

### Clearance replay vs. HTTP probe

- **`CLEARANCE_REPLAY` (on by default)** allows eligible anonymous GETs to use cached credentials for the same origin. Turning it off also disables replay inside the HTTP probe. Responses fetched with a cached credential are excluded from the anonymous response cache.
- **`HTTP_PROBE_FIRST` (off by default)** enables a plain HTTP probe even on the first request. Set `CLEARANCE_REPLAY=false` to keep the probe cookie-free. Both transports reject oversized responses instead of returning partial pages. Redirects share the probe timeout.

The probe limit is `PROBE_MAX_BODY_BYTES` (defaults to `MAX_RESPONSE_CACHE_BODY_BYTES`, normally 3 MiB). It applies to feeds and HTML alike. An oversized response falls back to the browser if enough request time remains.

### Challenges tested & supported

The [direct HTTP checks on 2026-12-31](docs/BENCHMARKS.md#direct-http-checks) recorded 10 HTTP 200, 20 HTTP 403 and 5 HTTP 522 responses without running Bypassarr.

**[Public browser benchmark](docs/BENCHMARKS.md) from 2026-12-30 — 30/35 passed (85.7%) across five rounds.**
- Cloudflare JS / managed interstitial (`"Just a moment..."`): `scrapingcourse.com/cloudflare-challenge` (**6.08 s avg**, 5.60–6.55 s, `cf_clearance`)
- Cloudflare anti-bot login gate: `scrapingcourse.com/login/cf-antibot` (**6.06 s avg**, 5.79–6.35 s, `cf_clearance`)
- Cloudflare anti-bot challenge: `scrapingcourse.com/antibot-challenge` (**6.20 s avg**, 5.80–6.74 s, `cf_clearance`)
- Cloudflare CAPTCHA demo: `nopecha.com/demo/cloudflare` (**6.71 s avg**, 5.99–7.80 s, `cf_clearance`)
- Embedded interactive Cloudflare Turnstile widgets (`tabs_till_verify: 1`): `demo.turnstile.workers.dev` (**2.38 s**, `turnstile_token`), `2captcha.com/demo/cloudflare-turnstile` (**10.48 s avg**, 8.57–13.14 s, `turnstile_token`), and official Cloudflare dummy sitekeys (**0.65–2.03 s** on pass keys; clean `[turnstile_unsolved]` on always-fail)
- `nowsecure.nl` returned HTTP 522 in all five rounds. **0/5 passed.** The average time to error was 19.85 seconds.
- Browser fingerprint diagnostic: `bot.sannysoft.com` (**24 / 25** every run, 2.75 s avg, real WebGL via SwiftShader)

**Supported in code (not live-verified in our recorded runs):**
- DDoS-Guard interstitial detection (`CHALLENGE_TYPE_DDOS_GUARD`)
- External captcha-solver fallback (`capsolver` / `twocaptcha`) for higher-tier challenges

### Optional "fast mode" preset

Defaults prioritize strict browser fidelity and low idle RAM. When you want maximum speed for read-heavy `*arr` stacks (trading browser fidelity on edge cases for sub-100 ms probe/cache hits):

```env
HTTP_PROBE_FIRST=true
WARM_POOL_SIZE=2
COOKIE_CACHE_FILE=/config/cookie_cache.json
DISABLE_MEDIA=true
```

## Safety basics

- **Keep it private.** Bypassarr has no login by default (set `BYPASSARR_API_TOKEN` for bearer / `X-API-Key` auth on `/v1` and `/stats`). Leave it bound to `127.0.0.1` or inside your Docker network — do not expose port `8191` directly to the internet.
- **Local network URLs are blocked by default.** Targets that resolve to private, loopback, or cloud-metadata addresses are rejected unless you set `ALLOW_PRIVATE_URLS=true`.
- **Restrict outbound traffic at the network layer.** Chrome checks intercepted requests on the managed tab, including redirects and subresources. DNS resolution can change between validation and connection. Other browser targets and proxy-side routing may use different paths. Keep internal networks and cloud metadata unreachable from the container. The private URL override disables browser request checks.
- **Keep secrets out of Git.** Put proxy or captcha API keys in `.env` (never committed). Avoid leaving `LOG_HTML=true` or `LOG_LEVEL=debug` on permanently.

## Troubleshooting

If a two-CPU Docker limit causes intermittent rendering delays, see the [CPU affinity measurements and optional Compose override](docs/CPU-BENCHMARKS.md). The default deployment leaves CPU placement to the host.

- **Prowlarr says it can't connect:** If both apps are in Docker, `http://127.0.0.1:8191` points to Prowlarr's *own* container, not Bypassarr. Use `http://bypassarr:8191` on the same Docker network instead.
- **Challenges keep timing out:** Raise **Request Timeout** in Prowlarr (up to 180 s) and check that the container has outbound internet access.
- **Chrome crashes or fails to start:** Make sure `--shm-size 1g` (or `shm_size: 1gb` in Compose) is set, then run `docker logs bypassarr`.
- **Port 8191 is already in use:** Change the left side of the port mapping (e.g. `-p 127.0.0.1:8195:8191`) or set `BYPASSARR_PORT=8195` in `.env`.
- **Requests queue up slowly:** `MAX_CONCURRENT_SOLVES` limits simultaneous browsers; raise it only if you have spare CPU and RAM.

## API & developer quick start

Quick test from your terminal:

```bash
curl -s -X POST http://127.0.0.1:8191/v1 \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

| Endpoint | What it does |
| --- | --- |
| `POST /v1` | FlareSolverr-compatible command API |
| `GET /health` | Healthcheck (`{"status": "ok"}`) |
| `GET /ready` | Readiness status (event loop, concurrency, warm pool readiness) without launching a browser |
| `GET /stats` | Web dashboard (add `?format=json` for raw JSON) |
| `GET /` | Version and detected Chrome User-Agent |
| `GET :8192/metrics` | Prometheus metrics (when `PROMETHEUS_ENABLED=true`) |

To run tests locally (Python 3.13):

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r test-requirements.txt
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
```

*(Windows PowerShell: use `py -3.13 -m venv .venv`, `.venv\Scripts\python.exe`, and `$env:PYTHONPATH='src'`.)*

## Reference

- [docs/BENCHMARKS.md](docs/BENCHMARKS.md) — full benchmark history, caveats, and reproduction steps.
- [bench/results/README.md](bench/results/README.md) — sanitized raw benchmark logs.
- [docs/TESTING.md](docs/TESTING.md) — offline test inventory and Docker smoke checks.
- [compose.yaml](compose.yaml) and [.env.example](.env.example) — Compose and environment templates.
- [docs/UPSTREAM.md](docs/UPSTREAM.md) and [docs/UPSTREAM-CHANGELOG.md](docs/UPSTREAM-CHANGELOG.md) — upstream FlareSolverr background.

## License

MIT for Bypassarr's own code — see [LICENSE](LICENSE).

Dependency note: [nodriver](https://github.com/ultrafunkamsterdam/nodriver) 0.50.x is licensed under AGPL-3.0. If you distribute Bypassarr together with `nodriver`, AGPL obligations apply to the combined distributed work/service.

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) by Diego Heras — original project and API shape.
- [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) — `nodriver` fork Bypassarr's solver is derived from.
- [Byparr](https://github.com/ThePhaseless/Byparr) — related solver in the ecosystem.
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) by ultrafunkamsterdam — Chrome DevTools automation.
