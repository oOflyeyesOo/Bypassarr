import asyncio
import contextlib
import copy
import ipaddress
import json
import logging
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from datetime import timedelta
from html import escape
from urllib.parse import parse_qsl, quote, urlparse

import nodriver.cdp.dom as cdp_dom
import nodriver.cdp.emulation as cdp_emulation
import nodriver.cdp.fetch as cdp_fetch
import nodriver.cdp.input_ as cdp_input
import nodriver.cdp.network as cdp_network
import nodriver.cdp.page as cdp_page
import nodriver.cdp.storage as cdp_storage
from nodriver.cdp.network import CookieParam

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
    # Never include input[name='cf-turnstile-response'] here: querying it via
    # page JS while a managed Turnstile challenge is verifying aborts the
    # verification.  Challenge presence is detected via the iframe / wrapper /
    # .cf-turnstile selectors instead; token reads are gated behind the title
    # check in _evil_logic_async (_read_turnstile_token, line ~3664).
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

# Turnstile click pacing. Managed challenges reject an immediate click before
# the widget has settled and recycle the widget if retried too quickly; wait
# for the first click, then leave verification ample time to finish. When the
# widget's interactiveBegin postMessage is available it gates the first click
# exactly; the fallback covers pages where that event is unavailable.
TURNSTILE_CLICK_FIRST_DELAY = 5.0
TURNSTILE_INTERACTIVE_FALLBACK_DELAY = 12.0
TURNSTILE_INTERACTIVE_RETRY_DELAY = 1.2
TURNSTILE_CLICK_RETRY_DELAY = 3.8
TURNSTILE_CLICK_ABSENT_DELAY = 0.5
TURNSTILE_CLICK_MAX = 4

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
TURNSTILE_CACHE_MAX_ENTRIES = int(os.environ.get('TURNSTILE_CACHE_MAX_ENTRIES', '256'))
_turnstile_tokens = OrderedDict()  # { (sitekey, origin): (token, expires_at) }


def _origin_of(url: str) -> str:
    try:
        p = urlparse(url or '')
        return f'{p.scheme}://{p.netloc}' if p.scheme and p.netloc else (url or '')
    except Exception:
        return url or ''


def _turnstile_cache_key(sitekey: str, url: str):
    origin, _host = _origin_and_host(url)
    if origin is None:
        origin = _origin_of(url)
    return (sitekey, origin)


def _turnstile_cache_get(sitekey: str, url: str, req=None):
    if not sitekey:
        return None
    if req is not None and not _is_anonymous_request(req):
        return None
    key = _turnstile_cache_key(sitekey, url)
    now = time.monotonic()
    with _cache_lock:
        entry = _turnstile_tokens.get(key)
        if entry is None:
            return None
        token, expires_at = entry
        if now >= expires_at:
            _turnstile_tokens.pop(key, None)
            return None
        # LRU refresh
        _turnstile_tokens.move_to_end(key)
        return token


def _turnstile_cache_put(sitekey: str, url: str, token: str, req=None):
    if not sitekey or not token:
        return
    if req is not None and not _is_anonymous_request(req):
        return
    key = _turnstile_cache_key(sitekey, url)
    now = time.monotonic()
    with _cache_lock:
        # evict expired first
        expired = [k for k, (_tok, exp) in list(_turnstile_tokens.items()) if now >= exp]
        for k in expired:
            _turnstile_tokens.pop(k, None)
        if key in _turnstile_tokens:
            _turnstile_tokens.pop(key, None)
        _turnstile_tokens[key] = (token, now + TURNSTILE_CACHE_TTL)
        max_entries = int(globals().get('TURNSTILE_CACHE_MAX_ENTRIES', 256) or 256)
        while len(_turnstile_tokens) > max_entries:
            _turnstile_tokens.popitem(last=False)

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
    import re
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
            elif '(cached)' in low or 'cached clearance' in low:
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
            'response_cache_hits': int(_metrics.get('response_cache_hits', 0) or 0),
            'response_cache_misses': int(_metrics.get('response_cache_misses', 0) or 0),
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
        domain = str(cookie.get('domain') or '').lower().lstrip('.')
        if not domain:
            continue
        if host == domain or host.endswith('.' + domain):
            out.append(cookie)
    return out


def _cookie_path_matches(cookie_path, request_path):
    """RFC 6265 path-match used when replaying a cached cookie."""
    path = cookie_path if isinstance(cookie_path, str) and cookie_path.startswith('/') else '/'
    req_path = request_path if isinstance(request_path, str) and request_path.startswith('/') else '/'
    if req_path == path:
        return True
    if not req_path.startswith(path):
        return False
    return path.endswith('/') or (len(req_path) > len(path) and req_path[len(path)] == '/')


def _cookie_expired(cookie, now=None):
    """True if a cached cookie has a concrete expiry in the past."""
    if not isinstance(cookie, dict):
        return True
    expires = cookie.get('expires')
    if expires in (None, '', -1, 0, '-1'):
        return False
    try:
        expires_at = float(expires)
    except (TypeError, ValueError):
        return True
    if expires_at != expires_at:
        return True
    if expires_at <= 0:
        return False
    return expires_at <= (time.time() if now is None else now)


def _cached_cookie_header(url, cookies, now=None, origin=None):
    """Build a Cookie header for url from cached cf_clearance cookies only."""
    if not isinstance(cookies, list):
        return ''
    try:
        parts = urlparse(url)
        scheme = (parts.scheme or '').lower()
        host = (parts.hostname or '').lower()
        parts.port
    except Exception:
        return ''
    if scheme not in ('http', 'https') or not host:
        return ''
    if origin is not None:
        url_origin, _ = _origin_and_host(url)
        if not url_origin or url_origin != origin:
            return ''
    request_path = parts.path or '/'
    if not request_path.startswith('/'):
        request_path = '/'
    now_ts = time.time() if now is None else now
    pairs = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get('name')
        value = cookie.get('value')
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if str(name).lower() != 'cf_clearance':
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f or ch in ';=' for ch in name):
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f or ch == ';' for ch in value):
            continue
        if not _cookie_applies_to_host(cookie, host):
            continue
        if cookie.get('secure') and scheme != 'https':
            continue
        if not _cookie_path_matches(cookie.get('path'), request_path):
            continue
        if _cookie_expired(cookie, now_ts):
            continue
        pairs.append(f'{name}={value}')
    return '; '.join(pairs)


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


def _has_cached_cookies(url):
    """Cheap existence check (no deepcopy). Pops expired entries."""
    origin, host = _origin_and_host(url)
    if origin is None:
        return False
    with _cache_lock:
        entry = cookie_cache.get(origin)
        if entry and time.monotonic() - entry['timestamp'] < CACHE_TTL:
            return True
        if entry is not None:
            cookie_cache.pop(origin, None)
    return False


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

def _pop_cached_cookies(url, expected_timestamp=None):
    """Remove a cached entry for url's origin, if any. No-op when uncached.

    When ``expected_timestamp`` is given, only remove the entry if it is still
    the same one the caller observed; a concurrent solve may have replaced it.
    """
    origin, _ = _origin_and_host(url)
    if origin is None:
        return
    removed = False
    with _cache_lock:
        entry = cookie_cache.get(origin)
        if entry is not None and (
                expected_timestamp is None
                or entry.get('timestamp') == expected_timestamp):
            cookie_cache.pop(origin, None)
            removed = True
    if removed:
        _save_cookie_cache_to_disk()



COOKIE_CACHE_FILE = os.environ.get('COOKIE_CACHE_FILE', '').strip() or None
_COOKIE_CACHE_FILE_LOCK = threading.Lock()


def _cookie_cache_file_path():
    return globals().get('COOKIE_CACHE_FILE', None) or None


def _save_cookie_cache_to_disk():
    path = _cookie_cache_file_path()
    if not path:
        return
    # Snapshot under cache lock, then write atomically outside.
    with _cache_lock:
        now_wall = time.time()
        now_mono = time.monotonic()
        items = []
        for origin, entry in cookie_cache.items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get('timestamp')
            try:
                age = now_mono - float(ts)
            except Exception:
                continue
            if age < 0 or age >= CACHE_TTL:
                continue
            cookies = _cookies_for_host(entry.get('cookies') or [], entry.get('host') or _origin_and_host(origin)[1])
            if not cookies:
                continue
            items.append({
                'origin': origin,
                'host': entry.get('host') or _origin_and_host(origin)[1],
                'cookies': copy.deepcopy(cookies),
                'user_agent': entry.get('user_agent'),
                'expires_at': now_wall + (CACHE_TTL - age),
            })
    payload = {'version': 1, 'entries': items}
    tmp = path + '.tmp'
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with _COOKIE_CACHE_FILE_LOCK:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(payload, f)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.replace(tmp, path)
            except Exception:
                # Windows fallback
                if os.path.exists(path):
                    os.remove(path)
                os.replace(tmp, path)
            try:
                if os.name == 'posix':
                    os.chmod(path, 0o600)
            except Exception:
                pass
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _load_cookie_cache_from_disk():
    path = _cookie_cache_file_path()
    if not path:
        return
    try:
        with open(path, 'r', encoding='utf-8') as f:
            payload = json.load(f)
    except Exception:
        return
    entries = payload.get('entries') if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return
    now_wall = time.time()
    now_mono = time.monotonic()
    loaded = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        origin = item.get('origin')
        host = item.get('host')
        expires_at = item.get('expires_at')
        cookies = item.get('cookies')
        ua = item.get('user_agent')
        if not isinstance(origin, str) or not isinstance(host, str):
            continue
        try:
            expires_at = float(expires_at)
        except Exception:
            continue
        remaining = expires_at - now_wall
        if remaining <= 0 or remaining > CACHE_TTL + 60:
            continue
        scoped = _cookies_for_host(cookies if isinstance(cookies, list) else [], host)
        if not scoped:
            continue
        # Revalidate origin is usable and matches host normalization.
        norm_origin, norm_host = _origin_and_host(origin)
        if norm_origin is None:
            continue
        loaded[norm_origin] = {
            'cookies': copy.deepcopy(scoped),
            'user_agent': ua,
            'timestamp': now_mono - (CACHE_TTL - remaining),
            'host': norm_host or host,
        }
    if not loaded:
        return
    with _cache_lock:
        for origin, entry in loaded.items():
            existing = cookie_cache.get(origin)
            if existing is None or float(existing.get('timestamp', 0)) < float(entry.get('timestamp', 0)):
                cookie_cache[origin] = entry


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
            'timestamp': time.monotonic(),
            'host': host,
        }
    _save_cookie_cache_to_disk()


# Per-origin solve locks.
#
# Concurrent requests for one origin queue here instead of each launching a
# browser; a request that waited re-checks the cookie cache before solving.
# The MAX_CONCURRENT_SOLVES semaphore still bounds solves across origins.
_origin_locks = {}  # origin -> [lock, participants]
_origin_locks_guard = threading.Lock()

# Bounded HTTP response cache (anonymous GET probe results only).
#
# Populated exclusively from a successful no-browser probe result in
# _cmd_request_get; browser-solved, POST and identity-bearing responses
# are never stored. Keys are ('resp', 'GET', normalized_url,
# proxy_identity, user_agent); only admitted requests (see
# _is_admitted_req) may read or write. Expiry is monotonic with lazy
# pop, both per-entry and total sizes are capped, and eviction is LRU
# (least-recently-used first, tracked by _response_cache_lru).

# Singleflight for concurrent HTTP probe misses (same cache key).
_probe_inflight = {}
_probe_inflight_lock = threading.Lock()
MAX_RESPONSE_CACHE_ENTRIES = int(os.environ.get('MAX_RESPONSE_CACHE_ENTRIES', '256'))
MAX_RESPONSE_CACHE_BODY_BYTES = int(os.environ.get('MAX_RESPONSE_CACHE_BODY_BYTES', str(3 * 1024 * 1024)))
MAX_RESPONSE_CACHE_TOTAL_BYTES = int(os.environ.get('MAX_RESPONSE_CACHE_TOTAL_BYTES', str(64 * 1024 * 1024)))
RESPONSE_CACHE_TTL = int(os.environ.get('RESPONSE_CACHE_TTL', '1740'))

_response_cache = OrderedDict()
response_cache = _response_cache
_response_cache_lock = threading.Lock()
# Back-compat alias: LRU order is tracked by the OrderedDict itself.
_response_cache_lru = _response_cache
_response_cache_total_bytes = 0
_metrics.setdefault('response_cache_hits', 0)
_metrics.setdefault('response_cache_misses', 0)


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
    if getter is None or (getattr(getter, '__module__', None) == 'utils' and getattr(getter, '__name__', None) == 'get_user_agent'):
        return 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    try:
        ua = getter()
    except Exception:
        return 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    return ua or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'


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
    if isinstance(proxy, dict):
        if proxy.get('url'):
            return str(proxy.get('url'))
        try:
            return tuple(sorted((str(k), str(v)) for k, v in proxy.items()))
        except Exception:
            return str(proxy)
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


def _is_admitted_req(req) -> bool:
    if isinstance(req, str):
        return bool(req)
    def field(name):
        if isinstance(req, dict):
            return req.get(name)
        return getattr(req, name, None)
    if field('session') or field('proxy') or field('cookies') or field('headers') or field('userAgent'):
        return False
    if field('returnScreenshot') or field('returnOnlyCookies'):
        return False
    if field('waitInSeconds') is not None:
        return False
    if field('tabs_till_verify') is not None:
        return False
    if field('cmd') == 'request.post':
        return False
    if field('postData') is not None:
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
                value = item.get('value', '')
                if name:
                    out[str(name).lower()] = str(value)
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                out[str(item[0]).lower()] = str(item[1])
            elif isinstance(item, str) and ':' in item:
                name, value = item.split(':', 1)
                out[name.strip().lower()] = value.strip()
        return out
    return out


