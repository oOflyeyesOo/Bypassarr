import asyncio
import collections
import contextlib
import copy
import ipaddress
import json
import logging
import math
import os
import platform
import random
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from html import escape
from urllib.parse import parse_qsl, quote, urlparse

from cdp_shim import CookieParam
from cdp_shim import dom as cdp_dom
from cdp_shim import fetch as cdp_fetch
from cdp_shim import input_ as cdp_input
from cdp_shim import network as cdp_network
from cdp_shim import page as cdp_page
from cdp_shim import storage as cdp_storage

import log_redact
import lifecycle
import utils
import warm_browser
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
    # Turnstile widget container (the div.cf-turnstile wrapper)
    '.cf-turnstile',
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
COOKIE_CACHE_FILE = os.environ.get('COOKIE_CACHE_FILE', '').strip()
# Guards the cookie cache AND every _metrics counter, so get_stats()
# can snapshot cache_size and the counters as one consistent view.
_cache_lock = threading.Lock()
_cookie_persist_lock = threading.Lock()
_MAX_COOKIE_CACHE_FILE_BYTES = 10 * 1024 * 1024


def _cookie_cache_file_path() -> str:
    return os.environ.get('COOKIE_CACHE_FILE', COOKIE_CACHE_FILE).strip()


def _snapshot_cookie_cache_locked():
    """Build a serializable snapshot of unexpired anonymous entries (hold _cache_lock)."""
    now_mono = time.monotonic()
    now_wall = time.time()
    payload = {}
    for origin, entry in cookie_cache.items():
        age = now_mono - entry['timestamp']
        remaining = CACHE_TTL - age
        if remaining <= 0:
            continue
        payload[origin] = {
            'cookies': copy.deepcopy(entry.get('cookies') or []),
            'user_agent': entry.get('user_agent'),
            'host': entry.get('host'),
            'expires_at': now_wall + remaining,
        }
    return payload


def _persist_cookie_cache(payload) -> None:
    """Atomically write snapshot to COOKIE_CACHE_FILE outside _cache_lock."""
    path = _cookie_cache_file_path()
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    tmp_path = None
    with _cookie_persist_lock:
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.cookie_cache.', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(payload, fh)
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fsync(fh.fileno())
            if os.name != 'nt':
                with contextlib.suppress(OSError):
                    os.chmod(tmp_path, 0o600)
            for attempt in range(3):
                try:
                    os.replace(tmp_path, path)
                    tmp_path = None
                    break
                except PermissionError:
                    if os.name != 'nt' or attempt == 2:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        except OSError as exc:
            logging.warning('Could not persist cookie cache (%s)', type(exc).__name__)
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)


def _save_cookie_cache_locked() -> None:
    """Snapshot under _cache_lock, write immediately if configured (prefer _persist_cookie_cache)."""
    if not _cookie_cache_file_path():
        return
    payload = _snapshot_cookie_cache_locked()
    _persist_cookie_cache(payload)


def _load_cookie_cache() -> int:
    """Load unexpired anonymous entries from COOKIE_CACHE_FILE; returns count."""
    path = _cookie_cache_file_path()
    if not path:
        return 0
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_COOKIE_CACHE_FILE_BYTES:
                return 0
            with os.fdopen(fd, 'r', encoding='utf-8') as fh:
                fd = -1
                data = json.load(fh)
        finally:
            if fd != -1:
                os.close(fd)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        logging.warning('Could not load cookie cache (%s)', type(exc).__name__)
        return 0
    if not isinstance(data, dict):
        return 0
    now_mono = time.monotonic()
    now_wall = time.time()
    loaded = 0
    with _cache_lock:
        for origin, entry in data.items():
            if not isinstance(origin, str) or not isinstance(entry, dict):
                continue
            verified_origin, host = _origin_and_host(origin)
            if verified_origin != origin:
                continue
            expires_at = entry.get('expires_at')
            if (isinstance(expires_at, bool)
                    or not isinstance(expires_at, (int, float))
                    or not math.isfinite(expires_at)):
                continue
            remaining = float(expires_at) - now_wall
            if remaining <= 0:
                continue
            remaining = min(remaining, float(CACHE_TTL))
            ua = entry.get('user_agent')
            if ua is not None and not isinstance(ua, str):
                continue
            raw_cookies = entry.get('cookies')
            if not isinstance(raw_cookies, list) or not all(
                isinstance(c, dict) and isinstance(c.get('name'), str) and isinstance(c.get('value'), str)
                for c in raw_cookies
            ):
                continue
            scoped = _cookies_for_host(raw_cookies, host)
            if not scoped:
                continue
            cookie_cache[origin] = {
                'cookies': copy.deepcopy(scoped),
                'user_agent': ua,
                'timestamp': now_mono - (CACHE_TTL - remaining),
                'host': host,
            }
            loaded += 1
    return loaded

# Turnstile token cache.
#
# Best-effort speed-up for repeat Turnstile solves of the same widget.
# Tokens are short-lived (~5 min) and single-use wherever the site verifies
# them, so a cached token only helps callers that have not consumed it yet
# (repeat probes, demo/test keys). Keyed by sitekey and exact origin; TTL via
# TURNSTILE_CACHE_TTL (default 240 s).
TURNSTILE_CACHE_TTL = int(os.environ.get('TURNSTILE_CACHE_TTL', '240'))
_turnstile_tokens = {}  # { (sitekey, origin): (token, expires_at) }


_TURNSTILE_CACHE_MAX = 256


def _origin_of(url: str) -> str:
    try:
        p = urlparse(url or '')
        return f'{p.scheme}://{p.netloc}' if p.scheme and p.netloc else (url or '')
    except Exception:
        return url or ''


def _turnstile_origin(url: str) -> str:
    origin, _ = _origin_and_host(url or '')
    return origin or ''


def _turnstile_cache_get(sitekey: str, url: str):
    origin = _turnstile_origin(url)
    if not sitekey or not origin:
        return None
    key = (sitekey, origin)
    with _cache_lock:
        entry = _turnstile_tokens.get(key)
        if entry is None:
            return None
        token, expires_at = entry
        if time.monotonic() >= expires_at:
            _turnstile_tokens.pop(key, None)
            return None
        return token


def _turnstile_cache_put(sitekey: str, url: str, token: str):
    origin = _turnstile_origin(url)
    if not sitekey or not token or not origin:
        return
    now = time.monotonic()
    key = (sitekey, origin)
    with _cache_lock:
        if len(_turnstile_tokens) >= _TURNSTILE_CACHE_MAX:
            for k, (_, exp) in list(_turnstile_tokens.items()):
                if now >= exp:
                    _turnstile_tokens.pop(k, None)
            while len(_turnstile_tokens) >= _TURNSTILE_CACHE_MAX:
                _turnstile_tokens.pop(next(iter(_turnstile_tokens)), None)
        _turnstile_tokens[key] = (token, now + TURNSTILE_CACHE_TTL)

# Concurrency cap: how many real browser solves may run at once. Excess requests
# wait (up to their own maxTimeout) for a free slot instead of all launching Chrome
# and starving each other into timeouts. A solve uses ~3 cores + ~0.5 GB, so the
# default is ~1 per 3 cores (min 1). Override with MAX_CONCURRENT_SOLVES; 0 disables
# the cap (legacy unbounded behaviour). Cache hits never consume a slot.
_cpu = os.cpu_count() or 3


