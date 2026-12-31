"""自己ベスト台帳（best_ledger.py）の単体テスト。

点数の代表値は bot/announcement-ranking/logic.js の
difficultyPoints を実際に実行して得た値で固定する。両実装が
ずれたらここが落ちる。
"""
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import best_ledger
import discord_api
import entries as entries_mod
from app import create_app
from store import Store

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
        # チャンネル無しはギルド単位（旧チャンネル分含む）。
        # guild_id 欠落行は他ギルド混入防止のため返さない
        found = best_ledger.query_rows(ledger, GUILD, None, "テスト曲")
        self.assertEqual(len(found), 2)
        self.assertEqual(
            {r["channel_id"] for r in found},
            {CHANNEL, "777777777777777777"})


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
        # ランキング有効ギルド許可リストは同期済み状態から始める
        # （未同期の挙動は専用テストで別アプリを作って確認する）
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        best_ledger.save_ranking_guilds(
            root / "dashboard" / "ranking-guilds.json",
            [{"guild_id": GUILD, "result_channel_id": CHANNEL}])
        self.fetch_calls = []
        self.fetch_delay = 0.0

        def fetch_author(*args):
            self.fetch_calls.append(args)
            if self.fetch_delay:
                time.sleep(self.fetch_delay)
            return None

        self.app = create_app({
            "images_dir": self.images,
            "card_state_dir": self.cards,
            "assets_dir": self.assets,
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "best_ledger_path": self.ledger_path,
            "ranking_guilds_path": root / "dashboard" / "ranking-guilds.json",
            "user_directory_path": root / "dashboard" / "user-directory.json",
            "best_ledger_autobuild": False,
            "labeling_app_url": "",
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "fetch_message_author": fetch_author,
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
                     player_counts=None, guild=GUILD, channel=CHANNEL,
                     user=USER, message_id="900"):
        (self.images / name).write_bytes(b"\x89PNG dummy")
        (self.images / (name + ".ocr.json")).write_text(json.dumps({
            "recognized_at": NOW.isoformat(),
            "results": [{
                "song_title": song, "song_difficulty": "MASTER",
                **(player_counts or counts(1000)),
            }],
            "discord": {
                "channel_id": channel, "guild_id": guild,
                "message_id": message_id, "author_id": user,
                "posted_at": NOW.isoformat(), "format": "single",
            },
        }, ensure_ascii=False), encoding="utf-8")

    def sync_guilds(self, guilds=None):
        resp = self.internal("/internal/best-ledger/guilds", {
            "guilds": guilds if guilds is not None else [{
                "guild_id": GUILD, "result_channel_id": CHANNEL}]})
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def test_rebuild_and_query(self):
        self.write_result()
        self.sync_guilds()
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

    def test_rebuild_does_not_call_discord_api_for_unknown_author(self):
        # author不明エントリがあっても再構築はDiscord APIを叩かず、
        # その分は今回の台帳に入らない（2026-12-31の詰まり対策）
        self.write_result(name="known.png")
        self.write_result(name="unknown.png", user=None, message_id="901")
        self.fetch_delay = 5.0  # 叩いたら目に見えて遅くなる
        started = time.monotonic()
        resp = self.internal(
            "/internal/best-ledger/rebuild", {"wait": True})
        elapsed = time.monotonic() - started
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["rows"], 1)
        self.assertEqual(self.fetch_calls, [])
        self.assertLess(elapsed, 5.0)

    def test_requests_respond_during_rebuild(self):
        # author不明が多数あっても、再構築と並行して参照APIと
        # ranking-entries が応答する
        for i in range(30):
            self.write_result(
                name=f"u{i}.png", user=None, message_id=str(1000 + i))
        self.write_result(name="known.png")
        self.fetch_delay = 5.0
        result = {}

        def rebuild():
            client = self.app.test_client()
            result["resp"] = client.post(
                "/internal/best-ledger/rebuild", json={"wait": True},
                headers={"X-Internal-Secret": "test-internal-secret"})

        thread = threading.Thread(target=rebuild)
        started = time.monotonic()
        thread.start()
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        self.assertEqual(resp.status_code, 200)
        resp = self.internal("/internal/ranking-entries", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲",
            "start_at": (NOW - timedelta(days=1)).isoformat(),
            "end_at": (NOW + timedelta(days=1)).isoformat()})
        self.assertEqual(resp.status_code, 200)
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(result["resp"].get_json()["rows"], 1)
        # ranking-entries も含め、どちらもDiscord APIを叩いていない
        self.assertEqual(self.fetch_calls, [])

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
        self.sync_guilds()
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
        self.sync_guilds()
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

    def test_other_guild_data_not_in_ledger(self):
        self.write_result()
        self.write_result(
            name="other.png", guild=OTHER_GUILD,
            channel=OTHER_CHANNEL, user=OTHER)
        resp = self.internal(
            "/internal/best-ledger/rebuild", {"wait": True})
        self.assertEqual(resp.get_json()["rows"], 1)
        # 許可リストから外すと次回再構築で対象ギルドの行も消える
        self.sync_guilds([])
        resp = self.internal(
            "/internal/best-ledger/rebuild", {"wait": True})
        self.assertEqual(resp.get_json()["rows"], 0)

    def test_unsynced_allowlist_keeps_ledger_empty(self):
        # 許可リスト未同期の別アプリでは、他ギルドはもちろん
        # どのデータも台帳に入らない。同期後に再構築で入る
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("images", "card-states", "assets"):
                (root / name).mkdir()
            (root / "assets" / "musics.json").write_text(json.dumps(
                [{"id": 1, "title": "テスト曲"}], ensure_ascii=False),
                encoding="utf-8")
            (root / "assets" / "musicDifficulties.json").write_text(
                json.dumps([{
                    "musicId": 1, "musicDifficulty": "master",
                    "playLevel": 30, "totalNoteCount": 1000}]),
                encoding="utf-8")
            app = create_app({
                "images_dir": root / "images",
                "card_state_dir": root / "card-states",
                "assets_dir": root / "assets",
                "db_path": root / "dashboard" / "db.sqlite3",
                "api_keys_path": root / "api-keys.json",
                "best_ledger_path": root / "dashboard" / "best-ledger.json",
                "ranking_guilds_path":
                    root / "dashboard" / "ranking-guilds.json",
                "user_directory_path":
                    root / "dashboard" / "user-directory.json",
                "best_ledger_autobuild": False,
                "labeling_app_url": "",
                "dev_login": True,
                "internal_secret": "test-internal-secret",
                "fetch_message_author": lambda *a: None,
                "bot_tokens": ["dummy"],
            })
            client = app.test_client()
            headers = {"X-Internal-Secret": "test-internal-secret"}
            (root / "images" / "r1.png").write_bytes(b"\x89PNG dummy")
            (root / "images" / "r1.png.ocr.json").write_text(json.dumps({
                "recognized_at": NOW.isoformat(),
                "results": [{
                    "song_title": "テスト曲", "song_difficulty": "MASTER",
                    **counts(1000)}],
                "discord": {
                    "channel_id": CHANNEL, "guild_id": GUILD,
                    "message_id": "900", "author_id": USER,
                    "posted_at": NOW.isoformat(), "format": "single"},
            }, ensure_ascii=False), encoding="utf-8")
            resp = client.post(
                "/internal/best-ledger/rebuild",
                json={"wait": True}, headers=headers)
            self.assertEqual(resp.get_json()["rows"], 0)
            resp = client.post(
                "/internal/best-ledger/guilds",
                json={"guilds": [{
                    "guild_id": GUILD, "result_channel_id": CHANNEL}]},
                headers=headers)
            self.assertTrue(resp.get_json()["changed"])
            resp = client.post(
                "/internal/best-ledger/rebuild",
                json={"wait": True}, headers=headers)
            self.assertEqual(resp.get_json()["rows"], 1)

    def test_cultivation_imports_legacy_entries(self):
        # 投稿者不明・旧チャンネルの過去分が、育成スレッドの
        # 特定→再構築で台帳に入る。他ギルド・解決不能チャンネルは
        # 入らない
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("images", "card-states", "assets"):
                (root / name).mkdir()
            (root / "assets" / "musics.json").write_text(json.dumps(
                [{"id": 1, "title": "テスト曲"}], ensure_ascii=False),
                encoding="utf-8")
            (root / "assets" / "musicDifficulties.json").write_text(
                json.dumps([{
                    "musicId": 1, "musicDifficulty": "master",
                    "playLevel": 30, "totalNoteCount": 1000}]),
                encoding="utf-8")
            (root / "dashboard").mkdir()
            best_ledger.save_ranking_guilds(
                root / "dashboard" / "ranking-guilds.json",
                [{"guild_id": GUILD, "result_channel_id": CHANNEL}])

            def write(name, channel, user, message_id):
                (root / "images" / name).write_bytes(b"\x89PNG dummy")
                (root / "images" / (name + ".ocr.json")).write_text(
                    json.dumps({
                        "recognized_at": NOW.isoformat(),
                        "results": [{
                            "song_title": "テスト曲",
                            "song_difficulty": "MASTER",
                            **counts(1000)}],
                        "discord": {
                            "channel_id": channel, "guild_id": None,
                            "message_id": message_id, "author_id": user,
                            "posted_at": NOW.isoformat(),
                            "format": "single"},
                    }, ensure_ascii=False), encoding="utf-8")

            write("old.png", OLD_CHANNEL, None, "900")
            write("other.png", OTHER_CHANNEL, OTHER, "901")
            write("gone.png", "999999999999999999", OTHER, "902")
            channel_calls = []

            def fetch_channel(channel_id, tokens):
                channel_calls.append(channel_id)
                if channel_id == OTHER_CHANNEL:
                    return OTHER_GUILD, True
                return None, True  # 削除済みチャンネル

            def fetch_author_detailed(channel_id, message_id, tokens):
                return {
                    "author_id": USER, "posted_at": NOW.isoformat(),
                    "guild_id": GUILD}, True

            app = create_app({
                "images_dir": root / "images",
                "card_state_dir": root / "card-states",
                "assets_dir": root / "assets",
                "db_path": root / "dashboard" / "db.sqlite3",
                "api_keys_path": root / "api-keys.json",
                "best_ledger_path": root / "dashboard" / "best-ledger.json",
                "ranking_guilds_path":
                    root / "dashboard" / "ranking-guilds.json",
                "user_directory_path":
                    root / "dashboard" / "user-directory.json",
                "best_ledger_autobuild": True,
                "best_ledger_autobuild_delay_seconds": 0,
                "best_ledger_cultivation_batch": 100,
                "best_ledger_cultivation_interval_seconds": 0,
                "best_ledger_cultivation_call_delay_seconds": 0,
                "labeling_app_url": "",
                "dev_login": True,
                "internal_secret": "test-internal-secret",
                "fetch_message_author": lambda *a: None,
                "fetch_message_author_detailed": fetch_author_detailed,
                "fetch_channel_guild": fetch_channel,
                "bot_tokens": ["dummy"],
            })
            # INFOログが本番でも見える設定になっている
            import logging
            self.assertEqual(app.logger.level, logging.INFO)
            deadline = time.monotonic() + 15
            ledger = None
            while time.monotonic() < deadline:
                ledger = best_ledger.load_ledger(
                    root / "dashboard" / "best-ledger.json")
                if ledger and len(ledger["rows"]) == 1:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(ledger)
            self.assertEqual(len(ledger["rows"]), 1)
            row = ledger["rows"][0]
            self.assertEqual(row["channel_id"], OLD_CHANNEL)
            self.assertEqual(row["guild_id"], GUILD)
            self.assertEqual(row["user_id"], USER)
            self.assertIn(OTHER_CHANNEL, channel_calls)

    def test_cultivation_imports_backfill_sidecars_and_logs(self):
        # 本番の過去分は discord ではなく backfill
        # （channelId/messageId/authorId/postedAt）に由来情報が
        # 入る。これを読めないと対象0件で育成が空回りする
        # （2026-12-31 本番で channel_guild_cache 0件のまま）。
        # 育成開始・対象件数・バッチ・再構築のログも確認する
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("images", "card-states", "assets"):
                (root / name).mkdir()
            (root / "assets" / "musics.json").write_text(json.dumps(
                [{"id": 1, "title": "テスト曲"}], ensure_ascii=False),
                encoding="utf-8")
            (root / "assets" / "musicDifficulties.json").write_text(
                json.dumps([{
                    "musicId": 1, "musicDifficulty": "master",
                    "playLevel": 30, "totalNoteCount": 1000}]),
                encoding="utf-8")
            (root / "dashboard").mkdir()
            best_ledger.save_ranking_guilds(
                root / "dashboard" / "ranking-guilds.json",
                [{"guild_id": GUILD, "result_channel_id": CHANNEL}])

            def write_backfill(name, channel, user, message_id):
                (root / "images" / name).write_bytes(b"\x89PNG dummy")
                (root / "images" / (name + ".ocr.json")).write_text(
                    json.dumps({
                        "recognized_at": NOW.isoformat(),
                        "results": [{
                            "song_title": "テスト曲",
                            "song_difficulty": "MASTER",
                            **counts(1000)}],
                        "backfill": {
                            "channelId": channel,
                            "messageId": message_id,
                            "attachmentId": "901",
                            "authorId": user,
                            "postedAt": "2025-06-01T00:00:00+00:00"},
                    }, ensure_ascii=False), encoding="utf-8")

            write_backfill("old.png", OLD_CHANNEL, USER, "900")
            write_backfill("other.png", OTHER_CHANNEL, OTHER, "902")

            def fetch_channel(channel_id, tokens):
                if channel_id == OLD_CHANNEL:
                    return GUILD, True
                return OTHER_GUILD, True

            with self.assertLogs("app", level="INFO") as captured:
                create_app({
                    "images_dir": root / "images",
                    "card_state_dir": root / "card-states",
                    "assets_dir": root / "assets",
                    "db_path": root / "dashboard" / "db.sqlite3",
                    "api_keys_path": root / "api-keys.json",
                    "best_ledger_path":
                        root / "dashboard" / "best-ledger.json",
                    "ranking_guilds_path":
                        root / "dashboard" / "ranking-guilds.json",
                    "user_directory_path":
                        root / "dashboard" / "user-directory.json",
                    "best_ledger_autobuild": True,
                    "best_ledger_autobuild_delay_seconds": 0,
                    "best_ledger_cultivation_batch": 100,
                    "best_ledger_cultivation_interval_seconds": 0,
                    "best_ledger_cultivation_call_delay_seconds": 0,
                    "labeling_app_url": "",
                    "dev_login": True,
                    "internal_secret": "test-internal-secret",
                    "fetch_message_author": lambda *a: None,
                    "fetch_message_author_detailed": lambda *a: (None, True),
                    "fetch_channel_guild": fetch_channel,
                    "bot_tokens": ["dummy"],
                })
                deadline = time.monotonic() + 15
                ledger = None
                while time.monotonic() < deadline:
                    ledger = best_ledger.load_ledger(
                        root / "dashboard" / "best-ledger.json")
                    if ledger and len(ledger["rows"]) == 1:
                        break
                    time.sleep(0.05)
                # 再構築完了ログまで待つ
                time.sleep(0.2)
            self.assertIsNotNone(ledger)
            self.assertEqual(len(ledger["rows"]), 1)
            row = ledger["rows"][0]
            self.assertEqual(row["channel_id"], OLD_CHANNEL)
            self.assertEqual(row["guild_id"], GUILD)
            self.assertEqual(row["user_id"], USER)
            store = Store(root / "dashboard" / "db.sqlite3")
            cache = store.get_channel_guild_cache_map()
            self.assertEqual(cache[OLD_CHANNEL]["guild_id"], GUILD)
            messages = "\n".join(captured.output)
            self.assertIn("台帳帰属キャッシュ育成を開始します", messages)
            self.assertIn("対象 投稿者0件・チャンネル2件", messages)
            self.assertIn("台帳帰属キャッシュ育成: 2件処理", messages)
            self.assertIn("自己ベスト台帳を再構築しました: 1行", messages)

    def test_cultivation_logs_zero_target_reason(self):
        # 対象0件でも理由がログに残る（未同期と対象なしの区別）
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("images", "card-states", "assets"):
                (root / name).mkdir()
            with self.assertLogs("app", level="INFO") as captured:
                create_app({
                    "images_dir": root / "images",
                    "card_state_dir": root / "card-states",
                    "assets_dir": root / "assets",
                    "db_path": root / "dashboard" / "db.sqlite3",
                    "api_keys_path": root / "api-keys.json",
                    "best_ledger_path":
                        root / "dashboard" / "best-ledger.json",
                    "ranking_guilds_path":
                        root / "dashboard" / "ranking-guilds.json",
                    "user_directory_path":
                        root / "dashboard" / "user-directory.json",
                    "best_ledger_autobuild": True,
                    "best_ledger_autobuild_delay_seconds": 0,
                    "labeling_app_url": "",
                    "dev_login": True,
                    "internal_secret": "test-internal-secret",
                    "fetch_message_author": lambda *a: None,
                    "bot_tokens": ["dummy"],
                })
                # 再構築中は育成が10秒待つため、ログが出るまで待つ
                for _ in range(40):
                    if any("対象なし" in line for line in captured.output):
                        break
                    time.sleep(0.5)
            messages = "\n".join(captured.output)
            self.assertIn(
                "台帳帰属キャッシュ育成: 対象なし"
                "（ランキング有効ギルド未同期）", messages)

    def test_directory_sync_and_query_join(self):
        self.write_result()
        self.internal("/internal/best-ledger/rebuild", {"wait": True})
        # 未同期ユーザーはセカイの住人表示
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        row = resp.get_json()["rows"][0]
        self.assertEqual(
            row["display_name"],
            best_ledger.fallback_display_name(USER))
        self.assertFalse(row["present"])
        # メンバー同期で在籍中・表示名が付く
        resp = self.internal("/internal/user-directory/sync", {
            "guild_id": GUILD,
            "members": [{
                "user_id": USER, "display_name": "わも",
                "username": "wamom"}]})
        self.assertEqual(resp.get_json(), {
            "ok": True, "present": 1, "departed": 0})
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        row = resp.get_json()["rows"][0]
        self.assertEqual(row["display_name"], "わも")
        self.assertTrue(row["present"])
        # channel_id 無しでもギルド単位で引ける（復刻の初期順位用）
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "song_title": "テスト曲"})
        self.assertEqual(len(resp.get_json()["rows"]), 1)
        # 空ペイロードは弾かれて present が落ちない
        resp = self.internal("/internal/user-directory/sync", {
            "guild_id": GUILD, "members": []})
        self.assertEqual(resp.status_code, 400)
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        self.assertTrue(resp.get_json()["rows"][0]["present"])
        # 脱退（次回同期に載っていない）でセカイの住人に戻る
        resp = self.internal("/internal/user-directory/sync", {
            "guild_id": GUILD,
            "members": [{
                "user_id": OTHER, "display_name": "ゲスト",
                "username": "guest"}]})
        self.assertEqual(resp.get_json()["departed"], 1)
        resp = self.internal("/internal/best-ledger", {
            "guild_id": GUILD, "channel_id": CHANNEL,
            "song_title": "テスト曲"})
        row = resp.get_json()["rows"][0]
        self.assertEqual(
            row["display_name"],
            best_ledger.fallback_display_name(USER))
        self.assertFalse(row["present"])

    def test_sync_endpoints_auth_and_validation(self):
        for path, body in (
                ("/internal/best-ledger/guilds", {"guilds": []}),
                ("/internal/user-directory/sync",
                 {"guild_id": GUILD, "members": [
                     {"user_id": USER}]})):
            resp = self.internal(path, body, secret="<redacted>")
            self.assertEqual(resp.status_code, 403, path)
        resp = self.internal("/internal/best-ledger/guilds", {
            "guilds": [{"guild_id": "x"}]})
        self.assertEqual(resp.status_code, 400)
        resp = self.internal("/internal/user-directory/sync", {
            "guild_id": "x", "members": [{"user_id": USER}]})
        self.assertEqual(resp.status_code, 400)