def _headers_to_list(headers):
    if headers is None:
        return []
    if isinstance(headers, (list, tuple)):
        out = []
        for item in headers:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                name = item.get('name') or item.get('key') or ''
                out.append('%s: %s' % (name, item.get('value', '')))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                out.append('%s: %s' % (item[0], item[1]))
            else:
                out.append(str(item))
        return out
    if isinstance(headers, dict):
        return ['%s: %s' % (k, v) for k, v in headers.items()]
    return [str(headers)]


def _challenge_marker_status(status, body, headers) -> bool:
    headers_dict = _headers_to_dict(headers)
    if isinstance(body, (bytes, bytearray)):
        body_text = bytes(body).decode('utf-8', 'replace')
    else:
        body_text = body or ''
    if not isinstance(body_text, str):
        body_text = str(body_text)
    if 'challenge' in str(headers_dict.get('cf-mitigated', '')).lower():
        return True
    looks = globals().get('_looks_like_challenge')
    if callable(looks):
        try:
            return bool(looks(status, body_text, headers_dict))
        except Exception:
            pass
    markers = globals().get('_PROBE_CHALLENGE_MARKERS') or (
        'just a moment', 'challenge-platform', 'cf-challenge', '_cf_chl_opt',
        'checking your browser', 'attention required', 'cf-error-details')
    lower = body_text[:200000].lower()
    if any(marker in lower for marker in markers):
        return True
    if status in (403, 429, 503) and 'cloudflare' in str(headers_dict.get('server', '')).lower():
        return True
    try:
        return int(status) >= 400
    except Exception:
        return False


def _entry_fields(entry):
    fields = {'body': '', 'status': None, 'headers': None, 'cookies': None,
              'url': None, 'user_agent': None, 'timestamp': None}
    if entry is None:
        return fields
    if isinstance(entry, dict):
        nested = entry.get('solution') if entry.get('solution') is not None else entry.get('result')
        if nested is not None and 'body' not in entry and 'response' not in entry:
            return _entry_fields(nested)
        fields['body'] = entry.get('body', entry.get('response', '')) or ''
        fields['status'] = entry.get('status')
        fields['headers'] = entry.get('headers')
        fields['cookies'] = entry.get('cookies')
        fields['url'] = entry.get('final_url') or entry.get('url')
        fields['user_agent'] = entry.get('user_agent') or entry.get('userAgent')
        fields['timestamp'] = entry.get('timestamp')
        return fields
    if isinstance(entry, (list, tuple)):
        # Probe fetch tuple: (status, body, headers, final_url, cookies).
        if len(entry) >= 1:
            fields['status'] = entry[0]
        if len(entry) >= 2:
            fields['body'] = entry[1] or ''
        if len(entry) >= 3:
            fields['headers'] = entry[2]
        if len(entry) >= 4:
            fields['url'] = entry[3]
        if len(entry) >= 5:
            fields['cookies'] = entry[4]
        return fields
    solution = getattr(entry, 'solution', None)
    if solution is not None:
        return _entry_fields(solution)
    result = getattr(entry, 'result', None)
    if result is not None and (getattr(result, 'response', None) is not None or getattr(result, 'body', None) is not None):
        return _entry_fields(result)
    fields['body'] = getattr(entry, 'body', None) or getattr(entry, 'response', '') or ''
    status = getattr(entry, 'status', None)
    fields['status'] = None if isinstance(status, str) and status in ('ok', 'error') else status
    fields['headers'] = getattr(entry, 'headers', None)
    fields['cookies'] = getattr(entry, 'cookies', None)
    fields['url'] = getattr(entry, 'final_url', None) or getattr(entry, 'url', None)
    fields['user_agent'] = getattr(entry, 'user_agent', None) or getattr(entry, 'userAgent', None)
    fields['timestamp'] = getattr(entry, 'timestamp', None)
    return fields


def _entry_size(entry) -> int:
    if entry is None:
        return 0
    if isinstance(entry, int):
        return int(entry)
    fields = _entry_fields(entry)
    body = fields.get('body') or ''
    if isinstance(body, (bytes, bytearray)):
        size = len(body)
    elif isinstance(body, str):
        size = len(body.encode('utf-8', 'replace'))
    else:
        size = len(str(body).encode('utf-8', 'replace'))
    headers = fields.get('headers')
    if isinstance(headers, dict):
        try:
            size += len(json.dumps(headers, default=str, sort_keys=True).encode('utf-8', 'replace'))
        except Exception:
            size += len(str(headers).encode('utf-8', 'replace'))
    elif headers:
        try:
            size += sum(len(str(h).encode('utf-8', 'replace')) for h in headers)
        except TypeError:
            size += len(str(headers).encode('utf-8', 'replace'))
    cookies = fields.get('cookies')
    if cookies:
        try:
            size += len(json.dumps(cookies, default=str, sort_keys=True).encode('utf-8', 'replace'))
        except Exception:
            size += len(str(cookies).encode('utf-8', 'replace'))
    return int(size)


def _response_cache_entry_size(entry) -> int:
    try:
        return int((entry or {}).get('size') or _entry_size(entry))
    except Exception:
        try:
            return _entry_size(entry)
        except Exception:
            return 0


def _response_cache_account_removed_locked(key):
    global _response_cache_total_bytes
    # caller removes from OrderedDict; we just keep bytes sane.
    # (Actual byte decrement happens where we have the entry.)
    _response_cache_total_bytes = max(0, int(_response_cache_total_bytes))


def _response_cache_pop_locked(key):
    global _response_cache_total_bytes
    entry = _response_cache.pop(key, None)
    if entry is not None:
        _response_cache_total_bytes = max(0, int(_response_cache_total_bytes) - _response_cache_entry_size(entry))
    return entry


def _response_cache_set_locked(key, entry):
    global _response_cache_total_bytes
    if key in _response_cache:
        old = _response_cache.pop(key)
        _response_cache_total_bytes = max(0, int(_response_cache_total_bytes) - _response_cache_entry_size(old))
    _response_cache[key] = entry
    _response_cache_total_bytes += _response_cache_entry_size(entry)


def _response_cache_sync_locked():
    """Compatibility shim: recompute bytes only when needed (legacy callers)."""
    global _response_cache_total_bytes
    total = 0
    for cached_entry in _response_cache.values():
        try:
            total += _response_cache_entry_size(cached_entry)
        except Exception:
            pass
    _response_cache_total_bytes = int(total)
    return _response_cache_total_bytes


def _is_cacheable_response_url(url) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if (parsed.scheme or '').lower() not in ('http', 'https') or not parsed.hostname:
        return False
    origin, _host = _origin_and_host(url)
    return origin is not None


def _cache_control_disallows_storage(headers_dict):
    # Conservative: do not store responses with explicit no-store/private/no-cache.
    cc = str((headers_dict or {}).get('cache-control', '') or '').lower()
    if not cc:
        return False
    for token in ('no-store', 'private', 'no-cache'):
        if token in cc:
            return True
    return False


def _vary_disallows_storage(headers_dict):
    vary = (headers_dict or {}).get('vary')
    if vary is None:
        return False
    # Normalize to string tokens.
    if isinstance(vary, (list, tuple)):
        raw = ','.join(str(v) for v in vary)
    else:
        raw = str(vary)
    raw = raw.strip()
    if not raw:
        return False
    if raw == '*':
        return True
    tokens = [t.strip().lower() for t in raw.split(',') if t.strip()]
    if not tokens:
        return False
    # Only allow Accept-Encoding variance.
    return any(t != 'accept-encoding' for t in tokens)


def _cache_response(req, probe_result, *args, **kwargs):
    explicit_ua = kwargs.get('user_agent') or kwargs.get('userAgent')
    if args and isinstance(args[0], str):
        explicit_ua = args[0]
    if not isinstance(req, str) and not _is_admitted_req(req):
        return None
    fields = _entry_fields(probe_result)
    body = fields.get('body') or ''
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode('utf-8', 'replace')
    elif not isinstance(body, str):
        body = str(body)
    if not body:
        return None
    status = fields.get('status')
    if isinstance(status, str) and status in ('ok', 'error'):
        status = None
    try:
        status_code = int(status) if status is not None else 200
    except Exception:
        return None
    if status_code != 200:
        return None
    if isinstance(req, str):
        request_url = req
    elif isinstance(req, dict):
        request_url = req.get('url') or fields.get('url')
    else:
        request_url = getattr(req, 'url', None) or fields.get('url')
    final_url = fields.get('url') or request_url
    if not _is_cacheable_response_url(request_url):
        return None
    if final_url and not _is_cacheable_response_url(final_url):
        return None
    if _challenge_marker_status(status_code, body, fields.get('headers')):
        return None
    body_bytes = len(body.encode('utf-8', 'replace'))
    if body_bytes > _response_cache_cap('MAX_RESPONSE_CACHE_BODY_BYTES', 3 * 1024 * 1024):
        return None
    headers_dict = _headers_to_dict(fields.get('headers'))
    # Privacy: never cache responses that set cookies or forbid storage.
    if headers_dict.get('set-cookie'):
        return None
    if fields.get('cookies'):
        return None
    if _cache_control_disallows_storage(headers_dict):
        return None
    if _vary_disallows_storage(headers_dict):
        return None
    content_type = str(headers_dict.get('content-type', '')).lower().split(';', 1)[0].strip()
    if content_type:
        if content_type not in ('text/html', 'application/xhtml+xml'):
            return None
    else:
        sniff = body.lstrip()[:2048].lower()
        if not sniff.startswith('<'):
            return None
    user_agent = explicit_ua or fields.get('user_agent') or _response_cache_ua(req)
    now = time.monotonic()
    ttl = _response_cache_ttl()
    entry = {
        'body': body,
        'response': body,
        'headers': copy.deepcopy(fields.get('headers')) if fields.get('headers') is not None else [],
        # Never store or replay cookies from cached probe responses.
        'cookies': [],
        'user_agent': user_agent,
        'userAgent': user_agent,
        'url': final_url,
        'final_url': final_url,
        'status': status_code,
        'timestamp': now,
        'expires_at': now + ttl,
        'size': 0,
    }
    entry['size'] = _entry_size(entry)
    max_total = _response_cache_cap('MAX_RESPONSE_CACHE_TOTAL_BYTES', 64 * 1024 * 1024)
    if max_total <= 0 or _response_cache_cap('MAX_RESPONSE_CACHE_ENTRIES', 256) <= 0:
        return None
    if entry['size'] > max_total:
        return None
    if explicit_ua:
        key = ('resp', 'GET', _normalize_response_url(request_url), _response_cache_proxy_identity(req), explicit_ua)
    else:
        try:
            key = _response_cache_key(req)
        except Exception:
            key = ('resp', 'GET', _normalize_response_url(request_url), _response_cache_proxy_identity(req), user_agent)
    with _response_cache_lock:
        _response_cache_set_locked(key, entry)
        max_entries = _response_cache_cap('MAX_RESPONSE_CACHE_ENTRIES', 256)
        while _response_cache and (len(_response_cache) > max_entries or _response_cache_total_bytes > max_total):
            oldest = next(iter(_response_cache), None)
            if oldest is None:
                break
            _response_cache_pop_locked(oldest)
    return None


def _lookup_cached_response(req, count_metrics):
    if isinstance(req, str):
        request_url = req
    elif isinstance(req, dict):
        request_url = req.get('url')
    else:
        request_url = getattr(req, 'url', None)
    if not isinstance(req, str) and not _is_admitted_req(req):
        return None
    if not request_url or _origin_and_host(request_url)[0] is None:
        return None
    try:
        key = _response_cache_key(req)
    except Exception:
        return None
    ttl = _response_cache_ttl()
    with _response_cache_lock:
        entry = _response_cache.get(key)
        if entry is None:
            if count_metrics:
                _metrics['response_cache_misses'] = int(_metrics.get('response_cache_misses', 0) or 0) + 1
            return None
        fields = _entry_fields(entry)
        timestamp = fields.get('timestamp')
        if timestamp is None and isinstance(entry, dict):
            timestamp = entry.get('timestamp')
        expired = False
        if timestamp is not None:
            try:
                expired = (time.monotonic() - float(timestamp)) >= ttl
            except Exception:
                expired = False
        if expired:
            _response_cache_pop_locked(key)
            if count_metrics:
                _metrics['response_cache_misses'] = int(_metrics.get('response_cache_misses', 0) or 0) + 1
            return None
        # O(1) LRU refresh
        try:
            _response_cache.move_to_end(key)
        except Exception:
            pass
        if count_metrics:
            _metrics['response_cache_hits'] = int(_metrics.get('response_cache_hits', 0) or 0) + 1
        body = fields.get('body') or ''
        if isinstance(body, (bytes, bytearray)):
            body = bytes(body).decode('utf-8', 'replace')
        status = fields.get('status')
        try:
            status_code = int(status) if status is not None and not (isinstance(status, str) and status in ('ok', 'error')) else 200
        except Exception:
            status_code = 200
        stored_ua = fields.get('user_agent')
        solution = ChallengeResolutionResultT({})
        solution.url = fields.get('url') or request_url
        solution.status = status_code
        solution.headers = copy.deepcopy(_headers_to_list(fields.get('headers')))
        solution.response = body
        # Never replay cookies from cached probe responses.
        solution.cookies = []
        solution.userAgent = stored_ua or ''
        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = 'Challenge not detected! (cached response)'
        res.solution = solution
        return res


def _get_cached_response(req) -> V1ResponseBase:
    return _lookup_cached_response(req, True)


