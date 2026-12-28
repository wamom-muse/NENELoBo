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
    def _publish(self, root, drop_dir, render_text="集計全文\n2行目"):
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
                return_value=_analysis()), \
             mock.patch.object(
                nightly_publish.trace_analyze, "render_text",
                return_value=render_text):
            return nightly_publish.publish(
                trace, None,
                {"run_id": "20261229-nightly", "planned_records": 2000,
                 "started_at": "2026-12-29T00:05:00+09:00"},
                root / "nightly-runs", root / "nightly-site",
                drop_dir=drop_dir)

    def test_publish_writes_run_json_site_and_drop_text(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()
        run_file, summaries, drop_file = self._publish(root, drop_dir)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(
            drop_file, drop_dir / "nightly-20261229-nightly-analyze.txt")
        # 手作業リダイレクト（print(render_text(...))）と同じ末尾改行。
        self.assertEqual(
            drop_file.read_text(encoding="utf-8"), "集計全文\n2行目\n")
        self.assertEqual(
            [p.name for p in drop_dir.iterdir()], [drop_file.name])
        payload = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["meta"]["completed_records"], 1000)
        index = (root / "nightly-site" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("20261229-nightly", index)
        detail = (root / "nightly-site" / "runs"
                  / "20261229-nightly.html").read_text(encoding="utf-8")
        self.assertIn("858/1,000", detail)
        self.assertIn("1,000 / 2,000件（50.0%）", detail)

    def test_drop_oversize_fails_without_truncating(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()
        with mock.patch.object(nightly_publish, "DROP_MAX_BYTES", 10):
            with self.assertRaises(
                    nightly_publish.DropWriteError) as ctx:
                self._publish(root, drop_dir, render_text="x" * 20)
        self.assertIn("上限を超える", str(ctx.exception))
        # サイト公開は済み、dropには部分ファイルも残らない。
        self.assertTrue(ctx.exception.run_file.exists())
        self.assertEqual(list(drop_dir.iterdir()), [])

    def test_drop_missing_dir_fails_loudly(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with self.assertRaises(nightly_publish.DropWriteError) as ctx:
            self._publish(root, root / "no-such-drop")
        self.assertIn("mount", str(ctx.exception))
        self.assertTrue(ctx.exception.run_file.exists())
        self.assertFalse((root / "no-such-drop").exists())

    def test_drop_filename_is_drop_cat_safe(self):
        name = nightly_publish._drop_filename("2026/12:29 nightly")
        self.assertRegex(name, r"^[A-Za-z0-9_.-]+$")
        long_name = nightly_publish._drop_filename("a" * 300)
        self.assertLessEqual(len(long_name), 180)
        self.assertTrue(long_name.endswith("-analyze.txt"))


if __name__ == "__main__":
    unittest.main()
