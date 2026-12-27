import asyncio
import json
import logging
import os
import platform
import re
import shutil
import tempfile
import threading
from time import perf_counter
import urllib.parse

import nodriver

import log_redact
import lifecycle

FLARESOLVERR_VERSION = None
PLATFORM_VERSION = None
CHROME_EXE_PATH = None
USER_AGENT = None
XVFB_DISPLAY = None

# Persistent async event loop running in a background thread
_loop = None
_loop_thread = None
_loop_start_lock = threading.Lock()


def get_running_loop():
    """Return the browser loop without starting it during a readiness probe."""
    return _loop


def _ensure_event_loop():
    global _loop, _loop_thread
    if _loop is not None:
        return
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


CHROME_VERSION = None
NODRIVER_VERSION = None


def get_chrome_version() -> str:
    """Return the version string of the Chrome/Chromium that will be launched (cached)."""
    global CHROME_VERSION
    if CHROME_VERSION is not None:
        return CHROME_VERSION
    import subprocess
    try:
        exe = get_chrome_exe_path()
        out = subprocess.check_output([exe, '--version'], stderr=subprocess.STDOUT, timeout=10)
        CHROME_VERSION = out.decode(errors='replace').strip()
    except Exception:
        CHROME_VERSION = 'unknown'
    return CHROME_VERSION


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


def create_proxy_extension(proxy: dict) -> str:
    parsed_url = urllib.parse.urlparse(proxy['url'])
    scheme = parsed_url.scheme
    host = parsed_url.hostname
    try:
        port = parsed_url.port
    except ValueError:
        raise Exception('Invalid port in proxy URL: %s'
                        % log_redact.redact_url(proxy['url']))
    if not scheme or not host:
        raise Exception('Proxy URL must include a scheme and a host.')
    if port is None:
        # The extension config needs an explicit port; without one the
        # old code died with `TypeError: %d format: a number is required`.
        raise Exception('Proxy URL must include a port when username/password '
                        'are set (for example http://proxy.example.com:8080).')
    username = proxy['username']
    password = proxy['password']
    manifest_json = """
    {
        "version": "1.0.0",
        "manifest_version": 3,
        "name": "Chrome Proxy",
        "permissions": [
            "proxy",
            "webRequest",
            "webRequestAuthProvider"
        ],
        "host_permissions": [
          "<all_urls>"
        ],
        "background": {
          "service_worker": "background.js"
        },
        "minimum_chrome_version": "76.0.0"
    }
    """

    background_js = """
    var config = {
        mode: "fixed_servers",
        rules: {
            singleProxy: {
                scheme: %s,
                host: %s,
                port: %d
            },
            bypassList: ["localhost"]
        }
    };

    chrome.proxy.settings.set({value: config, scope: "regular"}, function() {});

    function callbackFn(details, respond) {
        const proxy = config.rules.singleProxy;
        const peer = details.challenger;
        if (!details.isProxy || !peer || peer.host !== proxy.host || peer.port !== proxy.port) {
            respond({});
            return;
        }
        respond({
            authCredentials: {
                username: %s,
                password: %s
            }
        });
    }

    chrome.webRequest.onAuthRequired.addListener(
        callbackFn,
        { urls: ["<all_urls>"] },
        ['asyncBlocking']
    );
    """ % (
        # json.dumps gives us a valid JS string literal even when the
        # credentials contain a quote or a backslash (a raw "%s" broke
        # out of the generated background.js and silently disabled
        # proxy authentication).
        json.dumps(scheme),
        json.dumps(host),
        port,
        json.dumps(username),
        json.dumps(password)
    )

    proxy_extension_dir = tempfile.mkdtemp()

    try:
        with open(os.path.join(proxy_extension_dir, "manifest.json"), "w") as f:
            f.write(manifest_json)
        with open(os.path.join(proxy_extension_dir, "background.js"), "w") as f:
            f.write(background_js)
    except OSError:
        shutil.rmtree(proxy_extension_dir, ignore_errors=True)
        raise

    return proxy_extension_dir


