# Tool & Stack Comparison

Spreadsheet export: [tool-comparison.csv](tool-comparison.csv) (renders as a searchable table on GitHub and opens directly in Excel / Google Sheets).

> **Scope:** This document records architecture, runtime dependencies, API surface, container disk footprint (measured locally via `docker image inspect` on 2027-01-01), and public GitHub metadata (`gh api` snapshot on 2027-01-01: stars, last pushed date, primary language, archive status, and SPDX license). Anti-bot/CAPTCHA bypass pass rates, Turnstile solving benchmarks, and evasion tuning details are intentionally excluded.

## Summary of Measured Local Container Images

Sizes come from `docker image inspect` (`Size` field in bytes). Decimal GB uses `1e9` bytes; binary GiB uses `1024^3` bytes.

| Image | Bytes | Decimal GB | Binary GiB | Built (UTC) | Role |
|---|---:|---:|---:|---|---|
| `lightpanda/browser:nightly` | 226,275,325 | 0.23 GB | 0.21 GiB | 2026-12-17 | Headless browser engine |
| `ghcr.io/rhevin/obscura-solverr:latest` | 264,493,730 | 0.26 GB | 0.25 GiB | 2026-08-25 | External FlareSolverr-style server |
| `bypassarr-measure-20261219-1:latest` | 961,729,235 | 0.96 GB | 0.90 GiB | 2026-12-19 | No-Xvfb size experiment (not production-ready) |
| `flaresolverr/flaresolverr:latest` | 1,069,715,575 | 1.07 GB | 1.00 GiB | 2026-09-12 | Upstream FlareSolverr API target |
| `ghcr.io/reclassified/flaresolverr:latest` | 1,178,931,573 | 1.18 GB | 1.10 GiB | 2026-12-08 | External FlareSolverr-style server |
| `bypassarr:zen-test` | 1,207,331,868 | 1.21 GB | 1.12 GiB | 2026-12-19 | Removed Zendriver experiment |
| `bypassarr:latest` | 1,215,292,011 | 1.22 GB | 1.13 GiB | 2027-01-01 | Primary local Bypassarr (`nodriver`) |
| `bypassarr-rs-chrome:local` | 1,262,291,379 | 1.26 GB | 1.18 GiB | 2027-01-01 | Local Rust + Chrome trusted-page renderer |
| `bypassarr-rs:latest` | 1,443,840,862 | 1.44 GB | 1.34 GiB | 2027-01-01 | Local Rust + Camoufox (`bookworm-slim`) |
| `ghcr.io/athuld/goandbypasscloudflare:latest` | 1,555,588,719 | 1.56 GB | 1.45 GiB | 2026-12-29 | External Go server |
| `theyka/turnstile_solver:latest` | 1,697,979,030 | 1.70 GB | 1.58 GiB | 2025-02-22 | External Python server |
| `bypassarr-camoufox:perf` | 2,284,414,139 | 2.28 GB | 2.13 GiB | 2027-01-01 | Local Python + Camoucat Firefox (`amd64` only) |
| `ghcr.io/thephaseless/byparr:latest` | 3,624,522,123 | 3.62 GB | 3.38 GiB | 2026-11-05 | External FlareSolverr-style server |
| `bypassarr-camouwolf:spike` | 5,452,451,758 | 5.45 GB | 5.08 GiB | 2026-12-25 | Local experimental spike |

## 1. Local Variants & Experiments

