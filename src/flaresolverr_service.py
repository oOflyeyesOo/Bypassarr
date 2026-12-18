import asyncio
import copy
import json
import logging
import os
import platform
import random
import shutil
import subprocess
import threading
import time
from datetime import timedelta
from html import escape
from urllib.parse import unquote, quote, urlparse

import nodriver.cdp.input_ as cdp_input
import nodriver.cdp.network as cdp_network
import nodriver.cdp.page as cdp_page
import nodriver.cdp.storage as cdp_storage
from nodriver.cdp.network import CookieParam

import log_redact
import utils
from captcha_solvers import get_solver
from dtos import (STATUS_ERROR, STATUS_OK, ChallengeResolutionResultT,
                  ChallengeResolutionT, HealthResponse, IndexResponse,
                  V1RequestBase, V1ResponseBase)
from sessions import SessionsStorage

ACCESS_DENIED_TITLES = [
    # Cloudflare
    'Access denied',
    # Cloudflare http://bitturk.net/ Firefox
    'Attention Required! | Cloudflare'
]
ACCESS_DENIED_SELECTORS = [
    # Cloudflare
    'div.cf-error-title span.cf-code-label span',
    # Cloudflare http://bitturk.net/ Firefox
    '#cf-error-details div.cf-error-overview h1'
]
CHALLENGE_TITLES = [
    # Cloudflare
    'Just a moment...',
    # DDoS-GUARD
    'DDoS-Guard'
]
CHALLENGE_SELECTORS = [
    # Cloudflare
    '#cf-challenge-running', '.ray_id', '.attack-box', '#cf-please-wait',
    '#challenge-spinner', '#trk_jschal_js', '#turnstile-wrapper', '.lds-ring',
    # Newer Cloudflare
    '#challenge-stage', '#challenge-body-text', 'div.cf-browser-verification',
    # Turnstile iframe
    'iframe[src*="challenges.cloudflare.com"]',
    # Custom CloudFlare for EbookParadijs, Film-Paleis, MuziekFabriek and Puur-Hollands
    'td.info #js_info',
    # Fairlane / pararius.com
    'div.vc div.text-box h2'
]

TURNSTILE_SELECTORS = [
    "input[name='cf-turnstile-response']",
    'iframe[src*="challenges.cloudflare.com"]',
    '#turnstile-wrapper',
    '.cf-turnstile',
]

SHORT_TIMEOUT = 1
SESSIONS_STORAGE = SessionsStorage()
SOLVE_WAIT = int(os.environ.get('SOLVE_WAIT', '0'))
# Exit the solve loop this many seconds before the hard maxTimeout, so we can
# raise a *classified* failure reason instead of an opaque "Timeout after Ns".
CHALLENGE_SOLVE_MARGIN = 3

# Challenge types (for logging + failure classification, not for the break logic).
CHALLENGE_TYPE_JS = 'js'
CHALLENGE_TYPE_TURNSTILE = 'turnstile'
CHALLENGE_TYPE_DDOS_GUARD = 'ddos_guard'

# Cookie cache.
#
# Shared, best-effort speed-up for the cookie-only GET that Prowlarr-style
# callers issue.  Hard rules, enforced by _cache_read_allowed /
# _cache_write_allowed and covered by tests/test_cookie_cache.py:
#   * an entry may only ever be served for an explicit, literal-boolean
#     returnOnlyCookies GET that carries no identity of its own;
#   * a full GET and every POST are always executed for real - the cache
#     never replaces their payload and never suppresses them;
#   * entries are keyed by exact origin (scheme://host:port), URLs with
#     userinfo are never cached at all, and only cf_clearance cookies
#     that belong to that host are stored, so nothing crosses an origin
#     and no private session cookie is ever shared;
#   * a request with a session, proxy, cookies, headers or userAgent
#     neither reads nor writes the cache, so one caller's identity is never
#     reused for another and personalized requests never populate it.
cookie_cache = {}  # { origin: { cookies, timestamp, user_agent, host } }
CACHE_TTL = int(os.environ.get('COOKIE_CACHE_TTL', '1800'))  # 30 min default
# Guards the cookie cache AND every _metrics counter, so get_stats()
# can snapshot cache_size and the counters as one consistent view.
_cache_lock = threading.Lock()

# Turnstile token cache.
#
# Best-effort speed-up for repeat Turnstile solves of the same widget.
# Tokens are short-lived (~5 min) and single-use wherever the site verifies
# them, so a cached token only helps callers that have not consumed it yet
# (repeat probes, demo/test keys). Keyed by sitekey and exact origin; TTL via
# TURNSTILE_CACHE_TTL (default 240 s).
TURNSTILE_CACHE_TTL = int(os.environ.get('TURNSTILE_CACHE_TTL', '240'))
_turnstile_tokens = {}  # { (sitekey, origin): (token, expires_at) }


def _origin_of(url: str) -> str:
    try:
        p = urlparse(url or '')
        return f'{p.scheme}://{p.netloc}' if p.scheme and p.netloc else (url or '')
    except Exception:
        return url or ''


def _turnstile_cache_get(sitekey: str, url: str):
    if not sitekey:
        return None
    key = (sitekey, _origin_of(url))
    with _cache_lock:
        entry = _turnstile_tokens.get(key)
        if entry is None:
            return None
        token, expires_at = entry
        if time.time() >= expires_at:
            _turnstile_tokens.pop(key, None)
            return None
        return token


def _turnstile_cache_put(sitekey: str, url: str, token: str):
    if not sitekey or not token:
        return
    key = (sitekey, _origin_of(url))
    with _cache_lock:
        _turnstile_tokens[key] = (token, time.time() + TURNSTILE_CACHE_TTL)

