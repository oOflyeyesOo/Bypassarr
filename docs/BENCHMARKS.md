# Bypassarr (Camoucat) benchmarks

All measurements below are **offline `--network none` loopback benchmarks** run locally in Docker (no external network, no live challenge sites). Image sizes are reported by `docker image ls`.

## Fresh 4-way `--network none` comparison (December 25, 2026)

Identical `--network container:` sidecar runner (`bench/local_pages.py`) for every image. Note: sidecar TCP boot polls via short-lived helper containers and adds ~1.5–3 s overhead compared to in-container `/health` polling.

| Service | Image | Digest | Size | Sidecar TCP boot | Idle / post RAM | Stateless first / repeat med | Session first / repeat med |
|---|---|---|---:|---:|---:|---:|---:|
| **`Bypassarr-camoufox` (fast-mode, `pool=1`)** | `bypassarr-camoufox:local` | `4e8ba5ee34bc` | `2.28 GB` | `8.39 s` *(in-container: `5.34 s`)* | `599.2 / 594.0 MiB` | **`22 ms` / `3.0 ms`** | **`114 ms` / `56.0 ms`** |
| **`Bypassarr-camoufox` (browser, `pool=1`)** | `bypassarr-camoufox:local` | `4e8ba5ee34bc` | `2.28 GB` | `9.40 s` *(in-container: `6.30 s`)* | `598.4 / 521.9 MiB` | **`124 ms`** / `385.5 ms` | **`64 ms` / `45.5 ms`** |
| **`Bypassarr-nodriver`** | `bypassarr:latest` | `a4e4bd5be26b` | **`1.25 GB`** | **`3.76 s`** | `334.5 / 361.6 MiB` | `158 ms` / `257.0 ms` | `725 ms` / `73.0 ms` |
| **`GoAndBypassCloudflare` (`CF_BROWSERS=1`)** | `ghcr.io/athuld/goandbypasscloudflare:latest` | `40f1995a0ff2` | `1.55 GB` | `6.53 s` | **`310.9 / 310.9 MiB`** | *HTTP 500 (loopback rejected)* | *HTTP 500 (loopback rejected)* |
| **`Byparr`** | `ghcr.io/thephaseless/byparr:latest` | `c66fa161187b` | `3.62 GB` | `7.13 s` | `93.8 / 125.4 MiB` | `4,997 ms` / `3,089.5 ms` | `3,611 ms` / `3,264.0 ms` *(destroy HTTP 502)* |

### Key takeaways

- **vs `Byparr`:** `Bypassarr-camoufox` is `1.34 GB` smaller, **~1,030× faster** on fast-mode stateless repeat (`3.0 ms` vs `3,089.5 ms`), **8× faster** on browser-mode stateless repeat (`385.5 ms` vs `3,089.5 ms`), **56× faster** on first session request (`64 ms` vs `3,611 ms`), and **72× faster** on session repeat (`45.5 ms` vs `3,264.0 ms`). `Byparr` also returned `HTTP 502` on session destroy.
- **vs `Bypassarr-nodriver`:** `Bypassarr-nodriver` has a smaller image (`1.25 GB`), faster TCP boot (`3.76 s`), lower RAM (`334.5 MiB`), and faster browser-mode stateless repeat (`257 ms` vs `385.5 ms`). `Bypassarr-camoufox` wins on fast-mode stateless (`3.0 ms` vs `257 ms`), first session request (`64 ms` vs `725 ms`), and session repeat (`45.5 ms` vs `73.0 ms`).
- **vs `GoAndBypassCloudflare`:** `GoAndBypassCloudflare` is a static Go binary with a direct Juggler/BiDi client (no Python runtime or Node.js Playwright driver), giving it a smaller image (`1.55 GB`), lower idle RAM (`310.9 MiB`), and `6.53 s` sidecar TCP boot. Because it rejects loopback requests with `HTTP 500`, offline per-request latency cannot be compared directly here. *(For reference, its README self-reports `4.9–7.9 s` cold, `34–39 ms` repeat, `~800 MiB` peak RAM — not independently measured offline.)*

## Additional `bypassarr-camoufox:local` measurements (`8a6a39441ccee` / `4e8ba5ee34bc`)

