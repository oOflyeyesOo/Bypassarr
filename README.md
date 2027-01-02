# Bypassarr Rust for Chrome

A standalone renderer for trusted pages. It shares the Rust Camoufox project's basic JSON request and response format. It uses the Chrome DevTools Protocol over private pipes. The runtime contains no Python or Node service.

A warm browser pool (`WARM_POOL_SIZE`, default 1) serves anonymous renders in fresh browser contexts, while named sessions keep isolated persistent contexts until destroyed or idle-expired. A timeout during rendering or a protocol failure discards the browser process cleanly so the next health check or render can restart it.

## Build and verify locally

Use Docker with Linux containers. The build runs the Rust unit tests and installs Google Chrome Stable on amd64 or Chromium on arm64. The offline smoke test uses a Python sidecar. Pull the sidecar first if necessary.

```powershell
Set-Location C:\Users\oofly\Bypassarr-rs-chrome
docker build -t bypassarr-rs-chrome:local .
docker pull python:3.13-slim
.\tests\smoke.ps1
```

The smoke test uses a disposable network namespace with only loopback. It checks JavaScript, redirects, HTTP 404, cookie and local storage isolation, denied origins, response size limits, timeouts and recovery. It explicitly disables Chrome's sandbox for this isolated fixture. Docker Desktop on the development host denied Chrome's sandbox namespace creation. The Compose service keeps the sandbox enabled by default. Use a host that supports Chrome sandboxing for deployment. Reserve `CHROME_NO_SANDBOX=true` for isolated tests with trusted content.

## Run alongside Camoufox

Replace the example with an origin you control. Include any required asset origins in the comma-separated list. Use scheme, host and optional port only. Compose binds to loopback on port 8193 by default. Set `CHROME_PORT` to change it.

```powershell
$env:RENDER_ORIGINS = 'https://example.org'
docker compose up -d --build
Invoke-RestMethod http://127.0.0.1:8193/health
$body = @{ cmd = 'request.get'; url = "$env:RENDER_ORIGINS/"; maxTimeout = 15000 } | ConvertTo-Json
$result = Invoke-RestMethod http://127.0.0.1:8193/v1 -Method Post -ContentType 'application/json' -Body $body
$result.solution | Select-Object url, status, response
docker compose down
```

Use a single origin for the example request. Authentication is optional; set `BYPASSARR_API_TOKEN` to protect `/v1` and `/stats`, and still keep the service private. Startup checks DNS and rejects local and private addresses by default. Only set `ALLOW_PRIVATE_URLS=true` for explicitly trusted internal fixtures. DNS can change after startup. Apply network egress controls independently of the origin checks.

## API overview

- `GET /` reports engine, version and default user agent (open).
- `GET /health` checks browser pool availability (open).
- `GET /ready` reports warm pool readiness/size, active requests, active sessions and concurrency limit (open).
- `GET /stats` serves a self-contained HTML dashboard (`text/html; charset=utf-8`), or JSON metrics with `?format=json` (protected when `BYPASSARR_API_TOKEN` is set).
- `GET /metrics` runs on a separate listener when `PROMETHEUS_ENABLED=true` (default `127.0.0.1:8192`), serving Prometheus text format 0.0.4.
- `POST /v1` (protected when `BYPASSARR_API_TOKEN` is set) supports:
  - `sessions.create` (optional `session` name, `proxy`, `userAgent`, `session_ttl_minutes`; returns `session`), `sessions.list`, and `sessions.destroy`.
  - `request.get` and `request.post` (with `postData`, defaulting to `application/x-www-form-urlencoded` unless `Content-Type` is provided).
  - Custom request `headers`, `userAgent` override, cookie injection (`cookies`), returned `solution.cookies` and `solution.headers`, `returnOnlyCookies`, `returnScreenshot` (base64 PNG), `blockMedia` / `disableMedia`, and per-request or global `proxy` (`http`/`https`/`socks5`/`socks5h`; auth supported for HTTP/HTTPS proxies).
  - The timeout (`maxTimeout`, default 60,000 ms, range 1-120,000 ms) includes queueing and any optional `waitInSeconds`.