OTHER_GUILD = "444444444444444444"
OTHER_CHANNEL = "777777777777777777"


class GuildFilterTest(unittest.TestCase):
    def test_only_ranking_guild_rows_enter(self):
        rows = best_ledger.build_rows([
            entry(image="top.png"),
            entry(image="other.png", guild=OTHER_GUILD,
                  channel=OTHER_CHANNEL),
            # guild_id 欠落でもリザルトチャンネル一致なら入る
            # （ギルドが補完され、同一キーなら自己ベスト1行に統合）
            entry(image="legacy.png", guild=None, user=OTHER),
            # guild_id 欠落でチャンネルも違うものは入らない
            entry(image="legacy-other.png", guild=None,
                  channel=OTHER_CHANNEL),
        ], SONG_TABLE, SONG_IDS, ranking_guilds=[
            {"guild_id": GUILD, "result_channel_id": CHANNEL}])
        self.assertEqual(
            sorted(r["image_name"] for r in rows),
            ["legacy.png", "top.png"])

    def test_empty_allowlist_keeps_nothing(self):
        rows = best_ledger.build_rows(
            [entry()], SONG_TABLE, SONG_IDS, ranking_guilds=[])
        self.assertEqual(rows, [])

    def test_normalize_ranking_guilds_validation(self):
        self.assertIsNone(best_ledger.normalize_ranking_guilds("x"))
        self.assertIsNone(best_ledger.normalize_ranking_guilds(
            [{"guild_id": "x"}]))
        self.assertIsNone(best_ledger.normalize_ranking_guilds(
            [{"guild_id": GUILD}, {"guild_id": GUILD}]))
        self.assertEqual(
            best_ledger.normalize_ranking_guilds(
                [{"guild_id": GUILD, "result_channel_id": CHANNEL}]),
            [{"guild_id": GUILD, "result_channel_id": CHANNEL}])


