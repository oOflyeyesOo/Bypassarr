# Benchmarks

## v3.9.3 candidate

Linux amd64 image ID `8269e8c80fa4`, Chrome 159.0.8154.112, nodriver 0.50.99. Docker limited the container to two CPUs, 3 GiB of memory and 1 GiB of shared memory. The loopback server returned a unique marker for every page. The [unpaced load run](../bench/results/3.9.3-load.txt) ran after both soaks ended. Host load varies between runs.

| Local workload | Verified | Median (ms) | p95 (ms) |
| --- | ---: | ---: | ---: |
| Fresh browser after warm-up | 10/10 | 912 | 1058 |
| Persistent sessions, serial | 10/10 | 50 | 325 |
| Four workers, five rounds of 40 | 200/200 | 231–386 | 297–598 |

The concurrent columns show the range of per-round statistics. Throughput was 14.12 verified requests/s. Peak container memory reached 996 MiB and fell to 69 MiB after teardown. Run `bench/release.py 5` inside the isolated fixture container as described in [the release guide](RELEASE.md). The public comparisons below are historical.

### Two-hour stability run

The [112 recorded samples](../bench/results/3.9.3-soak.jsonl) cover 10,000 verified responses in 7,201.72 seconds, with four sessions replaced every 1,000 requests. The patched container peaked at 1,027 MiB. All ten rotations returned to five processes, 35 open descriptors and zero Chrome singleton sockets. No zombies were observed and Linux recorded zero OOM kills. Both this run and the previous two-hour run passed all requests. The previous image left 41 socket directories behind, including its startup browser.

After session cleanup, anonymous memory rose from 64.69 MiB at the first rotation to 79.59 MiB at the tenth. Total memory was 92 MiB at test exit and approximately 78 MiB after the test driver exited and the service sat idle. These samples include the test driver. They do not establish a long-term memory plateau. Monitor memory across longer deployments.

The same candidate passed the local Docker smoke suite and Prowlarr 3.1.0.5799 integration with a synthetic indexer. The tests included shutdown during an active request, restart, timeout recovery, crash recovery, and cookie isolation.

## Local JavaScript rendering comparison

### Lifecycle diagnostics enabled

Two additional rounds per image used the same local fixtures in network-disabled containers. Each service passed all six checks for rendered content, HTTP status and final URL. The cells show both client timings in milliseconds, in run order. The delayed fixtures request a one-second wait.

| Image | DOM ready | Delayed update | Delayed redirect |
| --- | ---: | ---: | ---: |
| Bypassarr `5a2461b73265` | 901 / 1016 | 1854 / 1911 | 1828 / 1863 |
| FlareSolverr `c80ae007ce2c` | 2316 / 2260 | 3211 / 3269 | 3258 / 3411 |
| Byparr `c66fa161187b` | 2793 / 2073 | 5950 / 2661 | 2738 / 4024 |

Across the six Bypassarr summaries, startup took 409–499 ms, document readiness 16–95 ms, and cleanup 42–91 ms. All six reported successful cleanup. These ranges apply only to the local fixtures. No per-stage trace exists for the historical live timeout.

### Earlier single run

Each service returned the expected generated text, final URL and status for all three [ordinary JavaScript fixtures](../tests/docker_javascript.py). Timings are single observations in milliseconds with fresh browser requests, two CPUs, a 3 GiB memory cap and no external network. Both delayed tests include a requested one-second wait.

| Image | DOM ready | Delayed update | Delayed redirect |
| --- | ---: | ---: | ---: |
| Bypassarr `0a20bdce5a56` | 921 | 1,867 | 1,886 |
| FlareSolverr `c80ae007ce2c` | 2,277 | 3,282 | 3,439 |
| Byparr `c66fa161187b` | 5,320 | 4,594 | 2,892 |

This comparison did not reproduce the public JavaScript timeout. These tests exercise ordinary browser behavior only. The live release criterion remains open.

## Live release comparison (2026-12-20)

