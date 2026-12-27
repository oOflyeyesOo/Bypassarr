# Nodriver / Chrome (`Bypassarr`) Improvements Backlog

> [Replacement scheduling results](CONTEXT-BENCHMARKS.md#follow-up--scheduling-the-replacement-window) cover the Chrome and Camoufox lifecycle gap, ten consecutive requests and two public HTML pages. The updated scheduler reduces median tab setup time. Burst tail latency and CPU use still need longer measurements.

> [December 26 follow-up](CONTEXT-BENCHMARKS.md) covers the standby startup regression, whole-context disposal, cookie isolation and a local CPU, memory and rendering comparison. Pool sizing, recycling, proxy matching and debug-only visibility logging were already present in the working tree.

Concrete fixes, performance wins, and architecture ideas applicable to the `nodriver`/Chrome edition in this repo (`main` @ `ea9397e`), gathered from auditing this codebase, the separate `Bypassarr-camoufox` port (`camoufox-port` @ `59c5fbe`), and public FlareSolverr-compatible projects.

> Status updated Dec 25, 2026: most items in Sections 1, 2, 3, and 6 are now implemented in the working tree. Remaining follow-ups are noted below (`CURLOPT_RESOLVE` IP pinning requires a live `curl_cffi`/Docker environment, and `bench/results/` curation / live head-to-head benchmarking remain pending).

> Kept strictly scoped to browser-service architecture, caching, pooling, performance, API ergonomics, observability, and housekeeping.

---

## 1. High-Impact Speed Wins (Beat `GoAndBypassCloudflare`)

Reference target (from `athuld/GoAndBypassCloudflare` README benchmarks): **4.9–7.9 s** cold, **34–39 ms** repeat, **51.3 s** total CPU, **~800 MiB** peak RAM. Local `Bypassarr` records (`2026-12-23` / v3.9.3) already sit at **5.4–9.6 s** cold and **41–43 ms** reused session on single-stream runs.

1. **Reuse a persistent `curl_cffi` `Session` per worker in `_probe_fetch_curl_cffi`** ([src/flaresolverr_service.py](../src/flaresolverr_service.py#L1247))
   - Currently `_probe_fetch_curl_cffi` calls `creq.get(...)` statelessly, paying a fresh TCP + TLS handshake on every HTTP probe.
   - Use a `threading.local()` `curl_cffi.requests.Session` for keep-alive connection pooling **while strictly clearing/disabling cookies on every call** so anonymous probes can never bleed cookies across origins or callers.
   - Keep existing `_validate_request_url(next_url)` SSRF checks on every redirect hop (`allow_redirects=False`).

2. **Avoid unconditional `document.visibilityState` IPC on warm handoff** ([src/warm_browser.py](../src/warm_browser.py))
   - `Standby.take()` evaluates `document.visibilityState` after `page.bring_to_front()` solely for a `logging.debug(...)` line, paying an extra CDP roundtrip on every warm request even at `LOG_LEVEL=info`.
   - Guard with `if logging.getLogger().isEnabledFor(logging.DEBUG):`.

3. **Deduplicate concurrent HTTP probe misses** ([src/flaresolverr_service.py](../src/flaresolverr_service.py#L1541))
   - `_cmd_request_get` runs `_probe_without_browser(req)` *outside* `_origin_solve_lock`. When N identical requests arrive cold with `HTTP_PROBE_FIRST=true`, all N probe upstream simultaneously before checking the cache.
   - Either add lightweight singleflight coalescing keyed by `_response_cache_key(req)` or check the cache after acquiring a short per-key probe lock.

4. **Upgrade single-standby pool to configurable N-browser warm pool (`WARM_POOL_SIZE`)** ([src/warm_browser.py](../src/warm_browser.py))
   - Currently `Standby` holds at most **1** standby browser (`self.browser`). Under concurrent requests (`MAX_CONCURRENT_SOLVES` > 1), the 2nd+ request misses the pool and cold-boots Chrome.
   - Inspired by `GoAndBypassCloudflare` (`CF_BROWSERS=3`) and `mehmetcansahin/camouflare`. Default to `1` to preserve low idle RAM, and allow raising via `WARM_POOL_SIZE` (bounded by `MAX_CONCURRENT_SOLVES`).

5. **Keep warm pool active when `PROXY_URL` is configured** ([src/warm_browser.py](../src/warm_browser.py))
   - Both `acquire(proxy)` and `running()` currently disable the warm pool entirely whenever `PROXY_URL` is set in env or passed per request.
   - For a fixed global `PROXY_URL`, the pool can launch warm browsers with that proxy directly.

6. **Optional disk persistence for anonymous cookie cache** ([src/flaresolverr_service.py](../src/flaresolverr_service.py#L108))
   - `cookie_cache` is currently in-memory only; container restarts wipe warm state (unlike `GoAndBypassCloudflare`'s `cf_cookie_cache.json`).
   - Add opt-in `COOKIE_CACHE_FILE` (e.g., `/config/cookie_cache.json`) storing **only** anonymous origin-scoped entries already permitted by `_cache_write_allowed`. Persist `expires_at` as wall-clock epoch (since `time.monotonic()` does not survive restarts), validate TTL on load, write atomically, and restrict permissions (`0o600` on POSIX).

7. **Consider documenting a "fast mode" preset**
   - `HTTP_PROBE_FIRST` currently defaults to `false`. Keeping it opt-in preserves strict browser fidelity, while documenting a preset (`HTTP_PROBE_FIRST=true`, `WARM_POOL_SIZE=2`–`3`, `COOKIE_CACHE_FILE=/config/cookie_cache.json`, `DISABLE_MEDIA=true`) makes the speed/fidelity trade-off explicit for users comparing against `GoAndBypassCloudflare`.

---

## 2. Features Already Built in `Bypassarr-camoufox` Worth Porting to `nodriver`

| Feature | Source commit in `Bypassarr-camoufox` | Why it helps `nodriver`/Chrome |
| :--- | :--- | :--- |
| **Warm pool recycling by uses, age, and idle timeout** | `59c5fbe` (`WARM_POOL_RECYCLE_USES`, `WARM_POOL_RECYCLE_SECONDS`, `WARM_POOL_IDLE_TIMEOUT`) | Prevents long-lived pooled Chrome processes from accumulating memory bloat or stale state without shutting down the service. All default to `0` (off) with warn-and-disable parsing for invalid values. |
| **`blockMedia` request/config alias** | `711c932` | Cleaner per-request/DTO ergonomics for skipping heavy assets when only HTML/DOM is needed. |
| **Strict interstitial classification** | `e0f5020` / `d231bcc` | Reduces false positives/negatives when classifying whether a page is still an interstitial vs. loaded content (verify against `nodriver`'s `ea9397e` hardening before merging so the best rules from both are kept). |

---

## 3. API, Ops & Observability Improvements (from Related Projects)

1. **Readiness endpoint (`GET /ready`)** *(idea from `mehmetcansahin/camouflare`)*
   - Keep `/health` as cheap liveness (`{"status": "ok"}`).
   - Add `/ready` reporting whether the browser event loop is running, concurrency slots/active solves, and warm-pool readiness (without launching a browser).

2. **Opt-in API token authentication (`BYPASSARR_API_TOKEN`)** *(idea from `mehmetcansahin/camouflare`)*
   - Leave unauthenticated by default for drop-in Prowlarr/AIOStreams compatibility.
   - When `BYPASSARR_API_TOKEN` is set, require matching header (`Authorization: Bearer <token>` or `X-API-Key: <token>`) on `/v1` and `/stats` using constant-time comparison (`hmac.compare_digest`), keeping `/health` open for Docker healthchecks.

3. **Configurable base URL for self-hosted 2captcha-compatible solver backends** *(idea from `icemellow-me/turnstile-solver`)*
   - `src/captcha_solvers/twocaptcha.py` can accept an optional `CAPTCHA_API_URL` so users can point at self-hosted providers that follow the standard 2captcha request/response contract.

4. **Track response-cache hits/misses on `/stats` and Prometheus**
   - `_metrics` already increments `response_cache_hits` and `response_cache_misses` ([src/flaresolverr_service.py](../src/flaresolverr_service.py#L531)), so double-check whether `get_stats()` and the `/stats` HTML dashboard expose them alongside `cache_hits` (cookie cache).

5. **Expose `WARM_BROWSER` and cache/pool tuning vars consistently**
   - Check `.env.example`, `compose.yaml`, and `README.md` so `WARM_BROWSER`, `RESPONSE_CACHE_TTL`, `MAX_RESPONSE_CACHE_*`, and (once ported) `WARM_POOL_SIZE` / `WARM_POOL_RECYCLE_*` / `COOKIE_CACHE_FILE` are all documented in one place.

---

## 4. Known Bugs, Gaps & Housekeeping in This Repo

- **Update [docs/RELATED-PROJECTS.md](RELATED-PROJECTS.md):** done Dec 25, 2026 — updated baseline status and added the newly surveyed projects.
- **Clean up untracked 0-byte scratch files:** `test_output.txt` and `test_results.txt` are gone; `srccontent.txt` (0 bytes, Dec 25) cleaned up.
- **Review untracked benchmark/handoff artifacts:** decide which `bench/results/2026-12-22-*.jsonl` / `2026-12-23-*.jsonl` records belong in Git and update [docs/BENCHMARKS.md](BENCHMARKS.md) / [README.md](../README.md) with the verified `2026-12-23` local numbers.
- **Note on `docs/HANDOFF-2026-12-20.md`:** still cites older HEAD `ebed1f3` (v3.9.1) — keep as historical record or archive.
- **No-Xvfb / image-size track:** remains deferred per `docs/RELATED-PROJECTS.md` (`b981db9336ff` saved ~19.7% but broke default startup/WebGL).
- **Remaining security/perf follow-ups:** done Dec 25, 2026 — `CURLOPT_RESOLVE` IP pinning added and verified against `curl_cffi` 0.17.1 in `bypassarr:latest`; `/v1` JSON is pre-serialized once with lightweight metrics metadata passed to `prometheus_plugin` via `request.environ['bypassarr.metrics_response']`; `_page_is_challenge` collapsed to 1 `tab.evaluate` call (with fallback for plain-title mocks). Only live head-to-head re-benchmarking and deciding which untracked `bench/results/` files to commit remain.

---

## 5. Suggested Order of Work

1. Port `WARM_POOL_RECYCLE_*` limits (`59c5fbe`) + guard `visibilityState` IPC in `src/warm_browser.py`.
2. Switch `_probe_fetch_curl_cffi` to a cookie-cleared `threading.local()` `Session` + add singleflight probe dedupe.
3. Add optional `WARM_POOL_SIZE` + fixed-`PROXY_URL` warm-pool support.
4. Add opt-in `COOKIE_CACHE_FILE` disk persistence (anonymous entries only, wall-clock expiry, atomic write).
5. Add `/ready`, optional `BYPASSARR_API_TOKEN`, and expose response-cache metrics on `/stats`.
6. Update `docs/RELATED-PROJECTS.md`, remove empty `test_output.txt` / `test_results.txt`, and run head-to-head local fixture benchmarks (latency, CPU time, peak RAM).

---

## 6. Cross-Cutting Findings from Parallel Bug / Security / Perf Audits (`Bypassarr-camoufox`)

These issues were surfaced by our parallel audit of `Bypassarr-camoufox` and also apply directly to the `nodriver`/Chrome codebase — verify & fix in `Bypassarr` separately:

### Security
- **IPv6 transition/embedded-IPv4 SSRF bypass:** `ip.is_global` returns `True` for `64:ff9b::/96` (NAT64), `::ffff:0:0/96`, `::/96`, and `2001::/32`. Explicitly block those networks in `_is_blocked_ip_address()`.
- **DNS rebinding / TOCTOU SSRF:** `_assert_safe_hostname()` validates DNS then discards resolved IPs while `curl_cffi`/`urllib`/Chrome re-resolve. Pin resolved IPs for HTTP probes (`CURLOPT_RESOLVE` / custom connection) and keep container egress restricted.
- **Anonymous response cache privacy:** skip caching responses carrying `Set-Cookie`, `Cache-Control: no-store`/`private`/`no-cache`, or non-`Accept-Encoding` `Vary`; never replay `set-cookie` or arbitrary cookies from cached probe responses.
- **Turnstile token cache isolation & bounds:** gate `_turnstile_cache_get`/`_put` on `_is_anonymous_request()`, normalize keys with `_origin_and_host()`, and cap map size.
- **HTTP probe OOM & env-proxy inheritance:** cap probe read bytes and disable env proxy inheritance (`trust_env=False` / `ProxyHandler({})`).
- **Secret redaction gaps:** extend `log_redact.py` for JSON-quoted keys (`"token": "..."`, `"password": "..."`), `clientKey`, `cookie:`/`set-cookie:`, and IPv6 bracket preservation in `redact_url()`; redact captcha solver and Prometheus plugin error strings.
- **Prometheus exposure & crash:** `prometheus_plugin.export_metrics()` should ignore non-`dict` responses (e.g., `/ready`, `/stats?format=json`, 401 strings); add `PROMETHEUS_HOST` defaulting to `127.0.0.1`.

### Performance & Throughput
- **Waitress `threads=4` default:** `create_server(...)` omits `threads=`, so 4 blocked solves starve `/health`, `/ready`, `/stats`, and cache hits. Raise via `WAITRESS_THREADS` (e.g. `max(16, MAX_CONCURRENT_SOLVES * 4)`).
- **Triple full-payload JSON ser/de:** `utils.object_to_dict()` does `json.loads(json.dumps(...))` and Bottle calls `json.dumps()` again. Replace with direct dict conversion + return pre-serialized JSON on `/v1`.
- **Uncached per-subresource DNS lookups:** `_guard_browser_requests()` calls `socket.getaddrinfo()` on every subresource. Add a short-TTL DNS cache (30–60s) and skip `to_thread` on hits.
- **17 sequential IPC roundtrips on non-challenge pages:** collapse title + access-denied + challenge selector checks into one `evaluate(...)` call, and read `document.title` once per solve iteration.
- **`run_async()` lock fast-path:** check `if _loop is None:` before acquiring `_loop_start_lock`.
- **Lock-free `_has_cached_cookies()`:** avoid `deepcopy`ing cached cookies just to check existence.
- **O(1) response-cache eviction:** replace `_response_cache` + `_response_cache_lru` with `collections.OrderedDict` and incremental byte accounting.

---

## 7. Additional FlareSolverr-Compatible Projects Discovered

| Project | Stack / Notes | Idea worth borrowing |
| :--- | :--- | :--- |
| **`germondai/trawl`** | TS/Node/Bun + Camoufox + FlareSolverr `/v1` + MCP | 4-tier escalation (HTTP → cached session → pool → proxy); optional Redis session cache driver (`SESSION_CACHE_DRIVER=redis`) |
| **`nabil-ak/Solvearr`** | Lightweight FlareSolverr `/v1` proxy | Pure TLS-impersonation fast path for low-RAM `*arr` stacks |
| **`Rhevin/obscura-solverr`** | FlareSolverr `/v1` + Obscura headless engine | Minimal-RAM engine comparison point |
| **`brainplusplus/go-camoufox`** | Go Camoufox launcher (WebDriver BiDi) | Native Go launcher without Python runtime if ever revisiting Go |
| **`yfedoseev/browser_oxide`** | Rust headless browser + native TLS/JA4 + `deno_core` | Long-term watch for lightweight Rust browser engines |
| **`AnthonyRAFFY/scrappey_proxy`** | Thin FlareSolverr `/v1` API proxy | API translation pattern for offloading to external solver backends |
| **`sarperavci/CloudflareBypassForScraping`** | Python/DrissionPage v3.0 (upstream lineage for `GoAndBypassCloudflare`) | Optional proxy exit-IP binding for cookie-cache invalidation (`CF_IP_CHECK_ENABLED`), stripping internal auth headers before upstream forwarding, and reusable browser pool with per-request proxies |
