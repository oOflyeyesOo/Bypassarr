# Testing

Bypassarr validates behavior with offline unit tests (no live Cloudflare solve, no credentials) and optional Docker/live smoke checks.

## Run the offline suite

From the repository root, use Python 3.13 to match the release workflow. Create the virtual environment once. Installing dependencies needs network access; running the tests does not.

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r test-requirements.txt
$env:PYTHONPATH='src'; .venv\Scripts\python.exe -m unittest discover -s tests -t .
```

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r test-requirements.txt
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
```

CI installs Node for the generated proxy callback test. This test skips locally if Node is missing. The publishing workflow requires unit tests, Docker checks and an image scan before registry login. WebTest is only needed for tests.

## Test inventory

### Request handling / API contract
- `tests/test_request_logging.py` - request logging, redaction, and error-response contract (no secret echo).
- `tests/test_safe_diagnostics.py` - sensitive browser diagnostics and session identifiers in logs.
- `tests/test_url_validation.py` - request/proxy URL validation (scheme/host/port/control-char handling) and controller pre-allocation checks.
- `tests/test_http_probe.py` - opt-in no-browser HTTP probe behavior.
- `tests/test_origin_and_post_helpers.py` - origin helpers and POST-related helpers.

### Challenge solving / Turnstile
- `tests/test_turnstile_widget_finder.py` - Turnstile widget/iframe discovery.
- `tests/test_turnstile_token_loop.py` - event-driven token wait behavior.
- `tests/test_turnstile_form_submit.py` - token injection and owner-form submit fallback (no blind unrelated-form submit).
- `tests/test_turnstile_cache.py` - Turnstile token cache TTL/key behavior.
- `tests/test_clearance_helper.py` - clearance/helper logic.

### Sessions / concurrency / lifecycle
- `tests/test_session_lock.py` - per-session serialization, lock reuse and reclamation, destroy waits and cleanup logging.
- `tests/test_session_liveness.py` - dead/over-memory session detection and bounded probe behavior.
- `tests/test_session_lifetime.py` - session TTL/lifetime handling.
- `tests/test_resolve_challenge.py` - solve budget, semaphore cleanup, session wait/retry, and timeout behavior.
- `tests/test_origin_lock.py` - per-origin solve serialization.

### Cache / stats / config / utilities
- `tests/test_cookie_cache.py` - `cf_clearance` cache isolation, TTL, and cleanup.
- `tests/test_failure_reason.py` - failure reason classification.
- `tests/test_utils_config.py` - config parsing/defaults.
- `tests/test_log_redact.py` - log and URL/secret redaction.

### Benchmarks / harnesses
- `tests/test_stack_bench.py` - stack benchmark harness behavior (offline).
- `tests/docker_pages.py` - Docker smoke page fixture used by container smoke checks.
- `bench/bench.ps1` - FlareSolverr-compatible live benchmark harness.
- `bench/stack_bench.py` - alternate-stack benchmark harness.

## Docker smoke

Run `docker build -t bypassarr:candidate .` and `python tests/smoke.py bypassarr:candidate` from the repository root. The runner starts and removes isolated Linux containers and needs Docker with cgroup v2. The tests deliberately stop a test browser and send SIGTERM to the disposable container. Never run these individual fixtures against a deployed server.

The runner checks the non-root runtime, cache isolation, log redaction, the API body limit, session cookies, recovery after a timeout or browser crash, graceful shutdown, restart and idle expiry. The form fixture compares decoded POST fields in order, including duplicate keys, Unicode, empty values and a field named `submit`.

The same fixture verifies HTTP 404 followed by a successful navigation and a fragment change in one session. The guard test checks startup cancellation, profile removal, and redirect and subresource filtering with Chrome.

### Idle session cleanup

Start a disposable Linux container with `--network none -e SESSION_IDLE_TTL_SECONDS=2`. Once healthy, run `docker exec -i CONTAINER_ID python - < tests/docker_idle.py` from a POSIX shell. In PowerShell use `Get-Content -Raw tests/docker_idle.py | docker exec -i CONTAINER_ID python -`. Keep other clients disconnected. The test creates a session, waits six seconds without making requests, and checks that the browser processes have exited before querying the session list. A passing result confirms cleanup runs without incoming traffic.

### JavaScript rendering

