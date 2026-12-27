# Browser handoff latency and rotation memory

See the [follow-up measurements](LATENCY-FOLLOWUP.md) for Chrome socket cleanup and the investigation of the 902 ms request.

All 320 local JavaScript checks passed. Each row pools two 40-request bursts from fresh containers. The second pass reversed the order of the four configurations. Docker used a two-CPU quota, CPUs 0 and 1, 3 GiB of memory and 1 GiB of shared memory. The local fixture used no external network, no named session and no pause between requests.

| Configuration | Median (ms) | P95 (ms) | Slowest (ms) | CPU (ms/page) | Peak (MiB) | After burst (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| Chrome previous | 358.5 | 513 | 747 | 729 | 419 | 383 |
| Chrome updated | 365.5 | 499 | 527 | 754 | 405 | 387.5 |
| Fork, two drivers | 441 | 739 | 808 | 909 | 1,143 | 955.5 |
| Fork, shared driver | 456 | 668 | 902 | 906 | 1,021 | 827 |

P95 is the 76th sorted observation out of 80. Peak is the highest cgroup memory peak including startup. After-burst memory is the median of two cgroup readings one second after the fixture returned. CPU includes the in-container client and that final second. Maxima are observations on a shared host, not latency guarantees.

## Chrome

The [921 ms sample](../bench/results/dom-rotation-a.jsonl) was the second request. It spent 166 ms obtaining the browser, 280 ms checking standby, 84 ms setting up the tab, 129 ms in navigation and document readiness, 162 ms processing and 85 ms on the response. The delay spanned several stages. Neither the archived trace nor the rerun establishes a single cause.

The previous build peaked at 546 and 747 ms in the new runs. The updated build peaked at 527 and 521 ms. All four maxima occurred within the first six requests. The updated build limits the focus call to 500 ms and the optional visibility diagnostic to 100 ms. A failed diagnostic no longer discards a responsive browser. The replacement timer now starts after checkout and gives the current page 750 ms before starting another renderer. Release still wakes it immediately.

The observed maximum dropped 29% against the same-run control. The median rose 7 ms and CPU cost rose about 3%. The 921 ms spike did not recur on the control, so its absence alone cannot establish a fix.

## Camoufox fork

Both configurations used two rotating slots on image `2018610facd5`. Sharing one Playwright driver saved 122 MiB at peak and 128.5 MiB after the burst. P95 improved 71 ms, but the median rose 15 ms and the maximum rose 94 ms. The separate-driver setting remains the default.

To opt in on the fork, set `WARM_POOL_SIZE=2`, `WARM_POOL_ROTATE=true` and `WARM_POOL_SHARE_DRIVER=true`. Each slot still launches a separate Firefox process. Each request gets an isolated context. Named sessions launch separately so memory accounting stays independent. Losing the shared driver can interrupt both rotating slots. The final browser close stops the driver.

## Public HTML and isolation

All [12 public HTML checks](../bench/results/handoff-public.txt) passed. Chrome medians were 404 ms on example.com and 467 ms on HTTPBin. The shared-driver fork measured 467 ms and 381 ms respectively. Each median covers three requests checking HTTP 200, final URL and page text. These network-dependent samples are separate from the local bursts.

The Chrome smoke suite verified storage isolation, 20 fresh contexts with extra tabs, process exit and profile removal. The fork passed 25 anonymous isolation checks and named-session persistence. A separate real-browser check verified that closing one browser left the other usable and closing the last browser stopped the shared driver.

## Reproduce

Use the [raw batches](../bench/results/handoff-long.jsonl) to inspect the request and stage timings. Run the four configurations below once in order and again in reverse order, collecting the JSONL output in one file.

```sh
python bench/render_burst.py --count 40 --cpuset 0,1 ab1d02f3c597
python bench/render_burst.py --count 40 --cpuset 0,1 a905a0a8a70c
python bench/render_burst.py --count 40 --cpuset 0,1 --pool-size 2 --rotate 2018610facd5
python bench/render_burst.py --count 40 --cpuset 0,1 --pool-size 2 --rotate --shared-driver 2018610facd5
python bench/summarize_burst.py bench/results/handoff-long.jsonl
```
