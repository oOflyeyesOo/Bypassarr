# Rust and Python browser rendering

## Chrome background pages and idle memory

Chrome 159 started bundled background pages and a separate address-bar popup even for a blank headless window. The Rust Chrome build now skips those by default. Set `CHROME_BACKGROUND_UI=true` to restore them. The browser still creates one fresh context per anonymous request. Preparing the next tab is optional.

### Same-image comparison

Image `bf6cc43ba9ce` from Rust commit `0d47995` ran 120 continuous requests per configuration and 90 prewarmed requests per configuration with a 500 ms pause after each response. Only the background UI setting changed within each pair. The default is off.

| Traffic | Prewarm | Background UI | Median ms | p95 ms | CPU ms/request | Idle MiB | Peak MiB |
|---|---|---|---:|---:|---:|---:|---:|
| Continuous | Off | On | 306 | 503 | 667 | 114.8 | 209.3 |
| Continuous | Off | Off | 139 | 210 | 298 | 102.9 | 142.6 |
| Continuous | On | On | 307 | 452 | 640 | 152.6 | 203.8 |
| Continuous | On | Off | 128 | 208 | 282 | 117.4 | 141.4 |
| Spaced | On | On | 51 | 128 | 699 | 150.2 | 202.7 |
| Spaced | On | Off | 56 | 138 | 371 | 115.1 | 140.9 |

For continuous prewarmed traffic CPU fell 56%. User time fell from 327 to 154 core-ms per request and system time fell from 313 to 128. The extra settled memory for prewarming fell from 37.8 to 14.5 MiB. Spaced median latency increased by 5 ms in this pair and stayed below the earlier 61 ms target.

[Original UI continuous](chrome-current-original-continuous.jsonl) · [Original UI spaced](chrome-current-original-spaced.jsonl) · [Default continuous](chrome-current-trimmed-continuous.jsonl) · [Default spaced](chrome-current-trimmed-spaced.jsonl)

### Extended run

Image `018986238eb5` had the same executable SHA-256 as the rebuild. Each continuous mode rendered 300 requests. Prewarming used 318 core-ms per request at a 146 ms median and 249 ms p95. On demand used 315 core-ms at a 149 ms median and 258 ms p95. Settled memory was 120.3 and 107.3 MiB respectively. A further 120 spaced prewarmed requests had a 54 ms median and 166 ms p95. All measured requests passed the fixture checks.

[Extended continuous](chrome-lean-continuous.jsonl) · [Extended spaced](chrome-lean-spaced.jsonl) · [Earlier image continuous](chrome-control-continuous.jsonl) · [Earlier image spaced](chrome-control-spaced.jsonl)

Idle memory is the median of seven cgroup readings starting about four seconds after the last batch, one second apart. The earlier 68 MiB observation below used batch boundaries, which can capture unfinished work. CPU counters now include total, user and system microseconds after the two memory fields. Each run used the offline fixtures described below. These sequential runs on a shared host measure local rendering only.

```powershell
.venv/Scripts/python.exe bench/rust_compare.py bench/results/ui-repeat.jsonl --builds rust-chrome --targets optimized prepared --count 120 --idle --background-ui
.venv/Scripts/python.exe bench/rust_compare.py bench/results/default-repeat.jsonl --builds rust-chrome --targets optimized prepared --count 120 --idle
```

Use `--targets prepared --count 90 --pause-ms 500` in both commands for intermittent traffic. Choose unused output names for each run.

## Earlier Chrome tab preparation measurements

The same image (`86cbff9942bd`) ran both modes. On demand remains the default. Set `CHROME_PREWARM=true` for intermittent traffic when the additional idle memory is acceptable. Every prepared tab serves one request in a fresh context.

| Gap after response | Mode | Requests | Median ms | p95 ms | CPU ms/request | Median MiB | Peak MiB |
|---|---|---:|---:|---:|---:|---:|---:|
| 500 ms | On demand | 60 | 303 | 463 | 842 | 109 | 202 |
| 500 ms | Prepared | 60 | 61 | 195 | 879 | 177 | 203 |
| None | On demand | 120 | 362 | 507 | 740 | 136 | 204 |
| None | Prepared | 120 | 358 | 536 | 752 | 157 | 209 |

Each run used nine warmups and the fixtures below. The gap is excluded from latency. CPU includes background preparation and idle work. Median memory comes from three samples for spaced runs and five for continuous runs. The latter include unfinished preparation. Compare modes within each pair because host load varies across runs. The earlier 300-request results below used different images.

[Spaced results](chrome-spaced.jsonl) · [Continuous results](chrome-burst.jsonl)

```powershell
.venv/Scripts/python.exe bench/rust_compare.py bench/results/spaced-repeat.jsonl --builds rust-chrome --count 60 --targets optimized prepared --pause-ms 500
.venv/Scripts/python.exe bench/rust_compare.py bench/results/burst-repeat.jsonl --builds rust-chrome --count 120 --targets prepared optimized
```

