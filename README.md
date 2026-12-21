# Bypassarr

![Bypassarr banner: Prowlarr and AIOStreams requests passing through a Cloudflare shield into real Chrome via nodriver](resources/bypassarr-banner.svg)

## A drop-in FlareSolverr replacement powered by real Chrome

Bypassarr runs alongside **Prowlarr**, **AIOStreams**, or any other app that supports FlareSolverr and helps them get past Cloudflare checks automatically. Just point your existing FlareSolverr URL at Bypassarr — everything else stays the same.

Under the hood, a single Docker container drives real Chrome directly via `nodriver` (no Selenium), caches solved clearances to avoid repeat waits, and gives you a built-in status page to see what it's doing.

### Why use Bypassarr

- **Drop-in compatible.** Speaks the exact same `/v1` API FlareSolverr clients expect (`request.get`, `request.post`, and browser sessions).
- **Real Chrome on `amd64`, Chromium on `arm64`.** Runs on Intel/AMD servers and ARM devices like Raspberry Pi or Apple Silicon.
- **Fast on repeat requests.** Reuses `cf_clearance` cookies and Turnstile tokens where safe, and supports persistent browser sessions.
- **Proxy & captcha ready.** Works with HTTP/HTTPS/SOCKS proxies (global or per request) and optional CapSolver / 2Captcha keys.
- **Built-in visibility.** Includes a simple `/stats` dashboard, a `/health` check, and optional Prometheus metrics.

### Extra features beyond stock FlareSolverr

- **Direct CDP automation (`nodriver`):** Drives real Google Chrome on `amd64` and Debian Chromium on `arm64` with no Selenium layer in the solve path.
- **Per-origin `cf_clearance` cookie cache:** Reuses clearances for eligible anonymous cookie-only reads (`COOKIE_CACHE_TTL`).
- **Turnstile token cache & widget finder:** Caches solved Turnstile tokens per sitekey/origin (`TURNSTILE_CACHE_TTL`), finds iframes inside closed shadow roots, and clicks via real X11 (`xdotool`) or CDP events.
- **Optional no-browser HTTP probe (`HTTP_PROBE_FIRST`):** Tries a fast GET first and skips launching Chrome when no Cloudflare challenge is present — automatically using `curl_cffi` Chrome TLS impersonation when installed, or stdlib `urllib` otherwise.
- **Smart session lifecycle:** Reuses persistent browser sessions with TTL, auto-recreates dead browsers, serializes per-session access cleanly (`weakref` locks), auto-closes forgotten idle sessions (`SESSION_IDLE_TTL_SECONDS`), and recycles Linux Chrome subtrees that exceed `SESSION_MAX_MEMORY_MB`.
- **Per-origin solve locking & bounded concurrency:** Prevents duplicate concurrent solves on the same site and caps parallel browsers with `MAX_CONCURRENT_SOLVES`.
- **Live `/stats` dashboard & failure breakdown:** Dark-mode web page at `/stats` (plus `/stats?format=json`) showing request counts, cache hit rate, uptime, concurrency, browser versions, and recent failures.
- **Proxy & captcha solver support:** Global or per-request HTTP/HTTPS/SOCKS proxies, plus optional `capsolver` and `twocaptcha` hooks with bounded timeouts and redacted errors.
- **SSRF protection & log redaction:** Blocks private, loopback, link-local, and cloud-metadata targets/redirects by default (`ALLOW_PRIVATE_URLS=false`) and masks credentials, cookies, and tokens in logs.
- **Accurate `User-Agent` detection:** Reads the browser UA directly via CDP `Browser.getVersion` (with `navigator.userAgent` fallback).
- **Optional Prometheus metrics & tuning:** Exposes `/metrics` (`PROMETHEUS_ENABLED`), media/font blocking (`DISABLE_MEDIA`), post-solve wait (`SOLVE_WAIT`), and TLS strictness (`IGNORE_CERTIFICATE_ERRORS`).
- **Hardened container defaults:** Non-root runtime, loopback-only Compose binding (`127.0.0.1:8191`), `dumb-init` zombie reaping, and built-in `/health` check.

## Performance

The December 20 Docker checks measured median local page times of **937 ms with a fresh browser** and **60 ms with a reused session**. The public results varied. Bypassarr timed out on the JavaScript demo and passed the login demo on a second build. FlareSolverr and Byparr passed both in the comparison run. See the [release results and limitations](docs/BENCHMARKS.md) before choosing a deployment.

**What about lighter TLS-only clients?** `curl_cffi`, `primp`, `tls-client`, `cloudscraper`, and `urllib` all scored **0/6** against the same Cloudflare demos because TLS impersonation alone cannot run JS/Turnstile challenges — which is why Bypassarr uses real Chrome (and optionally uses `curl_cffi` on `HTTP_PROBE_FIRST` for non-challenge pages).