`tests/docker_javascript.py` serves local pages that change the DOM when ready, update it after 250 ms, or redirect after 250 ms. The latter two requests ask for a one-second wait. Each check verifies generated text, HTTP status and final URL. Run it with `docker compose exec -T bypassarr python - < tests/docker_javascript.py` from a POSIX shell in the disposable smoke setup. Private URLs must be enabled for the loopback fixture.

For a comparison with a retained session, pass `--reuse` after `python -`. The test creates a session before timing the first page and destroys it after the last page. Run the script three times in each mode for the median.

The dashboard distinguishes browser request deadlines (`timeout`), a challenge still present at the internal deadline (`js_timeout`), and local policy rejections (`invalid_url`, `invalid_proxy`). A timeout alone cannot identify its underlying cause.

### Browser lifecycle diagnostics

GET and POST admission reserve four seconds of the remaining budget. A very short timeout can return `busy` at `origin_queue` even without contention. The Docker timeout test uses 5,500 ms with a 10-second page wait to exercise cancellation after admission.

Look for `Browser lifecycle` in server logs. Failures and cleanup warnings use WARNING. Successful requests use DEBUG. The summary has no URL, session identifier, browser content, cookies or free-form exception text. It stays out of the API payload and the public dashboard.

- `result` identifies the outcome. `last_stage` records where processing ended, even when cleanup runs afterward.
- `budget_ms` records the original request budget before queueing. `total_ms` includes teardown. The deadline cancels work, and cleanup can extend the observed duration past that deadline.
- `stages_ms` accumulates monotonic time per stage, including repeated visits. Stage values round independently. Skipped stages have no entry.
- `origin_queue` and `capacity_queue` cover admission. `session_lookup` includes session health checks. `browser_start` covers launches. `session_lock` covers the final lock acquisition.
- `navigation` covers the browser navigation call. `document_ready` covers waiting for the document event. `page_processing` groups application-level page handling. `requested_wait` is the caller's optional delay.
- `response` and `screenshot` cover output collection. `cleanup` measures teardown separately. Check `cleanup_failed` even when the request succeeded.

For `sessions.destroy`, `maxTimeout` bounds the wait for an in-use session. A timeout leaves the session intact and the server does not queue a later deletion. Once removal begins, cleanup runs to completion. The warning for a busy session shows `last_stage=session_destroy`.

An isolated test requested a 10-second delay with a 5,500 ms budget. The warning recorded `result=timeout last_stage=requested_wait`, 760 ms of startup, 7 ms of navigation, 14 ms to document readiness, 4,683 ms of requested wait and 55 ms of cleanup. The next 17 API calls succeeded. Older benchmark records lack stage timings, so they cannot establish the distribution of elapsed time retroactively.

### Browser ownership comparison

| Project | Browser lifetime | Release and cleanup |
| --- | --- | --- |
| Bypassarr | A dedicated asyncio loop runs browser work. Anonymous requests launch a browser. Named sessions retain a browser and tab under a per-session lock. | One-off requests release capacity before cleanup. Session removal closes the retained browser. Failed startup also attempts cleanup. |
| [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr/blob/master/src/flaresolverr_service.py) | Uses a Selenium driver per anonymous request or a retained [session driver](https://github.com/FlareSolverr/FlareSolverr/blob/master/src/sessions.py). | The request finalizer quits anonymous drivers. Destroying a session quits its driver. |
| [Byparr](https://github.com/ThePhaseless/Byparr/blob/main/src/endpoints.py) | A FastAPI dependency supplies the page and context. | The [browser dependency](https://github.com/ThePhaseless/Byparr/blob/main/src/utils.py) creates a context and page inside an async context manager that unwinds after use. |

The comparison describes upstream source branches. Locally installed image versions can differ.

## Live Prowlarr integration

Run `pwsh tests/run-prowlarr.ps1 -Image bypassarr-release:local` with Docker Desktop running and both the solver and `lscr.io/linuxserver/prowlarr:version-3.1.0.5799` available locally. The script starts disposable containers without published ports or host volumes. Prowlarr contacts the live Servarr ping URL during proxy registration. The indexer is a local Newznab test fixture. Only this temporary solver enables private URLs for the fixture.

The test registers a tagged FlareSolverr proxy, adds the indexer, checks the browser visit and cookie retry, and verifies a synthetic result through Prowlarr's search API. It uses a fresh temporary API key. It does not load production configuration, contact a real indexer or download any result.
