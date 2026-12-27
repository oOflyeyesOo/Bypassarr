# Browser latency follow-up

The [rotation investigation](ROTATION-TIMINGS.md) separates slot waits from background tab preparation.

All [320 local JavaScript renders](../bench/results/latency-final.jsonl) passed. Each row combines two fresh containers with 40 back-to-back requests each. The second pass reversed the order. Each container had two CPUs pinned to 0 and 1, 3 GiB of memory, 1 GiB of shared memory and no external network.

| Build | Median ms | P95 ms | Slowest ms | CPU ms/page | Peak MiB | After burst MiB |
|---|---:|---:|---:|---:|---:|---:|
| Chrome control `a905a0a8a70c` | 378.5 | 533 | 601 | 773.7 | 406 | 382.5 |
| Chrome with socket cleanup `674282aa313e` | 369.5 | 518 | 608 | 743.3 | 390 | 371 |
| Shared driver, retained `2018610facd5` | 449.5 | 679 | 712 | 924.7 | 1,031 | 851 |
| Shared driver with idle process, rejected `3cf196c24ab7` | 519.5 | 795 | 911 | 1,038.1 | 1,260 | 884 |

P95 is the 76th sorted time of 80. Peak includes startup. After-burst memory is the median of two readings taken one second after the last page. CPU includes the fixture client and that extra second.

## Chrome

Disposing the browser context left one private DevTools socket and listener running per handoff, reaching 20 after 20 handoffs in a diagnostic run. Cleanup now closes the tab's private connection even if context disposal fails. It leaves the browser's shared socket alone.

The pooled median fell 9 ms and P95 fell 15 ms. The first batch was 4.5 ms slower at the median. The slowest updated request was batch 2, request 2, including 228 ms checking standby and 151 ms acquiring the browser. The [earlier comparison](HANDOFF-PERFORMANCE.md) showed a 7 ms median regression on a different run. These measurements do not establish a consistent recovery across hosts or runs.

## Camoufox fork

The [902 ms request](../bench/results/handoff-long.jsonl) was shared-driver batch 2, request 12. Browser acquisition took 586 ms, standby checks 115 ms, navigation and document readiness 134 ms, and page processing 37 ms. Acquisition includes waiting for a rotating slot. Requests 22 and 32 also spent over 400 ms acquiring a browser. This timing points to contention during rotation, but the trace cannot separate slot wait from browser preparation.

The same shared-driver image reached 955 ms in an [earlier trial](../bench/results/rotation-latency.jsonl) and 712 ms in the final comparison. The spike remains unresolved. Retaining an idle Firefox content process cost 229 MiB more at peak and raised P95 by 116 ms, so that change was reverted. The retained fork still uses two rotating browsers with one optional shared driver. The previous two-driver peak of 1,143 MiB is a historical reference.

## Verification

Chrome passed 480 tests and 92 subtests. Its Docker smoke suite verified 20 successive context disposals with extra tabs, no remaining private socket or listener on each released tab, and exactly one standby context. The fork passed 137 targeted tests, 25 real-browser isolation checks, named-session persistence and shared-driver shutdown checks.

All [12 public HTML checks](../bench/results/latency-public.txt) passed HTTP status, final URL and text validation. Chrome medians were 212 ms on example.com and 258 ms on HTTPBin. The retained fork measured 457 ms and 383 ms respectively. Each public median covers only three requests and depends on network conditions.

## Reproduction

Run each command twice, reversing the order of all four images on the second pass. Replace the local image IDs with equivalent builds if needed. Save the JSON output as one record per line.

```sh
python bench/render_burst.py --count 40 --cpuset 0,1 674282aa313e a905a0a8a70c
python bench/render_burst.py --count 40 --cpuset 0,1 --pool-size 2 --rotate --shared-driver 3cf196c24ab7 2018610facd5
python bench/summarize_burst.py bench/results/latency-final.jsonl
```

The summary includes the slowest request's one-based batch, position and lifecycle timings for each configuration.