def _peek_cached_response(req):
    return _lookup_cached_response(req, False)


def _pop_cached_response(req) -> None:
    if isinstance(req, (list, tuple)) and len(req) == 5 and req and req[0] == 'resp':
        candidate_keys = [tuple(req)]
        norm_url = req[2]
        proxy_identity = req[3]
    else:
        candidate_keys = []
        try:
            candidate_keys.append(_response_cache_key(req))
        except Exception:
            pass
        if isinstance(req, str):
            raw_url = req
        elif isinstance(req, dict):
            raw_url = req.get('url')
        else:
            raw_url = getattr(req, 'url', None)
        norm_url = _normalize_response_url(raw_url)
        proxy_identity = _response_cache_proxy_identity(req)
    with _response_cache_lock:
        popped = False
        for key in candidate_keys:
            if key in _response_cache:
                _response_cache_pop_locked(key)
                popped = True
        if not popped:
            for key in list(_response_cache.keys()):
                if isinstance(key, tuple) and len(key) >= 4 and key[2] == norm_url and key[3] == proxy_identity:
                    _response_cache_pop_locked(key)
    return None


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


def test_browser_installation():
    logging.info("Testing web browser installation...")
    logging.info("Platform: " + platform.platform())

    chrome_exe_path = utils.get_chrome_exe_path()
    if chrome_exe_path is None:
        logging.warning("Chrome / Chromium path not detected, the browser engine will attempt auto-detection.")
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


def readiness_status() -> dict:
    """Readiness snapshot for /ready. Must not launch a browser."""
    try:
        from warm_browser import _warm_pool, enabled as warm_enabled, target_size as warm_target_size, ready_count as warm_ready_count
    except Exception:
        warm_enabled = (lambda: False)
        warm_target_size = (lambda: 0)
        warm_ready_count = (lambda: 0)

    loop_running = False
    try:
        loop = utils.get_running_loop()
        loop_running = bool(loop is not None and getattr(loop, 'is_running', lambda: False)())
    except Exception:
        loop_running = False

    with _cache_lock:
        active_solves = int(_metrics.get('active_solves', 0) or 0)

    try:
        wp_enabled = bool(warm_enabled())
    except Exception:
        wp_enabled = False
    try:
        wp_target = int(warm_target_size())
    except Exception:
        wp_target = 0
    try:
        wp_ready = int(warm_ready_count())
    except Exception:
        wp_ready = 0

    ready = bool(loop_running)
    return {
        'ready': ready,
        'event_loop_running': bool(loop_running),
        'active_solves': active_solves,
        'max_concurrent_solves': int(MAX_CONCURRENT_SOLVES),
        'warm_pool': {
            'enabled': wp_enabled,
            'target': wp_target,
            'ready': wp_ready,
        },
    }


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

_PROBE_CHALLENGE_MARKERS = (
    'just a moment',
    'challenge-platform',
    'cf-challenge',
    '_cf_chl_opt',
    'checking your browser',
    'checking if the site connection is secure',
    'attention required',
    'cf-error-details',
    'cf-browser-verification',
    'ddos-guard',
    'enable javascript and cookies to continue',
)

# Phrases that can also appear on legitimate pages: only treat these as an
# interstitial when they appear in the title or in Cloudflare-served HTML.
_PROBE_GENERIC_CHALLENGE_MARKERS = (
    'verify you are human',
    'please wait',
    'sorry, you have been blocked',
    'you have been blocked',
    'error 1020',
)


def _probe_allowed(req: V1RequestBase) -> bool:
    return not (req.session or req.proxy or req.cookies or req.headers
                or req.userAgent or req.returnOnlyCookies or req.returnScreenshot
                or req.waitInSeconds is not None or req.tabs_till_verify is not None)


_SPA_ROOT_RE = re.compile(
    r'(<div[^>]+id=["\'](?:root|app|__next|__nuxt)["\']|<app-root\b|data-reactroot\b)',
    re.I,
)
_BODY_RE = re.compile(r'<body[^>]*>(.*?)</body>', re.I | re.S)
_NON_VISIBLE_RE = re.compile(r'<(script|style|noscript)[^>]*>.*?</\1>', re.I | re.S)
_TAG_RE = re.compile(r'<[^>]+>')


def _looks_like_spa_shell(body: str, headers: dict) -> bool:
    """True when an HTML response looks like an unrendered JS/SPA shell.

    Skips non-HTML payloads (JSON/XML/Torznab/RSS feeds) so API responses are
    always returned fast. Returning True tells clearance replay to let Chrome
    render the page without evicting the valid cf_clearance cookie.
    """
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


def _response_title_lower(body_lower: str) -> str:
    match = re.search(r'<title[^>]*>(.*?)</title>', body_lower or '', re.S)
    return match.group(1) if match else ''


def _looks_like_challenge(status: int, body: str, headers: dict) -> bool:
    if 'challenge' in str(headers.get('cf-mitigated', '')).lower():
        return True
    lower = (body or '')[:200000].lower()
    if any(marker in lower for marker in _PROBE_CHALLENGE_MARKERS):
        return True
    server_cf = 'cloudflare' in str(headers.get('server', '')).lower()
    title = _response_title_lower(lower)
    if any(marker in title for marker in _PROBE_GENERIC_CHALLENGE_MARKERS):
        return True
    if server_cf and any(marker in lower for marker in _PROBE_GENERIC_CHALLENGE_MARKERS):
        return True
    if server_cf and status in (403, 429, 503):
        return True
    return status >= 400


def _clearance_rejected(status: int, body: str, headers: dict) -> bool:
    """True only for a definite interstitial, not a generic error page.

    Generic 4xx/5xx or empty responses must not evict a cached clearance;
    otherwise a transient error would force a needless browser solve.
    """
    if 'challenge' in str(headers.get('cf-mitigated', '')).lower():
        return True
    lower = (body or '')[:200000].lower()
    if any(marker in lower for marker in _PROBE_CHALLENGE_MARKERS):
        return True
    title = _response_title_lower(lower)
    if any(marker in title for marker in _PROBE_GENERIC_CHALLENGE_MARKERS):
        return True
    if ('cloudflare' in str(headers.get('server', '')).lower()
            and any(marker in lower for marker in _PROBE_GENERIC_CHALLENGE_MARKERS)):
        return True
    return False


_PROBE_MAX_BODY_BYTES = int(os.environ.get('PROBE_MAX_BODY_BYTES', str(MAX_RESPONSE_CACHE_BODY_BYTES)))


def warm_http_probe() -> None:
    """Pre-import curl_cffi in the background when HTTP_PROBE_FIRST is enabled.

    Sleeps briefly first so importing curl_cffi never competes with startup.
    """
    if not HTTP_PROBE_FIRST:
        return

    def _preload():
        time.sleep(1.0)
        try:
            import curl_cffi.requests  # noqa: F401
        except ImportError:
            pass

    threading.Thread(target=_preload, name='probe-warmup', daemon=True).start()


def _probe_body_cap() -> int:
    try:
        cap = int(globals().get('_PROBE_MAX_BODY_BYTES', MAX_RESPONSE_CACHE_BODY_BYTES))
    except Exception:
        cap = MAX_RESPONSE_CACHE_BODY_BYTES
    if cap <= 0:
        cap = MAX_RESPONSE_CACHE_BODY_BYTES
    return cap


def _resolve_pinned_ips(url: str):
    """Return ``(host, port, formatted_ips)`` for CURLOPT_RESOLVE pinning.

    Returns ``None`` when ``ALLOW_PRIVATE_URLS`` is enabled or the host is
    already an IP literal (no DNS rebinding window). Raises if DNS fails or
    resolves to a blocked IP address.
    """
    if ALLOW_PRIVATE_URLS:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or '').rstrip('.').lower()
    if not host:
        return None
    if host in _LOCAL_HOSTS or host.endswith('.localhost'):
        raise Exception('[invalid_url] Private or local network URLs are not allowed.')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_blocked_ip_address(ip):
            raise Exception('[invalid_url] Private or local network URLs are not allowed.')
        return None
    port = parsed.port or (443 if parsed.scheme.lower() == 'https' else 80)
    cached = _dns_cache_get(host)
    if cached is not None:
        resolved_ips, err = cached
        if err is not None or not resolved_ips:
            raise Exception('[invalid_url] Could not resolve URL host.')
    else:
        _assert_safe_hostname(host, 'invalid_url')
        cached = _dns_cache_get(host)
        resolved_ips = cached[0] if cached else ()
    formatted = []
    for resolved in resolved_ips:
        if _is_blocked_ip_address(resolved):
            raise Exception('[invalid_url] Private or local network URLs are not allowed.')
        addr = str(resolved)
        formatted.append(f'[{addr}]' if ':' in addr else addr)
    if not formatted:
        return None
    return (host, port, formatted)


def _probe_remaining(deadline):
    remaining = deadline - time.monotonic()
    # libcurl treats a timeout rounded down to zero milliseconds as unlimited.
    if remaining < 0.001:
        raise TimeoutError('HTTP probe deadline exhausted')
    return remaining


def _probe_fetch_curl_cffi(url: str, probe_headers: dict, timeout: float, cookies=None,
                           cookie_origin=None):
    """Fetch via curl_cffi (Chrome TLS/HTTP2 fingerprint) with SSRF redirect checks.

    Uses a per-worker keep-alive Session for TLS/connection reuse but clears
    cookies before every request, never persists Set-Cookie across calls, and
    pins validated DNS IPs via CURLOPT_RESOLVE to close the DNS-rebinding window.
    When ``cookies`` is given, a scoped Cookie header is rebuilt for every
    redirect hop so a clearance is never forwarded to an inapplicable host.
    A credential-bearing fetch fails closed when DNS pinning is unavailable.
    """
    deadline = time.monotonic() + timeout
    import curl_cffi
    from curl_cffi import requests as creq
    from urllib.parse import urljoin

    session = getattr(_probe_worker, 'curl_session', None)
    if session is None:
        session = creq.Session()
        # Disable env proxy inheritance (trust_env=False) for SSRF/policy consistency.
        try:
            session.trust_env = False
        except Exception:
            pass
        _probe_worker.curl_session = session

    resolve_opt = getattr(getattr(curl_cffi, 'CurlOpt', None), 'RESOLVE', None)
    timeout_opt = getattr(getattr(curl_cffi, 'CurlOpt', None), 'TIMEOUT_MS', None)
    options = getattr(session, 'curl_options', None)
    can_pin = resolve_opt is not None and isinstance(options, dict)
    use_transfer_limit = timeout_opt is not None and isinstance(options, dict)
    missing = object()
    previous_limit = options.get(timeout_opt, missing) if use_transfer_limit else missing
    cap = _probe_body_cap()
    current = url
    for _ in range(6):
        _probe_remaining(deadline)
        # Strictly clear cookies before every request.
        try:
            session.cookies.clear()
        except Exception:
            try:
                session.cookies = creq.Cookies()
            except Exception:
                pass
        pin_key = None
        resp = None
        try:
            parsed_current = urlparse(current)
            current_host = (parsed_current.hostname or '').rstrip('.').lower()
            try:
                current_is_ip = bool(current_host) and ipaddress.ip_address(current_host) is not None
            except ValueError:
                current_is_ip = False
            needs_pin = (
                cookies is not None
                and not ALLOW_PRIVATE_URLS
                and bool(current_host)
                and not current_is_ip
            )
            if can_pin:
                pinned = _resolve_pinned_ips(current)
                if pinned is not None:
                    pin_host, pin_port, pin_ips = pinned
                    pin_key = f'{pin_host}:{pin_port}'
                    session.curl_options[resolve_opt] = [f'{pin_key}:{",".join(pin_ips)}']
                elif needs_pin:
                    raise Exception('DNS pinning unavailable during cached clearance replay')
            elif needs_pin:
                raise Exception('DNS pinning unavailable during cached clearance replay')
            request_headers = probe_headers
            if cookies is not None:
                request_headers = {
                    k: v for k, v in probe_headers.items() if k.lower() != 'cookie'
                }
                cookie_header = _cached_cookie_header(
                    current, cookies, origin=cookie_origin)
                if cookie_header:
                    request_headers['Cookie'] = cookie_header
            remaining = _probe_remaining(deadline)
            if use_transfer_limit:
                # Streaming curl requests otherwise only limit connect and low-speed time.
                options[timeout_opt] = int(remaining * 1000)
            resp = session.get(
                current,
                headers=request_headers,
                impersonate='chrome',
                timeout=remaining,
                allow_redirects=False,
                stream=True,
            )
            _probe_remaining(deadline)
            status = int(resp.status_code)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            if status in (301, 302, 303, 307, 308):
                location = resp_headers.get('location')
                if not location:
                    break
                next_url = urljoin(current, location)
                _validate_request_url(next_url)
                current = next_url
                continue
            raw_set_cookies = []
            if hasattr(resp.headers, 'get_list'):
                raw_set_cookies = list(resp.headers.get_list('set-cookie') or [])
            elif resp_headers.get('set-cookie'):
                raw_set_cookies = [resp_headers['set-cookie']]
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                _probe_remaining(deadline)
                if not chunk:
                    continue
                total += len(chunk)
                if total > cap:
                    raise ValueError('HTTP probe response exceeds byte limit')
                chunks.append(chunk)
            body_bytes = b''.join(chunks)
            try:
                body = body_bytes.decode(getattr(resp, 'encoding', None) or 'utf-8', 'replace')
            except (LookupError, TypeError):
                body = body_bytes.decode('utf-8', 'replace')
            _probe_remaining(deadline)
            return status, body, resp_headers, str(getattr(resp, 'url', None) or current), raw_set_cookies
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            if use_transfer_limit:
                if previous_limit is missing:
                    options.pop(timeout_opt, None)
                else:
                    options[timeout_opt] = previous_limit
            if pin_key is not None:
                try:
                    session.curl_options.pop(resolve_opt, None)
                    curl_handle = getattr(session, 'curl', None)
                    if curl_handle is not None and hasattr(curl_handle, 'setopt'):
                        curl_handle.setopt(resolve_opt, [f'-{pin_key}'])
                except Exception:
                    pass
            # Do not persist any cookies set by the response.
            try:
                session.cookies.clear()
            except Exception:
                pass
    raise Exception('Too many redirects during HTTP probe')