# Concurrency cap: how many real browser solves may run at once. Excess requests
# wait (up to their own maxTimeout) for a free slot instead of all launching Chrome
# and starving each other into timeouts. A solve uses ~3 cores + ~0.5 GB, so the
# default is ~1 per 3 cores (min 1). Override with MAX_CONCURRENT_SOLVES; 0 disables
# the cap (legacy unbounded behaviour). Cache hits never consume a slot.
_cpu = os.cpu_count() or 3
MAX_CONCURRENT_SOLVES = int(os.environ.get('MAX_CONCURRENT_SOLVES', str(max(1, _cpu // 3))))
_solve_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_SOLVES) if MAX_CONCURRENT_SOLVES > 0 else None

# Lightweight in-memory metrics for the /stats dashboard (reset on restart).
_MAX_RECENT_FAILURES = 25
_metrics = {
    'started_at': time.time(),
    'requests': 0,
    'cache_hits': 0,
    'solved': 0,
    'no_challenge': 0,
    'failed': 0,
    'failure_reasons': {},   # reason tag -> count
    'recent_failures': [],   # newest first: {time, url, reason, message}
    'active_solves': 0,      # browser solves running right now
    'peak_concurrent': 0,    # high-water mark of concurrent solves
}

# Human-readable labels for the failure reason tags emitted by the solve loop.
FAILURE_REASON_LABELS = {
    'ip_banned': 'IP banned / blocked by Cloudflare',
    'captcha_required': 'Interactive Turnstile, no solver configured',
    'turnstile_unsolved': 'Turnstile not solved in time',
    'ddos_guard': 'DDoS-Guard not cleared',
    'js_timeout': 'JS challenge did not clear (IP/fingerprint?)',
    'busy': 'Solver at capacity (no free slot)',
    'timeout': 'Timed out',
    'error': 'Error',
}


def _extract_failure_reason(message: str) -> str:
    """Pull the [tag] a failed solve embeds in its message; fall back by keyword."""
    import re
    m = re.search(r'\[(\w+)\]', message or '')
    if m and m.group(1) in FAILURE_REASON_LABELS:
        return m.group(1)
    low = (message or '').lower()
    if 'timeout' in low:
        return 'timeout'
    if 'banned' in low or 'blocked' in low:
        return 'ip_banned'
    return 'error'


def record_outcome(res, url: str = None) -> None:
    """Classify a /v1 response for the stats dashboard. Never raises."""
    try:
        # Same lock as the cookie cache: one lock guards every _metrics
        # counter so get_stats() can never snapshot half-updated values.
        with _cache_lock:
            _metrics['requests'] += 1
            status = getattr(res, 'status', None)
            message = (getattr(res, 'message', '') or '')
            low = message.lower()
            if status != STATUS_OK:
                _metrics['failed'] += 1
                reason = _extract_failure_reason(message)
                _metrics['failure_reasons'][reason] = _metrics['failure_reasons'].get(reason, 0) + 1
                # /stats has no authentication, so a stored entry must never
                # carry query strings, tokens or other secrets from the target.
                _metrics['recent_failures'].insert(0, {
                    'time': int(time.time()),
                    'url': log_redact.redact_url(url or ''),
                    'reason': reason,
                    'message': log_redact.redact_text(message)[:200],
                })
                del _metrics['recent_failures'][_MAX_RECENT_FAILURES:]
            elif '(cached)' in low:
                _metrics['cache_hits'] += 1
            elif 'solved' in low:
                _metrics['solved'] += 1
            else:
                _metrics['no_challenge'] += 1
    except Exception:
        pass


def get_stats() -> dict:
    """Snapshot of metrics + versions for the dashboard."""
    # Version probes may shell out; never hold the lock while they run.
    versions = {
        'flaresolverr_version': utils.get_flaresolverr_version(),
        'chrome_version': utils.get_chrome_version(),
        'nodriver_version': utils.get_nodriver_version(),
    }
    # Same lock as the cookie cache: cache_size and every counter come
    # from one consistent snapshot, never half-updated.
    with _cache_lock:
        snapshot = {
            'uptime_seconds': int(time.time() - _metrics['started_at']),
            'cache_size': len(cookie_cache),
            'cache_ttl_seconds': CACHE_TTL,
            'max_concurrent': MAX_CONCURRENT_SOLVES,
            'active_solves': _metrics['active_solves'],
            'peak_concurrent': _metrics['peak_concurrent'],
            'requests': _metrics['requests'],
            'cache_hits': _metrics['cache_hits'],
            'solved': _metrics['solved'],
            'no_challenge': _metrics['no_challenge'],
            'failed': _metrics['failed'],
            'failure_reasons': dict(_metrics['failure_reasons']),
            'recent_failures': list(_metrics['recent_failures'][:15]),
        }
    versions.update(snapshot)
    return versions

_captcha_solver = None


def _get_captcha_solver():
    global _captcha_solver
    if _captcha_solver is None:
        _captcha_solver = get_solver()
    return _captcha_solver


def _origin_and_host(url):
    """Exact origin (scheme://host:port) and host of a target URL.

    Returns (None, None) for an unusable URL; nothing is cached or served
    under an unusable key.  Including scheme and port is what stops an
    entry for one origin being handed out for another.

    A URL carrying userinfo (user:pass@host) is unusable too: credentials
    in the target mean the solve may mint cookies bound to a signed-in
    identity, and those must never enter the shared cache.
    """
    if not isinstance(url, str) or not url:
        return None, None
    try:
        parts = urlparse(url)
        scheme = (parts.scheme or '').lower()
        host = (parts.hostname or '').lower()
        if not scheme or not host:
            return None, None
        if (parts.username is not None or parts.password is not None
                or '@' in (parts.netloc or '')):
            # Credentials in the target URL: never a shared cache key.
            return None, None
        try:
            port = parts.port
        except ValueError:
            return None, None
    except Exception:
        return None, None
    if port is None:
        if scheme == 'https':
            port = 443
        elif scheme == 'http':
            port = 80
    origin = '%s://%s%s' % (scheme, host, '' if port is None else ':%d' % port)
    return origin, host


def _cookies_for_host(cookies, host):
    """Keep only cookies that are safe to share for the given host.

    Two filters, both required for a *shared* cache:

      * the cookie's domain must match the host, so nothing crosses an
        origin;
      * only Cloudflare's ``cf_clearance`` is kept.  An anonymous GET can
        still carry URL credentials or a signed link and come back with
        private session cookies; those identify one caller and must
        never be served to another.
    """
    if not isinstance(cookies, list) or not host:
        return []
    host = host.lower()
    out = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get('name') or '').lower() != 'cf_clearance':
            continue
        domain = str(cookie.get('domain') or '').lower().lstrip('.')
        if not domain:
            continue
        if host == domain or host.endswith('.' + domain):
            out.append(cookie)
    return out


def _is_anonymous_request(req: V1RequestBase) -> bool:
    """True when the caller supplied no identity of its own.

    Session, proxy, cookies, headers and userAgent all make the outcome
    caller-specific (Cloudflare clearance is bound to the IP a proxy used),
    so such requests must neither read nor write the shared cache.
    """
    return (not req.session and not req.proxy and not req.cookies
            and not req.headers and not req.userAgent)


def _cache_read_allowed(req: V1RequestBase) -> bool:
    """Whether a cached entry may stand in for the work of this request.

    Only an explicit, identity-free cookie-only GET.  A full GET must
    always return the page, and a screenshot cannot come from the cache.

    ``returnOnlyCookies`` must be the literal boolean ``true``: a truthy
    string such as ``"true"`` or ``1`` from a sloppy client is not an
    explicit cookie-only request and must run for real.
    """
    return (req.returnOnlyCookies is True and not req.returnScreenshot
            and _is_anonymous_request(req))


def _cache_write_allowed(req: V1RequestBase) -> bool:
    """Whether this request's result may populate the cache.

    Only anonymous GETs: personalized requests and POSTs (whose response
    is usually the result of a login or other state change) never
    populate it.
    """
    return _is_anonymous_request(req)


def _get_cached_cookies(url):
    origin, host = _origin_and_host(url)
    if origin is None:
        return None
    with _cache_lock:
        entry = cookie_cache.get(origin)
        if entry and time.time() - entry['timestamp'] < CACHE_TTL:
            # Deep copy out: callers must not be able to mutate the shared
            # entry, including any nested structure inside a cookie.
            return {
                'cookies': copy.deepcopy(entry.get('cookies') or []),
                'user_agent': entry.get('user_agent'),
                'timestamp': entry.get('timestamp'),
                'host': entry.get('host') or host,
            }
    return None


def _cache_cookies(url, cookies, user_agent):
    origin, host = _origin_and_host(url)
    if origin is None:
        return
    scoped = _cookies_for_host(cookies, host)
    if not scoped:
        # Nothing this host may read: caching an empty entry would let it
        # short-circuit a real solve and report 'cached' for no gain.
        return
    with _cache_lock:
        cookie_cache[origin] = {
            # Deep copy: the browser jar and the caller's request must
            # not be able to mutate a stored entry after the fact.
            'cookies': copy.deepcopy(scoped),
            'user_agent': user_agent,
            'timestamp': time.time(),
            'host': host,
        }


def test_browser_installation():
    logging.info("Testing web browser installation...")
    logging.info("Platform: " + platform.platform())

    chrome_exe_path = utils.get_chrome_exe_path()
    if chrome_exe_path is None:
        logging.warning("Chrome / Chromium path not detected, nodriver will attempt auto-detection.")
    else:
        logging.info("Chrome / Chromium path: " + chrome_exe_path)

    logging.info("Launching web browser...")
    user_agent = utils.get_user_agent()
    logging.info("Bypassarr User-Agent: " + user_agent)
    logging.info("Test successful!")


def index_endpoint() -> IndexResponse:
    res = IndexResponse({})
    res.msg = "Bypassarr is ready!"
    res.version = utils.get_flaresolverr_version()
    res.userAgent = utils.get_user_agent()
    return res


def health_endpoint() -> HealthResponse:
    res = HealthResponse({})
    res.status = STATUS_OK
    return res


def controller_v1_endpoint(req: V1RequestBase) -> V1ResponseBase:
    start_ts = int(time.time() * 1000)
    logging.info("Incoming request => POST /v1 body: %s",
                 log_redact.sanitize_request(utils.object_to_dict(req)))
    res: V1ResponseBase
    try:
        res = _controller_v1_handler(req)
    except Exception as e:
        res = V1ResponseBase({})
        res.__error_500__ = True
        res.status = STATUS_ERROR
        res.message = "Error: " + str(e)
        logging.error("%s", log_redact.redact_text(res.message))

    res.startTimestamp = start_ts
    res.endTimestamp = int(time.time() * 1000)
    res.version = utils.get_flaresolverr_version()
    logging.debug("Response => POST /v1 body: %s",
                  log_redact.sanitize_response(utils.object_to_dict(res)))
    logging.info(f"Response in {(res.endTimestamp - res.startTimestamp) / 1000} s")
    return res


def _controller_v1_handler(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.cmd is None:
        raise Exception("Request parameter 'cmd' is mandatory.")
    if req.headers is not None:
        logging.warning("Request parameter 'headers' was removed in FlareSolverr v2.")
    if req.userAgent is not None:
        logging.warning("Request parameter 'userAgent' was removed in FlareSolverr v2.")

    # set default values
    if req.maxTimeout is None or int(req.maxTimeout) < 1:
        req.maxTimeout = 60000

    # execute the command
    res: V1ResponseBase
    if req.cmd == 'sessions.create':
        res = _cmd_sessions_create(req)
    elif req.cmd == 'sessions.list':
        res = _cmd_sessions_list(req)
    elif req.cmd == 'sessions.destroy':
        res = _cmd_sessions_destroy(req)
    elif req.cmd == 'request.get':
        res = _cmd_request_get(req)
    elif req.cmd == 'request.post':
        res = _cmd_request_post(req)
    else:
        raise Exception(f"Request parameter 'cmd' = '{req.cmd}' is invalid.")

    return res


# No-browser probe (opt-in via HTTP_PROBE_FIRST).
#
# A plain HTTP GET costs a fraction of a Chrome launch.  When it already
# returns the final page and nothing looks like a Cloudflare challenge, the
# browser would only re-fetch the same HTML.  Anything doubtful - a challenge
# marker, an error status, a request carrying identity or asking for a
# screenshot/session/wait - falls through to the real browser.
HTTP_PROBE_FIRST = os.environ.get('HTTP_PROBE_FIRST', 'false').lower() == 'true'
HTTP_PROBE_TIMEOUT = int(os.environ.get('HTTP_PROBE_TIMEOUT', '10'))

_PROBE_CHALLENGE_MARKERS = (
    'just a moment',
    'challenge-platform',
    'cf-challenge',
    '_cf_chl_opt',
    'checking your browser',
    'attention required',
    'cf-error-details',
)


def _probe_allowed(req: V1RequestBase) -> bool:
    return not (req.session or req.proxy or req.cookies or req.headers
                or req.userAgent or req.returnOnlyCookies or req.returnScreenshot
                or req.waitInSeconds or req.tabs_till_verify is not None)


def _looks_like_challenge(status: int, body: str, headers: dict) -> bool:
    if 'challenge' in str(headers.get('cf-mitigated', '')).lower():
        return True
    lower = (body or '')[:200000].lower()
    if any(marker in lower for marker in _PROBE_CHALLENGE_MARKERS):
        return True
    if 'cloudflare' in str(headers.get('server', '')).lower() and status in (403, 429, 503):
        return True
    return status >= 400


def _probe_without_browser(req: V1RequestBase):
    """Return a full V1 response if a plain HTTP GET already has the page, else None."""
    try:
        import http.cookies
        import urllib.request

        parsed = urlparse(req.url)
        if parsed.scheme not in ('http', 'https'):
            return None
        probe_headers = {
            'User-Agent': utils.get_user_agent(),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': os.environ.get('LANG', 'en-US,en;q=0.9').split('.')[0].replace('_', '-'),
        }
        timeout = min(HTTP_PROBE_TIMEOUT, max(1.0, int(req.maxTimeout or 60000) / 1000))
        with urllib.request.urlopen(
                urllib.request.Request(req.url, headers=probe_headers), timeout=timeout) as resp:
            status = resp.status
            charset = resp.headers.get_content_charset() or 'utf-8'
            body = resp.read().decode(charset, 'replace')
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            final_url = resp.geturl()
            raw_set_cookies = resp.headers.get_all('Set-Cookie') or []
        if not body or _looks_like_challenge(status, body, resp_headers):
            return None

        cookies = []
        for raw_cookie in raw_set_cookies:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                continue
            for name, morsel in jar.items():
                cookies.append({
                    'name': name,
                    'value': morsel.value,
                    'domain': morsel['domain'] or parsed.hostname or '',
                    'path': morsel['path'] or '/',
                    'expires': -1,
                    'httpOnly': False,
                    'secure': bool(morsel['secure']),
                    'sameSite': 'None',
                })

        logging.debug('HTTP probe answered without a browser')
        result = ChallengeResolutionResultT({})
        result.url = final_url
        result.status = status
        result.headers = [f'{k}: {v}' for k, v in resp_headers.items()]
        result.response = body
        result.cookies = cookies
        result.userAgent = probe_headers['User-Agent']
        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = 'Challenge not detected! (no browser needed)'
        res.solution = result
        return res
    except Exception as e:
        logging.debug('HTTP probe fell through to the browser: %s', type(e).__name__)
        return None


def _cmd_request_get(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.url is None:
        raise Exception("Request parameter 'url' is mandatory in 'request.get' command.")
    if req.postData is not None:
        raise Exception("Cannot use 'postBody' when sending a GET request.")
    if req.returnRawHtml is not None:
        logging.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.download is not None:
        logging.warning("Request parameter 'download' was removed in FlareSolverr v2.")

    # Cookie cache: only an explicit, identity-free cookie-only GET may be
    # served from it.  A full GET always runs for real - cached cookies must
    # never stand in for the page the caller asked for.
    if _cache_read_allowed(req):
        cached = _get_cached_cookies(req.url)
        if cached:
            logging.info("Returning cached cookies for %s",
                         _origin_and_host(req.url)[0] or '')
            res = V1ResponseBase({})
            res.status = STATUS_OK
            res.message = "Challenge not detected! (cached)"
            challenge_res = ChallengeResolutionResultT({})
            challenge_res.url = req.url
            challenge_res.status = 200
            challenge_res.cookies = cached['cookies']
            challenge_res.userAgent = cached['user_agent']
            res.solution = challenge_res
            return res

    # Cheap no-browser probe (opt-in): if a plain HTTP GET already returns the
    # final page with no Cloudflare challenge, skip the browser entirely.
    if HTTP_PROBE_FIRST and _probe_allowed(req):
        probed = _probe_without_browser(req)
        if probed is not None:
            return probed

    challenge_res = _resolve_challenge(req, 'GET')
    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result

    # Populate the cache from anonymous, successful GETs only.
    if (challenge_res.status == STATUS_OK and challenge_res.result
            and _cache_write_allowed(req)):
        _cache_cookies(req.url, challenge_res.result.cookies, challenge_res.result.userAgent)

    return res


def _cmd_request_post(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.postData is None:
        raise Exception("Request parameter 'postData' is mandatory in 'request.post' command.")
    if req.returnRawHtml is not None:
        logging.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.download is not None:
        logging.warning("Request parameter 'download' was removed in FlareSolverr v2.")

    # The cookie cache is GET-only.  A POST is state-changing and its
    # response usually carries the caller's own session, so it is never
    # served from the cache and never populates it.
    challenge_res = _resolve_challenge(req, 'POST')
    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result

    return res


def _cmd_sessions_create(req: V1RequestBase) -> V1ResponseBase:
    logging.debug("Creating new session...")

    session, fresh = SESSIONS_STORAGE.create(session_id=req.session, proxy=req.proxy)
    session_id = session.session_id

    if not fresh:
        return V1ResponseBase({
            "status": STATUS_OK,
            "message": "Session already exists.",
            "session": session_id
        })

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "Session created successfully.",
        "session": session_id
    })


def _cmd_sessions_list(req: V1RequestBase) -> V1ResponseBase:
    session_ids = SESSIONS_STORAGE.session_ids()

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "",
        "sessions": session_ids
    })


def _cmd_sessions_destroy(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    existed = SESSIONS_STORAGE.destroy(session_id)

    if not existed:
        raise Exception("The session doesn't exist.")

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "The session has been removed."
    })


