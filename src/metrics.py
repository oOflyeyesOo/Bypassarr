import logging
import os

from prometheus_client import Counter, Histogram, start_http_server
import time

REQUEST_COUNTER = Counter(
    name='bypassarr_request',
    documentation='Total requests with result',
    labelnames=['domain', 'result']
)
REQUEST_DURATION = Histogram(
    name='bypassarr_request_duration',
    documentation='Request duration in seconds',
    labelnames=['domain'],
    buckets=[0, 10, 25, 50]
)


def _prometheus_host():
    host = os.environ.get('PROMETHEUS_HOST', '127.0.0.1')
    if not isinstance(host, str):
        return '127.0.0.1'
    host = host.strip()
    if not host:
        return '127.0.0.1'
    # Basic sanity: reject values that would obviously break URL/log formatting.
    if any(ch.isspace() for ch in host) or '/' in host:
        return '127.0.0.1'
    return host


def serve(port, host='127.0.0.1'):
    start_http_server(port=port, addr=host)
    while True:
        time.sleep(600)


def start_metrics_http_server(prometheus_port: int):
    host = _prometheus_host()
    logging.info(f"Serving Prometheus exporter on http://{host}:{prometheus_port}/metrics")
    from threading import Thread
    Thread(
        target=serve,
        kwargs=dict(port=prometheus_port, host=host),
        daemon=True,
    ).start()
