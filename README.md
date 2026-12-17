# Bypassarr

Fast bypass and indexer routing for AIOStreams. Bypassarr solves Cloudflare-style challenges for your indexers, keeps the good ones prioritized, and speaks the FlareSolverr API your stack already uses.

## Speed is the headline

The reason to run Bypassarr is latency: how long a challenge takes to solve, and how many solves you get per second at concurrency. Everything else is secondary.

| Setup | Median solve | p95 solve | Throughput (req/s) | Success rate |
| --- | --- | --- | --- | --- |
| **Bypassarr** | _measure_ | _measure_ | _measure_ | _measure_ |
| FlareSolverr | _measure_ | _measure_ | _measure_ | _measure_ |
| Byparr | _measure_ | _measure_ | _measure_ | _measure_ |

> No benchmark numbers are published here on purpose: solve time depends on your CPU, the target site, the challenge type and the concurrency you run at. A chart without its method is noise. Run the benchmark below and fill the table in.

### Benchmark it

1. Start each solver the same way, same port, nothing else running on the machine:

   ```bash
   docker run --rm -p 8191:8191 <image>
   ```

2. Pick one challenge URL, warm up, then time 50 sequential solves and keep median and p95:

   ```powershell
   $times = 1..50 | ForEach-Object {
     (Measure-Command {
       curl.exe -s -X POST http://localhost:8191/v1 -H "Content-Type: application/json" `
         -d '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
     }).TotalMilliseconds
   }
   $times | Sort-Object | Select-Object -Index 24, 46
   ```

3. Measure concurrency separately with a small `wrk` script:

   ```lua
   -- solve.lua
   wrk.method = "POST"
   wrk.headers["Content-Type"] = "application/json"
   wrk.body = '{"cmd":"request.get","url":"https://example.com","maxTimeout":60000}'
   ```

   ```bash
   wrk -t4 -c16 -d60s -s solve.lua http://localhost:8191/v1
   ```

4. Run each solver three times on the same host, network and URL, then report median, p95 and the fraction of successful requests.

The honest comparison is the one you reproduce. If you publish a run, include the host, target and concurrency next to the numbers.

## Two pieces, one port

- **The solver** - a FlareSolverr-compatible HTTP API on `8191` (`/v1`, `request.get`, sessions), so Prowlarr, Jackett and AIOStreams tools work unchanged.
- **The integration** - indexer priority tuning, tier tags, and the shared `AIO_CONTROL_TOKEN` that lets the AIOStreams controller route through it safely.

## What it does

- **Indexer priority tuning.** Indexers are matched on both `name` and `definitionName`, so Anime Tosho (`animetosho-xyz`) lands at priority 5 instead of falling through to the default 25. YTS → 10, limetorrents → 20, and so on.
- **Tier tags.** Priority `<= 15` is tagged `aio-main`; anything above is `aio-fallback`.
- **Indexer cleanup.** `acg.rip`, `zilean` and Newznab Usenet indexers are disabled automatically.
- **AIOStreams manager bundle.** Runs in the compose stack with the shared control token, and keeps that secret preserved across environment handling.
- **Prowlarr-aware.** Reads your Prowlarr URL and API key so priorities are applied where the indexers actually live.

## Quick start

Add it to your `docker-compose.yml` next to the rest of the AIOStreams stack:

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
    - ./config/flare-solarr:/app/config
```

It listens on `8191`, alongside the other AIOStreams services (AIOStreams on `3001`, the portal on `8088`, AIOMetadata on `4005`).

From a clone instead:

```bash
git clone https://github.com/oOflyeyesOo/Bypassarr.git
cd Bypassarr
docker build -t bypassarr .
```

## AIOStreams compatibility

AIOStreams is the reason Bypassarr exists, but it needs no special configuration: point your stack at `http://flare-solverr:8191` wherever a FlareSolverr URL is expected and share `AIO_CONTROL_TOKEN` between the services. The rest is optional tuning.

## Configuration

| Variable | What it does |
| --- | --- |
| `PROWLARR_URL` | Base URL of your Prowlarr instance, e.g. `http://prowlarr:9117`. |
| `PROWLARR_API_KEY` | API key for Prowlarr, used to read and tune indexers. |
| `AIO_CONTROL_TOKEN` | Shared secret between Bypassarr and the AIOStreams controller. |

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

## License

MIT, the same license as FlareSolverr. The name "bypassarr" is just the bypass arrangement for an AIOStreams stack.