## Original comparison

Rust Chrome had the lowest median, p95, CPU cost and peak memory on these local fixtures. Its optimized image completed all 300 measured requests in under 606 ms each. The baseline and optimized images both used fresh contexts.

| Service | Image ID | Median ms | p95 ms | p99 ms | Max ms | CPU ms/request | Median MiB | Peak MiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **Rust Chrome optimized** | e30435b66448 | **313** | **460** | **514** | **606** | **659** | **113** | **203** |
| Rust Chrome original | 05594844f92c | 392 | 605 | 679 | 847 | 803 | 134 | 231 |
| Rust Camoufox slim | 3a3e9530da26 | 1,388 | 1,673 | 1,905 | 2,266 | 943 | 361 | 524 |
| Python Chrome | 7706c480b66c | 488 | 840 | 1,046 | 1,108 | 1,020 | 707 | 801 |
| Python Camoufox | df22adc82538 | 460 | 1,839 | 2,082 | 2,306 | 1,064 | 787 | 887 |

Median and p95 show the time within which 50% and 95% of requests finished. CPU measures total core time across the service and its browser processes. Two busy cores can consume 600 CPU ms in 300 ms of wall time. Memory includes cgroup-accounted cache. Median memory uses 11 boundary samples, while peak covers the container lifetime including startup.

## What changed

Rust Chrome disables speculative spare renderers, sends independent setup commands together, moves the captured HTML into the response without cloning it and releases oversized pipe buffers. Setup must finish before navigation. Compared with the original, median latency fell 20.3%, p95 fell 23.9%, CPU per request fell 18.0% and peak memory fell 12.1%. These are observed differences across runs on a shared host. The individual changes were not independently isolated in the long runs.

| Median by fixture, ms | JavaScript | Redirect | 3,000 rows |
|---|---:|---:|---:|
| Rust Chrome optimized | 272 | 297 | 381 |
| Rust Chrome original | 323 | 375 | 448 |
| Rust Camoufox | 1,389 | 1,380 | 1,420 |
| Python Chrome | 382 | 458 | 666 |
| Python Camoufox | 452 | 455 | 481 |

- Chrome's optimized median stage times were 28 ms for context creation, 41 ms for the window, 71 ms for attachment and setup, 108 ms for navigation, 2 ms for DOM capture and 7 ms for disposal. Independent medians do not add up to total median latency. The slowest request spent 216 ms in context creation and 230 ms in navigation. These are the next areas to profile.
- Hidden targets reached a 211 ms median in a short trial but missed a JavaScript animation frame in the separate smoke test and peaked at 740 MiB. An extra blank window increased memory. Neither approach shipped in the optimized image.
- All four Python Chrome requests above one second were large DOMs. All 30 Python Camoufox requests above one second occurred at requests 11, 21, …, 301 including warmups, matching the ten-use cleanup cycle. The comparison uses one pool slot. It does not measure the optional rotating two-slot configuration.

## Method and reproduction

Run [rust_compare.py](../rust_compare.py) from the Bypassarr root with Docker Linux containers, cgroup v2 and the four local image tags listed in the script. Use a new output filename. The local Rust Chrome tag now points to the optimized build.

```powershell
.venv/Scripts/python.exe bench/rust_compare.py bench/results/repeat.jsonl --count 300
.venv/Scripts/python.exe bench/rust_compare.py bench/results/paired.jsonl --builds rust-chrome --targets spare optimized --count 300
```

The paired command toggles Chrome's spare-renderer setting on the current binary. Both variants retain the other changes. The original baseline used a different binary.

Each image ran alone with two CPU cores of quota, 3 GiB memory, 1 GiB shared memory and no external network. A separate client shared its loopback network. The fixture used trusted local pages only, with Chrome's sandbox opt-out for the isolated test. The harness requested one warm slot, disabled HTTP probing and clearance replay, and used unique URLs. It verified HTTP 200 in the solution and an externally scripted request-specific DOM marker, plus all rows on large pages. Nine warmups preceded 100 cycles of the three fixtures. No challenge solving or public sites were tested.

Client timing covers the API request through JSON decoding. CPU uses the cgroup usage delta over the measured batches, including background work and sampling overhead. The client is outside the service cgroup. Each JSONL record includes image identity, warmups, measured rows in milliseconds and samples of current MiB, peak MiB and cumulative CPU microseconds. The optimized run also includes per-request stage times in microseconds. Different service features and browser versions limit conclusions about language performance.

[Four baselines](rust-baseline.jsonl) · [Optimized Chrome](rust-optimized.jsonl) · [Target experiments](rust-targets.jsonl) · [Window and spare-renderer experiments](rust-window.jsonl)
