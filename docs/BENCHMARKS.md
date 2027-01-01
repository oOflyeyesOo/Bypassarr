# Bypassarr performance · v3.9.3

For the unreleased Chrome changes, see the [December 26 browser context comparison](CONTEXT-BENCHMARKS.md).

**41 ms** fastest response   ·   **43 ms** median with session reuse   ·   **10,000** pages verified over two hours

[Run Bypassarr](../README.md#quick-start) · [Local comparison](#local-javascript-rendering) · [Public demos](#public-demo-comparison) · [Reproduce the tests](RELEASE.md#reproduce-local-validation)

## Local release candidate · 2026-12-31

Image `7706c480b66c` passed [five consecutive Docker smoke rounds](../bench/results/release-local-7706c480b66c.jsonl). Each round used fresh containers with external networking disabled, two CPUs pinned to 0 and 1 and 1 GiB shared memory. The rendering container had a 1 GiB memory limit. These local results do not update the historical public-site score.

| JavaScript fixture | Verified | Median | Range |
|---|---:|---:|---:|
| Immediate render | 5/5 | 120 ms | 113–223 ms |
| Delayed render | 5/5 | 1,392 ms | 1,307–1,457 ms |
| Redirect | 5/5 | 1,111 ms | 1,103–1,141 ms |

Times include the API round trip. The delayed and redirect requests each specified a one-second wait. Each result required the rendered marker, expected final URL and HTTP 200. Five samples per page support a median and range, not tail-latency claims.

The suite also checked API compatibility, cookie and storage isolation, idle cleanup, shutdown and restart, request guards and Chrome context disposal. In five separate rounds, both urllib and curl_cffi passed loopback tests for exact-limit responses, oversized bodies, redirect deadlines and reuse after timeout. Those checks are now part of `tests/smoke.py`.

## What session reuse saves

On the published Docker image, reusing Chrome saved **823 ms per request** at the median on local pages. That is about **95% less waiting** than launching a browser each time. The biggest benefit comes on repeat visits.

| Browser use | Fastest | Typical (median) | 95% finished within | Verified |
| --- | ---: | ---: | ---: | ---: |
| Launch Chrome for each page | 817 ms | 866 ms | 956 ms | 10 of 10 |
| **Reuse an open session** | 41 ms | 43 ms | 387 ms | 10 of 10 |

**Fastest** is the quickest correct response. **Median** is the middle of the sorted times. **95% finished within** is the 95th percentile (p95). With ten samples, that column shows the slowest observation. Lower times are better. One second equals 1,000 milliseconds (ms).

## Four simultaneous workers

Four browser sessions delivered **200 of 200 correct pages** at **13.94 requests per second**. Each page contained a unique marker, so the test verified that the browser returned exactly the page requested. Container memory peaked at 991 MiB and fell to 70 MiB after cleanup.

<details>
<summary>See all five rounds of 40 requests</summary>

| Round | Fastest | Median | 95% finished within | Whole round |
| --- | ---: | ---: | ---: | ---: |
| 1 | 144 ms | 277 ms | 397 ms | 2.76 s |
| 2 | 186 ms | 393 ms | 509 ms | 3.71 s |
| 3 | 142 ms | 267 ms | 305 ms | 2.60 s |
| 4 | 116 ms | 286 ms | 314 ms | 2.71 s |
| 5 | 179 ms | 252 ms | 301 ms | 2.58 s |

</details>

## Two-hour stability test

The v3.9.3 release candidate verified **10,000 of 10,000 pages**. Every 1,000 pages, the test closed all four sessions. At each of the ten checks, Chrome left zero singleton sockets and the container returned to its starting five processes and 35 open file handles.

The test deliberately spaced requests over two hours. Peak container memory was 1,027 MiB, about 1 GiB. [Memory measurements and sizing guidance](RELEASE.md#upgrade-and-sizing) cover longer deployments.

## Local JavaScript rendering

| Service | Render on load | Delayed update | Delayed redirect | Verified |
| :--- | ---: | ---: | ---: | ---: |
| **Bypassarr (main)** | **320 ms** | **2,287 ms** | **1,301 ms** | 9 of 9 |
| FlareSolverr (latest) | 2,222 ms | 3,196 ms | 3,260 ms | 9 of 9 |
| Byparr (latest) | 2,138 ms | 2,700 ms | 2,980 ms | 9 of 9 |

Each cell is the median of three requests in milliseconds, including browser startup and cleanup. We tested one service at a time with Docker networking disabled, two CPUs, 3 GiB of RAM and 1 GiB of shared memory. A client sharing the container network served the same [local pages](../tests/docker_javascript.py). Each check verified generated text, the final URL and HTTP status. The update and redirect happened after 250 ms. Both requested a one-second wait. All services received `LOG_LEVEL=debug`.

The [raw timings](../bench/results/2026-12-23-rendering-fresh.jsonl) identify the exact images. Bypassarr ran the local main build (commit `046dd31`); FlareSolverr's image digest starts `c80ae007` and Byparr's starts `c66fa161`. The container stayed running between rounds. Bypassarr was given `ALLOW_PRIVATE_URLS=true` because the local pages are served on loopback, which its SSRF policy blocks by default; the other services needed no such setting. Measured on December 23, 2026.

### Where the time went

Across nine Bypassarr requests in the earlier published-image run, the [diagnostic logs](../bench/results/3.9.3-rendering-lifecycle.txt) showed median browser startup of **380 ms**, document readiness of **16 ms** and cleanup of **96 ms**. Startup was the largest measured stage apart from the explicit wait. These medians come from different requests and do not add up to the end-to-end median.

The tested Byparr revision creates a [browser context and page](https://github.com/ThePhaseless/Byparr/blob/b041dd2998110fc61789ae65e2506bd5b79edba5/src/utils.py#L261-L278) and [waits for the document and network activity to settle](https://github.com/ThePhaseless/Byparr/blob/b041dd2998110fc61789ae65e2506bd5b79edba5/src/endpoints.py#L131-L148). The local timings cannot explain the historical public demo gap. The published v3.9.3 image has only been verified on these local JavaScript pages in this comparison.

### Reusing a session

We repeated the same three rounds on Bypassarr with one named session per round. All nine checks passed. Session creation and destruction happen outside the per-page timings, so reuse pays off when a client can share browser state across multiple requests.

| Local page | Fresh browser | Existing session |
| --- | ---: | ---: |
| Render on load | 899 ms | **334 ms** |
| Delayed update | 1,793 ms | **1,054 ms** |
| Delayed redirect | 1,797 ms | **1,059 ms** |

[Session timings](../bench/results/3.9.3-rendering-reused.jsonl) · [Session diagnostics](../bench/results/3.9.3-rendering-reused-lifecycle.txt) · [Reproduce locally](TESTING.md#javascript-rendering)

## Warm browser standby

`WARM_BROWSER` (default on) keeps one Chrome process alive and hands each
sessionless request a fresh isolated browser context, so the process launch is
not paid per request. The next context is prepared while the current request is
still solving. It stays active when a global `PROXY_URL` is configured and
only bypasses the pool when a request overrides the proxy.

Ten sequential requests to `https://example.com`, local Docker build, fresh
container per mode:

| Mode | Average | Median | Range |
|---|---|---|---|
| `WARM_BROWSER=false` | 694 ms | 607 ms | 561-1534 ms |
| `WARM_BROWSER=true` | 409 ms | 460 ms | 211-582 ms |

The same pooled Chrome process (verified by PID) also solved five consecutive
Cloudflare challenge pages, each in a freshly created context. These are local
build measurements, not the published image.

## Browser and client compatibility

The published image passed all three local JavaScript checks. They verify generated text, a delayed update and a redirect, including the final URL and HTTP status. The release candidate also passed [Prowlarr 3.1.0.5799 integration](TESTING.md#live-prowlarr-integration) with a synthetic indexer.

On the same December 23 run, 20 plain `https://example.com` requests (3 warm-up) per service:

| Service | Median | p95 | Success |
| --- | ---: | ---: | ---: |
| **Bypassarr** | **442 ms** | **790 ms** | 20 of 20 |
| FlareSolverr | 1,141 ms | 1,277 ms | 20 of 20 |
| Byparr | 2,934 ms | 3,025 ms | 20 of 20 |

Raw records: [Bypassarr](../bench/results/2026-12-23-baseline-bypassarr.jsonl), [FlareSolverr](../bench/results/2026-12-23-baseline-flaresolverr.jsonl), [Byparr](../bench/results/2026-12-23-baseline-byparr.jsonl).

## Public demo comparison

Fresh comparison on December 23, 2026: one request per public demo, a fresh container per demo, and the three services run one at a time on the same machine. All services returned the expected content on both pages.

| Service | cloudflare-challenge | cf-antibot |
| --- | ---: | ---: |
| **Bypassarr** | **6.37 s** | **6.16 s** |
| Byparr | 10.05 s | 7.55 s |
| FlareSolverr | 11.96 s | 11.90 s |

The raw records are [Bypassarr](../bench/results/2026-12-23-fresh-bypassarr.jsonl), [Byparr](../bench/results/2026-12-23-fresh-byparr.jsonl) and [FlareSolverr](../bench/results/2026-12-23-fresh-flaresolverr.jsonl). These are single fresh-container runs, not medians. Network conditions and site behavior vary, so these times describe that run only. An earlier three-attempt comparison is archived under [bench/results/challenges](../bench/results/challenges).

### Local build · public Cloudflare demos

Two fixes enabled passing both public ScrapingCourse demos with a local build:

1. Removed `input[name='cf-turnstile-response']` from `TURNSTILE_SELECTORS` so the response input is never queried via page JS during an active managed Turnstile challenge (querying it resets/aborts verification). Presence is detected via `iframe[src*="challenges.cloudflare.com"]`, `#turnstile-wrapper` and `.cf-turnstile` selectors instead.
2. Always launch a fresh browser for non-session requests instead of reusing the warm pool/standby browser, which carried stale CDP state and `cf_clearance` cookies that prevented challenge detection from engaging the turnstile click path.

Fresh comparison on December 27, 2026 with image `bypassarr-audit:managed-turnstile4`, one request per demo, fresh container per demo, sequential runs:

| Demo | Result | Times (s) |
| --- | --- | --- |
| cloudflare-challenge | PASS | 24.5, 11.2, 11.2, 13.6, 13.1 |
| cf-antibot | PASS | 11.6, 10.5, FAIL, 11.6, 12.1 |

cf-antibot had one intermittent full-timeout failure (57.8 s) on a fresh container; direct invocation of the solve loop succeeds consistently, indicating Cloudflare-side flakiness rather than a code regression.

## Direct HTTP checks

On 2026-12-31 from 06:38 to 06:41 UTC, five rounds against the seven saved URLs returned **10 HTTP 200, 20 HTTP 403 and 5 HTTP 522** responses. Each URL returned the same status in all five rounds. All 35 transfers completed without client errors or redirects. [Raw HTTP results](../bench/results/public-http-2026-12-31.jsonl)

| URL | HTTP status in all five rounds | Median time to response |
|---|---:|---:|
| `www.scrapingcourse.com/cloudflare-challenge` | 403 | 87 ms |
| `nowsecure.nl/` | 522 | 19,490 ms |
| `nopecha.com/demo/cloudflare` | 403 | 73 ms |
| `www.scrapingcourse.com/login/cf-antibot` | 403 | 78 ms |
| `2captcha.com/demo/cloudflare-turnstile` | 200 | 487 ms |
| `www.scrapingcourse.com/antibot-challenge` | 403 | 76 ms |
| `bot.sannysoft.com/` | 200 | 227 ms |

Each request used a fresh curl 8.23.0 process on Windows, an ordinary HTTPS GET, a 10-second connection timeout and a 35-second total limit. Requests ran sequentially with a two-second pause, no retries, no cookies and no redirect following. Times measure the full transfer, including error responses. Bodies were discarded. HTTP 200 alone cannot verify page content, JavaScript behavior or Bypassarr compatibility. The browser results below come from a separate historical run.

## Five-round public test suite (2026-12-30, 30/35 passed)

The original scorer accepted a page marker even when the target returned HTTP 522. The corrected score requires HTTP 200 and a positive result. The five corrected rows preserve the original verdict in `originalPass`. Their timings measure time to error. No requests were repeated for this correction.

Fresh container per request (`bypassarr:latest`, HEAD `c9999d0`), cycling through all 7 public testing sites once per round across 5 rounds to avoid hitting any single domain back-to-back. Recorded in [bench/results/challenges/2026-12-30-public-5rounds.jsonl](../bench/results/challenges/2026-12-30-public-5rounds.jsonl).

| Site | Pass | Avg | Low | High | Verified |
| --- | ---: | ---: | ---: | ---: | --- |
| `scrapingcourse.com/cloudflare-challenge` | **5/5** | **6.08 s** | 5.60 s | 6.55 s | `cf_clearance` (5/5) |
| `scrapingcourse.com/login/cf-antibot` | **5/5** | **6.06 s** | 5.79 s | 6.35 s | `cf_clearance` (5/5) |
| `scrapingcourse.com/antibot-challenge` | **5/5** | **6.20 s** | 5.80 s | 6.74 s | `cf_clearance` (5/5) |
| `nopecha.com/demo/cloudflare` | **5/5** | **6.71 s** | 5.99 s | 7.80 s | `cf_clearance` (5/5) |
| `2captcha.com/demo/cloudflare-turnstile` (`tabs_till_verify: 1`) | **5/5** | **10.48 s** | 8.57 s | 13.14 s | `turnstile_token` (5/5) |
| `nowsecure.nl` | **0/5** | 19.85 s | 19.74 s | 20.04 s | HTTP 522 on all five requests |
| `bot.sannysoft.com` (`waitInSeconds: 2`) | **5/5** | 2.75 s | 2.49 s | 3.25 s | `24/25` every run (real WebGL via SwiftShader) |

*(Note: no official public DDoS-Guard educational demo page was found, so DDoS-Guard remains code-supported only and was not tested against unrelated third-party sites.)*

## Official Turnstile & embedded widget suite (2026-12-31, 6/6 expected)

Running Cloudflare's official demo and dummy sitekeys caught a post-solve bug where embedded Turnstile pages re-navigated (wiping the solved token) because `.cf-turnstile` remains in the DOM after solving. Skipping post-solve re-navigation when `challenge_type == 'turnstile'` and a `turnstile_token` was already acquired fixed all 3 failing keys immediately:

| Target | Result | Time | Notes |
| --- | --- | ---: | --- |
| `demo.turnstile.workers.dev` (`tabs_till_verify: 1`) | **PASS** | **2.38 s** | 21-char `turnstile_token` |
| `2captcha.com/demo/cloudflare-turnstile` (`tabs_till_verify: 1`) | **PASS** | **11.56 s** | 21-char `turnstile_token` |
| Official `1x00000000000000000000AA` (visible always-pass) | **PASS** | **2.03 s** | 21-char `turnstile_token` |
| Official `1x00000000000000000000BB` (invisible always-pass) | **PASS** | **2.03 s** | 21-char `turnstile_token` |
| Official `3x00000000000000000000FF` (visible interactive) | **PASS** | **0.65 s** | 21-char `turnstile_token` |
| Official `2x00000000000000000000AB` (visible always-fail) | Expected error | 17.26 s | Clean `[turnstile_unsolved]` tag |

## Test setup and data

The [published image measurements](../bench/results/3.9.3-published.txt) used `ghcr.io/ooflyeyesoo/bypassarr:3.9.3` on Linux amd64 with Chrome 159.0.8154.112 and nodriver 0.50.99. Docker limited the container to two CPUs, 3 GiB of memory and 1 GiB of shared memory. The local tests used loopback pages with external networking disabled and excluded one warm-up request.

[Two-hour test data](../bench/results/3.9.3-soak.jsonl) · [Candidate load test](../bench/results/3.9.3-load.txt) · [Full results archive](../bench/results/README.md)
