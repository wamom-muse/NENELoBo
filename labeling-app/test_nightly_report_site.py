import json
import tempfile
import unittest
from pathlib import Path

import nightly_report_site as site


def _group(records, full):
    return {
        "records": records, "labeled": records, "unlabeled": 0,
        "title": {"match": full, "null": records - full, "wrong": 0,
                  "total": records},
        "difficulty": {"match": full, "null": records - full, "wrong": 0,
                       "total": records, "unknown_truth": 0},
        "full_match": {"match": full, "total": records},
        "no_result": 0, "no_player_candidates": 0,
        "player_count_mismatch": 0, "error_row_images": 0,
        "counts_rows": {"match": records, "total": records},
    }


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
            "aspect": {"portrait": _group(23, 2),
                       "wide_16_9": _group(89, 76)},
            "screen_type": {"single": _group(954, 850),
                            "multi": _group(40, 5)},
            "label_quality": {"B": _group(201, 62),
                              "C": _group(799, 796)},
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

    def test_detail_charts_have_labels_counts_and_ci(self):
        summary = site.summarize({
            "run_id": "charts", "meta": {}, "analysis": _analysis()})
        detail = site.render_run(summary)
        self.assertIn("曲名・難易度の内訳", detail)
        self.assertIn("一致 251（83.7%）", detail)
        self.assertIn("未判定 37（12.3%）", detail)
        self.assertIn("誤判定 12（4.0%）", detail)
        self.assertIn("縦長（portrait）", detail)
        self.assertIn("8.7%（2/23、n=23、95%区間", detail)
        self.assertIn("マルチ（multi）", detail)
        self.assertIn("B（手入力・修正）", detail)
        self.assertIn("C（予測確定）", detail)
        self.assertIn("test（holdout・チューニング対象外）", detail)
        self.assertIn('role="img"', detail)
        self.assertIn("aria-label=", detail)
        self.assertIn("1枚あたり処理時間", detail)
        self.assertIn("p95", detail)
        self.assertIn("20.90秒", detail)
        self.assertIn("最大 35.50秒", detail)
        self.assertNotIn("<script", detail)
        self.assertNotIn("http://", detail)
        self.assertNotIn("https://", detail)

    def test_legacy_medley_merges_into_single_and_chart_type(self):
        analysis = _analysis()
        analysis["dimensions"]["screen_type"] = {
            "single": _group(900, 800),
            "medley": _group(54, 50),
            "multi": _group(40, 5),
            "versus": _group(6, 4),
        }
        analysis["dimensions"]["chart_type"] = {
            "official": _group(990, 855),
            "custom": _group(10, 4),
        }
        summary = site.summarize({
            "run_id": "legacy", "meta": {}, "analysis": analysis})
        screen = summary["dimensions"]["screen_type"]
        self.assertNotIn("medley", screen)
        self.assertEqual(screen["single"]["records"], 954)
        self.assertEqual(screen["single"]["full_match"]["match"], 850)
        # 元の run JSON は書き換えない。
        self.assertIn(
            "medley", analysis["dimensions"]["screen_type"])
        detail = site.render_run(summary)
        self.assertIn("ソロ（single）", detail)
        self.assertIn("マルチ（multi）", detail)
        self.assertIn("ランクマ（versus）", detail)
        self.assertNotIn("メドレー", detail)
        self.assertIn("譜面種別", detail)
        self.assertIn("公式（official）", detail)
        self.assertIn("カスタム（custom）", detail)

    def test_mobile_tables_wrap_instead_of_clipping(self):
        summary = site.summarize({
            "run_id": "mobile", "meta": {}, "analysis": _analysis()})
        detail = site.render_run(summary)
        self.assertIn("@media (max-width:640px)", detail)
        self.assertIn("table{table-layout:fixed;font-size:.78rem}",
                      detail)
        self.assertIn("white-space:normal;overflow-wrap:anywhere",
                      detail)
        self.assertIn(".table-wrap{overflow-x:visible}", detail)

    def test_wilson_interval_widens_for_small_n(self):
        small = site._wilson_interval(2, 23)
        large = site._wilson_interval(87, 1000)
        self.assertIsNotNone(small)
        self.assertIsNotNone(large)
        self.assertGreater(small[1] - small[0], large[1] - large[0])
        self.assertAlmostEqual(small[0], 0.024, places=3)
        self.assertAlmostEqual(small[1], 0.268, places=3)
        self.assertIsNone(site._wilson_interval(0, 0))
        self.assertIsNone(site._wilson_interval(None, 10))

    def test_missing_chart_data_does_not_crash(self):
        summary = site.summarize({
            "run_id": "empty", "meta": {},
            "analysis": {"records": 0, "overall": {},
                         "by_split": {}, "dimensions": {},
                         "performance": {}}})
        detail = site.render_run(summary)
        self.assertIn("夜間検証 empty", detail)
        self.assertNotIn("nan%", detail.lower())
        self.assertNotIn("曲名・難易度の内訳", detail)

    def test_index_single_run_has_no_fake_trend(self):
        _, out = self._build({"run1.json": {
            "meta": {"run_id": "only-run",
                     "started_at": "2026-12-29T03:00:00+09:00",
                     "planned_records": 1000,
                     "completed_records": 1000},
            "analysis": _analysis(records=1000, full=858)}})
        index = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("runが2件以上たまると", index)
        self.assertIn("標本差", index)
        self.assertNotIn("完全一致率の推移", index)
        self.assertNotIn("<polyline", index)

    def test_index_multiple_runs_show_trend_with_n_and_ci(self):
        _, out = self._build({
            "run1.json": {
                "meta": {"run_id": "run-a",
                         "started_at": "2026-12-29T03:00:00+09:00",
                         "planned_records": 1000,
                         "completed_records": 1000},
                "analysis": _analysis(records=1000, full=858)},
            "run2.json": {
                "meta": {"run_id": "run-b",
                         "started_at": "2026-12-30T03:00:00+09:00",
                         "planned_records": 500,
                         "completed_records": 500},
                "analysis": _analysis(records=500, full=440)},
        })
        index = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("完全一致率の推移", index)
        self.assertIn("1枚あたり中央値の推移", index)
        self.assertIn("85.8%（858/1,000、n=1,000、95%区間", index)
        self.assertIn("88.0%（440/500、n=500、95%区間", index)
        self.assertIn("構成の差", index)
        trend = index[index.index("完全一致率の推移"):]
        self.assertLess(trend.index("run-a"), trend.index("run-b"))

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
