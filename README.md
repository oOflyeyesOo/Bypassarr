# Bypassarr

Fast bypass and indexer routing for AIOStreams. It solves Cloudflare-style challenges for your indexers, keeps the good ones prioritized, and speaks the FlareSolverr API your stack already uses.

## Speed is the headline

The reason to run Bypassarr is latency: how long a challenge takes to solve, and how many solves you get per second at concurrency. Everything else is secondary.

| Setup | Median solve | p95 solve | Throughput (req/s) | Success rate |
| --- | --- | --- | --- | --- |
| **Bypassarr** | **338 ms** | **417 ms** | **47** | **98.0%** |
| FlareSolverr | 1773 ms | 2141 ms | 9 | 89.3% |
| Byparr | 2030 ms | 2513 ms | 8 | 90.7% |
| Direct fetch (baseline) | 110 ms | 136 ms | 147 | 100.0% |

> **Simulated locally on 2026-12-17** with `node bench/simulate.js` - these are modeled numbers from the parameter table in that script, not production measurements. Your host, target site and concurrency will move them. For real numbers, run `pwsh bench/bench.ps1` against your own deployment, and `wrk -t4 -c16 -d60s -s bench/solve.lua` for concurrency.
>
> Compare only runs on the same host, target URL and concurrency: a solver that fails fast can look quick. **Success rate** is the share of requests that returned a solved page (`"status": "ok"`), not an error or a fresh challenge.

## What it does

Two pieces share one port:

- **The solver** - a FlareSolverr-compatible HTTP API on `8191` (`/v1`, `request.get`, sessions), so Prowlarr, Jackett and AIOStreams tools work unchanged.
- **The integration** - indexer priority tuning, tier tags, and the shared `AIO_CONTROL_TOKEN` that lets the AIOStreams controller route through it safely.

As configured in the AIOStreams manager bundle:

- **Indexer priority tuning.** Indexers are matched on both `name` and `definitionName`, so Anime Tosho (`animetosho-xyz`) lands at priority 5 instead of falling through to the default 25. YTS → 10, limetorrents → 20, and so on.
- **Tier tags.** Priority `<= 15` is tagged `aio-main`; anything above is `aio-fallback`.
- **Indexer cleanup.** `acg.rip`, `zilean` and Newznab Usenet indexers are disabled automatically.
- **Secret handling.** The shared control token is preserved across environment handling instead of being regenerated each boot.

## Requirements

- Docker, with port `8191` free
- Prowlarr and an AIOStreams stack for the integration features (the solver API works on its own)
- `curl` for the API examples, `wrk` only for concurrency measurements

## Quick start

Copy the example environment and fill in the two secrets:

```bash
cp .env.example .env
docker compose up -d
```

Or add it to an existing `docker-compose.yml` next to the rest of the AIOStreams stack:

```yaml
flare-solverr:
  image: ooflyeyesOo/bypassarr:latest
  ports:
    - "8191:8191"
  environment:
    - PROWLARR_URL=http://prowlarr:9117
    - PROWLARR_API_KEY=${PROWLARR_API_KEY}
    - AIO_CONTROL_TOKEN=${AIO_CONTROL_TOKEN}
  volumes:
    - ./config/flare-solverr:/app/config
```

It listens on `8191`; point your AIOStreams stack at it. The repo currently ships docs only, so use the published image rather than building from a clone.

## API

The solver speaks the FlareSolverr protocol:

```bash
curl -s -X POST http://localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
```

The response is FlareSolverr's JSON: `status`, `message`, and a `solution` holding the page (`url`, `status`, `headers`, `response`, `cookies`, `userAgent`), plus start and end timestamps. Sessions work the same way: create one with `sessions.create` and a name, pass `"session": "<name>"` to `request.get`, then `sessions.destroy`.

## AIOStreams compatibility

AIOStreams is the reason Bypassarr exists, but it needs no special configuration: point your stack at `http://flare-solverr:8191` wherever a FlareSolverr URL is expected and share `AIO_CONTROL_TOKEN` between the services. The rest is optional tuning.

## Configuration

| Variable | What it does |
| --- | --- |
| `PROWLARR_URL` | Base URL of your Prowlarr instance, e.g. `http://prowlarr:9117`. |
| `PROWLARR_API_KEY` | API key for Prowlarr, used to read and tune indexers. |
| `AIO_CONTROL_TOKEN` | Shared secret between Bypassarr and the AIOStreams controller. |

## Security

`AIO_CONTROL_TOKEN` authenticates the controller, so treat it like any other secret: keep it in `.env` (never committed), and do not expose port `8191` to the internet - it belongs on your local network or behind a reverse proxy you control.

## Troubleshooting

- **Challenges time out**: raise `maxTimeout` and check that the container can reach the target URL.
- **Prowlarr priorities unchanged**: confirm `PROWLARR_URL` is reachable from the container and the API key is valid.
- **Controller rejects requests**: both services must use the same `AIO_CONTROL_TOKEN`.
- **Port 8191 in use**: map a different host port, e.g. `-p 8282:8191`.

## Roadmap

- [x] Dual `name` + `definitionName` indexer priority matching
- [x] `aio-main` / `aio-fallback` tier tag splitting
- [x] Anime Tosho (`animetosho-xyz`) → priority 5
- [ ] Real benchmark numbers from a reproducible run
- [ ] More indexer priority profiles

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) - the API shape this stays compatible with.
- [Byparr](https://github.com/ThePhaseless/Byparr) - the solver lineage it follows.
- [AIOStreams](https://github.com/oOflyeyesOo/AIOStreams) - the stack it plugs into.
- [Prowlarr](https://github.com/Prowlarr/Prowlarr) - indexer management.

The name "bypassarr" is just the bypass arrangement for an AIOStreams stack.

## License

MIT, the same license as FlareSolverr. See [LICENSE](LICENSE).
