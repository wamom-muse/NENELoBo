import json
import tempfile
import unittest
from pathlib import Path

import promote_backfill as pb


def write_image(dir_path, name, data, prediction=None):
    p = Path(dir_path) / name
    p.write_bytes(data)
    if prediction is not None:
        Path(str(p) + ".ocr.json").write_text(
            json.dumps(prediction), encoding="utf-8")
    return p


def pred(title="Calc.", difficulty="MASTER", **extra):
    row = {
        "song_title": title, "song_difficulty": difficulty,
        "perfect": 100, "great": 1, "good": 0, "bad": 0, "miss": 0,
    }
    row.update(extra)
    return {"results": [row]}


class PromoteBackfillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.src1 = root / "backfill" / "images"
        self.src2 = root / "backfill-2" / "images"
        self.dest = root / "labeling" / "images"
        for d in (self.src1, self.src2, self.dest):
            d.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_collects_failure_tiers_newest_first(self):
        write_image(self.src1, "2026-12-01T00-00-00-a.webp", b"a",
                    pred(title=None, difficulty=None))
        write_image(self.src1, "2026-12-03T00-00-00-c.webp", b"c",
                    pred(counts_corrected=True))
        write_image(self.src2, "2026-12-02T00-00-00-b.webp", b"b",
                    pred(difficulty=None))
        write_image(self.src2, "2026-12-04T00-00-00-d.webp", b"d", pred())
        candidates, stats = pb.collect_candidates(
            [self.src1, self.src2], self.dest, {0, 1}, 0)
        self.assertEqual(
            [c["name"] for c in candidates],
            ["2026-12-02T00-00-00-b.webp",
             "2026-12-01T00-00-00-a.webp",
             "2026-12-03T00-00-00-c.webp"])
        self.assertEqual(stats["tier_excluded"], 1)

    def test_skips_no_sidecar_existing_and_duplicates(self):
        write_image(self.src1, "2026-12-01T00-00-00-a.webp", b"same",
                    pred(title=None))
        # 別チャンネルの同一画像（重複）
        write_image(self.src2, "2026-12-02T00-00-00-b.webp", b"same",
                    pred(title=None))
        # OCR未完了（サイドカーなし）
        write_image(self.src1, "2026-12-03T00-00-00-c.webp", b"c")
        # 昇格済み（同名が dest にある）
        write_image(self.src1, "2026-12-04T00-00-00-d.webp", b"d",
                    pred(title=None))
        write_image(self.dest, "2026-12-04T00-00-00-d.webp", b"d")
        # 既存教師データと同一内容（別名）
        write_image(self.src2, "2026-12-05T00-00-00-e.webp", b"existing",
                    pred(title=None))
        write_image(self.dest, "2026-01-01T00-00-00-x.webp", b"existing")

        candidates, stats = pb.collect_candidates(
            [self.src1, self.src2], self.dest, {0, 1}, 0)
        # 重複は新しい方を残す
        self.assertEqual([c["name"] for c in candidates],
                         ["2026-12-02T00-00-00-b.webp"])
        self.assertEqual(stats["duplicate"], 2)
        self.assertEqual(stats["no_sidecar"], 1)
        self.assertEqual(stats["existing_name"], 1)

    def test_promote_dry_run_and_execute_with_limit(self):
        for i in range(3):
            write_image(self.src1, f"2026-12-0{i + 1}T00-00-00-{i}.webp",
                        f"img{i}".encode(), pred(title=None))
        candidates, _ = pb.collect_candidates(
            [self.src1], self.dest, {0, 1}, 0)
        selected = pb.promote(candidates, self.dest, 2, execute=False)
        self.assertEqual(len(selected), 2)
        self.assertEqual(
            [p for p in self.dest.iterdir()
             if not p.name.startswith(".")], [])

        selected = pb.promote(candidates, self.dest, 2, execute=True)
        names = sorted(p.name for p in self.dest.iterdir()
                       if not p.name.startswith("."))
        self.assertEqual(len(names), 4)  # 画像2 + サイドカー2
        for item in selected:
            self.assertTrue((self.dest / item["name"]).is_file())
            self.assertTrue(
                (self.dest / (item["name"] + ".ocr.json")).is_file())
        # 昇格済みは次回候補から外れる
        again, stats = pb.collect_candidates(
            [self.src1], self.dest, {0, 1}, 0)
        self.assertEqual(len(again), 1)
        self.assertEqual(stats["existing_name"], 2)

    def test_include_ok_sample(self):
        write_image(self.src1, "2026-12-01T00-00-00-a.webp", b"a", pred())
        write_image(self.src1, "2026-12-02T00-00-00-b.webp", b"b", pred())
        candidates, _ = pb.collect_candidates(
            [self.src1], self.dest, {0, 1}, include_ok=1)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["tier"], 2)


if __name__ == "__main__":
    unittest.main()


class CleanupTest(unittest.TestCase):
    def test_cleanup_only_promoted_with_sidecar(self):
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory() as tmp:
            root = P(tmp)
            src = root / "backfill" / "images"
            dest = root / "labeling" / "images"
            src.mkdir(parents=True)
            dest.mkdir(parents=True)
            # 昇格済み（dest に画像＋サイドカー）→ 掃除対象
            write_image(src, "2026-12-01T00-00-00-a.webp", b"a", pred())
            write_image(dest, "2026-12-01T00-00-00-a.webp", b"a", pred())
            # dest に画像だけ（サイドカーなし）→ 対象外
            write_image(src, "2026-12-02T00-00-00-b.webp", b"b", pred())
            write_image(dest, "2026-12-02T00-00-00-b.webp", b"b")
            # 未昇格 → 対象外
            write_image(src, "2026-12-03T00-00-00-c.webp", b"c", pred())
            targets = pb.cleanup_candidates([src], dest)
            self.assertEqual([p.name for p in targets],
                             ["2026-12-01T00-00-00-a.webp"])
