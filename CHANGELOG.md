# Bypassarr changelog

## 3.9.3 — release candidate

### Upgrade notes

- Chrome checks TLS certificates by default. Check existing environment overrides. Install the correct CA if your network uses TLS inspection.
- The server now admits eight persistent sessions by default, counting concurrent launches. Use `MAX_SESSIONS` to change that ceiling. Zero disables the limit.
- Idle sessions now actually expire after 30 minutes by default. Closing a browser discards its cookies and proxy settings. Recreate expired sessions with their original configuration. Set `SESSION_IDLE_TTL_SECONDS=0` to disable expiry.
- Allow 35 seconds for container shutdown. A SIGTERM stops new connections and allows up to 20 seconds for outstanding HTTP responses before cleanup. Long requests may still be interrupted.
- JSON bodies over 100 KiB receive HTTP 413. Malformed JSON receives HTTP 400. Invalid API parameters still use the FlareSolverr-style error response. Supply a string session ID and string cookie names and values.

### Fixes and verification

- Chrome gets a bounded opportunity to remove its temporary socket directory before forced process termination. Both two-hour runs verified 10,000 responses each. See [measurements and memory limitations](docs/BENCHMARKS.md).
- Idle cleanup skips busy, refreshed and replaced sessions. A completed request resets its inactivity timer. New generated session IDs use UUIDv4.
- Browser proxy credentials are restricted to matching proxy prompts. Request logs omit unknown fields and credential containers. Normal logging skips debug response serialization.
- Short request budgets now explain the minimum remaining time without attributing the error to queue contention.
- Updated certifi and moved the Linux image to Debian 13. Pinned the tested nodriver and aiohttp versions.
- The release workflow tests and scans one image, then promotes that artifact to the version, commit and latest tags. See the [release guide](docs/RELEASE.md) for validation and rollback.