OLD_CHANNEL = "888888888888888888"


class ChannelGuildResolutionTest(unittest.TestCase):
    """旧チャンネル分の取り込み（チャンネル→ギルド解決キャッシュ）。"""

    def build(self, entries, channel_guilds=None, stats=None):
        return best_ledger.build_rows(
            entries, SONG_TABLE, SONG_IDS,
            ranking_guilds=[
                {"guild_id": GUILD, "result_channel_id": CHANNEL}],
            channel_guilds=channel_guilds, stats=stats)

    def test_old_channel_record_enters_when_channel_resolved(self):
        # ギルド欠落・旧チャンネル・投稿者あり（キャッシュ済み想定）
        stats = {}
        rows = self.build(
            [entry(image="old.png", guild=None, channel=OLD_CHANNEL)],
            channel_guilds={OLD_CHANNEL: GUILD}, stats=stats)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["guild_id"], GUILD)
        self.assertEqual(rows[0]["channel_id"], OLD_CHANNEL)
        self.assertEqual(stats, {
            "missing_attribution": 0, "unknown_author": 0,
            "unknown_guild": 0, "other_guild": 0})

    def test_other_guild_old_channel_does_not_enter(self):
        stats = {}
        rows = self.build(
            [entry(image="old.png", guild=None, channel=OLD_CHANNEL)],
            channel_guilds={OLD_CHANNEL: OTHER_GUILD}, stats=stats)
        self.assertEqual(rows, [])
        self.assertEqual(stats["other_guild"], 1)

    def test_unresolved_channel_does_not_enter(self):
        stats = {}
        rows = self.build(
            [entry(image="old.png", guild=None, channel=OLD_CHANNEL)],
            channel_guilds={}, stats=stats)
        self.assertEqual(rows, [])
        self.assertEqual(stats["unknown_guild"], 1)

    def test_unknown_author_counted_in_stats(self):
        stats = {}
        rows = self.build(
            [entry(image="noauthor.png", user=None, guild=None,
                   channel=OLD_CHANNEL)],
            channel_guilds={OLD_CHANNEL: GUILD}, stats=stats)
        self.assertEqual(rows, [])
        self.assertEqual(stats["unknown_author"], 1)

    def test_attribution_targets(self):
        targets = best_ledger.attribution_targets([
            # 投稿者不明・旧チャンネル → author対象（ギルドも一緒に分かる）
            entry(image="a.png", user=None, guild=None,
                  channel=OLD_CHANNEL),
            # 投稿者あり・ギルド不明・旧チャンネル → channel対象
            entry(image="b.png", guild=None, channel=OLD_CHANNEL),
            # 他ギルド確定 → 対象外
            entry(image="c.png", user=None, guild=OTHER_GUILD,
                  channel=OTHER_CHANNEL),
            # 解決済みチャンネルが他ギルド → 対象外
            entry(image="d.png", user=None, guild=None,
                  channel=OTHER_CHANNEL),
            # 対象条件を満たさない → 対象外
            entry(image="e.png", user=None, kind="multi"),
            entry(image="f.png", user=None, bot="mini"),
        ], SONG_TABLE, ranking_guilds=[
            {"guild_id": GUILD, "result_channel_id": CHANNEL}],
            channel_guilds={OTHER_CHANNEL: OTHER_GUILD})
        self.assertEqual(targets["author"], [(OLD_CHANNEL, "899")])
        self.assertEqual(targets["channel"], [OLD_CHANNEL])


