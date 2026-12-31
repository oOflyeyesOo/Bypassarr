# Firefox window creation and release

See the [window reuse follow-up](WINDOW-REUSE.md) for the fresh-context experiment and extended benchmark.

The [552 ms trace](ROTATION-TIMINGS.md) measured the time spent opening the next page. It overlapped the request's 611 ms wait for a rotating slot. That historical trace cannot reveal the internal Firefox call stack.

## Where the time goes

The installed Firefox package handles Playwright's `Browser.newPage` in `modules/juggler/TargetRegistry.js`. Its `_newPageInternal` opens a browser window with `Services.ww.openWindow`, waits for window readiness and waits for the browser target to appear. A blank page still initializes the browser interface.

The [process probe](../bench/results/pageprobe.jsonl) created 18 blank pages in fresh contexts with two browsers on one driver, without visiting any site. Page creation took a median 295.5 ms. Every sample showed a new Web Content process. The Playwright page event arrived near the end of the call. For samples 6 through 11 (zero-based), the previous context closed before creating the next. In the remaining samples it closed afterwards.

The [thread probe](../bench/results/pagethreads.jsonl) found most of the measured parent CPU work on the browser main thread. The eleventh context took 1,022 ms to create before its page took another 544 ms. The [Firefox profiler](../bench/results/firefox-js-log.txt) sampled browser initialization, DOMContentLoaded listeners, custom elements, style calculations and toolbar code. Samples include overlapping call stacks. The profiler adds overhead, so its times are excluded from the benchmarks.

Probe records use milliseconds for context, page and event. The CPU arrays use Linux clock ticks for existing processes or threads that accumulated more than two ticks during the measurement. The process probe also lists newly observed processes. These are sampling diagnostics and exclude processes that exited before the second snapshot.

## Experiments

Disabling optional sidebar and animation preferences did not improve the [blank-page median](../bench/results/pageui.jsonl). Those preferences stayed unchanged.

The [early cleanup trial](../bench/results/pageoverlap.jsonl) started closing the previous window during preparation on ordinary rotations. On the tenth lease the pool still waits for close before refilling. The [longer preparation delay trial](../bench/results/pagegrace.jsonl) also gave active requests up to 750 ms before background work starts. Release wakes preparation immediately. Both trials used the same image with different environment settings. Keep their files separate because the image digest alone cannot distinguish those settings.

## Extended comparison

The [raw traces](../bench/results/window-final.jsonl) contain two fresh 40-request batches per configuration. The second pass reversed the order. Each container used CPUs 0 and 1, a two-CPU quota, 3 GiB memory, 1 GiB shared memory and no external network. CPU affinity does not reserve exclusive cores. Each render checked the JavaScript result, status and final URL.

Run `python bench/summarize_burst.py bench/results/window-final.jsonl` to reproduce the pooled statistics. The field `requests_ge_1s` counts client times of at least 1,000 ms, including the boundary. P95 is the 76th fastest request of 80. Memory peak includes startup and after-burst memory is the median of two readings one second after rendering ended.

| Build | Median ms | P95 ms | Worst ms | ≥1 s | Peak MiB | After burst MiB | CPU ms/page |
|---|---:|---:|---:|---:|---:|---:|---:|
| Chrome `674282aa313e` | 475 | 608 | 784 | 0 | 391 | 369 | 939.5 |
| Previous shared driver `b34f5ef3a40d` | 592 | 994 | 1,404 | 3 | 1,055 | 964.5 | 1,165.9 |
| Updated shared driver `edfc9a4aae18` | 479 | 876 | 1,039 | 3 | 1,056 | 917.5 | 1,002.8 |
| Updated two drivers `edfc9a4aae18` | 467 | 701 | 854 | 0 | 1,120 | 997 | 931.3 |

Both shared-driver batches improved at the median (592 to 532.5 ms and 591.5 to 453 ms). P95 rose by 16 ms in the first pass and fell by 324 ms in the second. The updated shared driver saved 64 MiB at peak and 79.5 MiB after the burst against the updated two-driver configuration.

Median standby checks fell from 81 to 33 ms and median slot wait from 384.5 to 335.5 ms. Background page creation rose from 427 to 463.5 ms. The gain came from changing when work competed with requests. Firefox still opens a complete window per page.

The three remaining slow requests all occurred in the first updated shared-driver batch. Requests 12, 39 and 40 took 1,006, 1,039 and 1,022 ms. All slots were occupied for 771, 803 and 672 ms respectively. Changing the preferred-slot timeout cannot shorten these waits. The second batch peaked at 845 ms. These measurements do not establish a sub-second bound.

Rotating pools now default to a 750 ms preparation delay. Other pools retain 150 ms. An explicit `WARM_PREPARE_DELAY_SECONDS` overrides both defaults. The two-driver configuration remains available for deployments that favor tail latency over memory savings.
