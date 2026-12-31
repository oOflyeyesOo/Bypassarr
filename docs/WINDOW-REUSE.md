# Firefox window reuse with isolated contexts

The [memory soak](MEMORY-SOAK.md) compares heap settings over longer 360-request runs.

The local fork has an optional Docker build that opens a new tab in the slot's existing Firefox window. Each tab belongs to a fresh Playwright context. The adapter checks that the tab has the requested Firefox context ID, belongs to the new context's page set and has no opener. The service waits for release before changing focus, closes the previous context and its popups before checkout, and keeps the periodic close-before-refill path.

This requires a build-time change to the pinned Firefox TargetRegistry module. A different module digest stops the optional build. The feature defaults off. Named sessions stay separate. Sharing a browser process does not provide a process boundary between tenants.

## Final extended runs

The [final traces](../bench/results/reuse-stagger.jsonl) cover two uninterrupted 120-page fork runs with one 120-page Chrome run between them. All 360 locally rendered pages passed. The fork used two rotating slots, one shared driver and window reuse. CPU includes the fixture client.

| Build | Requests | Median ms | P95 ms | Worst ms | ≥1 s | Peak MiB | CPU ms/page |
|---|---:|---:|---:|---:|---:|---:|---:|
| Fork `239e360f327d` | 240 | 235 | 413 | 650 | 0 | 1,012 | 495.9 |
| Chrome `674282aa313e` | 120 | 423 | 508 | 575 | 0 | 400 | 819.8 |

The first fork run peaked at 484 ms and the second at 650 ms. Each alternated twelve groups of ten leases between the two browsers. Median page creation was 134.5 ms and median slot wait was 145 ms. The fork processed more requests than Chrome, so the maxima cover different sample sizes. These observations do not guarantee a latency ceiling.

An [intermediate 120-page run](../bench/results/reuse-120.jsonl) had one 1,384 ms request, including 1,133 ms waiting for a slot. A test reproduced a scheduling race where a browser finishing cleanup could take over just before the other browser's tenth lease. This can put both cleanups close together. The final scheduler gives the active browser a bounded opportunity to finish its handoff, reserving the refilled browser for rotation. That preference consumes part of the existing wait budget. Slot numbers were first recorded on the final build, so the exact cause of the earlier outlier remains uncertain.

## Controlled comparison before the final scheduling fix

[400 validated renders](../bench/results/reuse-final.jsonl) ran in ten fresh containers. Each configuration ran twice in opposite order with 40 sequential requests per batch. The fixture checked JavaScript output, final URL and HTTP status with external networking disabled. Docker used CPUs 0 and 1, a two-CPU quota, 3 GiB of memory and 1 GiB of shared memory.

| Configuration | Median ms | P95 ms | Worst ms | CPU ms/page | Peak MiB | After burst MiB |
|---|---:|---:|---:|---:|---:|---:|
| Chrome `674282aa313e` | 386 | 545 | 617 | 799.6 | 440 | 397 |
| Prior shared driver `edfc9a4aae18` | 445.5 | 713 | 817 | 874.6 | 1,015 | 907 |
| Two drivers `4ece2adc0ee3` | 450 | 711 | 785 | 848.7 | 1,153 | 1,005.5 |
| Shared driver, reuse off `4ece2adc0ee3` | 461 | 717 | 787 | 944.1 | 1,134 | 887.5 |
| **Shared driver, reuse on** `4ece2adc0ee3` | **236** | **370** | **521** | **519.3** | **1,010** | **835.5** |

Compare the last two rows to isolate the setting. Median background page creation fell from 360 to 133 ms and median time waiting for a slot fell from 349.5 to 144 ms. These intervals overlap. The reuse batches peaked at 521 and 520 ms. No configuration reached one second, including the older image that had spikes in the [previous experiment](FIREFOX-WINDOWS.md).

P95 is the 76th sorted observation of 80. Memory peak includes startup. After-burst memory is the median of readings one second after each burst. Host load can vary between runs.

## Isolation checks

Firefox's native `about:support` window count was one with reuse enabled and two with it disabled while both contexts were open. The Docker checks verified cookies, local and session storage, IndexedDB, Cache Storage, window name, absence of a page opener, popup closure, and recovery after the last tab closed. A separate service check passed 25 anonymous requests and verified named-session persistence. Closing one rotating browser kept the other usable and closing the last stopped the shared driver.

The fork passed 520 tests and 71 subtests with one opt-in test skipped. Chrome passed 488 tests and 92 subtests.

## Reproduction

In the sibling fork, use `docker build --build-arg FIREFOX_WINDOW_REUSE=true -t fork-test .` or enable the four environment settings documented in its README and rebuild with Compose. Run the following from the Chrome checkout, omitting `--reuse-window` for the control.

```sh
python bench/render_burst.py --count 40 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window fork-test
python bench/summarize_burst.py bench/results/reuse-final.jsonl
python bench/summarize_burst.py bench/results/reuse-stagger.jsonl
```
