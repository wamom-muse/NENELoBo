import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nightly_publish


def _analysis(records=1000, full=858):
    summary = {
        "records": records, "labeled": records, "unlabeled": 0,
        "title": {"match": 870, "null": 100, "wrong": 30,
                  "total": records},
        "difficulty": {"match": 900, "null": 200, "wrong": 10,
                       "total": 1110, "unknown_truth": 0},
        "full_match": {"match": full, "total": records},
        "no_result": 20, "no_player_candidates": 20,
        "player_count_mismatch": 60, "error_row_images": 0,
        "counts_rows": {"match": 950, "total": 1110},
    }
    return {
        "records": records, "labeled_records": records,
        "overall": summary,
        "by_split": {"dev": summary, "validation": summary,
                     "test": summary, "unknown": {"records": 0}},
        "dimensions": {
            "aspect": {"portrait": summary, "wide_16_9": summary},
            "screen_type": {"single": summary, "multi": summary},
        },
        "performance": {"by_scope": {"dev_validation": {
            "execution": {"count": records, "median": 2500.0,
                          "p90": 11000.0, "p95": 20000.0,
                          "max": 35000.0, "mean": 4078.0,
                          "total": 4078000.0}}},
            "test_records_excluded": 0},
    }


class NightlyPublishTest(unittest.TestCase):
    def test_publish_writes_run_json_and_site(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        trace = root / "traces.jsonl"
        trace.write_text("{}\n", encoding="utf-8")
        with mock.patch.object(
                nightly_publish.trace_cache, "load_trace_records",
                return_value=[{}]), \
             mock.patch.object(
                nightly_publish.trace_analyze, "load_manifest",
                return_value={}), \
             mock.patch.object(
                nightly_publish.trace_analyze, "analyze_records",
                return_value=_analysis()):
            run_file, summaries = nightly_publish.publish(
                trace, None,
                {"run_id": "20261229-nightly", "planned_records": 2000,
                 "started_at": "2026-12-29T00:05:00+09:00"},
                root / "nightly-runs", root / "nightly-site")
        self.assertEqual(len(summaries), 1)
        payload = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["meta"]["completed_records"], 1000)
        index = (root / "nightly-site" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("20261229-nightly", index)
        detail = (root / "nightly-site" / "runs"
                  / "20261229-nightly.html").read_text(encoding="utf-8")
        self.assertIn("858/1,000", detail)
        self.assertIn("1,000 / 2,000件（50.0%）", detail)


if __name__ == "__main__":
    unittest.main()
