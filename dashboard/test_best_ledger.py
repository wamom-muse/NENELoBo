"""自己ベスト台帳（best_ledger.py）の単体テスト。

点数の代表値は bot/announcement-ranking/logic.js の
difficultyPoints を実際に実行して得た値で固定する。両実装が
ずれたらここが落ちる。
"""
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import best_ledger
import entries as entries_mod
from app import create_app

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)
USER = "111111111111111111"
OTHER = "222222222222222222"
GUILD = "555555555555555555"
CHANNEL = "666666666666666666"

# 曲「テスト曲」MASTER Lv30 総ノーツ1000 / EXPERT Lv26 総ノーツ1000
# （総ノーツが同じなので難易度不明は一意に決まらない）
# 曲「別曲」MASTER Lv28 総ノーツ800（難易度不明の救済確認用）
SONG_TABLE = {
    ("テスト曲", "MASTER"): {"level": 30, "total_notes": 1000},
    ("テスト曲", "EXPERT"): {"level": 26, "total_notes": 1000},
    ("別曲", "MASTER"): {"level": 28, "total_notes": 800},
    ("別曲", "EXPERT"): {"level": 24, "total_notes": 700},
}
SONG_IDS = {"テスト曲": 1, "別曲": 2}


def counts(perfect, great=0, good=0, bad=0, miss=0):
    return {"perfect": perfect, "great": great, "good": good,
            "bad": bad, "miss": miss}


def entry(song="テスト曲", difficulty="MASTER", player_counts=None,
          user=USER, posted_at=NOW, kind="solo", image="a.png",
          channel=CHANNEL, guild=GUILD, bot=None, **extra):
    record = {
        "author_id": user, "guild_id": guild, "channel_id": channel,
        "message_id": "900", "original_message_id": "899",
        "posted_at": posted_at, "bot": bot,
    }
    base = {
        "key": f"img:{image}", "kind": kind, "image_name": image,
        "song_title": song,
        "players": [{"difficulty": difficulty,
                     **(player_counts or counts(1000))}],
        "author_id": user, "guild_id": guild, "channel_id": channel,
        "message_id": "900", "original_message_id": "899",
        "posted_at": posted_at, "discord_records": [record],
        "chart_type": "unknown", "custom_chart_confirmed": False,
    }
    base.update(extra)
    return base


class ScoringTest(unittest.TestCase):
    def test_points_match_bot_logic(self):
        # bot logic.js difficultyPoints の実測値
        cases = [
            (counts(1000), 1000, 30, 41.07919181288746),          # AP
            (counts(999, great=1), 1000, 30, 38.95608224935806),  # 1グレFC
            (counts(900, great=100), 1000, 30, 32.11023493374035),
            (counts(800, great=200), 1000, 26, 24.857720128764825),
            (counts(990, miss=10), 1000, 26, 7.727988991142661),
            (counts(500, miss=500), 1000, 5, 0.4192627457812106),
        ]
        for c, total, level, expected in cases:
            self.assertAlmostEqual(
                best_ledger.difficulty_points(c, total, level),
                expected, places=12)
        self.assertAlmostEqual(
            best_ledger.difficulty_cap(37), 56.26555340525853, places=12)
        # 帯の下限クランプ
        self.assertEqual(best_ledger.band_ratio(90, False, True), 0.75)
        self.assertEqual(best_ledger.band_ratio(80, False, False), 0.15)
        self.assertEqual(best_ledger.band_ratio(101, True, True), 1.0)

    def test_ordering(self):
        ap = best_ledger.difficulty_points(counts(1000), 1000, 30)
        one_great = best_ledger.difficulty_points(
            counts(999, great=1), 1000, 30)
        hundred_great = best_ledger.difficulty_points(
            counts(900, great=100), 1000, 30)
        one_miss = best_ledger.difficulty_points(
            counts(999, miss=1), 1000, 30)
        self.assertGreater(ap, one_great)
        self.assertGreater(one_great, hundred_great)
        self.assertGreater(hundred_great, one_miss)
        # 低達成率FCが高達成率クリアに勝つ
        low_fc = best_ledger.difficulty_points(
            counts(800, great=200), 1000, 26)
        high_clear = best_ledger.difficulty_points(
            counts(990, miss=10), 1000, 26)
        self.assertGreater(low_fc, high_clear)


