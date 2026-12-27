# Standalone image size implementation plan

> **For agentic workers:** Use subagent-driven-development to implement this plan task by task.

**Goal:** Get below 1,000,000,000 bytes of Docker-reported local disk usage with a bundled browser.

**Architecture:** Compare isolated local build variants against a frozen baseline. Keep the application and browser driver constant. Change one packaging decision per experiment.

**Tech stack:** Docker Desktop, Linux/amd64, Debian Bookworm, Python 3.13, Chrome, Xvfb.

**Spec:** User-approved standalone local disk target; current runtime contract in `Dockerfile`.

## Global constraints

Keep `bypassarr:latest`, existing worktree edits, and running services intact. No publishing, fake dependency packages, browser downloads on startup, privileged containers or removal of security updates. Preserve the non-root user, health check and arm64 build path. Avoid raw logs and secrets in reports.

## Review focus

Check for mismatched Docker metrics, missing dynamically loaded libraries, broken fonts/screenshots, leaked browser processes after session teardown, and platform-specific packaging regressions.

### 1. Establish the baseline — read-only specialists

- [ ] Record `docker image inspect bypassarr:latest --format '{{.Id}} {{.Size}}'`, `docker image ls --tree bypassarr:latest` and `docker history bypassarr:latest`. Verify which byte count matches local usage. Baseline `88bc0a516b39`: 1,197,440,144 bytes, requiring at least 197,440,145 bytes saved.
- [ ] Inventory installed package files after pruning, count hardlinks once, and trace reverse dependencies for the largest libraries in `Dockerfile:13-43`.
- [ ] Compare that inventory with process mappings during local rendering under Xvfb. Treat absence from a trace as a lead, not proof of safe removal.

### 2. Select experiments — lead and packaging specialist

- [ ] Review evidence before building. Start with the largest supported package reduction. Reject changes requiring broken package metadata or weakening runtime protections.
- [ ] Use a temporary Dockerfile outside the checkout and unique local tags. Build a control from the same working tree and compare browser/base versions. Keep `Dockerfile:45-78` unchanged for the first experiment.
- [ ] Measure each candidate with the same commands as the baseline. If needed, compare a minimal multi-stage runtime or Debian Chromium separately. Record bytes saved, not sums of overlapping projections.

### 3. Validate and decide — independent verifier and lead

- [ ] Compare control and candidate startup, `/health`, `/stats?format=json`, fonts, screenshot output and local HTML rendering using offline fixtures. Confirm no missing shared objects or browser processes left after sessions close.
- [ ] Run `bench/local_pages.py` inside isolated containers with and without `--session`; compare repeated medians and failure counts. Test cookie and proxy behavior with local fixtures only.
- [ ] Only propose a production `Dockerfile` change after reviewing measured results. Verify arm64 independently before claiming support. Run `$env:PYTHONPATH='src'; .venv\Scripts\python.exe -m unittest discover -s tests -t .` once on the settled change.
- [ ] Report exact image IDs, sizes, check outcomes and remaining gaps. If no variant meets the target, retain the baseline. Only automate the size threshold on a runner with equivalent Docker storage accounting.
