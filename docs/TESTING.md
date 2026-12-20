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

The image publishing workflow requires the full suite to pass before registry login. The separate Docker smoke workflow runs a smaller set of checks inside the image. WebTest is a test dependency, not a runtime requirement.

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

The Docker smoke workflow builds the image, confirms the API responds as a non-root runtime, runs selected offline checks inside the container, and verifies the fixture page flow.
