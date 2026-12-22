# Bypassarr 3.9.3 release guide

## Upgrade and sizing

Review [the changelog](../CHANGELOG.md) before upgrading. Check existing environment values, especially `IGNORE_CERTIFICATE_ERRORS`, and record the currently deployed image digest before replacing it. Sessions and cookies live in memory. A restart requires clients to recreate their sessions.

Start with two CPUs, 3 GiB of memory and 1 GiB shared memory for four simultaneous local browser sessions. Set both `MAX_SESSIONS=4` and `MAX_CONCURRENT_SOLVES=4` for this starting point. Reduce both on smaller hosts. The 1 GiB smoke test covers a limited workload. Page size and browser activity affect memory. The per-session RSS setting only checks on reuse and cannot enforce a container-wide memory budget.

During the two-hour candidate test, anonymous memory after session cleanup rose from 64.69 MiB at the first rotation to 79.59 MiB at the tenth. The container used 92 MiB at test exit and approximately 78 MiB later while idle. These readings include the test driver while it was running. Monitor memory over longer deployments.

Keep the unauthenticated API private. The Docker image runs as a non-root user. Chrome runs with its internal sandbox disabled. Drop capabilities, enable no-new-privileges and restrict outbound traffic. Keep private URLs blocked in production.

## Reproduce local validation

Run the [offline and Docker tests](TESTING.md) first. Run the following from the repository root in Bash on a Docker host with Linux cgroup v2. The local fixture needs loopback access. This container has no external network or published ports.

```bash
set -euo pipefail
docker build -t bypassarr:candidate .
python3 tests/smoke.py bypassarr:candidate
cid=$(docker run -d --rm --network none --cap-drop ALL --security-opt no-new-privileges \
  --shm-size 1g --cpus 2 --memory 3g -e ALLOW_PRIVATE_URLS=true bypassarr:candidate)
trap 'docker stop -t 35 "$cid" >/dev/null' EXIT
docker exec "$cid" curl -fsS --retry 20 --retry-delay 1 --retry-connrefused http://127.0.0.1:8191/health
docker cp bench/release.py "$cid:/tmp/release.py"
docker cp bench/soak.py "$cid:/tmp/soak.py"
docker exec "$cid" python -u /tmp/soak.py | tee soak.jsonl
docker exec "$cid" cat /sys/fs/cgroup/memory.events
docker exec "$cid" python /tmp/release.py 5
```

The two-hour soak sends 2,500 batches of four distinct loopback requests and replaces all four sessions every 1,000 responses. It verifies page content and HTTP status. Inspect samples at each cleanup for persistent memory, process or descriptor growth. Check for zombies, failed requests, and OOM kills. CPU seconds are cumulative. The separate unpaced benchmark measures throughput.

## Security review

The local Python audit reported no known advisories after the certifi update. Trivy 0.77.0 reported one critical and 107 high findings for installed Debian packages, with no fixed versions listed. These are package findings. Reachability was not established. The critical entry was [CVE-2026-6653 in libxml2](https://security-tracker.debian.org/tracker/CVE-2026-6653). Debian lists it as a minor issue for trixie. Keep the higher scanner rating visible for review. Recheck the image at publication and rebuild when fixes ship.

## Publication and rollback

1. Review the exact diff and test records. Exclude unrelated handoffs and benchmark files. Confirm that `package.json` contains `3.9.3`.
2. Run the GitHub workflow manually for a verification-only pass. Review open security findings and confirm that the target host architecture matches the tested Linux amd64 build.
3. After approval, push the reviewed commit and its matching `v3.9.3` tag. The tag workflow runs the suite, smoke checks and scan. A high or critical finding with an available fixed version blocks promotion. The publish job loads the tested image, checks its version and pushes the commit SHA, `3.9.3` and `latest` to `ghcr.io/ooflyeyesoo/bypassarr`. It pulls and compares each image ID.
4. Smoke-test the pulled version on a disposable host using `python3 tests/smoke.py ghcr.io/ooflyeyesoo/bypassarr:3.9.3`. Record the registry digest and publish the changelog with the release. Verify health and client integration before switching production traffic.
5. For rollback, pin the deployment image to the previous recorded digest, restore its environment settings, recreate only the Bypassarr service, and verify `/health` and a controlled client request. Preserve the configuration volume. Avoid relying on a previous semantic version tag because earlier workflows only published SHA and latest tags.
