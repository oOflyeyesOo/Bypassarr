# Sequential browser soaks

The [10,000-request follow-up](10K-SOAK.md) tests the restored Chrome pool routing in the current checkout. The routing description below refers to the earlier 3,000-page experiment.

Each row represents 3,000 consecutive requests to a local JavaScript fixture. We ran one build at a time in a fresh, network-disabled container pinned to CPUs 0 and 1, with a two-CPU quota, 3 GiB memory and 1 GiB shared memory. The order was Firefox 150, Chrome with early handoff, Firefox 250, then Chrome without early handoff. Each request had to render the expected content and return the correct URL and HTTP status. These are single runs on a shared host. Small timing differences may reflect load outside the test.

| Configuration | Median ms | P95 ms | P99 ms | Worst ms | ≥1 s | CPU ms/page | Active median MiB | Peak MiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [Firefox, 250 opens](../bench/results/serial-fox-250-3000.jsonl) | 209 | 281 | 552 | 662 | 0 | 359.7 | 682.4 | 768 |
| [Firefox, 150 opens](../bench/results/serial-fox-150-3000.jsonl) | 213 | 287 | 567 | 790 | 0 | 370.1 | 693.1 | 773 |
| [Chrome, early handoff](../bench/results/serial-chrome-3000.jsonl) | 376 | 444 | 506 | 854 | 0 | 723.5 | 370.1 | 649 |
| [Chrome, scheduled restart only](../bench/results/serial-chrome-control-3000.jsonl) | 376 | 450 | 503 | 2,842 | 4 | 728.4 | 354.5 | 589 |

## Firefox memory

The [previous 41.1 MiB increase](EXTENDED-MEMORY.md) compared the median of active samples in the first and last thirds. We now also report the middle third. Sampling takes place every seven requests and at completion, excluding startup. Process measurements group anonymous RSS by process name every 70 requests. They are diagnostic and do not sum to container memory.

| Window lifetime | First third MiB | Middle third MiB | Last third MiB | Change MiB | After burst MiB |
|---|---:|---:|---:|---:|---:|
| 250 opens | 652.7 | 682.5 | 699.4 | +46.7 | 628 |
| 150 opens | 666.0 | 697.0 | 705.9 | +39.9 | 635 |

Keep 250 opens per window. The 150-open trial started higher and ended higher. It reduced the Firefox parent's measured increase from 31.5 to 17.8 MiB, but increased the driver’s growth from 8.6 to 11.2 MiB. Python processes grew by about 7 MiB in both runs. Web content stayed near 40 MiB. Memory growth slowed over the run, but these data do not establish a plateau or identify a specific leaked object.

The 250-open image passed real-browser checks for independent window replacement, sibling cookie preservation, a fresh cookie jar and no opener. Separate checks covered 25 anonymous requests, named sessions, web storage, IndexedDB, Cache Storage, popups and shutdown.

## Chrome handoff

Both Chrome runs use image `4c62a45aaa5c`, the pooled benchmark base `674282aa313e` with the updated `src/warm_browser.py`. The current checkout explicitly launches a fresh browser for anonymous requests. This experiment does not change that routing or measure that path.

With `WARM_POOL_RECYCLE_USES=700` and `WARM_POOL_PREWARM_USES=6`, the pool starts an independent browser at use 694. It creates a fresh context and waits until the old slot is idle before publishing the replacement. If preparation fails, the original retirement limit still applies. Both processes can be resident during this transition. The lead defaults to zero and must be less than the use limit to activate.

The control missed standby checks at requests 701, 1,402, 2,103 and 2,804. Those were the four requests over one second. The slowest spent 1,500 ms starting Chrome and 681 ms setting up its tab. The early handoff run recorded a standby check for all 3,000 requests. Its maximum fell 70% at the same median. P99 increased by 3 ms, peak memory increased by 60 MiB and post-burst memory rose from 337 to 347 MiB. A separate test with a shorter lifetime verified two handoffs, 13 isolated anonymous requests and named-session persistence.

## Reproduction

The local image IDs below identify the exact artifacts used. The 150-open adapter was experimental and the fork source retains the 250-open schedule. Run each command separately from Bypassarr.

```sh
python bench/render_burst.py --count 3000 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --shared-browser --compact-heap --node-semi-space-mib 4 20994058afa9
python bench/render_burst.py --count 3000 --cpuset 0,1 --recycle-uses 700 --prewarm-uses 6 4c62a45aaa5c
python bench/render_burst.py --count 3000 --cpuset 0,1 --pool-size 2 --rotate --shared-driver --reuse-window --shared-browser --compact-heap --node-semi-space-mib 4 9cef07e9265e
python bench/render_burst.py --count 3000 --cpuset 0,1 --recycle-uses 700 4c62a45aaa5c
python bench/summarize_burst.py bench/results/serial-chrome-3000.jsonl
```
