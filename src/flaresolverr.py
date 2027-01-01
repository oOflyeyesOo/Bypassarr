import hmac
import json
import logging
import os
import signal
import sys
import time

import certifi
from bottle import run, response, BaseRequest, Bottle, request, ServerAdapter

from bottle_plugins.error_plugin import error_plugin
from bottle_plugins.logger_plugin import logger_plugin
from bottle_plugins import prometheus_plugin
from dtos import V1RequestBase
import flaresolverr_service
import utils
import warm_browser

env_proxy_url = os.environ.get('PROXY_URL', None)
env_proxy_username = os.environ.get('PROXY_USERNAME', None)
env_proxy_password = os.environ.get('PROXY_PASSWORD', None)


class JSONErrorBottle(Bottle):
    """
    Handle 404 errors
    """
    def default_error_handler(self, res):
        response.content_type = 'application/json'
        return json.dumps(dict(error=res.body, status_code=res.status_code))


app = JSONErrorBottle()


def _authorized() -> bool:
    """Opt-in token check for /v1 and /stats (disabled when env var is unset)."""
    token = os.environ.get('BYPASSARR_API_TOKEN', '')
    if not token:
        return True
    if not token.strip():
        return False
    auth = request.headers.get('Authorization', '')
    presented = ''
    if auth:
        if auth.lower().startswith('bearer '):
            presented = auth[7:].strip()
        if not presented:
            return False
    else:
        presented = request.headers.get('X-API-Key', '').strip()
    if not presented:
        return False
    return hmac.compare_digest(presented.encode('utf-8'), token.encode('utf-8'))


def _unauthorized_response():
    response.status = 401
    response.set_header('WWW-Authenticate', 'Bearer')
    response.content_type = 'application/json'
    return json.dumps({'status': 'error', 'message': 'Unauthorized'})


@app.route('/')
def index():
    """
    Show welcome message
    """
    res = flaresolverr_service.index_endpoint()
    return utils.object_to_dict(res)


@app.route('/health')
def health():
    """
    Healthcheck endpoint.
    This endpoint is special because it doesn't print traces
    """
    res = flaresolverr_service.health_endpoint()
    return utils.object_to_dict(res)


@app.route('/ready')
def ready():
    """Readiness probe: event loop, concurrency, and warm-pool status."""
    status = flaresolverr_service.get_readiness()
    response.status = 200 if status.get('ready') else 503
    response.content_type = 'application/json'
    return json.dumps(status)


@app.post('/v1')
def controller_v1():
    """
    Controller v1
    """
    if not _authorized():
        return _unauthorized_response()
    data = request.json
    if not isinstance(data, dict):
        data = {}
    if (('proxy' not in data or not data.get('proxy')) and env_proxy_url is not None and (env_proxy_username is None and env_proxy_password is None)):
        logging.info('Using proxy URL ENV')
        data['proxy'] = {"url": env_proxy_url}
    if (('proxy' not in data or not data.get('proxy')) and env_proxy_url is not None and (env_proxy_username is not None or env_proxy_password is not None)):
        logging.info('Using proxy URL, username & password ENVs')
        data['proxy'] = {"url": env_proxy_url, "username": env_proxy_username, "password": env_proxy_password}
    req = V1RequestBase(data)
    res = flaresolverr_service.controller_v1_endpoint(req)
    flaresolverr_service.record_outcome(res, data.get('url'))
    if res.__error_500__:
        response.status = 500
    return utils.object_to_dict(res)


