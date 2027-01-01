import logging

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
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 50]
)


def serve(port, host='127.0.0.1'):
    start_http_server(port=port, addr=host)
    while True:
        time.sleep(600)


def start_metrics_http_server(prometheus_port: int, prometheus_host: str = '127.0.0.1'):
    host = (prometheus_host or '127.0.0.1').strip() or '127.0.0.1'
    logging.info(f"Serving Prometheus exporter on http://{host}:{prometheus_port}/metrics")
    from threading import Thread
    Thread(
        target=serve,
        kwargs=dict(port=prometheus_port, host=host),
        daemon=True,
    ).start()
