# Bypassarr on Camoucat (Camoufox) - port design

Date: 2026-12-22
Status: draft for approval

## Intent and why

Bypassarr is a FlareSolverr-compatible browser service (Prowlarr/AIOStreams
proxy) built around nodriver + Chrome, with a heavily tuned solve loop,
session store, warm-browser pool, cookie caches, metrics and a stats
dashboard. The goal is a **separate copy** that keeps all of that work but
runs on the Camoucat (formerly Camoufox) Firefox engine, to try a
Firefox-based fingerprint. The Chrome version on `main` must stay intact.

The copy lives in the worktree `C:\Users\oofly\Bypassarr-camoufox` on
branch `camoufox-port`, based on `main` @ cb53401. All work happens there.
This is meant to become a publishable parallel build (its own compose
service/image naming, README, CHANGELOG, eventually a release), not a
throwaway experiment.

## Goals

1. The service boots, serves `/health`, `/v1` and `/stats` on Camoucat.
2. The existing solve loop is reused: challenge classification, cookie
   caches, clearance grace/reload, Turnstile handling, sessions, warm pool,
   metrics, request logging.
3. Engine-specific code is isolated behind one adapter so the service code
   keeps its shape.
4. The existing test suite passes (engine-dependent tests adapted, behavioral
   tests kept).
5. Docker packaging runs on Linux without Xvfb for the headless browser.

## Non-goals

- Keeping the Chrome/nodriver engine in the copy. Camoucat replaces it.
- Matching the current image size. The Camoucat browser is ~2.5 GB installed
  plus GeoIP; the image will be far larger than the Chrome one. Accepted.
- Exact CDP semantics that Firefox does not have (DOM piercing, Fetch
  domain, Input domain).
- Rotating fingerprints or persistent contexts.
- Multi-arch Docker images. The copy targets Linux amd64 only.

## Anti-goals

- Touching the `main` checkout, its bench files or README during the port.
- Pretending the shim covers CDP behavior it does not (silent no-ops that
  change solve behavior).
- A shim so clever it hides the engine. Anything unmappable is rewritten
  natively and visibly.

## Constraints

- Camoucat 0.5.12 / camoucore 0.8.3 pin Playwright < 1.63 (1.62.0 installed),
  Python 3.11-3.14 (dev .venv: 3.13.15).
- Browser build: official/stable `v159.0-beta.48`, installed via
  `camoucat fetch` under `C:\Users\oofly\AppData\Local\camoucat` (2.5 GB
  browser dir + 119 MB GeoIP).
- `page.evaluate` runs in an **isolated world** by default. Anything reading
  page JS globals (`window.turnstile`, ...) needs `main_world_eval=True` and
  the `'mw:'` expression prefix.
- No CDP: no `DOM.getDocument(pierce)`, no `Fetch` domain, no `Input`
  domain, no `page.pdf`, no CDP sessions.
- Firefox identity only - one-way door for the copy.

## Approaches

1. **Compat-shim port** (chosen). Adapter exposing the nodriver-shaped
   surface the service uses (`browser.main_tab`, `create_context`,
   `cookies.get_all()`, `tab.evaluate/query_selector/get_content/close`,
   `tab.add_handler/remove_handler`, `tab.send(<cdp command>)`), plus native
   rewrites where no mapping exists.
2. **Native Playwright port.** Rewrite every browser-touching function
   idiomatically. Cleanest long-term, but re-tunes the hot solve path with
   less evidence.
3. **Fresh minimal solver.** Rejected earlier: discards the tuned base.

### Slice evidence (spike/)

One slice was built both ways: launch -> tab -> request guard -> navigate ->
wait page ready -> evaluate title -> query selector -> cookie jar ->
screenshot -> close. The shim path runs the real `_guard_browser_requests`,
`_navigate`, `_wait_page_ready` and `_has_cf_clearance` unmodified
(`spike/engine_shim.py`, 237 adapter LOC; harness `spike/slice.py`).

- Local fixture page: both ports returned title `Slice Fixture`, found `h1`,
  no cf_clearance, ~19.8 KB screenshot.
- Public page with `ALLOW_PRIVATE_URLS=false`, so the Fetch->`page.route`
  mapping was live: both ports loaded example.com, title `Example Domain`,
  ~61 KB screenshot. The interception mapping works.
- Per-step latencies were within noise of each other. Launch/close dominates
  everything (multi-second, 5-21 s across runs depending on cold start),
  which is far slower than Chrome launch. Warm pool and session reuse matter
  more on this engine, not less.
- Not exercised: DOM piercing (`cdp_dom.get_document` raises in the shim),
  Turnstile clicking, media blocking, POST form replay.

Conclusion: approach 1 is viable for the mappable surface. The three places
that cannot be shimmed (DOM piercing, request interception details, raw
input) are rewritten natively.

## Design

### Engine adapter (`src/engine.py`, new)

Owns the Playwright/Camoucat lifecycle and the nodriver-shaped facades:

- `EngineBrowser`: `start()` (launch via `AsyncCamoucat`, create main page),
  `main_tab`, `create_context(url)`, `cookies.get_all()` (aggregate over live
  contexts), `stopped` (`not browser.is_connected()`), `close()`.
- `EngineTab`: `get/evaluate/query_selector/get_content/close`,
  `bring_to_front`, handler registration mapped to Playwright events
  (`framenavigated`, `domcontentloaded`, `response`), and `send(command)`
  dispatch for the CDP commands the service actually issues (navigate,
  capture_screenshot, bring_to_front, frame tree, cookies, blocked URLs,
  bypass service worker, mouse events).
