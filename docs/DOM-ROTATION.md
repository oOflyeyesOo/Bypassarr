# DOM reads and browser cleanup

See the [follow-up on the 921 ms request and rotation memory](HANDOFF-PERFORMANCE.md) for the next 320-request comparison.

## Consecutive local rendering

Each row contains two batches of 30 anonymous requests to a local JavaScript page. All 300 responses passed the rendered text, URL and HTTP status checks. Each container had a two-CPU quota, affinity to CPUs 0 and 1, 3 GiB of memory and no external network. Lower is better for every column. P95 is the 57th time after sorting each set of 60.

| Build | Page processing median (ms) | Total median (ms) | P95 (ms) | Slowest (ms) | CPU (ms/page) | Peak (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| Chrome before | 80 | 450 | 583 | 756 | 885 | 437 |
| Chrome updated | 23 | 363.5 | 484 | 921 | 751 | 442 |
| Camoufox, one slot | 17.5 | 442 | 1,610 | 1,909 | 928 | 803 |
| Camoufox, two slots round-robin | 34 | 392 | 793 | 1,788 | 932 | 1,258 |
| Camoufox, two slots with rotation | 19.5 | 448 | 654 | 709 | 917 | 1,126 |

Chrome processing fell 71% and CPU time fell 15%. The slowest sample increased 22%. That request spent 280 ms checking standby and 162 ms processing the page, with additional delays across setup, navigation and response. The second updated batch peaked at 501 ms. A lower P95 does not guarantee a lower maximum.

### Chrome

A valid DOM snapshot with no matches used to trigger another set of individual queries. The service now distinguishes explicit nulls from missing fields. Partial and malformed results still use the fallback, and a denial already reported in a partial snapshot is preserved.

A [separate 60-request profile](../bench/results/dom-confirmation.jsonl) recorded zero individual selector lookups during page processing. Processing stayed at 23 ms median. End-to-end P95 was 488 ms and the slowest request took 803 ms. These instrumented samples are excluded from the table.

The Chrome control is `8194d132146d` and the new build is `ab1d02f3c597`. Other edits were made to the working tree during this comparison. These are whole-build measurements. The [earlier CPU report](CPU-BENCHMARKS.md) compared CPU placement on the same code. Its 24% and 22% decreases were improvements in elapsed time.

### Camoufox fork

The installed Camoucat 159.0-beta.48 browser calls `minimizeMemoryEveryTenthPage` in Juggler's `TargetRegistry.js`. Memory cleanup after closes 10 and 20 blocked the next standby checks. The browser stayed alive and the context count did not grow.

For the fork only, set `WARM_POOL_SIZE=2` and `WARM_POOL_ROTATE=true` to opt in. Sequential requests stay on one browser until the next purge boundary. The other browser takes over while the first closes its old context and refills. The service still creates isolated contexts and leaves the browser's memory cleanup enabled. The count is a scheduling hint. Extra tabs and concurrent requests can move the boundary.

Rotation cut P95 by 59% and the maximum by 63% against one slot. Peak memory increased by 323 MiB. Round-robin had the fastest fork median. The single-browser default is unchanged.

The fork controls combine two images with rotation off, `b4e8e51a2983` and `830270ecd979`. Both used the same engine, service, browser version and utility code. Only the latter's rotation results are in the table. The initial rotation experiment returned a browser too early and stalled for 1,695 ms on request 12. Its 30 samples remain in [batch A](../bench/results/dom-rotation-a.jsonl). [Batch B](../bench/results/dom-rotation-b.jsonl) includes both final rotation runs. The summary tool groups exact image IDs separately.

## Public HTML

All 12 checks passed. Each median covers three sequential anonymous requests, spaced one second apart. The client verified the expected page text, final URL and HTTP 200. These small samples include network latency. See [public results and traces](../bench/results/dom-public.txt).

| Public page | Chrome updated | Fork with rotation |
|---|---:|---:|
| example.com | 216 ms | 451 ms |
| httpbin.org/html | 224 ms | 357 ms |

## Repeat locally

```sh
python bench/render_burst.py --count 30 --cpuset 0,1 ab1d02f3c597
python bench/render_burst.py --count 30 --cpuset 0,1 --pool-size 2 --rotate 830270ecd979
python bench/summarize_burst.py bench/results/dom-rotation-b.jsonl
```
