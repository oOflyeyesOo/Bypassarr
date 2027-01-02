"""Unit tests for offline benchmark helpers."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))

from offline import percentile_ms, validate_benchmark_args, run_benchmark_case


class PercentileTests(unittest.TestCase):
    def test_sorted_p50(self):
        # nearest-rank p50: ceil(0.5*4)=2 => 20.0
        self.assertEqual(percentile_ms([10.0, 20.0, 30.0, 40.0], 50), 20.0)

    def test_unsorted_input(self):
        self.assertEqual(percentile_ms([40.0, 10.0, 30.0, 20.0], 50), 20.0)

    def test_nearest_rank_p95_30_samples(self):
        # 1..30 ms: nearest-rank 95th of 30 = ceil(0.95*30)=29th value => 29
        samples = [float(i) for i in range(1, 31)]
        self.assertEqual(percentile_ms(samples, 95), 29.0)

    def test_nearest_rank_small(self):
        # nearest-rank: ceil(0.95*4)=4th of [1,2,3,100] => 100
        self.assertEqual(percentile_ms([100.0, 1.0, 2.0, 3.0], 95), 100.0)

    def test_one_sample(self):
        self.assertEqual(percentile_ms([7.5], 95), 7.5)
        self.assertEqual(percentile_ms([7.5], 50), 7.5)

    def test_invalid_empty(self):
        with self.assertRaises(ValueError):
            percentile_ms([], 95)

    def test_invalid_percentile(self):
        with self.assertRaises(ValueError):
            percentile_ms([1.0], 0)
        with self.assertRaises(ValueError):
            percentile_ms([1.0], 101)


class BenchmarkValidationTests(unittest.TestCase):
    def test_sample_count_must_be_at_least_one(self):
        with self.assertRaises(ValueError):
            validate_benchmark_args(samples=0, warm_up=0)

    def test_warm_up_cannot_be_negative(self):
        with self.assertRaises(ValueError):
            validate_benchmark_args(samples=1, warm_up=-1)

    def test_valid_args(self):
        validate_benchmark_args(samples=1, warm_up=0)
        validate_benchmark_args(samples=30, warm_up=3)


class BenchmarkCaseTests(unittest.TestCase):
    def test_failed_response_is_not_timed(self):
        calls = {"n": 0}

        def request():
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("boom")
            return {"status": "ok", "solution": {"status": 200, "response": "ok"}}

        with self.assertRaises(RuntimeError):
            run_benchmark_case("case", request, samples=2, warm_up=1)
        # warm-up + first measured sample attempted; failure on second measured sample
        self.assertEqual(calls["n"], 3)

    def test_malformed_solution_is_rejected(self):
        def request():
            return {"status": "ok", "solution": {"status": 500, "response": "bad"}}

        with self.assertRaises(AssertionError):
            run_benchmark_case("case", request, samples=1, warm_up=0)

    def test_warmup_excluded_from_samples(self):
        calls = {"n": 0}

        def request():
            calls["n"] += 1
            return {"status": "ok", "solution": {"status": 200, "response": "ok"}}

        result = run_benchmark_case("case", request, samples=3, warm_up=2)
        self.assertEqual(calls["n"], 5)
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["warm_up"], 2)
        self.assertEqual(len(result["durations_ms"]), 3)
        self.assertEqual(result["median_ms"], percentile_ms(result["durations_ms"], 50))
        self.assertEqual(result["p95_ms"], percentile_ms(result["durations_ms"], 95))

    def test_non_ok_envelope_rejected(self):
        def request():
            return {"status": "error", "message": "nope"}

        with self.assertRaises(AssertionError):
            run_benchmark_case("case", request, samples=1, warm_up=0)


if __name__ == "__main__":
    unittest.main()