async def get_browser(proxy: dict = None):
    """Launch a browser with the active engine and return (browser, tab)."""
    started = perf_counter()
    logging.debug('Launching web browser...')

    browser_args = [
        '--no-sandbox',
        '--window-size=1920,1080',
        '--window-position=0,0',
        '--disable-search-engine-choice-screen',
        '--disable-setuid-sandbox',
        '--disable-dev-shm-usage',
        # A standby window can temporarily occlude the active page. Keep
        # its JavaScript timers running during an explicit rendering wait.
        '--disable-background-timer-throttling',
        '--disable-blink-features=AutomationControlled',
    ]

    # Modern Chrome disables software WebGL on Linux by default, causing
    # canvas.getContext('webgl') to return null in containerized Xvfb runs.
    if os.name != 'nt':
        browser_args.extend([
            '--use-gl=angle',
            '--use-angle=swiftshader-webgl',
            '--enable-unsafe-swiftshader',
        ])

    if os.environ.get('IGNORE_CERTIFICATE_ERRORS', 'false').lower() == 'true':
        browser_args.append('--ignore-certificate-errors')

    IS_ARMARCH = platform.machine().startswith(('arm', 'aarch'))
    if IS_ARMARCH:
        browser_args.append('--disable-gpu-sandbox')

    language = os.environ.get('LANG', None)
    if language is not None:
        browser_args.append('--accept-lang=%s' % language)
        browser_args.append('--lang=%s' % language)

    if USER_AGENT is not None:
        browser_args.append('--user-agent=%s' % USER_AGENT)

    authenticated = proxy and all(key in proxy for key in ['url', 'username', 'password'])
    if authenticated:
        browser_args.append("--disable-features=DisableLoadExtensionCommandLineSwitch,LocalNetworkAccessChecks")
    elif proxy and 'url' in proxy:
        proxy_url = proxy['url']
        logging.debug("Using proxy: %s",
                      log_redact.redact_proxy_url(proxy_url))
        browser_args.append('--proxy-server=%s' % proxy_url)

    # Headless handling
    use_headless = False
    if get_config_headless():
        if os.name == 'nt':
            use_headless = True
        else:
            start_xvfb_display()

    browser_executable_path = get_chrome_exe_path()

    proxy_extension_dir = None
    browser = None
    try:
        if authenticated:
            proxy_extension_dir = create_proxy_extension(proxy)
            browser_args.append("--load-extension=%s" % os.path.abspath(proxy_extension_dir))
        # Keep the instance reachable if startup is cancelled after spawning Chrome.
        browser = nodriver.Browser(nodriver.Config(
            browser_executable_path=browser_executable_path,
            browser_args=browser_args,
            headless=use_headless,
        ))
        configured = perf_counter()
        await browser.start()
        logging.debug('Browser startup setup_ms=%.1f driver_start_ms=%.1f',
                      (configured - started) * 1000, (perf_counter() - configured) * 1000)
        return browser, browser.main_tab
    except (Exception, asyncio.CancelledError):
        if browser is not None:
            with lifecycle.cleanup():
                await close_browser(browser)
        raise
    finally:
        if proxy_extension_dir is not None:
            shutil.rmtree(proxy_extension_dir, ignore_errors=True)


async def close_browser(browser):
    """Let Chrome remove its singleton socket before falling back to termination."""
    process = getattr(browser, '_process', None)
    native = isinstance(browser, nodriver.Browser)
    if native and process is not None and process.returncode is None:
        try:
            # nodriver.stop sends SIGTERM immediately, leaving one socket
            # directory outside the profile for every browser on Linux.
            await asyncio.wait_for(browser.send(nodriver.cdp.browser.close()), timeout=0.5)
            await asyncio.wait_for(process.wait(), timeout=1)
        except Exception:
            # Partial startup or a dead connection can prevent a clean exit.
            logging.debug('Graceful browser exit unavailable')
    try:
        if native and process is not None and process.returncode is not None:
            await asyncio.wait_for(browser.aclose(), timeout=1)
        else:
            result = browser.stop()
            if asyncio.iscoroutine(result):
                await asyncio.wait_for(result, timeout=2)
    except Exception as exc:
        lifecycle.cleanup_failed()
        logging.warning("Browser stop failed (%s)", type(exc).__name__)
    # A failed stop must not skip the process wait or profile cleanup.
    try:
        if process is not None:
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass  # Chrome exited between the wait and the kill.
                await asyncio.wait_for(process.wait(), timeout=1)
        # nodriver otherwise retains each browser and temporary profile until exit.
        if native:
            await nodriver.util.deconstruct_browser(browser)
            nodriver.util.get_registered_instances().discard(browser)
    except Exception as exc:
        lifecycle.cleanup_failed()
        logging.warning("Browser cleanup failed (%s)", type(exc).__name__)


