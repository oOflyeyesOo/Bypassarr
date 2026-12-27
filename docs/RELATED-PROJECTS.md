# Related projects / stacks evaluated for Bypassarr

Local workspace: `C:\Users\oofly\Bypassarr`  
Branch/HEAD at time of writing: updated Dec 25, 2026 (original baseline `main` @ `ae4d5af`, current backlog in [NODRIVER-IMPROVEMENTS.md](NODRIVER-IMPROVEMENTS.md))  
Purpose: give another agent a factual map of projects/stacks we compared or considered, with evidence, strengths, and why they did/did not fit Bypassarr.

## Evaluation guardrails (use these before trusting any result)

- Use public Cloudflare testing demos (e.g. Scraping Course Cloudflare challenge / anti-bot login), not random live sites.
- A PASS means the expected page marker was present and no challenge interstitial marker was present. HTTP 200 alone is not enough.
- Single runs are observations, not proof. Repeat before concluding.
- Distinguish same-container reuse from fresh-container runs.
- Distinguish local Docker disk usage (`docker image ls`) from compressed registry size and unpacked layer totals.
- Before trusting local solver results, confirm the image is newer than HEAD (`docker inspect -f '{{.Created}}'` vs `git log -1 --format=%cI`).
- Do not load-test public demo sites.

## Local evidence (in this repo)

- Bench harnesses:
  - `bench/bench.ps1` — FlareSolverr-compatible `/v1` challenge benchmark.
  - `bench/stack_bench.py` — raw client/engine comparison (same demo/marker rules; optional deps skipped).
  - `bench/run-local.ps1`, `bench/local_pages.py` — local overhead checks.
- Result indexes/records:
  - `bench/results/README.md`
  - `bench/results/2026-12-18-local.md`
  - `bench/results/challenges/*.jsonl`
  - `bench/results/stacks/*.jsonl`
- Relevant memories (local): `b00h0o-cloudflare-solver.md`, `bypassarr-benchmarks.md`, `bypassarr-graphics-baseline.md`, `bypassarr-image-size.md`, `bypassarr-deferred-items.md`.

## Current Bypassarr stack (baseline)

| Item | Notes |
|---|---|
| Project | Bypassarr (this repo), FlareSolverr-compatible API (`/v1`) |
| Engine | `nodriver` + Chrome/Chromium, Xvfb/headed display path in current production image |
| Good features | FlareSolverr API compatibility; cookie cache (with optional `COOKIE_CACHE_FILE` disk persistence) for eligible anonymous cookie-only reads; bounded HTTP response cache + `curl_cffi` keep-alive probe (`HTTP_PROBE_FIRST`) with singleflight dedupe; configurable warm browser pool (`WARM_POOL_SIZE`, recycling limits, global `PROXY_URL` support); session reuse; Turnstile token handling + isolated bounded cache; origin locking; bounded concurrency; `/ready` + optional `BYPASSARR_API_TOKEN`; Prometheus (`PROMETHEUS_HOST` defaulting to `127.0.0.1`) / `/stats`; proxy support; Linux RSS session recycle |
| Known constraints | Unauthenticated by default (opt-in `BYPASSARR_API_TOKEN`); trusted-network service; SSRF protections cover IPv6 transition/embedded-IPv4 ranges and DNS caching, while DNS-rebinding/TOCTOU pinning on HTTP probes and browser redirect edges remain follow-ups; Chrome runs with `--no-sandbox` in container |
| Local benchmark snapshot (2026-12-18, `bypassarr:latest` sha256:3a7dbb1a1476, built 2026-12-19T01:50Z from `185fe9d`) | Fresh browser per local loopback request: median ~439-457 ms (one transient API 500 on a 10th request, not reproduced). Reused session: ~41-42.5 ms. Fresh-container Scraping Course demos: both `cloudflare-challenge` and `cf-antibot` PASS at ~13.8 s (`bench/results/challenges/2026-12-18-bypassarr-challenges-latest.jsonl`). |
| Later local demo runs (2026-12-19, successive local builds) | 15 records, 13/15 PASS overall; challenge 7/7 PASS 6.9-8.7 s; antbot 6/8 PASS 6.9-7.4 s, 1 HTTP 500 after 60.3 s, 1 inconclusive content check. Last two runs shared one container across both demos (`bench/results/challenges/2026-12-19-cherrypick-challenges.jsonl`, README snapshot). |

## Related projects / repos