The first pass used the same two ScrapingCourse test pages, one GET per page and a fresh container for each combination. Each container had two CPUs, 3 GiB memory, 1 GiB shared memory and a 60-second request budget. Success required the expected page content. The concurrent local soak shared this host and some checks overlapped. These are single observations. They cannot establish a stable speed ranking.

| Solver | JavaScript demo | Login demo | Example Domain |
| --- | ---: | ---: | ---: |
| Bypassarr initial `0ba60caa8c4e` | HTTP 500 (57.74 s) | HTTP 500 (57.81 s) | 2.52 s |
| FlareSolverr `c80ae007ce2c` | Pass 15.99 s | Pass 14.85 s | 4.46 s |
| Reclassified `586e9790eb5b` | HTTP 500 (61.04 s) | HTTP 500 (60.89 s) | 1.92 s |
| Byparr `c66fa161187b` | Pass 14.99 s | Pass 14.96 s | 2.96 s |
| Obscura `01f88428c639` | API error (61.05 s) | API error (61.22 s) | 0.16 s |

The [initial comparison](../bench/results/challenges/2026-12-20-release.jsonl) recorded generic HTTP 500 responses. The benchmark now recognizes an allowlist of failure tags without copying arbitrary solver messages. The [patched Bypassarr recheck](../bench/results/challenges/2026-12-20-recheck.jsonl) on `8ee164304613` timed out on JavaScript at 57.92 s and passed login at 9.85 s. The [earlier Bypassarr build](../bench/results/challenges/2026-12-20-baseline.jsonl) also reported a JavaScript timeout. The cause remains unresolved.

Example Domain and HTTPBingo were separate single-request checks. Each solver returned the expected Example Domain text. All five initially returned `solution.status=200` for HTTPBingo's 418 fixture. After the fix, Bypassarr returned 418 and followed a one-hop public redirect to the expected page. The outer API status remained 200 for successful retrieval.

### Extended local soak and integration

Four workers used four persistent sessions with distinct local origins and a unique marker per request. Each row covers a separate image. The containers had no external network, a 3 GiB cap and two CPUs each. Some runs overlapped, so throughput includes host contention. The [batch records](../bench/results/2026-12-20-soak.jsonl) also include warmup and sequential checks, excluded below.

| Build | Concurrent requests verified | Elapsed | Requests/s | Peak MiB | After cleanup MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Initial `0ba60caa8c4e` | 7,200/7,200 | 773.5 s | 9.31 | 1,135 | 86 |
| HTTP status fix `dcdaf6033a75` | 2,400/2,400 | 244.4 s | 9.82 | 1,096 | 94 |
| Fragment navigation fix `8ee164304613` | 400/400 | 36.2 s | 11.05 | 1,086 | 79 |

Each run ended with zero active solves and zero temporary browser profiles. Median memory across the first and last ten batches of the longest run increased from 1,035 to 1,118 MiB. The increase cleared when the sessions closed. Whether memory stabilizes in sessions lasting hours remains untested.