| Tool | Source / Branch | Language / Runtime | Browser / Engine | API Surface | Arch | Disk (GB / GiB) | License | Operational Notes |
|---|---|---|---|---|---|---|---|---|
| Bypassarr (`nodriver`) | [oOflyeyesOo/Bypassarr (`main`)](https://github.com/oOflyeyesOo/Bypassarr) | Python 3.13 (`trixie-slim`), Bottle/Waitress | Google Chrome Stable (`amd64`) / Debian Chromium (`arm64`) + Xvfb | `/v1`, `/`, `/health`, `/ready`, `/stats` | amd64 / arm64 | 1.22 / 1.13 | MIT | Drops non-English Chrome locales, Widevine, optimization-guide model, and unused assets. |
| Bypassarr-camoufox | [`camoufox-port`](https://github.com/oOflyeyesOo/Bypassarr/tree/camoufox-port) | Python 3.13 (`trixie-slim`), Bottle/Waitress | Camoucat Firefox (`camoucat[geoip]==0.5.12`) | FlareSolverr `/v1` | amd64 only | 2.28 / 2.13 | MIT | Strips non-Linux fonts (`M`/`W`/`MW`), Iosevka variants, uBlock addon, `libonnxruntime`/`libmozinference`, and build-time pip. |
| Bypassarr-rs | [`rs-camoufox`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-camoufox) | Rust 2021 (`debian:bookworm-slim`), Axum/Tokio | Camoufox via `camoufox-juggler` 0.11 (direct pipe) | `/v1`, `/`, `/health` | amd64 | 1.44 / 1.34 | MIT | Orphan branch; no Python/Node.js runtime; `bookworm-slim` avoids `trixie`'s `libLLVM19`/`libgallium`/`libz3` chain; strips non-Linux fonts, Iosevka, uBlock, and ML libs. |
| Bypassarr-rs-chrome | [`rs-chrome`](https://github.com/oOflyeyesOo/Bypassarr/tree/rs-chrome) | Rust 2021 (`debian:trixie-slim`), Axum/Tokio | Google Chrome Stable (`amd64`) / Debian Chromium (`arm64`) via CDP pipes | `/`, `/health`, `/v1` (anonymous `request.get`, empty `sessions.list`) | amd64 / arm64 | 1.26 / 1.18 | MIT | Orphan branch; trusted-page renderer only; no challenge solving or clearance replay; sandbox enabled by default in Compose; no Python/Node.js runtime. |
| Bypassarr (no-Xvfb experiment) | `bypassarr-measure-20261219-1:latest` | Python 3.13 (`trixie-slim`) | Chrome/Chromium without Xvfb | FlareSolverr `/v1` | amd64 | 0.96 / 0.90 | MIT | 2026-12-18 size experiment; default startup failed without Xvfb and WebGL was unavailable; Canvas2D/screenshot checks passed. |
| Bypassarr (`zen-test`) | `bypassarr:zen-test` | Python 3.13 + Zendriver | Chrome/Chromium + Xvfb | FlareSolverr `/v1` | amd64 | 1.21 / 1.12 | MIT | 2026-12-18 engine experiment; Zendriver integration was subsequently removed. |
| Bypassarr-camouwolf (spike) | `bypassarr-camouwolf:spike` | Python | Camouwolf | Experimental | amd64 | 5.45 / 5.08 | Verify upstream | Spike image only; not a production build. |

## 2. External Server Projects & Engines (Pulled Locally)

| Tool | Source | Language | Browser / Engine | API Surface | Disk (GB / GiB) | Stars | Last Pushed | License | Operational Notes |
|---|---|---|---|---|---:|---:|---|---|---|
| FlareSolverr | [FlareSolverr/FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) | Python | Chromium / Selenium-style (verify upstream) | FlareSolverr `/v1` | 1.07 / 1.00 | 16,665 | 2026-10-24 | MIT | Upstream API compatibility target referenced by Prowlarr and Bypassarr. |
| Byparr | [ThePhaseless/Byparr](https://github.com/ThePhaseless/Byparr) | Python | Verify upstream | FlareSolverr-style API | 3.62 / 3.38 | 2,286 | 2027-01-01 | GPL-3.0 | Largest pulled external server image on disk locally. |
| Reclassified FlareSolverr | [Reclassified/FlareSolverr](https://github.com/Reclassified/FlareSolverr) | Python | Verify upstream | FlareSolverr-style API | 1.18 / 1.10 | 2 | 2026-12-23 | MIT | Pulled external container image. |
| GoAndBypassCloudflare | [athuld/GoAndBypassCloudflare](https://github.com/athuld/GoAndBypassCloudflare) | Go | DrissionPage-lineage browser pool | HTTP server API | 1.56 / 1.45 | 411 | 2026-12-29 | MIT | Uses persistent JSON cookie cache and pooled browser instances. |
| obscura-solverr | [Rhevin/obscura-solverr](https://github.com/Rhevin/obscura-solverr) | Rust | Obscura headless engine | FlareSolverr `/v1` | 0.26 / 0.25 | 2 | 2026-12-09 | Apache-2.0 | Smallest pulled FlareSolverr-style image measured locally. |
| theyka/turnstile_solver | `theyka/turnstile_solver` (container image) | Python | Verify upstream | HTTP server API | 1.70 / 1.58 | — | — | Verify upstream | No matching GitHub repo found (404); local startup check did not become ready within 180 s. |
| Lightpanda | [lightpanda-io/browser](https://github.com/lightpanda-io/browser) | Zig | Lightpanda headless browser | Browser / CDP | 0.23 / 0.21 | 44,163 | 2027-01-01 | AGPL-3.0 | Smallest browser container image measured locally. |

## 3. Libraries & Runtimes (No Standalone Container Image Measured)

| Tool | Source | Category | Language | Engine | Stars | Last Pushed | License | Notes |
|---|---|---|---|---|---:|---|---|---|
| nodriver | [ultrafunkamsterdam/nodriver](https://github.com/ultrafunkamsterdam/nodriver) | Browser automation | Python (`0.50.99` in Bypassarr) | Chrome / Chromium (CDP) | 5,201 | 2026-10-26 | AGPL-3.0 | Current automation library in `Bypassarr`. |
| zendriver | [cdpdriver/zendriver](https://github.com/cdpdriver/zendriver) | Browser automation | Python | Chrome / Chromium (CDP) | 1,535 | 2026-12-10 | AGPL-3.0 | Evaluated and removed from `Bypassarr`. |
| Patchright | [Kaliiiiiiiiii-Vinyzu/patchright-python](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) | Browser automation | Python (Playwright fork) | Patched Chromium | 1,640 | 2026-12-31 | Apache-2.0 | Adds Playwright runtime footprint vs `nodriver`. |
| Camoufox / camoucat | [daijro/camoucat](https://github.com/daijro/camoucat) | Browser engine / library | C / Python (Firefox fork) | Custom Firefox | 15,418 | 2027-01-01 | MPL-2.0 | GitHub `daijro/camoufox` redirects to `daijro/camoucat`. |
| camoucat (PyPI pkg) | PyPI `camoucat[geoip]==0.5.12` | Browser automation | Python / C | Camoucat Firefox | 15,418 | 2027-01-01 | MPL-2.0 | Powers `Bypassarr-camoufox`. |
| Playwright WebKit | [playwright.dev](https://playwright.dev/) | Browser engine / library | Playwright runtime | WebKit | — | — | Verify upstream | Alternative browser engine tracked in stack harness. |
| Scrapling | [D4Vinci/Scrapling](https://github.com/D4Vinci/Scrapling) | Scraping library | Python | Browser / HTTP modes | 111,275 | 2027-01-01 | BSD-3-Clause | Not a drop-in FlareSolverr `/v1` server. |
| curl_cffi | [lexiforest/curl_cffi](https://github.com/lexiforest/curl_cffi) | HTTP client | Python (`0.17.1` in Bypassarr) | None | 7,074 | 2026-12-29 | MIT | Used for optional HTTP probe path; no JS/DOM runtime. |
| primp | [deedy5/primp](https://github.com/deedy5/primp) | HTTP client | Rust / Python bindings | None | 655 | 2026-12-29 | MIT | Lightweight HTTP client; no JS/DOM runtime. |
| tls-client | [FlorianREGAZ/Python-Tls-Client](https://github.com/FlorianREGAZ/Python-Tls-Client) | HTTP client | Python / native library | None | 828 | 2026-11-07 | MIT | HTTP client library; no JS/DOM runtime. |
| cloudscraper | [VeNoMouS/cloudscraper](https://github.com/VeNoMouS/cloudscraper) | HTTP client | Python | None | 6,848 | 2025-06-10 | MIT | HTTP wrapper; no browser/JS runtime. |
| urllib | Python stdlib | HTTP client | Python | None | — | — | PSF | Zero-dependency control baseline in `bench/stack_bench.py`. |

## 4. Reference Repositories Surveyed (Not Pulled Locally)

| Project | Source | Language | Engine / Architecture | Stars | Last Pushed | Archived | License | Notes |
|---|---|---|---|---:|---|---|---|---|
| B00H0O/cloudflare-solver | [B00H0O/cloudflare-solver](https://github.com/B00H0O/cloudflare-solver) | Rust | Verify upstream | 44 | 2026-10-09 | No | MIT | Has Dockerfile + Compose; image size not measured locally. |
| B00H0O/Cloudflare-challenge | [B00H0O/Cloudflare-challenge](https://github.com/B00H0O/Cloudflare-challenge) | JavaScript | Verify upstream | 14 | 2026-10-16 | No | MIT | No Dockerfile/Compose noted. |
| B00H0O/cloudflare-jsd-solver | [B00H0O/cloudflare-jsd-solver](https://github.com/B00H0O/cloudflare-jsd-solver) | Go | Verify upstream | 29 | 2026-09-16 | No | MIT | Narrower scope than `/v1` service; no Dockerfile/Compose noted. |
| CloudflareBypassForScraping | [sarperavci/CloudflareBypassForScraping](https://github.com/sarperavci/CloudflareBypassForScraping) | Python | DrissionPage v3.0 | 2,724 | 2026-12-31 | No | MIT | Lineage noted for `GoAndBypassCloudflare`; pool/proxy design reference. |
| camouflare | [mehmetcansahin/camouflare](https://github.com/mehmetcansahin/camouflare) | Python | Camoufox | 9 | 2026-10-29 | No | Apache-2.0 | Surveyed Dec 2026; `/ready`, opt-in API token, warm pool reference. |
| icemellow-me/turnstile-solver | [icemellow-me/turnstile-solver](https://github.com/icemellow-me/turnstile-solver) | Python | Verify upstream | 1 | 2026-07-08 | No | None listed | Surveyed Dec 2026; configurable provider URL interface reference. |
| Solverr | [unseensnick/Solverr](https://github.com/unseensnick/Solverr) | Python | Verify upstream | 26 | 2026-12-31 | No | GPL-3.0 | Surveyed Dec 2026. |
| playcha | [mjlescano/playcha](https://github.com/mjlescano/playcha) | Python | Verify upstream | 3 | 2026-02-27 | No | None listed | Surveyed Dec 2026. |
| trawl | [germondai/trawl](https://github.com/germondai/trawl) | TypeScript | Camoufox (`FlareSolverr /v1` + MCP) | 1,477 | 2026-12-30 | No | AGPL-3.0 | Surveyed Dec 2026; optional Redis cache reference. |
| Solvearr | [nabil-ak/Solvearr](https://github.com/nabil-ak/Solvearr) | Python | HTTP proxy (`FlareSolverr /v1`) | 40 | 2025-05-15 | **Yes** | None listed | Archived upstream; lightweight proxy architecture reference. |
| go-camoufox | [brainplusplus/go-camoufox](https://github.com/brainplusplus/go-camoufox) | Go | Camoufox (WebDriver BiDi) | 7 | 2026-06-12 | No | None listed | Surveyed Dec 2026; native Go launcher watch item. |
| browser_oxide | [yfedoseev/browser_oxide](https://github.com/yfedoseev/browser_oxide) | Rust | Custom headless (`deno_core`) | 152 | 2026-07-29 | No | NOASSERTION | Surveyed Dec 2026; long-term Rust engine watch item. |
| scrappey_proxy | [AnthonyRAFFY/scrappey_proxy](https://github.com/AnthonyRAFFY/scrappey_proxy) | Python | External backend proxy (`FlareSolverr /v1`) | 20 | 2025-04-03 | No | GPL-3.0 | Surveyed Dec 2026; thin API translation proxy pattern. |

## Notes on Methodology

- Only local Docker image sizes directly reported by `docker image inspect` are listed with byte counts; unpulled repositories are marked as not measured rather than estimated from GitHub repository size.
- GitHub stars, last pushed dates, primary languages, archive flags, and SPDX licenses were queried from the GitHub REST API (`gh api`) on 2027-01-01.
- `NOASSERTION` reflects GitHub's license classifier when a repo contains a custom or non-standard license file; `None listed` means no license was detected via the API.
- See [RELATED-PROJECTS.md](RELATED-PROJECTS.md) for earlier repository notes kept intact in this workspace.