def get_chrome_exe_path() -> str:
    global CHROME_EXE_PATH
    if CHROME_EXE_PATH is not None:
        return CHROME_EXE_PATH
    # linux pyinstaller bundle
    chrome_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'chrome', "chrome")
    if os.path.exists(chrome_path):
        if not os.access(chrome_path, os.X_OK):
            raise Exception(f'Chrome binary "{chrome_path}" is not executable. '
                            f'Please, extract the archive with "tar xzf <file.tar.gz>".')
        CHROME_EXE_PATH = chrome_path
        return CHROME_EXE_PATH
    # windows pyinstaller bundle
    chrome_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'chrome', "chrome.exe")
    if os.path.exists(chrome_path):
        CHROME_EXE_PATH = chrome_path
        return CHROME_EXE_PATH
    # system - use the engine's built-in detection
    # nodriver/zendriver auto-detect Chrome; try common locations
    if os.name == 'nt':
        for path in [
            os.path.expandvars(r'%PROGRAMFILES%\Google\Chrome\Application\chrome.exe'),
            os.path.expandvars(r'%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe'),
            os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe'),
        ]:
            if os.path.exists(path):
                CHROME_EXE_PATH = path
                return CHROME_EXE_PATH
    else:
        for path in ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome',
                      '/usr/bin/google-chrome-stable']:
            if os.path.exists(path):
                CHROME_EXE_PATH = path
                return CHROME_EXE_PATH
    # Let the engine figure it out - return None so it uses its default
    CHROME_EXE_PATH = None
    return CHROME_EXE_PATH


def get_user_agent() -> str:
    global USER_AGENT
    if USER_AGENT is not None:
        return USER_AGENT

    browser = None
    try:
        browser, tab = run_async(get_browser(), timeout=60)
        ua = None
        try:
            _, _, _, ua, _ = run_async(tab.send(nodriver.cdp.browser.get_version()), timeout=5)
        except Exception as e:
            logging.debug("Browser.getVersion failed, falling back to navigator.userAgent: %s", e)
        if not ua:
            ua = run_async(tab.evaluate("navigator.userAgent"), timeout=5)
        USER_AGENT = re.sub('HEADLESS', '', ua, flags=re.IGNORECASE)
        return USER_AGENT
    except Exception as e:
        raise Exception("Error getting browser User-Agent. " + str(e))
    finally:
        if browser is not None:
            run_async(close_browser(browser))


def start_xvfb_display():
    global XVFB_DISPLAY
    if XVFB_DISPLAY is None:
        from xvfbwrapper import Xvfb
        XVFB_DISPLAY = Xvfb(width=1920, height=1080, colordepth=24)
        XVFB_DISPLAY.start()


def object_to_dict(_object):
    """Recursively convert an object graph to plain dict/list/primitive values.

    Preserves the previous JSON-like shape while avoiding a full serialize+parse
    round trip for internal response objects. Hidden fields (keys starting with
    '__') are omitted, matching the previous behavior.
    """
    if _object is None or isinstance(_object, (str, int, float, bool)):
        return _object
    if isinstance(_object, dict):
        return {k: object_to_dict(v) for k, v in _object.items() if not str(k).startswith('__')}
    if isinstance(_object, (list, tuple, set)):
        return [object_to_dict(v) for v in _object]
    if hasattr(_object, '__dict__'):
        return {k: object_to_dict(v) for k, v in vars(_object).items() if not str(k).startswith('__')}
    # Match json.dumps(default=...) failure mode for unsupported types.
    raise TypeError(f'Object of type {_object.__class__.__name__} is not JSON serializable')
