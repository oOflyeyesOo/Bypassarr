# Benchmarks

Point-in-time observations from local Docker builds and public demo pages — not guarantees. Cloudflare behavior, target state, IP reputation, network path, and browser version all affect real-world results.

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