_probe_worker = threading.local()


def _new_probe_opener():
    import urllib.request

    class _SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req_obj, fp, code, msg, headers, newurl):
            _validate_request_url(newurl)
            redirected = super().redirect_request(req_obj, fp, code, msg, headers, newurl)
            if redirected is not None:
                redirected._probe_deadline = req_obj._probe_deadline
                # urllib reopens the new request using the previous request's timeout.
                req_obj.timeout = _probe_remaining(req_obj._probe_deadline)
            return redirected

    # ProxyHandler({}) disables env proxy inheritance.
    return urllib.request.build_opener(_SafeRedirect, urllib.request.ProxyHandler({}))


def _probe_fetch_urllib(url: str, probe_headers: dict, timeout: float):
    """Reuse TLS configuration per worker, without a cookie jar or shared headers."""
    import urllib.request

    deadline = time.monotonic() + timeout
    opener = getattr(_probe_worker, 'opener', None)
    if opener is None:
        _probe_worker.opener = opener = _new_probe_opener()
    cap = _probe_body_cap()
    request = urllib.request.Request(url, headers=probe_headers)
    request._probe_deadline = deadline
    with opener.open(request, timeout=_probe_remaining(deadline)) as resp:
        _probe_remaining(deadline)
        status = resp.status
        charset = resp.headers.get_content_charset() or 'utf-8'
        body_bytes = resp.read(cap + 1)
        if len(body_bytes) > cap:
            raise ValueError('HTTP probe response exceeds byte limit')
        body = body_bytes.decode(charset, 'replace')
        _probe_remaining(deadline)
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        final_url = resp.geturl()
        raw_set_cookies = resp.headers.get_all('Set-Cookie') or []
    return status, body, resp_headers, final_url, raw_set_cookies


def _parse_probe_cookies(raw_set_cookies, default_host):
    import http.cookies

    cookies = []
    for raw_cookie in raw_set_cookies:
        if isinstance(raw_cookie, dict) and 'name' in raw_cookie and 'value' in raw_cookie:
            cookies.append({
                'name': raw_cookie.get('name'),
                'value': raw_cookie.get('value'),
                'domain': raw_cookie.get('domain') or default_host or '',
                'path': raw_cookie.get('path') or '/',
                'expires': raw_cookie.get('expires', -1),
                'httpOnly': raw_cookie.get('httpOnly', False),
                'secure': bool(raw_cookie.get('secure', False)),
                'sameSite': raw_cookie.get('sameSite', 'None'),
            })
            continue
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            continue
        for name, morsel in jar.items():
            cookies.append({
                'name': name,
                'value': morsel.value,
                'domain': morsel['domain'] or default_host or '',
                'path': morsel['path'] or '/',
                'expires': -1,
                'httpOnly': False,
                'secure': bool(morsel['secure']),
                'sameSite': 'None',
            })
    return cookies


_CLEARANCE_REPLAY_REJECTED = object()


class _CredentialedProbeResponse(V1ResponseBase):
    """Internal provenance marker. Do not share this body through the anonymous cache."""


def _cached_clearance_replay(req: V1RequestBase):
    """Replay an anonymous full GET with a cached cf_clearance cookie.

    Only runs for identity-free requests when CLEARANCE_REPLAY is enabled.
    The cached UA must be used because Cloudflare binds clearance to
    it; cookies are scoped per redirect hop and only a definite interstitial
    invalidates the entry (only when it is still the version we read). Generic
    errors and transport failures preserve it. Once a replay was attempted and
    failed, ``_CLEARANCE_REPLAY_REJECTED`` tells the caller to go straight to
    the browser instead of issuing a second credential-less probe fetch.
    """
    if not _probe_allowed(req):
        return None
    try:
        parsed = urlparse(req.url)
    except Exception:
        return None
    if parsed.scheme not in ('http', 'https'):
        return None
    origin = _origin_and_host(req.url)[0] or ''
    if not origin:
        return None
    cached = _get_cached_cookies(req.url)
    if not cached:
        return None
    cached_cookies = cached.get('cookies') or []
    cached_ua = cached.get('user_agent')
    if not isinstance(cached_ua, str) or not cached_ua or '\r' in cached_ua or '\n' in cached_ua:
        return None
    if not _cached_cookie_header(req.url, cached_cookies, origin=origin):
        return None
    try:
        import curl_cffi  # noqa: F401
    except ImportError:
        return None
    replay_headers = {
        'User-Agent': cached_ua,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
    }
    timeout = min(HTTP_PROBE_TIMEOUT, int(req.maxTimeout or 60000) / 1000)
    try:
        status, body, resp_headers, final_url, raw_set_cookies = _probe_fetch_curl_cffi(
            req.url, replay_headers, timeout, cookies=cached_cookies,
            cookie_origin=origin)
    except Exception as e:
        logging.debug('Cached clearance replay fell through for %s: %s',
                      origin, type(e).__name__)
        return _CLEARANCE_REPLAY_REJECTED
    if not body or _looks_like_challenge(status, body, resp_headers):
        if _clearance_rejected(status, body, resp_headers):
            _pop_cached_cookies(req.url, expected_timestamp=cached.get('timestamp'))
            logging.debug('Cached clearance rejected for %s; falling back to browser', origin)
        else:
            logging.debug('Cached clearance replay got no usable page for %s; falling back to browser', origin)
        return _CLEARANCE_REPLAY_REJECTED
    if _looks_like_spa_shell(body, resp_headers):
        # Clearance worked, but this HTML needs JS execution; keep the cookie
        # cached and hand off to Chrome to render the real DOM.
        logging.debug('Cached clearance replay detected SPA shell for %s; falling back to browser', origin)
        return _CLEARANCE_REPLAY_REJECTED
    final_host = ''
    try:
        final_host = (urlparse(final_url).hostname or '').lower()
    except Exception:
        final_host = ''
    cookies = _parse_probe_cookies(raw_set_cookies, final_host or parsed.hostname or '')
    logging.debug('Cached clearance replay answered for %s', origin)
    result = ChallengeResolutionResultT({})
    result.url = final_url
    result.status = status
    result.headers = [f'{k}: {v}' for k, v in resp_headers.items()]
    result.response = body
    result.cookies = cookies
    result.userAgent = cached_ua
    res = _CredentialedProbeResponse({})
    res.status = STATUS_OK
    res.message = 'Challenge not detected! (cached clearance)'
    res.solution = result
    return res


def _probe_without_browser(req: V1RequestBase):
    """Return a full V1 response if a fast HTTP GET already has the page, else None.

    Uses curl_cffi (Chrome TLS/HTTP2 impersonation) when installed, falling back
    to stdlib urllib. Revalidates every redirect target against SSRF rules.
    """
    try:
        parsed = urlparse(req.url)
        if parsed.scheme not in ('http', 'https'):
            return None
        replayed = _cached_clearance_replay(req) if CLEARANCE_REPLAY else None
        if replayed is _CLEARANCE_REPLAY_REJECTED:
            return None
        if replayed is not None:
            return replayed
        ua = _response_cache_ua(req)
        if not ua:
            ua = getattr(utils, 'USER_AGENT', None) or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
        probe_headers = {
            'User-Agent': ua,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        }
        timeout = min(HTTP_PROBE_TIMEOUT, int(req.maxTimeout or 60000) / 1000)
        try:
            import curl_cffi  # noqa: F401
        except ImportError:
            logging.debug('curl_cffi not available, falling back to urllib probe')
            status, body, resp_headers, final_url, raw_set_cookies = _probe_fetch_urllib(
                req.url, probe_headers, timeout)
        else:
            status, body, resp_headers, final_url, raw_set_cookies = _probe_fetch_curl_cffi(
                req.url, probe_headers, timeout)
        if not body or _looks_like_challenge(status, body, resp_headers):
            return None

        final_host = ''
        try:
            final_host = (urlparse(final_url).hostname or '').lower()
        except Exception:
            final_host = ''
        cookies = _parse_probe_cookies(
            raw_set_cookies, final_host or parsed.hostname or '')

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


# IPv6 transition ranges that can embed/routable-map IPv4 but whose top-level
# is_global may not be treated as private by all policies we care about.
_NAT64_PREFIX = ipaddress.ip_network('64:ff9b::/96')
_NAT64_LOCAL_PREFIX = ipaddress.ip_network('64:ff9b:1::/48')
_IPV4_COMPAT_PREFIX = ipaddress.ip_network('::/96')          # deprecated IPv4-compatible IPv6
_IPV4_MAPPED_COMPAT_PREFIX = ipaddress.ip_network('::ffff:0:0/96')
_TEREDO_PREFIX = ipaddress.ip_network('2001::/32')


def _is_blocked_ip_address(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return _is_blocked_ip_address(ip.ipv4_mapped)
        if ip.sixtofour:
            return _is_blocked_ip_address(ip.sixtofour)
        if ip in _NAT64_PREFIX or ip in _NAT64_LOCAL_PREFIX:
            return True
        if ip in _IPV4_MAPPED_COMPAT_PREFIX or ip in _IPV4_COMPAT_PREFIX:
            return True
        if ip in _TEREDO_PREFIX:
            return True
        # Teredo client/server are encoded in the address; treat as non-global for SSRF.
        teredo = getattr(ip, 'teredo', None)
        if teredo:
            try:
                server, client = teredo
                if _is_blocked_ip_address(server) or _is_blocked_ip_address(client):
                    return True
            except Exception:
                return True
    return (ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local
            or ip.is_private or ip.is_reserved or not ip.is_global)



_DNS_CACHE_TTL = 45.0
_DNS_CACHE_MAX_ENTRIES = 1024
_dns_cache = OrderedDict()  # host -> (expires_at_monotonic, resolved_ips_tuple_or_None, err_name_or_None)
_dns_cache_lock = threading.Lock()


def _dns_cache_get(host: str):
    now = time.monotonic()
    with _dns_cache_lock:
        entry = _dns_cache.get(host)
        if entry is None:
            return None
        expires_at, resolved, err = entry
        if now >= expires_at:
            _dns_cache.pop(host, None)
            return None
        _dns_cache.move_to_end(host)
        return (resolved, err)


def _dns_cache_put(host: str, resolved, err):
    now = time.monotonic()
    ttl = float(_DNS_CACHE_TTL or 45.0)
    max_entries = int(_DNS_CACHE_MAX_ENTRIES or 1024)
    with _dns_cache_lock:
        _dns_cache[host] = (now + ttl, resolved, err)
        _dns_cache.move_to_end(host)
        while len(_dns_cache) > max_entries:
            _dns_cache.popitem(last=False)


def _dns_cache_host_known_safe(url: str) -> bool:
    if ALLOW_PRIVATE_URLS:
        return True
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or '').rstrip('.').lower()
        if not host:
            return False
        if host in _LOCAL_HOSTS or host.endswith('.localhost'):
            return False
        try:
            ip = ipaddress.ip_address(host)
            return not _is_blocked_ip_address(ip)
        except ValueError:
            pass
        cached = _dns_cache_get(host)
        if cached is None:
            return False
        resolved, err = cached
        if err is not None or not resolved:
            return False
        return all(not _is_blocked_ip_address(ip) for ip in resolved)
    except Exception:
        return False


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
    cached = _dns_cache_get(host)
    if cached is None:
        return None
    resolved, err = cached
    if err is not None or not resolved:
        return False
    return all(not _is_blocked_ip_address(ip) for ip in resolved)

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

    cached = _dns_cache_get(host)
    if cached is not None:
        resolved_ips, err = cached
        if err is not None or not resolved_ips:
            raise Exception(f"[{label}] Could not resolve URL host.")
        for resolved in resolved_ips:
            if _is_blocked_ip_address(resolved):
                raise Exception(f"[{label}] Private or local network URLs are not allowed.")
        return

    try:
        addrinfo = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        _dns_cache_put(host, (), 'gaierror')
        raise Exception(f"[{label}] Could not resolve URL host.")
    if not addrinfo:
        _dns_cache_put(host, (), 'empty')
        raise Exception(f"[{label}] Could not resolve URL host.")
    resolved_ips = []
    for family, _, _, _, sockaddr in addrinfo:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        resolved = ipaddress.ip_address(sockaddr[0])
        resolved_ips.append(resolved)
        if _is_blocked_ip_address(resolved):
            _dns_cache_put(host, tuple(resolved_ips), None)
            raise Exception(f"[{label}] Private or local network URLs are not allowed.")
    _dns_cache_put(host, tuple(resolved_ips), None)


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

    # Standalone replay when the general probe is disabled.
    # if a fresh cf_clearance + bound UA already exist for this origin, try
    # curl_cffi directly without enabling the generic cookie-less HTTP probe.
    if CLEARANCE_REPLAY and not HTTP_PROBE_FIRST and _probe_allowed(req):
        lifecycle.mark('http_probe')
        replayed = _cached_clearance_replay(req)
        if replayed is not None and replayed is not _CLEARANCE_REPLAY_REJECTED:
            _probe_remaining(deadline)
            return replayed

    # Cheap no-browser probe (opt-in): if a plain HTTP GET already returns the
    # final page with no Cloudflare challenge, skip the browser entirely.
    if HTTP_PROBE_FIRST and _probe_allowed(req):
        lifecycle.mark('http_probe')
        cached_response = _get_cached_response(req)
        if cached_response is not None:
            return cached_response
        probe_key = None
        try:
            probe_key = _response_cache_key(req)
        except Exception:
            probe_key = None
        is_leader = False
        inflight_evt = None
        if probe_key is not None:
            with _probe_inflight_lock:
                inflight_evt = _probe_inflight.get(probe_key)
                if inflight_evt is None:
                    inflight_evt = threading.Event()
                    _probe_inflight[probe_key] = inflight_evt
                    is_leader = True
        if probe_key is not None and not is_leader:
            inflight_evt.wait(timeout=min(HTTP_PROBE_TIMEOUT + 2, _probe_remaining(deadline)))
            _probe_remaining(deadline)
            cached_response = _get_cached_response(req)
            if cached_response is not None:
                return cached_response
            # leader failed or produced no cacheable result; fall through to normal path
        else:
            try:
                probed = _probe_without_browser(req)
                if probed is not None:
                    _probe_remaining(deadline)
                    if isinstance(probed, _CredentialedProbeResponse):
                        return probed
                    headers_dict = {}
                    if probed.solution.headers:
                        for h in probed.solution.headers:
                            if ':' in h:
                                k, v = h.split(':', 1)
                                headers_dict[k.strip().lower()] = v.strip()
                    probe_tuple = (
                        probed.solution.status,
                        probed.solution.response or '',
                        headers_dict,
                        probed.solution.url,
                        probed.solution.cookies or [],
                    )
                    _cache_response(req, probe_tuple, user_agent=probed.solution.userAgent)
                    return probed
            finally:
                if probe_key is not None and is_leader:
                    with _probe_inflight_lock:
                        _probe_inflight.pop(probe_key, None)
                    inflight_evt.set()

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
        if HTTP_PROBE_FIRST:
            cached_response = _peek_cached_response(req)
            if cached_response is not None:
                return cached_response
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

        if _is_admitted_req(req):
            _response_solve_failed = (
                challenge_res.status != STATUS_OK
                or not challenge_res.result
                or not (200 <= (challenge_res.result.status or 0) < 300)
            )
            _response_solved_again = (
                challenge_res.status == STATUS_OK
                and challenge_res.message == 'Challenge solved!'
            )
            if _response_solve_failed or _response_solved_again:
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
    except TimeoutError:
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
    except TimeoutError:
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
    discard_lease = True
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
                # The pool only lends an unused context. Disabled pools and
                # unmatched proxies return an independently owned browser.
                browser, tab = utils.run_async(warm_browser.acquire(req.proxy), timeout=remaining)
                remaining = _require_budget('starting solve')
                result = utils.run_async(_evil_logic_async(req, browser, tab, method), timeout=remaining)
                discard_lease = result.status != STATUS_OK
                return result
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
                    if not utils.run_async(warm_browser.release(browser, tab, poisoned=discard_lease)):
                        utils.run_async(utils.close_browser(browser))
            except Exception:
                logging.debug('A used browser instance could not be closed')


