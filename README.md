# Bypassarr Rust for Chrome

A standalone renderer for trusted pages. It shares the Rust Camoufox project's basic JSON request and response format. It uses the Chrome DevTools Protocol over private pipes. The runtime contains no Python or Node service.

One warm browser handles one request at a time. Every render gets a fresh browser context. A timeout during rendering or a protocol failure discards the browser. The next health check or render can restart it.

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

Use a single origin for the example request. The service has no authentication. Keep it private. Startup checks DNS and rejects local and private addresses by default. Only set `ALLOW_PRIVATE_URLS=true` for explicitly trusted internal fixtures. DNS can change after startup. Apply network egress controls independently of the origin checks.

## API limits

- `GET /` reports engine, version and user agent. `GET /health` checks browser availability.
- `POST /v1` supports anonymous `request.get` and an empty `sessions.list`. The timeout includes queueing and any optional `waitInSeconds`. The default is 60,000 ms and the maximum is 120,000 ms.
- Inspect `solution.status` for the document's HTTP status, even when the API returns 200. The response contains the final URL and rendered DOM. Cookies and headers are empty.
- Invalid options or origins return 400. Render errors and oversized documents return 502. Timeouts return 504. `MAX_RESPONSE_BYTES` defaults to 3 MiB and can be set from 1 to 8,388,608 bytes.
- Persistent sessions, custom headers, proxies, cookie injection, screenshots, POST rendering, challenge solving and clearance replay are outside this build's scope.

## Chrome performance settings

Chrome starts with speculative spare renderers disabled to reduce process churn during short renders. Set `CHROME_SPARE_RENDERER=true` to restore the browser default for comparison. The service still creates a fresh context and a normal window for every request. It waits for all four setup replies before loading a URL.

Set `CHROME_TIMINGS=true` to log successful renders in microseconds. The fields measure context creation, window creation, tab attachment and setup, navigation and optional wait, DOM capture, and disposal. They exclude API queuing, response serialization and browser launch. Timings omit URLs and page contents.

The offline smoke test includes an animation-frame callback. Hidden browser targets failed this check on Chrome 159, so this build does not enable them.

### Optional preparation for intermittent traffic

Set `CHROME_PREWARM=true` in Compose to prepare a single blank tab at startup and after successful renders. Each request consumes one fresh context. Chrome disposes the used context before preparing its replacement. A failed preparation discards the browser. Queued callers still pay for unfinished preparation within their timeout. The prepared tab stays allocated while idle.

On local fixtures with a 500 ms gap after each response, 60 requests per mode, the median fell from 303 ms to 61 ms. Median sampled memory rose from 109 to 177 MiB and CPU time rose from 842 to 879 core-ms per render. With continuous traffic, 120 requests per mode, p95 rose from 507 to 536 ms. Keep the default `false` for busy or memory-constrained hosts.

Run `.\tests\smoke.ps1 -Prewarm` to verify this mode. With timings enabled, `prebuilt=1` means the tab came from background preparation. The context, target and setup times can overlap idle time. They cannot be added to estimate request latency.
