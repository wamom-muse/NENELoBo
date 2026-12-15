"""migrate_embeds.py の単体テスト（Discord API はモック）。

実行: python3 -m unittest test_migrate_embeds -v
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import migrate_embeds


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class MigrateEmbedsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def add_image(self, name, fmt, label=None, with_discord=True):
        prediction = {
            "results": [
                {
                    "perfect": 300, "great": 10, "good": 2, "bad": 1, "miss": 0,
                    "score": 922, "song_title": "曲", "song_difficulty": "MASTER",
                    "song_level": 32,
                }
            ]
        }
        if with_discord:
            prediction["discord"] = {
                "channel_id": "ch1",
                "message_id": f"msg-{name}",
                "original_message_id": f"orig-{name}",
                "format": fmt,
                "original_content": "OCR処理に失敗しました。",
            }
        write_json(self.dir / f"{name}.ocr.json", prediction)
        if label is not None:
            write_json(self.dir / f"{name}.json", label)

    def test_collect_targets(self):
        label = {
            "players": [{"perfect": 40, "great": 1, "good": 1, "bad": 0, "miss": 0}],
            "song_title": "曲", "difficulty": "MASTER", "level": "32",
        }
        self.add_image("a.png", "single")                    # 対象（予測で描く）
        self.add_image("b.png", "single", label=label)       # 対象（ラベルで描く）
        self.add_image("c.png", "single-embed")              # 移行済み
        self.add_image("d.png", "failed")                    # ラベルなし失敗は残す
        self.add_image("e.png", "failed", label=label)       # 対象
        self.add_image("f.png", "single", with_discord=False)  # IDなしは対象外

        targets, skipped = migrate_embeds.collect_targets(self.dir)
        self.assertEqual(
            [p.name for p, _, _ in targets],
            ["a.png.ocr.json", "b.png.ocr.json", "e.png.ocr.json"],
        )
        self.assertEqual(skipped["already_embed"], 1)
        self.assertEqual(skipped["failed_without_label"], 1)
        self.assertEqual(skipped["no_discord_info"], 1)

        targets_force, _ = migrate_embeds.collect_targets(self.dir, force=True)
        self.assertEqual(len(targets_force), 4)

    def test_dry_run_does_not_edit(self):
        self.add_image("a.png", "single")
        with mock.patch.object(migrate_embeds, "sync_message") as sync:
            rc = migrate_embeds.main(["--dir", str(self.dir)])
        self.assertEqual(rc, 0)
        sync.assert_not_called()

    def test_execute_marks_migrated(self):
        self.add_image("a.png", "single")
        self.add_image("b.png", "single")
        with mock.patch.object(
            migrate_embeds, "sync_message", side_effect=["ok", "failed: HTTP 404"]
        ):
            rc = migrate_embeds.main(
                ["--dir", str(self.dir), "--execute", "--interval", "0"]
            )
        self.assertEqual(rc, 1)
        a = json.loads((self.dir / "a.png.ocr.json").read_text(encoding="utf-8"))
        b = json.loads((self.dir / "b.png.ocr.json").read_text(encoding="utf-8"))
        self.assertEqual(a["discord"]["format"], "single-embed")
        self.assertEqual(b["discord"]["format"], "single")


if __name__ == "__main__":
    unittest.main()