- `utils.get_browser` / `close_browser` / `get_user_agent` are reimplemented
  on top of it with their signatures unchanged, so `sessions.py`,
  `warm_browser.py` and the service call sites stay as they are.
- Command dispatch keys off the nodriver command generator's module file and
  qualname (`gi_code.co_filename`, `co_qualname`). This is the shim's least
  clean point; it is confined to one function and covered by tests.
- Ownership model: unchanged from the Chrome build - each session owns its
  browser (`get_browser` per session), and the warm pool holds its own
  browser with context tabs. Playwright proxies are launch-level, so a
  proxied session needs its own browser anyway. To keep cross-session
  `cf_clearance` cache reuse coherent, every launch uses one pinned identity
  (fixed fingerprint config/seed, OS, locale, screen) instead of a
  re-randomized fingerprint per launch.

### Native rewrites (not shimmed)

- **Request guard** (`_guard_browser_requests`): `page.route('**/*')` handler;
  blocked URLs abort, allowed continue. Document status via
  `page.on('response')`. Keeps `_validate_request_url` and the
  `_blocked_document` flag. (The spike already ran this mapping through the
  shim; the port moves it into the adapter/service directly.) Coverage
  matches today: HTTP(S) requests including each redirect hop; service
  workers are blocked while the guard is active; WebSocket handshakes are
  not interceptable on Firefox (the same gap the CDP Fetch guard has today)
  and are documented as such.
- **Media blocking**: `page.route` abort matching the existing glob list
  (fnmatch), installed once and toggled by pattern list.
- **Cookie seeding**: `context.add_cookies` with url/domain translation.
- **Navigation** (`_navigate`): `page.goto(url, wait_until='commit')` then the
  existing `_wait_page_ready` loop, keeping today's semantics (return at
  commit, bounded readiness wait). Response status from `goto`.
- **Turnstile iframe position**: Playwright locator
  `iframe[src*="challenges.cloudflare.com"]` pierces open shadow roots;
  failing that, a main-world eval walk; failing that the existing keyboard
  path. Closed shadow roots are unreachable on Firefox - accepted, documented.
- **Screenshot**: `page.screenshot()` base64-encoded into the response DTO.
- **Proxy**: Playwright proxy dict (`server`, `username`, `password`) from
  the existing PROXY_* env or the per-request proxy. Full parity kept:
  authenticated HTTP(S), SOCKS5 (Camoucat passes auth), per-session proxy
  affinity, and warm-pool bypass for proxied requests. The MV3 Chrome
  extension is deleted.
- **X11 click**: the xdotool path only runs when `DISPLAY` exists. Headless
  Linux runs without Xvfb now, so Turnstile clicking may need Xvfb + headed
  Firefox to keep the real-OS-click path. Builder should test both; prefer
  no Xvfb unless Turnstile fails.

### Sessions and warm pool

- `browser.create_context()` -> `browser.new_context()` + page.
- `browser.stopped` -> `not is_connected()`.
- Memory ceiling: Playwright exposes no browser PID. Milestone 1 degrades to
  "no ceiling" (log once); builder may add a psutil child-process lookup.
- `close_browser`: `await browser.close()` + context-manager exit. No process
  kill logic.

### Service surface

- Version strings in `/stats` and startup logs switch from Chrome/nodriver to
  Camoucat/Firefox/camoucore (keep the Bypassarr package version from
  package.json).
- `HEADLESS` default on Windows stays as today; Linux Docker runs headless
  without Xvfb.

### Docker

New runtime base with Firefox/Playwright deps (libgtk-3-0, libasound2,
libx11-xcb1, libdbus-glib-1-2, libxt6, fonts, ... - use the Playwright Firefox
apt list). Linux amd64 only. Bake the browser at build time with
`camoucat fetch` (expect a multi-GB layer), GeoIP included. Keep dumb-init,
healthcheck, non-root user, EXPOSE 8191/8192. Remove Chrome install and
Xvfb unless Turnstile needs it.

### Tests

- Keep behavioral tests as-is where they mock only the tab surface.
- Replace nodriver-shaped fakes with shim fakes in `test_warm_browser`,
  `test_session_lifetime`, `test_lifecycle`, `test_clearance_grace_reload`,
  `test_http_probe`, cookie-cache tests.
- Rewrite `test_launch_args` for Camoucat/Playwright launch options.
- New adapter tests: command dispatch, event mapping, cookie jar aggregation.
- `bench/stack_bench.py` CDP usage is adapted last (it is off-limits until
  the port owns it).

## Milestones

1. Adapter + launch + local page smoke (spike already proves the shape).
2. Service boots on Camoucat; `/v1 GET` solves a simple page; sessions and
   warm pool work.
3. Challenge solving, benchmark-grade: the same CF-protected site list the
   Chrome build is tested against, a fixed trial count per site, recording
   success rate and median solve latency for both engines. Proposed
   threshold: success rate no worse than the Chrome baseline by more than
   one site, median latency no worse than 2x Chrome. Turnstile, cookie
   caches and clearance grace included.
4. Docker image builds and runs headless on Linux (amd64).
5. Benchmarks vs the Chrome build; publishable packaging (own compose
   service/image naming, README, CHANGELOG) and adapted `stack_bench.py`.

## Left to the builder

- Exact Camoucat launch options (os/locale/screen/geoip/humanize) and whether
  uBO stays enabled.
- Whether Xvfb is needed for reliable Turnstile clicks.
- psutil-based memory ceiling or a documented degradation.
- POST replay mechanics on Playwright.
- Test-by-test adaptation details.
