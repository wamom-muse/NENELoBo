import json
import tempfile
import unittest
from pathlib import Path

import nightly_report_site as site


def _analysis(records=300, full=248):
    summary = {
        "records": records, "labeled": records, "unlabeled": 0,
        "title": {"match": 251, "null": 37, "wrong": 12, "total": records},
        "difficulty": {"match": 265, "null": 82, "wrong": 3,
                       "total": 350, "unknown_truth": 0},
        "full_match": {"match": full, "total": records},
        "no_result": 7, "no_player_candidates": 7,
        "player_count_mismatch": 20, "error_row_images": 0,
        "counts_rows": {"match": 300, "total": 350},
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
            "execution": {"count": records, "median": 2318.7,
                          "p90": 11440.0, "p95": 20900.0,
                          "max": 35500.0, "mean": 4646.0,
                          "total": 1394000.0}}},
            "test_records_excluded": 88},
    }


class NightlyReportSiteTest(unittest.TestCase):
    def _build(self, runs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        in_dir = Path(tmp.name) / "in"
        out_dir = Path(tmp.name) / "out"
        in_dir.mkdir()
        for name, payload in runs.items():
            (in_dir / name).write_text(
                json.dumps(payload), encoding="utf-8")
        summaries = site.build_site(in_dir, out_dir)
        return summaries, out_dir

    def test_completed_run(self):
        summaries, out = self._build({"run1.json": {
            "meta": {"run_id": "20261229-nightly",
                     "started_at": "2026-12-29T00:05:00+09:00",
                     "ended_at": "2026-12-29T02:40:00+09:00",
                     "planned_records": 2000,
                     "completed_records": 2000, "aborted": False},
            "analysis": _analysis()}})
        self.assertEqual(len(summaries), 1)
        index = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("20261229-nightly", index)
        self.assertIn("完走", index)
        detail = (out / "runs" / "20261229-nightly.html").read_text(
            encoding="utf-8")
        self.assertIn("248/300", detail)
        self.assertIn("2.32秒", detail)
        self.assertIn("portrait", detail)

    def test_aborted_run_shows_reason_and_progress(self):
        _, out = self._build({"run2.json": {
            "meta": {"run_id": "aborted-run", "planned_records": 2000,
                     "completed_records": 640, "aborted": True,
                     "abort_reason": "本番キュー待ち"},
            "analysis": _analysis(records=640, full=530)}})
        detail = (out / "runs" / "aborted-run.html").read_text(
            encoding="utf-8")
        self.assertIn("打ち切り: 本番キュー待ち", detail)
        self.assertIn("640 / 2,000件（32.0%）", detail)

    def test_analysis_only_and_escaping(self):
        _, out = self._build({"plain.json": _analysis()})
        self.assertTrue((out / "runs" / "plain.html").exists())
        summary = site.summarize({"run_id": "x", "meta": {
            "note": "<script>alert(1)</script>"}, "analysis": _analysis()})
        self.assertNotIn("<script>", site.render_run(summary))


if __name__ == "__main__":
    unittest.main()