def _checkbox_point_from_quad(quad):
    """Checkbox point (left edge, vertically centred) for an iframe quad."""
    xs, ys = quad[0::2], quad[1::2]
    return min(xs) + 30, (min(ys) + max(ys)) / 2


async def _turnstile_iframe_box_via_frame_tree(tab):
    """Locate the Turnstile iframe through the frame tree, not the DOM tree.

    ``Page.getFrameTree`` is O(frames) and returns each frame's URL directly;
    ``DOM.getFrameOwner`` then maps the challenges.cloudflare.com frame to its
    owning <iframe> backend node, whose box model gives the click point.  This
    sees closed-shadow-root widgets (the frame is protocol-level, not DOM)
    without walking the host DOM: a pierced ``DOM.getDocument(depth=-1)`` on
    a large page returns hundreds of KB and can take seconds under load,
    which is exactly the 2captcha-demo stall this replaces.
    """
    try:
        tree = await tab.send(cdp_page.get_frame_tree())
    except Exception:
        return None
    frame_ids = []
    stack = [tree]
    while stack:
        item = stack.pop()
        frame = getattr(item, 'frame', None)
        url = getattr(frame, 'url', '') or ''
        if 'challenges.cloudflare.com' in url:
            frame_ids.append(getattr(frame, 'id_', None))
        stack.extend(getattr(item, 'child_frames', None) or [])
    for frame_id in frame_ids:
        if frame_id is None:
            continue
        try:
            backend_node_id, _node_id = await tab.send(
                cdp_dom.get_frame_owner(frame_id))
            box = await tab.send(
                cdp_dom.get_box_model(backend_node_id=backend_node_id))
            quad = box.content
            if quad and len(quad) >= 8:
                return _checkbox_point_from_quad(quad)
        except Exception:
            continue
    return None


async def _turnstile_iframe_box_pierced(tab):
    """Find the Turnstile iframe through shadow roots via the DOM domain.

    document.querySelector() cannot see into closed shadow roots; a pierced
    DOM.getDocument can.  Returns (x, y) of the checkbox or None.

    The frame-tree lookup runs first (cheap, protocol-level); the pierced
    full-DOM walk remains only as a bounded fallback for frames the tree
    has not reported yet.
    """
    box = await _turnstile_iframe_box_via_frame_tree(tab)
    if box is not None:
        return box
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
        box_model = await tab.send(cdp_dom.get_box_model(node_id=iframe_id))
        return _checkbox_point_from_quad(box_model.content)
    except Exception:
        return None


async def _click_turnstile_checkbox_async(tab) -> bool:
    """Click the Turnstile checkbox by the iframe's on-screen position.

    The keyboard fallback below only works when focus happens to land inside
    the cross-origin widget; a mouse click at the checkbox is far more reliable.
    """
    try:
        # Re-assert foreground + focus emulation right before clicking so any
        # background-prepared standby window cannot occlude this tab under Xvfb.
        await _ensure_tab_focus_async(tab)
        rect = None
        pierced_box = None
        # The widget iframe loads asynchronously; poll briefly instead of
        # assuming it exists the moment the response input appears. Prefer
        # the frame-tree lookup: it is O(frames) and sees closed-shadow-root
        # widgets, whereas the pierced full-DOM walk below costs seconds on
        # large pages. The light-DOM rect is still tried first (it also
        # scrolls the widget into view) and the pierced walk is only the
        # last-resort fallback once the fast paths have both missed.
        deadline = time.time() + 2
        probed_protocol = False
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
            if not rect and not probed_protocol:
                probed_protocol = True
                pierced_box = await _turnstile_iframe_box_via_frame_tree(tab)
                if pierced_box is not None:
                    break
            if not rect:
                await asyncio.sleep(0.1)
        if rect:
            # The checkbox sits at the left edge, vertically centered.
            x = float(rect['x']) + 30 + random.uniform(-2, 2)
            y = float(rect['y']) + float(rect['h']) / 2 + random.uniform(-1, 1)
            win_geo = rect
        else:
            # The iframe may live in a closed shadow root where page JS
            # cannot see it; walk the pierced DOM tree instead.
            box = pierced_box if pierced_box is not None else await _turnstile_iframe_box_pierced(tab)
            if not box:
                return False
            x, y = box
            x += random.uniform(-2, 2)
            y += random.uniform(-1, 1)
            # Still query window geometry so closed-shadow-root widgets get
            # a real X11 xdotool click instead of falling back to CDP events.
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
        if win_geo and os.environ.get('DISPLAY') and shutil.which('xdotool'):
            try:
                sx = int(float(win_geo['sx']) + float(win_geo['dx']) + x)
                sy = int(float(win_geo['sy']) + float(win_geo['dy']) + y)
                click_res = await asyncio.to_thread(
                    subprocess.run,
                    ['xdotool', 'mousemove', str(sx), str(sy),
                     'sleep', '0.03', 'click', '1'],
                    timeout=3, capture_output=True, check=False)
                if click_res.returncode == 0:
                    return True
            except Exception:
                pass
                # Approach along a quadratic Bezier with a random control point
        # instead of teleporting the cursor onto the checkbox.
        start_x = x - random.uniform(40, 90)
        start_y = y + random.uniform(-25, 25)
        ctrl_x = (start_x + x) / 2 + random.uniform(-15, 15)
        ctrl_y = (start_y + y) / 2 + random.uniform(-20, 20)
        for step in range(1, 7):
            t = step / 6
            mx = (1 - t) ** 2 * start_x + 2 * (1 - t) * t * ctrl_x + t * t * x
            my = (1 - t) ** 2 * start_y + 2 * (1 - t) * t * ctrl_y + t * t * y
            await tab.send(cdp_input.dispatch_mouse_event(
                type_='mouseMoved', x=mx, y=my))
            await asyncio.sleep(0.03)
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

    # Try to find and click the "Verify you are human" button
    try:
        logging.debug("Try to find the Cloudflare 'Verify you are human' button...")
        button = await tab.find("Verify you are human", best_match=True, timeout=1)
        if button:
            await button.click()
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

    Polls the *live* DOM node every 50 ms and resolves with its value, or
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
        }, 50);
        setTimeout(() => { clearInterval(timer); resolve(read()); }, %d);
    }))()""" % wait_ms


async def _get_turnstile_token_async(tab, tabs: int, url: str = '', deadline: float = None, req=None,
                                     await_interactive_begin: bool = False):
    """Click the Turnstile checkbox until a token appears or the deadline passes.

    With ``await_interactive_begin`` (the embedded-widget path), the first
    click waits for the widget's interactiveBegin lifecycle message instead
    of clicking the instant the iframe exists: an early click is ignored /
    recycles the widget, costing a full verification round-trip. A short
    fallback still clicks if the event never arrives (or no hook is
    installed), so readiness gating can never stall the solve.
    """
    sitekey = await tab.evaluate(
        "document.querySelector('.cf-turnstile')?.getAttribute('data-sitekey') || "
        "document.querySelector('[data-sitekey]')?.getAttribute('data-sitekey') || ''"
    )
    cached = _turnstile_cache_get(sitekey, url, req=req)
    if cached:
        logging.debug("Turnstile token served from cache")
        await tab.evaluate(
            "document.querySelector(\"input[name='cf-turnstile-response']\").value = %s"
            % json.dumps(cached))
        return cached

    current_value = await _read_turnstile_token(tab)
    verify_clicks = 0
    miss_retries = 0
    interactive_ready = False

    while True:
        budget_left = None if deadline is None else deadline - time.time()
        expired = budget_left is not None and budget_left <= 0
        if (await_interactive_begin and not interactive_ready
                and not expired and verify_clicks == 0):
            # Hold the first click until the widget reports readiness
            # (interactiveBegin). Poll the hook state in short slices so a
            # late event still clicks promptly; fall back to clicking once
            # the widget has had time to initialise when no event arrives.
            gate_deadline = time.time() + TURNSTILE_INTERACTIVE_FALLBACK_DELAY
            if deadline is not None:
                gate_deadline = min(gate_deadline, deadline)
            while time.time() < gate_deadline:
                event_state = await _turnstile_event_state(tab)
                if event_state and event_state.get('begin'):
                    interactive_ready = True
                    logging.debug("Turnstile interactiveBegin received; click ready")
                    break
                token_value = await _read_turnstile_token(tab)
                if token_value and token_value != current_value:
                    logging.debug("Turnstile token acquired (%d chars)",
                                   len(token_value or ""))
                    _turnstile_cache_put(sitekey, url, token_value, req=req)
                    return token_value
                await asyncio.sleep(0.1)
            interactive_ready = True
            budget_left = None if deadline is None else deadline - time.time()
            expired = budget_left is not None and budget_left <= 0
        if not expired and verify_clicks < 4 and miss_retries < 8:
            did_click = False
            try:
                if budget_left is None:
                    did_click = bool(await click_verify_async(tab, num_tabs=tabs))
                else:
                    # Never let one click cycle run past the request budget;
                    # the outer maxTimeout would cancel us with an opaque
                    # timeout instead of the classified error below.
                    did_click = bool(await asyncio.wait_for(
                        click_verify_async(tab, num_tabs=tabs),
                        timeout=budget_left))
            except asyncio.TimeoutError:
                expired = True
            if did_click:
                verify_clicks += 1
            else:
                miss_retries += 1
        else:
            did_click = False

        # Wait for the widget to publish a token instead of reading once and
        # sleeping a fixed second: the promise resolves the moment the
        # response input changes, bounded by the remaining budget. A click
        # that landed gets a verification window; a miss retries quickly.
        # The in-page predicate re-checks every 50 ms (was 200 ms) so a fast
        # verification is not rounded up to the next 200 ms tick.
        if did_click:
            cap_ms = 3500 if verify_clicks == 1 else 7000
        else:
            cap_ms = 350 if (not expired and verify_clicks < 4 and miss_retries < 8) else 3500
        wait_ms = cap_ms
        if deadline is not None:
            wait_ms = max(100, min(cap_ms, int((deadline - time.time()) * 1000)))
        token_value = await tab.evaluate(_turnstile_wait_js(wait_ms), await_promise=True)
        if token_value and token_value != current_value:
            logging.debug("Turnstile token acquired (%d chars)",
                           len(token_value or ""))
            _turnstile_cache_put(sitekey, url, token_value, req=req)
            return token_value

        if expired:
            raise Exception(
                "[turnstile_unsolved] Turnstile checkbox was clicked but no token was "
                "acquired within the time budget.")

        logging.debug("Failed to extract token, possibly click failed")


_TURNSTILE_SELECTOR_JS = r"""(() => {
    const selectors = %s;
    for (const sel of selectors) {
        try { if (document.querySelector(sel)) return sel; } catch (e) {}
    }
    return '';
})()""" % json.dumps(TURNSTILE_SELECTORS)


async def _turnstile_selector_match(tab):
    """First TURNSTILE_SELECTORS entry present in the tab's DOM, or None."""
    try:
        matched = await tab.evaluate(_TURNSTILE_SELECTOR_JS)
        if matched in TURNSTILE_SELECTORS:
            return matched
        if matched == '':
            return None
    except Exception:
        pass
    for selector in TURNSTILE_SELECTORS:
        try:
            if await tab.query_selector(selector):
                return selector
        except Exception:
            continue
    return None