class BuildRowsTest(unittest.TestCase):
    def rows(self, entries):
        return best_ledger.build_rows(entries, SONG_TABLE, SONG_IDS)

    def test_best_by_points_and_tie_keeps_earlier(self):
        rows = self.rows([
            # 高達成率クリア（990P+10MISS）
            entry(player_counts=counts(990, miss=10), image="clear.png",
                  posted_at=NOW),
            # 低達成率FCが勝つ
            entry(player_counts=counts(800, great=200), image="fc.png",
                  posted_at=NOW + timedelta(days=1)),
            # 同点の再達成は早い方（fc.png）が残る
            entry(player_counts=counts(800, great=200), image="fc2.png",
                  posted_at=NOW + timedelta(days=2)),
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["image_name"], "fc.png")
        self.assertEqual(rows[0]["perfect"], 800)
        self.assertEqual(rows[0]["song_id"], 1)
        self.assertEqual(rows[0]["user_id"], USER)
        self.assertEqual(rows[0]["difficulty"], "MASTER")

    def test_exclusions(self):
        rows = self.rows([
            entry(kind="multi", image="multi.png"),
            entry(bot="mini", image="mini.png"),
            entry(player_counts=counts(999), image="short.png"),  # 合計不一致
            entry(song="知らない曲", image="unknown.png"),
            entry(difficulty=None, image="ambig.png"),  # 総ノーツ重複で不明
            entry(custom_chart_confirmed=True, image="custom.png"),
            entry(chart_type="custom", image="custom2.png"),
            entry(user=None, image="noauthor.png"),
        ])
        self.assertEqual(rows, [])

    def test_unknown_difficulty_rescued_when_unique(self):
        rows = self.rows([
            entry(song="別曲", difficulty=None,
                  player_counts=counts(800), image="rescue.png"),
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["difficulty"], "MASTER")

    def test_same_image_repost_counted_once_earliest(self):
        rows = self.rows([
            entry(image="same.png", posted_at=NOW + timedelta(days=3)),
            entry(image="same.png", user=OTHER, posted_at=NOW),
        ])
        # 同じ画像はチャンネル内で最も早い投稿だけ。他人の再投稿では奪えない
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["user_id"], OTHER)

    def test_channel_and_guild_in_key(self):
        rows = self.rows([
            entry(image="a.png"),
            entry(image="b.png", channel="777777777777777777"),
            entry(image="c.png", guild=None),
        ])
        self.assertEqual(len(rows), 3)
        ledger = best_ledger.make_ledger(rows, 3, built_at=NOW)
        # guild_id 欠落行はチャンネル一致で引ける（ランキングと同じ）
        found = best_ledger.query_rows(ledger, GUILD, CHANNEL, "テスト曲")
        self.assertEqual(len(found), 2)
        found = best_ledger.query_rows(
            ledger, GUILD, CHANNEL, song_id=1)
        self.assertEqual(len(found), 2)
        found = best_ledger.query_rows(
            ledger, GUILD, "777777777777777777", "テスト曲")
        self.assertEqual(len(found), 1)


class LedgerFileTest(unittest.TestCase):
    def test_save_load_and_corrupt_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "best-ledger.json"
            ledger = best_ledger.make_ledger(
                best_ledger.build_rows([entry()], SONG_TABLE, SONG_IDS),
                1, built_at=NOW)
            best_ledger.save_ledger(path, ledger)
            loaded = best_ledger.load_ledger(path)
            self.assertEqual(loaded["rows"], ledger["rows"])
            self.assertEqual(
                best_ledger.ledger_age_seconds(
                    loaded, now=NOW + timedelta(hours=2)), 7200)
            # 壊れたファイルは None（再構築で復旧する前提で落ちない）
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(best_ledger.load_ledger(path))
            path.write_text(json.dumps({"version": 99, "rows": []}),
                            encoding="utf-8")
            self.assertIsNone(best_ledger.load_ledger(path))
            self.assertIsNone(
                best_ledger.load_ledger(Path(tmp) / "missing.json"))


class ScaleTest(unittest.TestCase):
    def test_rebuild_at_production_scale(self):
        # 本番規模（約4900件）の合成フィクスチャで全走査再構築
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            cards = root / "card-states"
            images.mkdir()
            cards.mkdir()
            for i in range(4900):
                name = f"2026-01-01T00-00-00-000000Z-{i:08d}.png"
                (images / name).write_bytes(b"\x89PNG dummy")
                (images / (name + ".ocr.json")).write_text(json.dumps({
                    "recognized_at": NOW.isoformat(),
                    "results": [{
                        "song_title": "テスト曲",
                        "song_difficulty": "MASTER",
                        **counts(900 + (i % 100), great=100 - (i % 100)),
                    }],
                    "discord": {
                        "channel_id": CHANNEL, "guild_id": GUILD,
                        "message_id": str(1000000 + i),
                        "author_id": str(2000000 + (i % 50)),
                        "posted_at": NOW.isoformat(),
                        "format": "single",
                    },
                }), encoding="utf-8")
            started = time.monotonic()
            loaded = entries_mod.load_entries(
                images, cards, song_table=SONG_TABLE)
            rows = best_ledger.build_rows(loaded, SONG_TABLE, SONG_IDS)
            elapsed = time.monotonic() - started
            print(f"\n[scale] 4900件 load+build: {elapsed:.2f}s, "
                  f"rows={len(rows)}")
            self.assertEqual(len(loaded), 4900)
            self.assertEqual(len(rows), 50)  # 50人×MASTER
            self.assertLess(elapsed, 60)


class InternalApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.images = root / "images"
        self.cards = root / "card-states"
        self.assets = root / "assets"
        for d in (self.images, self.cards, self.assets):
            d.mkdir()
        (self.assets / "musics.json").write_text(json.dumps([
            {"id": 1, "title": "テスト曲"},
        ], ensure_ascii=False), encoding="utf-8")
        (self.assets / "musicDifficulties.json").write_text(json.dumps([
            {"musicId": 1, "musicDifficulty": "master",
             "playLevel": 30, "totalNoteCount": 1000},
        ]), encoding="utf-8")
        self.ledger_path = root / "dashboard" / "best-ledger.json"
        self.app = create_app({
            "images_dir": self.images,
            "card_state_dir": self.cards,
            "assets_dir": self.assets,
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "best_ledger_path": self.ledger_path,
            "best_ledger_autobuild": False,
            "labeling_app_url": "",
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "fetch_message_author": lambda *a: None,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def internal(self, path, body, secret="test-internal-secret"):
        return self.client.post(
            path, json=body, headers={"X-Internal-Secret": secret})

    def write_result(self, name="r1.png", song="テスト曲",
                     player_counts=None):
        (self.images / name).write_bytes(b"\x89PNG dummy")
        (self.images / (name + ".ocr.json")).write_text(json.dumps({
            "recognized_at": NOW.isoformat(),
            "results": [{
                "song_title": song, "song_difficulty": "MASTER",
                **(player_counts or counts(1000)),
            }],
            "discord": {
                "channel_id": CHANNEL, "guild_id": GUILD,
                "message_id": "900", "author_id": USER,
                "posted_at": NOW.isoformat(), "format": "single",
            },
        }, ensure_ascii=False), encoding="utf-8")

    def test_rebuild_and_query(self):
        self.write_result()
        resp = self.internal(
            "/internal/best-ledger/rebuild", {"wait": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["rows"], 1)
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(len(body["rows"]), 1)
        self.assertEqual(body["rows"][0]["perfect"], 1000)
        self.assertFalse(body["stale"])

    def test_auth_and_validation(self):
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"}, secret="wrong")
        self.assertEqual(resp.status_code, 403)
        resp = self.internal(
            "/internal/best-ledger/rebuild", {"wait": True},
            secret="wrong")
        self.assertEqual(resp.status_code, 403)
        for body in (
                {"guild_id": "x", "channel_id": CHANNEL,
                 "song_title": "テスト曲"},
                {"guild_id": GUILD, "channel_id": CHANNEL},
                {"guild_id": GUILD, "channel_id": CHANNEL,
                 "song_title": "テスト曲", "limit": 99999},
                {"guild_id": GUILD, "channel_id": CHANNEL,
                 "song_id": -1}):
            resp = self.internal("/internal/best-ledger", body)
            self.assertEqual(resp.status_code, 400, body)

    def test_correction_removes_old_row_on_rebuild(self):
        self.write_result()
        self.internal("/internal/best-ledger/rebuild", {"wait": True})
        # ラベル修正で曲名が変わった（マスターに無い曲名）
        (self.images / "r1.png.json").write_text(json.dumps({
            "song_title": "直した曲",
            "players": [{"difficulty": "MASTER", **counts(1000)}],
        }, ensure_ascii=False), encoding="utf-8")
        resp = self.internal(
            "/internal/best-ledger/rebuild", {"wait": True})
        self.assertEqual(resp.get_json()["rows"], 0)
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        self.assertEqual(resp.get_json()["rows"], [])

    def test_corrupt_ledger_recovers_via_query(self):
        self.write_result()
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_path.write_text("{broken", encoding="utf-8")
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["stale"])
        # 裏の再構築が終われば台帳が復旧する
        deadline = time.monotonic() + 10
        ledger = None
        while time.monotonic() < deadline:
            ledger = best_ledger.load_ledger(self.ledger_path)
            if ledger and ledger["rows"]:
                break
            time.sleep(0.05)
        self.assertIsNotNone(ledger)
        self.assertEqual(len(ledger["rows"]), 1)


if __name__ == "__main__":
    unittest.main()
