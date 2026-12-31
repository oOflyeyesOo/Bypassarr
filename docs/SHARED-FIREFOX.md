# Two rotating windows in one Firefox parent

The [3,000-page follow-up](EXTENDED-MEMORY.md) supersedes the selection below. It tests staggered native window replacement and Chrome pool recovery.

The local Camoufox fork supports an optional single Firefox parent with two separate native windows. Firefox still uses child processes for web content and other services. Each slot gets an exclusive window lease, a separate tab and a fresh Playwright context for every request. The pinned window adapter uses a slot label to route each new context to its window and verifies ownership before returning the tab.

Closing one slot closes its contexts. The final lease stops the browser and driver. After a disconnect, old leases cannot close the replacement browser. A failed context close stays tracked for retry. The pool closes the shared browser if it cannot confirm teardown. A browser-wide failure can interrupt both slots. Named sessions and unpooled fallback requests launch separately.

## Measurements

The [selected build](#extended-soak) uses one heap minimization pass every 40 closes. The 360-page runs below document how the earlier full-trim versions compared with two Firefox parents.

The [three-way comparison](../bench/results/shared-firefox-soak.jsonl) used 360 sequential local JavaScript renders per configuration in separate containers. The two fork configurations used the same image and the [4 MiB allocator profile](MEMORY-SOAK.md). Chrome used its normal single slot. Docker used two CPUs pinned to 0 and 1, 3 GiB of memory, 1 GiB of shared memory and no external network. The benchmark checked the number of Firefox parent processes before rendering and validated page content, HTTP status and URL on each request.

| Build and configuration | Median ms | P95 ms | Worst ms | Peak MiB | Active median MiB | After burst MiB | CPU ms/page |
|---|---:|---:|---:|---:|---:|---:|---:|
| Chrome `674282aa313e` | 378 | 456 | 595 | 415 | 361.5 | 346 | 729.2 |
| Two parents `cd11c04821db` | 234.5 | 391 | 749 | 976 | 825.4 | 798 | 470.7 |
| One parent, original cleanup `cd11c04821db` | 234 | 668 | 963 | 646 | 570.5 | 535 | 469.5 |
| One parent, adjusted cleanup `14385e9c90e0` | 208 | 292 | 776 | 684 | 633.8 | 551 | 369.4 |

The original single-parent run saved 330 MiB at peak but slowed P95 by 277 ms. All 33 requests over 500 ms were in the first two positions of a ten-request cycle. The adapter requests an explicit process-wide memory trim on every tenth page close, including when the native windows stay open. Both slots share that pause.

Peak is the cgroup high-water mark including startup. Active memory is the median of 52 samples taken every seventh request and at the end. After-burst memory is sampled one second after the fixture exits. P95 is the 342nd fastest of 360. These measurements describe one local workload on a shared host.

The [adjusted cleanup run](../bench/results/shared-firefox-40.jsonl) used the same settings and 360 requests. The updated adapter requests a full trim every 40 closed pages only in shared-parent mode. Firefox's own garbage collection stays enabled. Peak memory rose 38 MiB compared with the first single-parent build and remained 292 MiB below two parents. That closes 52% of the 561 MiB peak gap to Chrome. Eight requests exceeded 500 ms. Each occurred one or two requests after a trim boundary. The slowest request still took 27 ms longer than the two-parent maximum.

## Extended soak

Each row below is a fresh 720-page run under the same limits. P95 and P99 are the times at or below which 95% and 99% of requests finished. Peak measures the entire container. Active memory is the median of samples taken every seven requests and at the end of the burst, excluding startup.

| Build | Median ms | P95 ms | P99 ms | Worst ms | Over 500 ms | Peak MiB | Active MiB | After burst MiB | CPU ms/page |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| [Chrome](../bench/results/chrome-720.jsonl) | 387 | 470 | 515 | 579 | 10 | 423 | 366 | 352 | 742 |
| [One parent, full trim every 40](../bench/results/shared-firefox-720.jsonl) | 213.5 | 302 | 788 | 1,014 | 18 | 688 | 630 | 552 | 384 |
| [One parent, one pass every 13](../bench/results/shared-firefox-spread.jsonl) | 220.5 | 481 | 580 | 698 | 27 | 678 | 610.1 | 592 | 398.1 |
| [**One parent, one pass every 40**](../bench/results/shared-firefox-light.jsonl) | **208.5** | **270** | 545 | 691 | 12 | 683 | 634.5 | 577 | **361.4** |

The selected image `805a172b9d13` reduced P99 by 243 ms compared with the full trim every 40 closes. All 720 pages completed in under a second. All 12 requests over 500 ms were within two requests of a cleanup boundary. Chrome used 260 MiB less peak memory and finished its slowest page 112 ms faster. Shared Firefox used 51% less CPU time per page. Its active median rose from 615.6 to 649.6 MiB between the first and last thirds. Post-burst memory was 25 MiB higher than with full trims.

All 18 requests over 500 ms in the 40-close run fell within two requests of a scheduled trim. Page 561 was the only one over a second. It spent 683 ms navigating, 233 ms processing the page and 88 ms checking standby readiness. These timings show where the delay surfaced. The benchmark does not directly measure GC pauses.

Active memory in that run increased from 615.9 MiB in the first third to 646.7 MiB in the last third. Post-burst memory was within 1 MiB of the shorter run. This test covers sequential local rendering only. It cannot rule out long-term growth or predict concurrent load.

### Cleanup trials

Firefox's full trim sends repeated memory-pressure notifications across successive event loop turns. [Mozilla source](https://github.com/mozilla-firefox/firefox/blob/main/xpcom/base/nsMemoryReporterManager.cpp#L2535-L2588). The single-pass trials request one heap minimization notification per interval. The 13-close trial (`477947372bcb`) improved the worst case but increased the number of requests over half a second by 50%. Its slowest request spent 491 ms waiting for the preferred slot.

## Isolation and shutdown

The real-browser test observed two native windows while four separate contexts were open. Same-origin cookies did not transfer. Closing one slot preserved the other. A controlled browser close simulated a disconnect and stopped both slots. Closing stale leases left the new parent usable, then the final close stopped the driver.

The service passed 25 anonymous storage checks and named-session persistence. A separate test verified isolated IndexedDB, Cache Storage, window name, opener state, cookies and web storage, popup cleanup and reopening after last-tab close. The fork passed 523 tests and 71 subtests with one opt-in test skipped. The Chrome checkout passed 492 tests and 92 subtests.

## Reproduction

Build the sibling fork with `docker build --build-arg FIREFOX_WINDOW_REUSE=true -t fork-test .`. Run the following from Bypassarr. Omit `--shared-browser` to use two Firefox parents.

```sh
python bench/render_burst.py --count 720 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --shared-browser --compact-heap --node-semi-space-mib 4 fork-test
python bench/render_burst.py --count 720 --cpuset 0,1 674282aa313e
python bench/summarize_burst.py bench/results/shared-firefox-soak.jsonl
python bench/summarize_burst.py bench/results/shared-firefox-40.jsonl
python bench/summarize_burst.py bench/results/chrome-720.jsonl
python bench/summarize_burst.py bench/results/shared-firefox-720.jsonl
python bench/summarize_burst.py bench/results/shared-firefox-spread.jsonl
python bench/summarize_burst.py bench/results/shared-firefox-light.jsonl
```

The fork README documents the optional Compose settings and the Docker lifecycle test. The setting defaults off. Page storage isolation is not a substitute for separate processes between mutually untrusted tenants.