async def _turnstile_click_state(tab):
    """Return ``(present, verifying)`` for Turnstile click pacing.

    Never touches the cf-turnstile-response input through page JS: querying
    it while Cloudflare is verifying invalidates the challenge.  Falls back to
    the CDP pierced-DOM walk to spot an iframe hidden in a closed shadow root.
    """
    try:
        raw = await tab.evaluate(_TURNSTILE_CLICK_STATE_JS)
        info = json.loads(raw) if isinstance(raw, str) and raw.strip() else raw
        if isinstance(info, dict):
            present = bool(info.get('present'))
            verifying = bool(info.get('verifying'))
            if not present and not verifying:
                try:
                    present = (await _turnstile_iframe_box_pierced(tab)) is not None
                except Exception:
                    present = False
            return present, verifying
    except Exception:
        pass
    return False, False


async def _resolve_turnstile_captcha_async(req: V1RequestBase, browser, tab,
                                          deadline: float = None):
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
                token = _turnstile_cache_get(sitekey, req.url, req=req)
                if token:
                    logging.debug("Turnstile token served from cache")
                else:
                    logging.info("Attempting API-based Turnstile solve")
                    token = await solver.solve_turnstile(sitekey, req.url)
                if token:
                    _turnstile_cache_put(sitekey, req.url, token, req=req)
                    # Inject the token (json-encoded so any quote or
                    # backslash in it stays inside the JS string literal)
                    await tab.evaluate(
                        "document.querySelector(\"input[name='cf-turnstile-response']\").value = %s"
                        % json.dumps(token)
                    )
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
        turnstile_event_script_id = None
        tab._block_heavy_media = True
        try:
            await _navigate(tab, req.url)
            await _ensure_tab_focus_async(tab)

            turnstile_challenge_found = False
            # The widget script loads asynchronously; poll briefly instead of
            # checking once right after navigation. A widget already present
            # in the frame tree counts as found even before its light-DOM
            # container renders (closed shadow roots have no selector).
            poll_deadline = time.time() + 10
            if deadline is not None:
                # Never poll past the request budget.
                poll_deadline = min(poll_deadline, deadline)
            while time.time() < poll_deadline and not turnstile_challenge_found:
                selector = await _turnstile_selector_match(tab)
                if selector is not None:
                    turnstile_challenge_found = True
                    logging.info("Turnstile challenge detected. Selector found: " + selector)
                elif await _turnstile_iframe_box_via_frame_tree(tab) is not None:
                    turnstile_challenge_found = True
                    logging.info("Turnstile challenge detected. Frame found")
                if not turnstile_challenge_found:
                    await asyncio.sleep(0.15)

            if turnstile_challenge_found:
                turnstile_token = await _get_turnstile_token_async(
                    tab=tab, tabs=req.tabs_till_verify, url=req.url, deadline=deadline, req=req)
            else:
                logging.debug('Turnstile challenge not found')
        finally:
            tab._block_heavy_media = False
            if turnstile_event_script_id is not None:
                await _remove_turnstile_event_hook(tab, turnstile_event_script_id)

    return turnstile_token


# Never query cf-turnstile-response via page JS while a managed challenge is
# active: doing so makes Cloudflare reject the verification.  Managed
# interstitials hide the widget iframe in a closed shadow root, so presence
# detection falls back to the CDP pierced-DOM walk instead.
_TURNSTILE_CLICK_PRESENCE_SELECTORS = (
    'iframe[src*="challenges.cloudflare.com"]',
    '#turnstile-wrapper',
    '.cf-turnstile',
)
_TURNSTILE_CLASSIFY_SELECTORS = _TURNSTILE_CLICK_PRESENCE_SELECTORS
_TURNSTILE_CLASSIFY_JS = r"""(() => {
    const selectors = %s;
    for (const sel of selectors) {
        try { if (document.querySelector(sel)) return sel; } catch (e) {}
    }
    return '';
})()""" % json.dumps(_TURNSTILE_CLASSIFY_SELECTORS)
_TURNSTILE_CLICK_STATE_JS = r"""(() => {
    const selectors = %s;
    let present = false;
    for (const sel of selectors) {
        try { if (document.querySelector(sel)) { present = true; break; } } catch (e) {}
    }
    let verifying = false;
    try {
        // "Performing security verification" is the stable managed-challenge
        // heading even while the interactive checkbox is ready; only the
        // "Verifying you are human. This may take a few seconds." state means
        // an in-flight verification that a click would interrupt.
        const text = String(document.body && document.body.innerText || '').toLowerCase();
        verifying = text.includes('verifying you are human');
    } catch (e) {}
    return JSON.stringify({present, verifying});
})()""" % json.dumps(_TURNSTILE_CLICK_PRESENCE_SELECTORS)

# Turnstile's managed iframe posts lifecycle messages to the host page.  The
# interactiveBegin message is the real "check ready to accept a click" signal;
# a blind fixed delay is either too early (widget recycled) or too slow.
_TURNSTILE_EVENT_HOOK_JS = r"""(() => {
    if (window.__bypassarrTurnstile) return;
    const state = {begin: 0, end: 0, complete: 0};
    window.__bypassarrTurnstile = state;
    window.addEventListener('message', (e) => {
        try {
            if (String(e.origin || '').indexOf('challenges.cloudflare.com') === -1) return;
            let d = e.data;
            if (typeof d === 'string') { try { d = JSON.parse(d); } catch (_) { return; } }
            if (!d || !d.event) return;
            if (d.event === 'interactiveBegin') state.begin = performance.now();
            else if (d.event === 'interactiveEnd') state.end = performance.now();
            else if (d.event === 'complete') state.complete = performance.now();
        } catch (_) {}
    }, true);
})();"""


async def _install_turnstile_event_hook(tab):
    try:
        script_id = await asyncio.wait_for(
            tab.send(cdp_page.add_script_to_evaluate_on_new_document(_TURNSTILE_EVENT_HOOK_JS)),
            timeout=1.0)
        if script_id:
            try:
                tab._turnstile_event_script_id = script_id
            except Exception:
                pass
        return script_id
    except Exception as e:
        logging.debug("Turnstile event hook install failed (%s)", type(e).__name__)
        return None


async def _remove_turnstile_event_hook(tab, script_id):
    if not script_id:
        return
    try:
        await asyncio.wait_for(
            tab.send(cdp_page.remove_script_to_evaluate_on_new_document(script_id)),
            timeout=1.0)
    except Exception:
        pass
    finally:
        try:
            if getattr(tab, '_turnstile_event_script_id', None) == script_id:
                tab._turnstile_event_script_id = None
        except Exception:
            pass


async def _turnstile_event_state(tab):
    try:
        raw = await asyncio.wait_for(
            tab.evaluate("JSON.stringify(window.__bypassarrTurnstile || null)"),
            timeout=1.0)
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw or raw == 'null':
                return None
            info = json.loads(raw)
        elif isinstance(raw, dict):
            info = raw
        else:
            return None
        if isinstance(info, dict):
            return {
                'begin': bool(info.get('begin')),
                'end': bool(info.get('end')),
                'complete': bool(info.get('complete')),
            }
    except Exception:
        pass
    return None


_CHALLENGE_SELECTOR_JS = r"""(() => {
    const selectors = %s;
    for (const sel of selectors) {
        try { if (document.querySelector(sel)) return sel; } catch (e) {}
    }
    return '';
})()""" % json.dumps(CHALLENGE_SELECTORS)
_PAGE_SNAPSHOT_JS = r"""(() => {
    const title = String(document.title || '');
    const denied = %s;
    const challenge = %s;
    let deniedSel = null;
    for (const sel of denied) { if (document.querySelector(sel)) { deniedSel = sel; break; } }
    let challengeSel = null;
    for (const sel of challenge) { if (document.querySelector(sel)) { challengeSel = sel; break; } }
    return JSON.stringify({title, deniedSel, challengeSel});
})()""" % (json.dumps(ACCESS_DENIED_SELECTORS), json.dumps(CHALLENGE_SELECTORS))


async def _classify_challenge(tab, page_title) -> str:
    """Best-effort label for the challenge currently on the page (diagnostics only,
    never used for the solved/not-solved decision)."""
    if page_title and page_title.strip().lower() == 'ddos-guard':
        return CHALLENGE_TYPE_DDOS_GUARD
    # A blocking Turnstile widget (iframe / wrapper / response input), used
    # only during active challenge classification. Use one JS evaluate instead
    # of repeated full-DOM query_selector calls.
    try:
        matched = await tab.evaluate(_TURNSTILE_CLASSIFY_JS)
        if matched in _TURNSTILE_CLASSIFY_SELECTORS:
            return CHALLENGE_TYPE_TURNSTILE
        if matched == '':
            # A closed-shadow-root widget has no light-DOM selector; use the
            # protocol-level pierced-DOM walk (never query the response input).
            if await _turnstile_iframe_box_pierced(tab):
                return CHALLENGE_TYPE_TURNSTILE
            return CHALLENGE_TYPE_JS
    except Exception:
        pass
    for selector in _TURNSTILE_CLASSIFY_SELECTORS:
        try:
            if await tab.query_selector(selector):
                return CHALLENGE_TYPE_TURNSTILE
        except Exception:
            continue
    return CHALLENGE_TYPE_JS


async def _challenge_selector_match(tab):
    """First CHALLENGE_SELECTORS entry present in the tab's DOM, or None.

    Uses a single ``document.querySelector`` batch inside ``tab.evaluate`` to
    avoid nodriver's full-document-tree fetch per selector. Falls back to
    ``tab.query_selector`` if evaluation fails or returns an unexpected value.
    """
    try:
        matched = await tab.evaluate(_CHALLENGE_SELECTOR_JS)
        if matched in CHALLENGE_SELECTORS:
            return matched
        if matched == '':
            return None
    except Exception:
        pass
    for selector in CHALLENGE_SELECTORS:
        try:
            if await tab.query_selector(selector):
                return selector
        except Exception:
            continue
    return None


async def _page_snapshot_async(tab):
    """Single IPC roundtrip: title + access-denied selector + challenge selector."""
    title = ''
    raw = None
    try:
        raw = await tab.evaluate(_PAGE_SNAPSHOT_JS)
        if isinstance(raw, str) and raw:
            try:
                raw = json.loads(raw)
            except ValueError:
                # Some mocks return a plain title string; don't re-read title.
                title = raw
        if isinstance(raw, dict):
            title = raw.get('title') if isinstance(raw.get('title'), str) else ''
            # Null is a completed query with no match. Missing or invalid
            # fields require the individual lookups below.
            if (isinstance(raw.get('title'), str)
                    and 'deniedSel' in raw and 'challengeSel' in raw
                    and (raw['deniedSel'] is None or raw['deniedSel'] in ACCESS_DENIED_SELECTORS)
                    and (raw['challengeSel'] is None or raw['challengeSel'] in CHALLENGE_SELECTORS)):
                return raw
    except Exception:
        pass
    # Fallback (or mock returned plain title): do selector checks individually.
    if not title:
        try:
            title = await tab.evaluate("document.title")
        except Exception:
            title = ''
    denied = raw.get('deniedSel') if isinstance(raw, dict) else None
    if denied not in ACCESS_DENIED_SELECTORS:
        denied = None
        for selector in ACCESS_DENIED_SELECTORS:
            try:
                if await tab.query_selector(selector):
                    denied = selector
                    break
            except Exception:
                continue
    challenge = None
    if denied is None:
        challenge = await _challenge_selector_match(tab)
    return {'title': title, 'deniedSel': denied, 'challengeSel': challenge}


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