def _max_concurrent_solves() -> int:
    """Parse MAX_CONCURRENT_SOLVES; invalid values warn and fall back.

    Mirrors sessions._session_max_memory_mb(): a non-numeric value never
    aborts startup, it warns and uses the default. 0 (or a negative,
    clamped to 0) disables the cap.
    """
    raw = os.environ.get('MAX_CONCURRENT_SOLVES')
    if raw is None:
        return max(1, _cpu // 3)
    try:
        return max(0, int(raw))
    except ValueError:
        logging.warning('Invalid MAX_CONCURRENT_SOLVES=%r; using default %d',
                        raw, max(1, _cpu // 3))
        return max(1, _cpu // 3)


MAX_CONCURRENT_SOLVES = _max_concurrent_solves()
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
    'js_timeout': 'JavaScript challenge did not clear before the deadline',
    'invalid_url': 'Target URL rejected by local policy',
    'invalid_proxy': 'Proxy rejected by local policy',
    'busy': 'Solver at capacity (no free slot)',
    'timeout': 'Timed out',
    'error': 'Error',
}


def _extract_failure_reason(message: str) -> str:
    """Pull the [tag] a failed solve embeds in its message; fall back by keyword."""
    m = re.search(r'\[(\w+)\]', message or '')
    if m and m.group(1) in FAILURE_REASON_LABELS:
        return m.group(1)
    low = (message or '').lower()
    if 'timeout' in low or 'timed out' in low:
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
                origin, _ = _origin_and_host(url)
                _metrics['recent_failures'].insert(0, {
                    'time': int(time.time()),
                    'url': origin if origin and origin.startswith(('http://', 'https://')) else '',
                    'reason': reason,
                    'message': FAILURE_REASON_LABELS[reason],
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
    engine_ver = utils.get_engine_version()
    versions = {
        'flaresolverr_version': utils.get_flaresolverr_version(),
        'engine_version': engine_ver,
        'chrome_version': engine_ver,
    }
    # Same lock as the cookie cache: cache_size and every counter come
    # from one consistent snapshot, never half-updated.
    with _cache_lock:
        snapshot = {
            'uptime_seconds': int(time.time() - _metrics['started_at']),
            'cache_size': len(cookie_cache),
            'cache_ttl_seconds': CACHE_TTL,
            'response_cache_size': len(_response_cache),
            'response_cache_hits': int(_metrics.get('response_cache_hits', 0) or 0),
            'response_cache_misses': int(_metrics.get('response_cache_misses', 0) or 0),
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
    versions['warm_pool'] = warm_browser.status()
    return versions


def get_readiness() -> dict:
    """Cheap readiness snapshot that never launches a browser."""
    loop = getattr(utils, '_loop', None)
    loop_running = bool(loop is not None and loop.is_running())
    loop_dead = loop is not None and not loop_running
    with _cache_lock:
        active = _metrics['active_solves']
    pool = warm_browser.status()
    ready = (not loop_dead) and (MAX_CONCURRENT_SOLVES == 0 or active < MAX_CONCURRENT_SOLVES)
    return {
        'ready': ready,
        'event_loop_running': loop_running,
        'active_solves': active,
        'max_concurrent': MAX_CONCURRENT_SOLVES,
        'warm_pool': pool,
    }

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
    authority = f'[{host}]' if ':' in host else host
    origin = '%s://%s%s' % (scheme, authority, '' if port is None else ':%d' % port)
    return origin, host


def _cookie_applies_to_host(cookie, host):
    """True if a cookie is applicable to host (RFC-style domain matching).

    A leading dot means a domain cookie (matches host and subdomains). No
    leading dot means a host-only cookie (exact host match only). Empty or
    missing domains are never matched.
    """
    host = (host or '').lower().strip('.')
    if not host:
        return False
    if isinstance(cookie, dict):
        raw_domain = str(cookie.get('domain') or '').lower()
    else:
        raw_domain = str(getattr(cookie, 'domain', '') or '').lower()
    if not raw_domain:
        return False
    domain_cookie = raw_domain.startswith('.')
    domain = raw_domain.lstrip('.')
    if not domain:
        return False
    if host == domain:
        return True
    return domain_cookie and host.endswith('.' + domain)


def _filter_cookies_for_urls(cookies, *urls):
    """Return cookies applicable to the requested/final page host(s).

    Scopes the browser cookie jar to the target page so unrelated third-party
    cookies are not leaked to callers (Byparr #409). Both the requested URL and
    the final navigated URL may be passed; duplicates are ignored.
    """
    hosts = []
    for url in urls:
        try:
            host = (urlparse(url or '').hostname or '').lower()
        except Exception:
            host = ''
        if host and host not in hosts:
            hosts.append(host)
    if not hosts:
        return []
    out = []
    for cookie in (cookies or []):
        for host in hosts:
            if _cookie_applies_to_host(cookie, host):
                out.append(cookie)
                break
    return out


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
        raw_domain = str(cookie.get('domain') or '').lower()
        domain_cookie = raw_domain.startswith('.')
        domain = raw_domain.lstrip('.')
        if not domain:
            continue
        if host == domain or (domain_cookie and host.endswith('.' + domain)):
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
        if entry and time.monotonic() - entry['timestamp'] < CACHE_TTL:
            # Deep copy out: callers must not be able to mutate the shared
            # entry, including any nested structure inside a cookie.
            return {
                'cookies': copy.deepcopy(entry.get('cookies') or []),
                'user_agent': entry.get('user_agent'),
                'timestamp': entry.get('timestamp'),
                'host': entry.get('host') or host,
            }
        if entry is not None:
            cookie_cache.pop(origin, None)
    return None

def _has_cached_cookies(url) -> bool:
    origin, _ = _origin_and_host(url)
    if origin is None:
        return False
    with _cache_lock:
        entry = cookie_cache.get(origin)
        if entry and time.monotonic() - entry['timestamp'] < CACHE_TTL:
            return True
        if entry is not None:
            cookie_cache.pop(origin, None)
    return False


def _pop_cached_cookies(url):
    """Remove a cached entry for url's origin, if any. No-op when uncached."""
    origin, _ = _origin_and_host(url)
    if origin is None:
        return
    payload = None
    with _cache_lock:
        removed = cookie_cache.pop(origin, None)
        if removed is not None and _cookie_cache_file_path():
            payload = _snapshot_cookie_cache_locked()
    if payload is not None:
        _persist_cookie_cache(payload)



def _cache_cookies(url, cookies, user_agent):
    origin, host = _origin_and_host(url)
    if origin is None:
        return
    scoped = _cookies_for_host(cookies, host)
    if not scoped:
        # Nothing this host may read: caching an empty entry would let it
        # short-circuit a real solve and report 'cached' for no gain.
        return
    payload = None
    with _cache_lock:
        cookie_cache[origin] = {
            # Deep copy: the browser jar and the caller's request must
            # not be able to mutate a stored entry after the fact.
            'cookies': copy.deepcopy(scoped),
            'user_agent': user_agent,
            'timestamp': time.monotonic(),
            'host': host,
        }
        if _cookie_cache_file_path():
            payload = _snapshot_cookie_cache_locked()
    if payload is not None:
        _persist_cookie_cache(payload)


# Bounded HTTP response cache for anonymous probe-shaped GETs.
MAX_RESPONSE_CACHE_ENTRIES = int(os.environ.get('MAX_RESPONSE_CACHE_ENTRIES', '256'))
MAX_RESPONSE_CACHE_BODY_BYTES = int(os.environ.get('MAX_RESPONSE_CACHE_BODY_BYTES', str(3 * 1024 * 1024)))
MAX_RESPONSE_CACHE_TOTAL_BYTES = int(os.environ.get('MAX_RESPONSE_CACHE_TOTAL_BYTES', str(64 * 1024 * 1024)))
RESPONSE_CACHE_TTL = int(os.environ.get('RESPONSE_CACHE_TTL', '1740'))

_response_cache = collections.OrderedDict()
response_cache = _response_cache
_response_cache_lock = threading.Lock()
_response_cache_total_bytes = 0
_metrics.setdefault('response_cache_hits', 0)
_metrics.setdefault('response_cache_misses', 0)
_DEFAULT_PROBE_UA = 'Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0'


def _response_cache_cap(name, default):
    try:
        return int(globals().get(name, default))
    except Exception:
        return default


def _response_cache_ttl():
    try:
        return float(globals().get('RESPONSE_CACHE_TTL', 1740))
    except Exception:
        return 1740.0


def _response_cache_ua(req=None):
    explicit = None
    if isinstance(req, dict):
        explicit = req.get('userAgent') or req.get('user_agent')
    elif req is not None and not isinstance(req, (str, tuple, list)):
        explicit = getattr(req, 'userAgent', None) or getattr(req, 'user_agent', None)
    if explicit:
        return explicit
    cached = getattr(utils, 'USER_AGENT', None)
    if cached:
        return cached
    getter = getattr(utils, 'get_user_agent', None)
    # Never launch a real browser just to compute a probe/cache key.
    if getter is None or (getattr(getter, '__module__', None) == 'utils'
                          and getattr(getter, '__name__', None) == 'get_user_agent'):
        return _DEFAULT_PROBE_UA
    try:
        ua = getter()
    except Exception:
        return _DEFAULT_PROBE_UA
    return ua or _DEFAULT_PROBE_UA


def _normalize_response_url(url):
    if not isinstance(url, str):
        return url
    text = url.strip()
    if not text:
        return text
    try:
        parts = urlparse(text)
    except Exception:
        return text.split('#', 1)[0]
    scheme = (parts.scheme or '').lower()
    host = (parts.hostname or '').lower()
    if not scheme or not host:
        return text.split('#', 1)[0]
    try:
        port = parts.port
    except Exception:
        port = None
    if (scheme == 'https' and port == 443) or (scheme == 'http' and port == 80):
        port = None
    authority = ''
    if parts.username:
        authority += parts.username
        if parts.password:
            authority += ':' + parts.password
        authority += '@'
    authority += '[%s]' % host if ':' in host else host
    if port is not None:
        authority += ':%d' % port
    normalized = '%s://%s%s' % (scheme, authority, parts.path or '/')
    if parts.query:
        params = sorted(parse_qsl(parts.query, keep_blank_values=True))
        normalized += '?' + '&'.join('%s=%s' % (quote(k, safe=''), quote(v, safe='')) for k, v in params)
    return normalized


def _response_cache_proxy_identity(req):
    proxy = None
    if isinstance(req, dict):
        proxy = req.get('proxy')
    elif req is not None and not isinstance(req, (str, tuple, list)):
        proxy = getattr(req, 'proxy', None)
    if not proxy:
        return None
    if isinstance(proxy, dict) and proxy.get('url'):
        return str(proxy.get('url'))
    return str(proxy)


def _response_cache_key(req):
    if isinstance(req, tuple) and len(req) == 5 and req[0] == 'resp':
        return tuple(req)
    if isinstance(req, str):
        url = req
    elif isinstance(req, dict):
        url = req.get('url')
    else:
        url = getattr(req, 'url', None)
    return ('resp', 'GET', _normalize_response_url(url), _response_cache_proxy_identity(req), _response_cache_ua(req))


def _is_admitted_response_req(req) -> bool:
    if isinstance(req, str):
        return bool(req)
    field = (lambda name: req.get(name)) if isinstance(req, dict) else (lambda name: getattr(req, name, None))
    if field('session') or field('proxy') or field('cookies') or field('headers') or field('userAgent'):
        return False
    if field('returnScreenshot') or field('returnOnlyCookies'):
        return False
    if field('waitInSeconds') is not None or field('tabs_till_verify') is not None:
        return False
    if field('cmd') == 'request.post' or field('postData') is not None:
        return False
    return True


def _headers_to_dict(headers):
    out = {}
    if not headers:
        return out
    if isinstance(headers, dict):
        for k, v in headers.items():
            if isinstance(v, (list, tuple)):
                v = ', '.join(str(x) for x in v)
            out[str(k).lower()] = str(v)
        return out
    if isinstance(headers, (list, tuple)):
        for item in headers:
            if isinstance(item, dict):
                name = item.get('name') or item.get('key')
                if name:
                    out[str(name).lower()] = str(item.get('value', ''))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                out[str(item[0]).lower()] = str(item[1])
            elif isinstance(item, str) and ':' in item:
                name, value = item.split(':', 1)
                out[name.strip().lower()] = value.strip()
    return out


def _headers_to_list(headers):
    if headers is None:
        return []
    if isinstance(headers, dict):
        return ['%s: %s' % (k, v) for k, v in headers.items()]
    if isinstance(headers, (list, tuple)):
        return [str(item) for item in headers]
    return [str(headers)]


def _response_entry_size(entry) -> int:
    body = entry.get('body') or ''
    size = len(body.encode('utf-8', 'replace'))
    for h in (entry.get('headers') or ()):
        size += len(str(h).encode('utf-8', 'replace')) + 2
    return int(size)


def _response_cache_sync_locked():
    global _response_cache_total_bytes
    _response_cache_total_bytes = sum(int(e.get('size', 0)) for e in _response_cache.values())
    return _response_cache_total_bytes


def _cache_response(req, res, cache_key=None) -> None:
    if not _is_admitted_response_req(req) or not res or res.status != STATUS_OK or not res.solution:
        return
    ttl = _response_cache_ttl()
    if ttl <= 0:
        return
    sol = res.solution
    if sol.status != 200 or not sol.response:
        return
    request_url = getattr(req, 'url', None)
    final_url = sol.url or request_url
    if not request_url or _origin_and_host(request_url)[0] is None:
        return
    if final_url and _origin_and_host(final_url)[0] is None:
        return
    headers_dict = _headers_to_dict(sol.headers)
    # Never cache personalized, private, non-storable, or cookie-minting responses.
    if 'set-cookie' in headers_dict:
        return
    cache_control = headers_dict.get('cache-control', '').lower()
    if any(tok in cache_control for tok in ('no-store', 'private', 'no-cache')):
        return
    vary = headers_dict.get('vary', '').strip().lower()
    if vary and any(v.strip() not in ('', 'accept-encoding') for v in vary.split(',')):
        return
    if _looks_like_challenge(sol.status, sol.response, headers_dict):
        return
    content_type = str(headers_dict.get('content-type', '')).lower().split(';', 1)[0].strip()
    if content_type and content_type not in ('text/html', 'application/xhtml+xml'):
        return
    if not content_type and not sol.response.lstrip()[:2048].lower().startswith('<'):
        return
    if len(sol.response.encode('utf-8', 'replace')) > _response_cache_cap('MAX_RESPONSE_CACHE_BODY_BYTES', 3 * 1024 * 1024):
        return
    max_entries = _response_cache_cap('MAX_RESPONSE_CACHE_ENTRIES', 256)
    max_total = _response_cache_cap('MAX_RESPONSE_CACHE_TOTAL_BYTES', 64 * 1024 * 1024)
    if max_entries <= 0 or max_total <= 0:
        return
    ua = _response_cache_ua(req)
    safe_headers = [h for h in _headers_to_list(sol.headers)
                    if not h.lower().startswith('set-cookie:')]
    now = time.monotonic()
    entry = {
        'body': sol.response,
        'headers': safe_headers,
        'cookies': [],
        'user_agent': sol.userAgent or ua,
        'url': final_url,
        'status': 200,
        'timestamp': now,
    }
    entry['size'] = _response_entry_size(entry)
    if entry['size'] > max_total:
        return
    key = cache_key if cache_key is not None else _response_cache_key(req)
    global _response_cache_total_bytes
    with _response_cache_lock:
        removed = _response_cache.pop(key, None)
        if removed is not None:
            _response_cache_total_bytes = max(0, _response_cache_total_bytes - int(removed.get('size', 0)))
        _response_cache[key] = entry
        _response_cache.move_to_end(key)
        _response_cache_total_bytes += entry['size']
        while _response_cache and (len(_response_cache) > max_entries or _response_cache_total_bytes > max_total):
            _, evicted = _response_cache.popitem(last=False)
            if evicted is not None:
                _response_cache_total_bytes = max(0, _response_cache_total_bytes - int(evicted.get('size', 0)))


def _lookup_cached_response(req, count_metrics=True, cache_key=None):
    global _response_cache_total_bytes
    if not _is_admitted_response_req(req):
        return None
    request_url = getattr(req, 'url', None)
    if not request_url or _origin_and_host(request_url)[0] is None:
        return None
    key = cache_key if cache_key is not None else _response_cache_key(req)
    ttl = _response_cache_ttl()
    miss = False
    snapshot = None
    with _response_cache_lock:
        entry = _response_cache.get(key)
        if entry is None:
            miss = True
        elif (time.monotonic() - entry['timestamp']) >= ttl:
            evicted = _response_cache.pop(key, None)
            if evicted is not None:
                _response_cache_total_bytes = max(0, _response_cache_total_bytes - int(evicted.get('size', 0)))
            miss = True
        else:
            _response_cache.move_to_end(key)
            snapshot = {
                'url': entry['url'],
                'status': entry['status'],
                'headers': list(entry.get('headers') or ()),
                'body': entry['body'],
                'cookies': [],
                'user_agent': entry['user_agent'],
            }
    if miss:
        if count_metrics:
            with _cache_lock:
                _metrics['response_cache_misses'] = int(_metrics.get('response_cache_misses', 0) or 0) + 1
        return None
    if count_metrics:
        with _cache_lock:
            _metrics['response_cache_hits'] = int(_metrics.get('response_cache_hits', 0) or 0) + 1
    solution = ChallengeResolutionResultT({})
    solution.url = snapshot['url']
    solution.status = snapshot['status']
    solution.headers = snapshot['headers']
    solution.response = snapshot['body']
    solution.cookies = snapshot['cookies']
    solution.userAgent = snapshot['user_agent']
    res = V1ResponseBase({})
    res.status = STATUS_OK
    res.message = 'Challenge not detected! (cached response)'
    res.solution = solution
    return res


def _pop_cached_response(req) -> None:
    request_url = getattr(req, 'url', None)
    if not request_url:
        return
    norm_url = _normalize_response_url(request_url)
    proxy_identity = _response_cache_proxy_identity(req)
    with _response_cache_lock:
        for key in list(_response_cache.keys()):
            if isinstance(key, tuple) and len(key) >= 4 and key[2] == norm_url and key[3] == proxy_identity:
                _response_cache.pop(key, None)
        _response_cache_sync_locked()


_probe_inflight = {}
_probe_inflight_guard = threading.Lock()


@contextlib.contextmanager
def _probe_singleflight(key, timeout=None):
    """Coalesce concurrent cold HTTP probes for the same cache key."""
    with _probe_inflight_guard:
        lock = _probe_inflight.get(key)
        if lock is None:
            lock = [threading.Lock(), 0]
            _probe_inflight[key] = lock
        lock[1] += 1
    acquired = False
    try:
        if timeout is None:
            lock[0].acquire()
            acquired = True
        else:
            acquired = lock[0].acquire(timeout=max(0.0, timeout))
        yield acquired
    finally:
        if acquired:
            lock[0].release()
        with _probe_inflight_guard:
            lock[1] -= 1
            if lock[1] == 0 and _probe_inflight.get(key) is lock:
                del _probe_inflight[key]


# Per-origin solve locks.
#
# Concurrent requests for one origin queue here instead of each launching a
# browser; a request that waited re-checks the cookie cache before solving.
# The MAX_CONCURRENT_SOLVES semaphore still bounds solves across origins.
_origin_locks = {}  # origin -> [lock, participants]
_origin_locks_guard = threading.Lock()


@contextlib.contextmanager
def _origin_solve_lock(url, timeout):
    """Hold the origin's solve lock, or yield unlocked once the budget is spent."""
    origin, _ = _origin_and_host(url)
    if origin is None:
        yield
        return
    with _origin_locks_guard:
        entry = _origin_locks.setdefault(origin, [threading.Lock(), 0])
        # Count holders *and* waiters, so the entry is only dropped when the
        # last participant leaves.  Deleting on unlock alone would race a
        # waiter that already holds the old lock object.
        entry[1] += 1
    lock = entry[0]
    acquired = False
    try:
        acquired = lock.acquire(timeout=max(0.0, timeout))
        if not acquired:
            logging.debug('Origin solve lock still busy after %ss; proceeding unlocked', timeout)
        yield
    finally:
        if acquired:
            lock.release()
        with _origin_locks_guard:
            entry[1] -= 1
            if entry[1] == 0 and _origin_locks.get(origin) is entry:
                del _origin_locks[origin]


def test_browser_installation(seed_warm_pool: bool = False, proxy: dict = None):
    logging.info("Testing web browser installation...")
    logging.info("Platform: " + platform.platform())

    chrome_exe_path = utils.get_chrome_exe_path()
    if chrome_exe_path is None:
        logging.warning("Chrome / Chromium path not detected, the browser engine will attempt auto-detection.")
    else:
        logging.info("Chrome / Chromium path: " + chrome_exe_path)

    logging.info("Launching web browser...")
    if seed_warm_pool and hasattr(utils, 'launch_and_get_user_agent'):
        try:
            user_agent, browser, tab = utils.launch_and_get_user_agent(proxy=proxy)
            warm_browser.seed(browser, tab, proxy=proxy)
        except Exception as e:
            raise Exception("Error getting browser User-Agent. " + str(e))
    else:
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


def _command_label(cmd):
    if isinstance(cmd, str) and re.fullmatch(r'[a-z.]{1,48}', cmd):
        return cmd
    return '[invalid]'


def controller_v1_endpoint(req: V1RequestBase) -> V1ResponseBase:
    start_ts = int(time.time() * 1000)
    # Only log known fields. At this point even credential containers may
    # have arbitrary shapes and the DTO includes unknown client extensions.
    summary = {'cmd': _command_label(req.cmd)}
    for field in ('url', 'postData'):
        value = getattr(req, field)
        if isinstance(value, str):
            summary[field] = value
    logging.info("Incoming request => POST /v1 body: %s",
                 log_redact.sanitize_request(summary))
    res: V1ResponseBase
    try:
        with lifecycle.track() as timings:
            res = _controller_v1_handler(req)
    except Exception as e:
        res = V1ResponseBase({})
        res.__error_500__ = True
        res.status = STATUS_ERROR
        res.message = log_redact.redact_text("Error: " + str(e))
        logging.error("%s", res.message)

    if req.cmd in ('request.get', 'request.post', 'sessions.create', 'sessions.destroy'):
        timings.report('ok' if res.status == STATUS_OK else _extract_failure_reason(res.message))
    res.startTimestamp = start_ts
    res.endTimestamp = int(time.time() * 1000)
    res.version = utils.get_flaresolverr_version()
    if logging.getLogger().isEnabledFor(logging.DEBUG):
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

    if req.session is not None and not isinstance(req.session, str):
        raise ValueError("Request parameter 'session' must be a string.")
    try:
        if isinstance(req.maxTimeout, bool):
            raise ValueError
        timeout = 60000 if req.maxTimeout is None else int(req.maxTimeout)
        if timeout > threading.TIMEOUT_MAX * 1000:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Request parameter 'maxTimeout' must be a supported millisecond count.") from None
    req.maxTimeout = timeout if timeout > 0 else 60000
    if req.cmd in ('request.get', 'request.post'):
        if req.tabs_till_verify is not None:
            if isinstance(req.tabs_till_verify, bool) or not isinstance(req.tabs_till_verify, int) or not (0 <= req.tabs_till_verify <= 50):
                raise ValueError("Request parameter 'tabs_till_verify' must be an integer between 0 and 50.")
        for field, limit in (('waitInSeconds', threading.TIMEOUT_MAX),
                             ('session_ttl_minutes', timedelta.max.days * 1440)):
            value = getattr(req, field)
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= limit):
                raise ValueError(f"Request parameter '{field}' must be a non-negative number within range.")
        if req.cookies is not None and (not isinstance(req.cookies, list) or any(
                not isinstance(cookie, dict)
                or not isinstance(cookie.get('name'), str)
                or not isinstance(cookie.get('value'), str)
                or any(cookie.get(k) is not None and not isinstance(cookie[k], str)
                       for k in ('domain', 'path'))
                for cookie in req.cookies)):
            raise ValueError("Request parameter 'cookies' must be a list of cookies with string names and values.")
    lifecycle.set_budget(req.maxTimeout)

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
        raise Exception(f"Request parameter 'cmd' = '{_command_label(req.cmd)}' is invalid.")

    return res


# No-browser probe (opt-in via HTTP_PROBE_FIRST).
#
# A plain HTTP GET costs a fraction of a Chrome launch.  When it already
# returns the final page and nothing looks like a Cloudflare challenge, the
# browser would only re-fetch the same HTML.  Anything doubtful - a challenge
# marker, an error status, a request carrying identity or asking for a
# screenshot/session/wait - falls through to the real browser.
HTTP_PROBE_FIRST = os.environ.get('HTTP_PROBE_FIRST', 'false').lower() == 'true'
CLEARANCE_REPLAY = os.environ.get('CLEARANCE_REPLAY', 'true').lower() == 'true'
HTTP_PROBE_TIMEOUT = int(os.environ.get('HTTP_PROBE_TIMEOUT', '10'))
HTTP_PROBE_IMPERSONATE = 'firefox'


def _probe_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    # libcurl treats a timeout rounded down to zero milliseconds as unlimited.
    if remaining < 0.001:
        raise TimeoutError('HTTP probe deadline exhausted')
    return remaining


class _CredentialedProbeResponse(V1ResponseBase):
    """Internal provenance marker. Do not share this body through the anonymous cache."""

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


def _get_probe_cffi_session(creq):
    """Per-worker keep-alive Session (cookies always cleared, no env proxies)."""
    session = getattr(_probe_worker, 'cffi_session', None)
    session_cls = getattr(_probe_worker, 'cffi_session_cls', None)
    current_cls = getattr(creq, 'Session', None)
    if current_cls is None:
        return None
    if session is None or session_cls is not current_cls:
        if session is not None and hasattr(session, 'close'):
            with contextlib.suppress(Exception):
                session.close()
        try:
            session = current_cls(trust_env=False)
        except TypeError:
            session = current_cls()
        _probe_worker.cffi_session = session
        _probe_worker.cffi_session_cls = current_cls
    return session


def _clear_cffi_cookies(session) -> bool:
    if session is None:
        return True
    try:
        session.cookies.clear()
        return True
    except Exception:
        if hasattr(session, 'close'):
            with contextlib.suppress(Exception):
                session.close()
        _probe_worker.cffi_session = None
        _probe_worker.cffi_session_cls = None
        return False


def _read_cffi_body_capped(resp, max_bytes: int) -> str:
    """Read curl_cffi response text up to max_bytes without buffering huge bodies."""
    iter_content = getattr(resp, 'iter_content', None)
    if callable(iter_content):
        chunks = []
        total = 0
        try:
            for chunk in iter_content(chunk_size=65536):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode('utf-8', 'replace')
                total += len(chunk)
                if total > max_bytes:
                    raise Exception('HTTP probe response exceeded size cap')
                chunks.append(chunk)
        finally:
            close = getattr(resp, 'close', None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
        return b''.join(chunks).decode(getattr(resp, 'encoding', None) or 'utf-8', 'replace')
    text = resp.text
    if len(text) > max_bytes:
        raise Exception('HTTP probe response exceeded size cap')
    return text


def _resolve_probe_pin(url: str):
    """Resolve and SSRF-validate a probe hop, returning (host, port, addr) or None.

    Returns None for IP literals (no DNS lookup) or when ALLOW_PRIVATE_URLS is True.
    Every returned IP is checked so mixed public/private DNS responses are rejected.
    """
    if ALLOW_PRIVATE_URLS:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or '').rstrip('.').lower()
    if not host:
        raise Exception("[invalid_url] URL host is missing.")
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    port = parsed.port or (443 if parsed.scheme.lower() == 'https' else 80)
    try:
        addrinfo = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise Exception("[invalid_url] Could not resolve URL host.")
    if not addrinfo:
        raise Exception("[invalid_url] Could not resolve URL host.")
    chosen = None
    for family, _, _, _, sockaddr in addrinfo:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        resolved = ipaddress.ip_address(sockaddr[0])
        if _is_blocked_ip_address(resolved):
            raise Exception("[invalid_url] Private or local network URLs are not allowed.")
        if chosen is None:
            raw_ip = str(resolved)
            chosen = f'[{raw_ip}]' if ':' in raw_ip else raw_ip
    if chosen is None:
        raise Exception("[invalid_url] Could not resolve URL host.")
    return (host, port, chosen)


def _cffi_setopt_resolve(session, entries):
    """Apply CURLOPT_RESOLVE entries on a real curl_cffi Session, ignoring mock sessions."""
    if session is None or not entries:
        return False
    curl_handle = getattr(session, 'curl', None)
    setopt = getattr(curl_handle, 'setopt', None)
    if not callable(setopt):
        return False
    try:
        from curl_cffi import CurlOpt
        setopt(CurlOpt.RESOLVE, list(entries))
        return True
    except Exception:
        return False


def _probe_fetch_curl_cffi(url: str, probe_headers: dict, timeout: float):
    """Fetch via curl_cffi (Firefox TLS/HTTP2 fingerprint) with SSRF redirect checks.

    Reuses a per-worker Session for TCP/TLS keep-alive while pinning each
    validated hostname resolution via CURLOPT_RESOLVE (closing DNS-rebinding
    TOCTOU) and clearing cookies before and after every request so anonymous
    probes never share cookies. Strips any Cookie header before following a
    cross-origin redirect.
    """
    _validate_request_url(url)
    deadline = time.monotonic() + timeout
    from curl_cffi import requests as creq
    from urllib.parse import urljoin

    session = _get_probe_cffi_session(creq)
    getter = session.get if session is not None else creq.get
    options = getattr(session, 'curl_options', None)
    timeout_opt = None
    try:
        from curl_cffi import CurlOpt
        timeout_opt = getattr(CurlOpt, 'TIMEOUT_MS', None)
    except Exception:
        timeout_opt = None
    use_transfer_limit = timeout_opt is not None and isinstance(options, dict)
    missing = object()
    previous_limit = options.get(timeout_opt, missing) if use_transfer_limit else missing
    max_bytes = _response_cache_cap('MAX_RESPONSE_CACHE_BODY_BYTES', 3 * 1024 * 1024)
    start_origin, _ = _origin_and_host(url)
    headers = dict(probe_headers)
    current = url
    pinned_hosts = set()
    try:
        for _ in range(6):
            remaining = _probe_remaining(deadline)
            if not _clear_cffi_cookies(session):
                session = None
                getter = creq.get
            pin = _resolve_probe_pin(current)
            if pin is not None and session is not None:
                pin_host, pin_port, pin_addr = pin
                if _cffi_setopt_resolve(session, [f'+{pin_host}:{pin_port}:{pin_addr}']):
                    pinned_hosts.add((pin_host, pin_port))
            if use_transfer_limit:
                options[timeout_opt] = int(remaining * 1000)
            req_kwargs = dict(
                headers=headers,
                impersonate=HTTP_PROBE_IMPERSONATE,
                timeout=remaining,
                allow_redirects=False,
            )
            if session is not None:
                req_kwargs['stream'] = True
            resp = getter(current, **req_kwargs)
            _probe_remaining(deadline)
            status = int(resp.status_code)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            if status in (301, 302, 303, 307, 308):
                close = getattr(resp, 'close', None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()
                location = resp_headers.get('location')
                if not location:
                    raise Exception('Redirect response missing Location header')
                next_url = urljoin(current, location)
                _validate_request_url(next_url)
                next_origin, _ = _origin_and_host(next_url)
                if next_origin != start_origin and any(k.lower() == 'cookie' for k in headers):
                    headers = {k: v for k, v in headers.items() if k.lower() != 'cookie'}
                current = next_url
                continue
            cl = resp_headers.get('content-length')
            if cl and cl.isdigit() and int(cl) > max_bytes:
                close = getattr(resp, 'close', None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()
                raise Exception('HTTP probe response exceeded size cap')
            body = _read_cffi_body_capped(resp, max_bytes)
            raw_set_cookies = []
            if hasattr(resp.headers, 'get_list'):
                raw_set_cookies = list(resp.headers.get_list('set-cookie') or [])
            elif resp_headers.get('set-cookie'):
                raw_set_cookies = [resp_headers['set-cookie']]
            return status, body, resp_headers, str(resp.url or current), raw_set_cookies
    finally:
        if use_transfer_limit:
            if previous_limit is missing:
                options.pop(timeout_opt, None)
            else:
                options[timeout_opt] = previous_limit
        if pinned_hosts and session is not None:
            _cffi_setopt_resolve(session, [f'-{h}:{p}' for h, p in pinned_hosts])
        _clear_cffi_cookies(session)
    raise Exception('Too many redirects during HTTP probe')


_probe_worker = threading.local()


def _new_probe_opener():
    import urllib.request

    class _SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req_obj, fp, code, msg, headers, newurl):
            _validate_request_url(newurl)
            return super().redirect_request(req_obj, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirect)


def _probe_fetch_urllib(url: str, probe_headers: dict, timeout: float):
    """Reuse TLS configuration per worker, without a cookie jar or shared headers."""
    _validate_request_url(url)
    deadline = time.monotonic() + timeout
    import urllib.request

    opener = getattr(_probe_worker, 'opener', None)
    if opener is None:
        _probe_worker.opener = opener = _new_probe_opener()
    max_bytes = _response_cache_cap('MAX_RESPONSE_CACHE_BODY_BYTES', 3 * 1024 * 1024)
    with opener.open(urllib.request.Request(url, headers=probe_headers), timeout=_probe_remaining(deadline)) as resp:
        _probe_remaining(deadline)
        status = resp.status
        charset = resp.headers.get_content_charset() or 'utf-8'
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise Exception('HTTP probe response exceeded size cap')
        _probe_remaining(deadline)
        body = raw.decode(charset, 'replace')
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        final_url = resp.geturl()
        raw_set_cookies = resp.headers.get_all('Set-Cookie') or []
    return status, body, resp_headers, final_url, raw_set_cookies


def warm_http_probe() -> None:
    """Pre-import curl_cffi off the startup path when probing or replay is enabled."""
    if not (HTTP_PROBE_FIRST or CLEARANCE_REPLAY):
        return

    def _preload():
        time.sleep(1.0)
        try:
            import curl_cffi.requests  # noqa: F401
        except ImportError:
            pass

    threading.Thread(target=_preload, name='probe-warmup', daemon=True).start()


def _cached_clearance_header(url: str, ua: str):
    """Return 'cf_clearance=<val>' if an exact-origin, UA-matched entry exists."""
    cached = _get_cached_cookies(url)
    if not cached:
        return None
    cached_ua = cached.get('user_agent')
    if cached_ua and ua and cached_ua != ua:
        return None
    for cookie in cached.get('cookies') or ():
        if str(cookie.get('name') or '').lower() == 'cf_clearance' and cookie.get('value'):
            return f"cf_clearance={cookie['value']}"
    return None


_SPA_ROOT_RE = re.compile(
    r'(<div[^>]+id=["\'](?:root|app|__next|__nuxt)["\']|<app-root\b|data-reactroot\b)',
    re.I,
)
_BODY_RE = re.compile(r'<body[^>]*>(.*?)</body>', re.I | re.S)
_NON_VISIBLE_RE = re.compile(r'<(script|style|noscript)[^>]*>.*?</\1>', re.I | re.S)
_TAG_RE = re.compile(r'<[^>]+>')


def _looks_like_spa_shell(body: str, headers: dict) -> bool:
    """True when an HTML response looks like an unrendered JS/SPA shell."""
    ctype = str((headers or {}).get('content-type', '')).lower()
    if ctype and 'html' not in ctype:
        return False
    sample = (body or '')[:200000]
    lower = sample.lower()
    if '<script' not in lower:
        return False
    if 'you need to enable javascript to run this app' in lower:
        return True
    if not _SPA_ROOT_RE.search(sample):
        return False
    body_match = _BODY_RE.search(sample)
    inner = body_match.group(1) if body_match else sample
    visible = _TAG_RE.sub(' ', _NON_VISIBLE_RE.sub(' ', inner))
    visible = ' '.join(visible.split())
    return len(visible) < 150


def _probe_without_browser(req: V1RequestBase):
    """Return a full V1 response if a fast HTTP GET already has the page, else None.

    Uses curl_cffi (Firefox TLS/HTTP2 impersonation) when installed, falling back
    to stdlib urllib. Revalidates every redirect target against SSRF rules.
    Replays a cached anonymous cf_clearance cookie for the exact origin if one
    exists (never persisted into the shared Session jar, stripped on cross-origin
    redirects, and popped on challenge failure).
    """
    used_clearance = False
    try:
        import http.cookies

        parsed = urlparse(req.url)
        if parsed.scheme not in ('http', 'https'):
            return None
        ua = utils.get_user_agent()
        probe_headers = {
            'User-Agent': ua,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': os.environ.get('LANG', 'en-US,en;q=0.9').split('.')[0].replace('_', '-'),
        }
        clearance_hdr = (
            _cached_clearance_header(req.url, ua)
            if (CLEARANCE_REPLAY and _is_anonymous_request(req))
            else None
        )
        if clearance_hdr:
            probe_headers['Cookie'] = clearance_hdr
            used_clearance = True
        timeout = min(HTTP_PROBE_TIMEOUT, int(req.maxTimeout or 60000) / 1000)
        try:
            import curl_cffi  # noqa: F401
        except ImportError:
            logging.debug('curl_cffi not available, falling back to urllib probe')
            # Do not replay clearance via urllib (no TLS impersonation match).
            if used_clearance:
                probe_headers.pop('Cookie', None)
                used_clearance = False
            status, body, resp_headers, final_url, raw_set_cookies = _probe_fetch_urllib(
                req.url, probe_headers, timeout)
        else:
            status, body, resp_headers, final_url, raw_set_cookies = _probe_fetch_curl_cffi(
                req.url, probe_headers, timeout)
        if not body or _looks_like_challenge(status, body, resp_headers):
            if used_clearance:
                _pop_cached_cookies(req.url)
            return None
        if _looks_like_spa_shell(body, resp_headers):
            # Clearance worked, but this HTML needs JS execution; keep the cookie
            # cached and hand off to Camoufox to render the real DOM.
            logging.debug('HTTP probe detected SPA shell for %s; falling back to browser', req.url)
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

        logging.debug('HTTP probe answered without a browser (clearance=%s)', used_clearance)
        result = ChallengeResolutionResultT({})
        result.url = final_url
        result.status = status
        result.headers = [f'{k}: {v}' for k, v in resp_headers.items()]
        result.response = body
        result.cookies = cookies
        result.userAgent = ua
        res = _CredentialedProbeResponse({}) if used_clearance else V1ResponseBase({})
        res.status = STATUS_OK
        res.message = (
            'Challenge not detected! (cached clearance probe)'
            if used_clearance
            else 'Challenge not detected! (no browser needed)'
        )
        res.solution = result
        return res
    except Exception as e:
        logging.debug('HTTP probe fell through to the browser: %s', type(e).__name__)
        return None


def _cached_cookie_response(req: V1RequestBase):
    """A V1 response served from the cookie cache, or None if nothing may be."""
    if not _cache_read_allowed(req):
        return None
    cached = _get_cached_cookies(req.url)
    if not cached:
        return None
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


_NAVIGABLE_SCHEMES = ('http', 'https')
_PROXY_SCHEMES = ('http', 'https', 'socks4', 'socks5')
_LOCAL_HOSTS = {'localhost', 'localhost.localdomain'}

ALLOW_PRIVATE_URLS = os.environ.get('ALLOW_PRIVATE_URLS', 'false').lower() == 'true'


_BLOCKED_IPV6_NETWORKS = (
    ipaddress.ip_network('64:ff9b::/96'),      # NAT64 well-known prefix
    ipaddress.ip_network('64:ff9b:1::/48'),    # NAT64 local-use prefix
    ipaddress.ip_network('::ffff:0:0:0/96'),   # RFC 2765 IPv4-translated
    ipaddress.ip_network('::/96'),             # deprecated IPv4-compatible
    ipaddress.ip_network('2001::/32'),         # Teredo
)


def _is_blocked_ip_address(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return _is_blocked_ip_address(ip.ipv4_mapped)
        if ip.sixtofour:
            return _is_blocked_ip_address(ip.sixtofour)
        if any(ip in net for net in _BLOCKED_IPV6_NETWORKS):
            return True
    return ip.is_multicast or not ip.is_global


_DNS_CACHE = {}  # host -> (expires_mono, is_safe_bool, error_or_none)
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE_TTL = 30.0
_DNS_CACHE_MAX = 512


def _assert_safe_hostname(hostname: str, label: str) -> None:
    host = (hostname or '').rstrip('.').lower()
    if not host:
        raise Exception(f"[{label}] URL host is missing.")
    if host in _LOCAL_HOSTS or host.endswith('.localhost'):
        raise Exception(f"[{label}] Private or local network URLs are not allowed.")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_blocked_ip_address(ip):
            raise Exception(f"[{label}] Private or local network URLs are not allowed.")
        return

    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(host)
        if cached is not None and cached[0] > now:
            if cached[1]:
                return
            raise Exception(f"[{label}] Private or local network URLs are not allowed.")

    try:
        addrinfo = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise Exception(f"[{label}] Could not resolve URL host.")
    if not addrinfo:
        raise Exception(f"[{label}] Could not resolve URL host.")
    safe = True
    for family, _, _, _, sockaddr in addrinfo:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        resolved = ipaddress.ip_address(sockaddr[0])
        if _is_blocked_ip_address(resolved):
            safe = False
            break
    with _DNS_CACHE_LOCK:
        if len(_DNS_CACHE) >= _DNS_CACHE_MAX:
            for k, (exp, _) in list(_DNS_CACHE.items()):
                if exp <= now:
                    _DNS_CACHE.pop(k, None)
            if len(_DNS_CACHE) >= _DNS_CACHE_MAX:
                _DNS_CACHE.pop(next(iter(_DNS_CACHE)), None)
        _DNS_CACHE[host] = (now + _DNS_CACHE_TTL, safe)
    if not safe:
        raise Exception(f"[{label}] Private or local network URLs are not allowed.")


def _validated_url_parts(url, *, allowed_schemes, bad_url_message, label):
    if not isinstance(url, str):
        raise Exception(bad_url_message)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise Exception(bad_url_message)
    try:
        parsed = urlparse(url)
        _ = parsed.port  # force port validation
    except ValueError:
        raise Exception(bad_url_message)
    authority = parsed.netloc
    if not authority or any(ch.isspace() or ch == '\\' for ch in authority):
        raise Exception(bad_url_message)
    if parsed.scheme.lower() not in allowed_schemes or not parsed.hostname:
        raise Exception(bad_url_message)
    if not ALLOW_PRIVATE_URLS:
        _assert_safe_hostname(parsed.hostname, label)
    return parsed


def _validate_request_url(url):
    """Only navigate to public http(s) URLs."""
    _validated_url_parts(
        url,
        allowed_schemes=_NAVIGABLE_SCHEMES,
        bad_url_message="[invalid_url] Only http and https URLs with a host are supported.",
        label='invalid_url',
    )


def _validate_proxy(proxy):
    """Only allow proxy URLs with a supported scheme and safe host."""
    if not proxy:
        return
    proxy_url = proxy.get('url') if isinstance(proxy, dict) else None
    if not proxy_url:
        raise Exception("[invalid_proxy] 'proxy.url' is mandatory when 'proxy' is used.")
    if 'username' in proxy or 'password' in proxy:
        if not all(isinstance(proxy.get(key), str) for key in ('username', 'password')):
            raise ValueError('[invalid_proxy] Provide both username and password as strings.')
    _validated_url_parts(
        proxy_url,
        allowed_schemes=_PROXY_SCHEMES,
        bad_url_message="[invalid_proxy] Only http, https, socks4 and socks5 proxies are supported.",
        label='invalid_proxy',
    )


def _remaining_browser_budget(deadline):
    remaining = deadline - time.monotonic()
    minimum = CHALLENGE_SOLVE_MARGIN + 1
    if remaining <= minimum:
        raise Exception("[busy] Request budget exhausted before browser work. "
                        f"More than {minimum} seconds must remain.")
    return int(remaining * 1000)


def _cmd_request_get(req: V1RequestBase) -> V1ResponseBase:
    deadline = time.monotonic() + int(req.maxTimeout or 60000) / 1000
    # do some validations
    if req.url is None:
        raise Exception("Request parameter 'url' is mandatory in 'request.get' command.")
    _validate_request_url(req.url)
    _validate_proxy(req.proxy)
    if req.postData is not None:
        raise Exception("Cannot use 'postData' when sending a GET request.")
    if req.returnRawHtml is not None:
        logging.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.download is not None:
        logging.warning("Request parameter 'download' was removed in FlareSolverr v2.")

    # Cookie cache: only an explicit, identity-free cookie-only GET may be
    # served from it.  A full GET always runs for real - cached cookies must
    # never stand in for the page the caller asked for.
    res = _cached_cookie_response(req)
    if res is not None:
        return res

    # Cheap no-browser probe (opt-in) and standalone cached clearance replay
    # (enabled by default). Never store credentialed replay bodies in the
    # anonymous response cache.
    if (HTTP_PROBE_FIRST or CLEARANCE_REPLAY) and _probe_allowed(req):
        lifecycle.mark('http_probe')
        if HTTP_PROBE_FIRST:
            cache_key = _response_cache_key(req)
            cached_response = _lookup_cached_response(req, count_metrics=True, cache_key=cache_key)
            if cached_response is not None:
                return cached_response
            probe_wait = min(HTTP_PROBE_TIMEOUT, max(0.0, int(req.maxTimeout or 60000) / 1000))
            with _probe_singleflight(cache_key, timeout=probe_wait) as acquired:
                cached_response = _lookup_cached_response(req, count_metrics=False, cache_key=cache_key)
                if cached_response is not None:
                    return cached_response
                if acquired:
                    probed = _probe_without_browser(req)
                    if probed is not None:
                        if not isinstance(probed, _CredentialedProbeResponse):
                            _cache_response(req, probed, cache_key=cache_key)
                        return probed
        elif CLEARANCE_REPLAY and _has_cached_cookies(req.url):
            replayed = _probe_without_browser(req)
            if replayed is not None and isinstance(replayed, _CredentialedProbeResponse):
                return replayed

    # One solve at a time per origin: concurrent requests for the same domain
    # queue here instead of each launching a browser.  A single monotonic
    # deadline budgets the lock wait, the solve semaphore and the solve
    # itself, so the total never exceeds the caller's maxTimeout.
    lifecycle.mark('origin_queue')
    with _origin_solve_lock(req.url, max(0.0, deadline - time.monotonic())):
        # The request that held the lock may just have filled the cache.
        res = _cached_cookie_response(req)
        if res is not None:
            return res
        had_cached_entry = _has_cached_cookies(req.url)
        req.maxTimeout = _remaining_browser_budget(deadline)
        challenge_res = _resolve_challenge(req, 'GET')

        # A cached entry that existed before this real solve is stale when
        # the origin had to be re-challenged or the solve failed to reuse it.
        # Pop it so the next request starts fresh; a successful anonymous
        # solve below will repopulate it (write gate unchanged).
        if had_cached_entry:
            solved_challenge_again = (
                challenge_res.status == STATUS_OK
                and challenge_res.message == 'Challenge solved!'
            )
            solve_failed = (
                challenge_res.status != STATUS_OK
                or not challenge_res.result
                or not (200 <= (challenge_res.result.status or 0) < 300)
            )
            if solved_challenge_again or solve_failed:
                _pop_cached_cookies(req.url)

        if _is_admitted_response_req(req):
            _resp_failed = (
                challenge_res.status != STATUS_OK
                or not challenge_res.result
                or not (200 <= (challenge_res.result.status or 0) < 300)
            )
            _resp_solved_again = (
                challenge_res.status == STATUS_OK
                and challenge_res.message == 'Challenge solved!'
            )
            if _resp_failed or _resp_solved_again:
                _pop_cached_response(req)

        # Populate the cache from anonymous, successful GETs only.
        if (challenge_res.status == STATUS_OK and challenge_res.result
                and 200 <= (challenge_res.result.status or 0) < 300
                and _cache_write_allowed(req)):
            _cache_cookies(req.url, challenge_res.result.cookies,
                           challenge_res.result.userAgent)

    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result
    return res


def _cmd_request_post(req: V1RequestBase) -> V1ResponseBase:
    deadline = time.monotonic() + int(req.maxTimeout or 60000) / 1000
    # do some validations
    if req.postData is None:
        raise Exception("Request parameter 'postData' is mandatory in 'request.post' command.")
    if not isinstance(req.postData, str):
        raise Exception("Request parameter 'postData' must be a string of form-encoded fields.")
    if req.url is None:
        raise Exception("Request parameter 'url' is mandatory in 'request.post' command.")
    _validate_request_url(req.url)
    _validate_proxy(req.proxy)
    if req.returnRawHtml is not None:
        logging.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.download is not None:
        logging.warning("Request parameter 'download' was removed in FlareSolverr v2.")

    # The cookie cache is GET-only.  A POST is state-changing and its
    # response usually carries the caller's own session, so it is never
    # served from the cache and never populates it.
    lifecycle.mark('origin_queue')
    with _origin_solve_lock(req.url, max(0.0, deadline - time.monotonic())):
        req.maxTimeout = _remaining_browser_budget(deadline)
        challenge_res = _resolve_challenge(req, 'POST')
    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result

    return res


def _cmd_sessions_create(req: V1RequestBase) -> V1ResponseBase:
    logging.debug("Creating new session...")

    deadline = time.monotonic() + int(req.maxTimeout or 60000) / 1000
    _validate_proxy(req.proxy)
    try:
        session, fresh = SESSIONS_STORAGE.create(session_id=req.session, proxy=req.proxy,
                                                 deadline=deadline)
    except (asyncio.TimeoutError, TimeoutError):
        raise Exception('[timeout] Session startup timed out.') from None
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
    lifecycle.mark('session_destroy')
    session_id = req.session
    deadline = time.monotonic() + int(req.maxTimeout or 60000) / 1000
    try:
        existed = SESSIONS_STORAGE.destroy(session_id, deadline=deadline)
    except (asyncio.TimeoutError, TimeoutError):
        raise Exception('[timeout] Session busy. No session was removed.') from None

    if not existed:
        raise Exception("The session doesn't exist.")

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "The session has been removed."
    })


def _resolve_challenge(req: V1RequestBase, method: str) -> ChallengeResolutionT:
    timeout = int(req.maxTimeout) / 1000
    # The request budget starts here: the semaphore acquire wait, the
    # browser startup and the solve itself share one monotonic budget.
    started = time.monotonic()

    # Concurrency cap: wait up to the request's own budget for a free solve slot.
    # This keeps a burst from launching N Chromes at once and starving them all
    # into timeouts; excess requests queue, and only give up if no slot frees in time.
    lifecycle.mark('capacity_queue')
    if _solve_semaphore is not None:
        elapsed = time.monotonic() - started
        acquire_timeout = max(0.0, min(timeout, timeout - elapsed))
        if not _solve_semaphore.acquire(timeout=acquire_timeout):
            raise Exception(
                '[busy] Solver at capacity (MAX_CONCURRENT_SOLVES=%d); no free slot '
                'within the request budget. Raise the cap or add CPU if this recurs.'
                % MAX_CONCURRENT_SOLVES)
    browser, tab = None, None
    try:
        with _cache_lock:
            _metrics['active_solves'] += 1
            if _metrics['active_solves'] > _metrics['peak_concurrent']:
                _metrics['peak_concurrent'] = _metrics['active_solves']

        def _remaining_budget():
            return timeout - (time.monotonic() - started)

        def _require_budget(step: str):
            remaining = _remaining_budget()
            if remaining <= 0:
                raise Exception(f'[busy] Request budget exhausted before {step}.')
            return remaining

        try:
            if req.session:
                session_id = req.session
                ttl = timedelta(minutes=req.session_ttl_minutes) if req.session_ttl_minutes else None
                # Lock order: origin lock (outer, held by cmd handlers) -> session lock.
                # Never acquire origin lock while holding session lock.
                # Loop closes the gap between get() and lock acquisition so
                # destroy()/TTL force_new cannot race a solve.
                while True:
                    lifecycle.mark('session_lookup')
                    _require_budget('acquiring session')
                    session, fresh = SESSIONS_STORAGE.get(session_id, ttl, deadline=started + timeout)
                    lifecycle.mark('session_lock')
                    remaining = _require_budget('acquiring session lock')
                    if not session.lock.acquire(timeout=remaining):
                        raise Exception('[busy] Request budget exhausted while waiting for session lock.')
                    current = SESSIONS_STORAGE.sessions.get(session_id)
                    if current is session:
                        break
                    session.lock.release()
                    # Session was replaced between get() and lock; retry.
                try:
                    if fresh:
                        logging.debug("new session created to perform the request")
                    else:
                        logging.debug("existing session is used to perform the request (lifetime=%s, ttl=%s)",
                                      str(session.lifetime()), str(ttl))
                    browser = session.browser
                    tab = session.tab
                    remaining = _require_budget('starting solve')
                    return utils.run_async(_evil_logic_async(req, browser, tab, method), timeout=remaining)
                finally:
                    session.last_used_at = time.monotonic()
                    session.lock.release()
            else:
                lifecycle.mark('browser_start')
                remaining = _require_budget('browser startup')
                browser, tab = utils.run_async(warm_browser.acquire(req.proxy), timeout=remaining)
                logging.debug('New browser instance created to perform the request')
                remaining = _require_budget('starting solve')
                return utils.run_async(_evil_logic_async(req, browser, tab, method), timeout=remaining)
        except (asyncio.TimeoutError, TimeoutError):
            raise Exception(f'Error solving the challenge. [timeout] Timeout after {timeout} seconds.')
        except Exception as e:
            raise Exception('Error solving the challenge. ' +
                            log_redact.redact_text(str(e)).replace('\n', '\\n'))
    finally:
        # Release the slot first: a cleanup error below must not leak it.
        with _cache_lock:
            _metrics['active_solves'] -= 1
        if _solve_semaphore is not None:
            _solve_semaphore.release()
        # Browser cleanup last, in its own try/except: close errors must
        # not prevent the slot release above.
        if browser is not None and not req.session:
            try:
                with lifecycle.cleanup():
                    # Any exception escaping the solve leaves the pooled Chrome
                    # in an unknown state: discard it instead of recycling it.
                    poisoned = sys.exc_info()[0] is not None
                    if not utils.run_async(warm_browser.release(browser, tab, poisoned)):
                        utils.run_async(utils.close_browser(browser))
            except Exception:
                logging.debug('A used browser instance could not be closed')


async def _turnstile_iframe_box_pierced(tab):
    """Find the Turnstile iframe through shadow roots.

    Engines with a frame tree expose the iframe element even inside a closed
    shadow root; CDP-only engines fall back to a pierced DOM.getDocument.
    Returns (x, y) of the checkbox or None.
    """
    try:
        frame_rect = getattr(tab, 'turnstile_iframe_rect', None)
        if frame_rect is not None:
            rect = await asyncio.wait_for(frame_rect(), timeout=2.0)
            if rect is not None:
                x, y, _, height = rect
                return x + 30, y + height / 2
    except Exception:
        pass
    try:
        root = await tab.send(cdp_dom.get_document(depth=-1, pierce=True))
        stack, iframe_id = [root], None
        while stack and iframe_id is None:
            node = stack.pop()
            if node.node_name == 'IFRAME':
                attrs = node.attributes or []
                pairs = dict(zip(attrs[0::2], attrs[1::2]))
                if 'challenges.cloudflare.com' in (pairs.get('src') or ''):
                    iframe_id = node.node_id
                    break
            stack.extend(node.children or [])
            for shadow in getattr(node, 'shadow_roots', None) or []:
                stack.append(shadow)
        if iframe_id is None:
            return None
        box = await tab.send(cdp_dom.get_box_model(node_id=iframe_id))
        quad = box.content
        xs, ys = quad[0::2], quad[1::2]
        return min(xs) + 30, (min(ys) + max(ys)) / 2
    except Exception:
        return None


async def _click_turnstile_checkbox_async(tab) -> bool:
    """Click the Turnstile checkbox by the iframe's on-screen position.

    The keyboard fallback below only works when focus happens to land inside
    the cross-origin widget; a mouse click at the checkbox is far more reliable.
    """
    try:
        win_geo = None
        x = y = None
        use_xdotool = bool(os.environ.get('DISPLAY') and shutil.which('xdotool'))
        # Prefer the real checkbox element inside the Turnstile frame: it
        # reaches closed-shadow-root and cross-origin widgets that page JS
        # queries cannot see, and clicks the control itself.
        checkbox_center = getattr(tab, 'turnstile_checkbox_center', None)
        if checkbox_center is not None:
            try:
                center = await asyncio.wait_for(checkbox_center(), timeout=1.5)
            except Exception:
                center = None
            if center:
                x = float(center[0]) + random.uniform(-2, 2)
                y = float(center[1]) + random.uniform(-1, 1)
        if x is None:
            # Wait for the Turnstile frame to attach to the frame tree, then
            # click the checkbox's expected position. The frame tree reaches
            # both plain and closed-shadow-root embeds; a document.querySelector
            # for the iframe never finds Cloudflare's shadow-root widget and is
            # a dead ~2s poll, so poll the frame tree directly instead.
            deadline = time.time() + 3.5
            while time.time() < deadline and x is None:
                box = await _turnstile_iframe_box_pierced(tab)
                if box:
                    x, y = box
                    break
                await asyncio.sleep(0.1)
            if x is None:
                return False
            x += random.uniform(-2, 2)
            y += random.uniform(-1, 1)
        # Only pay for window-geometry JS when we can actually use xdotool:
        # CDP-dispatched clicks need no window coordinates.
        if use_xdotool:
            try:
                raw_win = await tab.evaluate("""JSON.stringify({
                    sx: window.screenX, sy: window.screenY,
                    dx: window.outerWidth - window.innerWidth,
                    dy: window.outerHeight - window.innerHeight})""")
                win_geo = json.loads(raw_win) if raw_win else None
            except Exception:
                win_geo = None
        # Prefer a real OS-level click: CDP-dispatched clicks carry
        # iframe-relative screenX/screenY, which Turnstile treats as a bot
        # signal. xdotool sends real X11 events with true screen coordinates.
        if use_xdotool and win_geo:
            try:
                sx = int(float(win_geo['sx']) + float(win_geo['dx']) + x)
                sy = int(float(win_geo['sy']) + float(win_geo['dy']) + y)
                await asyncio.to_thread(
                    subprocess.run, ['xdotool', 'mousemove', str(sx), str(sy)],
                    timeout=3, capture_output=True, check=False)
                await asyncio.sleep(0.05)
                click_res = await asyncio.to_thread(
                    subprocess.run, ['xdotool', 'click', '1'],
                    timeout=3, capture_output=True, check=False)
                if click_res.returncode == 0:
                    return True
            except Exception:
                pass
        # Approach along a quadratic Bezier with a random control point instead
        # of teleporting the cursor onto the checkbox.
        start_x = x - random.uniform(40, 90)
        start_y = y + random.uniform(-25, 25)
        ctrl_x = (start_x + x) / 2 + random.uniform(-15, 15)
        ctrl_y = (start_y + y) / 2 + random.uniform(-20, 20)
        for step in range(1, 4):
            t = step / 3
            mx = (1 - t) ** 2 * start_x + 2 * (1 - t) * t * ctrl_x + t * t * x
            my = (1 - t) ** 2 * start_y + 2 * (1 - t) * t * ctrl_y + t * t * y
            await tab.send(cdp_input.dispatch_mouse_event(
                type_='mouseMoved', x=mx, y=my))
            await asyncio.sleep(0.02)
        await tab.send(cdp_input.dispatch_mouse_event(
            type_='mousePressed', x=x, y=y, button=cdp_input.MouseButton.LEFT, click_count=1))
        await tab.send(cdp_input.dispatch_mouse_event(
            type_='mouseReleased', x=x, y=y, button=cdp_input.MouseButton.LEFT, click_count=1))
        return True
    except Exception:
        return False


async def click_verify_async(tab, num_tabs: int = 1) -> bool:
    clicked = await _click_turnstile_checkbox_async(tab)
    if clicked:
        logging.debug("Cloudflare Turnstile checkbox clicked by mouse position.")
        return True
    else:
        try:
            logging.debug("Try to find the Cloudflare verify checkbox...")
            for _ in range(num_tabs):
                await tab.send(cdp_input.dispatch_key_event(
                    type_="keyDown", key="Tab", code="Tab",
                    windows_virtual_key_code=9, native_virtual_key_code=9
                ))
                await tab.send(cdp_input.dispatch_key_event(
                    type_="keyUp", key="Tab", code="Tab",
                    windows_virtual_key_code=9, native_virtual_key_code=9
                ))
                await asyncio.sleep(0.05)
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

    # Try to find and click the "Verify you are human" button. Keep this a
    # short, bounded probe: it only matches a legacy block page and must not
    # stall the Turnstile retry loop for two seconds when absent.
    try:
        logging.debug("Try to find the Cloudflare 'Verify you are human' button...")
        button = await asyncio.wait_for(
            tab.find("Verify you are human", best_match=True, timeout=0.5), timeout=0.6)
        if button:
            await asyncio.wait_for(button.click(), timeout=0.5)
            logging.debug("The Cloudflare 'Verify you are human' button found and clicked!")
    except Exception:
        logging.debug("The Cloudflare 'Verify you are human' button not found on the page.")

    return False


async def _read_turnstile_token(tab) -> str:
    return await tab.evaluate(
        "document.querySelector(\"input[name='cf-turnstile-response']\")?.value || ''"
    )


async def _submit_turnstile_owner_form_async(tab, deadline_mono=None, max_wait: float = 3.0,
                                             poll_interval: float = 0.15) -> str:
    """After token injection, let the widget callback proceed; else submit the owning form.

    Polls briefly (bounded by max_wait and deadline_mono, monotonic) for the page to
    proceed on its own (URL changed, or the cf-turnstile-response input detached/gone/
    cleared/consumed). If still stuck, submits only the form that CONTAINS that input
    (input.form or closest('form')) via requestSubmit() (primary, preserves page submit
    handlers) or a dispatched bubbling/cancelable submit event (fallback). Never submits
    an unrelated form; never submits when no owning form exists.
    Returns: 'proceeded' | 'submitted' | 'no-owner' | 'budget'.
    """
    try:
        initial_url = await tab.evaluate("window.location.href")
    except Exception:
        initial_url = ''

    wait_deadline = time.monotonic() + max_wait
    if deadline_mono is not None:
        wait_deadline = min(wait_deadline, deadline_mono)

    while True:
        if deadline_mono is not None and time.monotonic() >= deadline_mono:
            return 'budget'
        try:
            state = await tab.evaluate(r"""(() => {
                const el = document.querySelector("input[name='cf-turnstile-response']");
                if (!el) return JSON.stringify({present: false, attached: false, value: ''});
                return JSON.stringify({present: true, attached: !!el.isConnected, value: el.value || ''});
            })()""")
            info = json.loads(state) if state else {}
        except Exception:
            # Page/input no longer reachable (navigation/detach) -> proceeded.
            return 'proceeded'

        try:
            current_url = await tab.evaluate("window.location.href")
        except Exception:
            return 'proceeded'

        if current_url != initial_url:
            return 'proceeded'
        if not info.get('present') or not info.get('attached'):
            return 'proceeded'
        # Token was injected then cleared/consumed by the page's own handler.
        if not info.get('value'):
            return 'proceeded'

        if time.monotonic() >= wait_deadline:
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                return 'budget'
            break
        await asyncio.sleep(poll_interval)

    # Still stuck: submit only the owning form.
    if deadline_mono is not None and time.monotonic() >= deadline_mono:
        return 'budget'
    try:
        result = await tab.evaluate("""(() => {
            const el = document.querySelector("input[name='cf-turnstile-response']");
            if (!el) return 'no-input';
            const form = el.form || (el.closest ? el.closest('form') : null);
            if (!form) return 'no-owner';
            try {
                if (typeof form.requestSubmit === 'function') {
                    form.requestSubmit();
                    return 'submitted';
                }
            } catch (e) {
                // validation blocked or other error: fall through to submit event
            }
            try {
                const ev = new Event('submit', {bubbles: true, cancelable: true});
                const notCanceled = form.dispatchEvent(ev);
                return notCanceled ? 'submitted-event' : 'submit-canceled';
            } catch (e2) {
                return 'submit-failed';
            }
        })()""")
    except Exception:
        return 'no-owner'

    if result in ('submitted', 'submitted-event', 'submit-canceled'):
        return 'submitted'
    if result == 'no-input':
        return 'proceeded'
    # no-owner / submit-failed
    return 'no-owner'


def _turnstile_wait_js(wait_ms: int) -> str:
    """JS promise that resolves as soon as the Turnstile input holds a token.

    Polls the *live* DOM node every 200 ms and resolves with its value, or
    with '' after wait_ms.  Re-querying matters: widget frameworks (e.g.
    React demos) can replace the response input node, which would orphan a
    setter hook or observer attached to the original element.  No page
    properties are modified.
    """
    return """(() => new Promise((resolve) => {
        const read = () => {
            const el = document.querySelector("input[name='cf-turnstile-response']");
            return el ? (el.value || '') : '';
        };
        const initial = read();
        if (initial) return resolve(initial);
        const timer = setInterval(() => {
            const v = read();
            if (v) { clearInterval(timer); resolve(v); }
        }, 200);
        setTimeout(() => { clearInterval(timer); resolve(read()); }, %d);
    }))()""" % wait_ms


async def _get_turnstile_token_async(tab, tabs: int, url: str = '', deadline: float = None,
                                     use_cache: bool = True):
    """Click the Turnstile checkbox until a token appears or the deadline passes."""
    sitekey = await tab.evaluate(
        "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
        "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
    )
    cached = _turnstile_cache_get(sitekey, url) if use_cache else None
    if cached:
        logging.debug("Turnstile token served from cache")
        await tab.evaluate(
            "(() => { const el = document.querySelector(\"input[name='cf-turnstile-response']\");"
            " if (el) el.value = %s; })()"
            % json.dumps(cached))
        return cached

    current_value = await _read_turnstile_token(tab)
    verify_clicks = 0

    while True:
        budget_left = None if deadline is None else deadline - time.time()
        expired = budget_left is not None and budget_left <= 0
        if not expired and verify_clicks < 4:
            verify_clicks += 1
            try:
                if budget_left is None:
                    await click_verify_async(tab, num_tabs=tabs)
                else:
                    # Never let one click cycle run past the request budget;
                    # the outer maxTimeout would cancel us with an opaque
                    # timeout instead of the classified error below.
                    await asyncio.wait_for(click_verify_async(tab, num_tabs=tabs),
                                           timeout=budget_left)
            except asyncio.TimeoutError:
                expired = True

        # Wait for the widget to publish a token instead of reading once and
        # sleeping a fixed second: the promise resolves the moment the
        # response input changes, bounded by the remaining budget. Use a
        # progressive cap: 4s after click #1 (in case the widget was still
        # arming), 8s thereafter so we never hammer Turnstile.
        cap_ms = 4000 if verify_clicks == 1 else 8000
        wait_ms = cap_ms
        if deadline is not None:
            wait_ms = max(100, min(cap_ms, int((deadline - time.time()) * 1000)))
        token_value = await tab.evaluate(_turnstile_wait_js(wait_ms), await_promise=True)
        if token_value and token_value != current_value:
            logging.debug("Turnstile token acquired (%d chars)",
                           len(token_value or ""))
            if use_cache:
                _turnstile_cache_put(sitekey, url, token_value)
            return token_value

        if expired:
            raise Exception(
                "[turnstile_unsolved] Turnstile checkbox was clicked but no token was "
                "acquired within the time budget.")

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


async def _resolve_turnstile_captcha_async(req: V1RequestBase, browser, tab,
                                          deadline: float = None):
    turnstile_token = None
    allow_cache = _is_anonymous_request(req)

    # Try API-based solver first if configured
    solver = _get_captcha_solver()
    if solver.__class__.__name__ != 'NoOpSolver':
        try:
            sitekey = await tab.evaluate(
                "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
                "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
            )
            if sitekey:
                token = _turnstile_cache_get(sitekey, req.url) if allow_cache else None
                if token:
                    logging.debug("Turnstile token served from cache")
                else:
                    logging.info("Attempting API-based Turnstile solve")
                    token = await solver.solve_turnstile(sitekey, req.url)
                if token:
                    if allow_cache and req.postData is None and req.cmd != 'request.post':
                        _turnstile_cache_put(sitekey, req.url, token)
                    # Inject the token (json-encoded so any quote or
                    # backslash in it stays inside the JS string literal)
                    injected = await tab.evaluate(
                        "(() => { const el = document.querySelector(\"input[name='cf-turnstile-response']\");"
                        " if (!el) return false; el.value = %s; return true; })()"
                        % json.dumps(token)
                    )
                    if injected is False:
                        return None
                    deadline_mono = None
                    if deadline is not None:
                        deadline_mono = time.monotonic() + max(0.0, deadline - time.time())
                    outcome = await _submit_turnstile_owner_form_async(tab, deadline_mono=deadline_mono)
                    logging.debug("Turnstile owner form handoff: %s", outcome)
                    return token
        except Exception as e:
            logging.debug("API-based Turnstile solve failed: %s", type(e).__name__)

    # Fall back to click-based solving
    if req.tabs_till_verify is not None:
        logging.debug('Navigating to... %s in order to pass the turnstile challenge',
                     log_redact.redact_url(req.url))
        await _navigate(tab, req.url)
        try:
            await tab.send(cdp_page.bring_to_front())
        except Exception:
            pass

        turnstile_challenge_found = False
        # The widget script loads asynchronously; poll briefly instead of
        # checking once right after navigation.
        poll_deadline = time.time() + 10
        if deadline is not None:
            # Never poll past the request budget.
            poll_deadline = min(poll_deadline, deadline)
        while time.time() < poll_deadline and not turnstile_challenge_found:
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
            # The iframe/container can mount before the widget finishes its
            # interactive handshake; clicking too early is ignored. Focus the
            # tab and give the widget a short beat to arm before the first click.
            if deadline is None or time.time() + 0.8 < deadline:
                await asyncio.sleep(0.8)
            turnstile_token = await _get_turnstile_token_async(
                tab=tab, tabs=req.tabs_till_verify, url=req.url, deadline=deadline,
                use_cache=allow_cache)
        else:
            logging.debug('Turnstile challenge not found')

    return turnstile_token


_CLASSIFY_TURNSTILE_JS = (
    '(() => { for (const s of ["iframe[src*=\\"challenges.cloudflare.com\\"]",'
    ' "#turnstile-wrapper", ".cf-turnstile"]) '
    '{ try { if (document.querySelector(s)) return s; } catch (e) {} } return null; })()'
)


async def _classify_challenge(tab, page_title) -> str:
    """Best-effort label for the challenge currently on the page (diagnostics only,
    never used for the solved/not-solved decision)."""
    if page_title and page_title.strip().lower() == 'ddos-guard':
        return CHALLENGE_TYPE_DDOS_GUARD
    # A blocking Turnstile widget (iframe / wrapper) — not the response input,
    # which lingers after a solve. One evaluate avoids three sequential locator
    # lookups (each of which can wait for a detached/loading page).
    try:
        matched = await tab.evaluate(_CLASSIFY_TURNSTILE_JS)
        if matched:
            return CHALLENGE_TYPE_TURNSTILE
    except Exception:
        pass
    return CHALLENGE_TYPE_JS


_CHALLENGE_SELECTORS_JS = (
    '(() => { for (const s of ' + json.dumps(CHALLENGE_SELECTORS) + ') '
    '{ try { if (document.querySelector(s)) return s; } catch (e) {} } return null; })()'
)


async def _challenge_selector_match(tab):
    """First CHALLENGE_SELECTORS entry present in the tab's DOM, or None.

    Tries one JS evaluate first (1 IPC roundtrip instead of 14); falls back
    to sequential query_selector for fake/legacy tabs whose evaluate returns
    something other than a matching selector string or None.
    """
    try:
        matched = await tab.evaluate(_CHALLENGE_SELECTORS_JS)
        if matched is None or (isinstance(matched, str) and matched in CHALLENGE_SELECTORS):
            return matched
    except Exception:
        pass
    for selector in CHALLENGE_SELECTORS:
        try:
            if await tab.query_selector(selector):
                return selector
        except Exception:
            continue
    return None


async def _challenge_selectors_absent(tab) -> bool:
    """True when no CHALLENGE_SELECTORS element is present in the DOM."""
    return (await _challenge_selector_match(tab)) is None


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
    raise Exception("[js_timeout] JavaScript challenge did not clear before the deadline.")


async def _challenge_scripts_gone(tab) -> bool:
    """True when Cloudflare's challenge orchestration script has left the DOM.

    A cleared page drops the orchestrate script; a passive jsd probe script
    may remain, so it is excluded.  Non-Cloudflare challenge pages simply
    have none of these scripts.
    """
    return await tab.evaluate("""
        (() => {
            const bad = [...document.scripts].some(s => {
                const src = s.src || '';
                if (src.includes('jsd')) return false;
                return src.includes('challenge-platform') || src.includes('orchestrate');
            });
            return !bad;
        })()
    """)


_CHALLENGE_STATE_JS = r"""(() => JSON.stringify({
    title: String(document.title || ''),
    html: (document.documentElement ? String(document.documentElement.outerHTML || '') : '').slice(0, 32768),
}))()"""

_HTML_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)
_HTML_NOISE_BLOCK_RE = re.compile(
    r'<(template|noscript|style|textarea)\b[^>]*>.*?</\1\s*>', re.IGNORECASE | re.DOTALL)
_HTML_SCRIPT_BLOCK_RE = re.compile(
    r'<script\b[^>]*>.*?</script\s*>|<script\b[^>]*/>', re.IGNORECASE | re.DOTALL)
_ACTIVE_CHALLENGE_RESOURCE_RE = re.compile(
    r'(?:src|href)\s*=\s*["\'][^"\']*(?:orchestrate|challenge-platform|chl_page)[^"\']*["\']',
    re.IGNORECASE)
_CF_CHL_OPT_RE = re.compile(r'_cf_chl_opt\s*=\s*\{', re.IGNORECASE)
# Active interstitial DOM identifiers. A solved content page may still embed a
# Turnstile login widget (.cf-turnstile / turnstile/v0/api.js), so the generic
# widget markers are deliberately not on this list.
_ACTIVE_CHALLENGE_MARKERS = (
    'challenge-running', 'cf-challenge-running', 'turnstile-wrapper',
    'challenge-form', 'cf-error-details', 'challenge-stage',
    'challenge-spinner', 'cf-please-wait', 'challenge-body-text',
    'cf-browser-verification', 'trk_jschal_js', 'cf-error-overview',
)
_TELEMETRY_MARKERS = ('__cf$cv$params', 'jsd/main.js')
_SMALL_CHALLENGE_PAGE_BYTES = 3000
_SMALL_CHALLENGE_PHRASES = (
    'just a moment', 'checking your browser', 'attention required', 'ddos-guard',
)
_CHALLENGE_TITLES_LOWER = tuple(t.lower() for t in CHALLENGE_TITLES)
_CHALLENGE_TITLE_RE = re.compile(
    r'^(?:just a moment|please wait|checking your browser(?: before accessing .*)?'
    r'|attention required|verify you are human)[.!…]*(?:\s*[|-]\s*cloudflare)?$',
    re.IGNORECASE,
)
# Unconditional interstitial/block phrases (lifted from the Go solver's
# classifier): these always mark a challenge regardless of page size.
_UNCONDITIONAL_CHALLENGE_PHRASES = (
    'sorry, you have been blocked', 'you have been blocked', 'error 1020',
    'please complete the captcha', 'enable javascript and cookies to continue',
    'checking your browser', 'verify you are human',
)


def _html_is_challenge(title, html) -> bool:
    """Strict interstitial classifier over a document title and its HTML.

    Ignores comments, <template>/<noscript>/<style>/<textarea> blocks, and
    treats telemetry (__CF$cv$params, jsd/main.js) as a challenge signal only
    on a small stripped page. Active orchestration resources, inline
    _cf_chl_opt setup, and active challenge DOM markers always count.
    """
    title_text = (title or '').strip().lower()
    if title_text and (title_text in _CHALLENGE_TITLES_LOWER
                       or title_text.startswith('access denied')
                       or _CHALLENGE_TITLE_RE.match(title_text)):
        return True
    raw = html or ''
    if not raw:
        return False
    no_comments = _HTML_COMMENT_RE.sub(' ', raw)
    without_noise = _HTML_NOISE_BLOCK_RE.sub(' ', no_comments)
    for match in _ACTIVE_CHALLENGE_RESOURCE_RE.finditer(without_noise):
        if 'jsd' not in match.group(0).lower():
            return True
    if _CF_CHL_OPT_RE.search(without_noise):
        return True
    visible = _HTML_SCRIPT_BLOCK_RE.sub(' ', without_noise).lower()
    for phrase in _UNCONDITIONAL_CHALLENGE_PHRASES:
        if phrase in visible:
            return True
    for marker in _ACTIVE_CHALLENGE_MARKERS:
        if marker in visible:
            return True
    if len(visible) < _SMALL_CHALLENGE_PAGE_BYTES:
        flat = without_noise.lower()
        if any(m in flat for m in _TELEMETRY_MARKERS):
            return True
        if any(p in visible for p in _SMALL_CHALLENGE_PHRASES):
            return True
    return False


async def _page_is_challenge(tab) -> bool:
    """True when the current document still looks like a Cloudflare interstitial.

    One evaluate collects title + trimmed outerHTML; the strict classifier
    rejects comment/template/noscript noise and passive JSD telemetry on
    content pages, so a solved page is not misread as a challenge.
    """
    try:
        state = await tab.evaluate(_CHALLENGE_STATE_JS)
    except Exception:
        return False
    try:
        info = json.loads(state) if isinstance(state, str) else state
    except Exception:
        return False
    if not isinstance(info, dict):
        return False
    return _html_is_challenge(info.get('title'), info.get('html'))


async def _has_cf_clearance(browser, url: str, tab=None) -> bool:
    """True when the browser holds a live cf_clearance cookie for ``url``'s host.

    Cloudflare sets cf_clearance before the interstitial DOM fully unwinds,
    so its presence is an earlier solved signal than selectors disappearing.
    """
    try:
        host = (urlparse(url).hostname or '').lower()
        if not host:
            return False
        now = time.time()
        if tab is not None and hasattr(tab, 'get_cookies'):
            raw_cookies = await tab.get_cookies([url])
        else:
            try:
                raw_cookies = await browser.cookies.get_all([url])
            except TypeError:
                raw_cookies = await browser.cookies.get_all()
        for cookie in _filter_cookies_for_urls(raw_cookies, url):
            if (cookie.name or '').lower() != 'cf_clearance' or not cookie.value:
                continue
            raw_domain = (cookie.domain or '').lower()
            # Require an explicit, URL-applicable domain: an empty domain
            # cannot be attributed to this host.  A leading dot marks a
            # domain cookie (subdomains included); without it the cookie is
            # host-only and covers only its exact host.  If CDP strips the
            # dot, this merely skips the early exit - the normal solve path
            # still applies.
            if not raw_domain:
                continue
            domain_cookie = raw_domain.startswith('.')
            domain = raw_domain.lstrip('.')
            if host != domain and not (domain_cookie and host.endswith('.' + domain)):
                continue
            expires = cookie.expires
            if isinstance(expires, (int, float)) and expires > 0 and expires < now:
                continue
            return True
    except Exception:
        return False
    return False


async def _navigate(tab, url):
    # Tab.get reattaches to the target, leaving Fetch paused on the old
    # connection. Keep one CDP session for the tab's entire lifetime.
    if '_navigation_enabled' not in vars(tab):
        return await tab.get(url)
    ready = asyncio.Event()
    submitted = not url.startswith('data:')

    def on_frame(event):
        nonlocal submitted
        if not event.frame.parent_id and not event.frame.url.startswith('data:'):
            submitted = True

    def on_ready(event):
        if submitted:
            ready.set()

    tab.add_handler(cdp_page.FrameNavigated, on_frame)
    tab.add_handler(cdp_page.DomContentEventFired, on_ready)
    tab._blocked_wake = ready.set
    try:
        previous_status = vars(tab).get('_document_status')
        tab._document_status = None
        lifecycle.mark('navigation')
        _, loader, error, *_ = await tab.send(cdp_page.navigate(url))
        if vars(tab).get('_blocked_document'):
            raise Exception('[invalid_url] Browser navigation blocked by URL policy.')
        if error:
            raise Exception('Browser navigation failed.')
        if loader:
            lifecycle.mark('document_ready')
            await ready.wait()
            if vars(tab).get('_blocked_document'):
                raise Exception('[invalid_url] Browser navigation blocked by URL policy.')
        elif tab._document_status is None:
            # Same-document fragment navigation has no new HTTP response.
            tab._document_status = previous_status
    finally:
        tab._blocked_wake = None
        tab.remove_handler(cdp_page.FrameNavigated, on_frame)
        tab.remove_handler(cdp_page.DomContentEventFired, on_ready)
    lifecycle.mark('page_processing')


def _try_validate_cached_url(url):
    """Fast-path URL policy check without thread hopping.

    Returns True (safe), False (blocked), or None (uncached DNS lookup needed).
    """
    if not isinstance(url, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return False
    authority = parsed.netloc
    if not authority or any(ch.isspace() or ch == '\\' for ch in authority):
        return False
    if parsed.scheme.lower() not in _NAVIGABLE_SCHEMES or not parsed.hostname:
        return False
    if ALLOW_PRIVATE_URLS:
        return True
    host = parsed.hostname.rstrip('.').lower()
    if not host or host in _LOCAL_HOSTS or host.endswith('.localhost'):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return not _is_blocked_ip_address(ip)
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(host)
        if cached is not None and cached[0] > now:
            return bool(cached[1])
    return None


def _websocket_url_for_validation(url):
    """Map ws/wss onto http/https so the shared URL policy applies to sockets."""
    if isinstance(url, str):
        lowered = url.lower()
        if lowered.startswith('wss://'):
            return 'https://' + url[6:]
        if lowered.startswith('ws://'):
            return 'http://' + url[5:]
    return url


async def _guard_browser_requests(tab):
    """Keep interception active between session requests, including late navigations."""
    if '_navigation_enabled' not in vars(tab):
        await tab.send(cdp_page.enable())
        await tab.send(cdp_network.enable())
        tab._main_frame = (await tab.send(cdp_page.get_frame_tree())).frame.id_

        def remember_status(event):
            # Ignore iframes, assets and the synthetic POST form document.
            if (event.frame_id == tab._main_frame
                    and event.type_ == cdp_network.ResourceType.DOCUMENT
                    and event.response.url.startswith(('http://', 'https://'))):
                tab._document_status = int(event.response.status)

        tab.add_handler(cdp_network.ResponseReceived, remember_status)
        tab._navigation_enabled = True
    if ALLOW_PRIVATE_URLS:
        return
    async def _is_allowed(url):
        verdict = _try_validate_cached_url(url)
        if verdict is True:
            return True
        if verdict is False:
            return False
        try:
            await asyncio.to_thread(_validate_request_url, url)
            return True
        except Exception:
            return False

    if '_request_guard' not in vars(tab):
        async def check(event):
            allowed = await _is_allowed(event.request.url)
            if not allowed:
                if (event.resource_type == cdp_network.ResourceType.DOCUMENT
                        and event.frame_id == tab._main_frame):
                    tab._blocked_document = True
                    wake = getattr(tab, '_blocked_wake', None)
                    if callable(wake):
                        wake()
                command = cdp_fetch.fail_request(event.request_id, cdp_network.ErrorReason.BLOCKED_BY_CLIENT)
            else:
                command = cdp_fetch.continue_request(event.request_id)
            try:
                await tab.send(command)
            except Exception:
                logging.debug('Intercepted request ended before dispatch')

        tab.add_handler(cdp_fetch.RequestPaused, check)
        try:
            await tab.send(cdp_network.set_bypass_service_worker(True))
            await tab.send(cdp_fetch.enable())
        except BaseException:
            tab.remove_handler(cdp_fetch.RequestPaused, check)
            raise
        tab._request_guard = check
    if '_ws_request_guard' not in vars(tab):
        async def check_ws(event):
            if await _is_allowed(_websocket_url_for_validation(getattr(event, 'url', ''))):
                command = cdp_fetch.continue_request(event.request_id)
            else:
                command = cdp_fetch.fail_request(
                    event.request_id, cdp_network.ErrorReason.BLOCKED_BY_CLIENT)
            try:
                await tab.send(command)
            except Exception:
                logging.debug('WebSocket request ended before dispatch')

        tab.add_handler(cdp_network.WebSocketCreated, check_ws)
        try:
            await tab.send(cdp_fetch.enable())
        except BaseException:
            with contextlib.suppress(Exception):
                tab.remove_handler(cdp_network.WebSocketCreated, check_ws)
            raise
        tab._ws_request_guard = check_ws
    tab._blocked_document = False


_CHALLENGE_HTML_MARKERS = (
    'just a moment', 'cf-challenge', 'challenge-platform', 'challenges.cloudflare.com',
    'ddos-guard', 'cf-browser-verification', 'turnstile', 'attention required',
    'checking your browser', 'cf-error-details', '_cf_chl_opt',
)


async def _wait_page_ready(tab, deadline, max_wait=2.0):
    """Short bounded wait for initial page load before challenge checks.

    Polls document.title and a stripped HTML scan (comments/template/noscript/
    style removed) in one evaluate to cut CDP round-trips. Ends on complete, or
    when page length is stable for 2 rounds at 0.1s. Capped by max_wait and the
    remaining solve deadline. Never hangs; detach/eval errors are swallowed.
    """
    try:
        limit = min(max_wait, max(0.0, float(deadline) - time.monotonic()))
    except Exception:
        limit = max_wait
    if limit <= 0:
        return
    end = time.monotonic() + limit
    stable_rounds = 0
    last_len = None
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        try:
            state = await asyncio.wait_for(tab.evaluate(r"""(() => {
                const rs = String(document.readyState || '');
                const title = String(document.title || '');
                const raw = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
                const strip = (html) => html.slice(0, 32768)
                    .replace(/<!--[\s\S]*?-->/g, ' ')
                    .replace(/<(script|style|noscript|template)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
                    .replace(/<(script|style|noscript|template)\b[^>]*\/>/gi, ' ');
                const s = strip(raw).toLowerCase();
                const markers = ['just a moment','cf-challenge','challenge-platform','challenges.cloudflare.com','ddos-guard','cf-browser-verification','turnstile','attention required','checking your browser','cf-error-details','_cf_chl_opt'];
                const titleLow = title.toLowerCase();
                const hasMarker = markers.some(m => s.includes(m) || titleLow.includes(m));
                return JSON.stringify({rs, title, len: raw.length, hasMarker});
            })()"""), timeout=1.5)
        except Exception:
            return
        # Back-compat: fake/legacy tabs may return a plain readyState string.
        if isinstance(state, str) and not state.lstrip().startswith('{'):
            if state.lower() == 'complete':
                return
            stable_rounds = 0
            last_len = None
        else:
            try:
                info = json.loads(state) if isinstance(state, str) else (state or {})
            except Exception:
                info = {}
            rs = str((info or {}).get('rs') or '').lower()
            if rs == 'complete':
                return
            cur_len = (info or {}).get('len')
            if isinstance(cur_len, (int, float)) and cur_len == last_len:
                stable_rounds += 1
                if stable_rounds >= 2:
                    return
            else:
                stable_rounds = 0
                last_len = cur_len if isinstance(cur_len, (int, float)) else last_len
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        try:
            await asyncio.sleep(min(0.1, remaining))
        except Exception:
            return


def _is_target_detached_error(error) -> bool:
    """True when the CDP/Playwright target navigated away under an evaluate call."""
    msg = str(error).lower()
    return (
        'navigated or closed' in msg
        or 'most likely because of a navigation' in msg
    )


async def _wait_document_complete(tab, deadline, max_wait=2.0):
    """Bounded wait for the post-solve document to finish loading.

    Cloudflare's interstitial can hand off to the final HTTP 200 document whose
    title and cf_clearance are already visible while the HTML body is still
    streaming. Capturing page.content() at that moment returns a head-only
    fragment, so wait until readyState is complete and the document size is
    stable before snapshotting.
    """
    try:
        limit = min(max_wait, max(0.0, float(deadline) - time.monotonic()))
    except Exception:
        limit = max_wait
    if limit <= 0:
        return
    end = time.monotonic() + limit
    stable_rounds = 0
    last_len = None
    while time.monotonic() < end:
        try:
            state = await asyncio.wait_for(tab.evaluate(r"""(() => {
                const rs = String(document.readyState || '').toLowerCase();
                const raw = document.documentElement
                    ? String(document.documentElement.outerHTML || '') : '';
                return JSON.stringify({rs, len: raw.length});
            })()"""), timeout=1.5)
            info = json.loads(state) if isinstance(state, str) else (state or {})
        except Exception:
            info = {}
        rs = str((info or {}).get('rs') or '').lower()
        cur_len = (info or {}).get('len')
        if rs == 'complete':
            if isinstance(cur_len, (int, float)) and cur_len == last_len:
                stable_rounds += 1
                if stable_rounds >= 1:
                    return
            else:
                stable_rounds = 0
                last_len = cur_len if isinstance(cur_len, (int, float)) else last_len
        else:
            stable_rounds = 0
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        try:
            await asyncio.sleep(min(0.1, remaining))
        except Exception:
            return


_INSPECT_PAGE_JS = (
    '(() => {'
    ' const title = String(document.title || "");'
    ' const titleLow = title.toLowerCase();'
    ' let denied = false;'
    ' for (const s of ' + json.dumps(ACCESS_DENIED_SELECTORS) + ') {'
    '   try { if (document.querySelector(s)) { denied = true; break; } } catch (e) {}'
    ' }'
    ' let chalSel = null;'
    ' for (const s of ' + json.dumps(CHALLENGE_SELECTORS) + ') {'
    '   try { if (document.querySelector(s)) { chalSel = s; break; } } catch (e) {}'
    ' }'
    ' const isChal = chalSel !== null || ' + json.dumps([t.lower() for t in CHALLENGE_TITLES]) + '.includes(titleLow);'
    ' const isDenied = denied || ' + json.dumps(ACCESS_DENIED_TITLES) + '.some(t => title.startsWith(t));'
    ' const out = {title, denied, chalSel, url: String(location.href || ""), ua: String(navigator.userAgent || "")};'
    ' if (!isChal && !isDenied && %s) {'
    '   const dt = document.doctype ? new XMLSerializer().serializeToString(document.doctype) : "";'
    '   out.html = dt + (document.documentElement ? document.documentElement.outerHTML : "");'
    ' }'
    ' return JSON.stringify(out);'
    '})()'
)
_INSPECT_PAGE_WITH_HTML_JS = _INSPECT_PAGE_JS % 'true'
_INSPECT_PAGE_NO_HTML_JS = _INSPECT_PAGE_JS % 'false'


async def _evil_logic_async(req: V1RequestBase, browser, tab, method: str) -> ChallengeResolutionT:
    request_start = time.time()
    res = ChallengeResolutionT({})
    res.status = STATUS_OK
    res.message = ""
    lifecycle.mark('tab_setup')
    await _guard_browser_requests(tab)

    # Optionally block resources like images/css/fonts using CDP
    disable_media = utils.get_config_disable_media()
    if req.disableMedia is not None:
        disable_media = req.disableMedia
    if bool(disable_media) != bool(vars(tab).get('_media_blocked')):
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
            await tab.send(cdp_network.set_blocked_ur_ls(urls=block_urls if disable_media else []))
            tab._media_blocked = bool(disable_media)
        except Exception:
            logging.debug("Network.setBlockedURLs failed or unsupported")

    # Seed cookies before navigation. A replayed POST can repeat side effects.
    if req.cookies:
        cookie_params = [
            CookieParam(name=cookie['name'], value=cookie['value'],
                        url=req.url, domain=cookie.get('domain') or None,
                        path=cookie.get('path') or '/')
            for cookie in req.cookies
        ]
        await tab.send(cdp_storage.set_cookies(cookie_params))

    # Navigate to the page
    lifecycle.mark('navigation')
    logging.debug("Navigating to... %s", log_redact.redact_url(req.url))
    turnstile_token = None
    # Backstop for direct callers: command handlers already validated
    # req.url (populating the DNS cache), but never navigate unvalidated.
    await asyncio.to_thread(_validate_request_url, req.url)

    if method == "POST":
        await _post_request_async(req, tab)
    else:
        if req.tabs_till_verify is None:
            await _navigate(tab, req.url)
        else:
            turnstile_token = await _resolve_turnstile_captcha_async(
                req, browser, tab,
                deadline=request_start + int(req.maxTimeout or 60000) / 1000
                - CHALLENGE_SOLVE_MARGIN)

    # Wait for the page
    lifecycle.mark('page_processing')
    if vars(tab).get('_blocked_document'):
        raise Exception('[invalid_url] Browser navigation blocked by URL policy.')
    if utils.get_config_log_html():
        log_html = True
    else:
        log_html = False
    want_html = not req.returnOnlyCookies and not (req.waitInSeconds and req.waitInSeconds > 0)
    raw_snap = None
    fast_snap = None
    try:
        raw_snap = await tab.evaluate(_INSPECT_PAGE_WITH_HTML_JS if want_html else _INSPECT_PAGE_NO_HTML_JS)
        if isinstance(raw_snap, str) and raw_snap.startswith('{'):
            parsed_snap = json.loads(raw_snap)
            if isinstance(parsed_snap, dict) and 'title' in parsed_snap and 'chalSel' in parsed_snap:
                fast_snap = parsed_snap
    except Exception:
        fast_snap = None

    if fast_snap is not None:
        if log_html and 'html' in fast_snap:
            logging.debug(f"Response HTML:\n{fast_snap['html']}")
        page_title = fast_snap.get('title') or ''
        for title in ACCESS_DENIED_TITLES:
            if page_title and page_title.startswith(title):
                raise Exception('[ip_banned] Cloudflare has blocked this request. '
                                'Probably your IP is banned for this site, check in your web browser.')
        if fast_snap.get('denied'):
            raise Exception('Cloudflare has blocked this request. '
                            'Probably your IP is banned for this site, check in your web browser.')
        challenge_found = False
        for title in CHALLENGE_TITLES:
            if page_title and title.lower() == page_title.lower():
                challenge_found = True
                logging.info("Challenge detected. Title found")
                break
        if not challenge_found and fast_snap.get('chalSel') is not None:
            challenge_found = True
            logging.info("Challenge detected. Selector found: " + str(fast_snap['chalSel']))
    else:
        if log_html:
            page_source = await tab.get_content()
            logging.debug(f"Response HTML:\n{page_source}")
        if isinstance(raw_snap, str) and not raw_snap.startswith('{'):
            page_title = raw_snap
        else:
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
                logging.info("Challenge detected. Title found")
                break
        if not challenge_found:
            # Find challenge by selectors
            found_selector = await _challenge_selector_match(tab)
            if found_selector is not None:
                challenge_found = True
                logging.info("Challenge detected. Selector found: " + found_selector)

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
        last_click_at = 0.0
        verify_clicks = 0
        first_click_pending = True
        # Snapshot any pre-existing clearance: only a cookie minted during
        # this solve may serve as the clearance exit signal below.
        clearance_at_start = await _has_cf_clearance(browser, req.url, tab=tab)
        clearance_persist_since = None
        stale_clearance_reload_done = False
        last_clearance_check = 0.0
        await _wait_page_ready(tab, deadline, max_wait=1.0)
        while True:
            attempt += 1

            # Read title once per iteration for Turnstile, clearance, and block checks.
            try:
                current_title = await asyncio.wait_for(
                    tab.evaluate("document.title"), timeout=1.0)
                title_is_challenge = any(
                    title.lower() == (current_title or '').lower() for title in CHALLENGE_TITLES)
                if any((current_title or '').startswith(t) for t in ACCESS_DENIED_TITLES):
                    raise Exception('[ip_banned] Cloudflare has blocked this request. '
                                    'Probably your IP is banned for this site, check in your web browser.')
            except Exception as e:
                if '[ip_banned]' in str(e):
                    raise
                current_title = ''
                title_is_challenge = True

            # An embedded Turnstile widget keeps its iframe after solving, so
            # the "selectors gone" test below can never clear it.  A token in
            # the response input is the actual solved signal - but only once
            # the interstitial title is gone: a cached or injected token must
            # not turn an unsolved page into a success.  Checked before the
            # deadline so a token acquired on the last cycle still counts.
            if challenge_type == CHALLENGE_TYPE_TURNSTILE:
                try:
                    token_value = await _read_turnstile_token(tab)
                except Exception:
                    token_value = ''
                if token_value and not title_is_challenge:
                    turnstile_token = token_value
                    logging.info("Turnstile token detected in the page (%d chars)",
                                 len(token_value))
                    break

            # A live cf_clearance cookie for this host also means Cloudflare
            # let us through, even while interstitial DOM remnants linger.
            # The challenge title must be gone: in a reused session a stale
            # clearance from an earlier solve must not fake success here.
            if not title_is_challenge and not clearance_at_start \
                    and await _has_cf_clearance(browser, req.url, tab=tab):
                logging.info("cf_clearance cookie present; challenge cleared")
                break
            # Stale-clearance recovery (GET only): if clearance is present but
            # the challenge page persists ~5s, reload the tab ONCE within the
            # existing deadline (never extend it) and continue. A cookie
            # round-trip every poll is needless: re-check at most every 2s.
            if not title_is_challenge or method == 'POST':
                clearance_persist_since = None
            elif time.monotonic() - last_clearance_check >= 2.0:
                last_clearance_check = time.monotonic()
                try:
                    has_clearance = await _has_cf_clearance(browser, req.url, tab=tab)
                except Exception:
                    has_clearance = False
                if has_clearance:
                    if clearance_persist_since is None:
                        clearance_persist_since = time.monotonic()
                    elif (not stale_clearance_reload_done
                          and time.monotonic() - clearance_persist_since >= 5.0
                          and time.time() < deadline):
                        stale_clearance_reload_done = True
                        clearance_persist_since = None
                        logging.debug("cf_clearance present but challenge persists; reloading once")
                        try:
                            await _navigate(tab, req.url)
                            await _wait_page_ready(tab, deadline, max_wait=1.0)
                        except Exception:
                            pass
                        continue
                else:
                    clearance_persist_since = None

            # Timed out without clearing -> raise a specific, tagged reason
            if time.time() >= deadline:
                try:
                    final_title = await asyncio.wait_for(
                        tab.evaluate("document.title"), timeout=1.0)
                    final_type = await _classify_challenge(tab, final_title)
                except Exception as e:
                    if not _is_target_detached_error(e):
                        raise
                    final_type = challenge_type
                _raise_unsolved(final_type, has_solver)

            logging.debug("Waiting for challenge to be solved (attempt %d, type=%s)...", attempt, challenge_type)

            # Poll briskly early so cleared interstitials return promptly
            # while still keeping click rate limiting below.
            await asyncio.sleep(0.1 if attempt <= 12 else 0.3)

            # Check if title has changed
            try:
                current_title = await asyncio.wait_for(
                    tab.evaluate("document.title"), timeout=1.0)
            except asyncio.TimeoutError:
                await asyncio.sleep(0.1)
                continue
            except Exception as e:
                if not _is_target_detached_error(e):
                    raise
                # The target navigated mid-poll; re-read the new document.
                await asyncio.sleep(0.15)
                continue
            title_changed = True
            for title in CHALLENGE_TITLES:
                if current_title and title.lower() == current_title.lower():
                    title_changed = False
                    break

            if title_changed:
                # Check if selectors have disappeared
                try:
                    selectors_gone = await _challenge_selectors_absent(tab)
                    if selectors_gone and await _challenge_scripts_gone(tab):
                        # Clearance grace: selectors/scripts gone but cf_clearance
                        # may not be minted yet. Wait up to 5s (capped by remaining
                        # budget) for it before declaring solved. Only wait when
                        # clearance was not already present before this solve.
                        if not clearance_at_start:
                            grace_end = min(time.monotonic() + 5.0,
                                            time.monotonic() + max(0.0, deadline - time.time()))
                            while not await _has_cf_clearance(browser, req.url, tab=tab):
                                if time.monotonic() >= grace_end or time.time() >= deadline:
                                    break
                                try:
                                    await asyncio.sleep(min(0.1, grace_end - time.monotonic()))
                                except Exception:
                                    break
                        break
                except Exception as e:
                    if not _is_target_detached_error(e):
                        raise
                    await asyncio.sleep(0.15)
                    continue

            # Click verify if stuck, with a 4s first retry cooldown and 8s
            # thereafter (up to 4 clicks per solve) so we never interrupt an
            # in-flight verification.
            now = time.time()
            cooldown = 3 if verify_clicks == 1 else 6
            if verify_clicks >= 4:
                logging.debug("Skipping verify click (click budget spent)")
            elif now - last_click_at >= cooldown:
                # Never let one click cycle run past the solve deadline into the outer maxTimeout.
                try:
                    if first_click_pending:
                        # The widget iframe mounts a beat after the challenge
                        # title; clicking before it arms is ignored and then
                        # the cooldown delays the effective retry. Wait once.
                        first_click_pending = False
                        arm_wait = min(0.8, max(0.0, deadline - time.time()))
                        if arm_wait > 0:
                            await asyncio.sleep(arm_wait)
                    did_click = await asyncio.wait_for(
                        click_verify_async(tab),
                        timeout=max(0.1, deadline - time.time()))
                    if did_click:
                        # Stamp completion time, not the pre-click `now`: a slow
                        # click must not let the next iteration click again
                        # immediately and waste the widget's solve time.
                        last_click_at = time.time()
                        verify_clicks += 1
                    else:
                        # No iframe yet: retry quickly without burning the 4-click budget.
                        last_click_at = time.time() - max(0, cooldown - 0.5)
                except asyncio.TimeoutError:
                    last_click_at = now
                    logging.debug("Verify click cycle cut short by the deadline")
            else:
                logging.debug("Skipping verify click (rate limit)")

            # Check for Turnstile and try API solve
            if attempt % 3 == 0 and has_solver:
                try:
                    sitekey = await tab.evaluate(
                        "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
                        "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
                    )
                    if sitekey:
                        allow_cache = _is_anonymous_request(req) and method != 'POST' and req.postData is None
                        token = _turnstile_cache_get(sitekey, req.url) if allow_cache else None
                        if token:
                            logging.debug("Turnstile token served from cache")
                        else:
                            token = await solver.solve_turnstile(sitekey, req.url)
                        if token:
                            if allow_cache:
                                _turnstile_cache_put(sitekey, req.url, token)
                            await tab.evaluate(
                                "(() => { const el = document.querySelector(\"input[name='cf-turnstile-response']\");"
                                " if (el) el.value = %s; })()"
                                % json.dumps(token)
                            )
                            deadline_mono = time.monotonic() + max(0.0, deadline - time.time())
                            outcome = await _submit_turnstile_owner_form_async(tab, deadline_mono=deadline_mono)
                            logging.debug("Turnstile owner form handoff: %s", outcome)
                            turnstile_token = token
                except Exception:
                    pass

        # The interstitial normally finishes by navigating itself to the real
        # page. Only wait briefly and re-navigate if it is still on a challenge
        # document (skipping the redundant load saves ~2-3s). Never re-navigate
        # after acquiring an embedded Turnstile token, or the widget resets.
        logging.debug("Waiting for redirect")
        if method != 'POST' and not (challenge_type == CHALLENGE_TYPE_TURNSTILE and turnstile_token):
            still_challenge = await _page_is_challenge(tab)
            if still_challenge:
                settle_deadline = time.monotonic() + min(0.2, max(0.0, deadline - time.time()))
                while time.monotonic() < settle_deadline:
                    await asyncio.sleep(0.05)
                    still_challenge = await _page_is_challenge(tab)
                    if not still_challenge:
                        break
            if still_challenge:
                try:
                    await _navigate(tab, req.url)
                except Exception as e:
                    logging.debug("Post-solve re-navigation failed (%s); validating current page",
                                  type(e).__name__)
                still_challenge = await _page_is_challenge(tab)
            # Never report success for a renewed interstitial: the caller
            # would cache its cookies and trust an unsolved page.
            if still_challenge:
                try:
                    final_title = await tab.evaluate("document.title")
                except Exception:
                    final_title = ''
                final_type = await _classify_challenge(tab, final_title)
                _raise_unsolved(final_type, has_solver)

        await _wait_document_complete(tab, deadline, max_wait=1.0)

        # Post-solve wait
        if SOLVE_WAIT > 0:
            logging.debug("Post-solve wait: %d seconds", SOLVE_WAIT)
            await asyncio.sleep(SOLVE_WAIT)

        logging.info("Challenge solved! (type=%s)", challenge_type)
        res.message = "Challenge solved!"
    else:
        logging.info("Challenge not detected!")
        res.message = "Challenge not detected!"

    if not req.returnOnlyCookies and req.waitInSeconds and req.waitInSeconds > 0:
        lifecycle.mark('requested_wait')
        await asyncio.sleep(req.waitInSeconds)

    lifecycle.mark('response')
    challenge_res = ChallengeResolutionResultT({})
    use_fast_snap = (fast_snap is not None and not challenge_found
                     and not (not req.returnOnlyCookies and req.waitInSeconds and req.waitInSeconds > 0))
    if use_fast_snap and fast_snap.get('url'):
        challenge_res.url = fast_snap['url']
    else:
        challenge_res.url = await tab.evaluate("window.location.href")
    if not ALLOW_PRIVATE_URLS and (vars(tab).get('_blocked_document') or
                                   not challenge_res.url.startswith(('http://', 'https://'))):
        raise Exception('[invalid_url] Browser did not reach an allowed document.')
    challenge_res.status = tab._document_status
    if challenge_res.status is None:
        raise Exception('Browser did not receive an HTTP document.')

    # Get cookies
    try:
        if hasattr(tab, 'get_cookies'):
            cookie_urls = [req.url] if challenge_res.url == req.url else [req.url, challenge_res.url]
            raw_cookies = await tab.get_cookies(cookie_urls)
        else:
            raw_cookies = await browser.cookies.get_all()
        all_cookies = _filter_cookies_for_urls(
            raw_cookies,
            req.url,
            challenge_res.url,
        )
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
        logging.debug("Error getting cookies: %s", type(e).__name__)
        challenge_res.cookies = []

    if use_fast_snap and fast_snap.get('ua'):
        challenge_res.userAgent = fast_snap['ua']
        try:
            tab._cached_ua = fast_snap['ua']
        except Exception:
            pass
    elif getattr(tab, '_cached_ua', None):
        challenge_res.userAgent = tab._cached_ua
    else:
        try:
            challenge_res.userAgent = await tab.evaluate('navigator.userAgent')
            tab._cached_ua = challenge_res.userAgent
        except Exception:
            challenge_res.userAgent = utils.get_user_agent()
    challenge_res.turnstile_token = turnstile_token

    if not req.returnOnlyCookies:
        challenge_res.headers = {}
        if use_fast_snap and 'html' in fast_snap:
            challenge_res.response = fast_snap['html']
        else:
            challenge_res.response = await tab.get_content()

    if req.returnScreenshot:
        lifecycle.mark('screenshot')
        try:
            challenge_res.screenshot = await tab.send(cdp_page.capture_screenshot())
        except Exception as e:
            logging.debug("Error taking screenshot: %s", type(e).__name__)
            challenge_res.screenshot = None

    res.result = challenge_res
    return res


def _build_post_form_html(req: V1RequestBase) -> str:
    """Decode form data once. Chrome applies the wire encoding on submission."""
    fields = parse_qsl((req.postData or '').removeprefix('?'), keep_blank_values=True)
    inputs = ''.join(
        f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'
        for name, value in fields
    )
    # Calling the prototype also works when an input is named "submit".
    html_content = f"""
        <!DOCTYPE html>
        <html>
        <body>
            <form id="hackForm" action="{escape(req.url or '')}" method="POST">{inputs}</form>
            <script>HTMLFormElement.prototype.submit.call(document.getElementById('hackForm'));</script>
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
    await _navigate(tab, _post_data_url(req))
