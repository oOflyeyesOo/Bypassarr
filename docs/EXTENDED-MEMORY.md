# Memory and browser lifetime over 3,000 renders

See the [sequential follow-up](SERIAL-SOAK.md) for single-build runs on the same CPU pair and Chrome's early replacement trial.

The [720-page run](SHARED-FIREFOX.md) showed a 34 MiB increase between the first and last thirds. The follow-up uses 3,000 consecutive local JavaScript requests per fresh container.

## Measurement

Each service had two CPUs, 3 GiB of memory, 1 GiB of shared memory and no external network. Runs overlapped on different CPU pairs on the same host. Shared host load varied, so the times describe these runs and cannot establish a speedup caused by one change. All completed runs require a valid response marker, final URL, HTTP status and lifecycle trace for every page.

Container memory comes from cgroup v2 every seven requests. Peak includes startup and transient allocations. The first and last columns of the trend compare the median of the first and last thirds of active samples, excluding boot. Every 70 requests the fixture also reads anonymous resident memory from Linux process status files, grouped by process name. A process can exit between reads. These snapshots explain trends and should not be added to the container total.

## Firefox

All Firefox builds use a single parent, two rotating native windows, fresh contexts, the shared Playwright driver and the 4 MiB allocator profile. The baseline used CPUs 4 and 5. The subsequent builds used CPUs 8 and 9.

| Run | First third MiB | Last third MiB | Peak MiB | After burst MiB | Median ms | P95 ms | P99 ms | Worst ms | ≥1 s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| [Baseline](../bench/results/fox-3000.jsonl) `805a172b9d13` | 694.6 | 806.4 | 913 | 753 | 333 | 546 | 1,202 | 1,645 | 51 |
| [Cleanup](../bench/results/fox-clean-3000.jsonl) `a8643841df05` | 636.5 | 748.9 | 817 | 708 | 283 | 432 | 1,029 | 1,516 | 35 |
| [Window turnover](../bench/results/fox-rotate-3000.jsonl) `34823e83f81c` | 656.3 | 697.7 | 843 | 632 | 287 | 409 | 745 | 1,116 | 3 |
| [Staggered turnover](../bench/results/fox-offset-3000.jsonl) `9cef07e9265e` | 652.7 | 693.8 | 760 | 621 | 229 | 311 | 612 | 792 | 0 |

The pinned adapter previously removed registry entries but left cross-process data for retired page and context IDs. It now deletes those specific keys. Shared anonymous windows also disable undo history for closed tabs and windows. The two changes were tested together. Initial memory varied between runs. The lower peak does not prove the changes caused all 96 MiB of the difference.

The parent accounted for most of the continuing growth. Its median anonymous memory rose from 353.6 to 467.1 MiB in the baseline and from 303.5 to 411.8 MiB with cleanup. The cleanup run's Python processes increased by 6.5 MiB. The Playwright driver fell by 1.1 MiB, while web content stayed at 39.9 MiB. Cleanup alone did little to slow the growth.

Replacing each native host every 250 opens reduced parent growth to 26.9 MiB. The next context opens in a new window while the old context finishes, so the number of windows can briefly exceed two. The same 250-open schedule on both slots sometimes caused back-to-back replacements. Two of the three one-second outliers occurred just after those replacements.

The selected build first replaces slot 1 at open 100 and slot 0 at 225, then every 250 opens per slot. This cut peak memory by 83 MiB relative to simultaneous turnover. The container's active median was 678.9 MiB. First-to-last-third growth fell from 111.8 to 41.1 MiB versus the original build, a 63% reduction. Firefox parent growth was 33 MiB. The median of each successive 500-page block was 638, 670, 678, 684, 690 and 697 MiB for the whole container. Further growth is possible. The run ended under lighter host load, so the latency improvement is not fully attributable to staggering.

The real-browser test observed three windows while a replacement was prepared and two after the prior tab closed. It checked the sibling cookie, an empty replacement cookie jar, no opener and two remaining contexts. Independent tests covered 25 anonymous requests, named sessions, IndexedDB, Cache Storage, web storage, popup cleanup, lease replacement and shutdown.

## Chrome

The historical Chrome benchmark image `674282aa313e` uses the pool for anonymous requests. The current checkout's service explicitly starts a new browser for those requests. These Chrome measurements apply to the historical pooled path. The current service policy remains unchanged.

The [interrupted run](../bench/results/chrome-interrupted.json) recorded 884 warm lifecycle traces followed by 266 direct launches. This file contains server stage timings only. It is excluded from complete-run comparisons. In a rerun the replacement browser context was acknowledged, but the request to create its target stalled. The recovery change bounds release time at 15 seconds and retires the affected browser when release times out or is cancelled. The underlying reason Chrome stopped answering is unknown.

The recovery image `cd1f3333a15e` layers only the updated `src/warm_browser.py` over the historical image. The scheduled run uses the same recovery image with `WARM_POOL_RECYCLE_USES=700`. This is a tested override for this pooled workload. No service defaults changed.

| Chrome configuration | Active median MiB | Peak MiB | After burst MiB | Median ms | P95 ms | P99 ms | Worst ms | ≥1 s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [Recovery only](../bench/results/chrome-3000.jsonl) | 378.6 | 670 | 363 | 485 | 622 | 923 | 3,992 | 28 |
| [Recovery and scheduled recycling](../bench/results/chrome-700-3000.jsonl) | 358.7 | 568 | 350 | 468 | 580 | 680 | 3,258 | 4 |

The recovery-only build resumed warm checkouts after three stalls, with 19 requests missing a standby check. Planned recycling reduced this to four requests (701, 1,402, 2,103 and 2,804). All four exceeded a second. There were no release timeouts in the scheduled run.

## Reproduction

Build the fork with `FIREFOX_WINDOW_REUSE=true`. Run these commands from the Chrome checkout with the local test images available.

```sh
python bench/render_burst.py --count 3000 --cpuset 8,9 --pool-size 2 --rotate --shared-driver --reuse-window --shared-browser --compact-heap --node-semi-space-mib 4 9cef07e9265e
python bench/render_burst.py --count 3000 --cpuset 0,1 cd1f3333a15e
python bench/render_burst.py --count 3000 --cpuset 4,5 --recycle-uses 700 cd1f3333a15e
python bench/summarize_burst.py bench/results/fox-offset-3000.jsonl
```
