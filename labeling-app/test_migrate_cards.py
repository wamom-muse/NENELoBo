"""migrate_cards.py の単体テスト（Discord / 描画 API はモック）。

実行: python3 -m unittest test_migrate_cards -v
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import discord_edit
import migrate_cards

COUNTS = {"perfect": 300, "great": 10, "good": 2, "bad": 1, "miss": 0}
LABEL_COUNTS = {"perfect": 310, "great": 3, "good": 0, "bad": 0, "miss": 0}


def prediction(fmt="single", message_id="msg1", channel_id="ch1"):
    return {
        "results": [dict(COUNTS, score=922, song_title="予測曲",
                          song_difficulty="MASTER")],
        "discord": {
            "channel_id": channel_id,
            "message_id": message_id,
            "format": fmt,
            "original_content": "OCR処理に失敗しました。",
        },
    }


def label():
    return {
        "players": [dict(LABEL_COUNTS, difficulty="APPEND")],
        "song_title": "ラベル曲",
    }


def old_label():
    # 旧形式（トップ difficulty/level）も読めることの確認用
    return {
        "players": [dict(LABEL_COUNTS)],
        "song_title": "ラベル曲",
        "difficulty": "APPEND",
        "level": "31",
    }


class MigrateCardsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="migrate-cards-"))
        self.state_dir = tempfile.mkdtemp(prefix="card-states-")
        self.render_calls = []
        self.edit_calls = []
        self.fail_messages = set()
        for target, value in [
            ("CARD_STATE_DIR", self.state_dir),
            ("TOKEN", "test-token"),
        ]:
            p = mock.patch.object(discord_edit, target, value)
            p.start()
            self.addCleanup(p.stop)
        for target, fn in [
            ("render_card_png", self.fake_render),
            ("_edit_message_card", self.fake_edit),
            ("sync_reactions", lambda *a: (True, "ok")),
        ]:
            p = mock.patch.object(discord_edit, target, fn)
            p.start()
            self.addCleanup(p.stop)
        self.lines = []

    def fake_render(self, payload):
        self.render_calls.append(payload)
        return b"\x89PNG-fake"

    def fake_edit(self, channel_id, message_id, png, rate_mode, content="",
                  components=None, token=None, tokens=None):
        self.edit_calls.append((channel_id, message_id, rate_mode))
        if message_id in self.fail_messages:
            return False, "HTTP 404: Unknown Message", token
        return True, "ok", token

    def write(self, name, pred, lbl=None):
        (self.dir / (name + ".ocr.json")).write_text(
            json.dumps(pred, ensure_ascii=False), encoding="utf-8")
        if lbl is not None:
            (self.dir / (name + ".json")).write_text(
                json.dumps(lbl, ensure_ascii=False), encoding="utf-8")

    def run_migrate(self, **kwargs):
        kwargs.setdefault("interval", 0)
        kwargs.setdefault("out", self.lines.append)
        return migrate_cards.run(self.dir, **kwargs)

    def test_collect_selection(self):
        self.write("a.png", prediction("single", "m1"))                 # 予測
        self.write("b.png", prediction("single-embed", "m2"), label())  # ラベル
        self.write("c.png", prediction("failed", "m3"), label())        # ラベル
        self.write("d.png", prediction("failed", "m4"))                 # skip
        self.write("e.png", prediction("single-card", "m5"))            # skip
        self.write("f.png", prediction("single", None))                 # skip
        no_discord = prediction("single", "m7")
        del no_discord["discord"]
        self.write("g.png", no_discord)                                 # skip
        self.write("h.png", prediction("team", "m8"))                   # skip

        targets, skips = migrate_cards.collect(self.dir)
        self.assertEqual([t["name"] for t in targets],
                         ["a.png", "b.png", "c.png"])
        self.assertEqual([t["source"] for t in targets],
                         ["prediction", "label", "label"])
        self.assertEqual(targets[1]["counts"]["perfect"], 310)
        self.assertEqual(targets[1]["song_title"], "ラベル曲")
        self.assertEqual(targets[1]["difficulty"], "APPEND")
        self.assertNotIn("level", targets[1])
        self.assertEqual(skips["failedでラベル無し"], 1)
        self.assertEqual(skips["カード化済み（single-card）"], 1)
        self.assertEqual(skips["メッセージID未記録"], 2)
        self.assertEqual(skips["対象外format（team）"], 1)

    def test_collect_force_includes_single_card(self):
        self.write("e.png", prediction("single-card", "m5"))
        targets, skips = migrate_cards.collect(self.dir, force=True)
        self.assertEqual([t["name"] for t in targets], ["e.png"])
        self.assertEqual(dict(skips), {})

    def test_dry_run_calls_no_api(self):
        self.write("a.png", prediction("single", "m1"))
        self.write("b.png", prediction("failed", "m2"), label())
        stats = self.run_migrate(execute=False)
        self.assertEqual(stats["targets"], 2)
        self.assertEqual(stats["attempted"], 0)
        self.assertEqual(self.render_calls, [])
        self.assertEqual(self.edit_calls, [])
        # format も書き換えない
        saved = json.loads((self.dir / "a.png.ocr.json").read_text())
        self.assertEqual(saved["discord"]["format"], "single")

    def test_execute_updates_format_and_state(self):
        self.write("a.png", prediction("single-embed", "m1"), label())
        stats = self.run_migrate(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual(stats["failed"], 0)
        # ラベル内容で描画されている
        payload = self.render_calls[-1]
        self.assertEqual(payload["players"][0]["perfect"], 310)
        self.assertEqual(payload["players"][0]["song_title"], "ラベル曲")
        self.assertEqual(payload["players"][0]["song_difficulty"], "APPEND")
        self.assertNotIn("song_level", payload["players"][0])
        # format 更新と状態ファイル書き込み
        saved = json.loads((self.dir / "a.png.ocr.json").read_text())
        self.assertEqual(saved["discord"]["format"], "single-card")
        state = discord_edit.load_card_state("m1")
        self.assertIsNotNone(state)
        self.assertEqual(state["players"][0]["perfect"], 310)
        # 二重実行ではスキップされる
        stats2 = self.run_migrate(execute=True)
        self.assertEqual(stats2["targets"], 0)
        self.assertEqual(len(self.edit_calls), 1)

    def test_execute_continues_after_failure(self):
        self.write("a.png", prediction("single", "m1"))
        self.write("b.png", prediction("single", "m2"))
        self.write("c.png", prediction("single", "m3"))
        self.fail_messages = {"m2"}
        stats = self.run_migrate(execute=True)
        self.assertEqual(stats["succeeded"], 2)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["failures"][0][0], "b.png")
        # 失敗分は format が元のまま（再実行でリトライできる）
        saved = json.loads((self.dir / "b.png.ocr.json").read_text())
        self.assertEqual(saved["discord"]["format"], "single")

    def test_limit(self):
        for i in range(3):
            self.write(f"{i}.png", prediction("single", f"m{i}"))
        stats = self.run_migrate(execute=True, limit=2)
        self.assertEqual(stats["targets"], 3)
        self.assertEqual(stats["attempted"], 2)
        self.assertEqual(len(self.edit_calls), 2)

    def test_old_format_label_and_prediction(self):
        # 旧ラベル・旧予測（song_level 入り）でもカード化でき、
        # payload に song_level は含めない
        pred = prediction("single", "m1")
        pred["results"][0]["song_level"] = 32
        self.write("a.png", pred, old_label())
        pred2 = prediction("single", "m2")
        pred2["results"][0]["song_level"] = 32
        self.write("b.png", pred2)
        stats = self.run_migrate(execute=True)
        self.assertEqual(stats["succeeded"], 2)
        for payload in self.render_calls:
            self.assertNotIn("song_level", payload["players"][0])
        self.assertEqual(
            self.render_calls[0]["players"][0]["song_difficulty"], "APPEND")
        self.assertEqual(
            self.render_calls[1]["players"][0]["song_difficulty"], "MASTER")


if __name__ == "__main__":
    unittest.main()
