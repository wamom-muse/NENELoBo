import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nightly_publish
import test_dataset_export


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
        # 集計全文の末尾へ trace 自動取り込みサマリ（ここではスキップ理由）が付く。
        self.assertEqual(
            drop_file.read_text(encoding="utf-8"),
            "集計全文\n2行目\n\n"
            "== trace 自動取り込みサマリ ==\n"
            "状態: スキップ (理由: images_dir_missing)\n")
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
        payload = json.loads(
            ctx.exception.run_file.read_text(encoding="utf-8"))
        self.assertEqual(
            payload["trace_import"],
            {"status": "skipped", "reason": "images_dir_missing"})

    def test_drop_filename_is_drop_cat_safe(self):
        name = nightly_publish._drop_filename("2026/12:29 nightly")
        self.assertRegex(name, r"^[A-Za-z0-9_.-]+$")
        long_name = nightly_publish._drop_filename("a" * 300)
        self.assertLessEqual(len(long_name), 180)
        self.assertTrue(long_name.endswith("-analyze.txt"))

    def test_publish_skips_import_quietly_when_images_dir_missing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), \
             contextlib.redirect_stderr(err_buf):
            run_file, _summaries, _drop_file = self._publish(root, drop_dir)
        self.assertEqual(err_buf.getvalue(), "")
        payload = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(
            payload["trace_import"],
            {"status": "skipped", "reason": "images_dir_missing"})

    def test_publish_runs_trace_import_before_drop_and_appends_summary(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        images = root / "images"
        images.mkdir()
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()

        img_bytes = test_dataset_export.make_png_bytes(160, 90, seed=7)
        (images / "01.png").write_bytes(img_bytes)
        test_dataset_export.write_json(
            images / "01.png.json", test_dataset_export.make_label())
        sha = hashlib.sha256(img_bytes).hexdigest()
        img_bytes2 = test_dataset_export.make_png_bytes(160, 90, seed=8)
        (images / "02.png").write_bytes(img_bytes2)
        test_dataset_export.write_json(
            images / "02.png.json", test_dataset_export.make_label())
        sha2 = hashlib.sha256(img_bytes2).hexdigest()
        record = {
            "trace": {
                "trace_version": 1,
                "image_id": f"sha256:{sha}",
                "image": {"width": 160, "height": 90},
                "chart_type": {
                    "chart_type": "custom",
                    "chart_type_reasons": ["difficulty_logo"],
                    "custom_chart_confirmed": True,
                },
                "regions": {
                    "perfect_labels": [
                        {"x0": 0.2, "y0": 0.3, "x1": 0.35, "y1": 0.36},
                    ],
                    "miss_labels": [
                        {"x0": 0.2, "y0": 0.6, "x1": 0.35, "y1": 0.66},
                    ],
                },
                "final": {
                    "results": [dict(
                        test_dataset_export.COUNTS,
                        player=1,
                        song_title=test_dataset_export.SECRET_SONG,
                        song_difficulty="MASTER",
                    )],
                },
            },
            "label": test_dataset_export.make_label(),
            "line": 1,
        }
        record2 = {
            "trace": {
                "trace_version": 1,
                "image_id": f"sha256:{sha2}",
                "image": {"width": 160, "height": 90},
                "chart_type": {
                    "chart_type": "official",
                    "chart_type_reasons": ["difficulty_pill_no_logo"],
                    "custom_chart_confirmed": False,
                },
                "regions": {
                    "perfect_labels": [
                        {"x0": 0.2, "y0": 0.3, "x1": 0.35, "y1": 0.36},
                    ],
                    "miss_labels": [],
                },
                "final": {
                    "results": [dict(
                        test_dataset_export.COUNTS,
                        perfect=1,  # 不一致
                        player=1,
                        song_title=test_dataset_export.SECRET_SONG,
                        song_difficulty="MASTER",
                    )],
                },
            },
            "label": test_dataset_export.make_label(),
            "line": 2,
        }
        trace_file = root / "traces.jsonl"
        trace_file.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False)
                      for r in (record, record2)) + "\n",
            encoding="utf-8")

        call_order = []
        orig_build_site = nightly_publish.nightly_report_site.build_site
        orig_write_drop = nightly_publish._write_drop_file
        orig_import = nightly_publish.dataset_export.import_trace_records

        def spy_build_site(*args, **kwargs):
            call_order.append("build_site")
            return orig_build_site(*args, **kwargs)

        def spy_write_drop(*args, **kwargs):
            call_order.append("write_drop")
            return orig_write_drop(*args, **kwargs)

        def spy_import(*args, **kwargs):
            call_order.append("import_traces")
            return orig_import(*args, **kwargs)

        out_buf = io.StringIO()
        env_clean = {
            k: v for k, v in os.environ.items()
            if k != nightly_publish.TRACE_IMPORT_ENV
        }
        with mock.patch.dict(os.environ, env_clean, clear=True), \
             mock.patch.object(
                nightly_publish.trace_analyze, "load_manifest",
                return_value={}), \
             mock.patch.object(
                nightly_publish.trace_analyze, "analyze_records",
                return_value=_analysis(records=1, full=1)), \
             mock.patch.object(
                nightly_publish.trace_analyze, "render_text",
                return_value="集計全文"), \
             mock.patch.object(
                nightly_publish.nightly_report_site, "build_site",
                side_effect=spy_build_site), \
             mock.patch.object(
                nightly_publish, "_write_drop_file",
                side_effect=spy_write_drop), \
             mock.patch.object(
                nightly_publish.dataset_export, "import_trace_records",
                side_effect=spy_import), \
             contextlib.redirect_stdout(out_buf):
            run_file, summaries, drop_file = nightly_publish.publish(
                trace_file, None,
                {"run_id": "20261231-nightly"},
                root / "nightly-runs", root / "nightly-site",
                drop_dir=drop_dir)

        self.assertEqual(
            call_order, ["build_site", "import_traces", "write_drop"])
        self.assertEqual(len(summaries), 1)
        self.assertTrue(drop_file.is_file())
        drop_text = drop_file.read_text(encoding="utf-8")
        self.assertIn("集計全文", drop_text)
        self.assertIn("== trace 自動取り込みサマリ ==", drop_text)
        self.assertIn(
            "座標下書き: 生成=2 (完全一致由来=1, 不一致由来=1", drop_text)
        self.assertIn(
            "譜面種別: 自動入力=2 (official=1, custom=1", drop_text)
        self.assertNotIn(test_dataset_export.SECRET_SONG, drop_text)
        self.assertNotIn("01.png", drop_text)
        self.assertNotIn("02.png", drop_text)
        self.assertTrue((images / "01.png.boxes-draft.json").is_file())
        self.assertTrue((images / "02.png.boxes-draft.json").is_file())
        label_after = json.loads(
            (images / "01.png.json").read_text(encoding="utf-8"))
        self.assertEqual(label_after["chart_type"], "custom")
        self.assertEqual(label_after["chart_type_source"], "auto")
        label_after2 = json.loads(
            (images / "02.png.json").read_text(encoding="utf-8"))
        self.assertEqual(label_after2["chart_type"], "official")
        self.assertEqual(label_after2["chart_type_source"], "auto")
        payload = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["trace_import"]["status"], "ok")
        self.assertEqual(payload["trace_import"]["boxes"]["written"], 2)
        self.assertEqual(payload["trace_import"]["boxes"]["written_exact"], 1)
        self.assertEqual(
            payload["trace_import"]["boxes"]["written_mismatch"], 1)
        self.assertEqual(payload["trace_import"]["chart_type"]["updated"], 2)
        self.assertEqual(
            payload["trace_import"]["chart_type"]["updated_official"], 1)
        self.assertEqual(
            payload["trace_import"]["chart_type"]["updated_custom"], 1)
        self.assertIn("座標下書き: 生成=2", out_buf.getvalue())

    def test_publish_disabled_by_env_var(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "images").mkdir()
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()

        with mock.patch.dict(os.environ, {"NIGHTLY_TRACE_IMPORT": "0"}), \
             mock.patch.object(
                nightly_publish.dataset_export, "import_trace_records",
                side_effect=AssertionError("should be disabled")):
            run_file, _summaries, drop_file = self._publish(root, drop_dir)
        self.assertTrue(drop_file.is_file())
        drop_text = drop_file.read_text(encoding="utf-8")
        self.assertIn("== trace 自動取り込みサマリ ==", drop_text)
        self.assertIn("状態: スキップ (理由: disabled)", drop_text)
        payload = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(
            payload["trace_import"],
            {"status": "skipped", "reason": "disabled"})

    def test_publish_succeeds_when_postprocess_fails(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "images").mkdir()
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()
        trace = root / "traces.jsonl"
        trace.write_text("{}\n", encoding="utf-8")

        out_buf, err_buf = io.StringIO(), io.StringIO()
        env_clean = {
            k: v for k, v in os.environ.items()
            if k != nightly_publish.TRACE_IMPORT_ENV
        }
        with mock.patch.dict(os.environ, env_clean, clear=True), \
             mock.patch.object(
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
                return_value="集計全文"), \
             mock.patch.object(
                nightly_publish.dataset_export, "import_trace_records",
                side_effect=RuntimeError("disk boom")), \
             contextlib.redirect_stdout(out_buf), \
             contextlib.redirect_stderr(err_buf):
            rc = nightly_publish.main([
                str(trace),
                "--run-id", "20261231-nightly",
                "--runs-dir", str(root / "nightly-runs"),
                "--out", str(root / "nightly-site"),
                "--drop-dir", str(drop_dir),
            ])

        self.assertEqual(rc, 0)
        self.assertIn("disk boom", err_buf.getvalue())
        self.assertTrue(
            (root / "nightly-site" / "index.html").is_file())
        drop_file = drop_dir / "nightly-20261231-nightly-analyze.txt"
        self.assertTrue(drop_file.is_file())
        drop_text = drop_file.read_text(encoding="utf-8")
        self.assertIn("集計全文", drop_text)
        self.assertIn("== trace 自動取り込みサマリ ==", drop_text)
        self.assertIn("状態: 失敗 (RuntimeError: disk boom)", drop_text)
        run_file = root / "nightly-runs" / "20261231-nightly.json"
        payload = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["trace_import"]["status"], "failed")
        self.assertEqual(
            payload["trace_import"]["error_type"], "RuntimeError")
        self.assertIn("disk boom", payload["trace_import"]["error"])


if __name__ == "__main__":
    unittest.main()
