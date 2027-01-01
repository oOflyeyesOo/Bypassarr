import asyncio
import json
import logging
import os
import re
import sys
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
    if _loop is None:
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


def get_engine_version() -> str:
    """Return the installed Camoucat engine version (cached)."""
    global ENGINE_VERSION
    if ENGINE_VERSION is not None:
        return ENGINE_VERSION
    try:
        import importlib.metadata
        ENGINE_VERSION = 'camoucat %s' % importlib.metadata.version('camoucat')
    except Exception:
        ENGINE_VERSION = 'unknown'
    return ENGINE_VERSION


def get_chrome_version() -> str:
    """Compatibility alias for get_engine_version (Camoucat, not Chrome)."""
    return get_engine_version()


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
    if sys.platform.startswith('linux'):
        return generate_fingerprint(os='linux')
    return generate_fingerprint()


_PINNED_FP_CACHE = {}
_PINNED_FP_LOCK = threading.Lock()


def _pinned_fingerprint() -> dict:
    """Load the saved identity, or generate and persist one on first use."""
    path = _fingerprint_path()
    key = str(path)
    with _PINNED_FP_LOCK:
        cached = _PINNED_FP_CACHE.get(key)
        if cached is not None:
            return cached
    try:
        fingerprint = json.loads(path.read_text(encoding='utf-8'))
        with _PINNED_FP_LOCK:
            _PINNED_FP_CACHE[key] = fingerprint
        return fingerprint
    except (OSError, ValueError):
        pass
    fingerprint = _generate_fingerprint()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fingerprint), encoding='utf-8')
    except OSError as exc:
        logging.warning('Could not persist fingerprint to %s: %s', path, exc)
    with _PINNED_FP_LOCK:
        _PINNED_FP_CACHE[key] = fingerprint
    return fingerprint


_EXIT_GEO_CACHE = {}
_EXIT_GEO_CACHE_LOCK = threading.Lock()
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
    with _EXIT_GEO_CACHE_LOCK:
        cached = _EXIT_GEO_CACHE.get(key)
        if cached is not None:
            return dict(cached)
    geo = _resolve_exit_geo(proxy)
    if geo is None:
        return None
    with _EXIT_GEO_CACHE_LOCK:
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


def _normalize_locale(raw):
    """Map POSIX LANG (e.g. 'en_US.UTF-8') to a BCP-47 tag; ignore 'C'/'POSIX'."""
    if not raw:
        return None
    base = raw.split('.', 1)[0].split('@', 1)[0].strip()
    if not base or base.upper() in ('C', 'POSIX'):
        return None
    return base.replace('_', '-')


def _skip_host_gpu_probe_allowed() -> bool:
    """True when headless Linux has no display or DRM render node to probe.

    In headless containers without a GPU or DISPLAY, camoucore's child-process
    WebGL probe launches a throwaway Firefox (~6s) only to return None.
    Set CAMOUCAT_GPU_PROBE=true to force the probe anyway.
    """
    if os.environ.get('CAMOUCAT_GPU_PROBE', '').lower() == 'true':
        return False
    if not sys.platform.startswith('linux') or not get_config_headless():
        return False
    if os.environ.get('DISPLAY'):
        return False
    try:
        dri = Path('/dev/dri')
        if dri.is_dir() and any(dri.glob('renderD*')):
            return False
    except OSError:
        pass
    return True


_GPU_PROBE_PRIMED = False


def _prime_headless_gpu_probe() -> None:
    """Skip camoucore's redundant ~6s GPU probe when no GPU/display exists."""
    global _GPU_PROBE_PRIMED
    if _GPU_PROBE_PRIMED or not _skip_host_gpu_probe_allowed():
        return
    _GPU_PROBE_PRIMED = True
    try:
        import camoucore.camoucat.host_rendering as hr
        if callable(getattr(hr, '_probe_host_gpu', None)):
            hr._probe_host_gpu = lambda *args, **kwargs: None
            logging.debug('Skipped headless host GPU probe (no DISPLAY or /dev/dri/renderD*)')
    except Exception:
        pass


def share_rotation_driver():
    return (os.getenv('WARM_POOL_SHARE_DRIVER', 'false').lower() == 'true'
            and os.getenv('WARM_POOL_ROTATE', 'false').lower() == 'true'
            and os.getenv('WARM_POOL_SIZE', '1').strip() in ('2', '3', '4', '5', '6', '7', '8'))