async def _page_is_challenge(tab) -> bool:
    """True when the current document still looks like a Cloudflare interstitial.

    Collects title, orchestration script state, and stripped active HTML markers
    in a single ``tab.evaluate`` call; falls back gracefully for simple mocks
    that return a plain title string or partial JSON payload.
    """
    try:
        raw = await tab.evaluate(r"""
            (() => {
                const title = String(document.title || '');
                const scriptsGone = ![...document.scripts].some(s => {
                    const src = s.src || '';
                    if (src.includes('jsd')) return false;
                    return src.includes('challenge-platform') || src.includes('orchestrate');
                });
                const html = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
                const strip = (h) => h
                    .replace(/<!--[\s\S]*?-->/g, ' ')
                    .replace(/<(style|noscript|template|textarea)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
                    .replace(/<(style|noscript|textarea)\b[^>]*\/>/gi, ' ');
                const active = strip(html);
                const lower = active.toLowerCase();
                const structuralMarkers = [
                    'just a moment','attention required','checking your browser',
                    'verify you are human','please wait','ddos-guard','cf-browser-verification',
                    'cf-error-details','cf-error-overview','cf-challenge-running',
                    'challenge-running','cf-please-wait','challenge-spinner',
                    'challenge-form','challenge-stage','challenge-body-text',
                    'turnstile-wrapper','trk_jschal_js',
                    'sorry, you have been blocked','you have been blocked','error 1020',
                    'please complete the captcha','enable javascript and cookies to continue'
                ];
                const scriptMarkers = [
                    '_cf_chl_opt','challenge-platform','challenges.cloudflare.com','turnstile','cf-challenge'
                ];
                const forActive = lower.replace(/[^\s"'<>]*jsd\/main\.js[^\s"'<>]*/g, ' ');
                const hasStructural = structuralMarkers.some(m => forActive.includes(m));
                const hasScriptMarker = scriptMarkers.some(m => forActive.includes(m));
                const hasPassive = lower.includes('__cf$cv$params') || lower.includes('jsd/main.js');
                const nearEmpty = active.length < 3000;
                return JSON.stringify({title, scriptsGone, hasStructural, hasScriptMarker, hasPassive, nearEmpty});
            })()
        """)
    except Exception:
        return False

    info = None
    if isinstance(raw, dict):
        info = raw
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                info = parsed
        except Exception:
            # Plain-title fallback (e.g. lightweight unit test mocks).
            if _title_looks_like_challenge(raw):
                return True
            if not await _challenge_scripts_gone(tab):
                return True
            return await _has_active_challenge_markers(tab)
    if not isinstance(info, dict):
        return False

    if 'title' in info:
        title = info.get('title')
    else:
        try:
            title = await tab.evaluate("document.title")
        except Exception:
            title = ''
    if _title_looks_like_challenge(title):
        return True
    if 'scriptsGone' in info:
        if not info.get('scriptsGone'):
            return True
    else:
        if not await _challenge_scripts_gone(tab):
            return True
    if info.get('hasStructural'):
        return True
    if info.get('nearEmpty') and (info.get('hasScriptMarker') or info.get('hasPassive')):
        return True
    return False


async def _get_context_cookies(browser, tab=None):
    """Read cookies from ``tab``'s isolated browser context when present."""
    if tab is not None:
        ctx = vars(tab).get('_standby_context')
        if ctx is not None:
            return await browser.send(cdp_storage.get_cookies(browser_context_id=ctx))
    return await browser.cookies.get_all()


async def _set_context_cookies(browser, tab, cookie_params):
    """Seed cookies into ``tab``'s isolated browser context when present."""
    ctx = vars(tab).get('_standby_context') if tab is not None else None
    if ctx is not None:
        await browser.send(cdp_storage.set_cookies(cookie_params, browser_context_id=ctx))
        return
    await tab.send(cdp_storage.set_cookies(cookie_params))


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
        for cookie in _filter_cookies_for_urls(await _get_context_cookies(browser, tab), url):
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


async def _navigate(tab, url, deadline_monotonic=None):
    """Navigate with one retry for chrome-error:// or about:blank stuck (bounded by budget)."""
    if deadline_monotonic is None:
        deadline_monotonic = getattr(tab, '_nav_deadline_monotonic', None)

    def _remaining_budget():
        if deadline_monotonic is None:
            return float('inf')
        return deadline_monotonic - time.monotonic()

    async def _location_href():
        try:
            href = await tab.evaluate("window.location.href")
            return href if isinstance(href, str) else ''
        except Exception:
            return None

    async def _is_chrome_error():
        href = await _location_href()
        return isinstance(href, str) and href.lower().startswith('chrome-error://')

    async def _is_about_blank():
        href = await _location_href()
        if href is None:
            return False
        h = href.strip().lower()
        return h == '' or h == 'about:blank'

    last_err = None
    for attempt in range(2):
        if attempt > 0:
            backoff = min(0.2, max(0.0, _remaining_budget()))
            if backoff > 0:
                try:
                    await asyncio.sleep(backoff)
                except Exception:
                    pass
            if _remaining_budget() <= 0:
                break
        try:
            await _navigate_once(tab, url)
            last_err = None
        except Exception as e:
            last_err = e
            # Never retry invalid/blocked URL policy errors.
            if '[invalid_url]' in str(e):
                raise
            if attempt == 0 and _remaining_budget() > 0.2:
                logging.debug("Navigation attempt failed; retrying once (%s)", type(e).__name__)
                continue
            raise

        if await _is_chrome_error():
            if attempt == 0 and _remaining_budget() > 0.2:
                logging.debug("Navigation landed on chrome-error://; retrying once")
                continue
            return

        if await _is_about_blank():
            wait_limit = min(5.0, max(0.0, _remaining_budget()))
            stuck_end = time.monotonic() + wait_limit
            stuck = True
            while time.monotonic() < stuck_end:
                try:
                    await asyncio.sleep(min(0.2, max(0.0, stuck_end - time.monotonic())))
                except Exception:
                    break
                if not await _is_about_blank():
                    stuck = False
                    break
            if stuck and attempt == 0 and _remaining_budget() > 0.2:
                logging.debug("Navigation stuck on about:blank; retrying once")
                continue
        return
    if last_err is not None:
        raise last_err


async def _navigate_once(tab, url):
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
        elif tab._document_status is None:
            # Same-document fragment navigation has no new HTTP response.
            tab._document_status = previous_status
    finally:
        tab.remove_handler(cdp_page.FrameNavigated, on_frame)
        tab.remove_handler(cdp_page.DomContentEventFired, on_ready)
    lifecycle.mark('page_processing')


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
    if '_request_guard' not in vars(tab):
        async def check(event):
            request_url = event.request.url
            if (getattr(tab, '_block_heavy_media', False)
                    and 'challenges.cloudflare.com' not in request_url
                    and event.resource_type in (
                        cdp_network.ResourceType.IMAGE,
                        cdp_network.ResourceType.FONT,
                        cdp_network.ResourceType.MEDIA,
                    )):
                allowed = False
            else:
                verdict = _try_validate_cached_url(request_url)
                if verdict is None:
                    try:
                        await asyncio.to_thread(_validate_request_url, request_url)
                    except Exception:
                        allowed = False
                    else:
                        allowed = True
                else:
                    allowed = verdict
            if not allowed:
                if (event.resource_type == cdp_network.ResourceType.DOCUMENT
                        and event.frame_id == tab._main_frame):
                    tab._blocked_document = True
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
    tab._blocked_document = False


_CHALLENGE_HTML_MARKERS = (
    'just a moment', 'cf-challenge', 'challenge-platform', 'challenges.cloudflare.com',
    'ddos-guard', 'cf-browser-verification', 'turnstile', 'attention required',
    'checking your browser', 'cf-error-details', '_cf_chl_opt',
)

_BROAD_CHALLENGE_TITLE_MARKERS = (
    'just a moment',
    'please wait',
    'checking your browser',
    'attention required',
    'verify you are human',
)
_BROAD_CHALLENGE_TITLE_PREFIXES = (
    'access denied',
)

_PASSIVE_CF_MARKERS = ('__cf$cv$params', 'jsd/main.js')


def _strip_inactive_html(html: str) -> str:
    """Remove inactive content before marker decisions (comments/template/noscript/textarea/style)."""
    if not html:
        return ''
    s = re.sub(r'<!--[\s\S]*?-->', ' ', html)
    s = re.sub(r'<(style|noscript|template|textarea)\b[^>]*>[\s\S]*?<\/\1>', ' ', s, flags=re.I)
    s = re.sub(r'<(style|noscript|textarea)\b[^>]*/>', ' ', s, flags=re.I)
    return s


def _title_looks_like_challenge(title: str) -> bool:
    t = (title or '').strip().lower()
    if not t:
        return False
    if t in [x.lower() for x in CHALLENGE_TITLES]:
        return True
    if any(marker in t for marker in _BROAD_CHALLENGE_TITLE_MARKERS):
        return True
    if any(t.startswith(prefix) for prefix in _BROAD_CHALLENGE_TITLE_PREFIXES):
        return True
    return False


async def _active_body_near_empty(tab) -> bool:
    """True when stripped active body is near-empty (<3000 chars)."""
    try:
        raw = await tab.evaluate(r"""
            (() => {
                const raw = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
                const strip = (html) => html
                    .replace(/<!--[\s\S]*?-->/g, ' ')
                    .replace(/<(style|noscript|template|textarea)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
                    .replace(/<(style|noscript|textarea)\b[^>]*\/>/gi, ' ');
                return strip(raw).length;
            })()
        """)
        return int(raw) < 3000
    except Exception:
        return False


async def _has_passive_cf_artifacts(tab) -> bool:
    """True when passive Cloudflare artifacts are present (_cf_chl_opt or challenge-platform script)."""
    try:
        return bool(await tab.evaluate(r"""
            (() => {
                try {
                    if (window._cf_chl_opt) return true;
                } catch (e) {}
                const scripts = [...document.scripts];
                return scripts.some(s => String(s.src || '').includes('challenge-platform'));
            })()
        """))
    except Exception:
        return False


async def _has_active_challenge_markers(tab) -> bool:
    """Inspect stripped active HTML for challenge markers.

    Structural interstitial markers are always active. Script-y/remnant markers
    (_cf_chl_opt, challenge-platform, challenges.cloudflare.com, turnstile,
    broad cf-challenge) and passive artifacts count only when the stripped
    active body is near-empty (<3000 chars), so a cleared page with leftover
    CF remnants is not treated as a live interstitial.
    """
    try:
        state = await tab.evaluate(r"""
            (() => {
                const raw = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
                const strip = (html) => html
                    .replace(/<!--[\s\S]*?-->/g, ' ')
                    .replace(/<(style|noscript|template|textarea)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
                    .replace(/<(style|noscript|textarea)\b[^>]*\/>/gi, ' ');
                const active = strip(raw);
                const lower = active.toLowerCase();
                const structuralMarkers = [
                    'just a moment','attention required','checking your browser',
                    'verify you are human','please wait','ddos-guard','cf-browser-verification',
                    'cf-error-details','cf-error-overview','cf-challenge-running',
                    'challenge-running','cf-please-wait','challenge-spinner',
                    'challenge-form','challenge-stage','challenge-body-text',
                    'turnstile-wrapper','trk_jschal_js',
                    'sorry, you have been blocked','you have been blocked','error 1020',
                    'please complete the captcha','enable javascript and cookies to continue'
                ];
                const scriptMarkers = [
                    '_cf_chl_opt','challenge-platform','challenges.cloudflare.com','turnstile','cf-challenge'
                ];
                // Don't let jsd script URLs make challenge-platform look like an active interstitial.
                const forActive = lower.replace(/[^\s"'<>]*jsd\/main\.js[^\s"'<>]*/g, ' ');
                const hasStructural = structuralMarkers.some(m => forActive.includes(m));
                const hasScriptMarker = scriptMarkers.some(m => forActive.includes(m));
                const hasPassive = lower.includes('__cf$cv$params') || lower.includes('jsd/main.js');
                const nearEmpty = active.length < 3000;
                return JSON.stringify({hasStructural, hasScriptMarker, hasPassive, nearEmpty, len: active.length});
            })()
        """)
        info = json.loads(state) if isinstance(state, str) else (state or {})
        if info.get('hasStructural'):
            return True
        if info.get('nearEmpty') and (info.get('hasScriptMarker') or info.get('hasPassive')):
            return True
        return False
    except Exception:
        return False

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
            state = await tab.evaluate(r"""(() => {
                const rs = String(document.readyState || '');
                const title = String(document.title || '');
                const raw = document.documentElement ? String(document.documentElement.outerHTML || '') : '';
                const strip = (html) => html
                    .replace(/<!--[\s\S]*?-->/g, ' ')
                    .replace(/<(script|style|noscript|template)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
                    .replace(/<(script|style|noscript|template)\b[^>]*\/>/gi, ' ');
                const s = strip(raw).toLowerCase();
                const markers = ['just a moment','cf-challenge','challenge-platform','challenges.cloudflare.com','ddos-guard','cf-browser-verification','turnstile','attention required','checking your browser','cf-error-details','_cf_chl_opt'];
                const titleLow = title.toLowerCase();
                const hasMarker = markers.some(m => s.includes(m) || titleLow.includes(m));
                return JSON.stringify({rs, title, len: raw.length, hasMarker});
            })()""")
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
    """True when the CDP target navigated away under an evaluate call."""
    return 'navigated or closed' in str(error).lower()


async def _ensure_tab_focus_async(tab):
    """Bring tab to front and enable focus emulation after navigation."""
    try:
        await asyncio.wait_for(tab.send(cdp_page.bring_to_front()), timeout=0.5)
    except Exception:
        pass
    try:
        await asyncio.wait_for(
            tab.send(cdp_emulation.set_focus_emulation_enabled(enabled=True)), timeout=0.5)
    except Exception:
        pass


async def _evil_logic_async(req: V1RequestBase, browser, tab, method: str) -> ChallengeResolutionT:
    try:
        return await _evil_logic_impl(req, browser, tab, method)
    finally:
        script_id = getattr(tab, '_turnstile_event_script_id', None)
        if script_id:
            await _remove_turnstile_event_hook(tab, script_id)