Prowlarr 3.1.0.5799 passed [proxy registration and search](TESTING.md#live-prowlarr-integration) on the final build. The check used a live Servarr ping and a synthetic Newznab indexer. The indexer observed the initial request, browser visit and successful cookie retry during registration and search. No production indexer or streaming service was used.

## Local release checks (2026-12-20)

The [release harness](../bench/release.py) serves a different path on every GET. A successful response must contain the exact path marker, API success and solution status 200. Each solver ran alone under Docker with two CPUs, 3 GiB of memory, 1 GiB of shared memory and no external network. A separate client shared the solver's network namespace. The fixture requires private URLs, so these timings exclude public DNS and the browser request policy. No third-party site or challenge was involved.

Each cell shows median / p95 milliseconds for verified responses. Tests used one warmup, ten sequential requests without a session, ten using one session, then forty requests across four origins and sessions with four workers. The sequential p95 is the maximum of ten observations. Local image IDs identify the tested builds. Small samples and host load make close rankings uncertain.

| Image or mode | No session | Reused session | Four workers | Correct with four workers |
| --- | ---: | ---: | ---: | ---: |
| Bypassarr before this pass `bcd10addf544` | 1092 / 1372 | 51 / 407 | 384 / 589 | 40/40 |
| Bypassarr Chrome `f557f07717da` | 937 / 1056 | 60 / 399 | 289 / 486 | 40/40 |
| Same build with a 512 MiB tmpfs at `/tmp` | 865 / 905 | 47 / 326 | 283 / 487 | 40/40 |
| Same build with `HTTP_PROBE_FIRST=true` | 3 / 49 | 55 / 404 | 310 / 491 | 40/40 |
| FlareSolverr 3.5.2 `c80ae007ce2c` | 2512 / 3011 | 179 / 1300 | 483 / 1009 | 40/40 |
| Reclassified 3.9.0 `586e9790eb5b` | 0/10 correct | 82 / 586 | 204 / 510 | 38/40 |
| Byparr `c66fa161187b` | 3204 / 5231 | HTTP 502 on creation | unavailable | unavailable |
| Obscura `01f88428c639` | 12 / 14 | 13 / 15 | incomplete | 4/40 |

Obscura exited during concurrent requests in two runs. Docker reported exit 133 and no OOM kill in the repeat shown above. Byparr returned 502 during session setup in the isolated environment. Reclassified passed warmup but failed the ten subsequent page checks. These observations apply to the tested versions and configuration.

The probe returns raw HTTP for eligible anonymous requests. Session traffic still runs through Chrome. Reusing the urllib opener per worker reduced the local plain GET median from 29 to 3 ms, while p95 went from 33 to 49 ms. Keep the probe disabled when the caller needs JavaScript-rendered content. The tmpfs experiment trades memory for reduced disk activity. Size it for the actual number of browser profiles.

### Sustained run

The Chrome candidate `593d2008005c` completed 1,200/1,200 requests in 30 batches over about 94 seconds (12.7 verified requests/s). This run used the client inside the solver container to measure cgroup memory including the client. Memory was 85 MiB after the no-session series, peaked at 1,102 MiB and fell to 80 MiB after destroying four sessions. The service reported zero failures, zero active solves and a peak of four. This is a short stress test. The final image also includes the HTTP opener change, startup probe timeout and earlier deadline accounting.

### Reproduce

From PowerShell, build the local image and run the sustained check in an isolated container. The harness uses Linux cgroup v2 counters when available.

```powershell
docker build -t bypassarr-release:local .
$id = docker run --rm -d --network none --memory 3g --cpus 2 --shm-size 1g --security-opt no-new-privileges -e ALLOW_PRIVATE_URLS=true bypassarr-release:local
if (!$id) { throw 'Container failed to start' }
try {
    Get-Content -Raw bench/release.py | docker exec -i $id python - 30
    if ($LASTEXITCODE) { throw 'Release checks failed' }
} finally {
    docker stop -t 3 $id
}
```

For comparisons, substitute the desired solver image on the `docker run` line, and replace the `docker exec` pipeline with the one below. For Obscura append `solverr --allow-private-network` after its image name. Keep these private URL settings confined to the isolated benchmark.

```powershell
Get-Content -Raw bench/release.py | docker run --rm -i --network "container:$id" bypassarr-release:local python - 1 --client
```

Point-in-time observations from local Docker builds and public demo pages — not guarantees. Cloudflare behavior, target state, IP reputation, network path, and browser version all affect real-world results.

## Extended live Cloudflare suite (2026-12-21, fresh container per site)

After fixing closed-shadow-root `xdotool` clicks, click-budget accounting on misses, non-blocking `xdotool` calls, and adding a progressive `4 s` retry cooldown after the first Turnstile click (HEAD `2ba6014`), Bypassarr passed **100%** of real Cloudflare interstitial solves across **5 distinct public test sites**:

| Site | Result | Time | `cf_clearance` | Notes |
| --- | --- | ---: | :---: | --- |
| `scrapingcourse.com/cloudflare-challenge` | **3/3 PASS** | 5.50–10.19 s | Yes | Progressive `4 s` retry cut avg from 13.01 s → 8.89 s |
| `scrapingcourse.com/login/cf-antibot` | **3/3 PASS** | 10.18–10.39 s | Yes | Login form marker verified |
| `nowsecure.nl` | **PASS** | 6.75 s | Yes | Classic Cloudflare bot-management test |
| `scrapingcourse.com/antibot-challenge` | **PASS** | 10.19 s | Yes | Anti-bot challenge page |
| `nopecha.com/demo/cloudflare` | **PASS** | 13.57 s | Yes | NopeCHA Cloudflare demo |
| `2captcha.com/demo/cloudflare-turnstile` | **PASS** (`tabs_till_verify=1`) | 22.5 s | — | Acquired 21-char `turnstile_token` (6.65 s was site `document_ready`; plain GET loads HTTP 200 with no interstitial) |
| `bot.sannysoft.com` | **24 / 25** | 1.06 s | — | After enabling SwiftShader WebGL in Linux containers (`WebGL Vendor: Google Inc. (Google)` PASS; renderer honestly reports SwiftShader) |

## Fresh cross-solver Docker suite (2026-12-19)

One fresh container per solver/demo (`pwsh bench/run-local.ps1 -All -Challenges`). Every solver passed both Scraping Course demos (HTTP 200, expected content marker present, no challenge interstitial). Recorded in [bench/results/challenges/2026-12-19-suite-challenges.jsonl](../bench/results/challenges/2026-12-19-suite-challenges.jsonl).

| Solver (engine) | `/cloudflare-challenge` | `/login/cf-antibot` | Result |
| --- | ---: | ---: | ---: |
| **Bypassarr** (`nodriver` + Chrome) | **7.9 s** | **7.0 s** | 2/2 PASS |
| Reclassified (`nodriver` + Chrome) | 11.7 s | 11.8 s | 2/2 PASS |
| Byparr (Camoufox / Firefox) | 12.3 s | 8.8 s | 2/2 PASS |
| FlareSolverr (Selenium + Chromium) | 12.2 s | 12.2 s | 2/2 PASS |

## Headed raw browser engines (2026-12-19, `--headed --repeat 2`)

Testing raw engines in headed mode (`bench/stack_bench.py --headed --repeat 2`) fixed a `headless=True` handicap in earlier runs (where even raw `nodriver` scored `0/10`). Note that `patchright` also switched to `channel="chrome"` and `camoufox` (now aliased to `camoucat`) ran with `humanize=True`. Recorded in [bench/results/stacks/2026-12-19-headed-browsers.jsonl](../bench/results/stacks/2026-12-19-headed-browsers.jsonl).

| Engine (`--headed`) | Earlier `headless=True` | Fresh `--headed` | Pass times | Notes |
| --- | ---: | ---: | ---: | --- |
| `patchright` (`channel="chrome"`) | 0/2 PASS | **4/4 PASS** | 5.0–5.9 s | Passed both demos on both runs |
| `nodriver` | 0/10 PASS | **3/4 PASS** | 4.7–5.7 s | 1 `INCONCLUSIVE` on `/cloudflare-challenge` run 1 |
| `zendriver` | 4/10 PASS | **2/4 PASS** | 5.3–5.5 s | 2 `INCONCLUSIVE` on `/cloudflare-challenge` |
| `camoufox` (`camoucat`) | 1/2 PASS | **2/4 PASS** | 8.2–17.1 s | Both run-2 attempts hit `exception Error` |
| `scrapling (stealth)` | *(not recorded)* | SKIPPED | — | Missing optional fetcher dependency |

## Live Scraping Course demos (2026-12-19, earlier local Docker builds)

Sanitized aggregate from 15 records across successive local builds (not a single build). Pass times cover passing checks only.

| Target | Recorded result | Pass time | Notes |
| --- | --- | ---: | --- |
| `/cloudflare-challenge` | 7/7 PASS | 6.9–8.7 s | Expected content returned. |
| `/login/cf-antibot` | 6/8 passed | 6.9–7.4 s | One HTTP 500 after 60.3 s; one inconclusive content check. |

The last two runs each shared one container across both demos. Same-container reuse is a separate validation case from fresh-container solves.

## Cross-solver snapshot (2026-12-17, single runs)

One sample per solver/demo against the same Scraping Course demos. All recorded runs passed (HTTP 200, expected content present). Bypassarr was a local build; peers were locally available `latest` images.

| Target | Bypassarr | Reclassified | Byparr | FlareSolverr |
| --- | ---: | ---: | ---: | ---: |
| `/cloudflare-challenge` | 12.2 s | 11.8 s | 9.8 s | 12.3 s |
| `/login/cf-antibot` GET | 11.7 s | 11.8 s | 7.5 s | 12.3 s |

## Local overhead (warm loopback fixture, not a Cloudflare solve)

Warm loopback cookie-setting page, 2026-12-17, one container per solver, 11 requests, median of last 10.

| Solver | No session | Reused browser session |
| --- | ---: | ---: |
| Bypassarr | 439 ms | 46 ms |
| FlareSolverr | 1021 ms | 122 ms |
| Byparr | 2248 ms | 2215 ms |
| Reclassified | fails on 2nd request | 48 ms |
| ObscuraSolverr | 12 ms | session create fails (HTTP 502) |

## Browserless HTTP clients (2026-12-19, `--repeat 3`)

Real-world proof of why Bypassarr bundles Chrome instead of a TLS-only client. Every browserless stack hit the `Just a moment...` interstitial on both Scraping Course demos (`0/30` total). Recorded in [bench/results/stacks/2026-12-19-http-clients.jsonl](../bench/results/stacks/2026-12-19-http-clients.jsonl).

| Stack | Result | Observed time | Outcome |
| --- | ---: | ---: | --- |
| `urllib (plain)` | 0/6 PASS | 51–1272 ms | All `BLOCKED` (`Just a moment...`) |
| `curl_cffi` (`impersonate="chrome"`) | 0/6 PASS | 96–369 ms | All `BLOCKED` (`Just a moment...`) |
| `primp` (`impersonate="chrome"`) | 0/6 PASS | 60–138 ms | All `BLOCKED` (`Just a moment...`) |
| `tls-client` (`chrome_120`) | 0/6 PASS | 56–202 ms | All `BLOCKED` (`Just a moment...`) |
| `cloudscraper` | 0/6 PASS | 361–534 ms | All `BLOCKED` (`Just a moment...`) |

Browserless TLS impersonation is still useful for **already-open / non-JS pages**: when `HTTP_PROBE_FIRST=true` is enabled and `curl_cffi` is installed, Bypassarr uses `curl_cffi` first (with SSRF redirect validation) and falls back to real Chrome whenever a challenge marker appears.

## Image footprint (local `amd64`)

| Solver | Image size | Runtime |
| --- | ---: | --- |
| Bypassarr (this repo) | 1.19 GB | Google Chrome + `nodriver`, Python 3.13 |
| FlareSolverr | 1.07 GB | Debian Chromium + Selenium, Python 3.11 |
| Reclassified | 1.18 GB | Google Chrome + `nodriver`, Python 3.13 |
| Byparr | 3.62 GB | patched Firefox + Playwright, Python 3.14 |
| ObscuraSolverr | 265 MB | Rust binary, no bundled browser |

Smaller is not automatically better: ObscuraSolverr ships no browser and its README notes it does not yet solve Cloudflare managed challenges (Turnstile interstitials).

> **Historical same-container caveat (2026-12-17):** one earlier run reused one container for `/cloudflare-challenge` then `/login/cf-antibot`; Bypassarr and Reclassified returned an empty body despite HTTP 200, while fresh retests passed. Single samples and aggregates are not guarantees; do not load-test public sites.

## Reproduce locally

```bash
docker build -t bypassarr:latest .
docker pull ghcr.io/reclassified/flaresolverr:latest
docker pull ghcr.io/thephaseless/byparr:latest
docker pull ghcr.io/flaresolverr/flaresolverr:latest
pwsh bench/run-local.ps1 -All -Challenges
```

`-Challenges` sends one GET per fixed demo to a fresh container per solver/demo (no warmup, no retries). Omit `-Pull` so your local `bypassarr:latest` build is not replaced.

Raw sanitized JSONL logs and schema notes live in [bench/results/README.md](../bench/results/README.md).
