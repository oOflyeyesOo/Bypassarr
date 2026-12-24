import asyncio
import json
import logging
import os
import re
import threading
from pathlib import Path
from time import perf_counter
from urllib.parse import urlparse

import log_redact
import lifecycle
from engine import EngineBrowser

FLARESOLVERR_VERSION = None
PLATFORM_VERSION = None
USER_AGENT = None

# Persistent async event loop running in a background thread
_loop = None
_loop_thread = None
_loop_start_lock = threading.Lock()


def _ensure_event_loop():
    global _loop, _loop_thread
    with _loop_start_lock:
        if _loop is not None:
            return
        loop = asyncio.new_event_loop()
        try:
            thread = threading.Thread(target=loop.run_forever, daemon=True)
            thread.start()
        except Exception:
            loop.close()
            raise
        _loop_thread = thread
        _loop = loop


def run_async(coro, timeout=None):
    _ensure_event_loop()
    if timeout is not None:
        coro = asyncio.wait_for(coro, timeout)
    future = asyncio.run_coroutine_threadsafe(coro, _loop)
    return future.result()


def get_config_log_html() -> bool:
    return os.environ.get('LOG_HTML', 'false').lower() == 'true'


def get_config_headless() -> bool:
    return os.environ.get('HEADLESS', 'true').lower() == 'true'


def get_config_disable_media() -> bool:
    return os.environ.get('DISABLE_MEDIA', 'false').lower() == 'true'


ENGINE_VERSION = None
NODRIVER_VERSION = None


def get_chrome_version() -> str:
    """Compatibility name: report the Camoucat engine version (cached)."""
    global ENGINE_VERSION
    if ENGINE_VERSION is not None:
        return ENGINE_VERSION
    try:
        import importlib.metadata
        ENGINE_VERSION = 'camoucat %s' % importlib.metadata.version('camoucat')
    except Exception:
        ENGINE_VERSION = 'unknown'
    return ENGINE_VERSION


def get_nodriver_version() -> str:
    """Return the installed nodriver package version (cached)."""
    global NODRIVER_VERSION
    if NODRIVER_VERSION is not None:
        return NODRIVER_VERSION
    try:
        import importlib.metadata
        NODRIVER_VERSION = importlib.metadata.version('nodriver')
    except Exception:
        NODRIVER_VERSION = 'unknown'
    return NODRIVER_VERSION


def get_flaresolverr_version() -> str:
    global FLARESOLVERR_VERSION
    if FLARESOLVERR_VERSION is not None:
        return FLARESOLVERR_VERSION

    package_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'package.json')
    if not os.path.isfile(package_path):
        package_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'package.json')
    with open(package_path) as f:
        FLARESOLVERR_VERSION = json.loads(f.read())['version']
        return FLARESOLVERR_VERSION

def get_current_platform() -> str:
    global PLATFORM_VERSION
    if PLATFORM_VERSION is not None:
        return PLATFORM_VERSION
    PLATFORM_VERSION = os.name
    return PLATFORM_VERSION


def _playwright_proxy(proxy: dict) -> dict:
    """Map a Bypassarr proxy dict to Playwright's proxy option."""
    options = {'server': proxy['url']}
    if proxy.get('username'):
        options['username'] = proxy['username']
    if proxy.get('password'):
        options['password'] = proxy['password']
    return options


def _fingerprint_path() -> Path:
    """Where the pinned browser identity is persisted between launches."""
    configured = os.environ.get('FINGERPRINT_FILE')
    if configured:
        return Path(configured)
    config_dir = Path('/config')
    if config_dir.is_dir():
        return config_dir / 'fingerprint.json'
    return Path.home() / '.bypassarr' / 'fingerprint.json'


def _generate_fingerprint() -> dict:
    from camoucat.fingerprints import generate_fingerprint
    return generate_fingerprint()


def _pinned_fingerprint() -> dict:
    """Load the saved identity, or generate and persist one on first use."""
    path = _fingerprint_path()
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    fingerprint = _generate_fingerprint()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fingerprint), encoding='utf-8')
    except OSError as exc:
        logging.warning('Could not persist fingerprint to %s: %s', path, exc)
    return fingerprint


_EXIT_GEO_CACHE = {}
_EXIT_GEO_CACHE_MAX = 128
_LOCAL_PROXY_HOSTS = {'localhost', '127.0.0.1', '::1'}


def _geoip_enabled() -> bool:
    """Whether proxied launches resolve the exit's timezone/locale (default on)."""
    return os.environ.get('GEOIP', 'true').lower() not in ('false', '0', 'no', 'off')


def _is_local_proxy(proxy: dict) -> bool:
    host = (urlparse(proxy.get('url') or '').hostname or '').lower()
    return host in _LOCAL_PROXY_HOSTS or host.endswith('.localhost')


def _proxy_egress_key(proxy: dict) -> tuple:
    """Cache key for one egress: proxy endpoint plus its credentials.

    Credentials are part of the key (never logged) because rotating proxies
    commonly encode the exit country/session in the username.
    """
    return (proxy.get('url') or '', proxy.get('username') or '',
            proxy.get('password') or '')


