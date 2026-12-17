# Bypassarr

Fast bypass and indexer routing for AIOStreams. It solves Cloudflare-style challenges for your indexers, keeps the good ones prioritized, and speaks the FlareSolverr API your stack already uses.

## Speed is the headline

The reason to run Bypassarr is latency: how long a challenge takes to solve, and how many solves you get per second at concurrency. Everything else is secondary.

| Setup | Median solve | p95 solve | Throughput (req/s) | Success rate |
| --- | --- | --- | --- | --- |
| **Bypassarr** | _to be measured_ | _to be measured_ | _to be measured_ | _to be measured_ |
| FlareSolverr | _to be measured_ | _to be measured_ | _to be measured_ | _to be measured_ |
| Byparr | _to be measured_ | _to be measured_ | _to be measured_ | _to be measured_ |

> No benchmark numbers are published here on purpose: solve time depends on your CPU, the target site, the challenge type and the concurrency you run at. A chart without its method is noise. Run the benchmark below and fill the table in. **Success rate** is the share of requests that returned a solved page (`"status": "ok"`), not an error or a fresh challenge.

### Benchmark it

Requirements: Docker, `curl`, and `wrk` for the concurrency numbers. Benchmark one solver at a time on the same host, network and challenge URL - never two at once on one machine.

1. Start each solver with its own host port, using the image and tag from that project's own docs:

   ```bash
   docker run --rm -p 8191:8191 ooflyeyesOo/bypassarr:latest
   docker run --rm -p 8192:8191 <flaresolverr-image>
   docker run --rm -p 8193:8191 <byparr-image>
   ```

2. Warm up with a handful of requests before timing anything.

3. Time 50 sequential solves per run. The repo's script prints a ready-to-paste table row:

   ```powershell
   pwsh bench/bench.ps1 -Url http://localhost:8191/v1 -Label Bypassarr
   ```

   The same loop by hand:

   ```bash
   for i in $(seq 1 50); do
     curl -s -o /dev/null --max-time 90 -w '%{time_total}\n' \
       -X POST http://localhost:8191/v1 -H 'Content-Type: application/json' \
       -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
   done
   ```

   Sort the 50 times: the median is the mean of #25 and #26, p95 is #48 (nearest rank).

4. Measure concurrency separately:

   ```bash
   wrk -t4 -c16 -d60s -s bench/solve.lua http://localhost:8191/v1
   ```

5. Repeat the whole sequence three times per solver and keep the median run. When you publish a result, include the host, the target URL and the concurrency next to the numbers - the honest comparison is the one you reproduce.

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
- [ ] Published benchmark charts from a reproducible run
- [ ] More indexer priority profiles

## Credits

- [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) - the API shape this stays compatible with.
- [Byparr](https://github.com/ThePhaseless/Byparr) - the solver lineage it follows.
- [AIOStreams](https://github.com/oOflyeyesOo/AIOStreams) - the stack it plugs into.
- [Prowlarr](https://github.com/Prowlarr/Prowlarr) - indexer management.

The name "bypassarr" is just the bypass arrangement for an AIOStreams stack.

## License

MIT, the same license as FlareSolverr. See [LICENSE](LICENSE).
