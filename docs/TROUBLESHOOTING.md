# Troubleshooting and safety

## Troubleshooting

- **Prowlarr cannot connect.** Inside a container, `127.0.0.1` means that container itself. Use `http://bypassarr:8191` on a shared Docker network.
- **Browser crashes or fails to start.** Confirm `--shm-size 1g` (`shm_size: 1gb` in Compose) is set, then check `docker logs bypassarr`.
- **Port 8191 is already in use.** Change the host-side port (`-p 127.0.0.1:8195:8191`) or set `BYPASSARR_PORT=8195`.
- **Requests queue slowly.** Raise `MAX_CONCURRENT_SOLVES` only if the host has spare CPU and RAM.
- **Intermittent delays on a 2-CPU limit.** See [CPU-BENCHMARKS.md](CPU-BENCHMARKS.md) for CPU placement measurements and an optional Compose override.
- **A challenge fails with a classified error.** Check `/stats` for the failure reason. The reason is reported instead of a generic timeout.

## Safety basics

- **Keep the port private.** Publish only on `127.0.0.1` or an internal Docker network. Set `BYPASSARR_API_TOKEN` if other hosts must reach it.
- **Private and metadata targets are blocked by default.** Loopback, private and cloud-metadata addresses are rejected unless `ALLOW_PRIVATE_URLS=true`.
- **Add network-level egress rules.** DNS can change between validation and connection, so keep internal subnets and metadata endpoints unreachable from the container.
- **Keep secrets out of Git.** Store proxy and API keys in `.env`, which is gitignored. Do not leave `LOG_HTML=true` or `LOG_LEVEL=debug` on permanently.