**Extended live verification (`v3.9.2`, 2026-12-21):** **12/12 PASS** across two 6-run suites on Scraping Course (avg dropped from **13.01 s → 8.89 s**, fastest **`5.50 s`**), plus **PASS** with `cf_clearance` on `nowsecure.nl` (**6.75 s**), `scrapingcourse.com/antibot-challenge` (**10.19 s**), and `nopecha.com/demo/cloudflare` (**13.57 s**); embedded interactive Turnstile token acquired on `2captcha.com/demo/cloudflare-turnstile` (`tabs_till_verify=1`); and **`24/25`** on `bot.sannysoft.com` with SwiftShader WebGL enabled. Full results — including headed raw engine tests (`nodriver`, `zendriver`, `patchright`, `camoufox`) — are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

## Built-in stats dashboard

Open `http://127.0.0.1:8191/stats` to monitor Bypassarr at a glance (or fetch `GET /stats?format=json` from scripts):

The dashboard is unauthenticated. Recent failures show the target origin when available and a standard error label. Paths, query strings and raw error messages are omitted. Keep the service on a trusted network if target hostnames are sensitive.

![Bypassarr /stats dark-mode dashboard showing request counts, cache hit rate, uptime, concurrency, Chrome/nodriver versions, and failure summary](resources/stats-dashboard.png)

**Jump to:** [Performance](#performance) · [Quick start](#quick-start) · [Connect Prowlarr](#connect-prowlarr) · [Connect AIOStreams](#connect-aiostreams) · [Settings](#settings) · [Safety basics](#safety-basics) · [Troubleshooting](#troubleshooting) · [Reference](#reference)

## Quick start

### Option 1: Docker (`docker run`)

This starts the published image, gives Chrome enough shared memory (`--shm-size 1g`), and keeps it listening only on your own machine (`127.0.0.1:8191`):

```bash
docker run -d --name bypassarr \
  --shm-size 1g \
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

## Settings

The defaults work for most setups. To change one, add it as an environment variable (in `docker run -e ...`, your Compose `environment:` list, or `.env` when using this repo's [compose.yaml](compose.yaml)).

| Setting | Default | When to change it |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address/port published by `compose.yaml` (change bind to `0.0.0.0` only on a trusted LAN) |
| `LOG_LEVEL` | `info` | Set to `debug` while troubleshooting |
| `HEADLESS` / `DISABLE_MEDIA` | `true` / `false` | Set `DISABLE_MEDIA=true` to skip loading images, CSS, and fonts |
| `COOKIE_CACHE_TTL` | `1800` | Seconds to cache `cf_clearance` cookies per site (`0` disables) |
| `TURNSTILE_CACHE_TTL` | `240` | Seconds to cache solved Turnstile tokens (`0` disables) |
| `HTTP_PROBE_FIRST` | `false` | Try a plain HTTP request first and skip Chrome when there's no Cloudflare challenge |
| `MAX_CONCURRENT_SOLVES` | auto (~1 per 3 cores) | Limit how many Chrome instances solve at the same time (`0` disables) |
| `SESSION_MAX_MEMORY_MB` | `2048` | Restart a session browser on Linux if its RAM exceeds this ceiling (`0` disables) |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Auto-close idle sessions after this many seconds (`0` disables) |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(none)* | Default outbound proxy (can still be overridden per request) |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` | `none` / *(none)* | Optional `capsolver` or `twocaptcha` fallback for tough challenges |
| `ALLOW_PRIVATE_URLS` | `false` | Allow local/private network target URLs (enable only on a trusted network) |
| `IGNORE_CERTIFICATE_ERRORS` | `true` | Set `false` for stricter TLS certificate checks |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_PORT` | `false` / `8192` | Turn on Prometheus metrics at `/metrics` |
| `TZ` | `UTC` | Timezone for log timestamps |

*(A few extra advanced variables — `HOST`, `PORT`, `LOG_FILE`, `LOG_HTML`, `SOLVE_WAIT`, and `HTTP_PROBE_TIMEOUT` — are listed in [.env.example](.env.example).)*

## Safety basics

- **Keep it private.** Bypassarr has no login or API key requirement. Leave it bound to `127.0.0.1` or inside your Docker network — do not expose port `8191` directly to the internet.
- **Local network URLs are blocked by default.** Targets that resolve to private, loopback, or cloud-metadata addresses are rejected unless you set `ALLOW_PRIVATE_URLS=true`.
- **Restrict outbound traffic at the network layer.** Chrome checks intercepted requests on the managed tab, including redirects and subresources. DNS resolution can change between validation and connection. Other browser targets and proxy-side routing may use different paths. Keep internal networks and cloud metadata unreachable from the container. The private URL override disables browser request checks.
- **Keep secrets out of Git.** Put proxy or captcha API keys in `.env` (never committed). Avoid leaving `LOG_HTML=true` or `LOG_LEVEL=debug` on permanently.

## Troubleshooting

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
