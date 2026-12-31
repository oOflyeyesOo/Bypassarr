import unittest

from bench.summarize_burst import summarize


def batch(times, cpuset=None, profiled=False):
    return dict(digest='sha256:abc', ready_ms=times, cpuset=cpuset, profiled=profiled,
                stages_ms=[{'page_processing': t} for t in times],
                cpu_seconds=1, peak_mib=90, periods=12, throttled_periods=4)


class BurstSummaryTests(unittest.TestCase):
    def test_replacements_are_unknown_when_a_run_predates_logging(self):
        current = dict(batch([5]), standby_replacements=2)
        self.assertEqual(next(summarize([current, current]))['standby_replacements'], 4)
        self.assertIsNone(next(summarize([current, batch([5])]))['standby_replacements'])

    def test_warmup_is_separate_from_late_growth(self):
        row = batch([1] * 6)
        row['memory_samples'] = [dict(request=i, current_mib=v)
                                 for i, v in enumerate([99, 10, 12, 18, 20, 19, 21])]
        row['stages_ms'][0]['standby_check'] = 0
        group, = summarize([row])
        self.assertEqual(group['middle_third_mib'], 19)
        self.assertEqual(group['requests_without_standby_check'], 5)
        self.assertIsNone(next(summarize([batch([1])]))['middle_third_mib'])

    def test_process_trends_ignore_startup_and_unsampled_requests(self):
        row = batch([50] * 6)
        row['memory_samples'] = [
            dict(request=i, current_mib=90, processes={
                'browser': dict(count=1, anon_kib=1024 * mb),
                **({'child': dict(count=1, anon_kib=2048)} if i == 2 else {}),
            }) for i, mb in [(0, 99), (2, 7), (4, 12), (6, 10)]
        ]
        row['memory_samples'].insert(2, dict(request=3, current_mib=75))
        trend = next(summarize([row]))['process_anon_mib']
        self.assertEqual(trend['browser'], dict(first_third=7, last_third=10))
        self.assertEqual(trend['child'], dict(first_third=2, last_third=0))
        self.assertIsNone(next(summarize([batch([30])]))['process_anon_mib'])

    def test_one_and_two_firefox_processes_are_not_pooled(self):
        control = dict(batch([400]), pool_size=2, rotate=True, shared_driver=True, reuse_window=True)
        shared = dict(control, shared_browser=True, ready_ms=[300])
        results = list(summarize([control, shared]))
        self.assertEqual(len(results), 2)
        self.assertEqual([(g['shared_browser'], g['median_ms']) for g in results],
                         [(False, 400), (True, 300)])

    def test_memory_samples_exclude_startup_and_keep_environment_separate(self):
        r = batch([50, 55, 60])
        r['memory_samples'] = [
            dict(request=0, current_mib=200),
            dict(request=1, current_mib=60),
            dict(request=2, current_mib=80),
            dict(request=3, current_mib=70),
        ]
        groups = list(summarize([r, dict(r, settings=['MALLOC_ARENA_MAX=2'])]))
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]['active_mib_median'], 70)
        self.assertEqual(groups[0]['memory_trend_mib'], dict(first_third=60, last_third=70))
        self.assertIsNone(next(summarize([batch([60])]))['active_mib_median'])

    def test_memory_trend_compares_the_same_portion_of_each_run(self):
        rows = [batch([1, 2, 3, 4]) for _ in range(2)]
        for row, values in zip(rows, ([10, 50, 60, 30], [100, 50, 60, 90])):
            row['memory_samples'] = [dict(request=i, current_mib=v)
                                     for i, v in enumerate(values, 1)]
        self.assertEqual(next(summarize(rows))['memory_trend_mib'],
                         dict(first_third=55, last_third=60))

    def test_combines_raw_samples_and_weights_cpu_per_request(self):
        result, = summarize([batch(range(1, 20)), batch([500])])
        self.assertEqual(result['median_ms'], 10.5)
        self.assertEqual(result['p95_ms'], 19)
        self.assertEqual(result['max_ms'], 500)
        self.assertEqual(result['cpu_ms_per_request'], 100)
        self.assertEqual(result['throttled_periods'], 8)

    def test_keeps_settings_separate(self):
        self.assertEqual(len(list(summarize([batch([1]), batch([2], '0,1'),
                                             batch([3], profiled=True),
                                             dict(batch([4]), pool_size=2),
                                             dict(batch([5]), pool_size=2, rotate=True),
                                             dict(batch([6]), pool_size=2, rotate=True,
                                                  shared_driver=True),
                                             dict(batch([7]), pool_size=2, rotate=True,
                                                  shared_driver=True, reuse_window=True)]))), 7)

    def test_rejects_missing_trace(self):
        with self.assertRaises(ValueError):
            list(summarize([dict(batch([5]), stages_ms=[])]))

    def test_tail_latency_uses_nearest_rank_across_batches(self):
        result, = summarize([batch([500] * 98), batch([501, 1100])])
        self.assertEqual(result['p99_ms'], 501)
        self.assertEqual(result['requests_gt_500ms'], 2)
        self.assertEqual(result['requests_ge_1s'], 1)

    def test_one_second_spikes_count_elapsed_requests_only(self):
        first = batch([999, 1000])
        first['stages_ms'][0]['background_page'] = 1300
        result, = summarize([first, batch([1100, 1000, 20])])
        self.assertEqual(result['requests_ge_1s'], 3)

    def test_rotation_reports_overlapping_work_separately(self):
        row = batch([40, 80, 50])
        row['stages_ms'][0].update(background_context=20, background_page=500)
        row['stages_ms'][1].update(preferred_wait=12, pool_wait=33, background_page=70)
        row['stages_ms'][2].update(pool_wait=5)
        result, = summarize([row])
        stats = result['rotation_ms']
        self.assertEqual(stats['slot_wait'], dict(samples=3, median=5, p95=45, maximum=45))
        self.assertEqual(stats['background_page']['median'], 285)
        self.assertEqual(stats['background_context']['samples'], 1)
        self.assertEqual(result['max_ms'], 80)
        old, = summarize([batch([55])])
        self.assertIsNone(old['rotation_ms'])

    def test_slowest_trace_retains_original_batch_and_request(self):
        second = batch([8, 902, 50])
        second['stages_ms'][1] = {'browser_start': 586, 'page_processing': 37}
        summary, = summarize([batch([50, 70]), second])
        self.assertEqual(summary['slowest'], dict(batch=2, request=2,
                                                 stages_ms=second['stages_ms'][1]))
