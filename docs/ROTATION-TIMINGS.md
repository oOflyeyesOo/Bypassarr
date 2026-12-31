# Rotation timing investigation

The [Firefox window investigation](FIREFOX-WINDOWS.md) follows the 552 ms page creation trace into the browser and compares cleanup timing.

The [previous 902 ms request](LATENCY-FOLLOWUP.md) had one combined browser acquisition timer. That trace cannot be split retroactively. The instrumented control showed the same pattern at request 12 of its first batch. Of 797 ms elapsed, 580 ms went to waiting for the preferred browser. The incoming tab took 63 ms to create its context and 610 ms to open its page. Much of that work ran during the wait.

## Reading the trace

| Field | What it measures |
|---|---|
| `preferred_wait` | Time allowed for the preferred rotating browser to finish releasing a previous request |
| `pool_wait` | Time waiting for any busy or launching slot to signal readiness |
| `slot_wait` | Sum of both waits per request, including zero when checkout was immediate |
| `background_context` | Time to create the isolated browser context for the tab received |
| `background_page` | Time to create the page in that context |

The last two fields overlap requests and can include startup work. Never add them to request latency. Each component summary uses only samples with that field. Older images that lack the markers show `rotation_ms: null`.

## Scheduling

Previously, a request could wait up to 600 ms for one releasing browser before starting the pool's two-second wait, even if a different browser became available first. The updated scheduler starts the first-available wait immediately when every slot is occupied. It preserves the preference when a ready browser is available as a fallback. The browser count, shared driver and fresh-context policy are unchanged.

In a controlled scheduler test, both slots started busy. The peer became ready after 50 ms and the preferred slot after 500 ms. Across five trials per image, the original scheduler took the preferred slot every time (501 ms median). The update took the peer every time (51 ms median). This isolates queue behavior with simulated readiness events. It does not measure rendering speed.

Three preliminary 40-page runs informed the decision. The [shorter preference](../bench/results/slotcap.jsonl) charged request 10 for a 353 ms wait before switching browsers. [Immediate switching](../bench/results/slotdirect.jsonl) left both slots unavailable for 1,778 ms on request 21. [Delayed refill](../bench/results/slotdelay.jsonl) peaked at 2,124 ms on request 3, before the first scheduled rotation. None of those changes was retained. The [initial diagnostic batch](../bench/results/slotdiag.jsonl) is separate from the comparison below.

## Extended comparison

The [raw results](../bench/results/rotation-final.jsonl) cover two passes in opposite order. Each batch used a fresh container with two CPUs pinned to 0 and 1, 3 GiB memory, 1 GiB shared memory and networking disabled. The fixture verified JavaScript output, final URL and HTTP status. Other workloads were active on the host.

Run `python bench/summarize_burst.py bench/results/rotation-final.jsonl` to pool the raw timings by image and settings. P95 is the 76th fastest request of 80. Peak memory includes startup. After-burst memory is the median of two readings one second after the fixture finished.

| Build | Median ms | P95 ms | Slowest ms | Peak MiB | After burst MiB | CPU ms/page |
|---|---:|---:|---:|---:|---:|---:|
| Chrome `674282aa313e` | 383.5 | 545 | 725 | 389 | 370 | 796.1 |
| Original scheduler, shared driver `bb147890835d` | 536.5 | 862 | 1,002 | 1,049 | 866 | 1,049.6 |
| Updated scheduler, shared driver `b34f5ef3a40d` | 521 | 845 | 1,007 | 1,092 | 858 | 1,031.7 |
| Updated scheduler, two drivers `b34f5ef3a40d` | 538.5 | 734 | 843 | 1,206 | 949 | 996.3 |

Sharing saved 114 MiB at peak and 91 MiB after the burst on the same updated image. The shared driver's peak rose 43 MiB from the original scheduler. Two drivers had lower P95 and worst-case latency.

Four of the 80 shared-driver control requests incurred both waits. No updated request did. All 320 renders had matching traces. The updated fork also passed 25 anonymous storage-isolation checks, named-session persistence, independent browser shutdown and final driver shutdown.

With the shared driver, median slot wait fell from 357.5 to 327 ms and P95 from 588 to 552 ms. Median background page creation rose from 374 to 407.5 ms. Requests 12, 22 and 32 measured 797, 638 and 691 ms in the first control batch and 1,002, 870 and 736 ms in the second. The updated batches measured 547, 450 and 522 ms, then 758, 673 and 417 ms at those positions.

The slowest updated request was number 35 in the first batch. It spent 611 ms on preferred wait, 99 ms on standby checks, 100 ms navigating, 142 ms processing and 50 ms responding. The 552 ms of background page creation overlaps the wait. The median and P95 differences changed direction between passes. These samples show the remaining long waits and do not establish a consistent end-to-end speedup.