Changes included in `4e8ba5ee34bc` (with `GeoIP` kept, `WARM_POOL_SIZE=1`):
- `36260fb` — probe validation, WS backstop, LRU proxy standby reuse, single-eval inspect
- `9bfb7d7` — offset `curl_cffi` warm import (`time.sleep(1.0)` before import) to cut boot GIL contention
- `collections.OrderedDict` LRU for `_response_cache`
- `sessions.create` idle warm-pool borrowing with background refill (`warm_browser.has_ready_for_session` / `acquire_for_session`)
- `CURLOPT_RESOLVE` DNS pinning on `curl_cffi` HTTP probes (initial URL and every redirect hop, unpinned via `-{host}:{port}` in `finally:`)
- `EngineBrowser._process_pid` exposing the Playwright Node driver PID so `SESSION_MAX_MEMORY_MB` works on Linux `/proc` (verified live in Docker: `over_at_1mb=True`, `over_at_16gb=False`)

| Metric (`8a6a39441ccee`, `--network none`, `pool=1`) | Browser mode | Fast-mode (`HTTP_PROBE_FIRST=true`) |
|---|---:|---:|
| In-container `/health` boot | **6,304 ms** | **5,342 ms** |
| Wall boot (`docker run` → `/health`) | 8,258 ms | 6,453 ms |
| Paced `400 ms` median (min) | `68.0 ms` (`42 ms`) | **`4.0 ms`** (`3 ms`) |
| Concurrent `2×10` wall (throughput) | `4,407 ms` (`2.27 rps`, med `662 ms`) | **`58 ms`** (`172.41 rps`, med `9.0 ms`) |
| Protected-origin clearance cold → repeat med | `2,017 ms` → `487 ms` | `2,045 ms` → **`4 ms`** (`[4, 6, 4, 3, 3]`, `cached clearance probe`) |

### What changed vs earlier builds

- **Browser-mode `--session` first request:** `3,175 ms` → **`64–73 ms`** (**-97.7% to -98.0%**)
- **Fast-mode `--session` first request:** `2,848 ms` → **`114–151 ms`** (**-94.7% to -96.0%**)
- **Fast-mode in-container `/health` boot:** `7.38–7.71 s` (pre-`9bfb7d7`) → **`5,342 ms`**
- **Clearance replay note:** The transient `HTTP 500` seen once in an earlier inline fixture run was caused by Firefox requesting `/favicon.ico`, hitting the fixture's fallback branch and overwriting `cf_clearance=cleared-tok` with `local-test`. Returning `404` for `/favicon.ico` eliminated it completely (both modes passed `clearance_cold` + all 5 repeats with zero 500s).

### Docker verification checks (`8a6a39441ccee`, browser mode, `--network none`)

- `docker_pages.py`: **PASS** (`exit=0`) — verified `/first`, `/second`, `/set`, `/reuse`, `/after-error`, `/form`, `/cookie-form`
- `docker_javascript.py`: **PASS** (`exit=0`) — `/ready 44 ms`, `/delayed 1,363 ms`, `/redirect 1,076 ms` (all `rendered True`, `final_url True`, `status 200`)
- `docker_javascript.py --reuse`: **PASS** (`exit=0`) — **`/ready 59 ms`** *(was `335 ms`)*, `/delayed 1,056 ms`, `/redirect 1,058 ms`
- `docker_drain.py`: **PASS** (`exit=0`) — verified in-flight response completed on `SIGTERM`

### Caveats & test suite

- `WARM_POOL_SIZE=1` is the default because doubling to `pool=2` added `~365 MiB` idle RAM for negligible stateless gain in `fast-mode`.
- `HTTP_PROBE_FIRST=true` skips the browser when a response has no challenge markers, so bare client-side JS pages (e.g. `docker_javascript.py` `/ready` returning raw `<main>pending</main>`) are not executed unless a browser session/challenge triggers.
- Skipping Camoucat's throwaway headless Linux GPU probe (when no `DISPLAY` or `/dev/dri/renderD*` is present) saved **`~6.0 s`** on startup; set `CAMOUCAT_GPU_PROBE=true` to force it.
- Unit tests (`4e8ba5ee34bc`): **`505 tests in 8.233s — OK (skipped=1)`**.
