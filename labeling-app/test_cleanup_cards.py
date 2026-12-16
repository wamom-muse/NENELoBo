"""cleanup_cards.py の単体テスト（Discord / 描画 API はモック）。

実行: python3 -m unittest test_cleanup_cards -v
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import cleanup_cards
import discord_edit
import migrate_cards

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=JST)
COUNTS = {"perfect": 300, "great": 10, "good": 2, "bad": 1, "miss": 0}


def days_ago(n):
    return (NOW - timedelta(days=n)).isoformat(timespec="seconds")


def prediction(fmt="single-card", message_id="m1", channel_id="ch1"):
    return {
        "results": [dict(COUNTS, score=922, song_title="曲",
                          song_difficulty="MASTER")],
        "discord": {
            "channel_id": channel_id,
            "message_id": message_id,
            "format": fmt,
        },
    }


def label(labeled_days_ago=40):
    return {
        "players": [dict(COUNTS, difficulty="MASTER")],
        "song_title": "曲",
        "labeled_at": days_ago(labeled_days_ago),
    }


def state(rate_mode="100", created_days_ago=40, channel_id="ch1",
          type_="single"):
    s = {
        "type": type_,
        "rate_mode": rate_mode,
        "players": [dict(COUNTS, song_title="曲",
                         song_difficulty="MASTER")],
        "created_at": days_ago(created_days_ago),
    }
    if channel_id:
        s["channel_id"] = channel_id
    return s


class CleanupCardsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cleanup-images-"))
        self.state_dir = Path(tempfile.mkdtemp(prefix="cleanup-states-"))
        self.calls = []
        self.get_result = (True, "ok", "")
        self.remove_result = (True, "ok")
        self.edit_result = (True, "ok")
        self.render_result = b"\x89PNG-fake"
        patches = [
            ("TOKEN", "test-token"),
            ("CARD_STATE_DIR", str(self.state_dir)),
            ("get_message_content", self.fake_get),
            ("remove_message_components", self.fake_remove),
            ("edit_message_card", self.fake_edit_card),
            ("render_card_png", self.fake_render),
        ]
        for target, value in patches:
            p = mock.patch.object(discord_edit, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.lines = []

    def fake_get(self, channel_id, message_id):
        self.calls.append(("get", channel_id, message_id))
        return self.get_result

    def fake_remove(self, channel_id, message_id):
        self.calls.append(("remove", channel_id, message_id))
        return self.remove_result

    def fake_edit_card(self, channel_id, message_id, png, rate_mode,
                       content="", components=None):
        self.calls.append(("edit_card", channel_id, message_id, rate_mode,
                           content, components))
        return self.edit_result

    def fake_render(self, payload):
        self.calls.append(("render", payload))
        return self.render_result

    def write(self, name, pred, lbl=None):
        (self.dir / (name + ".ocr.json")).write_text(
            json.dumps(pred, ensure_ascii=False), encoding="utf-8")
        if lbl is not None:
            (self.dir / (name + ".json")).write_text(
                json.dumps(lbl, ensure_ascii=False), encoding="utf-8")

    def write_state(self, message_id, st):
        (self.state_dir / f"{message_id}.json").write_text(
            json.dumps(st, ensure_ascii=False), encoding="utf-8")

    def run_cleanup(self, **kwargs):
        kwargs.setdefault("interval", 0)
        kwargs.setdefault("now", NOW)
        kwargs.setdefault("out", self.lines.append)
        return cleanup_cards.run(self.dir, self.state_dir, **kwargs)

    def ocr_discord(self, name):
        return json.loads(
            (self.dir / (name + ".ocr.json")).read_text(encoding="utf-8")
        )["discord"]

    def test_collect_selection(self):
        # 確定+40日 → 対象
        self.write("a.png", prediction(message_id="m1"), label(40))
        self.write_state("m1", state(created_days_ago=45))
        # 未確定 → 対象外（状態も手放さない）
        self.write("b.png", prediction(message_id="m2"))
        self.write_state("m2", state(created_days_ago=90))
        # 確定+10日 → 期間内
        self.write("c.png", prediction(message_id="m3"), label(10))
        self.write_state("m3", state(created_days_ago=90))
        # 手放し済み
        released = prediction(message_id=None)
        released["discord"] = {"format": "released",
                               "released_at": days_ago(1)}
        self.write("d.png", released, label(40))
        # チーム状態のみ・40日 → 対象
        self.write_state("team1", state(type_="team", created_days_ago=40))
        # メドレー状態のみ・10日 → 期間内
        self.write_state("med1", state(type_="medley", created_days_ago=10))

        targets, skips = cleanup_cards.collect(
            self.dir, self.state_dir, days=30, now=NOW)
        self.assertEqual([t["name"] for t in targets],
                         ["a.png", "card-state:team1"])
        self.assertEqual(skips["未確定（ラベル無し）"], 1)
        self.assertEqual(skips["期間内（確定後30日未満）"], 1)
        self.assertEqual(skips["手放し済み"], 1)
        self.assertEqual(skips["状態ファイル期間内（30日未満）"], 1)

    def test_label_without_timestamp_uses_mtime(self):
        lbl = label(40)
        del lbl["labeled_at"]
        self.write("a.png", prediction(message_id="m1"), lbl)
        old = (NOW - timedelta(days=40)).timestamp()
        os.utime(self.dir / "a.png.json", (old, old))
        targets, _ = cleanup_cards.collect(
            self.dir, self.state_dir, days=30, now=NOW)
        self.assertEqual([t["name"] for t in targets], ["a.png"])

    def test_dry_run_calls_no_api_and_changes_nothing(self):
        self.write("a.png", prediction(message_id="m1"), label(40))
        self.write_state("m1", state(rate_mode="101"))
        stats = self.run_cleanup(execute=False)
        self.assertEqual(stats["targets"], 1)
        self.assertEqual(self.calls, [])
        self.assertTrue((self.state_dir / "m1.json").exists())
        self.assertEqual(self.ocr_discord("a.png")["message_id"], "m1")

    def test_execute_100_removes_button_and_releases(self):
        self.write("a.png", prediction(message_id="m1"), label(40))
        self.write_state("m1", state(rate_mode="100"))
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual([c[0] for c in self.calls], ["get", "remove"])
        self.assertFalse((self.state_dir / "m1.json").exists())
        discord = self.ocr_discord("a.png")
        self.assertEqual(discord["format"], "released")
        self.assertNotIn("message_id", discord)
        self.assertNotIn("channel_id", discord)
        self.assertIn("released_at", discord)

    def test_execute_101_rerenders_100_and_removes_button(self):
        self.write("a.png", prediction(message_id="m1"), label(40))
        self.write_state("m1", state(rate_mode="101"))
        self.get_result = (True, "ok", "<@123> の 3曲メドレースコア")
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual([c[0] for c in self.calls],
                         ["get", "render", "edit_card"])
        render_payload = self.calls[1][1]
        self.assertEqual(render_payload["rate_mode"], "100")
        self.assertNotIn("channel_id", render_payload)
        edit = self.calls[2]
        self.assertEqual(edit[3], "100")          # rate_mode
        self.assertEqual(edit[4], "<@123> の 3曲メドレースコア")  # 本文維持
        self.assertEqual(edit[5], [])             # ボタン除去
        self.assertFalse((self.state_dir / "m1.json").exists())
        self.assertEqual(self.ocr_discord("a.png")["format"], "released")

    def test_execute_404_releases_anyway(self):
        self.write("a.png", prediction(message_id="m1"), label(40))
        self.write_state("m1", state())
        self.get_result = (False, "HTTP 404: Unknown Message", "")
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        self.assertFalse((self.state_dir / "m1.json").exists())
        self.assertEqual(self.ocr_discord("a.png")["format"], "released")

    def test_execute_failure_keeps_id_and_state(self):
        self.write("a.png", prediction(message_id="m1"), label(40))
        self.write_state("m1", state())
        self.remove_result = (False, "HTTP 403: Missing Permissions")
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["failed"], 1)
        self.assertTrue((self.state_dir / "m1.json").exists())
        self.assertEqual(self.ocr_discord("a.png")["message_id"], "m1")

    def test_execute_team_state_only(self):
        self.write_state("team1", state(type_="team", channel_id="ch9"))
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual(self.calls,
                         [("get", "ch9", "team1"),
                          ("remove", "ch9", "team1")])
        self.assertFalse((self.state_dir / "team1.json").exists())

    def test_execute_legacy_state_without_channel(self):
        # channel_id 未記録の旧状態はボタン除去できないので状態のみ削除
        self.write_state("team1", state(type_="team", channel_id=None))
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.state_dir / "team1.json").exists())

    def test_released_is_skipped_by_label_sync_and_migrate(self):
        released = prediction(message_id=None)
        released["discord"] = {"format": "released",
                               "released_at": days_ago(1)}
        self.write("d.png", released, label(40))
        # ラベル同期は対象外
        self.assertEqual(
            discord_edit.sync_message(released, label(0)), "skipped")
        # 一括カード化も対象外
        targets, skips = migrate_cards.collect(self.dir)
        self.assertEqual(targets, [])
        self.assertEqual(skips["手放し済み"], 1)

    def test_execute_101_old_state_song_level_stripped(self):
        # 旧カード状態（song_level 入り）の再描画 payload には含めない
        self.write("a.png", prediction(message_id="m1"), label(40))
        old_state = state(rate_mode="101")
        old_state["players"][0]["song_level"] = 32
        self.write_state("m1", old_state)
        stats = self.run_cleanup(execute=True)
        self.assertEqual(stats["succeeded"], 1)
        render_payload = [c for c in self.calls if c[0] == "render"][0][1]
        self.assertNotIn("song_level", render_payload["players"][0])
        self.assertEqual(
            render_payload["players"][0]["song_difficulty"], "MASTER")


if __name__ == "__main__":
    unittest.main()