async def get_browser(proxy: dict = None, *, shared_driver=False):
    """Launch a browser with the active engine and return (browser, tab)."""
    started = perf_counter()
    logging.debug('Launching web browser...')

    _prime_headless_gpu_probe()
    from camoucat import DefaultAddons

    launch_options = {
        'main_world_eval': True,
        'fingerprint': _pinned_fingerprint(),
        'exclude_addons': [DefaultAddons.UBO],
    }
    context_options = {'viewport': {'width': 1920, 'height': 1080}}
    if os.environ.get('ALLOW_PRIVATE_URLS', 'false').lower() != 'true':
        # Service Workers bypass Playwright's page.route() SSRF guard.
        context_options['service_workers'] = 'block'

    language = _normalize_locale(os.environ.get('LANG', None))
    if language is not None:
        launch_options['locale'] = language

    firefox_prefs = {
        # Keep plain-http test pages and redirects on http, let the solver
        # reach cross-origin challenge iframes, and skip the JSON viewer.
        'dom.security.https_first': False,
        'browser.tabs.remote.useCrossOriginOpenerPolicy': False,
        'browser.tabs.remote.useCrossOriginEmbedderPolicy': False,
        'devtools.jsonview.enabled': False,
        # Speed & RAM tuning for ephemeral headless containers (no fingerprint impact).
        'browser.cache.disk.enable': False,
        'browser.cache.memory.capacity': 16384,
        'browser.sessionstore.enabled': False,
        'browser.sessionstore.resume_from_crash': False,
        'dom.ipc.processPrelaunch.enabled': False,
        'dom.ipc.keepProcessesAlive.web': 0,
        'accessibility.force_disabled': 1,
        'browser.safebrowsing.malware.enabled': False,
        'browser.safebrowsing.phishing.enabled': False,
        'browser.safebrowsing.downloads.enabled': False,
        'browser.safebrowsing.downloads.remote.enabled': False,
        'toolkit.telemetry.enabled': False,
        'datareporting.healthreport.uploadEnabled': False,
        'datareporting.policy.dataSubmissionEnabled': False,
        'extensions.update.enabled': False,
        'extensions.getAddons.cache.enabled': False,
        'places.history.enabled': False,
        'browser.formfill.enable': False,
        'network.predictor.enabled': False,
        'network.http.speculative-parallel-limit': 0,
        'network.prefetch-next': False,
        'network.dns.disablePrefetch': True,
        'browser.urlbar.speculativeConnect.enabled': False,
        'media.autoplay.default': 5,
    }
    if USER_AGENT is not None:
        firefox_prefs['general.useragent.override'] = USER_AGENT
    if (shared_driver and os.getenv('WARM_POOL_SHARE_BROWSER', 'false').lower() == 'true'
            and os.getenv('WARM_POOL_REUSE_WINDOW', 'false').lower() != 'true'):
        raise ValueError('Sharing Firefox requires window reuse')
    if shared_driver and os.getenv('WARM_POOL_REUSE_WINDOW', 'false').lower() == 'true':
        if not Path('/app/.window-adapter').is_file():
            raise RuntimeError('Window reuse needs an image built with FIREFOX_WINDOW_REUSE=true')
        firefox_prefs['bypassarr.reuseWindow'] = True
        if os.getenv('WARM_POOL_SHARE_BROWSER', 'false').lower() == 'true':
            if not share_rotation_driver() or os.getenv('WARM_POOL_SIZE', '').strip() != '2':
                raise ValueError('Sharing Firefox requires two rotating slots with a shared driver')
            firefox_prefs['bypassarr.shareBrowser'] = True
            # Anonymous rotating windows never restore closed tabs or windows.
            firefox_prefs['browser.sessionstore.max_tabs_undo'] = 0
            firefox_prefs['browser.sessionstore.max_windows_undo'] = 0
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
        if shared_driver:
            await browser.start(shared_driver=True)
        else:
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


def launch_and_get_user_agent(proxy: dict = None):
    """Launch a browser, capture its User-Agent, and return (ua, browser, tab)."""
    global USER_AGENT
    if share_rotation_driver():
        browser, tab = run_async(get_browser(proxy, shared_driver=True), timeout=60)
    else:
        browser, tab = run_async(get_browser(proxy) if proxy is not None else get_browser(), timeout=60)
    try:
        ua = None
        try:
            ua = run_async(tab.evaluate("navigator.userAgent"), timeout=5)
        except Exception as e:
            logging.debug("navigator.userAgent failed, falling back to browser version: %s", e)
        if not ua:
            ua = browser.version
        USER_AGENT = re.sub('HEADLESS', '', ua, flags=re.IGNORECASE)
        return USER_AGENT, browser, tab
    except Exception:
        run_async(close_browser(browser))
        raise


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
        ua, browser, _ = launch_and_get_user_agent()
        return ua
    except Exception as e:
        raise Exception("Error getting browser User-Agent. " + str(e))
    finally:
        if browser is not None:
            run_async(close_browser(browser))


def _to_plain(obj):
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    if hasattr(obj, '__dict__'):
        return {k: _to_plain(v) for k, v in obj.__dict__.items()}
    return obj


def object_to_dict(_object):
    plain = _to_plain(_object)
    # remove hidden fields
    return {k: v for k, v in plain.items() if not k.startswith('__')}
