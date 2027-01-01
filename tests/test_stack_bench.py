"""Offline tests for the benchmark harness (bench/stack_bench.py).

Rules under test:

  * a fetcher that cannot report an HTTP status returns None, never a
    fabricated 200, and classification then rests on the page markers alone;
  * PASS needs the demo's positive marker and no block marker; conflicting
    markers are INCONCLUSIVE;
  * a missing optional package is SKIPPED, distinct from a runtime ERROR;
  * output and JSONL carry exception *types* only, never raw messages, page
    titles or solver text;
  * the table header and every printed row have the same column count.

Everything here is offline: no network, no browser, no Docker.
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))


def _load_stack_bench():
    path = os.path.join(_ROOT, "bench", "stack_bench.py")
    spec = importlib.util.spec_from_file_location("stack_bench_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sb = _load_stack_bench()

DEMO = sb.DEMOS[0]
PASS_HTML = "<html><body><p>You bypassed the Cloudflare challenge</p></body></html>"
BLOCK_HTML = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
PLAIN_HTML = "<html><body><p>nothing to see here</p></body></html>"
CONFLICT_HTML = BLOCK_HTML + PASS_HTML
RECORD_KEYS = ["stack", "demo", "run", "result", "ms", "httpStatus", "detail"]


def _missing_dependency_fetcher(url):
    raise ModuleNotFoundError("No module named 'some_optional_package'")


def _raising_fetcher(title):
    def fetch(url):
        raise ValueError(f"raw solver text for <title>{title}</title>")
    return fetch


def _table_cells(line):
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


class UnknownStatusClassificationTests(unittest.TestCase):
    def test_positive_marker_cannot_override_http_error(self):
        for status in (403, 500, 522):
            with self.subTest(status=status):
                result, _ = sb.classify(DEMO, status, PASS_HTML)
                self.assertNotEqual(result, 'PASS')

    def test_published_five_round_results_require_http_success(self):
        from pathlib import Path
        folder = Path(__file__).resolve().parents[1] / 'bench/results/challenges'
        rows = [json.loads(line) for line in
                (folder / '2026-12-30-public-5rounds.jsonl').read_text(encoding='utf-8-sig').splitlines()]
        self.assertEqual(len(rows), 35)
        self.assertEqual(len({(r['site'], r['round']) for r in rows}), 35)
        for row in rows:
            self.assertEqual(row['pass'], row.get('originalPass', row['pass']) and
                             row['status'] == 'ok' and row['httpStatus'] == 200)
        self.assertEqual(sum(r['pass'] for r in rows), 30)

    def test_unknown_status_with_positive_marker_is_pass(self):
        result, detail = sb.classify(DEMO, None, PASS_HTML)
        self.assertEqual(result, "PASS")
        self.assertEqual(detail, "expected content present")

    def test_unknown_status_with_block_marker_is_blocked(self):
        result, detail = sb.classify(DEMO, None, BLOCK_HTML)
        self.assertEqual(result, "BLOCKED")
        self.assertIn("Just a moment... interstitial", detail)

    def test_unknown_status_without_marker_is_inconclusive(self):
        result, detail = sb.classify(DEMO, None, PLAIN_HTML)
        self.assertEqual(result, "INCONCLUSIVE")
        self.assertIn("HTTP status unknown", detail)

    def test_unknown_status_is_never_treated_as_200(self):
        # A known 200 with no marker says "expected marker not found"; an
        # unknown status must be reported differently, not as a 200 result.
        known = sb.classify(DEMO, 200, PLAIN_HTML)
        unknown = sb.classify(DEMO, None, PLAIN_HTML)
        self.assertEqual(known, ("INCONCLUSIVE", "expected marker not found"))
        self.assertNotEqual(known[1], unknown[1])

    def test_conflicting_markers_are_inconclusive(self):
        result, detail = sb.classify(DEMO, None, CONFLICT_HTML)
        self.assertEqual(result, "INCONCLUSIVE")
        self.assertTrue(detail.startswith("conflicting:"), detail)

    def test_conflicting_markers_are_inconclusive_with_known_status(self):
        result, detail = sb.classify(DEMO, 200, CONFLICT_HTML)
        self.assertEqual(result, "INCONCLUSIVE")
        self.assertTrue(detail.startswith("conflicting:"), detail)

    def test_known_out_of_range_status_without_marker_is_inconclusive(self):
        result, detail = sb.classify(DEMO, 403, PLAIN_HTML)
        self.assertEqual(result, "INCONCLUSIVE")
        self.assertIn("page HTTP 403", detail)

    def test_valid_status_rejects_fabricated_values(self):
        self.assertIsNone(sb.valid_status(None))
        self.assertIsNone(sb.valid_status(0))
        self.assertIsNone(sb.valid_status(True))
        self.assertIsNone(sb.valid_status("200"))
        self.assertEqual(sb.valid_status(200), 200)
        self.assertEqual(sb.valid_status(403), 403)


class FetcherStatusTests(unittest.TestCase):
    def test_lightpanda_does_not_fabricate_status(self):
        for returncode in (0, 1):
            proc = types.SimpleNamespace(returncode=returncode, stdout=PASS_HTML, stderr="log line")
            with mock.patch("subprocess.run", return_value=proc):
                status, html = sb.fetch_lightpanda(DEMO["url"])
            self.assertIsNone(status, f"rc={returncode} must not invent a status")
            self.assertEqual(html, PASS_HTML)

    def test_scrapling_without_status_attribute_reports_none(self):
        response = types.SimpleNamespace(html_content=PASS_HTML)

        class StealthyFetcher:
            @staticmethod
            def fetch(*args, **kwargs):
                return response

        fake = types.ModuleType("scrapling")
        fetchers = types.ModuleType("scrapling.fetchers")
        fetchers.StealthyFetcher = StealthyFetcher
        fake.fetchers = fetchers
        with mock.patch.dict(sys.modules, {"scrapling": fake, "scrapling.fetchers": fetchers}):
            status, html = sb.fetch_scrapling(DEMO["url"])
        self.assertIsNone(status)
        self.assertEqual(html, PASS_HTML)

    def test_scrapling_exposed_status_is_reported(self):
        response = types.SimpleNamespace(status=403, html_content=BLOCK_HTML)

        class StealthyFetcher:
            @staticmethod
            def fetch(*args, **kwargs):
                return response

        fake = types.ModuleType("scrapling")
        fetchers = types.ModuleType("scrapling.fetchers")
        fetchers.StealthyFetcher = StealthyFetcher
        fake.fetchers = fetchers
        with mock.patch.dict(sys.modules, {"scrapling": fake, "scrapling.fetchers": fetchers}):
            status, html = sb.fetch_scrapling(DEMO["url"])
        self.assertEqual(status, 403)

    def test_document_status_uses_engine_value_or_falls_back(self):
        page = mock.Mock()
        page.evaluate.return_value = 200
        self.assertEqual(sb._document_status(page, 403), 200)

        page.evaluate.return_value = 0
        self.assertEqual(sb._document_status(page, 403), 403)

        page.evaluate.side_effect = RuntimeError("engine error")
        self.assertEqual(sb._document_status(page, 403), 403)
        self.assertIsNone(sb._document_status(page))

        page.evaluate.side_effect = None
        page.evaluate.return_value = None
        self.assertIsNone(sb._document_status(page, None))


class MissingDependencyTests(unittest.TestCase):
    def test_import_error_propagates_out_of_run_stack(self):
        with self.assertRaises(ImportError):
            sb.run_stack("missing-pkg", _missing_dependency_fetcher, [DEMO], "", 1)

    def test_missing_dependency_reported_as_skipped_not_error(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            with mock.patch.dict(sb.STACKS, {"missing-pkg": _missing_dependency_fetcher}):
                with mock.patch.object(sys, "argv", ["stack_bench.py", "--json", json_path, "missing-pkg"]):
                    with contextlib.redirect_stdout(out):
                        rc = sb.main()
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("SKIPPED", text)
            self.assertIn("optional dependency not installed", text)
            self.assertNotIn("ERROR", text)
            self.assertIn("0 stack(s) ran, 1 skipped", text)
            with open(json_path, encoding="utf-8") as fh:
                records = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(list(rec.keys()), RECORD_KEYS)
        self.assertEqual(rec["result"], "SKIPPED")
        self.assertEqual(rec["stack"], "missing-pkg")
        self.assertIsNone(rec["httpStatus"])
        self.assertEqual(rec["detail"], "optional dependency not installed")
        self.assertNotIn("some_optional_package", json.dumps(rec))

    def test_runtime_failure_is_error_not_skipped(self):
        row = None
        with contextlib.redirect_stdout(io.StringIO()), tempfile.TemporaryDirectory() as td:
            rows = sb.run_stack("broken", _raising_fetcher("Page"), [DEMO],
                                os.path.join(td, "out.jsonl"), 1)
            row = rows[0]
        self.assertEqual(row["result"], "ERROR")
        self.assertEqual(row["detail"], "exception ValueError")
        self.assertIsNone(row["httpStatus"])


class SanitizationTests(unittest.TestCase):
    def test_exception_detail_is_type_only(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            with contextlib.redirect_stdout(out):
                rows = sb.run_stack("leaky", _raising_fetcher("TOP SECRET TITLE"), [DEMO], json_path, 1)
            with open(json_path, encoding="utf-8") as fh:
                raw = fh.read()
        row = rows[0]
        self.assertEqual(row["detail"], "exception ValueError")
        self.assertEqual(row["result"], "ERROR")
        for text in (out.getvalue(), raw, json.dumps(row)):
            self.assertNotIn("TOP SECRET TITLE", text)
            self.assertNotIn("raw solver text", text)
            self.assertNotIn("some_optional_package", text)

    def test_timeout_detail_is_fixed_label(self):
        def fetch(url):
            raise TimeoutError("secret internal deadline text")

        with contextlib.redirect_stdout(io.StringIO()):
            rows = sb.run_stack("slow", fetch, [DEMO], "", 1)
        self.assertEqual(rows[0]["result"], "TIMEOUT")
        self.assertEqual(rows[0]["detail"], f"timeout after {sb.TIMEOUT_S}s")
        self.assertNotIn("secret", json.dumps(rows[0]))

    def test_unknown_status_result_row_is_sanitized(self):
        def fetch(url):
            return None, PASS_HTML

        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            with contextlib.redirect_stdout(io.StringIO()):
                rows = sb.run_stack("unknown-status", fetch, [DEMO], json_path, 1)
            with open(json_path, encoding="utf-8") as fh:
                raw = fh.read()
        self.assertEqual(rows[0]["result"], "PASS")
        self.assertIsNone(rows[0]["httpStatus"])
        record = json.loads(raw.strip())
        self.assertIsNone(record["httpStatus"])
        self.assertNotIn("200", raw)


class JsonlRecordShapeTests(unittest.TestCase):
    def _run(self, fetcher, json_path):
        with contextlib.redirect_stdout(io.StringIO()):
            return sb.run_stack("s", fetcher, [DEMO], json_path, 2)

    def test_record_shape_and_types(self):
        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            rows = self._run(lambda url: (200, PASS_HTML), json_path)
            with open(json_path, encoding="utf-8") as fh:
                records = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(list(rec.keys()), RECORD_KEYS)
        self.assertEqual(rec, rows[0])
        self.assertIsInstance(rec["stack"], str)
        self.assertEqual(rec["demo"], DEMO["name"])
        self.assertEqual(rec["run"], 2)
        self.assertEqual(rec["result"], "PASS")
        self.assertIsInstance(rec["ms"], int)
        self.assertEqual(rec["httpStatus"], 200)
        self.assertIsInstance(rec["detail"], str)

    def test_known_block_status_is_kept(self):
        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            rows = self._run(lambda url: (403, BLOCK_HTML), json_path)
            with open(json_path, encoding="utf-8") as fh:
                rec = json.loads(fh.read().strip())
        self.assertEqual(rows[0]["result"], "BLOCKED")
        self.assertEqual(rec["httpStatus"], 403)

    def test_unknown_status_is_null_in_jsonl(self):
        def fetch(url):
            return None, PASS_HTML

        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            self._run(fetch, json_path)
            with open(json_path, encoding="utf-8") as fh:
                rec = json.loads(fh.read().strip())
        self.assertIn('"httpStatus": null', json.dumps(rec))
        self.assertIsNone(rec["httpStatus"])
        self.assertEqual(rec["result"], "PASS")

    def test_error_record_has_null_status(self):
        def fetch(url):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as td:
            json_path = os.path.join(td, "out.jsonl")
            self._run(fetch, json_path)
            with open(json_path, encoding="utf-8") as fh:
                rec = json.loads(fh.read().strip())
        self.assertEqual(rec["result"], "ERROR")
        self.assertIsNone(rec["httpStatus"])


class TableAlignmentTests(unittest.TestCase):
    def test_header_separator_and_rows_share_column_count(self):
        out = io.StringIO()
        stacks = {
            "ok": lambda url: (200, PASS_HTML),
            "missing": _missing_dependency_fetcher,
        }
        with mock.patch.dict(sb.STACKS, stacks, clear=False):
            with mock.patch.object(sys, "argv", ["stack_bench.py", "--only-demo", DEMO["name"], "ok", "missing"]):
                with contextlib.redirect_stdout(out):
                    rc = sb.main()
        self.assertEqual(rc, 0)
        lines = [line for line in out.getvalue().splitlines() if line.startswith("|")]
        header, separator, *rows = lines
        expected = len(_table_cells(header))
        self.assertEqual(expected, 6)
        self.assertEqual(_table_cells(header),
                         ["Stack", "Demo", "Run", "Result", "Time", "Detail"])
        self.assertEqual(len(_table_cells(separator)), expected)
        self.assertGreaterEqual(len(rows), 2)
        for row in rows:
            cells = _table_cells(row)
            self.assertEqual(len(cells), expected, row)
        self.assertTrue(any("SKIPPED" in row for row in rows))


if __name__ == "__main__":
    unittest.main()
