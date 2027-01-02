# Integrations and API

Bypassarr accepts the FlareSolverr `/v1` request format, so Prowlarr, AIOStreams, and other FlareSolverr clients can use it without client-side changes.

## Client URL

- From your own computer (browser or curl): `http://127.0.0.1:8191`
- From another container on the same user-defined Docker network: `http://bypassarr:8191` (the Compose service name)

## Connect Prowlarr

1. In Prowlarr, go to **Settings > Indexer Proxies > + > FlareSolverr**.
2. Set **Host** to `http://bypassarr:8191` (shared Docker network) or `http://127.0.0.1:8191` (host networking).
3. Add a **Tag**, such as `bypassarr`. Prowlarr only uses a proxy on indexers that carry the same tag.
4. Apply that tag to each indexer that should route through Bypassarr.

`BYPASSARR_API_TOKEN` is unset by default so that Prowlarr and AIOStreams work without extra configuration (see the comment in [`.env.example`](../.env.example)). Set it only if your client can send a bearer token or `X-API-Key` header.

## Connect AIOStreams

For AIOStreams stacks that use Prowlarr, configure the FlareSolverr indexer proxy inside Prowlarr as described above. For AIOStreams setups that set a FlareSolverr URL directly, use the base URL without `/v1`:

- Shared Docker network: `http://bypassarr:8191`
- Shared host network: `http://127.0.0.1:8191`

## Stats dashboard

Open [http://127.0.0.1:8191/stats](http://127.0.0.1:8191/stats) for request counts, cache hits, active browsers, uptime and recent failures. Use `GET /stats?format=json` for the same data as JSON. The dashboard can show target hostnames, so keep it private or set `BYPASSARR_API_TOKEN`.

![Bypassarr stats dashboard with request counts and cache hits](../resources/stats-dashboard.png)

## API quick start

```bash
curl -s -X POST http://127.0.0.1:8191/v1 \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

| Endpoint | Purpose |
| --- | --- |
| `POST /v1` | FlareSolverr-compatible command API (`request.get`, `request.post`, and session commands on `main`). |
| `GET /health` | Liveness check, returns `{"status": "ok"}`. |
| `GET /ready` | Readiness (concurrency, warm pool) without launching a browser. Returns 503 when not ready. |
| `GET /stats` | HTML dashboard. Add `?format=json` for JSON. Protected when `BYPASSARR_API_TOKEN` is set. |
| `GET /` | Version and detected browser user agent. |
| `GET :8192/metrics` | Prometheus metrics, when `PROMETHEUS_ENABLED=true`. |
