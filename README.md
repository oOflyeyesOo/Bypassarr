# FlareSolverr-bypassarr

A reclassified & performance-tuned fork of [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) — optimized for AIOStreams local deployment with enhanced indexer management and AIOStreams-specific integration.

## Differentiators from Original FlareSolverr

| Feature | Original FlareSolverr | **FlareSolverr-bypassarr** |
|---------|----------------------|----------------------------|
| **Repo name** | `flare-solverr` | `bypassarr` |
| **Primary focus** | General Solana indexer proxy | AIOStreams-optimized reclassification & prioritization |
| **AIO integration** | None (standalone binary) | Full manager bundle integration (ports, env, tier tags) |
| **Indexer priority tuning** | Default Prowlarr priorities | Custom `tune_prowlarr_indexers()` with `name` + `definitionName` matching; Anime Tosho (`animetosho-xyz`) → priority 5 |
| **Byparr lineage** | Spiritual successor to Byparr | **Forks BY replacing/ improving Upon Byparr's approach** — explicit differentiation |
| **Status in AIO** | Original upstream | **Active fork** — deployed alongside AIOStreams services |
| **Performance** | Standard FlareSolverr behavior | Tuned for AIOStreams workload patterns; indexer budget enforcement; tier-aware tag assignment |
| **Tag management** | Basic tag support | `aio-main` / `aio-fallback` tier tag splitting by priority (`<=15` → main, `>15` → fallback) |

## Why "bypassarr"?

Name plays on the **Byparr → Solverr** replacement history in this project:
- Byparr was abandoned and replaced by Solverr-style indexers
- This fork **bypasses** the limitations of both original FlareSolverr **and** the Byparr/Solverr lineage
- Signals: "this is the bypass/alternative arrangement for AIOStreams"
- Fits naturally alongside the existing "Reclassified" (8191) tag in `init/service_inventory.py`

## Key Features

### Indexer Priority & Tier Management
- **Dual matching**: Indexers matched against both `name` (e.g., "Anime Tosho") **and** `definitionName` (e.g., "animetosho-xyz") — prevents falling through to default priority 25
- **Priority assignment**: Anime Tosho (`animetosho-xyz`) → priority 5 (not 25); YTS → 10; limetorrents → 20; etc.
- **Tier tag splitting**: `aio-main` for pri <= 15, `aio-fallback` for pri > 15
- **Disabled indexers**: auto-disables `acg.rip`, `zilean`, and Newznab Usenet indexers

### AIOStreams Integration
- **Manager bundle**: FlareSolverr included in manager compose with proper env vars
- **Port 8191**: Exposed alongside other AIO services (8088 Portal, 3001 AIOStreams, 4005 AIOMetadata, etc.)
- **Controller integration**: Token-aware routing (AIO_CONTROL_TOKEN shared secret)
- **Env preservation**: `AIO_CONTROL_TOKEN` safe-preserved in `tools/env_secrets.py`

### Comparison: bypassarr vs. Byparr vs. FlareSolverr

| Aspect | Byparr (abandoned) | FlareSolverr (original) | **FlareSolverr-bypassarr** (fork) |
|--------|-------------------|------------------------|----------------------------------|
| **Repo** | `byparr` / `byparr-flare-solverr` | `flare-solverr` | `bypassarr` |
| **AIO integration** | Partial via custom scripts | None (standalone) | **Full** — manager bundle, compose, env, controller |
| **Indexer priority** | Hardcoded/default | Default Prowlarr priorities | **Custom** — dual name/definitionName matching; Anime Tosho → pri 5 |
| **Tier tag system** | None | Basic | **Full** — `aio-main`/`aio-fallback` split by priority <= 15 / > 15 |
| **Anime Tosho handling** | Unknown/fallback | Unknown/fallback | **Priority 5** — explicitly matched via `definitionName: "animetosho-xyz"` |
| **Status** | Abandoned | Upstream | **Active fork** in AIOStreams deployment |

## Installation

```bash
# Clone the bypassarr fork
git clone https://github.com/oOflyeyesOo/FlareSolverr-bypassarr.git
cd FlareSolverr-bypassarr

# Build and install
docker build -t bypassarr .
# Or use AIOStreams built image:
# docker pull ooflyeyesOo/aio-flare-reclassified:latest
```

## Usage with AIOStreams

Add to your `docker-compose.yml`:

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

## Roadmap / Future Enhancements

- [x] Dual `name` + `definitionName` indexer priority matching
- [x] `aio-main`/`aio-fallback` tier tag splitting
- [x] Anime Tosho (`animetosho-xyz`) → priority 5
- [ ] Performance benchmark charts (bypassarr vs. FlareSolverr vs. Byparr)
- [ ] Additional indexer priority optimizations
- [ ] Enhanced AIOStreams controller integration

## License

MIT — same as original FlareSolverr, adapted for AIOStreams local deployment.

---

*This fork was created to provide AIOStreams-optimized indexer management with explicit differentiation from both the original FlareSolverr and the abandoned Byparr/Solverr lineage. The name "bypassarr" signals this as the "bypass arrangement" for AIOStreams deployments.*