class DiscordApiResolutionTest(unittest.TestCase):
    def setUp(self):
        self.original_request = discord_api._request
        self.calls = []

    def tearDown(self):
        discord_api._request = self.original_request

    def stub(self, responses):
        def fake(method, url, headers=None, data=None, timeout=10):
            self.calls.append(url)
            return responses.pop(0)
        discord_api._request = fake

    def test_fetch_channel_guild(self):
        self.stub([(200, {"guild_id": GUILD})])
        self.assertEqual(
            discord_api.fetch_channel_guild(OLD_CHANNEL, ["t"]),
            (GUILD, True))
        # DM等でギルドなしも確定
        self.stub([(200, {"type": 1})])
        self.assertEqual(
            discord_api.fetch_channel_guild(OLD_CHANNEL, ["t"]),
            (None, True))
        # 全トークン404＝削除済みチャンネルで確定
        self.stub([(404, {"code": 10003}), (404, {"code": 10003})])
        self.assertEqual(
            discord_api.fetch_channel_guild(OLD_CHANNEL, ["a", "b"]),
            (None, True))
        # 403は一時的失敗（再試行可）
        self.stub([(403, {"code": 50001})])
        self.assertEqual(
            discord_api.fetch_channel_guild(OLD_CHANNEL, ["t"]),
            (None, False))

    def test_fetch_message_author_detailed_definitive(self):
        # 削除済みメッセージは確定した否定
        self.stub([(404, {"code": 10008}), (404, {"code": 10008})])
        result, definitive = discord_api.fetch_message_author_detailed(
            OLD_CHANNEL, "900", ["a", "b"])
        self.assertIsNone(result)
        self.assertTrue(definitive)
        # 5xxは一時的失敗
        self.stub([(500, None)])
        result, definitive = discord_api.fetch_message_author_detailed(
            OLD_CHANNEL, "900", ["t"])
        self.assertIsNone(result)
        self.assertFalse(definitive)
        # 成功時は投稿者とギルドが返る
        self.stub([(200, {
            "guild_id": GUILD,
            "author": {"id": USER},
            "timestamp": NOW.isoformat(),
        })])
        result, definitive = discord_api.fetch_message_author_detailed(
            OLD_CHANNEL, "900", ["t"])
        self.assertEqual(result["author_id"], USER)
        self.assertEqual(result["guild_id"], GUILD)
        self.assertTrue(definitive)


