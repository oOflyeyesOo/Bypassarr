# Chrome standby and isolation · December 26, 2026

The [longer CPU and latency comparison](CPU-BENCHMARKS.md) measures consecutive requests and breaks down time spent in page processing.

## Follow-up · Scheduling the replacement window

The original **447 ms Chrome vs 90 ms Camoufox** comparison included more than page loading. Chrome started another window before bringing the leased tab forward. The fork brings the page forward first. Its Playwright adapter handles `Page.enable` and `Network.enable` locally and returns a synthetic main-frame ID. Chrome performs three real DevTools calls to set up its document and response tracking. Those checks remain enabled.

In an offline experiment, starting the replacement only on release gave ready times of 169, 84 and 124 ms. The updated Chrome build gives the active page a 250 ms head start. Release wakes preparation immediately if the page finishes sooner. Longer requests still overlap with replacement startup. This is a scheduling choice based on the local workload.

| Local median (ms) | Chrome before | Chrome updated | Camoufox |
|---|---:|---:|---:|
| Ready page | 613 | 269 | 167 |
| Delayed update | 1,952 | 1,898 | 1,697 |
| Redirect | 1,702 | 1,367 | 1,172 |
| Ten consecutive ready pages | 684.5 | 561.5 | 504 |
| Slowest of ten | 872 | 1,116 | 750 |

All 27 mixed checks and 30 consecutive checks passed. The host was under varying load. Updated Chrome had a slower worst case in the burst and used 17.9 CPU seconds vs 16.9 before in the mixed run. Peak memory was 431 vs 424 MiB. The updated ready samples were 1,164, 269 and 164 ms. The median gain does not guarantee consistently faster responses.

| Ready-page stage median (ms) | Chrome before | Chrome updated | Camoufox |
|---|---:|---:|---:|
| Standby check | 79 | 22 | 22 |
| Tab setup | 194 | 5 | 0 |
| Navigation | 104 | 22 | 88 |
| Document readiness | 26 | 40 | 0 |
| Page processing | 218 | 161 | 36 |
| Response | 8 | 6 | 4 |
| Cleanup | 1 | 1 | 1 |

Stage medians are independent. Engine differences can shift time between navigation and document readiness. Page processing is the largest remaining observed gap. These logs do not distinguish individual operations within that stage.

| Public HTML median (ms) | Chrome before | Chrome updated | Camoufox |
|---|---:|---:|---:|
| example.com | 1,657 | 733 | 899 |
| httpbin.org/html | 999 | 796 | 816 |

All 18 public requests passed the HTTP 200, final URL and expected-text checks. These are ordinary public HTML pages, three sequential samples per build per site with a one-second pause. Network conditions and small samples limit comparisons. No public challenge tests were run.

Image IDs are `5b65d715011a` (before), `8194d132146d` (updated), and `2d65bbc2a612` (fork). See [mixed results](../bench/results/standby-delay.jsonl), [stage logs](../bench/results/standby-delay-timings.txt), [consecutive requests](../bench/results/standby-burst.txt) and [public HTML results](../bench/results/standby-public.txt). Run the local fixture with `--ready-burst 10` inside a disposable test container to repeat the burst.

## Earlier context repair

**447 ms median for a ready page**, down 72% from 1,615 ms on the pre-fix working tree. The fixed build used 58% less CPU time over nine requests. Peak container memory rose by 131 MiB. These results apply to the local development images.

## Anonymous JavaScript rendering

| Service and Docker image ID | Ready (ms) | Delayed update (ms) | Redirect (ms) | CPU (s) | Peak (MiB) |
|---|---:|---:|---:|---:|---:|
| **Bypassarr Chrome** `5b65d715011a` | 447 | **1,613** | 1,582 | 12.9 | 425 |
| Local Camoufox fork `2d65bbc2a612` | **90** | 1,679 | **1,110** | **11.9** | 724 |
| Byparr `c66fa161187b` | 3,031 | 4,379 | 5,555 | 82.4 | 786 |
| Chrome before fixes `5b5b94212970` | 1,615 | 2,463 | 2,514 | 30.8 | **294** |
| Saved December 25 Chrome `86c6789a3137` | 1,578 | 2,409 | 2,509 | 32.6 | 391 |

All five images passed nine checks each. Bold marks the lowest observed value. Each latency is the median of three requests, so small differences may be noise. The last two pages use a 250 ms JavaScript timer and request a one-second wait, included in the time. Each check requires success, HTTP 200, the rendered DOM marker and the expected final URL.

Both GoAndBypassCloudflare images (stock `40f1995a0ff2` and local `93fbcfb71167`) rejected all three loopback URLs in round one. The harness stopped there. No rendering speed can be inferred from those rejections.

## What changed

The archived [December 23](../bench/results/2026-12-23-rendering-fresh.jsonl) and [December 25](../bench/results/2026-12-25-rendering-fresh.jsonl) runs showed a ready-page median increase from 320 to 1,456 ms. In a rerun of the saved December 25 image, all nine requests missed standby. Median browser startup alone took 807 ms. A separate Chrome probe reproduced error -32000 when opening a tab in a new context with no window.

Chrome now creates a background window in each new context. The pool checks the leased tab before starting its replacement, then joins any preparation already in progress during cleanup. It disposes the whole used context, including extra tabs. Cookie reads and writes use the leased context. All nine final requests went through the standby check. The median browser startup stage took 6 ms, excluding the separate health check.

An intermediate build returned two incomplete pages despite HTTP 200. With background timer throttling disabled, 30 consecutive local checks and the nine timed checks passed. The flag applies to all Chrome tabs and may increase CPU use on pages with frequent timers.

The Docker smoke suite checks 13 anonymous requests and named-session persistence across HTTP cookies, document cookies and both web storage APIs. A second test opens an extra tab on each of 20 distinct leases in one Chrome process, checks for exactly one fresh context after every release, then verifies process exit and profile removal.

## Reproduce

Run `python bench/render_local.py IMAGE [IMAGE ...] --rounds 3` with local images and Docker using Linux cgroup v2. Run `python tests/smoke.py IMAGE` for Chrome isolation. Each service gets two CPUs, 3 GiB memory and 1 GiB shared memory with external networking disabled. A separate client container shares its loopback interface. The benchmark uses no named sessions. CPU seconds sum service cgroup usage during the three rounds, excluding initial startup. Peak memory is the highest recorded cgroup peak including startup.

See the [peer and baseline data](../bench/results/context-comparison.jsonl), [baseline lifecycle logs](../bench/results/context-comparison-timings.txt), [intermediate failures and Go responses](../bench/results/context-intermediate-timings.txt), [final data](../bench/results/context-final.jsonl) and [final lifecycle logs](../bench/results/context-final-timings.txt). Use image IDs to distinguish successive builds tagged `bypassarr-audit:contexts`.