### 1) FlareSolverr (upstream compatibility target)
- Repo: https://github.com/FlareSolverr/FlareSolverr
- Role: API/behavior compatibility target (Prowlarr expects FlareSolverr-style `/v1`).
- Good features: established API contract, broad ecosystem familiarity, session semantics.
- Why not “replace with it”: Bypassarr exists to keep FlareSolverr compatibility while improving behavior/performance/operational fit for this setup. Upstream does not include Bypassarr-specific fixes/features from this repo.
- Possibility: keep strict contract compatibility; borrow ideas only when validated.

### 2) Byparr
- Repo: https://github.com/ThePhaseless/Byparr (referenced during comparison)
- Role: related FlareSolverr-style solver project / comparison point.
- Good features: similar problem space; lightweight project focus (project-specific; verify current implementation before adopting).
- Evidence here: no local Byparr benchmark artifact in `bench/results`; only comparison context in sessions/memories.
- Why not adopted: no local proof it solves our target demos better in this stack; API/behavior differences would need validation against Prowlarr/FlareSolverr contract.
- Possibility: re-benchmark with the same harness before any adoption.

### 3) nodriver (current engine)
- Repo: https://github.com/ultrafunkamsterdam/nodriver
- Role: current browser automation engine used by Bypassarr.
- Good features: CDP-based control without typical WebDriver surface; works with current Bypassarr solver flow; supports headed/Xvfb path used now.
- Evidence: Bypassarr+nondriver integration passes real demo runs when used through Bypassarr’s solver logic (see baseline above). Raw nodriver alone (no Bypassarr challenge logic) failed: 0/10 PASS on 2026-12-18 stack bench (all BLOCKED “Just a moment…” interstitial; `bench/results/stacks/2026-12-18-stack-bench.jsonl`).
- Why raw nodriver alone is insufficient: challenge handling/waiting/interaction logic is needed; raw page fetch does not reliably clear Cloudflare demo challenges.
- Possibility: remain default engine; improve Bypassarr logic around it.

### 4) zendriver
- Repo: https://github.com/cdpdriver/zendriver
- Role: nodriver-style alternative evaluated as raw stack and as a Bypassarr engine experiment.
- Good features: similar CDP model; occasional fast passes.
- Evidence:
  - Raw stack bench (2026-12-18): 4/10 PASS, 1 ERROR (`ProtocolException`), 4 INCONCLUSIVE, 1 BLOCKED (`bench/results/stacks/2026-12-18-stack-bench.jsonl`).
  - Raw rerun (2026-12-18): 2/2 PASS but only 1 run (`bench/results/stacks/2026-12-18-stack-bench-rerun.jsonl`).
  - Bypassarr engine experiment (`Bypassarr-zen` labels, 2026-12-18): 11/12 PASS; slower (~24 s) vs Bypassarr-nodriver 12/12 PASS (~14 s) in same comparison set (`bench/results/challenges/2026-12-18-zen-challenges.jsonl`, `...-nodriver-challenges-compare.jsonl`).
- Why not in our stack: slower and less reliable/consistent than nodriver in observed runs; experiment was removed after unfavorable measurements (see `bypassarr-deferred-items.md` / commit context).
- Possibility: re-test only with a concrete hypothesis and repeated fresh runs; keep deferred.

### 5) Patchright (Playwright patch)
- Repo: https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python (stack name used: `patchright`)
- Role: patched Playwright Chromium automation.
- Good features: Playwright ergonomics; stealth-oriented patches.
- Evidence: 0/2 PASS in rerun (both BLOCKED, ~61-65 s) (`bench/results/stacks/2026-12-18-stack-bench-rerun.jsonl`).
- Why not in our stack: did not pass demo challenges in observed run; would add Playwright browser/runtime footprint and a different automation model.
- Possibility: only revisit with reproducible pass evidence and a clear integration plan.

### 6) Camoufox
- Repo: https://github.com/daijro/camoufox
- Role: stealth Firefox-based browser client.
- Good features: anti-fingerprinting focus; Firefox engine diversity.
- Evidence: 1/2 PASS (cf-antibot PASS ~7.2 s, cloudflare-challenge INCONCLUSIVE ~15.7 s; 1 run) (`bench/results/stacks/2026-12-18-stack-bench-rerun.jsonl`).
- Why not in our stack: mixed result, different browser/runtime; would complicate image size and operational model; no FlareSolverr-compatible integration proof here.
- Possibility: investigate as a fallback engine only after repeatable challenge passes.

### 7) Playwright WebKit
- Repo/runtime: https://playwright.dev/ (WebKit engine)
- Role: alternate browser engine check.
- Good features: lightweight-feeling alternative engine; Playwright API.
- Evidence: 0/2 PASS. Rerun showed quick exceptions (`exception Error`, ~0.3 s, status unknown); another run showed BLOCKED interstitials (~61 s) (`bench/results/stacks/2026-12-18-stack-bench-rerun.jsonl`, `bench/results/stacks/2026-12-18-stack-bench-webkit.jsonl`).
- Why not in our stack: inconsistent/bad outcomes on target demos; engine behavior differs from Chrome path Cloudflare challenges expect.
- Possibility: low priority.