async def _evil_logic_impl(req: V1RequestBase, browser, tab, method: str) -> ChallengeResolutionT:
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
    if disable_media or vars(tab).get('_media_blocked'):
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
        await _set_context_cookies(browser, tab, cookie_params)

    # Navigate to the page
    lifecycle.mark('navigation')
    logging.debug("Navigating to... %s", log_redact.redact_url(req.url))
    turnstile_token = None
    turnstile_event_script_id = None

    if method == "POST":
        await _post_request_async(req, tab)
    else:
        if req.tabs_till_verify is None:
            nav_deadline_mono = time.monotonic() + max(0.0, (request_start + int(req.maxTimeout or 60000) / 1000) - time.time())
            tab._nav_deadline_monotonic = nav_deadline_mono
            turnstile_event_script_id = await _install_turnstile_event_hook(tab)
            await _navigate(tab, req.url)
            await _ensure_tab_focus_async(tab)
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
        page_source = await tab.get_content()
        logging.debug(f"Response HTML:\n{page_source}")
    snap = await _page_snapshot_async(tab)
    page_title = snap.get('title') or ''

    # Find access denied titles
    for title in ACCESS_DENIED_TITLES:
        if page_title and page_title.startswith(title):
            raise Exception('[ip_banned] Cloudflare has blocked this request. '
                            'Probably your IP is banned for this site, check in your web browser.')
    # Find access denied selectors
    if snap.get('deniedSel'):
        raise Exception('Cloudflare has blocked this request. '
                        'Probably your IP is banned for this site, check in your web browser.')

    # Find challenge by title (exact + broadened markers)
    challenge_found = False
    if _title_looks_like_challenge(page_title):
        challenge_found = True
        logging.info("Challenge detected. Title found")
    if not challenge_found:
        # Find challenge by selectors (already queried in _page_snapshot_async)
        found_selector = snap.get('challengeSel')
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
        next_click_at = None
        verify_clicks = 0
        turnstile_event_gate = turnstile_event_script_id is not None
        turnstile_interactive_ready = False
        turnstile_interactive_ended = False
        # Snapshot any pre-existing clearance: only a cookie minted during
        # this solve may serve as the clearance exit signal below.
        clearance_at_start = await _has_cf_clearance(browser, req.url, tab)
        clearance_persist_since = None
        stale_clearance_reload_done = False
        await _wait_page_ready(tab, deadline)
        if turnstile_event_gate:
            next_click_at = time.time() + TURNSTILE_INTERACTIVE_FALLBACK_DELAY
        else:
            next_click_at = time.time() + TURNSTILE_CLICK_FIRST_DELAY
        while True:
            attempt += 1

            # An embedded Turnstile widget keeps its iframe after solving, so
            # the "selectors gone" test below can never clear it.  A token in
            # the response input is the actual solved signal - but only once
            # the interstitial title is gone: a cached or injected token must
            # not turn an unsolved page into a success.  Never read that input
            # while the challenge title is active: Cloudflare cancels an
            # in-flight verification if page JS queries cf-turnstile-response.
            current_title = await tab.evaluate("document.title")
            title_is_challenge = any(
                title.lower() == (current_title or '').lower() for title in CHALLENGE_TITLES)
            if not title_is_challenge:
                # A token already resolved on the embedded-widget path (above) is
                # already in the page; keep it without spending another evaluate.
                if turnstile_token:
                    break
                token_value = await _read_turnstile_token(tab)
                if token_value:
                    turnstile_token = token_value
                    logging.info("Turnstile token detected in the page (%d chars)",
                                 len(token_value))
                    break

            # A live cf_clearance cookie for this host also means Cloudflare
            # let us through, even while interstitial DOM remnants linger.
            # The challenge title must be gone: in a reused session a stale
            # clearance from an earlier solve must not fake success here.
            if not title_is_challenge and not clearance_at_start \
                    and await _has_cf_clearance(browser, req.url, tab):
                logging.info("cf_clearance cookie present; challenge cleared")
                break
            # Stale-clearance recovery: if clearance is present but the
            # challenge page persists ~5s, reload the tab ONCE within the
            # existing deadline (never extend it) and continue.
            if not title_is_challenge:
                clearance_persist_since = None
            else:
                try:
                    has_clearance = await _has_cf_clearance(browser, req.url, tab)
                except Exception:
                    has_clearance = False
                if has_clearance:
                    if clearance_persist_since is None:
                        clearance_persist_since = time.monotonic()
                    elif (not stale_clearance_reload_done
                          and time.monotonic() - clearance_persist_since >= 5.0):
                        now_reload = time.time()
                        recently_clicked = (
                            last_click_at > 0
                            and now_reload - last_click_at < TURNSTILE_CLICK_RETRY_DELAY)
                        verifying = False
                        if not recently_clicked and now_reload < deadline:
                            _, verifying = await _turnstile_click_state(tab)
                        if recently_clicked or verifying:
                            # An in-flight verification can mint cf_clearance
                            # before the interstitial title updates; reloading
                            # now would tear down the fresh challenge.
                            clearance_persist_since = time.monotonic()
                        elif now_reload < deadline:
                            stale_clearance_reload_done = True
                            clearance_persist_since = None
                            logging.debug("cf_clearance present but challenge persists; reloading once")
                            try:
                                reload_deadline_mono = time.monotonic() + max(0.0, deadline - time.time())
                                tab._nav_deadline_monotonic = reload_deadline_mono
                                await _navigate(tab, req.url)
                                await _ensure_tab_focus_async(tab)
                                await _wait_page_ready(tab, deadline, max_wait=2.0)
                            except Exception:
                                pass
                            continue
                else:
                    clearance_persist_since = None

            # Timed out without clearing -> raise a specific, tagged reason
            if time.time() >= deadline:
                try:
                    final_type = await _classify_challenge(tab, await tab.evaluate("document.title"))
                except Exception as e:
                    if not _is_target_detached_error(e):
                        raise
                    final_type = challenge_type
                _raise_unsolved(final_type, has_solver)

            logging.debug("Waiting for challenge to be solved (attempt %d, type=%s)...", attempt, challenge_type)

            # Cheap poll while challenge title is active (100ms). Keep click cooldown semantics.
            await asyncio.sleep(0.1)

            # Check if title has changed
            try:
                current_title = await tab.evaluate("document.title")
            except Exception as e:
                if not _is_target_detached_error(e):
                    raise
                # The target navigated mid-poll; retry unreadable/detached reads for ~2s.
                retry_end = time.monotonic() + 2.0
                recovered = False
                while time.monotonic() < retry_end and time.time() < deadline:
                    try:
                        await asyncio.sleep(0.1)
                    except Exception:
                        break
                    try:
                        current_title = await tab.evaluate("document.title")
                        recovered = True
                        break
                    except Exception as e2:
                        if not _is_target_detached_error(e2):
                            raise
                if not recovered:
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
                        # budget) for it before declaring solved.
                        grace_end = min(time.monotonic() + 5.0,
                                        time.monotonic() + max(0.0, deadline - time.time()))
                        while not (not clearance_at_start and await _has_cf_clearance(browser, req.url, tab)):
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
                    # Detached during full-state checks; retry briefly.
                    retry_end = time.monotonic() + 2.0
                    while time.monotonic() < retry_end and time.time() < deadline:
                        try:
                            await asyncio.sleep(0.1)
                        except Exception:
                            break
                        try:
                            # Probe whether target is readable again.
                            await tab.evaluate("document.title")
                            break
                        except Exception as e2:
                            if not _is_target_detached_error(e2):
                                raise
                    continue

            # Click verify if stuck. Wait for the managed widget to settle
            # before the first click (immediate clicks make Cloudflare recycle
            # it), then leave each verification ample time to finish, up to 4
            # successful clicks per solve.
            now = time.time()
            if (turnstile_event_gate
                    and not (turnstile_interactive_ready and turnstile_interactive_ended)):
                event_state = await _turnstile_event_state(tab)
                if event_state:
                    if event_state['begin'] and not turnstile_interactive_ready:
                        turnstile_interactive_ready = True
                        # The widget just became interactive; click now even if
                        # an earlier fallback click was ignored while it was
                        # still initializing.
                        next_click_at = now
                        logging.debug("Turnstile interactiveBegin received; click ready")
                    if event_state['end'] and not turnstile_interactive_ended:
                        turnstile_interactive_ended = True
                        if verify_clicks > 0 and last_click_at:
                            next_click_at = max(next_click_at or 0.0,
                                                last_click_at + TURNSTILE_CLICK_RETRY_DELAY)
                        logging.debug("Turnstile interactiveEnd received")
            if verify_clicks >= TURNSTILE_CLICK_MAX:
                logging.debug("Skipping verify click (click budget spent)")
            elif next_click_at is not None and now < next_click_at:
                logging.debug("Skipping verify click (rate limit)")
            else:
                turnstile_present, verifying = await _turnstile_click_state(tab)
                if not turnstile_present or verifying:
                    next_click_at = time.time() + TURNSTILE_CLICK_ABSENT_DELAY
                    logging.debug("Deferring verify click (present=%s, verifying=%s)",
                                  turnstile_present, verifying)
                else:
                    # Never let one click cycle run past the solve deadline into the outer maxTimeout.
                    try:
                        did_click = await asyncio.wait_for(
                            click_verify_async(tab),
                            timeout=max(0.1, deadline - time.time()))
                        if did_click:
                            last_click_at = time.time()
                            verify_clicks += 1
                            if (turnstile_event_gate and turnstile_interactive_ready
                                    and not turnstile_interactive_ended):
                                # interactiveBegin was our readiness gate; until
                                # interactiveEnd confirms the click was consumed,
                                # retry quickly instead of stalling for 6s.
                                next_click_at = last_click_at + TURNSTILE_INTERACTIVE_RETRY_DELAY
                            else:
                                next_click_at = last_click_at + TURNSTILE_CLICK_RETRY_DELAY
                        else:
                            # No clickable iframe yet: retry soon without burning the click budget.
                            if (turnstile_event_gate and turnstile_interactive_ready
                                    and not turnstile_interactive_ended):
                                next_click_at = time.time() + TURNSTILE_INTERACTIVE_RETRY_DELAY
                            else:
                                next_click_at = time.time() + TURNSTILE_CLICK_ABSENT_DELAY
                    except asyncio.TimeoutError:
                        last_click_at = time.time()
                        if (turnstile_event_gate and turnstile_interactive_ready
                                and not turnstile_interactive_ended):
                            next_click_at = last_click_at + TURNSTILE_INTERACTIVE_RETRY_DELAY
                        else:
                            next_click_at = last_click_at + TURNSTILE_CLICK_RETRY_DELAY
                        logging.debug("Verify click cycle cut short by the deadline")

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
                                "document.querySelector(\"input[name='cf-turnstile-response']\").value = %s"
                                % json.dumps(token)
                            )
                            deadline_mono = time.monotonic() + max(0.0, deadline - time.time())
                            outcome = await _submit_turnstile_owner_form_async(tab, deadline_mono=deadline_mono)
                            logging.debug("Turnstile owner form handoff: %s", outcome)
                            turnstile_token = token
                except Exception:
                    pass

        await _remove_turnstile_event_hook(tab, turnstile_event_script_id)
        # The interstitial normally finishes by navigating itself to the real
        # page. Re-navigate only if it is still on a challenge document after
        # a brief settle window; skipping the redundant load saves ~1.5s.
        logging.debug("Waiting for redirect")
        if method != 'POST' and not (challenge_type == CHALLENGE_TYPE_TURNSTILE and turnstile_token):
            still_challenge = await _page_is_challenge(tab)
            if still_challenge:
                settle_deadline = time.monotonic() + min(0.35, max(0.0, deadline - time.time()))
                while time.monotonic() < settle_deadline:
                    await asyncio.sleep(0.05)
                    still_challenge = await _page_is_challenge(tab)
                    if not still_challenge:
                        break
            if still_challenge:
                try:
                    postsolve_deadline_mono = time.monotonic() + max(0.0, deadline - time.time())
                    tab._nav_deadline_monotonic = postsolve_deadline_mono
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

        # Post-solve wait
        if SOLVE_WAIT > 0:
            logging.debug("Post-solve wait: %d seconds", SOLVE_WAIT)
            await asyncio.sleep(SOLVE_WAIT)

        logging.info("Challenge solved! (type=%s)", challenge_type)
        res.message = "Challenge solved!"
    else:
        # Passive-CF artifact grace (Go solveLoadedPage): artifacts present but no
        # challenge detected by title/selector - wait briefly for cf_clearance.
        passive_solved = False
        if await _has_passive_cf_artifacts(tab):
            max_budget_s = max(0.0, (request_start + (int(req.maxTimeout or 60000) / 1000)) - time.time())
            grace_s = min(5.0, max_budget_s)
            grace_end = time.monotonic() + grace_s
            logging.debug("Passive CF artifacts present; waiting up to %.2fs for clearance", grace_s)
            while time.monotonic() < grace_end:
                if await _has_cf_clearance(browser, req.url, tab):
                    logging.info("cf_clearance cookie present during passive artifact grace; challenge cleared")
                    res.message = "Challenge solved!"
                    passive_solved = True
                    break
                remaining = grace_end - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.sleep(min(0.15, remaining))
                except Exception:
                    break
        if not passive_solved:
            logging.info("Challenge not detected!")
            res.message = "Challenge not detected!"
        await _remove_turnstile_event_hook(tab, turnstile_event_script_id)

    if not req.returnOnlyCookies and req.waitInSeconds and req.waitInSeconds > 0:
        lifecycle.mark('requested_wait')
        await asyncio.sleep(req.waitInSeconds)

    lifecycle.mark('response')
    challenge_res = ChallengeResolutionResultT({})
    challenge_res.url = await tab.evaluate("window.location.href")
    if not ALLOW_PRIVATE_URLS and (vars(tab).get('_blocked_document') or
                                   not challenge_res.url.startswith(('http://', 'https://'))):
        raise Exception('[invalid_url] Browser did not reach an allowed document.')
    challenge_res.status = tab._document_status
    if challenge_res.status is None:
        raise Exception('Browser did not receive an HTTP document.')

    # Get cookies
    try:
        all_cookies = _filter_cookies_for_urls(
            await _get_context_cookies(browser, tab),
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

    challenge_res.userAgent = utils.get_user_agent()
    challenge_res.turnstile_token = turnstile_token

    if not req.returnOnlyCookies:
        challenge_res.headers = {}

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