@app.route('/stats')
def stats():
    """
    Lightweight HTML dashboard (or JSON with ?format=json): request counts,
    cache size, uptime, and the running Camoucat engine version.
    """
    if not _authorized():
        return _unauthorized_response()
    from html import escape
    s = flaresolverr_service.get_stats()
    if request.query.get('format') == 'json':
        response.content_type = 'application/json'
        return json.dumps(s)

    up = s['uptime_seconds']
    uptime = f"{up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m"
    total = max(s['requests'], 1)
    hit_rate = round(100 * s['cache_hits'] / total, 1)

    def card(label, value):
        return (f'<div class="card"><div class="v">{escape(str(value))}</div>'
                f'<div class="l">{escape(label)}</div></div>')

    # ---- failures section (makes issues easy to spot) ----
    import time as _t
    from urllib.parse import urlparse
    labels = flaresolverr_service.FAILURE_REASON_LABELS

    def _ago(ts):
        d = max(0, int(_t.time()) - ts)
        if d < 60:
            return f"{d}s ago"
        if d < 3600:
            return f"{d // 60}m ago"
        if d < 86400:
            return f"{d // 3600}h ago"
        return f"{d // 86400}d ago"

    def _dom(u):
        try:
            return urlparse(u).netloc or u or "—"
        except Exception:
            return u or "—"

    reasons = sorted(s['failure_reasons'].items(), key=lambda kv: -kv[1])
    reason_rows = "".join(
        f'<div><span>{escape(labels.get(r, r))}</span><span><code>{c}</code></span></div>'
        for r, c in reasons
    ) or '<div><span>No failures recorded</span><span><code>0</code></span></div>'

    fail_rows = "".join(
        f'<tr><td>{escape(_ago(f["time"]))}</td><td>{escape(_dom(f["url"]))}</td>'
        f'<td><span class="tag">{escape(f["reason"])}</span></td>'
        f'<td class="msg">{escape(f["message"])}</td></tr>'
        for f in s['recent_failures']
    )
    recent_html = (
        '<table><thead><tr><th>when</th><th>domain</th><th>reason</th><th>message</th></tr></thead>'
        f'<tbody>{fail_rows}</tbody></table>'
    ) if fail_rows else '<div class="empty">No recent failures &#127881;</div>'

    failures_html = (
        '<h2>Failures</h2>'
        f'<div class="meta">{reason_rows}</div>'
        f'<div class="recent">{recent_html}</div>'
    )

    wp = s.get('warm_pool') or {}
    wp_text = (f"{wp.get('ready', 0)}/{wp.get('size', 0)} ready · "
               f"{wp.get('busy', 0)} busy · {wp.get('launching', 0)} launching"
               if wp.get('enabled') else 'disabled')
    response.content_type = 'text/html; charset=utf-8'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bypassarr stats</title><style>