def _resolve_challenge(req: V1RequestBase, method: str) -> ChallengeResolutionT:
    timeout = int(req.maxTimeout) / 1000

    # Concurrency cap: wait up to the request's own budget for a free solve slot.
    # This keeps a burst from launching N Chromes at once and starving them all
    # into timeouts; excess requests queue, and only give up if no slot frees in time.
    if _solve_semaphore is not None:
        if not _solve_semaphore.acquire(timeout=max(1.0, timeout)):
            raise Exception(
                '[busy] Solver at capacity (MAX_CONCURRENT_SOLVES=%d); no free slot '
                'within the request budget. Raise the cap or add CPU if this recurs.'
                % MAX_CONCURRENT_SOLVES)
    with _cache_lock:
        _metrics['active_solves'] += 1
        if _metrics['active_solves'] > _metrics['peak_concurrent']:
            _metrics['peak_concurrent'] = _metrics['active_solves']

    browser, tab = None, None
    try:
        if req.session:
            session_id = req.session
            ttl = timedelta(minutes=req.session_ttl_minutes) if req.session_ttl_minutes else None
            session, fresh = SESSIONS_STORAGE.get(session_id, ttl)

            if fresh:
                logging.debug(f"new session created to perform the request (session_id={session_id})")
            else:
                logging.debug(f"existing session is used to perform the request (session_id={session_id}, "
                              f"lifetime={str(session.lifetime())}, ttl={str(ttl)})")

            browser = session.browser
            tab = session.tab
        else:
            browser, tab = utils.run_async(utils.get_browser(req.proxy))
            logging.debug('New browser instance created to perform the request')
        return utils.run_async(_evil_logic_async(req, browser, tab, method), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        raise Exception(f'Error solving the challenge. Timeout after {timeout} seconds.')
    except Exception as e:
        raise Exception('Error solving the challenge. ' + str(e).replace('\n', '\\n'))
    finally:
        if not req.session and browser is not None:
            utils.run_async(utils.close_browser(browser))
            logging.debug('A used browser instance has been destroyed')
        with _cache_lock:
            _metrics['active_solves'] -= 1
        if _solve_semaphore is not None:
            _solve_semaphore.release()


async def _click_turnstile_checkbox_async(tab) -> bool:
    """Click the Turnstile checkbox by the iframe's on-screen position.

    The keyboard fallback below only works when focus happens to land inside
    the cross-origin widget; a mouse click at the checkbox is far more reliable.
    """
    try:
        rect = None
        # The widget iframe loads asynchronously; poll briefly instead of
        # assuming it exists the moment the response input appears.
        deadline = time.time() + 2
        while time.time() < deadline and not rect:
            raw = await tab.evaluate("""(() => {
                const f = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
                if (!f) return null;
                f.scrollIntoView({block: 'center'});
                const r = f.getBoundingClientRect();
                if (!r.width || !r.height) return null;
                return JSON.stringify({x: r.x, y: r.y, w: r.width, h: r.height,
                        sx: window.screenX, sy: window.screenY,
                        dx: window.outerWidth - window.innerWidth,
                        dy: window.outerHeight - window.innerHeight});
            })()""")
            rect = json.loads(raw) if raw else None
            if not rect:
                await asyncio.sleep(0.5)
        if not rect:
            return False
        # The checkbox sits at the left edge, vertically centered.
        x = float(rect['x']) + 30 + random.uniform(-2, 2)
        y = float(rect['y']) + float(rect['h']) / 2 + random.uniform(-1, 1)
        # Prefer a real OS-level click: CDP-dispatched clicks carry
        # iframe-relative screenX/screenY, which Turnstile treats as a bot
        # signal. xdotool sends real X11 events with true screen coordinates.
        if os.environ.get('DISPLAY') and shutil.which('xdotool'):
            try:
                sx = int(float(rect['sx']) + float(rect['dx']) + x)
                sy = int(float(rect['sy']) + float(rect['dy']) + y)
                subprocess.run(['xdotool', 'mousemove', str(sx), str(sy)],
                               timeout=3, capture_output=True, check=False)
                subprocess.run(['xdotool', 'click', '1'],
                               timeout=3, capture_output=True, check=False)
                return True
            except Exception:
                pass
        await tab.send(cdp_input.dispatch_mouse_event(type_='mouseMoved', x=x, y=y))
        await tab.send(cdp_input.dispatch_mouse_event(
            type_='mousePressed', x=x, y=y, button=cdp_input.MouseButton.LEFT, click_count=1))
        await tab.send(cdp_input.dispatch_mouse_event(
            type_='mouseReleased', x=x, y=y, button=cdp_input.MouseButton.LEFT, click_count=1))
        return True
    except Exception:
        return False


async def click_verify_async(tab, num_tabs: int = 1):
    clicked = await _click_turnstile_checkbox_async(tab)
    if clicked:
        logging.debug("Cloudflare Turnstile checkbox clicked by mouse position.")
    else:
        try:
            logging.debug("Try to find the Cloudflare verify checkbox...")
            await asyncio.sleep(5)
            for _ in range(num_tabs):
                await tab.send(cdp_input.dispatch_key_event(
                    type_="keyDown", key="Tab", code="Tab",
                    windows_virtual_key_code=9, native_virtual_key_code=9
                ))
                await tab.send(cdp_input.dispatch_key_event(
                    type_="keyUp", key="Tab", code="Tab",
                    windows_virtual_key_code=9, native_virtual_key_code=9
                ))
                await asyncio.sleep(0.1)
            await asyncio.sleep(1)
            await tab.send(cdp_input.dispatch_key_event(
                type_="keyDown", key=" ", code="Space",
                windows_virtual_key_code=32, native_virtual_key_code=32
            ))
            await tab.send(cdp_input.dispatch_key_event(
                type_="keyUp", key=" ", code="Space",
                windows_virtual_key_code=32, native_virtual_key_code=32
            ))
            logging.debug(f"Cloudflare verify checkbox clicked after {num_tabs} tabs!")
        except Exception:
            logging.debug("Cloudflare verify checkbox not found on the page.")

    # Try to find and click the "Verify you are human" button
    try:
        logging.debug("Try to find the Cloudflare 'Verify you are human' button...")
        button = await tab.find("Verify you are human", best_match=True)
        if button:
            await button.click()
            logging.debug("The Cloudflare 'Verify you are human' button found and clicked!")
    except Exception:
        logging.debug("The Cloudflare 'Verify you are human' button not found on the page.")

    await asyncio.sleep(2)


async def _get_turnstile_token_async(tab, tabs: int, url: str = ''):
    sitekey = await tab.evaluate(
        "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
        "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
    )
    cached = _turnstile_cache_get(sitekey, url)
    if cached:
        logging.debug("Turnstile token served from cache")
        await tab.evaluate(
            "document.querySelector(\"input[name='cf-turnstile-response']\").value = %s"
            % json.dumps(cached))
        return cached

    token_value = await tab.evaluate(
        "document.querySelector(\"input[name='cf-turnstile-response']\")?.value || ''"
    )
    current_value = token_value

    while True:
        await click_verify_async(tab, num_tabs=tabs)
        token_value = await tab.evaluate(
            "document.querySelector(\"input[name='cf-turnstile-response']\")?.value || ''"
        )
        if token_value and token_value != current_value:
            logging.debug("Turnstile token acquired (%d chars)",
                           len(token_value or ""))
            _turnstile_cache_put(sitekey, url, token_value)
            return token_value

        logging.debug("Failed to extract token, possibly click failed")

        # Reset focus
        await tab.evaluate("""
            let el = document.createElement('button');
            el.style.position='fixed';
            el.style.top='0';
            el.style.left='0';
            document.body.prepend(el);
            el.focus();
        """)
        await asyncio.sleep(1)


async def _resolve_turnstile_captcha_async(req: V1RequestBase, browser, tab):
    turnstile_token = None

    # Try API-based solver first if configured
    solver = _get_captcha_solver()
    if solver.__class__.__name__ != 'NoOpSolver':
        try:
            sitekey = await tab.evaluate(
                "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
                "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
            )
            if sitekey:
                token = _turnstile_cache_get(sitekey, req.url)
                if token:
                    logging.debug("Turnstile token served from cache")
                else:
                    logging.info("Attempting API-based Turnstile solve with sitekey: %s", sitekey)
                    token = await solver.solve_turnstile(sitekey, req.url)
                if token:
                    _turnstile_cache_put(sitekey, req.url, token)
                    # Inject the token
                    await tab.evaluate(
                        f"document.querySelector(\"input[name='cf-turnstile-response']\").value = '{token}'"
                    )
                    # Try to submit the form
                    await tab.evaluate(
                        "document.querySelector('form')?.submit()"
                    )
                    await asyncio.sleep(2)
                    return token
        except Exception as e:
            logging.debug("API-based Turnstile solve failed: %s", str(e))

    # Fall back to click-based solving
    if req.tabs_till_verify is not None:
        logging.debug('Navigating to... %s in order to pass the turnstile challenge',
                     log_redact.redact_url(req.url))
        await tab.get(req.url)

        turnstile_challenge_found = False
        # The widget script loads asynchronously; poll briefly instead of
        # checking once right after navigation.
        deadline = time.time() + 10
        while time.time() < deadline and not turnstile_challenge_found:
            for selector in TURNSTILE_SELECTORS:
                try:
                    el = await tab.query_selector(selector)
                    if el:
                        turnstile_challenge_found = True
                        logging.info("Turnstile challenge detected. Selector found: " + selector)
                        break
                except Exception:
                    continue
            if not turnstile_challenge_found:
                await asyncio.sleep(0.5)

        if turnstile_challenge_found:
            turnstile_token = await _get_turnstile_token_async(tab=tab, tabs=req.tabs_till_verify, url=req.url)
        else:
            logging.debug('Turnstile challenge not found')

    return turnstile_token


async def _classify_challenge(tab, page_title) -> str:
    """Best-effort label for the challenge currently on the page (diagnostics only,
    never used for the solved/not-solved decision)."""
    if page_title and page_title.strip().lower() == 'ddos-guard':
        return CHALLENGE_TYPE_DDOS_GUARD
    # A blocking Turnstile widget (iframe / wrapper) — not the response input,
    # which lingers after a solve.
    for selector in ('iframe[src*="challenges.cloudflare.com"]', '#turnstile-wrapper', '.cf-turnstile'):
        try:
            if await tab.query_selector(selector):
                return CHALLENGE_TYPE_TURNSTILE
        except Exception:
            continue
    return CHALLENGE_TYPE_JS


def _raise_unsolved(challenge_type: str, has_solver: bool):
    """Raise a tagged, human-readable exception describing why a solve timed out.
    The [tag] is parsed back out for the /stats failure breakdown."""
    if challenge_type == CHALLENGE_TYPE_TURNSTILE:
        if has_solver:
            raise Exception("[turnstile_unsolved] Turnstile/managed challenge was not solved "
                            "within the time budget (the configured CAPTCHA solver did not return a token).")
        raise Exception("[captcha_required] Interactive Turnstile challenge is present and no CAPTCHA "
                        "solver is configured. Set CAPTCHA_SOLVER and CAPTCHA_API_KEY to handle this tier.")
    if challenge_type == CHALLENGE_TYPE_DDOS_GUARD:
        raise Exception("[ddos_guard] DDoS-Guard challenge did not clear within the time budget.")
    raise Exception("[js_timeout] Cloudflare JS challenge did not clear within the time budget "
                    "(commonly IP reputation or a browser-fingerprint mismatch, not necessarily a bug).")


async def _evil_logic_async(req: V1RequestBase, browser, tab, method: str) -> ChallengeResolutionT:
    request_start = time.time()
    res = ChallengeResolutionT({})
    res.status = STATUS_OK
    res.message = ""

    # Optionally block resources like images/css/fonts using CDP
    disable_media = utils.get_config_disable_media()
    if req.disableMedia is not None:
        disable_media = req.disableMedia
    if disable_media:
        block_urls = [
            "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.bmp", "*.svg", "*.ico",
            "*.PNG", "*.JPG", "*.JPEG", "*.GIF", "*.WEBP", "*.BMP", "*.SVG", "*.ICO",
            "*.tiff", "*.tif", "*.jpe", "*.apng", "*.avif", "*.heic", "*.heif",
            "*.TIFF", "*.TIF", "*.JPE", "*.APNG", "*.AVIF", "*.HEIC", "*.HEIF",
            "*.css", "*.CSS",
            "*.woff", "*.woff2", "*.ttf", "*.otf", "*.eot",
            "*.WOFF", "*.WOFF2", "*.TTF", "*.OTF", "*.EOT"
        ]
        try:
            logging.debug("Network.setBlockedURLs: %s", block_urls)
            await tab.send(cdp_network.enable())
            await tab.send(cdp_network.set_blocked_ur_ls(urls=block_urls))
        except Exception:
            logging.debug("Network.setBlockedURLs failed or unsupported")

    # Navigate to the page
    logging.debug("Navigating to... %s", log_redact.redact_url(req.url))
    turnstile_token = None

    if method == "POST":
        await _post_request_async(req, tab)
    else:
        if req.tabs_till_verify is None:
            await tab.get(req.url)
        else:
            turnstile_token = await _resolve_turnstile_captcha_async(req, browser, tab)

    # Set cookies if required
    if req.cookies is not None and len(req.cookies) > 0:
        logging.debug('Setting cookies...')
        try:
            cookie_params = [
                CookieParam(
                    name=cookie['name'],
                    value=cookie['value'],
                    domain=cookie.get('domain', ''),
                    path=cookie.get('path', '/'),
                )
                for cookie in req.cookies
            ]
            await tab.send(cdp_storage.set_cookies(cookie_params))
        except Exception as e:
            logging.debug("Failed to set cookies: %s", str(e))
        # Reload the page
        if method == 'POST':
            await _post_request_async(req, tab)
        else:
            await tab.get(req.url)

    # Wait for the page
    page_source = await tab.get_content()
    if utils.get_config_log_html():
        logging.debug(f"Response HTML:\n{page_source}")
    page_title = await tab.evaluate("document.title")

    # Find access denied titles
    for title in ACCESS_DENIED_TITLES:
        if page_title and page_title.startswith(title):
            raise Exception('[ip_banned] Cloudflare has blocked this request. '
                            'Probably your IP is banned for this site, check in your web browser.')
    # Find access denied selectors
    for selector in ACCESS_DENIED_SELECTORS:
        try:
            el = await tab.query_selector(selector)
            if el:
                raise Exception('Cloudflare has blocked this request. '
                                'Probably your IP is banned for this site, check in your web browser.')
        except Exception as e:
            if 'Cloudflare has blocked' in str(e):
                raise
            continue

    # Find challenge by title
    challenge_found = False
    for title in CHALLENGE_TITLES:
        if page_title and title.lower() == page_title.lower():
            challenge_found = True
            logging.info("Challenge detected. Title found: " + page_title)
            break
    if not challenge_found:
        # Find challenge by selectors
        for selector in CHALLENGE_SELECTORS:
            try:
                el = await tab.query_selector(selector)
                if el:
                    challenge_found = True
                    logging.info("Challenge detected. Selector found: " + selector)
                    break
            except Exception:
                continue

    attempt = 0
    if challenge_found:
        solver = _get_captcha_solver()
        has_solver = solver.__class__.__name__ != 'NoOpSolver'
        challenge_type = await _classify_challenge(tab, page_title)
        logging.info("Challenge type: %s", challenge_type)
        # Exit with a classified reason a few seconds before the hard maxTimeout,
        # so failures report *why* instead of an opaque "Timeout after Ns".
        # Anchored to the request start (not the loop start) so it always lands
        # before the outer wait_for(maxTimeout), regardless of navigation time.
        deadline = request_start + (int(req.maxTimeout) / 1000) - CHALLENGE_SOLVE_MARGIN
        while True:
            attempt += 1

            # Timed out without clearing -> raise a specific, tagged reason
            if time.time() >= deadline:
                final_type = await _classify_challenge(tab, await tab.evaluate("document.title"))
                _raise_unsolved(final_type, has_solver)

            logging.debug("Waiting for challenge to be solved (attempt %d, type=%s)...", attempt, challenge_type)

            await asyncio.sleep(SHORT_TIMEOUT)

            # Check if title has changed
            current_title = await tab.evaluate("document.title")
            title_changed = True
            for title in CHALLENGE_TITLES:
                if current_title and title.lower() == current_title.lower():
                    title_changed = False
                    break

            if title_changed:
                # Check if selectors have disappeared
                selectors_gone = True
                for selector in CHALLENGE_SELECTORS:
                    try:
                        el = await tab.query_selector(selector)
                        if el:
                            selectors_gone = False
                            break
                    except Exception:
                        continue

                if selectors_gone:
                    break

            # Click verify if stuck
            await click_verify_async(tab)

            # Check for Turnstile and try API solve
            if attempt % 3 == 0 and has_solver:
                try:
                    sitekey = await tab.evaluate(
                        "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
                        "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
                    )
                    if sitekey:
                        token = _turnstile_cache_get(sitekey, req.url)
                        if token:
                            logging.debug("Turnstile token served from cache")
                        else:
                            token = await solver.solve_turnstile(sitekey, req.url)
                        if token:
                            _turnstile_cache_put(sitekey, req.url, token)
                            await tab.evaluate(
                                f"document.querySelector(\"input[name='cf-turnstile-response']\").value = '{token}'"
                            )
                            await tab.evaluate("document.querySelector('form')?.submit()")
                            await asyncio.sleep(2)
                            turnstile_token = token
                except Exception:
                    pass

        # Wait for redirect
        logging.debug("Waiting for redirect")
        await asyncio.sleep(SHORT_TIMEOUT)

        # Post-solve wait
        if SOLVE_WAIT > 0:
            logging.debug("Post-solve wait: %d seconds", SOLVE_WAIT)
            await asyncio.sleep(SOLVE_WAIT)

        logging.info("Challenge solved! (type=%s)", challenge_type)
        res.message = "Challenge solved!"
    else:
        logging.info("Challenge not detected!")
        res.message = "Challenge not detected!"

    challenge_res = ChallengeResolutionResultT({})
    challenge_res.url = await tab.evaluate("window.location.href")
    challenge_res.status = 200

    # Get cookies
    try:
        all_cookies = await browser.cookies.get_all()
        challenge_res.cookies = [
            {
                'name': c.name,
                'value': c.value,
                'domain': c.domain,
                'path': c.path,
                'expires': c.expires if c.expires else -1,
                'httpOnly': c.http_only,
                'secure': c.secure,
                'sameSite': c.same_site.value if c.same_site else 'None',
            }
            for c in all_cookies
        ]
    except Exception as e:
        logging.debug("Error getting cookies: %s", str(e))
        challenge_res.cookies = []

    challenge_res.userAgent = utils.get_user_agent()
    challenge_res.turnstile_token = turnstile_token

    if not req.returnOnlyCookies:
        challenge_res.headers = {}

        if req.waitInSeconds and req.waitInSeconds > 0:
            logging.info("Waiting " + str(req.waitInSeconds) + " seconds before returning the response...")
            await asyncio.sleep(req.waitInSeconds)

        challenge_res.response = await tab.get_content()

    if req.returnScreenshot:
        try:
            challenge_res.screenshot = await tab.send(cdp_page.capture_screenshot())
        except Exception as e:
            logging.debug("Error taking screenshot: %s", str(e))
            challenge_res.screenshot = None

    res.result = challenge_res
    return res


def _build_post_form_html(req: V1RequestBase) -> str:
    """Build the auto-submitting form page used to perform a POST.

    The target URL comes from the caller, so it is HTML-escaped before it
    is dropped into the ``action`` attribute: an unescaped quote would
    break out of the attribute and let the caller inject markup into the
    page rendered in our own browser.  Field values stay percent-encoded
    (unchanged behaviour) so ``&`` and ``"`` survive the round trip.
    """
    post_form = '<form id="hackForm" action="%s" method="POST">' % escape(req.url or '', quote=True)
    query_string = req.postData if req.postData and req.postData[0] != '?' else req.postData[1:] if req.postData else ''
    pairs = query_string.split('&')
    for pair in pairs:
        parts = pair.split('=', 1)
        try:
            name = unquote(parts[0])
        except Exception:
            name = parts[0]
        if name == 'submit':
            continue
        try:
            value = unquote(parts[1]) if len(parts) > 1 else ''
        except Exception:
            value = parts[1] if len(parts) > 1 else ''
        value = value.replace('"', '&quot;')
        post_form += f'<input type="text" name="{escape(quote(name))}" value="{escape(quote(value))}"><br>'
    post_form += '</form>'
    html_content = f"""
        <!DOCTYPE html>
        <html>
        <body>
            {post_form}
            <script>document.getElementById('hackForm').submit();</script>
        </body>
        </html>"""
    return html_content


def _post_data_url(req: V1RequestBase) -> str:
    """Percent-encode the generated page as a ``data:`` URL.

    Left unencoded, a raw ``#`` in the target URL or body truncates the
    data URL at the fragment and a raw ``%xx`` gets decoded twice by the
    browser, corrupting the POST body.
    """
    return 'data:text/html;charset=utf-8,' + quote(_build_post_form_html(req), safe='')


async def _post_request_async(req: V1RequestBase, tab):
    await tab.get(_post_data_url(req))
