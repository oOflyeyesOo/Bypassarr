# Benchmarks

Point-in-time observations from local Docker builds and public demo pages — not guarantees. Cloudflare behavior, target state, IP reputation, network path, and browser version all affect real-world results.

## Live Scraping Course demos (2026-12-19, local Docker builds)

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
