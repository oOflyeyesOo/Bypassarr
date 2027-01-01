import logging
import os
import urllib.parse

from bottle import request
from dtos import V1RequestBase, V1ResponseBase
import log_redact

PROMETHEUS_ENABLED = os.environ.get('PROMETHEUS_ENABLED', 'false').lower() == 'true'
PROMETHEUS_PORT = int(os.environ.get('PROMETHEUS_PORT', 8192))
PROMETHEUS_HOST = os.environ.get('PROMETHEUS_HOST', '127.0.0.1')
REQUEST_COUNTER = None
REQUEST_DURATION = None


def setup():
    global REQUEST_COUNTER, REQUEST_DURATION
    if PROMETHEUS_ENABLED:
        from metrics import start_metrics_http_server, REQUEST_COUNTER as rc, REQUEST_DURATION as rd
        REQUEST_COUNTER = rc
        REQUEST_DURATION = rd
        if PROMETHEUS_HOST not in ('127.0.0.1', '::1', 'localhost'):
            logging.warning('PROMETHEUS_HOST=%s exposes unauthenticated metrics on port %s.',
                            PROMETHEUS_HOST, PROMETHEUS_PORT)
        start_metrics_http_server(PROMETHEUS_PORT, PROMETHEUS_HOST)


def prometheus_plugin(callback):
    """
    Bottle plugin to expose Prometheus metrics
    https://bottlepy.org/docs/dev/plugindev.html
    """
    def wrapper(*args, **kwargs):
        actual_response = callback(*args, **kwargs)

        if PROMETHEUS_ENABLED:
            try:
                export_metrics(actual_response)
            except Exception as e:
                logging.warning("Error exporting metrics: " + log_redact.redact_text(str(e)))

        return actual_response

    def export_metrics(actual_response):
        if not isinstance(actual_response, dict):
            return
        res = V1ResponseBase(actual_response)

        if res.startTimestamp is None or res.endTimestamp is None:
            # skip management and healthcheck endpoints
            return

        domain = "unknown"
        if res.solution and res.solution.url:
            domain = parse_domain_url(res.solution.url)
        else:
            # timeout error
            raw = request.json
            req = V1RequestBase(raw if isinstance(raw, dict) else {})
            if req.url:
                domain = parse_domain_url(req.url)

        run_time = (res.endTimestamp - res.startTimestamp) / 1000
        REQUEST_DURATION.labels(domain=domain).observe(run_time)

        result = "unknown"
        msg = res.message or ""
        low = msg.lower()
        if msg == "Challenge solved!":
            result = "solved"
        elif "(cached" in low:
            result = "cache_hit"
        elif "(no browser needed)" in low:
            result = "no_browser"
        elif msg == "Challenge not detected!":
            result = "not_detected"
        elif msg.startswith("Error"):
            result = "error"
        REQUEST_COUNTER.labels(domain=domain, result=result).inc()

    def parse_domain_url(url):
        parsed_url = urllib.parse.urlparse(url)
        return parsed_url.hostname or "unknown"

    return wrapper
