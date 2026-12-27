import unittest

from bench.summarize_burst import summarize


def batch(times, cpuset=None, profiled=False):
    return dict(digest='sha256:abc', ready_ms=times, cpuset=cpuset, profiled=profiled,
                stages_ms=[{'page_processing': t} for t in times],
                cpu_seconds=1, peak_mib=90, periods=12, throttled_periods=4)


class BurstSummaryTests(unittest.TestCase):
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
                                                  shared_driver=True)]))), 6)

    def test_rejects_missing_trace(self):
        with self.assertRaises(ValueError):
            list(summarize([dict(batch([5]), stages_ms=[])]))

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
