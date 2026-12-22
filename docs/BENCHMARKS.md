# Bypassarr benchmarks

**v3.9.3 release candidate** · [Request times](#request-times) · [Two-hour stability test](#two-hour-stability-test) · [December JavaScript timeout](#december-javascript-timeout) · [Earlier comparisons](#earlier-comparisons)

On local pages, a typical request took **912 ms** when it launched Chrome and **50 ms** when it reused an open browser. All **10,000** requests in the two-hour stability test returned the expected content. These tests measure local browser work. Public sites add network delays and can return different pages.

## Request times

Each request fetched a different local page. The test checked the HTTP status and a unique piece of text, so returning a previous page would count as a failure. One warm-up request is excluded.

| One request at a time | Correct responses | Typical time (median) | Slowest request |
| --- | ---: | ---: | ---: |
| Launch a new browser each time | 10 of 10 | 912 ms | 1,058 ms |
| Reuse an open browser session | 10 of 10 | 50 ms | 325 ms |

A millisecond (ms) is one thousandth of a second. The median is the middle of the sorted times. For these ten-request samples, the test's 95th percentile (p95) is the slowest observation.

### Four requests at a time

Four workers using four browser sessions verified **200 of 200 responses** at **14.12 requests per second** across all five rounds. This rate counts completed requests across all workers. Lower response times and higher completion rates are better.

| Round | Correct responses | Time for the whole round | Median per request | 95% finished within |
| --- | ---: | ---: | ---: | ---: |
| 1 | 40 of 40 | 2.86 s | 277 ms | 456 ms |
| 2 | 40 of 40 | 3.80 s | 386 ms | 598 ms |
| 3 | 40 of 40 | 2.51 s | 265 ms | 300 ms |
| 4 | 40 of 40 | 2.49 s | 231 ms | 300 ms |
| 5 | 40 of 40 | 2.50 s | 246 ms | 297 ms |

The last column is p95 for that round. In round 1, at least 38 of 40 requests finished within about 456 ms. The [load test record](../bench/results/3.9.3-load.txt) contains per-round statistics, so a single p95 for all 200 requests cannot be calculated from it.

## Two-hour stability test

The [stability test](../bench/results/3.9.3-soak.jsonl) deliberately spaced out requests over two hours to check reliability. Four sessions were closed and replaced after every 1,000 pages. The load test above ran separately without those pauses.

| What we checked | Result |
| --- | --- |
| Correct page returned | 10,000 of 10,000 |
| Browser socket files left after cleanup | Zero at all 10 checks |
| Processes and open file handles after cleanup | Back to the starting 5 processes and 35 handles at all 10 checks |
| Peak container memory | 1,027 MiB, about 1 GiB |
| Container memory after the test | 92 MiB at test exit, about 78 MiB later while idle |

The previous build also returned all 10,000 pages, but left 41 Chrome socket directories behind. The candidate now asks Chrome to close gracefully before forcing it to stop.

**Memory still warrants monitoring.** After closing the sessions, anonymous memory (data held in RAM outside the file cache) rose from 64.69 MiB at the first check to 79.59 MiB at the tenth. The measurements include the test driver. Two hours cannot establish whether that growth levels off over longer deployments.

The candidate also passed [Prowlarr integration](TESTING.md#live-prowlarr-integration) with a synthetic indexer, plus local checks for restart, shutdown during a request, cookie isolation, browser crashes and timeout recovery.

## December JavaScript timeout

**The December 20 timeout did not recur in the December 21 follow-up.** The original record lacks detailed timings for each browser step, so the exact cause remains unconfirmed.

| Bypassarr test | Public JavaScript demo | Public login demo |
| --- | --- | --- |
| [Dec 20, 2026 recheck](../bench/results/challenges/2026-12-20-recheck.jsonl) | Timed out after 57.92 s | Passed in 9.85 s |
| [Dec 21, 2026 repeat test](../bench/results/challenges/2026-12-21-suite-repeat3.jsonl) | 3 of 3 passed in 10.16–10.64 s | 3 of 3 passed in 5.49–10.38 s |

The Dec 20 label `js_timeout` means the public page still showed a challenge when the browser reached its deadline. That label alone cannot tell us whether JavaScript execution failed. The Dec 21 file records the solver name but omits the image ID and version. It predates the v3.9.3 candidate.

The v3.9.3 candidate passed all three [local JavaScript checks](../tests/docker_javascript.py). They cover text generated on page load, a delayed update and a delayed redirect. The two public demos were not rerun on this exact candidate.

## Earlier comparisons

### Public demos on December 21, 2026

Each service made three attempts per page. All four returned the expected content on all six attempts. Times below are the middle of the three observations for each page, rounded to hundredths of a second. Three samples per page are too few for a reliable speed ranking.

| Service | JavaScript demo median | Login demo median |
| --- | ---: | ---: |
| Bypassarr | 10.26 s | 10.18 s |
| Byparr | 8.42 s | 8.13 s |
| FlareSolverr | 12.17 s | 11.93 s |
| Reclassified | 11.75 s | 11.79 s |

### Local pages on December 20, 2026

These older builds shared a test setup. Each time is a median for correct responses. The last column shows how many of the 40 concurrent requests returned the correct page. A quick response can still contain the wrong content.

| Service | New browser or client | Reused session | Four workers | Correct with four workers |
| --- | ---: | ---: | ---: | ---: |
| Bypassarr (Chrome) | 937 ms | 60 ms | 289 ms | 40 of 40 |
| FlareSolverr 3.5.2 | 2,512 ms | 179 ms | 483 ms | 40 of 40 |
| Reclassified 3.9.0 | No correct responses | 82 ms | 204 ms | 38 of 40 |
| Byparr | 3,204 ms | Session creation failed | Could not run | Could not run |
| Obscura | 12 ms | 13 ms | Exited early | 4 of 40 |

The current candidate ran separately. Use the older table for comparisons within that test only. For older experiments, build IDs and individual timings, run `git show 53adbb4:docs/BENCHMARKS.md` in this repository.

## Test environment and records

The v3.9.3 measurements used Linux amd64 image `8269e8c80fa4`, Chrome 159.0.8154.112 and nodriver 0.50.99. Docker allowed two CPUs, 3 GiB of memory and 1 GiB of shared memory. The local pages ran inside the container with external networking disabled.

[Reproduce the local tests](RELEASE.md#reproduce-local-validation) · [Browse the raw results](../bench/results/README.md)