- Inspect `solution.status` for the document's HTTP status, even when the API returns 200. Invalid options or disallowed origins return 400, unauthorized calls return 401, missing sessions return 404, duplicate sessions return 409, capacity limits return 429, render errors and oversized documents return 502, and timeouts return 504.
- Optional acceleration and pooling:
  - Warm browser pool (`WARM_POOL_SIZE`, `MAX_CONCURRENT_SOLVES`) with recycling (`WARM_POOL_RECYCLE_USES`, `WARM_POOL_RECYCLE_SECONDS`, `WARM_POOL_IDLE_TIMEOUT`) and session limits/TTL (`MAX_SESSIONS`, `SESSION_IDLE_TTL_SECONDS`).
  - Bounded TTL/LRU response cache with singleflight coalescing (`RESPONSE_CACHE_TTL`, `MAX_RESPONSE_CACHE_ENTRIES`, `MAX_RESPONSE_CACHE_BODY_BYTES`, `MAX_RESPONSE_CACHE_TOTAL_BYTES`) and optional plain HTTP probe first (`HTTP_PROBE_FIRST`, `HTTP_PROBE_TIMEOUT`, `PROBE_MAX_BODY_BYTES`) for eligible anonymous `request.get` calls only. `MAX_RESPONSE_CACHE_TOTAL_BYTES` (default `67108864`, 64 MiB) caps the sum of UTF-8 response-body bytes retained across cache entries; `0` disables the response cache. A response larger than the per-response or aggregate cap is not stored and does not evict existing entries, while an in-flight singleflight leader still shares it with concurrent waiters. Equivalent cache keys normalize only scheme/hostname casing and an explicit default HTTP/HTTPS port; userinfo, path percent-encoding, query order/bytes and fragment bytes are preserved.
  - Optional auth (`BYPASSARR_API_TOKEN`) accepts `Authorization: Bearer <token>` or `X-API-Key: <token>` using constant-time comparison.

## Turnstile and CAPTCHA

The renderer detects Cloudflare and DDoS-Guard challenges and runs a bounded Turnstile solve loop. When a token is obtained it is returned as the optional `solution.turnstile_token` field. `tabs_till_verify` on a `request.get` request is accepted and runs the interactive Turnstile widget path (using the given Tab count for the keyboard fallback) before the normal challenge loop. Challenge failures are reported with tagged messages such as `[turnstile_unsolved]` or `[captcha_required]`.

External CAPTCHA solvers are optional. Set `CAPTCHA_SOLVER` to `capsolver` or `twocaptcha` and provide `CAPTCHA_API_KEY`; `CAPTCHA_API_URL` overrides the 2Captcha base URL (default `https://2captcha.com`, trailing slashes are normalized). Solver requests go directly from the service and keys or error payloads are not logged. Solver tokens are cached in memory per sitekey and exact origin for anonymous requests only (`TURNSTILE_CACHE_TTL`, default 240 seconds; `TURNSTILE_CACHE_MAX_ENTRIES`, default 256). `SOLVE_WAIT` optionally sleeps after a solved challenge.

`RENDER_ORIGINS` still limits which top-level URLs `/v1` will fetch. While rendering, subresource requests to the fixed Turnstile asset origin `https://challenges.cloudflare.com` are allowed so the widget can load; no other origins are added. Chrome runs headless over CDP, so interactive clicks use CDP input events rather than X11/xdotool. A solution that carries a Turnstile token is not inserted into the response cache.

## Chrome performance settings

Chrome starts with speculative spare renderers disabled to reduce process churn during short renders. Set `CHROME_SPARE_RENDERER=true` to restore the browser default for comparison. The service still creates a fresh context and a normal window for every request. It waits for all four setup replies before loading a URL.

Set `CHROME_TIMINGS=true` to log successful renders in microseconds. The fields measure context creation, window creation, tab attachment and setup, navigation and optional wait, DOM capture, and disposal. They exclude API queuing, response serialization and browser launch. Timings omit URLs and page contents.

The offline smoke test includes an animation-frame callback. Hidden browser targets failed this check on Chrome 159, so this build does not enable them.

### Optional preparation for intermittent traffic

Set `CHROME_PREWARM=true` in Compose to prepare a single blank tab at startup and after successful renders. Each request consumes one fresh context. Chrome disposes the used context before preparing its replacement. A failed preparation discards the browser. Queued callers still pay for unfinished preparation within their timeout. The prepared tab stays allocated while idle.

Chrome skips bundled component extensions with background pages and the address-bar popup UI by default. Set `CHROME_BACKGROUND_UI=true` to restore Chrome's behavior if a trusted page relies on those components.

On Chrome 159 with a 500 ms gap, 90 prewarmed requests per setting, the default reached a 56 ms median versus 51 ms with background UI restored. For 120 continuous prewarmed renders per setting, disabling the background UI reduced CPU from 640 to 282 core-ms per request and settled memory from 153 to 117 MiB. With the default UI setting, keeping a tab prepared cost about 15 MiB over on-demand rendering. These offline measurements include a fresh context for each anonymous request. Use `CHROME_PREWARM=true` for intermittent requests and leave it off to minimize idle memory.

Run `.\tests\smoke.ps1 -Prewarm` to verify this mode. With timings enabled, `prebuilt=1` means the tab came from background preparation. The context, target and setup times can overlap idle time. They cannot be added to estimate request latency.
