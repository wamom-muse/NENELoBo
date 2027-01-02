"""dataset_export.py（棚卸し・manifest・座標下書き自動生成）の単体テスト。

実行: cd labeling-app && python3 -m unittest test_dataset_export -v
"""
import ast
import contextlib
import hashlib
import io
import json
import os
import struct
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import boxes
import dataset_export

COUNTS = {"perfect": 100, "great": 2, "good": 1, "bad": 0, "miss": 1}
SECRET_SONG = "SecretUniqueSongTitleXYZ"
SECRET_USER_ID = "987654321098765432"
SECRET_MESSAGE_ID = "123456789012345678"
SECRET_USERNAME = "secret-labeler-alice"
SECRET_PLAYER_NAME = "secret-player-bob"


def _png_chunk(chunk_type, data):
    chunk = chunk_type + data
    return (
        struct.pack(">I", len(data))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


def make_png_bytes(width, height, seed=0):
    """PIL不要で有効な合成PNGバイト列を生成する。"""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = []
    # 実画像と同じ寸法ヘッダを持ちつつ、行ごとに軽く色を変えて異なるSHAを作る
    # 大きな寸法でも高速に済むよう、最小限の1行パターンを繰り返す
    r0 = (seed * 53 + 17) % 256
    g0 = (seed * 97 + 41) % 256
    b0 = (seed * 131 + 73) % 256
    row_body = bytes([r0, g0, b0]) * width
    first_row = b"\x00" + bytes([(r0 + 1) % 256, g0, b0]) + row_body[3:]
    other_row = b"\x00" + row_body
    rows.append(first_row)
    if height > 1:
        rows.append(other_row * (height - 1))
    idat = zlib.compress(b"".join(rows), level=1)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def write_json(path, data):
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def make_label(title=SECRET_SONG, source="manual", quality_extra=None,
               players=None):
    data = {
        "song_title": title,
        "players": players or [dict(COUNTS, difficulty="MASTER")],
        "source": source,
        "labeled_by": {
            "id": SECRET_USER_ID,
            "username": SECRET_USERNAME,
        },
    }
    if quality_extra:
        data.update(quality_extra)
    return data


def make_prediction(title=SECRET_SONG, difficulty="MASTER", counts=None,
                    extra_players=None, trace=None, include_trace=True):
    rows = [dict(
        counts or COUNTS,
        song_title=title,
        song_difficulty=difficulty,
        name=SECRET_PLAYER_NAME,
        name_image_base64="secret-b64",
    )]
    if extra_players:
        rows.extend(extra_players)
    payload = {
        "results": rows,
        "discord": {
            "user_id": SECRET_USER_ID,
            "message_id": SECRET_MESSAGE_ID,
            "format": "single-card",
        },
    }
    if include_trace:
        payload["trace"] = trace if trace is not None else {
            "image": {"width": 2532, "height": 1170},
            "regions": {
                "center_crop": {"x0": 0.111, "y0": 0.0, "x1": 0.889, "y1": 1.0},
                "normalized_size": [1800, 1080],
                "perfect_labels": [
                    {"x0": 0.2, "y0": 0.35, "x1": 0.35, "y1": 0.4,
                     "pixels": [360, 378, 630, 432]},
                ],
                "miss_labels": [
                    {"x0": 0.2, "y0": 0.65, "x1": 0.35, "y1": 0.7,
                     "pixels": [360, 702, 630, 756]},
                ],
            },
        }
    return payload


def make_box_sidecar(image_name, source="manual"):
    return {
        "image": image_name,
        "coordinate_space": boxes.COORDINATE_SPACE,
        "boxes": [
            {"class": "PERFECT", "x0": 0.3, "y0": 0.35,
             "x1": 0.4, "y1": 0.4, "source": source},
        ],
        "source": source,
    }


def build_synthetic_dataset(root):
    """inventory / manifest テスト用の小さい合成データを作る。"""
    data_dir = Path(root) / "labeling"
    images = data_dir / "images"
    images.mkdir(parents=True, exist_ok=True)

    # 1. single, manual (quality A: verified), has .boxes.json
    img1 = f"2026-01-01-{SECRET_MESSAGE_ID}-a.png"
    img1_bytes = make_png_bytes(160, 90, seed=1)
    (images / img1).write_bytes(img1_bytes)
    write_json(
        images / (img1 + ".json"),
        make_label(source="manual", quality_extra={"verified": True}))
    write_json(images / (img1 + ".ocr.json"), make_prediction())
    write_json(images / (img1 + ".boxes.json"), make_box_sidecar(img1))

    # 2. img1 と完全重複（同一バイト）、community (quality B), has draft only
    img2 = f"2026-01-02-{SECRET_MESSAGE_ID}-dup.png"
    (images / img2).write_bytes(img1_bytes)
    write_json(images / (img2 + ".json"), make_label(source="community"))
    write_json(images / (img2 + ".ocr.json"), make_prediction())
    write_json(
        images / (img2 + ".boxes-draft.json"),
        make_box_sidecar(img2, source="auto"))

    # 3. multi (2 players), ocr-confirmed (quality C), both boxes and draft
    img3 = "img3-multi.png"
    (images / img3).write_bytes(make_png_bytes(90, 160, seed=3))
    write_json(
        images / (img3 + ".json"),
        make_label(
            source="ocr-confirmed",
            players=[
                dict(COUNTS, difficulty="MASTER"),
                dict(COUNTS, difficulty="EXPERT"),
            ],
        ))
    write_json(images / (img3 + ".boxes.json"), make_box_sidecar(img3))
    write_json(
        images / (img3 + ".boxes-draft.json"),
        make_box_sidecar(img3, source="auto"))

    # 4. unlabeled, neither boxes nor draft
    img4 = "img4-unlabeled.png"
    (images / img4).write_bytes(make_png_bytes(120, 120, seed=4))

    return data_dir


class InventoryTest(unittest.TestCase):
    def test_inventory_counts_and_privacy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir = build_synthetic_dataset(tmp.name)

        records = dataset_export.load_annotated_records(data_dir)
        inv = dataset_export.build_inventory(records)
        text = dataset_export.render_inventory_text(inv)
        json_str = json.dumps(inv, ensure_ascii=False)

        self.assertEqual(inv["total"], 4)
        self.assertEqual(inv["unique_sha"], 3)
        self.assertEqual(inv["groups"], 3)
        self.assertEqual(inv["duplicate_groups"], 1)
        self.assertEqual(inv["duplicate_group_images"], 2)
        # img1/img2 は重複グループなので代表1件、img3 が1件、img4は未ラベル
        self.assertEqual(inv["evaluation_representatives"], 2)
        self.assertEqual(inv["primary_evaluation_representatives"], 1)

        self.assertEqual(sum(inv["split"].values()), 4)
        self.assertEqual(inv["label_source"]["manual"], 1)
        self.assertEqual(inv["label_source"]["community"], 1)
        self.assertEqual(inv["label_source"]["ocr-confirmed"], 1)
        self.assertEqual(inv["label_source"]["unlabeled"], 1)

        self.assertEqual(inv["screen_type"]["single"], 2)
        self.assertEqual(inv["screen_type"]["multi"], 1)
        self.assertEqual(inv["screen_type"]["unknown"], 1)

        self.assertEqual(inv["label_quality"]["A"], 1)
        self.assertEqual(inv["label_quality"]["B"], 1)
        self.assertEqual(inv["label_quality"]["C"], 1)
        self.assertEqual(inv["label_quality"]["unlabeled"], 1)

        self.assertEqual(inv["boxes"]["has_boxes"], 2)
        self.assertEqual(inv["boxes"]["has_draft_boxes"], 2)
        self.assertEqual(inv["boxes"]["boxes_only"], 1)
        self.assertEqual(inv["boxes"]["draft_only"], 1)
        self.assertEqual(inv["boxes"]["both"], 1)
        self.assertEqual(inv["boxes"]["neither"], 1)
        self.assertEqual(sum(inv["aspect_bucket"].values()), 4)

        # 個人情報・曲名・ユーザーID・メッセージIDがテキストにもJSONにも含まれない
        for secret in (SECRET_SONG, SECRET_USER_ID, SECRET_MESSAGE_ID,
                       SECRET_USERNAME, SECRET_PLAYER_NAME, "img3-multi.png"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json_str)

    def test_inventory_cli_json_output_and_drop(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = build_synthetic_dataset(root)
        drop_dir = root / "muse-drop"
        drop_dir.mkdir()
        out_txt = root / "out" / "inv.txt"
        out_json = root / "out" / "inv.json"

        fixed_now = datetime(2026, 12, 31, 22, 15, 30,
                             tzinfo=timezone(timedelta(hours=9)))
        buf = io.StringIO()
        with mock.patch.object(dataset_export, "_now_jst",
                               return_value=fixed_now), \
             contextlib.redirect_stdout(buf):
            rc = dataset_export.main([
                "inventory",
                "--data-dir", str(data_dir),
                "--output", str(out_txt),
                "--json-output", str(out_json),
                "--drop-dir", str(drop_dir),
            ])
        self.assertEqual(rc, 0)
        self.assertTrue(out_txt.is_file())
        self.assertTrue(out_json.is_file())
        loaded = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(loaded["total"], 4)

        expected_drop = drop_dir / "dataset-inventory-20261231-221530.txt"
        self.assertTrue(expected_drop.is_file())
        self.assertEqual(
            expected_drop.read_text(encoding="utf-8"),
            out_txt.read_text(encoding="utf-8"))


class ManifestTest(unittest.TestCase):
    def test_manifest_has_boxes_holdout_note_and_deterministic(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = build_synthetic_dataset(root)
        out1 = root / "manifest1.json"
        out2 = root / "manifest2.json"

        buf1, buf2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc1 = dataset_export.main([
                "manifest", "--data-dir", str(data_dir),
                "--output", str(out1),
            ])
        with contextlib.redirect_stdout(buf2):
            rc2 = dataset_export.main([
                "manifest", "--data-dir", str(data_dir),
                "--output", str(out2),
            ])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)

        raw1 = out1.read_text(encoding="utf-8")
        raw2 = out2.read_text(encoding="utf-8")
        # 同じ入力で2回実行して完全一致（決定的）
        self.assertEqual(raw1, raw2)

        data = json.loads(raw1)
        # holdout 注記フィールド
        self.assertIn("split_notes", data)
        policy = data["split_notes"]["policy"]
        self.assertIn("dev", policy)
        self.assertIn("validation", policy)
        self.assertIn("test", policy)
        self.assertIn("holdout", policy)

        # 全レコードに has_boxes / has_draft_boxes が入り、split が dev/validation/test
        self.assertEqual(len(data["records"]), 4)
        by_rel = {r["relative_path"]: r for r in data["records"]}
        for rec in data["records"]:
            self.assertIn(rec["split"], ("dev", "validation", "test"))
            self.assertIsInstance(rec["has_boxes"], bool)
            self.assertIsInstance(rec["has_draft_boxes"], bool)
            self.assertNotIn(SECRET_MESSAGE_ID, rec["relative_path"])

        self.assertTrue(by_rel["images/2026-01-01-redacted-a.png"]["has_boxes"])
        self.assertFalse(
            by_rel["images/2026-01-01-redacted-a.png"]["has_draft_boxes"])
        self.assertFalse(
            by_rel["images/2026-01-02-redacted-dup.png"]["has_boxes"])
        self.assertTrue(
            by_rel["images/2026-01-02-redacted-dup.png"]["has_draft_boxes"])
        self.assertTrue(by_rel["images/img3-multi.png"]["has_boxes"])
        self.assertTrue(by_rel["images/img3-multi.png"]["has_draft_boxes"])
        self.assertFalse(by_rel["images/img4-unlabeled.png"]["has_boxes"])
        self.assertFalse(by_rel["images/img4-unlabeled.png"]["has_draft_boxes"])

        # 標準出力にサマリが出ていること
        summary_out = buf1.getvalue()
        self.assertIn("split別件数・比率", summary_out)
        self.assertIn("holdout", summary_out)

    def test_manifest_requires_output(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                dataset_export.main(["manifest"])
        self.assertNotEqual(ctx.exception.code, 0)


class DraftsTest(unittest.TestCase):
    def _setup_images(self, root):
        data_dir = Path(root) / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True, exist_ok=True)
        specs = [
            # (name, width, height, seed)
            ("01_match_wide.png", 2532, 1170, 1),
            ("02_mismatch.png", 1800, 1080, 2),
            ("03_has_boxes.png", 1800, 1080, 3),
            ("04_has_draft.png", 1800, 1080, 4),
            ("05_match_portrait.png", 1170, 2532, 5),
        ]
        for name, w, h, seed in specs:
            (images / name).write_bytes(make_png_bytes(w, h, seed=seed))
            write_json(images / (name + ".json"), make_label())
        # 人間入力済み
        write_json(
            images / "03_has_boxes.png.boxes.json",
            make_box_sidecar("03_has_boxes.png", source="manual"))
        # 下書き既存
        write_json(
            images / "04_has_draft.png.boxes-draft.json",
            make_box_sidecar("04_has_draft.png", source="auto"))
        return data_dir, images

    def test_drafts_writes_only_full_match_and_roundtrips_coords(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir, images = self._setup_images(tmp.name)
        drop_dir = Path(tmp.name) / "muse-drop"
        drop_dir.mkdir()

        crop_perfect = {"x0": 0.22, "y0": 0.34, "x1": 0.38, "y1": 0.39}
        crop_miss = {"x0": 0.22, "y0": 0.64, "x1": 0.38, "y1": 0.69}
        called = []

        def fake_fetch(url, filename, data, timeout=180, trace=False):
            self.assertTrue(trace)
            called.append(filename)
            if filename == "02_mismatch.png":
                return make_prediction(
                    counts=dict(COUNTS, perfect=99),
                    trace={"regions": {
                        "perfect_labels": [crop_perfect],
                        "miss_labels": [crop_miss],
                    }})
            return make_prediction(
                trace={"regions": {
                    "perfect_labels": [crop_perfect],
                    "miss_labels": [crop_miss],
                }})

        with mock.patch.object(
                dataset_export.evaluation, "fetch_prediction",
                side_effect=fake_fetch):
            summary = dataset_export.generate_drafts(
                data_dir, "http://calc/ocr",
                concurrency=2, progress=False,
                generated_at="2026-12-31T22:00:00+09:00")

        # 人間入力済みと下書き既存は送信されない
        self.assertEqual(
            sorted(called),
            ["01_match_wide.png", "02_mismatch.png", "05_match_portrait.png"])
        self.assertEqual(summary["labeled_total"], 5)
        self.assertEqual(summary["skipped_has_boxes"], 1)
        self.assertEqual(summary["skipped_has_draft"], 1)
        self.assertEqual(summary["target_count"], 3)
        self.assertEqual(summary["full_match"], 2)
        self.assertEqual(summary["written"], 2)
        self.assertEqual(summary["mismatch"], 1)
        self.assertEqual(summary["failed"], 0)

        # 不一致画像は下書きが書かれない
        self.assertFalse((images / "02_mismatch.png.boxes-draft.json").exists())

        # 完全一致画像の下書き形式と座標往復検証（横長・縦長両方）
        for name, width, height in (
                ("01_match_wide.png", 2532, 1170),
                ("05_match_portrait.png", 1170, 2532)):
            draft_file = images / (name + ".boxes-draft.json")
            self.assertTrue(draft_file.is_file())
            payload = json.loads(draft_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["image"], name)
            self.assertEqual(
                payload["coordinate_space"], boxes.COORDINATE_SPACE)
            self.assertEqual(payload["source"], "auto")
            self.assertEqual(
                payload["generated_at"], "2026-12-31T22:00:00+09:00")
            self.assertEqual(len(payload["boxes"]), 2)
            # boxes.normalize_boxes と extract_draft をそのまま通る
            normalized = boxes.normalize_boxes(payload["boxes"])
            extracted = boxes.extract_draft(payload, None, width, height)
            self.assertIsNotNone(extracted)
            self.assertEqual(len(extracted["boxes"]), 2)

            # 往復確認: 切り抜き基準 -> 原画像基準(保存値) -> 切り抜き基準
            for saved_box, expected_crop, cls in (
                    (normalized[0], crop_perfect, "PERFECT"),
                    (normalized[1], crop_miss, "MISS")):
                self.assertEqual(saved_box["class"], cls)
                self.assertEqual(saved_box["source"], "auto")
                back_crop = boxes.to_center_crop_box(saved_box, width, height)
                self.assertIsNotNone(back_crop)
                for k in ("x0", "y0", "x1", "y1"):
                    self.assertAlmostEqual(
                        back_crop[k], expected_crop[k], places=5)

    def test_drafts_overwrite_flag_and_limit_and_dry_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir, images = self._setup_images(tmp.name)

        # dry-run は fetch を呼ばずファイルも書かない
        with mock.patch.object(
                dataset_export.evaluation, "fetch_prediction") as m_fetch:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = dataset_export.main([
                    "drafts", "--data-dir", str(data_dir), "--dry-run",
                ])
        self.assertEqual(rc, 0)
        m_fetch.assert_not_called()
        self.assertIn("今回の対象件数: 3", buf.getvalue())

        # --overwrite-drafts + --limit 2: 04_has_draft も候補に入り、03_has_boxes はスキップ
        called = []

        def fake_fetch(url, filename, data, timeout=180, trace=False):
            called.append(filename)
            return make_prediction()

        with mock.patch.object(
                dataset_export.evaluation, "fetch_prediction",
                side_effect=fake_fetch):
            summary = dataset_export.generate_drafts(
                data_dir, "http://calc/ocr",
                overwrite_drafts=True, limit=2, progress=False)
        self.assertEqual(summary["skipped_has_boxes"], 1)
        self.assertEqual(summary["skipped_has_draft"], 0)
        self.assertEqual(summary["candidate_total"], 4)
        self.assertEqual(summary["target_count"], 2)
        self.assertEqual(len(called), 2)
        self.assertNotIn("03_has_boxes.png", called)

    def test_drafts_stops_on_first_missing_trace(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir, _images = self._setup_images(tmp.name)
        called = []

        def no_trace_fetch(url, filename, data, timeout=180, trace=False):
            called.append(filename)
            return make_prediction(include_trace=False)

        err_buf = io.StringIO()
        with mock.patch.object(
                dataset_export.evaluation, "fetch_prediction",
                side_effect=no_trace_fetch), \
             contextlib.redirect_stderr(err_buf):
            rc = dataset_export.main([
                "drafts", "--data-dir", str(data_dir),
                "--concurrency", "3",
            ])
        self.assertEqual(rc, 2)
        # 最初の1件で止まり大量送信しない
        self.assertEqual(len(called), 1)
        err_text = err_buf.getvalue()
        self.assertIn("OCR_ALLOW_TRACE", err_text)
        self.assertIn("OCR_API_KEY", err_text)

    def test_drafts_cli_drop_summary(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir, _images = self._setup_images(tmp.name)
        drop_dir = Path(tmp.name) / "muse-drop"
        drop_dir.mkdir()
        fixed_now = datetime(2026, 12, 31, 22, 30, 0,
                             tzinfo=timezone(timedelta(hours=9)))

        with mock.patch.object(
                dataset_export.evaluation, "fetch_prediction",
                return_value=make_prediction()), \
             mock.patch.object(
                dataset_export, "_now_jst", return_value=fixed_now), \
             contextlib.redirect_stdout(io.StringIO()):
            rc = dataset_export.main([
                "drafts", "--data-dir", str(data_dir),
                "--limit", "1",
                "--drop-dir", str(drop_dir),
            ])
        self.assertEqual(rc, 0)
        drop_file = drop_dir / "dataset-drafts-20261231-223000.txt"
        self.assertTrue(drop_file.is_file())
        body = drop_file.read_text(encoding="utf-8")
        self.assertIn("下書き書き出し: 1", body)
        self.assertNotIn(SECRET_SONG, body)
        self.assertNotIn(SECRET_USER_ID, body)


class DropConstraintsTest(unittest.TestCase):
    def test_drop_oversize_fails_without_truncating(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        drop_dir = Path(tmp.name) / "muse-drop"
        drop_dir.mkdir()

        with mock.patch.object(dataset_export, "DROP_MAX_BYTES", 32):
            with self.assertRaises(dataset_export.DropWriteError) as ctx:
                dataset_export.write_drop_text(
                    drop_dir, "dataset-inventory-20261231-220000.txt",
                    "x" * 100)
        self.assertIn("上限を超える", str(ctx.exception))
        # 切り捨てず未配置（一時ファイルも残らない）
        self.assertEqual(list(drop_dir.iterdir()), [])

    def test_drop_missing_dir_fails(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing = Path(tmp.name) / "no-such-drop"
        with self.assertRaises(dataset_export.DropWriteError):
            dataset_export.write_drop_text(
                missing, "dataset-inventory-20261231-220000.txt", "ok")
        self.assertFalse(missing.exists())

    def test_drop_filename_constraints(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        drop_dir = Path(tmp.name) / "muse-drop"
        drop_dir.mkdir()

        valid = dataset_export.drop_filename(
            "dataset-inventory",
            datetime(2026, 12, 31, 21, 45, 0,
                     tzinfo=timezone(timedelta(hours=9))))
        self.assertEqual(valid, "dataset-inventory-20261231-214500.txt")
        self.assertRegex(valid, r"^[A-Za-z0-9._-]+$")

        for bad in (
                "../escape.txt",
                "sub/file.txt",
                "space name.txt",
                "日本語.txt",
                ".hidden.txt",
                "a" * 181 + ".txt",
                ""):
            with self.assertRaises(dataset_export.DropWriteError, msg=bad):
                dataset_export.write_drop_text(drop_dir, bad, "ok")
        self.assertEqual(list(drop_dir.iterdir()), [])


class CliDefaultNoOpTest(unittest.TestCase):
    def test_no_subcommand_does_nothing(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dataset_export.main([])
        self.assertEqual(rc, 0)
        self.assertIn("inventory", buf.getvalue())
        self.assertIn("manifest", buf.getvalue())
        self.assertIn("drafts", buf.getvalue())
        self.assertIn("import-traces", buf.getvalue())
        self.assertIn("export", buf.getvalue())


def _make_trace_envelope(image_bytes, *, title=SECRET_SONG,
                         difficulty="MASTER", counts=None,
                         width=2532, height=1170, include_image_dim=True,
                         regions=None, include_regions=True,
                         chart_top=None, chart_final=None,
                         chart_row=None, label=None):
    sha = hashlib.sha256(image_bytes).hexdigest()
    row = dict(
        counts or COUNTS,
        player=1,
        song_title=title,
        song_difficulty=difficulty,
    )
    if chart_row:
        row.update(chart_row)
    final = {"results": [row]}
    if chart_final:
        final.update(chart_final)
    trace = {
        "trace_version": 1,
        "image_id": f"sha256:{sha}",
        "final": final,
    }
    if include_image_dim:
        trace["image"] = {"width": width, "height": height}
    if include_regions:
        trace["regions"] = regions if regions is not None else {
            "perfect_labels": [
                {"x0": 0.22, "y0": 0.34, "x1": 0.38, "y1": 0.39},
            ],
            "miss_labels": [
                {"x0": 0.22, "y0": 0.64, "x1": 0.38, "y1": 0.69},
            ],
        }
    if chart_top:
        trace.update(chart_top)
    envelope = {"trace": trace}
    if label is not None:
        envelope["label"] = label
    return envelope


def _write_jsonl(path, records):
    Path(path).write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )


class ImportTracesTest(unittest.TestCase):
    def test_boxes_rules_and_dimension_fallback(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        # 1. 完全一致 (trace.image あり) -> exact 下書き生成
        b1 = make_png_bytes(160, 90, seed=1)
        (images / "01_match.png").write_bytes(b1)
        write_json(images / "01_match.png.json", make_label())

        # 2. 完全一致 (trace.image なし -> 画像ヘッダから寸法取得) -> exact 下書き生成
        b2 = make_png_bytes(120, 240, seed=2)
        (images / "02_header_dim.png").write_bytes(b2)
        write_json(images / "02_header_dim.png.json", make_label())

        # 3. 予測不一致 (矩形あり) -> mismatch 下書き生成
        b3 = make_png_bytes(160, 90, seed=3)
        (images / "03_mismatch.png").write_bytes(b3)
        write_json(images / "03_mismatch.png.json", make_label())

        # 4. 人間入力済み (.boxes.json) -> 上書きしない・下書き作らない
        b4 = make_png_bytes(160, 90, seed=4)
        (images / "04_has_boxes.png").write_bytes(b4)
        write_json(images / "04_has_boxes.png.json", make_label())
        human_box = make_box_sidecar("04_has_boxes.png", source="manual")
        write_json(images / "04_has_boxes.png.boxes.json", human_box)

        # 5. 旧形式下書き既存 (.boxes-draft.json、draft_originなし) -> 上書きしない
        b5 = make_png_bytes(160, 90, seed=5)
        (images / "05_has_draft.png").write_bytes(b5)
        write_json(images / "05_has_draft.png.json", make_label())
        existing_draft = make_box_sidecar("05_has_draft.png", source="auto")
        write_json(
            images / "05_has_draft.png.boxes-draft.json", existing_draft)

        # 6. 矩形なし -> 書かない
        b6 = make_png_bytes(160, 90, seed=6)
        (images / "06_no_regions.png").write_bytes(b6)
        write_json(images / "06_no_regions.png.json", make_label())

        # 7. 未ラベル画像 -> スキップ
        b7 = make_png_bytes(160, 90, seed=7)
        (images / "07_unlabeled.png").write_bytes(b7)

        # 8. ディスクに存在しない画像 sha256 -> スキップ
        b_missing = make_png_bytes(160, 90, seed=99)

        trace_file = root / "traces.jsonl"
        _write_jsonl(trace_file, [
            _make_trace_envelope(b1, width=2532, height=1170),
            _make_trace_envelope(b2, include_image_dim=False),
            _make_trace_envelope(b3, counts=dict(COUNTS, perfect=99)),
            _make_trace_envelope(b4),
            _make_trace_envelope(b5),
            _make_trace_envelope(
                b6, regions={"perfect_labels": [], "miss_labels": []}),
            _make_trace_envelope(b7),
            _make_trace_envelope(b_missing),
            # 1番の重複レコード（先勝ちで壊れない）
            _make_trace_envelope(b1, counts=dict(COUNTS, perfect=1)),
        ])

        summary = dataset_export.import_traces(
            trace_file, data_dir,
            generated_at="2026-12-31T23:00:00+09:00")

        self.assertEqual(summary["total_records"], 9)
        self.assertEqual(summary["processed"], 6)
        self.assertEqual(summary["skipped_records"]["image_not_found"], 1)
        self.assertEqual(summary["skipped_records"]["no_label"], 1)
        self.assertEqual(summary["skipped_records"]["duplicate_image"], 1)

        self.assertEqual(summary["boxes"]["written"], 3)
        self.assertEqual(summary["boxes"]["written_exact"], 2)
        self.assertEqual(summary["boxes"]["written_mismatch"], 1)
        self.assertEqual(summary["boxes"]["replaced_mismatch_with_exact"], 0)
        self.assertEqual(summary["boxes"]["failed"], 0)
        self.assertEqual(summary["boxes"]["skipped"]["has_boxes"], 1)
        self.assertEqual(summary["boxes"]["skipped"]["has_draft"], 1)
        self.assertEqual(summary["boxes"]["skipped"]["no_boxes"], 1)

        # 01 / 02 は exact 下書き生成され、座標往復が一致する
        d1 = json.loads(
            (images / "01_match.png.boxes-draft.json").read_text("utf-8"))
        self.assertEqual(d1["image"], "01_match.png")
        self.assertEqual(d1["coordinate_space"], boxes.COORDINATE_SPACE)
        self.assertEqual(d1["source"], "auto")
        self.assertEqual(d1["draft_origin"], "exact")
        self.assertEqual(len(d1["boxes"]), 2)
        back1 = boxes.to_center_crop_box(d1["boxes"][0], 2532, 1170)
        self.assertAlmostEqual(back1["x0"], 0.22, places=5)

        d2 = json.loads(
            (images / "02_header_dim.png.boxes-draft.json").read_text("utf-8"))
        self.assertEqual(d2["draft_origin"], "exact")
        back2 = boxes.to_center_crop_box(d2["boxes"][0], 120, 240)
        self.assertAlmostEqual(back2["y0"], 0.34, places=5)

        # 03 は mismatch 由来で下書き生成される
        d3 = json.loads(
            (images / "03_mismatch.png.boxes-draft.json").read_text("utf-8"))
        self.assertEqual(d3["source"], "auto")
        self.assertEqual(d3["draft_origin"], "mismatch")
        self.assertEqual(len(d3["boxes"]), 2)

        # 04 / 06 は下書きなし、04 / 05 は既存内容が不変
        self.assertFalse(
            (images / "04_has_boxes.png.boxes-draft.json").exists())
        self.assertEqual(
            json.loads(
                (images / "04_has_boxes.png.boxes.json").read_text("utf-8")),
            human_box)
        self.assertEqual(
            json.loads(
                (images / "05_has_draft.png.boxes-draft.json").read_text(
                    "utf-8")),
            existing_draft)
        self.assertFalse(
            (images / "06_no_regions.png.boxes-draft.json").exists())

        # プライバシー: 集計テキスト・JSONに曲名やファイル名、個人情報が出ない
        text = dataset_export.render_import_traces_summary(summary)
        self.assertIn("完全一致由来=2", text)
        self.assertIn("不一致由来=1", text)
        json_text = json.dumps(summary, ensure_ascii=False)
        for secret in (SECRET_SONG, SECRET_USER_ID, SECRET_USERNAME,
                       "01_match.png", "03_mismatch.png"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json_text)

    def test_existing_draft_replacement_matrix(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        old_box = [{"class": "PERFECT", "x0": 0.1, "y0": 0.1,
                    "x1": 0.2, "y1": 0.2, "source": "auto"}]

        def setup_img(name, seed, existing_origin):
            data = make_png_bytes(160, 90, seed=seed)
            (images / name).write_bytes(data)
            write_json(images / (name + ".json"), make_label())
            draft = {
                "image": name,
                "coordinate_space": boxes.COORDINATE_SPACE,
                "boxes": old_box,
                "source": "auto",
            }
            if existing_origin is not None:
                draft["draft_origin"] = existing_origin
            write_json(images / (name + ".boxes-draft.json"), draft)
            return data, draft

        # 1. 既存 mismatch + 新 exact -> 置き換え可
        b_m2e, _ = setup_img("01_m2e.png", 41, "mismatch")
        # 2. 既存 mismatch + 新 mismatch -> 置き換えない
        b_m2m, orig_m2m = setup_img("02_m2m.png", 42, "mismatch")
        # 3. 既存 exact + 新 exact -> 置き換えない
        b_e2e, orig_e2e = setup_img("03_e2e.png", 43, "exact")
        # 4. 既存 exact + 新 mismatch -> 置き換えない
        b_e2m, orig_e2m = setup_img("04_e2m.png", 44, "exact")
        # 5. 既存旧形式 (draft_originなし) + 新 exact -> 置き換えない
        b_l2e, orig_l2e = setup_img("05_l2e.png", 45, None)
        # 6. 既存 mismatch + 新 exact だが矩形なし -> 既存を壊さずスキップ
        b_m2empty, orig_m2empty = setup_img("06_m2empty.png", 46, "mismatch")

        trace_file = root / "replace.jsonl"
        _write_jsonl(trace_file, [
            _make_trace_envelope(b_m2e, width=160, height=90),
            _make_trace_envelope(
                b_m2m, counts=dict(COUNTS, perfect=1), width=160, height=90),
            _make_trace_envelope(b_e2e, width=160, height=90),
            _make_trace_envelope(
                b_e2m, counts=dict(COUNTS, perfect=1), width=160, height=90),
            _make_trace_envelope(b_l2e, width=160, height=90),
            _make_trace_envelope(
                b_m2empty, width=160, height=90,
                regions={"perfect_labels": [], "miss_labels": []}),
        ])

        s1 = dataset_export.import_traces(
            trace_file, data_dir, enable_chart_type=False)
        self.assertEqual(s1["boxes"]["written"], 1)
        self.assertEqual(s1["boxes"]["written_exact"], 1)
        self.assertEqual(s1["boxes"]["written_mismatch"], 0)
        self.assertEqual(s1["boxes"]["replaced_mismatch_with_exact"], 1)
        self.assertEqual(s1["boxes"]["skipped"]["has_draft"], 4)
        self.assertEqual(s1["boxes"]["skipped"]["no_boxes"], 1)

        after_m2e = json.loads(
            (images / "01_m2e.png.boxes-draft.json").read_text("utf-8"))
        self.assertEqual(after_m2e["draft_origin"], "exact")
        self.assertEqual(len(after_m2e["boxes"]), 2)

        for fname, orig in (
                ("02_m2m.png.boxes-draft.json", orig_m2m),
                ("03_e2e.png.boxes-draft.json", orig_e2e),
                ("04_e2m.png.boxes-draft.json", orig_e2m),
                ("05_l2e.png.boxes-draft.json", orig_l2e),
                ("06_m2empty.png.boxes-draft.json", orig_m2empty)):
            self.assertEqual(
                json.loads((images / fname).read_text("utf-8")), orig, fname)

        # 2回目実行: 置換済みの 01_m2e も exact になったので一切書き換わらない（冪等）
        snap_m2e = (images / "01_m2e.png.boxes-draft.json").read_bytes()
        s2 = dataset_export.import_traces(
            trace_file, data_dir, enable_chart_type=False)
        self.assertEqual(s2["boxes"]["written"], 0)
        self.assertEqual(s2["boxes"]["replaced_mismatch_with_exact"], 0)
        self.assertEqual(s2["boxes"]["skipped"]["has_draft"], 5)
        self.assertEqual(s2["boxes"]["skipped"]["no_boxes"], 1)
        self.assertEqual(
            (images / "01_m2e.png.boxes-draft.json").read_bytes(), snap_m2e)

    def test_chart_type_rules_and_field_preservation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        # 1. custom_chart_confirmed=True（calc trace["chart_type"] dict 形式）
        #    chart_type未設定 + 不一致でも custom が入る + 他フィールド保持
        b1 = make_png_bytes(160, 90, seed=11)
        (images / "01_custom_dict.png").write_bytes(b1)
        orig_label1 = make_label(
            quality_extra={"verified": True, "extra_keep": {"k": [1, 2]}})
        write_json(images / "01_custom_dict.png.json", orig_label1)

        # 2. chart_type="custom" + bottom_indicator（final直下、ラベルunknown）
        b2 = make_png_bytes(160, 90, seed=12)
        (images / "02_custom_bottom.png").write_bytes(b2)
        write_json(
            images / "02_custom_bottom.png.json",
            make_label(quality_extra={"chart_type": "unknown"}))

        # 3. 既に人間設定 official（旧形式: chart_type_sourceなし）-> customでも上書きしない
        b3 = make_png_bytes(160, 90, seed=13)
        (images / "03_legacy_official.png").write_bytes(b3)
        orig_label3 = make_label(quality_extra={"chart_type": "official"})
        write_json(images / "03_legacy_official.png.json", orig_label3)

        # 4. 既に人間設定 official (chart_type_source="manual") -> customでも上書きしない
        b4 = make_png_bytes(160, 90, seed=14)
        (images / "04_manual_official.png").write_bytes(b4)
        orig_label4 = make_label(quality_extra={
            "chart_type": "official", "chart_type_source": "manual"})
        write_json(images / "04_manual_official.png.json", orig_label4)

        # 5. 自動入力済み official (chart_type_source="auto") + custom確定 -> customへ更新
        b5 = make_png_bytes(160, 90, seed=15)
        (images / "05_auto_official_to_custom.png").write_bytes(b5)
        orig_label5 = make_label(quality_extra={
            "chart_type": "official", "chart_type_source": "auto"})
        write_json(images / "05_auto_official_to_custom.png.json", orig_label5)

        # 6. 自動入力済み official + official判定 -> 冪等スキップ
        b6 = make_png_bytes(160, 90, seed=16)
        (images / "06_auto_official_same.png").write_bytes(b6)
        orig_label6 = make_label(quality_extra={
            "chart_type": "official", "chart_type_source": "auto"})
        write_json(images / "06_auto_official_same.png.json", orig_label6)

        # 7. 未設定 + official判定 -> official + chart_type_source="auto"
        b7 = make_png_bytes(160, 90, seed=17)
        (images / "07_official_new.png").write_bytes(b7)
        orig_label7 = make_label(quality_extra={"extra_keep": 123})
        write_json(images / "07_official_new.png.json", orig_label7)

        # 8. 既に custom（auto） + official判定 -> 上書きしない
        b8 = make_png_bytes(160, 90, seed=18)
        (images / "08_auto_custom_vs_official.png").write_bytes(b8)
        orig_label8 = make_label(quality_extra={
            "chart_type": "custom", "chart_type_source": "auto"})
        write_json(images / "08_auto_custom_vs_official.png.json", orig_label8)

        # 9. 既に custom（manual） + official判定 -> 上書きしない
        b9 = make_png_bytes(160, 90, seed=19)
        (images / "09_manual_custom_vs_official.png").write_bytes(b9)
        orig_label9 = make_label(quality_extra={
            "chart_type": "custom", "chart_type_source": "manual"})
        write_json(
            images / "09_manual_custom_vs_official.png.json", orig_label9)

        # 10. total_notes_mismatch のみ（疑いのみ） -> unknown扱いで入力しない
        b10 = make_png_bytes(160, 90, seed=20)
        (images / "10_suspected_only.png").write_bytes(b10)
        orig_label10 = make_label()
        write_json(images / "10_suspected_only.png.json", orig_label10)

        # 11. unknown 判定 -> 入力しない
        b11 = make_png_bytes(160, 90, seed=21)
        (images / "11_unknown.png").write_bytes(b11)
        orig_label11 = make_label()
        write_json(images / "11_unknown.png.json", orig_label11)

        trace_file = root / "chart_traces.jsonl"
        official_meta = {
            "chart_type": {
                "chart_type": "official",
                "chart_type_reasons": ["difficulty_pill_no_logo"],
                "custom_chart_confirmed": False,
            },
        }
        custom_meta = {
            "chart_type": {
                "chart_type": "custom",
                "chart_type_reasons": ["difficulty_logo"],
                "custom_chart_confirmed": True,
            },
        }
        _write_jsonl(trace_file, [
            _make_trace_envelope(
                b1, counts=dict(COUNTS, perfect=0), chart_top=custom_meta),
            _make_trace_envelope(
                b2,
                chart_final={
                    "chart_type": "custom",
                    "chart_type_reasons": ["bottom_indicator"],
                },
            ),
            _make_trace_envelope(
                b3,
                chart_row={
                    "chart_type": "custom",
                    "chart_type_reasons": ["difficulty_logo"],
                    "custom_chart_confirmed": True,
                },
            ),
            _make_trace_envelope(b4, chart_top=custom_meta),
            _make_trace_envelope(b5, chart_top=custom_meta),
            _make_trace_envelope(b6, chart_top=official_meta),
            _make_trace_envelope(
                b7,
                chart_top=official_meta,
                chart_row={
                    "chart_type": "official",
                    "chart_type_reasons": ["difficulty_pill_no_logo"],
                    "custom_chart_confirmed": False,
                },
            ),
            _make_trace_envelope(b8, chart_top=official_meta),
            _make_trace_envelope(b9, chart_top=official_meta),
            _make_trace_envelope(
                b10,
                chart_top={
                    "chart_type": "custom",
                    "chart_type_reasons": ["total_notes_mismatch"],
                    "custom_chart_confirmed": False,
                },
                chart_row={
                    "custom_chart_suspected": True,
                    "chart_type": "unknown",
                    "chart_type_reasons": ["total_notes_mismatch"],
                    "custom_chart_confirmed": False,
                },
            ),
            _make_trace_envelope(
                b11,
                chart_top={
                    "chart_type": {
                        "chart_type": "unknown",
                        "chart_type_reasons": [],
                        "custom_chart_confirmed": False,
                    },
                },
            ),
        ])

        summary = dataset_export.import_traces(
            trace_file, data_dir, enable_boxes=False)

        self.assertFalse(summary["boxes_enabled"])
        self.assertEqual(summary["boxes"]["written"], 0)
        self.assertEqual(summary["chart_type"]["updated"], 4)
        self.assertEqual(summary["chart_type"]["updated_official"], 1)
        self.assertEqual(summary["chart_type"]["updated_custom"], 3)
        self.assertEqual(
            summary["chart_type"]["upgraded_official_to_custom"], 1)
        self.assertEqual(summary["chart_type"]["skipped"]["already_manual"], 2)
        self.assertEqual(
            summary["chart_type"]["skipped"]["already_auto_official"], 1)
        self.assertEqual(summary["chart_type"]["skipped"]["already_custom"], 2)
        self.assertEqual(summary["chart_type"]["skipped"]["unknown"], 2)

        # 1: custom + auto が入り、他のフィールドは一切変わらない
        after1 = json.loads(
            (images / "01_custom_dict.png.json").read_text("utf-8"))
        self.assertEqual(after1["chart_type"], "custom")
        self.assertEqual(after1["chart_type_source"], "auto")
        after1_without_ct = {
            k: v for k, v in after1.items()
            if k not in ("chart_type", "chart_type_source")}
        self.assertEqual(after1_without_ct, orig_label1)

        # 2: unknown -> custom + auto
        after2 = json.loads(
            (images / "02_custom_bottom.png.json").read_text("utf-8"))
        self.assertEqual(after2["chart_type"], "custom")
        self.assertEqual(after2["chart_type_source"], "auto")

        # 3 & 4: 人間設定 official は上書きされない
        self.assertEqual(
            json.loads(
                (images / "03_legacy_official.png.json").read_text("utf-8")),
            orig_label3)
        self.assertEqual(
            json.loads(
                (images / "04_manual_official.png.json").read_text("utf-8")),
            orig_label4)

        # 5: 自動 official -> custom 確定で更新される
        after5 = json.loads(
            (images / "05_auto_official_to_custom.png.json").read_text("utf-8"))
        self.assertEqual(after5["chart_type"], "custom")
        self.assertEqual(after5["chart_type_source"], "auto")

        # 6: 自動 official 同士は不変
        self.assertEqual(
            json.loads(
                (images / "06_auto_official_same.png.json").read_text("utf-8")),
            orig_label6)

        # 7: official 自動入力 + 他フィールド保持
        after7 = json.loads(
            (images / "07_official_new.png.json").read_text("utf-8"))
        self.assertEqual(after7["chart_type"], "official")
        self.assertEqual(after7["chart_type_source"], "auto")
        self.assertEqual(after7["extra_keep"], 123)

        # 8 & 9: custom（auto/manual問わず）は official で上書きされない
        self.assertEqual(
            json.loads(
                (images / "08_auto_custom_vs_official.png.json").read_text(
                    "utf-8")),
            orig_label8)
        self.assertEqual(
            json.loads(
                (images / "09_manual_custom_vs_official.png.json").read_text(
                    "utf-8")),
            orig_label9)

        # 10 & 11: total_notes_mismatch 疑いのみ / unknown は入力しない
        self.assertEqual(
            json.loads(
                (images / "10_suspected_only.png.json").read_text("utf-8")),
            orig_label10)
        self.assertEqual(
            json.loads((images / "11_unknown.png.json").read_text("utf-8")),
            orig_label11)

        text = dataset_export.render_import_traces_summary(summary)
        self.assertIn("譜面種別: 自動入力=4 (official=1, custom=3", text)
        self.assertIn("うち自動official→custom更新=1", text)
        self.assertIn("判定unknown=2", text)
        self.assertIn("人間設定済み=2", text)
        self.assertIn("既にcustom=2", text)
        self.assertIn("既に自動official=1", text)

    def test_failure_reasons_recorded_and_rendered(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        b1 = make_png_bytes(160, 90, seed=55)
        (images / "fail.png").write_bytes(b1)
        write_json(images / "fail.png.json", make_label())
        trace_file = root / "fail.jsonl"
        _write_jsonl(trace_file, [
            _make_trace_envelope(
                b1, chart_top={"chart_type": "official"}),
        ])
        # 先にインデックスキャッシュだけ作ってから書き込み失敗を模擬する
        dataset_export.build_image_sha256_index(data_dir)
        with mock.patch.object(
                dataset_export, "_atomic_write_bytes",
                side_effect=OSError("disk full")):
            summary = dataset_export.import_traces(trace_file, data_dir)

        self.assertEqual(summary["boxes"]["failed"], 1)
        self.assertEqual(
            summary["boxes"]["failure_reasons"], {"write_error": 1})
        self.assertEqual(summary["chart_type"]["failed"], 1)
        self.assertEqual(
            summary["chart_type"]["failure_reasons"], {"write_error": 1})
        text = dataset_export.render_import_traces_summary(summary)
        self.assertIn("失敗理由: write_error=1", text)
        self.assertNotIn("fail.png", text)

    def test_inventory_and_manifest_distinguish_draft_origin(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        # exact draft のみ（未確定）
        b1 = make_png_bytes(160, 90, seed=61)
        (images / "01_exact.png").write_bytes(b1)
        write_json(images / "01_exact.png.json", make_label())
        write_json(
            images / "01_exact.png.boxes-draft.json",
            dataset_export.build_draft_payload(
                "01_exact.png",
                [{"class": "PERFECT", "x0": 0.1, "y0": 0.2,
                  "x1": 0.3, "y1": 0.25}],
                draft_origin="exact"))

        # mismatch draft のみ（未確定: has_boxes は False で教師正解扱いされない）
        b2 = make_png_bytes(160, 90, seed=62)
        (images / "02_mismatch.png").write_bytes(b2)
        write_json(images / "02_mismatch.png.json", make_label())
        write_json(
            images / "02_mismatch.png.boxes-draft.json",
            dataset_export.build_draft_payload(
                "02_mismatch.png",
                [{"class": "MISS", "x0": 0.1, "y0": 0.6,
                  "x1": 0.3, "y1": 0.65}],
                draft_origin="mismatch"))

        # legacy draft（draft_origin なし）
        b3 = make_png_bytes(160, 90, seed=63)
        (images / "03_legacy.png").write_bytes(b3)
        write_json(images / "03_legacy.png.json", make_label())
        write_json(
            images / "03_legacy.png.boxes-draft.json",
            make_box_sidecar("03_legacy.png", source="auto"))

        records = dataset_export.load_annotated_records(data_dir)
        inv = dataset_export.build_inventory(records)
        self.assertEqual(inv["boxes"]["has_boxes"], 0)
        self.assertEqual(inv["boxes"]["has_draft_boxes"], 3)
        self.assertEqual(
            inv["boxes"]["draft_by_origin"],
            {"exact": 1, "mismatch": 1, "unknown": 1})
        inv_text = dataset_export.render_inventory_text(inv)
        self.assertIn("完全一致=1 / 要確認(不一致)=1 / 由来不明=1", inv_text)

        manifest = dataset_export.build_export_manifest(records)
        self.assertEqual(manifest["boxes_counts"]["has_boxes"], 0)
        self.assertEqual(
            manifest["boxes_counts"]["draft_by_origin"],
            {"exact": 1, "mismatch": 1, "unknown": 1})
        by_rel = {r["relative_path"]: r for r in manifest["records"]}
        self.assertFalse(by_rel["images/02_mismatch.png"]["has_boxes"])
        self.assertTrue(by_rel["images/02_mismatch.png"]["has_draft_boxes"])
        self.assertEqual(
            by_rel["images/02_mismatch.png"]["draft_boxes_origin"], "mismatch")
        self.assertEqual(
            by_rel["images/01_exact.png"]["draft_boxes_origin"], "exact")
        self.assertEqual(
            by_rel["images/03_legacy.png"]["draft_boxes_origin"], "unknown")

    def test_idempotency_and_sha256_index_cache(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        b1 = make_png_bytes(160, 90, seed=21)
        b2 = make_png_bytes(160, 90, seed=22)
        (images / "a.png").write_bytes(b1)
        (images / "b.png").write_bytes(b2)
        write_json(images / "a.png.json", make_label())
        write_json(images / "b.png.json", make_label())

        trace_file = root / "traces.jsonl"
        _write_jsonl(trace_file, [
            _make_trace_envelope(
                b1, chart_top={"custom_chart_confirmed": True}),
            _make_trace_envelope(
                b2, counts=dict(COUNTS, perfect=99),
                chart_top={"chart_type": "official"}),
        ])

        # 1回目: 全件ハッシュ・キャッシュ生成・下書き2件(exact1+mismatch1)・譜面2件(custom1+official1)
        s1 = dataset_export.import_traces(trace_file, data_dir)
        self.assertEqual(s1["index"]["total_images"], 2)
        self.assertEqual(s1["index"]["hashed"], 2)
        self.assertEqual(s1["index"]["cache_hits"], 0)
        self.assertTrue(s1["index"]["cache_updated"])
        self.assertEqual(s1["boxes"]["written"], 2)
        self.assertEqual(s1["boxes"]["written_exact"], 1)
        self.assertEqual(s1["boxes"]["written_mismatch"], 1)
        self.assertEqual(s1["chart_type"]["updated"], 2)
        self.assertEqual(s1["chart_type"]["updated_custom"], 1)
        self.assertEqual(s1["chart_type"]["updated_official"], 1)

        cache_file = data_dir / dataset_export.IMAGE_SHA256_INDEX_FILENAME
        self.assertTrue(cache_file.is_file())
        snap_draft_a = (images / "a.png.boxes-draft.json").read_bytes()
        snap_draft_b = (images / "b.png.boxes-draft.json").read_bytes()
        snap_label_a = (images / "a.png.json").read_bytes()
        snap_label_b = (images / "b.png.json").read_bytes()

        # 2回目: _sha256_file が一切呼ばれず、書き込みも0件（完全冪等）
        with mock.patch.object(
                dataset_export, "_sha256_file",
                side_effect=AssertionError("should not rehash")):
            s2 = dataset_export.import_traces(trace_file, data_dir)
        self.assertEqual(s2["index"]["cache_hits"], 2)
        self.assertEqual(s2["index"]["hashed"], 0)
        self.assertFalse(s2["index"]["cache_updated"])
        self.assertEqual(s2["boxes"]["written"], 0)
        self.assertEqual(s2["boxes"]["skipped"]["has_draft"], 2)
        self.assertEqual(s2["chart_type"]["updated"], 0)
        self.assertEqual(s2["chart_type"]["skipped"]["already_custom"], 1)
        self.assertEqual(
            s2["chart_type"]["skipped"]["already_auto_official"], 1)
        self.assertEqual(
            (images / "a.png.boxes-draft.json").read_bytes(), snap_draft_a)
        self.assertEqual(
            (images / "b.png.boxes-draft.json").read_bytes(), snap_draft_b)
        self.assertEqual((images / "a.png.json").read_bytes(), snap_label_a)
        self.assertEqual((images / "b.png.json").read_bytes(), snap_label_b)

        # 新規画像1件追加: 追加分1件だけハッシュされ、既存2件はキャッシュヒット
        b3 = make_png_bytes(160, 90, seed=23)
        (images / "c.png").write_bytes(b3)
        write_json(images / "c.png.json", make_label())
        trace_file2 = root / "traces2.jsonl"
        _write_jsonl(trace_file2, [_make_trace_envelope(b3)])

        hashed_paths = []
        orig_sha = dataset_export._sha256_file

        def spy_sha(p):
            hashed_paths.append(Path(p).name)
            return orig_sha(p)

        with mock.patch.object(
                dataset_export, "_sha256_file", side_effect=spy_sha):
            s3 = dataset_export.import_traces(
                [trace_file, trace_file2], data_dir)
        self.assertEqual(hashed_paths, ["c.png"])
        self.assertEqual(s3["index"]["cache_hits"], 2)
        self.assertEqual(s3["index"]["hashed"], 1)
        self.assertTrue(s3["index"]["cache_updated"])
        self.assertEqual(s3["boxes"]["written"], 1)

    def test_cli_dry_run_and_disable_options(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        b1 = make_png_bytes(160, 90, seed=31)
        (images / "x.png").write_bytes(b1)
        write_json(images / "x.png.json", make_label())
        trace_file = root / "traces.jsonl"
        _write_jsonl(trace_file, [
            _make_trace_envelope(
                b1, chart_top={"custom_chart_confirmed": True}),
        ])

        # --dry-run は何も書き込まない（キャッシュも含む）
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dataset_export.main([
                "import-traces", str(trace_file),
                "--data-dir", str(data_dir),
                "--dry-run",
            ])
        self.assertEqual(rc, 0)
        self.assertFalse((images / "x.png.boxes-draft.json").exists())
        self.assertFalse(
            (data_dir / dataset_export.IMAGE_SHA256_INDEX_FILENAME).exists())
        self.assertNotIn(
            "chart_type",
            json.loads((images / "x.png.json").read_text("utf-8")))
        self.assertIn("生成予定=1 (完全一致由来=1, 不一致由来=0", buf.getvalue())
        self.assertIn(
            "譜面種別: 自動入力予定=1 (official=0, custom=1", buf.getvalue())

        # --no-chart-type で下書きだけ書く
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = dataset_export.main([
                "import-traces", str(trace_file),
                "--data-dir", str(data_dir),
                "--no-chart-type",
                "--json",
            ])
        self.assertEqual(rc2, 0)
        out2 = json.loads(buf2.getvalue())
        self.assertEqual(out2["boxes"]["written"], 1)
        self.assertEqual(out2["boxes"]["written_exact"], 1)
        self.assertFalse(out2["chart_type_enabled"])
        self.assertTrue((images / "x.png.boxes-draft.json").is_file())
        self.assertNotIn(
            "chart_type",
            json.loads((images / "x.png.json").read_text("utf-8")))

    def test_scale_1000_synthetic_records(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        total = 1000
        # 最小PNGヘッダ＋末尾に固有コメント相当バイトを足して1000件を高速合成
        base_png = make_png_bytes(16, 9, seed=1)
        envelopes = []
        expected_exact = 0
        expected_mismatch = 0
        expected_custom = 0
        expected_official = 0
        for i in range(total):
            name = f"img_{i:04d}.png"
            data = base_png + f"#{i:04d}".encode("ascii")
            (images / name).write_bytes(data)
            label_extra = {}
            if i % 10 == 1:
                label_extra["chart_type"] = "official"
            write_json(
                images / (name + ".json"),
                make_label(title=f"Song-{i % 20}", quality_extra=label_extra))
            if i % 5 == 0:
                write_json(
                    images / (name + ".boxes.json"),
                    make_box_sidecar(name, source="manual"))

            mismatch = (i % 5 == 2)
            is_custom = (i % 10 in (0, 1))
            is_official = (i % 10 in (2, 3))
            if i % 5 != 0:
                if mismatch:
                    expected_mismatch += 1
                else:
                    expected_exact += 1
            if is_custom and (i % 10 != 1):
                expected_custom += 1
            elif is_official:
                expected_official += 1

            chart_top = None
            if is_custom:
                chart_top = {"custom_chart_confirmed": True}
            elif is_official:
                chart_top = {"chart_type": "official"}

            envelopes.append(_make_trace_envelope(
                data,
                title=f"Song-{i % 20}",
                counts=(dict(COUNTS, perfect=99) if mismatch else COUNTS),
                chart_top=chart_top,
            ))

        trace_file = root / "traces-1000.jsonl"
        _write_jsonl(trace_file, envelopes)

        s1 = dataset_export.import_traces(trace_file, data_dir)
        self.assertEqual(s1["total_records"], total)
        self.assertEqual(s1["processed"], total)
        self.assertEqual(s1["index"]["total_images"], total)
        self.assertEqual(s1["index"]["hashed"], total)
        self.assertEqual(
            s1["boxes"]["written"], expected_exact + expected_mismatch)
        self.assertEqual(s1["boxes"]["written_exact"], expected_exact)
        self.assertEqual(s1["boxes"]["written_mismatch"], expected_mismatch)
        self.assertEqual(
            s1["chart_type"]["updated"], expected_custom + expected_official)
        self.assertEqual(s1["chart_type"]["updated_custom"], expected_custom)
        self.assertEqual(
            s1["chart_type"]["updated_official"], expected_official)

        # 2回目はキャッシュヒット1000件・再ハッシュ0件・冪等
        with mock.patch.object(
                dataset_export, "_sha256_file",
                side_effect=AssertionError("should not rehash")):
            s2 = dataset_export.import_traces(trace_file, data_dir)
        self.assertEqual(s2["index"]["cache_hits"], total)
        self.assertEqual(s2["index"]["hashed"], 0)
        self.assertEqual(s2["boxes"]["written"], 0)
        self.assertEqual(s2["chart_type"]["updated"], 0)


class ExportColabDatasetTest(unittest.TestCase):
    def _build_export_fixture(self, root):
        """export テスト用の合成データ（座標あり/なし、下書きのみ、manual/auto-confirmed、
        画面種別混在、譜面種別混在、近重複、完全重複、discarded、不正boxes）を作る。
        """
        data_dir = Path(root) / "labeling"
        images = data_dir / "images"
        discarded = data_dir / "discarded"
        images.mkdir(parents=True)
        discarded.mkdir(parents=True)

        # 1. single / official / manual / wide 2532x1170 (メッセージID入りファイル名)
        b_single = make_png_bytes(2532, 1170, seed=101)
        name_single = f"2026-06-01-{SECRET_MESSAGE_ID}-single.png"
        (images / name_single).write_bytes(b_single)
        write_json(
            images / (name_single + ".json"),
            make_label(
                source="manual",
                quality_extra={"chart_type": "official", "verified": True},
            ))
        write_json(images / (name_single + ".ocr.json"), make_prediction())
        write_json(images / (name_single + ".boxes.json"), {
            "image": name_single,
            "coordinate_space": boxes.COORDINATE_SPACE,
            "boxes": [
                {"class": "PERFECT", "x0": 0.35, "y0": 0.42,
                 "x1": 0.45, "y1": 0.48, "source": "manual"},
                {"class": "MISS", "x0": 0.35, "y0": 0.62,
                 "x1": 0.45, "y1": 0.68, "source": "manual"},
            ],
            "source": "manual",
            "updated_by": {"id": SECRET_USER_ID, "username": SECRET_USERNAME},
        })

        # 2. #1 の近重複（別バイトだが知覚ハッシュ距離 2bit、auto-confirmed）
        b_near = make_png_bytes(2532, 1170, seed=102)
        name_near = "02_near_dup_single.png"
        (images / name_near).write_bytes(b_near)
        write_json(
            images / (name_near + ".json"),
            make_label(
                source="manual",
                quality_extra={"chart_type": "official"},
            ))
        write_json(images / (name_near + ".ocr.json"), make_prediction())
        write_json(images / (name_near + ".boxes.json"), {
            "image": name_near,
            "coordinate_space": boxes.COORDINATE_SPACE,
            "boxes": [
                {"class": "PERFECT", "x0": 0.35, "y0": 0.42,
                 "x1": 0.45, "y1": 0.48, "source": "auto"},
            ],
            "source": "auto-confirmed",
            "updated_by": {"id": SECRET_USER_ID, "username": SECRET_USERNAME},
        })

        # 3. #1 の完全重複（同一バイト + .boxes.json -> duplicate_sha256 で除外）
        name_exact_dup = "03_exact_dup.png"
        (images / name_exact_dup).write_bytes(b_single)
        write_json(images / (name_exact_dup + ".json"), make_label())
        write_json(
            images / (name_exact_dup + ".boxes.json"),
            make_box_sidecar(name_exact_dup, source="manual"))

        # 4. multi (2 players) / custom / auto-confirmed / 1800x1080
        b_multi = make_png_bytes(1800, 1080, seed=104)
        name_multi = "04_multi_custom.png"
        (images / name_multi).write_bytes(b_multi)
        write_json(
            images / (name_multi + ".json"),
            make_label(
                source="community",
                quality_extra={"chart_type": "custom"},
                players=[
                    dict(COUNTS, difficulty="MASTER", name=SECRET_PLAYER_NAME),
                    dict(COUNTS, perfect=90, miss=3, difficulty="EXPERT"),
                ],
            ))
        write_json(images / (name_multi + ".boxes.json"), {
            "image": name_multi,
            "coordinate_space": boxes.COORDINATE_SPACE,
            "boxes": [
                {"class": "PERFECT", "x0": 0.20, "y0": 0.45,
                 "x1": 0.30, "y1": 0.50, "source": "auto"},
                {"class": "MISS", "x0": 0.20, "y0": 0.65,
                 "x1": 0.30, "y1": 0.70, "source": "auto"},
            ],
            "source": "auto-confirmed",
        })

        # 5. versus / unknown chart_type / manual / portrait 1170x2532
        b_versus = make_png_bytes(1170, 2532, seed=105)
        name_versus = "05_versus_portrait.png"
        (images / name_versus).write_bytes(b_versus)
        write_json(
            images / (name_versus + ".json"),
            make_label(
                source="manual",
                quality_extra={"screen_type": "versus"},
            ))
        write_json(images / (name_versus + ".boxes.json"), {
            "image": name_versus,
            "coordinate_space": boxes.COORDINATE_SPACE,
            "boxes": [
                {"class": "PERFECT", "x0": 0.30, "y0": 0.46,
                 "x1": 0.45, "y1": 0.50, "source": "manual"},
                {"class": "MISS", "x0": 0.30, "y0": 0.54,
                 "x1": 0.45, "y1": 0.58, "source": "manual"},
            ],
            "source": "manual",
        })

        # 6. 未ラベルだが人間がラベル無し確認で保存した空 .boxes.json -> 書き出し対象
        b_empty_boxes = make_png_bytes(160, 90, seed=106)
        name_empty = "06_unlabeled_empty_boxes.png"
        (images / name_empty).write_bytes(b_empty_boxes)
        write_json(images / (name_empty + ".boxes.json"), {
            "image": name_empty,
            "coordinate_space": boxes.COORDINATE_SPACE,
            "boxes": [],
            "source": "manual",
        })

        # 7. 下書きのみ (.boxes-draft.json あり / .boxes.json なし) -> draft_only で除外
        b_draft_only = make_png_bytes(160, 90, seed=107)
        name_draft_only = "07_draft_only.png"
        (images / name_draft_only).write_bytes(b_draft_only)
        write_json(images / (name_draft_only + ".json"), make_label())
        write_json(
            images / (name_draft_only + ".boxes-draft.json"),
            dataset_export.build_draft_payload(
                name_draft_only,
                [{"class": "PERFECT", "x0": 0.2, "y0": 0.3,
                  "x1": 0.3, "y1": 0.35}],
                draft_origin="exact"))

        # 8. 座標なし (.boxes.json も下書きもなし) -> no_boxes で除外
        b_no_boxes = make_png_bytes(160, 90, seed=108)
        name_no_boxes = "08_no_boxes.png"
        (images / name_no_boxes).write_bytes(b_no_boxes)
        write_json(images / (name_no_boxes + ".json"), make_label())

        # 9. discarded/ 内の画像（.boxes.json があっても discarded で除外）
        b_disc = make_png_bytes(160, 90, seed=109)
        name_disc = "09_discarded.png"
        (discarded / name_disc).write_bytes(b_disc)
        write_json(discarded / (name_disc + ".json"), make_label())
        write_json(
            discarded / (name_disc + ".boxes.json"),
            make_box_sidecar(name_disc, source="manual"))

        # 10. 壊れた .boxes.json -> invalid_boxes で除外
        b_bad = make_png_bytes(160, 90, seed=110)
        name_bad = "10_invalid_boxes.png"
        (images / name_bad).write_bytes(b_bad)
        write_json(images / (name_bad + ".json"), make_label())
        (images / (name_bad + ".boxes.json")).write_text(
            "{broken json", encoding="utf-8")

        sha_single = hashlib.sha256(b_single).hexdigest()
        sha_near = hashlib.sha256(b_near).hexdigest()
        sha_multi = hashlib.sha256(b_multi).hexdigest()
        sha_versus = hashlib.sha256(b_versus).hexdigest()
        sha_empty = hashlib.sha256(b_empty_boxes).hexdigest()

        # PIL が未導入の環境でも近重複クラスタリングを決定的にテストできるよう
        # 各画像の寸法・知覚ハッシュを返すヘルパーを用意する
        # #1 と #2 はハミング距離 2bit（<=6）で同一近重複グループ、他は遠く離す
        phash_map = {
            sha_single: (2532, 1170, f"{0x0:0128x}"),
            sha_near: (2532, 1170, f"{0x3:0128x}"),
            sha_multi: (1800, 1080, f"{((1 << 100) - 1):0128x}"),
            sha_versus: (1170, 2532, f"{((1 << 200) - 1):0128x}"),
            sha_empty: (160, 90, f"{((1 << 300) - 1):0128x}"),
        }

        def fake_image_info(data, suffix):
            sha = hashlib.sha256(data).hexdigest()
            w, h, ph = phash_map.get(sha, (160, 90, None))
            if ph is None:
                # その他は互いに十分遠い決定的なハッシュを割り当てる
                ph = (sha * 2)
            return {
                "width": w,
                "height": h,
                "aspect_ratio": round(w / h, 6),
                "format": suffix.lstrip(".").lower().replace("jpeg", "jpg"),
                "perceptual_hash": ph,
                "image_readable": True,
            }

        return data_dir, fake_image_info, {
            "single": (sha_single, b_single),
            "near": (sha_near, b_near),
            "multi": (sha_multi, b_multi),
            "versus": (sha_versus, b_versus),
            "empty": (sha_empty, b_empty_boxes),
        }

    def test_export_counts_splits_near_dup_privacy_roundtrip_and_files(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir, fake_info, expected = self._build_export_fixture(root)
        out_base = root / "exports"

        with mock.patch.object(
                dataset_export.tuning_dataset, "_image_info",
                side_effect=fake_info):
            # 既存 manifest の決定的 split を先に取得して突き合わせ基準にする
            ref_records = dataset_export.load_annotated_records(data_dir)
            ref_manifest = dataset_export.build_export_manifest(ref_records)
            ref_split_by_sha = {
                r["sha256"]: r["split"] for r in ref_manifest["records"]
            }

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "colab-v20270102",
                    "--generated-at", "2027-01-02T16:30:00+09:00",
                ])

        self.assertEqual(rc, 0)
        stdout_text = buf.getvalue()
        target = out_base / "colab-v20270102"
        self.assertTrue(target.is_dir())
        self.assertTrue((target / "images").is_dir())
        self.assertTrue((target / "annotations.jsonl").is_file())
        self.assertTrue((target / "manifest.json").is_file())
        self.assertTrue((target / "README.md").is_file())

        # manifest.json の構成と件数・比率・注記を検証
        manifest = json.loads(
            (target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["dataset_version"], "colab-v20270102")
        self.assertEqual(
            manifest["split_version"],
            dataset_export.tuning_dataset.DATASET_VERSION)
        self.assertEqual(manifest["generated_at"], "2027-01-02T16:30:00+09:00")
        self.assertEqual(
            manifest["split_mapping"],
            {"dev": "train", "validation": "val", "test": "holdout"})
        self.assertEqual(manifest["holdout_policy"]["holdout_split"], "test")
        self.assertIn("holdout", manifest["split_notes"]["policy"])
        self.assertEqual(
            manifest["coordinate_space"]["name"], boxes.COORDINATE_SPACE)
        self.assertEqual(
            manifest["coordinate_space"]["preprocessing"]["normalized_size"],
            [1800, 1080])

        counts = manifest["counts"]
        self.assertEqual(counts["scanned_total"], 10)
        self.assertEqual(counts["exported_total"], 5)
        self.assertEqual(counts["excluded_total"], 5)
        # single と near が同一近重複グループなので書き出しグループ数は 4
        self.assertEqual(counts["exported_groups"], 4)
        self.assertEqual(counts["exported_empty_boxes_images"], 1)
        self.assertEqual(
            counts["exported_classes"], {"PERFECT": 4, "MISS": 3})
        self.assertEqual(counts["exported_boxes_total"], 7)
        self.assertEqual(counts["excluded_by_reason"], {
            "discarded": 1,
            "draft_only": 1,
            "duplicate_sha256": 1,
            "invalid_boxes": 1,
            "no_boxes": 1,
        })
        self.assertEqual(counts["by_screen_type"], {
            "single": 2, "multi": 1, "versus": 1, "unknown": 1,
        })
        self.assertEqual(counts["by_chart_type"], {
            "official": 2, "custom": 1, "unknown": 2,
        })
        self.assertEqual(counts["by_boxes_source"], {
            "manual": 3, "auto-confirmed": 2,
        })
        self.assertEqual(
            sum(v["count"] for v in counts["by_split"].values()), 5)
        self.assertAlmostEqual(
            sum(v["ratio"] for v in counts["by_split"].values()), 1.0,
            places=5)

        # annotations.jsonl のハッシュ照合と各行の内容確認
        ann_bytes = (target / "annotations.jsonl").read_bytes()
        self.assertEqual(
            manifest["files"]["annotations_sha256"],
            hashlib.sha256(ann_bytes).hexdigest())
        rows = [
            json.loads(line)
            for line in ann_bytes.decode("utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 5)
        by_sha = {r["sha256"]: r for r in rows}

        # 既存 manifest の決定的 split と完全一致すること
        for sha, row in by_sha.items():
            self.assertEqual(row["split"], ref_split_by_sha[sha])
            self.assertEqual(
                row["split_role"], dataset_export.SPLIT_ROLES[row["split"]])
            self.assertEqual(row["coordinate_space"], boxes.COORDINATE_SPACE)
            img_path = target / row["image"]
            self.assertTrue(img_path.is_file())
            # シンボリックリンクは使わず原画像をそのままコピーしていること
            self.assertFalse(img_path.is_symlink())
            self.assertEqual(
                hashlib.sha256(img_path.read_bytes()).hexdigest(), sha)

        # 原画像バイトが一切改変されずコピーされていること
        for key, (sha, raw_bytes) in expected.items():
            self.assertIn(sha, by_sha, key)
            copied = (target / by_sha[sha]["image"]).read_bytes()
            self.assertEqual(copied, raw_bytes, key)

        # 近重複 (#1 single と #2 near) が同一 group_id かつ同一 split であること
        sha_single = expected["single"][0]
        sha_near = expected["near"][0]
        self.assertEqual(
            by_sha[sha_single]["group_id"], by_sha[sha_near]["group_id"])
        self.assertEqual(
            by_sha[sha_single]["split"], by_sha[sha_near]["split"])

        # multi の難易度・判定数と譜面種別・座標由来を確認
        row_multi = by_sha[expected["multi"][0]]
        self.assertEqual(row_multi["screen_type"], "multi")
        self.assertEqual(row_multi["chart_type"], "custom")
        self.assertEqual(row_multi["boxes_source"], "auto-confirmed")
        self.assertEqual(len(row_multi["players"]), 2)
        self.assertEqual(
            [p["difficulty"] for p in row_multi["players"]],
            ["MASTER", "EXPERT"])
        self.assertEqual(row_multi["players"][1]["perfect"], 90)
        self.assertEqual(row_multi["players"][1]["miss"], 3)
        # プレイヤー名等の余分キーが落ちてホワイトリスト項目だけ残ること
        self.assertEqual(
            set(row_multi["players"][0].keys()),
            {"difficulty", "perfect", "great", "good", "bad", "miss"})

        # 座標変換往復（書き出した原画像基準 -> 5:3 1800x1080 -> 原画像基準）
        for key in ("single", "multi", "versus"):
            row = by_sha[expected[key][0]]
            for bx in row["boxes"]:
                c1800 = dataset_export.to_center_crop_1800x1080_box(
                    bx, row["width"], row["height"])
                self.assertIsNotNone(c1800, (key, bx))
                back = dataset_export.from_center_crop_1800x1080_box(
                    c1800, row["width"], row["height"])
                for k in ("x0", "y0", "x1", "y1"):
                    self.assertAlmostEqual(back[k], bx[k], places=5)

        # プライバシー: 個人情報・曲名・ユーザーID・メッセージID・原ファイル名が一切出ない
        ann_text = ann_bytes.decode("utf-8")
        manifest_text = (target / "manifest.json").read_text(encoding="utf-8")
        readme_text = (target / "README.md").read_text(encoding="utf-8")
        for secret in (
                SECRET_SONG, SECRET_USER_ID, SECRET_MESSAGE_ID,
                SECRET_USERNAME, SECRET_PLAYER_NAME,
                "04_multi_custom.png", "05_versus_portrait.png"):
            self.assertNotIn(secret, ann_text)
            self.assertNotIn(secret, manifest_text)
            self.assertNotIn(secret, readme_text)
            self.assertNotIn(secret, stdout_text)

        # 標準出力サマリと README の要点チェック
        self.assertIn("split別件数・比率", stdout_text)
        self.assertIn("画面種別別", stdout_text)
        self.assertIn("座標由来別", stdout_text)
        self.assertIn("draft_only: 1", stdout_text)
        self.assertIn("Google Drive", readme_text)
        self.assertIn("1800×1080", readme_text)
        self.assertIn("holdout", readme_text)

    def test_export_dry_run_and_overwrite_refusal(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data_dir, fake_info, _expected = self._build_export_fixture(root)
        out_base = root / "exports"

        with mock.patch.object(
                dataset_export.tuning_dataset, "_image_info",
                side_effect=fake_info):
            # 1. --dry-run はディレクトリもファイルも一切作らず集計だけ返す
            buf_dry = io.StringIO()
            with contextlib.redirect_stdout(buf_dry):
                rc_dry = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "v1",
                    "--dry-run",
                ])
            self.assertEqual(rc_dry, 0)
            self.assertFalse(out_base.exists())
            self.assertIn("書き出し対象: 5", buf_dry.getvalue())
            self.assertIn("dry-run", buf_dry.getvalue())

            # --dry-run --json も動く
            buf_dry_json = io.StringIO()
            with contextlib.redirect_stdout(buf_dry_json):
                rc_dry_j = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "v1",
                    "--dry-run",
                    "--json",
                ])
            self.assertEqual(rc_dry_j, 0)
            dry_payload = json.loads(buf_dry_json.getvalue())
            self.assertTrue(dry_payload["dry_run"])
            self.assertEqual(dry_payload["counts"]["exported_total"], 5)
            self.assertFalse(out_base.exists())

            # 2. 本実行で v1 を書き出す
            with contextlib.redirect_stdout(io.StringIO()):
                rc_ok = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "v1",
                    "--generated-at", "2027-01-02T16:30:00+09:00",
                ])
            self.assertEqual(rc_ok, 0)
            snap_manifest = (out_base / "v1" / "manifest.json").read_bytes()

            # 3. 同じ版数 v1 への再実行は上書き拒否エラー（既存ファイルを壊さない）
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_dup = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "v1",
                ])
            self.assertEqual(rc_dup, 2)
            self.assertIn("上書きしません", err_buf.getvalue())
            self.assertEqual(
                (out_base / "v1" / "manifest.json").read_bytes(),
                snap_manifest)

            # 4. 不正な dataset-version はエラー
            err_bad = io.StringIO()
            with contextlib.redirect_stderr(err_bad):
                rc_bad = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "../escape",
                ])
            self.assertEqual(rc_bad, 2)

            # 5. 版数を v2 に上げれば書き出せ、split は v1 と一致する
            with contextlib.redirect_stdout(io.StringIO()):
                rc_v2 = dataset_export.main([
                    "export",
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_base),
                    "--dataset-version", "v2",
                    "--generated-at", "2027-01-02T16:35:00+09:00",
                ])
            self.assertEqual(rc_v2, 0)
            ann_v1 = (out_base / "v1" / "annotations.jsonl").read_bytes()
            ann_v2 = (out_base / "v2" / "annotations.jsonl").read_bytes()
            self.assertEqual(ann_v1, ann_v2)


class ColabNotebookSyntaxTest(unittest.TestCase):
    def test_notebook_json_ast_and_synthetic_loading_cells(self):
        here = Path(__file__).resolve().parent
        if here.name != "labeling-app":
            self.skipTest("labeling-app 単体コンテナ内には colab/ が含まれない")
        repo_root = here.parent
        nb_path = repo_root / "colab" / "train_perfect_miss.ipynb"
        readme_path = repo_root / "colab" / "README.md"
        self.assertTrue(nb_path.is_file())
        self.assertTrue(readme_path.is_file())

        raw_nb_text = nb_path.read_text(encoding="utf-8")
        nb = json.loads(raw_nb_text)
        self.assertEqual(nb.get("nbformat"), 4)
        cells = nb.get("cells") or []
        code_cells = [c for c in cells if c.get("cell_type") == "code"]
        self.assertGreaterEqual(len(code_cells), 8)

        # 中心点ヒートマップ＋全体画像レターボックス化の回帰チェック
        self.assertNotIn("SSDLite", raw_nb_text)
        self.assertNotIn("ssdlite", raw_nb_text)
        self.assertIn("中心点", raw_nb_text)
        self.assertIn("レターボックス", raw_nb_text)

        # 全コードセルが Python 構文として正しいこと
        by_id = {}
        for cell in code_cells:
            src = "".join(cell.get("source") or [])
            ast.parse(src, filename=cell.get("id") or "cell")
            by_id[cell.get("id")] = src

        # 合成小データの生成・読み込み・レターボックス・直撮り拡張・見本生成セルが
        # 実データ・torch 無しでも完走すること（cell-08-dataset 以降は実行しない）
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        preview_dir = Path(tmp.name) / "direct-photo-preview"
        ns = {}
        with contextlib.redirect_stdout(io.StringIO()):
            exec(by_id["cell-01-config"], ns)
            ns["USE_SYNTHETIC_DEMO"] = True
            ns["SYNTHETIC_WORK_DIR"] = Path(tmp.name) / "synth"
            ns["DIRECT_PHOTO_PREVIEW_DIR"] = preview_dir
            exec(by_id["cell-03-synthetic"], ns)
            exec(by_id["cell-04-load"], ns)
            exec(by_id["cell-05-letterbox"], ns)
            exec(by_id["cell-06-augment"], ns)
            exec(by_id["cell-06b-augment-test"], ns)
            exec(by_id["cell-07-preview"], ns)

        try:
            import PIL  # noqa: F401
        except ImportError:
            pass
        else:
            self.assertTrue((preview_dir / "00_source_dummy.png").is_file())
            self.assertTrue((preview_dir / "preview_grid_2x2.png").is_file())
            self.assertTrue((preview_dir / "preview_manifest.json").is_file())

        self.assertTrue(ns["IS_SYNTHETIC_RUN"])
        self.assertGreater(len(ns["train_records"]), 0)
        self.assertGreater(len(ns["val_records"]), 0)
        self.assertGreater(ns["loaded"]["holdout_count"], 0)
        # test(holdout) は train_records にも val_records にも入らない
        self.assertTrue(all(r["split"] == "dev" for r in ns["train_records"]))
        self.assertTrue(
            all(r["split"] == "validation" for r in ns["val_records"]))


if __name__ == "__main__":
    unittest.main()
