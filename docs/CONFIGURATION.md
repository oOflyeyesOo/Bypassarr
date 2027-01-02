# Configuration

Defaults suit most installs. Set variables with `docker run -e`, Compose `environment:`, or a `.env` file. [`.env.example`](../.env.example) lists them all with comments. The tables below describe `main`; other branches use their own variable names, documented in [EDITIONS.md](EDITIONS.md).

## Network and access

| Setting | Default | Purpose |
| --- | --- | --- |
| `BYPASSARR_BIND` / `BYPASSARR_PORT` | `127.0.0.1` / `8191` | Host address and port published by `compose.yaml`. Bind `0.0.0.0` only on a trusted LAN. |
| `BYPASSARR_API_TOKEN` | *(unset)* | Optional bearer token or `X-API-Key` protecting `/v1` and `/stats`. `/health` and `/ready` stay open. |
| `ALLOW_PRIVATE_URLS` | `false` | Allow loopback, private and metadata targets. Enable only for trusted internal targets. |
| `IGNORE_CERTIFICATE_ERRORS` | `false` | Disable browser TLS verification. Prefer installing a trusted CA. |
| `WAITRESS_THREADS` | `max(16, MAX_CONCURRENT_SOLVES * 4)` | HTTP worker threads, so busy solves do not block `/health`, `/ready` or `/stats`. |

## Browser and warm pool

| Setting | Default | Purpose |
| --- | --- | --- |
| `HEADLESS` | `true` | Run Chrome headless. |
| `DISABLE_MEDIA` | `false` | Block media loading (images, CSS, fonts) to save bandwidth and time. |
| `WARM_BROWSER` / `WARM_POOL_SIZE` | `true` / `1` | Keep warm browser processes ready; each request gets a fresh isolated context. |
| `WARM_POOL_RECYCLE_USES` / `WARM_POOL_RECYCLE_SECONDS` / `WARM_POOL_IDLE_TIMEOUT` | `0` / `0` / `0` | Recycling limits that curb long-lived memory growth (`0` disables). |
| `WARM_POOL_PREWARM_USES` | `0` | Start a replacement browser this many uses before the recycle limit. Holds memory for two browsers while it runs. |
| `MAX_CONCURRENT_SOLVES` | auto (by CPU count) | Maximum concurrent browser tasks (`0` disables the limit). Raise it only with spare CPU and RAM. |
| `SOLVE_WAIT` | `0` | Extra seconds to wait after a challenge is solved before reading the page. |

## Sessions

| Setting | Default | Purpose |
| --- | --- | --- |
| `MAX_SESSIONS` | `8` | Maximum persistent sessions, including browsers still starting (`0` disables). |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Close inactive sessions after this many seconds (`0` disables). Busy sessions are skipped. |
| `SESSION_MAX_MEMORY_MB` | `2048` | On Linux, restart a session browser whose process tree exceeds this RAM (`0` disables). |

## Caching and HTTP probe

| Setting | Default | Purpose |
| --- | --- | --- |
| `HTTP_PROBE_FIRST` | `false` | Try a plain `curl_cffi` HTTP request before starting Chrome. Pages with no challenge markers are served without a browser. |
| `HTTP_PROBE_TIMEOUT` | `10` | Seconds allowed for the HTTP probe. |
| `PROBE_MAX_BODY_BYTES` | `MAX_RESPONSE_CACHE_BODY_BYTES` (3 MiB) | Body size limit for the probe. Oversized bodies are rejected, not truncated. |
| `CLEARANCE_REPLAY` | `true` | Reuse cached same-origin `cf_clearance` cookies for eligible anonymous GETs. Turning it off also disables replay inside `HTTP_PROBE_FIRST`. |
| `COOKIE_CACHE_TTL` / `COOKIE_CACHE_FILE` | `1800` / *(unset)* | Origin-scoped cookie cache lifetime (`0` disables) and optional JSON persistence path, e.g. `/config/cookie_cache.json`. |
| `RESPONSE_CACHE_TTL` | `1740` | Lifetime of the anonymous GET response cache (`0` disables). |
| `MAX_RESPONSE_CACHE_ENTRIES` / `MAX_RESPONSE_CACHE_BODY_BYTES` | `256` / `3145728` | Entry cap and per-response size cap for the response cache. |
| `TURNSTILE_CACHE_TTL` / `TURNSTILE_CACHE_MAX_ENTRIES` | `240` / `256` | Lifetime and entry cap for the anonymous Turnstile token cache (`0` TTL disables). |

## CAPTCHA and proxy

| Setting | Default | Purpose |
| --- | --- | --- |
| `CAPTCHA_SOLVER` | `none` | External solver fallback: `none`, `capsolver` or `twocaptcha`. |
| `CAPTCHA_API_KEY` / `CAPTCHA_API_URL` | *(unset)* / `https://2captcha.com` | Provider key and base URL. The URL can point to a self-hosted 2captcha-compatible service. |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(unset)* | Default outbound proxy. Individual requests can override it. |

## Logging and metrics

| Setting | Default | Purpose |
| --- | --- | --- |
| `LOG_LEVEL` | `info` | Set to `debug` only while troubleshooting. |
| `LOG_FILE` | *(unset)* | Write logs to this path in addition to stdout. |
| `LOG_HTML` | `false` | Log rendered HTML. Keep off outside debugging. |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_HOST` / `PROMETHEUS_PORT` | `false` / `127.0.0.1` / `8192` | Expose Prometheus metrics at `/metrics` on the given address. |
| `TZ` | `UTC` | Timezone for log timestamps. |

## Example fast-mode preset

```env
HTTP_PROBE_FIRST=true
WARM_POOL_SIZE=2
COOKIE_CACHE_FILE=/config/cookie_cache.json
DISABLE_MEDIA=true
```