### 8) Lightpanda (Docker)
- Repo: https://github.com/lightpanda-io/browser
- Role: lightweight headless browser experiment.
- Good features: very fast startup/fetch in observed runs; small-footprint goal.
- Evidence: 0/4 PASS; all BLOCKED with 403 in 0.9-1.0 s (`bench/results/stacks/2026-12-18-lightpanda-fixed.jsonl`).
- Why not in our stack: failed Cloudflare demo challenges; likely insufficient JS/browser fidelity for this use case.
- Possibility: watch project maturity, but not viable for current Cloudflare challenge path.

### 9) Scrapling (StealthyFetcher)
- Repo: https://github.com/D4Vinci/Scrapling
- Role: stealth browser/fetch framework.
- Good features: high-level scraping API; built-in stealth/fetcher modes.
- Evidence: no local pass/fail record in `bench/results/stacks` (stack supported by harness, but not recorded as a run here).
- Why not in our stack: unproven in this repo’s recorded runs; would require adapting to FlareSolverr-style long-lived session/response contract.
- Possibility: run `python bench/stack_bench.py "scrapling (stealth)" --json bench/results/stacks/<date>-scrapling.jsonl` and evaluate.

### 10) curl_cffi
- Repo: https://github.com/lexiforest/curl_cffi
- Role: browser-impersonating HTTP client (no full browser).
- Good features: low resource use, fast, TLS/HTTP fingerprint impersonation, simple Python API.
- Evidence: no local pass/fail record in `bench/results/stacks` (supported by harness).
- Why not in our stack (for Cloudflare challenge solving): no JS execution/DOM/browser challenge runtime; cannot replace a real browser for interactive Turnstile/JS challenge flows. May only work for endpoints that do not require active challenge execution.
- Possibility: optional “browserless first probe” exists (`HTTP_PROBE_FIRST`) for already-clear pages; curl_cffi could be considered only for that narrow fast path with strict fallbacks.

### 11) primp
- Repo: https://github.com/deedy5/primp
- Role: browser-impersonating HTTP client.
- Good features: lightweight/fast HTTP client with impersonation.
- Evidence: no local run record in `bench/results/stacks`.
- Why not in our stack: same limitation as other browserless clients — no JS/browser challenge execution.
- Possibility: narrow probe-only experiments only.

### 12) tls-client
- Repo: https://github.com/FlorianREGAZ/Python-Tls-Client
- Role: TLS-fingerprinted HTTP client.
- Good features: TLS fingerprint control.
- Evidence: no local run record in `bench/results/stacks`.
- Why not in our stack: browserless; cannot solve JS/browser challenges. Also lower-level maintenance/integration risk vs current stack.
- Possibility: low; only for non-challenge HTTP probing.

### 13) cloudscraper
- Repo: https://github.com/VeNoMouS/cloudscraper
- Role: Cloudflare-oriented Python requests wrapper.
- Good features: simple API; historical CF bypass attempts.
- Evidence: no local run record in `bench/results/stacks`.
- Why not in our stack: not a real browser; unreliable for modern interactive challenges/Turnstile; would not satisfy Bypassarr’s browser-session model.
- Possibility: not recommended as primary engine.

### 14) urllib (plain) — baseline
- Role: plain Python HTTP baseline in stack bench.
- Good features: zero extra dependency; useful control baseline.
- Evidence: supported by harness; no recorded run file in `bench/results/stacks`.
- Why not: no impersonation, no JS/challenge handling.
- Possibility: baseline only.

### 15) B00H0O/cloudflare-solver (Rust) — considered
- Repo: https://github.com/B00H0O/cloudflare-solver
- Role: user-suggested comparison (Rust).
- Good features (from metadata review note): MIT-licensed; has Dockerfile + Compose.
- Evidence in repo: no local benchmark record. Memory notes no measured Docker image footprint reported in README; GitHub repo size is not image size.
- Why not in our stack (current): unvalidated against Bypassarr’s FlareSolverr `/v1` contract and Prowlarr flow; would require integration layer + benchmark proof.
- Possibility: evaluate as separate service/experiment; measure real image size and challenge pass rate with same demo harness.

### 16) B00H0O/Cloudflare-challenge (JavaScript) — considered
- Repo: https://github.com/B00H0O/Cloudflare-challenge
- Role: user-suggested reference.
- Good features (from metadata review note): MIT-licensed.
- Evidence in repo: no Dockerfile/Compose noted; no local benchmark.
- Why not in our stack: not a drop-in FlareSolverr-compatible service; integration cost unclear.
- Possibility: mine ideas only; do not adopt without a runnable service + benchmark.