class AttributionCacheStoreTest(unittest.TestCase):
    def test_channel_guild_and_author_definitive_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.set_channel_guild_cache(OLD_CHANNEL, GUILD, True,
                                          definitive=True)
            store.set_channel_guild_cache(OTHER_CHANNEL, None, False,
                                          definitive=True)
            cache = store.get_channel_guild_cache_map()
            self.assertEqual(cache[OLD_CHANNEL]["guild_id"], GUILD)
            self.assertEqual(cache[OLD_CHANNEL]["found"], 1)
            self.assertEqual(cache[OTHER_CHANNEL]["found"], 0)
            self.assertEqual(cache[OTHER_CHANNEL]["definitive"], 1)
            store.set_author_cache(
                OLD_CHANNEL, "900", None, None, None, False,
                definitive=True)
            row = store.get_author_cache(OLD_CHANNEL, "900")
            self.assertEqual(row["found"], 0)
            self.assertEqual(row["definitive"], 1)


class DirectoryTest(unittest.TestCase):
    def test_member_sync_marks_departed_and_keeps_rows(self):
        directory = best_ledger.empty_directory()
        members = best_ledger.normalize_members([
            {"user_id": USER, "display_name": "わも",
             "username": "wamom"},
            {"user_id": OTHER, "display_name": "ゲスト",
             "username": "guest"},
        ])
        present, departed = best_ledger.apply_member_sync(
            directory, GUILD, members, now=NOW)
        self.assertEqual((present, departed), (2, 0))
        self.assertEqual(
            best_ledger.resolve_display(directory, GUILD, USER),
            ("わも", True))
        # 次回同期で OTHER が消えたら脱退扱い（行は残る）
        members = best_ledger.normalize_members([
            {"user_id": USER, "display_name": "わも2",
             "username": "wamom"}])
        present, departed = best_ledger.apply_member_sync(
            directory, GUILD, members, now=NOW + timedelta(days=1))
        self.assertEqual((present, departed), (1, 1))
        self.assertEqual(
            best_ledger.resolve_display(directory, GUILD, USER),
            ("わも2", True))
        name, present_flag = best_ledger.resolve_display(
            directory, GUILD, OTHER)
        self.assertFalse(present_flag)
        self.assertEqual(name, best_ledger.fallback_display_name(OTHER))
        stored = directory["guilds"][GUILD]["members"][OTHER]
        self.assertFalse(stored["present"])
        self.assertEqual(stored["display_name"], "ゲスト")

    def test_fallback_name_is_stable_and_hashed(self):
        name = best_ledger.fallback_display_name(USER)
        self.assertEqual(name, best_ledger.fallback_display_name(USER))
        self.assertTrue(name.startswith("セカイの住人#"))
        suffix = name.split("#", 1)[1]
        self.assertEqual(len(suffix), 4)
        # ID末尾そのままではない
        self.assertNotEqual(suffix, USER[-4:])
        self.assertNotEqual(
            name, best_ledger.fallback_display_name(OTHER))
        # ディレクトリに無いユーザーも同じ表示
        self.assertEqual(
            best_ledger.resolve_display(
                best_ledger.empty_directory(), GUILD, USER),
            (name, False))

    def test_normalize_members_rejects_empty_and_invalid(self):
        self.assertIsNone(best_ledger.normalize_members([]))
        self.assertIsNone(best_ledger.normalize_members(
            [{"user_id": "x"}]))
        self.assertIsNone(best_ledger.normalize_members(
            [{"user_id": USER, "display_name": "x" * 101}]))


if __name__ == "__main__":
    unittest.main()