def _resolve_exit_geo(proxy: dict):
    """Blocking exit lookup through the proxy; None (fail-open) on any error.

    Uses camoucore's own primitives: public_ip() sends the probe through the
    proxy, get_geolocation() maps the exit IP via the local mmdb. Runs in a
    thread (see get_browser); never log the proxy: request errors can embed it.
    """
    try:
        from camoucore.geolocation import ALLOW_GEOIP, get_geolocation
        from camoucore.ip import Proxy, public_ip
        if not ALLOW_GEOIP:
            return None
        ip = public_ip(Proxy(**_playwright_proxy(proxy)).as_string())
        geo = get_geolocation(ip)
        locale = geo.locale
        locale_str = '-'.join(part for part in (
            getattr(locale, 'language', None),
            getattr(locale, 'script', None),
            getattr(locale, 'region', None)) if part)
        return {'ip': ip, 'timezone': geo.timezone, 'locale': locale_str,
                'latitude': geo.latitude, 'longitude': geo.longitude}
    except Exception as exc:
        logging.warning('Exit geoip lookup failed (%s); launching with the pinned identity',
                        type(exc).__name__)
        return None


def _pinned_exit_geo(proxy: dict):
    """Resolve once per egress and pin it for this process; failures retry."""
    key = _proxy_egress_key(proxy)
    cached = _EXIT_GEO_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    geo = _resolve_exit_geo(proxy)
    if geo is None:
        return None
    if len(_EXIT_GEO_CACHE) >= _EXIT_GEO_CACHE_MAX:
        _EXIT_GEO_CACHE.pop(next(iter(_EXIT_GEO_CACHE)))
    _EXIT_GEO_CACHE[key] = dict(geo)
    return dict(geo)


def _geo_launch_options(geo, language) -> dict:
    """Pure mapping of a pre-resolved exit geo to camoucat launch options.

    Passing the pinned exit IP pins timezone/geolocation/WebRTC (the mmdb
    lookup for a fixed IP is deterministic); an explicit locale (LANG) still
    wins over the geo locale, which otherwise replaces camoucat's per-launch
    random locale draw for the exit country. geo=None fail-opens: geoip=False
    stops camoucat's own auto-lookup, which would fail the launch outright.
    """
    options = {'geoip': (geo or {}).get('ip') or False}
    if geo and language is None and geo.get('locale'):
        options['locale'] = geo['locale']
    return options


async def get_browser(proxy: dict = None):
    """Launch a browser with the active engine and return (browser, tab)."""
    started = perf_counter()
    logging.debug('Launching web browser...')

    from camoucat import DefaultAddons

    launch_options = {
        'main_world_eval': True,
        'fingerprint': _pinned_fingerprint(),
        'exclude_addons': [DefaultAddons.UBO],
    }
    context_options = {'viewport': {'width': 1920, 'height': 1080}}

    language = os.environ.get('LANG', None)
    if language is not None:
        launch_options['locale'] = language

    firefox_prefs = {
        # Keep plain-http test pages and redirects on http, let the solver
        # reach cross-origin challenge iframes, and skip the JSON viewer.
        'dom.security.https_first': False,
        'browser.tabs.remote.useCrossOriginOpenerPolicy': False,
        'browser.tabs.remote.useCrossOriginEmbedderPolicy': False,
    }
    if USER_AGENT is not None:
        firefox_prefs['general.useragent.override'] = USER_AGENT
    launch_options['firefox_user_prefs'] = firefox_prefs

    if os.environ.get('IGNORE_CERTIFICATE_ERRORS', 'false').lower() == 'true':
        context_options['ignore_https_errors'] = True

    if proxy and 'url' in proxy:
        logging.debug("Using proxy: %s", log_redact.redact_proxy_url(proxy['url']))
        launch_options['proxy'] = _playwright_proxy(proxy)
        if not _geoip_enabled():
            launch_options.update(_geo_launch_options(None, language))
        elif _is_local_proxy(proxy):
            # The probe cannot see past a local test harness; disable
            # camoucat's own auto-lookup rather than send traffic through it.
            launch_options.update(_geo_launch_options(None, language))
        else:
            # Blocking probe (network + mmdb): keep it off the event loop.
            exit_geo = await asyncio.to_thread(_pinned_exit_geo, proxy)
            launch_options.update(_geo_launch_options(exit_geo, language))

    browser = EngineBrowser(
        headless=get_config_headless(),
        launch_options=launch_options,
        context_options=context_options,
    )
    try:
        await browser.start()
        logging.debug('Browser startup driver_start_ms=%.1f',
                      (perf_counter() - started) * 1000)
        return browser, browser.main_tab
    except (Exception, asyncio.CancelledError):
        with lifecycle.cleanup():
            await close_browser(browser)
        raise


async def close_browser(browser):
    """Close the engine browser and its launch context."""
    try:
        await browser.close()
    except Exception as exc:
        lifecycle.cleanup_failed()
        logging.warning("Browser stop failed (%s)", type(exc).__name__)


def get_chrome_exe_path():
    """Compatibility: Camoucat manages its own Firefox build."""
    return None


def get_user_agent() -> str:
    global USER_AGENT
    if USER_AGENT is not None:
        return USER_AGENT
    if _loop_thread is not None and threading.current_thread() is _loop_thread:
        # Already inside the browser event loop: blocking on it would deadlock.
        # Callers running on the loop read the UA from their own tab instead.
        return ''

    browser = None
    try:
        browser, tab = run_async(get_browser(), timeout=60)
        ua = None
        try:
            ua = run_async(tab.evaluate("navigator.userAgent"), timeout=5)
        except Exception as e:
            logging.debug("navigator.userAgent failed, falling back to browser version: %s", e)
        if not ua:
            ua = browser.version
        USER_AGENT = re.sub('HEADLESS', '', ua, flags=re.IGNORECASE)
        return USER_AGENT
    except Exception as e:
        raise Exception("Error getting browser User-Agent. " + str(e))
    finally:
        if browser is not None:
            run_async(close_browser(browser))


def object_to_dict(_object):
    json_dict = json.loads(json.dumps(_object, default=lambda o: o.__dict__))
    # remove hidden fields
    return {k: v for k, v in json_dict.items() if not k.startswith('__')}