### 17) B00H0O/cloudflare-jsd-solver (Go) — considered
- Repo: https://github.com/B00H0O/cloudflare-jsd-solver
- Role: user-suggested reference (JSD-focused).
- Good features (from metadata review note): MIT-licensed.
- Evidence in repo: no Dockerfile/Compose noted; no local benchmark.
- Why not in our stack: appears narrower than full challenge/browser flow; not a FlareSolverr API replacement.
- Possibility: reference only unless a clear scope match is proven.

### 18) Additional FlareSolverr-compatible & solver projects (Dec 2026 survey)

| Project | Stack / Notes | Status in Bypassarr |
|---|---|---|
| `athuld/GoAndBypassCloudflare` | Go + DrissionPage-lineage pool (`CF_BROWSERS=3`), cookie cache JSON | Speed reference target (4.9–7.9 s cold, 34–39 ms repeat); inspired `WARM_POOL_SIZE`, `COOKIE_CACHE_FILE`, and fast-mode preset |
| `sarperavci/CloudflareBypassForScraping` | Python / DrissionPage v3.0 (upstream lineage for `GoAndBypassCloudflare`) | Reference for optional proxy exit-IP binding and reusable browser pool with per-request proxies |
| `mehmetcansahin/camouflare` | Camoufox + FlareSolverr API | Inspired `GET /ready`, opt-in `BYPASSARR_API_TOKEN`, and warm pooling |
| `icemellow-me/turnstile-solver` | Turnstile solver service | Inspired configurable `CAPTCHA_API_URL` for self-hosted 2captcha-compatible providers |
| `unseensnick/Solverr` / `mjlescano/playcha` / `camoucat` | Alternate FlareSolverr-style / Camoufox solver experiments | Tracked; `camoucat` powers the separate `Bypassarr-camoufox` port |
| `germondai/trawl` | TS/Node/Bun + Camoufox + FlareSolverr `/v1` + MCP | Reference for 4-tier escalation and optional Redis session cache driver |
| `nabil-ak/Solvearr` | Lightweight FlareSolverr `/v1` TLS-impersonation proxy | Low-RAM fast-path reference |
| `Rhevin/obscura-solverr` | FlareSolverr `/v1` + Obscura headless engine | Minimal-RAM engine watch item |
| `brainplusplus/go-camoufox` | Go Camoufox launcher (WebDriver BiDi) | Native Go launcher watch item |
| `yfedoseev/browser_oxide` | Rust headless browser + native TLS/JA4 + `deno_core` | Long-term Rust engine watch item |
| `AnthonyRAFFY/scrappey_proxy` | Thin FlareSolverr `/v1` proxy | External-backend API translation pattern |

## Removed / deferred experiments

- **Zendriver engine integration** — removed after unfavorable measurements (slower/less consistent than nodriver in observed runs).
- **Experimental Rust solver hook** — removed (no favorable measured result retained).
- **Deferred (decision):** nokk engine, isolated worlds, UA-from-Browser.getVersion, sub-1GB no-Xvfb build, Zendriver.
- **Implemented since Dec 19:** warm browser pool (`WARM_BROWSER` / `WARM_POOL_SIZE` / recycling limits), `curl_cffi` keep-alive HTTP probe (`HTTP_PROBE_FIRST`) with anonymous response cache & singleflight dedupe, `COOKIE_CACHE_FILE`, `GET /ready`, `BYPASSARR_API_TOKEN`, `CAPTCHA_API_URL`, and `PROMETHEUS_HOST`.
- **No-Xvfb image experiment (2026-12-18, image `b981db9336ff`):** 962 MB local disk / 277 MB compressed (saved ~235.7 MB, 19.7%), but default startup failed because Xvfb missing and WebGL unavailable; Canvas2D/screenshot checks passed. Not production-ready.

## Suggested next checks for the other agent

1. Re-run missing stack baselines with `bench/stack_bench.py --repeat 5 --json ...` for `curl_cffi`, `primp`, `tls-client`, `cloudscraper`, `scrapling (stealth)` (install deps one by one; record SKIPPED/ERROR as-is).
2. Re-test any promising browser stack with the full Bypassarr API path (`bench/bench.ps1 -Challenges`) not just raw stack bench.
3. For B00H0O/cloudflare-solver, measure actual Docker image size and demo pass/freshness using the same rules (no repo-size guesses).
4. Keep FlareSolverr `/v1` compatibility and Prowlarr behavior as hard gates.
5. Do not commit/push/publish secrets or unrelated files; keep results sanitized.