:root{{color-scheme:dark}}
body{{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
background:#0f1115;color:#e6e8ec}}
.wrap{{max-width:860px;margin:0 auto;padding:40px 20px}}
h1{{font-size:20px;margin:0 0 4px;display:flex;align-items:center;gap:10px}}
.sub{{color:#8b93a1;font-size:13px;margin-bottom:28px}}
.grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}
@media(max-width:560px){{.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
.card{{background:#171a21;border:1px solid #232733;border-radius:12px;padding:18px}}
.card .v{{font-size:26px;font-weight:700}}
.card .l{{color:#8b93a1;font-size:12px;text-transform:uppercase;letter-spacing:.04em;margin-top:4px}}
.meta{{margin-top:26px;background:#171a21;border:1px solid #232733;border-radius:12px;padding:18px}}
.meta div{{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #232733}}
.meta div:last-child{{border-bottom:0}}
.meta span:first-child{{color:#8b93a1}}
code{{color:#8affa0}}
a{{color:#5aa9ff}}
h2{{font-size:15px;text-transform:uppercase;letter-spacing:.04em;color:#8b93a1;
margin:34px 0 12px}}
.recent{{margin-top:14px;background:#171a21;border:1px solid #232733;border-radius:12px;
overflow:hidden}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th{{text-align:left;color:#8b93a1;font-weight:600;font-size:11px;text-transform:uppercase;
letter-spacing:.04em;padding:12px 16px;border-bottom:1px solid #232733}}
td{{padding:10px 16px;border-bottom:1px solid #232733;vertical-align:top}}
tr:last-child td{{border-bottom:0}}
td.msg{{color:#8b93a1;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.tag{{display:inline-block;background:#2a1d1f;color:#ff8a8a;border:1px solid #4a2a2e;
border-radius:6px;padding:2px 8px;font-size:11px;font-family:ui-monospace,monospace}}
.empty{{padding:22px 16px;color:#8b93a1;text-align:center}}
</style></head><body><div class="wrap">
<h1>Bypassarr <span style="color:#8affa0">Cloudflare bypass</span></h1>
<div class="sub">in-memory stats since last restart · <a href="/stats?format=json">json</a></div>
<div class="grid">
{card('Requests', s['requests'])}
{card('Solved', s['solved'])}
{card('Cache hits', s['cache_hits'])}
{card('No challenge', s['no_challenge'])}
{card('Failed', s['failed'])}
{card('Cache hit rate', f"{hit_rate}%")}
</div>
<div class="meta">
<div><span>Uptime</span><span><code>{escape(uptime)}</code></span></div>
<div><span>Cached domains</span><span><code>{s['cache_size']}</code> (TTL {s['cache_ttl_seconds']}s)</span></div>
<div><span>Concurrency</span><span><code>{s['active_solves']}</code> active / <code>{s['max_concurrent'] or '&#8734;'}</code> max · peak <code>{s['peak_concurrent']}</code></span></div>
<div><span>Warm pool</span><span><code>{escape(wp_text)}</code></span></div>
<div><span>Response cache</span><span><code>{s.get('response_cache_size', 0)}</code> entries · <code>{s.get('response_cache_hits', 0)}</code> hits / <code>{s.get('response_cache_misses', 0)}</code> misses</span></div>
<div><span>Engine (Camoucat)</span><span><code>{escape(s['engine_version'])}</code></span></div>
<div><span>Bypassarr</span><span><code>{escape(s['flaresolverr_version'])}</code></span></div>
</div>
{failures_html}
</div></body></html>"""


def serve_until_stopped(handler, host, port):
    """Let in-flight responses flush on SIGTERM before closing idle browsers."""
    from waitress import create_server, wasyncore
    from waitress.channel import HTTPChannel
    from waitress.server import BaseWSGIServer

    channels = {}
    default_threads = max(8, (flaresolverr_service.MAX_CONCURRENT_SOLVES or 4) * 4)
    try:
        threads = max(4, int(os.environ.get('WAITRESS_THREADS', default_threads)))
    except ValueError:
        threads = default_threads
    server = create_server(handler, host=host, port=port, map=channels,
                           threads=threads,
                           asyncore_use_poll=True,
                           # Waitress uses an exclusive length limit.
                           max_request_body_size=BaseRequest.MEMFILE_MAX + 1)
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        while channels and not stopping:
            wasyncore.loop(timeout=0.5, map=channels, use_poll=True, count=1)
        deadline = time.monotonic() + 20
        for channel in list(channels.values()):
            if isinstance(channel, BaseWSGIServer):
                channel.accepting = False
        while any(isinstance(c, HTTPChannel) and (c.requests or c.writable())
                  for c in list(channels.values())):
            if time.monotonic() >= deadline:
                logging.warning('Shutdown grace period expired')
                break
            wasyncore.loop(timeout=0.1, map=channels, use_poll=True, count=1)
    finally:
        signal.signal(signal.SIGTERM, previous)
        server.task_dispatcher.shutdown(timeout=1)
        wasyncore.close_all(channels)
        storage = flaresolverr_service.SESSIONS_STORAGE
        deadline = time.monotonic() + 6
        for sid in storage.session_ids():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                storage.destroy(sid, deadline=time.monotonic() + min(1.5, remaining))
            except TimeoutError:
                continue


if __name__ == "__main__":
    # check python version
    if sys.version_info < (3, 9):
        raise Exception("The Python version is less than 3.9, a version equal to or higher is required.")

    # fix for HEADLESS=false in Windows binary
    # https://stackoverflow.com/a/27694505
    if os.name == 'nt':
        import multiprocessing
        multiprocessing.freeze_support()

    # fix ssl certificates for compiled binaries
    # https://github.com/pyinstaller/pyinstaller/issues/7229
    # https://stackoverflow.com/q/55736855
    ca_bundle = certifi.where()
    os.environ["REQUESTS_CA_BUNDLE"] = ca_bundle
    os.environ["SSL_CERT_FILE"] = ca_bundle

    # validate configuration
    log_level = os.environ.get('LOG_LEVEL', 'info').upper()
    log_file = os.environ.get('LOG_FILE', None)
    log_html = utils.get_config_log_html()
    headless = utils.get_config_headless()
    server_host = os.environ.get('HOST', '0.0.0.0')
    server_port = int(os.environ.get('PORT', 8191))

    # configure logger
    logger_format = '%(asctime)s %(levelname)-8s %(message)s'
    if log_level == 'DEBUG':
        logger_format = '%(asctime)s %(levelname)-8s ReqId %(thread)s %(message)s'
    if log_file:
        log_file = os.path.realpath(log_file)
        log_path = os.path.dirname(log_file)
        os.makedirs(log_path, exist_ok=True)
        logging.basicConfig(
            format=logger_format,
            level=log_level,
            datefmt='%Y-%m-%d %H:%M:%S',
            handlers=[
                logging.StreamHandler(sys.stdout),
                logging.FileHandler(log_file)
            ]
        )
    else:
        logging.basicConfig(
            format=logger_format,
            level=log_level,
            datefmt='%Y-%m-%d %H:%M:%S',
            handlers=[
                logging.StreamHandler(sys.stdout)
            ]
        )

    # disable warning traces from urllib3
    logging.getLogger('urllib3').setLevel(logging.ERROR)

    logging.info(f'Bypassarr {utils.get_flaresolverr_version()}')
    logging.debug('Debug log enabled')
    if (not os.environ.get('BYPASSARR_API_TOKEN')
            and server_host not in ('127.0.0.1', '::1', 'localhost')):
        logging.warning('BYPASSARR_API_TOKEN is unset while HOST=%s; keep port %s private.',
                        server_host, server_port)

    # Get current OS for global variable
    utils.get_current_platform()

    # test browser installation and reuse its launched browser for the warm pool
    startup_proxy = None
    if env_proxy_url is not None:
        startup_proxy = {"url": env_proxy_url}
        if env_proxy_username is not None or env_proxy_password is not None:
            startup_proxy["username"] = env_proxy_username
            startup_proxy["password"] = env_proxy_password
    flaresolverr_service.test_browser_installation(
        seed_warm_pool=os.environ.get('WARM_BROWSER', 'true').lower() != 'false',
        proxy=startup_proxy,
    )

    # restore unexpired anonymous cookie cache entries if COOKIE_CACHE_FILE is set
    loaded_cookies = flaresolverr_service._load_cookie_cache()
    if loaded_cookies:
        logging.info('Loaded %d cached origin(s) from COOKIE_CACHE_FILE', loaded_cookies)

    # start bootle plugins
    # plugin order is important
    app.install(logger_plugin)
    app.install(error_plugin)
    prometheus_plugin.setup()
    if prometheus_plugin.PROMETHEUS_ENABLED:
        app.install(prometheus_plugin.prometheus_plugin)

    # pre-import curl_cffi off the boot path when HTTP_PROBE_FIRST=true
    flaresolverr_service.warm_http_probe()

    # start webserver
    # default server 'wsgiref' does not support concurrent requests
    # https://github.com/FlareSolverr/FlareSolverr/issues/680
    # https://github.com/Pylons/waitress/issues/31
    class WaitressServerPoll(ServerAdapter):
        def run(self, handler):
            serve_until_stopped(handler, self.host, self.port)
    with flaresolverr_service.SESSIONS_STORAGE.idle_reaper(), warm_browser.running():
        run(app, host=server_host, port=server_port, quiet=True, server=WaitressServerPoll)
