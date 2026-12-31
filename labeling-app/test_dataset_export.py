"""dataset_export.py（棚卸し・manifest・座標下書き自動生成）の単体テスト。

実行: cd labeling-app && python3 -m unittest test_dataset_export -v
"""
import contextlib
import io
import json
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


if __name__ == "__main__":
    unittest.main()
