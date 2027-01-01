# Bypassarr (Camoucat)

**A FlareSolverr-compatible Camoucat (Firefox) browser service for Prowlarr and AIOStreams.** This local branch runs a slimmed Camoucat/Playwright engine in one Docker container (kept separate from the `nodriver`/Chrome fork) and connects through the familiar `/v1` API.

[Quick start](#quick-start) · [Prowlarr](#connect-prowlarr) · [Benchmarks](docs/BENCHMARKS.md) · [Settings](#settings)

## Performance (local `--network none`, `WARM_POOL_SIZE=1`)

| **5.34 s** | **2.5 ms** | **73 ms** | **39.5 ms** |
| :---: | :---: | :---: | :---: |
| Fast-mode in-container `/health` boot | Fast-mode stateless repeat median | Browser-mode first session request | Browser-mode session repeat median |

Measured on the local `bypassarr-camoufox:local` image (`sha256:8a6a39441ccee`, `2.28 GB`, `GeoIP` kept). Borrowing an idle warm browser for `sessions.create` cut the first session request from **3,175 ms → 73 ms** (browser mode) and **2,848 ms → 151 ms** (fast-mode). Full tables and comparison caveats are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

## Why Bypassarr (Camoucat)

- **FlareSolverr API compatible.** Supports GET, POST, named sessions, `returnOnlyCookies`, and per-request proxies.
- **Fast warm-pool & optional HTTP probe.** Keeps one warm Camoucat browser (`WARM_POOL_SIZE=1` default) with isolated contexts, detaches idle warm browsers into new named sessions with background refill, and optionally tries `curl_cffi` (Firefox TLS/HTTP2 impersonation) first when `HTTP_PROBE_FIRST=true` (including exact-origin, UA-matched anonymous `cf_clearance` replay).
- **Slimmed container with GeoIP kept.** Multi-stage Docker build (`2.28 GB`), `nodriver` removed, non-Linux font packs and unused ML libs stripped, `GeoIP` (`120 MB`) preserved, and headless host GPU probing skipped automatically when no `DISPLAY` or `/dev/dri/renderD*` is present.
- **Hardened & observable.** Non-root container, SSRF checks on URLs and redirects, bounded `OrderedDict` HTTP response cache, opt-in `BYPASSARR_API_TOKEN`, `/ready`, `/health`, `/stats`, and opt-in Prometheus metrics bound to `127.0.0.1` by default.

## Quick start

Build locally (this branch is kept local):

```bash
docker build -t bypassarr-camoufox:local .
```

Run in default warm-browser mode (`WARM_POOL_SIZE=1`):

```bash
docker run -d --name bypassarr-camoufox \
  --shm-size 1g --stop-timeout 35 --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8191:8191 \
  -v bypassarr-camoufox-config:/config \
  --restart unless-stopped \
  bypassarr-camoufox:local
```

Or enable fast-mode (`HTTP_PROBE_FIRST=true`) to serve clean pages and cleared anonymous origins via `curl_cffi` before falling back to Camoucat:

```bash
docker run -d --name bypassarr-camoufox \
  --shm-size 1g --stop-timeout 35 --cap-drop ALL --security-opt no-new-privileges \
  -e HTTP_PROBE_FIRST=true \
  -p 127.0.0.1:8191:8191 \
  -v bypassarr-camoufox-config:/config \
  --restart unless-stopped \
  bypassarr-camoufox:local
```

*(Note: `HTTP_PROBE_FIRST=true` skips the browser for pages without challenge markers, so client-side JS-only pages that return bare HTML without a challenge may not be executed.)*

## Connect Prowlarr

1. Open Prowlarr and go to **Settings → Indexer Proxies → + → FlareSolverr**.
2. Set **Host** to `http://bypassarr:8191` (same Docker network) or `http://127.0.0.1:8191` (host).
3. Add a **Tag**, then assign that tag to each indexer that needs it.

## Settings

See [.env.example](.env.example) for the full commented list. Key variables:

| Setting | Default | Notes |
| --- | --- | --- |
| `WARM_BROWSER` / `WARM_POOL_SIZE` | `true` / `1` | Keeps 1 warm Camoucat browser; extra slots roughly double RAM |
| `WARM_POOL_ROTATE` | `false` | With two or more slots, switch browsers at periodic memory cleanup boundaries. |
| `WARM_POOL_SHARE_DRIVER` | `false` | With rotation enabled, use one Playwright driver for the warm browsers. The slots keep separate Firefox processes unless browser sharing is also enabled. Named sessions launch their own browser. A driver outage can interrupt all rotating slots. |
| `WARM_POOL_SHARE_BROWSER` | `false` | Experimental. Run exactly two rotating windows in one Firefox parent. Requires the shared driver, window adapter and window reuse. A browser failure interrupts both slots. |
| `WARM_POOL_REUSE_WINDOW` | `false` | Experimental Docker build option for rotating shared drivers. Create a separate tab and context inside the slot's Firefox window only after release. Rebuild when enabling it. |
| `WARM_PREPARE_DELAY_SECONDS` | `0.75` with rotation, otherwise `0.15` | Start preparing a fresh window after this delay or immediately on release, whichever comes first. Window reuse always waits for release. |
| `HTTP_PROBE_FIRST` / `HTTP_PROBE_TIMEOUT` | `false` / `5` | Fast-mode `curl_cffi` probe before launching/using a browser |
| `CAMOUCAT_GPU_PROBE` | *(auto)* | Skips Camoucat's ~6 s throwaway headless GPU probe when no GPU/display exists; set `true` to force |
| `COOKIE_CACHE_TTL` / `TURNSTILE_CACHE_TTL` | `1800` / `240` | Anonymous cache TTLs in seconds (`0` disables) |
| `MAX_RESPONSE_CACHE_ENTRIES` / `RESPONSE_CACHE_TTL` | `256` / `1740` | Bounded `OrderedDict` LRU cache for anonymous probe GETs |
| `MAX_CONCURRENT_SOLVES` / `MAX_SESSIONS` | auto / `8` | Concurrency and persistent session limits |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Idle cleanup interval (`0` disables) |
| `PROXY_URL` / `PROXY_USERNAME` / `PROXY_PASSWORD` | *(none)* | Default outbound proxy (per-request proxies also use LRU standbys) |
| `BYPASSARR_API_TOKEN` | *(unset)* | Optional Bearer / `X-API-Key` auth for `/v1` and `/stats` |
| `ALLOW_PRIVATE_URLS` | `false` | Blocks loopback/private/metadata URLs unless `true` |
| `PROMETHEUS_ENABLED` / `PROMETHEUS_HOST` / `PROMETHEUS_PORT` | `false` / `127.0.0.1` / `8192` | Opt-in Prometheus exporter (warns if bound non-loopback) |
| `CAPTCHA_SOLVER` / `CAPTCHA_API_KEY` / `CAPTCHA_API_URL` | `none` / *(none)* / *(default)* | Optional `capsolver` or `twocaptcha` fallback |

## Safety basics

- Keep port `8191` bound to `127.0.0.1` or a private Docker network, or set `BYPASSARR_API_TOKEN`.
- Loopback, private, and cloud-metadata targets are blocked by default unless `ALLOW_PRIVATE_URLS=true`.
- Use network-layer egress controls as a backstop against DNS rebinding or WebSocket/redirect edge cases.
- Keep secrets in `.env` (untracked; copy from [.env.example](.env.example)).

## API & developer quick start

| Endpoint | Purpose |
| --- | --- |
| `POST /v1` | FlareSolverr-compatible command API |
| `GET /health` | Liveness check (`{"status": "ok"}`) |
| `GET /ready` | Readiness check (event loop, concurrency, warm pool) |
| `GET /stats` | HTML dashboard (`?format=json` for JSON) |
| `GET /` | Version and detected Camoucat engine version / User-Agent |
| `GET :8192/metrics` | Prometheus metrics (when `PROMETHEUS_ENABLED=true`) |

Run offline unit tests (Python 3.13):

```powershell
$env:PYTHONPATH = 'src'
C:\Users\oofly\Bypassarr\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

## Reference

- [docs/BENCHMARKS.md](docs/BENCHMARKS.md) — latest offline Docker benchmark numbers and comparison table.
- [docs/TESTING.md](docs/TESTING.md) — offline test inventory and Docker smoke checks.
- [compose.yaml](compose.yaml) and [.env.example](.env.example) — Compose and environment templates.

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) — original API design.
- [Bypassarr](https://github.com/oOflyeyesOo/Bypassarr) — upstream `nodriver`/Chrome fork this branch diverged from.
- [Camoucat](https://github.com/daijro/camoufox) / Playwright — Firefox engine and automation layer.

### Optional Linux memory settings

Use `docker compose -f compose.yaml -f compose.memory.yaml up -d` to apply the tested allocator settings to an existing local build. Include `--build` if you are also changing the Firefox window adapter. To return to the base environment, recreate the service with `docker compose -f compose.yaml up -d --force-recreate`.

The overlay sets the glibc arena limit to two, the heap trim threshold to 128 KiB and the Node semi-space limit to 4 MiB. It supplies its own `NODE_OPTIONS` value. Merge any custom Node options before using it. It leaves the browser count and isolation settings alone. These are allocator preferences, not a container memory limit. Keep headroom for browser startup, larger pages and concurrent sessions.

### Experimental Firefox window reuse

To try this on the local fork, set these values in the Compose environment and rebuild the image with `docker compose build` before starting it.

```dotenv
WARM_POOL_SIZE=2
WARM_POOL_ROTATE=true
WARM_POOL_SHARE_DRIVER=true
WARM_POOL_REUSE_WINDOW=true
```

For manual Docker builds use `--build-arg FIREFOX_WINDOW_REUSE=true` and set the four runtime variables above. Keep the default off for an unmodified upstream browser. The build step modifies the pinned Firefox TargetRegistry module inside the image and rejects unknown module versions. Review that adapter and rerun the isolation tests when changing Firefox versions. Turning the runtime option off restores the regular handoff path. Rebuild without the flag to restore the original browser archive.

Each anonymous checkout still gets a new Playwright context and tab. The slot attaches its next blank tab only after release, verifies ownership and closes the previous context before handing out the replacement. With independent Firefox processes, every tenth close still precedes refill. Named sessions use separate browsers. Browser-wide state such as CPU and memory is shared, so this is unsuitable as a process boundary between untrusted tenants.

#### Two windows in one Firefox parent

To try the lower-memory mode, add `WARM_POOL_SHARE_BROWSER=true` to the four settings above. Rebuild the image from this checkout, including when upgrading from the original single-window adapter. Use `docker compose -f compose.yaml -f compose.memory.yaml up -d --build` for the tested allocator settings. Set the flag to false and recreate the service to restore separate parents.

Each slot leases a different window. The pinned adapter reads an inert slot label on each new context before opening its first blank page. It checks context ownership and absence of an opener. Shared slots disable closed-tab and closed-window undo history. Each slot replaces its native host every 250 first-page opens. Slot 1 first turns over at open 100 and slot 0 at 225, keeping the two schedules apart. During replacement a third window may briefly coexist until the previous context closes. The pinned adapter removes per-page and per-context shared metadata on disposal. The browser still runs its normal garbage collector. In shared mode the optional adapter requests one heap minimization pass every 40 page closes. Other configurations keep the original full trim every ten closes. Subprocesses still handle web content. Contexts isolate page storage, but a browser outage or memory pressure affects both slots. Named sessions, unmatched proxies and overflow launches remain outside the shared parent.

Run the two-window lifecycle test with the opt-in image.

```sh
docker run --rm -i --network none --shm-size 1g -e WARM_POOL_SIZE=2 -e WARM_POOL_ROTATE=true -e WARM_POOL_SHARE_DRIVER=true -e WARM_POOL_REUSE_WINDOW=true -e WARM_POOL_SHARE_BROWSER=true fork-test python - < tests/docker_two_windows.py
```

To check the window count and same-origin storage isolation, run the following with a locally built image tagged `fork-test`.

```sh
docker run --rm -i --network none --shm-size 1g -e EXPECT_REUSE=1 -e WARM_POOL_REUSE_WINDOW=true fork-test python - < tests/docker_window_reuse.py
docker run --rm -i --network none --shm-size 1g fork-test python - < tests/docker_window_reuse.py
```
