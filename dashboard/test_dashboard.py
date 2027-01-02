"""ダッシュボードの単体テスト。Discord OAuth と SEKAI rec 実送信はモック。"""
import base64
import io
import json
import re
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from cryptography.fernet import Fernet

import entries as entries_mod
import sekai_rec
from app import create_app, derive_internal_secret
from store import Store, TokenCipher

NOW = datetime.now(timezone.utc)
USER = "111111111111111111"
OTHER = "222222222222222222"


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def player(title="ジェヘナ", difficulty="APPEND", level=31,
           counts=(1614, 19, 0, 0, 0), name=None):
    p = {
        "song_title": title,
        "song_difficulty": difficulty,
        "song_level": level,
        "perfect": counts[0], "great": counts[1], "good": counts[2],
        "bad": counts[3], "miss": counts[4],
    }
    if name:
        p["name"] = name
    return p


def new_player(title="Calc.", difficulty="MASTER",
               counts=(1290, 5, 0, 0, 0), name=None, disconnected=False):
    """新形式の予測／card-state 行（song_level なし、難易度は行ごと）。"""
    p = {
        "song_title": title,
        "song_difficulty": difficulty,
        "perfect": counts[0], "great": counts[1], "good": counts[2],
        "bad": counts[3], "miss": counts[4],
    }
    if name:
        p["name"] = name
    if disconnected:
        p["disconnected"] = True
    return p


# マスターデータ表のフィクスチャ（Calc. は MASTER 合計1295 / EXPERT 合計1126）
SONG_TABLE = {
    ("ジェヘナ", "APPEND"): {"level": 31, "total_notes": 1633},
    ("テトリス", "APPEND"): {"level": 29, "total_notes": 938},
    ("Calc.", "MASTER"): {"level": 32, "total_notes": 1295},
    ("Calc.", "EXPERT"): {"level": 28, "total_notes": 1126},
}


class SekaiRecTest(unittest.TestCase):
    def test_build_full_text(self):
        text = sekai_rec.build_full_text(
            "ジェヘナ", "APPEND", 31,
            {"perfect": 1614, "great": 19, "good": 0, "bad": 0, "miss": 0})
        self.assertEqual(
            text,
            "ジェヘナ\nAPPEND\n楽曲LV.APD31\nPERFECT\nGREAT\nGOOD\nBAD\nMISS\n"
            "1614\n0019\n0000\n0000\n0000")

    def test_build_full_text_without_level(self):
        text = sekai_rec.build_full_text(
            "テトリス", "MASTER", None,
            {"perfect": 1, "great": 2, "good": 3, "bad": 4, "miss": 5})
        self.assertEqual(
            text,
            "テトリス\nMASTER\nPERFECT\nGREAT\nGOOD\nBAD\nMISS\n"
            "0001\n0002\n0003\n0004\n0005")

    def test_build_full_text_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            sekai_rec.build_full_text("", "MASTER", 30, {"perfect": 1})
        with self.assertRaises(ValueError):
            sekai_rec.build_full_text(
                "曲", "MASTER", 30,
                {"perfect": -1, "great": 0, "good": 0, "bad": 0, "miss": 0})

    def test_result_success_saved_false_is_ok(self):
        result = sekai_rec.SekaiRecResult(200, {
            "error": "false", "saved": False,
            "parsed": {"songTitle": "ジェヘナ", "difficulty": "append",
                       "judgments": {"PERFECT": 1614, "GREAT": 19,
                                     "GOOD": 0, "BAD": 0, "MISS": 0}},
        })
        self.assertTrue(result.ok)
        self.assertFalse(result.saved)
        self.assertEqual(result.verify_against(
            "ジェヘナ", "APPEND",
            {"perfect": 1614, "great": 19, "good": 0, "bad": 0, "miss": 0}), [])

    def test_result_error_and_mismatch(self):
        result = sekai_rec.SekaiRecResult(422, {
            "error": "judgments_invalid",
            "parsed": {"songTitle": "テトリス", "difficulty": "append",
                       "judgments": {"PERFECT": 1068, "GREAT": 1068,
                                     "GOOD": "不明", "BAD": 931, "MISS": 931}},
        })
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "judgments_invalid")
        problems = result.verify_against(
            "テトリス", "APPEND",
            {"perfect": 931, "great": 7, "good": 0, "bad": 0, "miss": 0})
        self.assertTrue(any("PERFECT" in p for p in problems))


class StoreTest(unittest.TestCase):
    def test_token_encryption_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cipher = TokenCipher(Fernet.generate_key().decode())
            store = Store(Path(tmp) / "db.sqlite3", cipher=cipher)
            store.set_token(USER, "secret-token")
            self.assertTrue(store.has_token(USER))
            self.assertEqual(store.get_token(USER), "secret-token")
            raw = (Path(tmp) / "db.sqlite3").read_bytes()
            self.assertNotIn(b"secret-token", raw)
            store.delete_token(USER)
            self.assertFalse(store.has_token(USER))

    def test_token_without_key_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3", cipher=TokenCipher(""))
            self.assertFalse(store.cipher.available)
            with self.assertRaises(RuntimeError):
                store.set_token(USER, "x")


class EntriesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.images = root / "images"
        self.cards = root / "card-states"
        self.images.mkdir()
        self.cards.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write_image(self, name, prediction, label=None):
        (self.images / name).write_bytes(b"\x89PNG dummy")
        (self.images / (name + ".ocr.json")).write_text(
            json.dumps(prediction, ensure_ascii=False), encoding="utf-8")
        if label:
            (self.images / (name + ".json")).write_text(
                json.dumps(label, ensure_ascii=False), encoding="utf-8")

    def test_load_and_dedupe_and_expand(self):
        # 1人分（画像＋カード状態の両方ある → 1件にまとまる）
        self.write_image("a.png", {
            "recognized_at": iso(NOW),
            "results": [player()],
            "discord": {"channel_id": "10", "message_id": "20",
                        "original_message_id": "19", "author_id": USER,
                        "posted_at": iso(NOW), "format": "single-card"},
        })
        (self.cards / "20.json").write_text(json.dumps({
            "type": "single", "players": [player()], "channel_id": "10",
            "created_at": iso(NOW)}), encoding="utf-8")
        # チーム（カード状態のみ）
        (self.cards / "30.json").write_text(json.dumps({
            "type": "team", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [player(name="Alice"), player(name="Bob",
                        counts=(1600, 30, 3, 0, 0))]}), encoding="utf-8")
        # メドレー（カード状態のみ → 曲ごとに展開）
        (self.cards / "40.json").write_text(json.dumps({
            "type": "medley", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [player(), player(title="テトリス", level=29,
                        counts=(931, 7, 0, 0, 0))]}), encoding="utf-8")

        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        kinds = sorted((e["key"], e["kind"]) for e in loaded)
        self.assertEqual(kinds, [
            ("card:30", "multi"),
            ("card:40:0", "medley"),
            ("card:40:1", "medley"),
            ("img:a.png", "solo"),
        ])
        team = next(e for e in loaded if e["key"] == "card:30")
        self.assertEqual([p["name"] for p in team["players"]], ["Alice", "Bob"])
        # 難易度・レベルはプレイヤーごと。エントリ直下には無い
        for entry in loaded:
            self.assertNotIn("difficulty", entry)
            self.assertNotIn("level", entry)
        self.assertEqual(
            [(p["difficulty"], p["level"]) for p in team["players"]],
            [("APPEND", 31), ("APPEND", 31)])
        medley = [e for e in loaded if e["kind"] == "medley"]
        self.assertEqual(
            [(e["players"][0]["difficulty"], e["players"][0]["level"])
             for e in sorted(medley, key=lambda e: e["key"])],
            [("APPEND", 31), ("APPEND", 29)])

    def test_label_overrides_prediction(self):
        self.write_image("b.png", {
            "recognized_at": iso(NOW),
            "results": [player(counts=(1600, 30, 3, 0, 0))],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "single-card"},
        }, label={
            "image": "b.png", "song_title": "ジェヘナ", "difficulty": "APPEND",
            "level": "31", "source": "manual",
            "players": [{"perfect": 1614, "great": 19, "good": 0,
                         "bad": 0, "miss": 0}],
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        self.assertEqual(loaded[0]["players"][0]["perfect"], 1614)
        self.assertTrue(loaded[0]["has_label"])
        # 旧ラベル1人: トップ難易度がそのプレイヤーへ、level はマスター由来
        self.assertEqual(loaded[0]["players"][0]["difficulty"], "APPEND")
        self.assertEqual(loaded[0]["players"][0]["level"], 31)

    def test_medley_pending_label_becomes_medley_entry(self):
        # メドレーで反応しなかった画像（medley_pending）を手入力すると、
        # 同じ投稿記録を持つメドレーエントリとして集計対象になる。
        # 難易度不明のまま返り、bot 側の集計で判定合計から確定する
        self.write_image("pending.png", {
            "recognized_at": iso(NOW),
            "results": [],
            "discord": {"channel_id": "10", "message_id": "70",
                        "original_message_id": "69", "author_id": USER,
                        "guild_id": "555", "posted_at": iso(NOW),
                        "format": "medley-card", "attachment_index": 1,
                        "medley_pending": True},
        }, label={
            "image": "pending.png", "song_title": "Calc.",
            "source": "manual",
            "players": [{"difficulty": None, "perfect": 1290, "great": 5,
                         "good": 0, "bad": 0, "miss": 0}],
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        self.assertEqual(len(loaded), 1)
        entry = loaded[0]
        self.assertEqual(entry["kind"], "medley")
        self.assertEqual(entry["song_title"], "Calc.")
        self.assertIsNone(entry["players"][0]["difficulty"])
        self.assertEqual(entry["discord_records"][0]["channel_id"], "10")
        self.assertEqual(entry["discord_records"][0]["author_id"], USER)

    def test_backfill_sidecar_attribution(self):
        # バックフィル分の由来情報は backfill（camelCase）に入る。
        # 投稿者・チャンネル・投稿時刻として読み取る
        self.write_image("backfill.png", {
            "recognized_at": iso(NOW),
            "results": [new_player()],
            "backfill": {
                "channelId": "888", "messageId": "900",
                "attachmentId": "901", "authorId": USER,
                "postedAt": "2025-06-01T00:00:00+00:00"},
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        self.assertEqual(len(loaded), 1)
        entry = loaded[0]
        self.assertEqual(entry["author_id"], USER)
        self.assertEqual(entry["channel_id"], "888")
        self.assertEqual(entry["message_id"], "900")
        self.assertEqual(entry["original_message_id"], "900")
        self.assertEqual(
            entry["posted_at"].isoformat(), "2025-06-01T00:00:00+00:00")
        record = entry["discord_records"][0]
        self.assertEqual(record["channel_id"], "888")
        self.assertEqual(record["author_id"], USER)
        self.assertIsNone(record["guild_id"])

    def test_new_label_per_player_difficulty(self):
        self.write_image("new-label.png", {
            "recognized_at": iso(NOW),
            "results": [new_player(name="Alice"),
                        new_player(difficulty="EXPERT",
                                   counts=(1120, 6, 0, 0, 0), name="Bob"),
                        new_player(difficulty=None, counts=(0, 0, 0, 0, 0),
                                   name="Carol", disconnected=True)],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "team-card"},
        }, label={
            "image": "new-label.png", "song_title": "Calc.",
            "source": "manual",
            "players": [
                {"difficulty": "MASTER", "perfect": 1290, "great": 5,
                 "good": 0, "bad": 0, "miss": 0},
                {"difficulty": "EXPERT", "perfect": 1120, "great": 6,
                 "good": 0, "bad": 0, "miss": 0},
                {"difficulty": None, "perfect": 0, "great": 0,
                 "good": 0, "bad": 0, "miss": 0},
            ],
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        players = loaded[0]["players"]
        self.assertEqual([p["difficulty"] for p in players],
                         ["MASTER", "EXPERT", None])
        self.assertEqual([p["level"] for p in players], [32, 28, None])
        self.assertEqual([p["name"] for p in players],
                         ["Alice", "Bob", "Carol"])
        self.assertTrue(players[2]["disconnected"])

    def test_old_label_multi_infers_only_unique(self):
        # 旧ラベル複数人: トップ難易度は配らず、逆引きできた人だけ埋める
        self.write_image("old-label.png", {
            "recognized_at": iso(NOW),
            "results": [player(title="Calc.", difficulty="MASTER", level=32,
                               counts=(1290, 5, 0, 0, 0)),
                        player(title="Calc.", difficulty="MASTER", level=32,
                               counts=(1120, 6, 0, 0, 0)),
                        player(title="Calc.", difficulty="MASTER", level=32,
                               counts=(990, 9, 0, 0, 0))],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "team-card"},
        }, label={
            "image": "old-label.png", "song_title": "Calc.",
            "difficulty": "MASTER", "level": "32", "source": "manual",
            "players": [
                {"perfect": 1290, "great": 5, "good": 0, "bad": 0, "miss": 0},
                {"perfect": 1120, "great": 6, "good": 0, "bad": 0, "miss": 0},
                {"perfect": 990, "great": 9, "good": 0, "bad": 0, "miss": 0},
            ],
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        players = loaded[0]["players"]
        self.assertEqual([p["difficulty"] for p in players],
                         ["MASTER", "EXPERT", None])
        self.assertEqual([p["level"] for p in players], [32, 28, None])

    def test_old_prediction_multi_inference_and_fallback(self):
        # 旧予測マルチ: 難易度は全員 MASTER にコピーされている。
        # 合計から逆引きできた行はそれを採用し、できない行は予測値を
        # 残し、切断・全0は None。
        disconnected = player(title="Calc.", difficulty="MASTER", level=32,
                              counts=(0, 0, 0, 0, 0), name="Carol")
        disconnected["disconnected"] = True
        self.write_image("old-pred.png", {
            "recognized_at": iso(NOW),
            "results": [
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(1290, 5, 0, 0, 0), name="Alice"),
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(1120, 6, 0, 0, 0), name="Bob"),
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(990, 9, 0, 0, 0), name="Dave"),
                disconnected,
            ],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "team-card"},
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        players = loaded[0]["players"]
        self.assertEqual([p["difficulty"] for p in players],
                         ["MASTER", "EXPERT", "MASTER", None])
        self.assertEqual([p["level"] for p in players], [32, 28, 32, None])

    def test_new_prediction_trusts_per_player_difficulty(self):
        # 新予測（song_level なし）は行ごとの難易度をそのまま信頼する。
        # 合計が別難易度に一致しても上書きせず、None は None のまま。
        # 切断行は難易度が入っていても None。
        self.write_image("new-pred.png", {
            "recognized_at": iso(NOW),
            "results": [
                new_player(difficulty="EXPERT", counts=(1290, 5, 0, 0, 0)),
                new_player(difficulty=None, counts=(1120, 6, 0, 0, 0)),
                new_player(difficulty="MASTER", counts=(0, 0, 0, 0, 0),
                           disconnected=True),
            ],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "team-card"},
        })
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        players = loaded[0]["players"]
        self.assertEqual([p["difficulty"] for p in players],
                         ["EXPERT", None, None])
        self.assertEqual([p["level"] for p in players], [28, None, None])

    def test_old_card_state_team_inference_and_master_level(self):
        # 旧card-state team: song_level は捨て、個別逆引き＋マスター由来
        # レベル。マスターに無い曲は level None。
        (self.cards / "60.json").write_text(json.dumps({
            "type": "team", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(1290, 5, 0, 0, 0), name="Alice"),
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(1120, 6, 0, 0, 0), name="Bob"),
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(0, 0, 0, 0, 0), name="Carol"),
            ]}, ensure_ascii=False), encoding="utf-8")
        (self.cards / "61.json").write_text(json.dumps({
            "type": "single", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [player(title="未知の曲", difficulty="MASTER",
                               level=99, counts=(100, 2, 0, 0, 0))]},
            ensure_ascii=False), encoding="utf-8")
        loaded = entries_mod.load_entries(
            self.images, self.cards, song_table=SONG_TABLE)
        team = next(e for e in loaded if e["key"] == "card:60")
        self.assertEqual([p["difficulty"] for p in team["players"]],
                         ["MASTER", "EXPERT", None])
        self.assertEqual([p["level"] for p in team["players"]],
                         [32, 28, None])
        single = next(e for e in loaded if e["key"] == "card:61")
        self.assertEqual(single["players"][0]["difficulty"], "MASTER")
        self.assertIsNone(single["players"][0]["level"])

    def test_load_without_song_table(self):
        # マスターが読めない場合: 逆引き・level 付与なしでも読める。
        # 旧ラベル1人のトップ難易度だけは引き継ぐ。
        self.write_image("solo.png", {
            "recognized_at": iso(NOW), "results": [player()],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "single-card"},
        }, label={
            "image": "solo.png", "song_title": "ジェヘナ",
            "difficulty": "APPEND", "level": "31", "source": "manual",
            "players": [{"perfect": 1614, "great": 19, "good": 0,
                         "bad": 0, "miss": 0}],
        })
        self.write_image("multi.png", {
            "recognized_at": iso(NOW),
            "results": [player(title="Calc.", difficulty="MASTER", level=32,
                               counts=(1290, 5, 0, 0, 0)),
                        player(title="Calc.", difficulty="MASTER", level=32,
                               counts=(1120, 6, 0, 0, 0))],
            "discord": {"author_id": USER, "posted_at": iso(NOW),
                        "format": "team-card"},
        }, label={
            "image": "multi.png", "song_title": "Calc.",
            "difficulty": "MASTER", "level": "32", "source": "manual",
            "players": [
                {"perfect": 1290, "great": 5, "good": 0, "bad": 0, "miss": 0},
                {"perfect": 1120, "great": 6, "good": 0, "bad": 0, "miss": 0},
            ],
        })
        loaded = entries_mod.load_entries(self.images, self.cards)
        solo = next(e for e in loaded if e["key"] == "img:solo.png")
        self.assertEqual(solo["players"][0]["difficulty"], "APPEND")
        self.assertIsNone(solo["players"][0]["level"])
        multi = next(e for e in loaded if e["key"] == "img:multi.png")
        self.assertEqual([p["difficulty"] for p in multi["players"]],
                         [None, None])

    def test_apply_corrected_old_and_new(self):
        entry = {"song_title": "Calc.", "players": [
            {"name": "Alice", "difficulty": "MASTER", "level": 32,
             "perfect": 1, "great": 0, "good": 0, "bad": 0, "miss": 0,
             "name_image_base64": "crop", "disconnected": False},
            {"name": "Bob", "difficulty": "MASTER", "level": 32,
             "perfect": 1, "great": 0, "good": 0, "bad": 0, "miss": 0,
             "name_image_base64": None, "disconnected": False},
        ]}
        # 旧corrected複数人: トップ難易度は配らず逆引き、level は捨てる
        entries_mod.apply_corrected(entry, {
            "song_title": "Calc.", "difficulty": "MASTER", "level": "99",
            "players": [
                {"name": "Alice", "perfect": 1290, "great": 5, "good": 0,
                 "bad": 0, "miss": 0},
                {"name": "Bob", "perfect": 1120, "great": 6, "good": 0,
                 "bad": 0, "miss": 0},
            ]}, song_table=SONG_TABLE)
        self.assertEqual([p["difficulty"] for p in entry["players"]],
                         ["MASTER", "EXPERT"])
        self.assertEqual([p["level"] for p in entry["players"]], [32, 28])
        self.assertEqual(entry["players"][0]["name_image_base64"], "crop")
        # 新corrected: 行ごとの難易度（None 可）をそのまま使う
        entries_mod.apply_corrected(entry, {
            "song_title": "Calc.",
            "players": [
                {"name": "Alice", "difficulty": None, "perfect": 1290,
                 "great": 5, "good": 0, "bad": 0, "miss": 0},
                {"name": "Bob", "difficulty": "EXPERT", "perfect": 1120,
                 "great": 6, "good": 0, "bad": 0, "miss": 0},
            ]}, song_table=SONG_TABLE)
        self.assertEqual([p["difficulty"] for p in entry["players"]],
                         [None, "EXPERT"])
        self.assertEqual([p["level"] for p in entry["players"]], [None, 28])

    def test_expiry(self):
        old = {"posted_at": NOW - timedelta(days=31)}
        fresh = {"posted_at": NOW - timedelta(days=29)}
        self.assertFalse(entries_mod.is_within_expiry(old, NOW))
        self.assertTrue(entries_mod.is_within_expiry(fresh, NOW))
        self.assertEqual(entries_mod.days_left(fresh, NOW), 1)


class DashboardFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.images = root / "images"
        self.discarded = root / "discarded"
        self.cards = root / "card-states"
        self.assets = root / "assets"
        for d in (self.images, self.discarded, self.cards, self.assets):
            d.mkdir(parents=True)
        (self.assets / "musics.json").write_text(json.dumps([
            {"id": 272, "title": "ジェヘナ"},
            {"id": 627, "title": "テトリス"},
            {"id": 9999, "title": "Calc."},
        ], ensure_ascii=False), encoding="utf-8")
        (self.assets / "musicDifficulties.json").write_text(json.dumps([
            {"musicId": 272, "musicDifficulty": "append",
             "playLevel": 31, "isPlus": True, "totalNoteCount": 1633},
            {"musicId": 627, "musicDifficulty": "append",
             "playLevel": 29, "totalNoteCount": 938},
            {"musicId": 9999, "musicDifficulty": "master",
             "playLevel": 32, "totalNoteCount": 1295},
            {"musicId": 9999, "musicDifficulty": "expert",
             "playLevel": 28, "totalNoteCount": 1126},
        ]), encoding="utf-8")
        self.sent = []
        self.saved = True
        self.app = create_app({
            "images_dir": self.images,
            "discarded_dir": self.discarded,
            "card_state_dir": self.cards,
            "assets_dir": self.assets,
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "labeling_app_url": "",
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "sekai_post": self.fake_post,
            "fetch_message_author": self.fake_fetch_author,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def fake_post(self, token, full_text, taken_at):
        self.sent.append({"token": token, "full_text": full_text,
                          "taken_at": taken_at})
        lines = full_text.split("\n")
        counts = [int(v) for v in lines[-5:]]
        return sekai_rec.SekaiRecResult(200, {
            "error": "false", "saved": self.saved,
            "parsed": {
                "songTitle": lines[0], "difficulty": lines[1].lower(),
                "judgments": dict(zip(
                    ["PERFECT", "GREAT", "GOOD", "BAD", "MISS"], counts)),
            },
        })

    def fake_fetch_author(self, channel_id, message_id, bot_tokens):
        if message_id == "900":
            return {"author_id": USER, "posted_at": iso(NOW),
                    "guild_id": "555"}
        return None

    def write_image(self, name, prediction):
        (self.images / name).write_bytes(b"\x89PNG dummy")
        (self.images / (name + ".ocr.json")).write_text(
            json.dumps(prediction, ensure_ascii=False), encoding="utf-8")

    def login(self, user_id=USER):
        self.client.get(f"/dev-login?user_id={user_id}")

    def csrf(self):
        html = self.client.get("/").get_data(as_text=True)
        m = re.search(r'name="csrf_token" value="([^"]+)"', html)
        return m.group(1) if m else ""

    def post(self, path, data=None):
        data = dict(data or {})
        data.setdefault("csrf_token", self.csrf())
        return self.client.post(path, data=data)

    def register_token(self):
        self.post("/token", {"token": "sekai-token-123"})

    def internal(self, method, path, body=None, secret="test-internal-secret"):
        headers = {"X-Internal-Secret": secret} if secret else {}
        if method == "GET":
            return self.client.get(path, headers=headers)
        return self.client.post(path, json=body or {}, headers=headers)

    def solo_entry(self, name="solo.png", author=USER, counts=(1614, 19, 0, 0, 0)):
        self.write_image(name, {
            "recognized_at": iso(NOW),
            "results": [player(counts=counts)],
            "discord": {"channel_id": "10", "message_id": "20",
                        "original_message_id": "19", "author_id": author,
                        "posted_at": iso(NOW), "format": "single-card"},
        })
        return f"img:{name}"

    def test_list_only_own_and_resolves_past_author(self):
        self.solo_entry()
        self.solo_entry("other.png", author=OTHER)
        # 投稿者未記録の過去分（Discord APIモックで特定できる）
        self.write_image("past.png", {
            "recognized_at": iso(NOW),
            "results": [player(title="テトリス", level=29,
                               counts=(931, 7, 0, 0, 0))],
            "discord": {"channel_id": "10", "message_id": "901",
                        "original_message_id": "900", "format": "single-card"},
        })
        self.login()
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("ジェヘナ", html)
        self.assertIn("テトリス", html)
        self.assertEqual(html.count("正しく認識できています"), 2)

    def test_confirm_and_send_saved_true_locks(self):
        key = self.solo_entry()
        self.login()
        self.register_token()
        resp = self.post(f"/entries/{key}/confirm-correct")
        self.assertIn("/confirm", resp.headers["Location"])
        page = self.client.get(f"/entries/{key}/confirm").get_data(as_text=True)
        self.assertIn("SEKAI recに送信しますか？", page)
        self.post(f"/entries/{key}/send", {"player_index": "0"})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["token"], "sekai-token-123")
        self.assertIn("1614\n0019", self.sent[0]["full_text"])
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("送信済み・記録更新", html)
        # saved=true 後は修正・再送できない
        self.post(f"/entries/{key}/correct", {
            "song_title": "ジェヘナ", "p0_difficulty": "APPEND",
            "p0_perfect": "1614", "p0_great": "19", "p0_good": "0",
            "p0_bad": "0", "p0_miss": "0"})
        self.post(f"/entries/{key}/send", {"player_index": "0"})
        self.assertEqual(len(self.sent), 1)

    def test_saved_false_allows_correction_and_resend(self):
        key = self.solo_entry()
        self.saved = False
        self.login()
        self.register_token()
        self.post(f"/entries/{key}/confirm-correct")
        self.post(f"/entries/{key}/send", {"player_index": "0"})
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("送信済み・更新なし", html)
        # 修正して再送できる
        self.post(f"/entries/{key}/correct", {
            "song_title": "ジェヘナ", "p0_difficulty": "APPEND",
            "p0_perfect": "1620", "p0_great": "13", "p0_good": "0",
            "p0_bad": "0", "p0_miss": "0"})
        self.saved = True
        self.post(f"/entries/{key}/send", {"player_index": "0"})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("1620\n0013", self.sent[1]["full_text"])
        # ラベルにも反映されている
        label = json.loads((self.images / "solo.png.json").read_text(
            encoding="utf-8"))
        self.assertEqual(label["players"][0]["perfect"], 1620)
        self.assertEqual(label["players"][0]["difficulty"], "APPEND")
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        self.assertEqual(label["source"], "manual")

    def test_multi_player_select(self):
        (self.cards / "30.json").write_text(json.dumps({
            "type": "team", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [player(name="Alice"),
                        player(name="Bob", counts=(1600, 30, 3, 0, 0))]}),
            encoding="utf-8")
        self.login()
        self.register_token()
        self.post("/entries/card:30/confirm-correct")
        page = self.client.get("/entries/card:30/confirm").get_data(as_text=True)
        self.assertIn("あなたはどれですか？", page)
        self.post("/entries/card:30/send", {"player_index": "1"})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("1600\n0030", self.sent[0]["full_text"])

    def test_not_result_moves_image(self):
        key = self.solo_entry()
        self.login()
        self.post(f"/entries/{key}/not-result")
        self.assertFalse((self.images / "solo.png").exists())
        self.assertTrue((self.discarded / "solo.png").exists())
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("正しく認識できています", html)

    def test_total_notes_mismatch_blocks_send(self):
        key = self.solo_entry(counts=(1600, 19, 0, 0, 0))  # 合計1619 != 1633
        self.login()
        self.register_token()
        self.post(f"/entries/{key}/confirm-correct")
        self.post(f"/entries/{key}/send", {"player_index": "0"})
        self.assertEqual(len(self.sent), 0)

    def test_internal_api_requires_secret(self):
        self.solo_entry()
        resp = self.internal("GET", f"/internal/registered?user_id={USER}",
                             secret="")
        self.assertEqual(resp.status_code, 403)
        resp = self.internal("GET", f"/internal/registered?user_id={USER}",
                             secret="wrong")
        self.assertEqual(resp.status_code, 403)
        resp = self.internal("POST", "/internal/send", {
            "user_id": USER, "message_id": "20",
            "entry_key": "img:solo.png", "player_index": 0}, secret="")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(len(self.sent), 0)

    def test_internal_registered_and_entries_by_message(self):
        self.solo_entry()
        resp = self.internal("GET", f"/internal/registered?user_id={USER}")
        self.assertEqual(resp.get_json(), {"registered": False})
        self.login()
        self.register_token()
        resp = self.internal("GET", f"/internal/registered?user_id={USER}")
        self.assertEqual(resp.get_json(), {"registered": True})
        # 投稿者本人にはエントリが返る
        resp = self.internal("POST", "/internal/entries/by-message", {
            "user_id": USER, "message_id": "20"})
        data = resp.get_json()
        self.assertEqual(data["author_id"], USER)
        self.assertTrue(data["has_token"])
        self.assertEqual(len(data["entries"]), 1)
        entry = data["entries"][0]
        self.assertEqual(entry["key"], "img:solo.png")
        self.assertEqual(entry["kind"], "solo")
        self.assertEqual(entry["players"][0]["perfect"], 1614)
        self.assertNotIn("difficulty", entry)
        self.assertNotIn("level", entry)
        self.assertEqual(entry["players"][0]["difficulty"], "APPEND")
        # isPlus 曲は表示用に「31+」文字列で返る
        self.assertEqual(entry["players"][0]["level"], "31+")
        self.assertFalse(entry["locked"])
        # 他人にはエントリ内容を返さない（author_id の照合用のみ）
        resp = self.internal("POST", "/internal/entries/by-message", {
            "user_id": OTHER, "message_id": "20"})
        data = resp.get_json()
        self.assertEqual(data["author_id"], USER)
        self.assertEqual(data["entries"], [])

    def test_internal_send_confirms_and_locks(self):
        self.solo_entry()
        self.login()
        self.register_token()
        # 未確定（pending）でも Discord 確認を確定扱いにして送れる
        resp = self.internal("POST", "/internal/send", {
            "user_id": USER, "message_id": "20",
            "entry_key": "img:solo.png", "player_index": 0})
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["saved"])
        self.assertTrue(data["locked"])
        self.assertEqual(len(self.sent), 1)
        # ラベルにも確定が反映されている
        label = json.loads((self.images / "solo.png.json").read_text(
            encoding="utf-8"))
        self.assertEqual(label["source"], "ocr-confirmed")
        self.assertEqual(label["players"][0]["difficulty"], "APPEND")
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        # saved=true 後は再送できない
        resp = self.internal("POST", "/internal/send", {
            "user_id": USER, "message_id": "20",
            "entry_key": "img:solo.png", "player_index": 0})
        data = resp.get_json()
        self.assertFalse(data["ok"])
        self.assertTrue(data["locked"])
        self.assertEqual(data["error_code"], "already_sent")
        self.assertEqual(len(self.sent), 1)
        # by-message でも locked が見える
        resp = self.internal("POST", "/internal/entries/by-message", {
            "user_id": USER, "message_id": "20"})
        self.assertTrue(resp.get_json()["entries"][0]["locked"])

    def test_internal_send_rejects_other_user_and_missing_token(self):
        self.solo_entry()
        # トークン未登録
        resp = self.internal("POST", "/internal/send", {
            "user_id": USER, "message_id": "20",
            "entry_key": "img:solo.png", "player_index": 0})
        data = resp.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_code"], "token_missing")
        # 他人は送れない
        self.login()
        self.register_token()
        resp = self.internal("POST", "/internal/send", {
            "user_id": OTHER, "message_id": "20",
            "entry_key": "img:solo.png", "player_index": 0})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["error_code"], "not_author")
        self.assertEqual(len(self.sent), 0)

    def test_internal_send_medley_entries_share_message(self):
        # メドレーは曲ごとの画像エントリが同じ message_id を共有する
        for name, title, level, counts in (
                ("m1.png", "ジェヘナ", 31, (1614, 19, 0, 0, 0)),
                ("m2.png", "テトリス", 29, (931, 7, 0, 0, 0))):
            self.write_image(name, {
                "recognized_at": iso(NOW),
                "results": [player(title=title, level=level, counts=counts)],
                "discord": {"channel_id": "10", "message_id": "50",
                            "original_message_id": "49", "author_id": USER,
                            "posted_at": iso(NOW), "format": "medley-card"},
            })
        self.login()
        self.register_token()
        resp = self.internal("POST", "/internal/entries/by-message", {
            "user_id": USER, "message_id": "50"})
        entries = resp.get_json()["entries"]
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e["kind"] == "medley" for e in entries))
        # 曲ごとに分けて送れる
        for entry in entries:
            resp = self.internal("POST", "/internal/send", {
                "user_id": USER, "message_id": "50",
                "entry_key": entry["key"], "player_index": 0})
            self.assertTrue(resp.get_json()["ok"])
        self.assertEqual(len(self.sent), 2)

    def test_internal_ranking_entries_filters_and_applies_correction(self):
        # 対象: 設定チャンネル・期間内・ソロ。修正で曲名が対象曲へ
        # 変わったものも含む。別チャンネルとマルチは含まない。
        self.write_image("rank1.png", {
            "recognized_at": iso(NOW),
            "results": [{**new_player(title="誤認識曲", difficulty="MASTER",
                                   counts=(1295, 0, 0, 0, 0)),
                         "chart_type": "custom",
                         "chart_type_reasons": ["difficulty_logo"],
                         "custom_chart_confirmed": True}],
            "discord": {"channel_id": "10", "message_id": "60",
                        "original_message_id": "59", "author_id": USER,
                        "guild_id": "555", "posted_at": iso(NOW),
                        "format": "single-card"},
            "discord_history": [{
                "channel_id": "10", "message_id": "58",
                "original_message_id": "57", "author_id": USER,
                "guild_id": "555",
                "posted_at": iso(NOW - timedelta(hours=1)),
            }],
        })
        store = self.app.config["STORE"]
        store.upsert_entry_state(
            "img:rank1.png", USER,
            corrected_json=json.dumps({
                "song_title": "Calc.",
                "chart_type": "official",
                "players": [{"difficulty": "MASTER", "perfect": 1290,
                             "great": 5, "good": 0, "bad": 0, "miss": 0}],
            }))
        self.write_image("rank-other-channel.png", {
            "recognized_at": iso(NOW),
            "results": [new_player()],
            "discord": {"channel_id": "99", "message_id": "61",
                        "original_message_id": "60", "author_id": USER,
                        "guild_id": "555", "posted_at": iso(NOW),
                        "format": "single-card"},
        })
        self.write_image("rank-multi.png", {
            "recognized_at": iso(NOW),
            "results": [new_player(), new_player()],
            "discord": {"channel_id": "10", "message_id": "62",
                        "original_message_id": "61", "author_id": USER,
                        "guild_id": "555", "posted_at": iso(NOW),
                        "format": "team-card"},
        })
        resp = self.internal("POST", "/internal/ranking-entries", {
            "guild_id": "555",
            "channel_id": "10",
            "song_title": "Calc.",
            "start_at": iso(NOW - timedelta(days=1)),
            "end_at": iso(NOW + timedelta(days=6)),
        })
        self.assertEqual(resp.status_code, 200)
        entries = resp.get_json()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["key"], "img:rank1.png")
        # 修正後の判定数が返る
        self.assertEqual(entries[0]["players"][0]["perfect"], 1290)
        # 手動でofficialへ変えてもマーカー確定は残る（ランキング除外用）
        self.assertEqual(entries[0]["chart_type"], "official")
        self.assertEqual(entries[0]["chart_type_auto"], "custom")
        self.assertTrue(entries[0]["custom_chart_confirmed"])
        self.assertEqual(
            entries[0]["chart_type_reasons"], ["difficulty_logo"])
        # 再投稿履歴も含めて投稿記録が返る
        self.assertEqual(len(entries[0]["records"]), 2)
        self.assertEqual(entries[0]["records"][0]["author_id"], USER)

    def test_derive_internal_secret(self):
        self.assertIsNone(derive_internal_secret({}))
        self.assertEqual(
            derive_internal_secret({"DASHBOARD_INTERNAL_SECRET": "explicit"}),
            "explicit")
        derived = derive_internal_secret(
            {"DASHBOARD_SESSION_SECRET": "session-secret"})
        self.assertTrue(derived)
        self.assertNotEqual(derived, "session-secret")
        # 同じセッション鍵からは同じ値（bot 側の導出と一致させる前提）
        self.assertEqual(derived, derive_internal_secret(
            {"DASHBOARD_SESSION_SECRET": "session-secret"}))

    def test_csrf_and_image_auth(self):
        key = self.solo_entry()
        self.login()
        resp = self.client.post("/token", data={"token": "x"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            self.client.get(f"/entries/{key}/image").status_code, 200)
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        self.login(OTHER)
        self.assertEqual(
            self.client.get(f"/entries/{key}/image").status_code, 404)


    def test_multi_name_crop_display_and_route(self):
        crop_b64 = base64.b64encode(b"\x89PNG name-crop").decode()
        p1 = player(name="ねこまんま", counts=(0, 0, 0, 0, 0))
        p1["name_image_base64"] = crop_b64
        p1["disconnected"] = True
        p2 = player(name="A(*≧ω≦)", counts=(1109, 17, 0, 0, 0))
        p2["name_image_base64"] = crop_b64
        (self.cards / "31.json").write_text(json.dumps({
            "type": "team", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [p1, p2]}, ensure_ascii=False), encoding="utf-8")
        self.login()
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("1人目 ねこまんま（切断）", html)
        self.assertIn("2人目 A(*≧ω≦)", html)
        self.assertIn("/entries/card:31/name-image/0", html)
        resp = self.client.get("/entries/card:31/name-image/1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/png")
        self.assertEqual(resp.data, b"\x89PNG name-crop")
        # 他人のエントリの切り抜きは見えない
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        self.login(OTHER)
        self.assertEqual(
            self.client.get("/entries/card:31/name-image/0").status_code, 404)
        # 内部APIにも名前・切り抜きが載る（bot の行選択用）
        resp = self.internal("POST", "/internal/entries/by-message",
                             {"user_id": USER, "message_id": "31"})
        players = resp.get_json()["entries"][0]["players"]
        self.assertEqual(players[0]["name"], "ねこまんま")
        self.assertTrue(players[0]["disconnected"])
        self.assertEqual(players[1]["name_image_base64"], crop_b64)

    def calc_multi_entry(self, name="calc.png"):
        """Calc. 旧予測マルチ（MASTER合計1295 / EXPERT合計1126 / 切断0）。

        旧予測なので難易度は全員 MASTER にコピーされている。
        """
        disconnected = player(title="Calc.", difficulty="MASTER", level=32,
                              counts=(0, 0, 0, 0, 0), name="Carol")
        disconnected["disconnected"] = True
        self.write_image(name, {
            "recognized_at": iso(NOW),
            "results": [
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(1290, 5, 0, 0, 0), name="Alice"),
                player(title="Calc.", difficulty="MASTER", level=32,
                       counts=(1120, 6, 0, 0, 0), name="Bob"),
                disconnected,
            ],
            "discord": {"channel_id": "10", "message_id": "70",
                        "original_message_id": "69", "author_id": USER,
                        "posted_at": iso(NOW), "format": "team-card"},
        })
        return f"img:{name}"

    def test_calc_multi_expert_row_send(self):
        key = self.calc_multi_entry()
        self.login()
        self.register_token()
        # 一覧は行ごとに難易度バッジ＋マスター由来レベル
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("MASTER Lv.32", html)
        self.assertIn("EXPERT Lv.28", html)
        self.assertIn("難易度不明", html)
        # 修正フォームは行ごとセレクト、レベル入力なし
        self.assertIn('name="p0_difficulty"', html)
        self.assertIn('name="p2_difficulty"', html)
        self.assertNotIn('name="difficulty"', html)
        self.assertNotIn('name="level"', html)
        # 内部APIも players[] に difficulty / level
        resp = self.internal("POST", "/internal/entries/by-message",
                             {"user_id": USER, "message_id": "70"})
        entry = resp.get_json()["entries"][0]
        self.assertNotIn("difficulty", entry)
        self.assertEqual(
            [(p["difficulty"], p["level"]) for p in entry["players"]],
            [("MASTER", 32), ("EXPERT", 28), (None, None)])
        self.assertTrue(entry["complete"])
        # 確定すると新形式ラベルが書かれる
        self.post(f"/entries/{key}/confirm-correct")
        label = json.loads((self.images / "calc.png.json").read_text(
            encoding="utf-8"))
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        self.assertEqual([p["difficulty"] for p in label["players"]],
                         ["MASTER", "EXPERT", None])
        page = self.client.get(f"/entries/{key}/confirm").get_data(
            as_text=True)
        self.assertIn("EXPERT Lv.28", page)
        self.assertIn("難易度不明（送信不可）", page)
        # EXPERT 行を選んで送信: EXPERT の楽曲Lv行・総ノーツ数1126で検証
        # （MASTER 基準なら合計1126≠1295 で止まるはず）
        self.post(f"/entries/{key}/send", {"player_index": "1"})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(
            self.sent[0]["full_text"],
            "Calc.\nEXPERT\n楽曲LV.28\nPERFECT\nGREAT\nGOOD\nBAD\nMISS\n"
            "1120\n0006\n0000\n0000\n0000")

    def test_calc_corrected_difficulty_total_mismatch_blocks(self):
        # EXPERT 行（合計1126）の難易度を MASTER に修正すると、
        # 総ノーツ数1295との不一致で送信が止まる（選択行基準の検証）
        key = self.calc_multi_entry()
        self.login()
        self.register_token()
        form = {"song_title": "Calc."}
        for i, (difficulty, counts) in enumerate((
                ("MASTER", (1290, 5, 0, 0, 0)),
                ("MASTER", (1120, 6, 0, 0, 0)),
                ("", (0, 0, 0, 0, 0)))):
            form[f"p{i}_difficulty"] = difficulty
            for k, v in zip(
                    ("perfect", "great", "good", "bad", "miss"), counts):
                form[f"p{i}_{k}"] = str(v)
        self.post(f"/entries/{key}/correct", form)
        # corrected は新形式で保存される
        state = self.app.config["STORE"].get_entry_state(key)
        corrected = state["corrected"]
        self.assertNotIn("difficulty", corrected)
        self.assertNotIn("level", corrected)
        self.assertEqual([p["difficulty"] for p in corrected["players"]],
                         ["MASTER", "MASTER", None])
        self.post(f"/entries/{key}/send", {"player_index": "1"})
        self.assertEqual(len(self.sent), 0)
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("総ノーツ数", html)

    def test_send_selected_difficulty_unknown_blocked(self):
        self.write_image("unknown-diff.png", {
            "recognized_at": iso(NOW),
            "results": [
                new_player(difficulty="MASTER", counts=(1290, 5, 0, 0, 0),
                           name="Alice"),
                new_player(difficulty=None, counts=(1120, 6, 0, 0, 0),
                           name="Bob"),
            ],
            "discord": {"channel_id": "10", "message_id": "71",
                        "original_message_id": "69", "author_id": USER,
                        "posted_at": iso(NOW), "format": "team-card"},
        })
        self.login()
        self.register_token()
        resp = self.internal("POST", "/internal/send", {
            "user_id": USER, "message_id": "71",
            "entry_key": "img:unknown-diff.png", "player_index": 1})
        data = resp.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error_code"], "difficulty_unknown")
        self.assertIn("修正", data["message"])
        self.assertEqual(len(self.sent), 0)
        # 難易度が分かっている行は送れる
        resp = self.internal("POST", "/internal/send", {
            "user_id": USER, "message_id": "71",
            "entry_key": "img:unknown-diff.png", "player_index": 0})
        self.assertTrue(resp.get_json()["ok"])
        self.assertIn("楽曲LV.32", self.sent[0]["full_text"])

    def test_send_without_master_level_omits_lv_line(self):
        # マスターに無い曲: レベル無し表示・楽曲Lv行なし送信
        self.write_image("unknown-song.png", {
            "recognized_at": iso(NOW),
            "results": [new_player(title="未知の曲", difficulty="MASTER",
                                   counts=(100, 2, 0, 0, 0))],
            "discord": {"channel_id": "10", "message_id": "72",
                        "original_message_id": "69", "author_id": USER,
                        "posted_at": iso(NOW), "format": "single-card"},
        })
        self.login()
        self.register_token()
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn(">MASTER</span>", html)
        self.assertNotIn("MASTER Lv.", html)
        self.post("/entries/img:unknown-song.png/confirm-correct")
        self.post("/entries/img:unknown-song.png/send",
                  {"player_index": "0"})
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("楽曲LV", self.sent[0]["full_text"])
        self.assertTrue(self.sent[0]["full_text"].startswith(
            "未知の曲\nMASTER\nPERFECT\n"))

    def test_old_corrected_read_solo_and_multi(self):
        key = self.solo_entry()
        store = self.app.config["STORE"]
        # 旧corrected（トップ difficulty/level 入り）。level は捨てて
        # マスター由来（31）で表示する
        store.upsert_entry_state(key, USER, status="confirmed",
                                 corrected_json=json.dumps({
                                     "song_title": "ジェヘナ",
                                     "difficulty": "APPEND", "level": "99",
                                     "players": [{
                                         "name": None, "perfect": 1614,
                                         "great": 19, "good": 0, "bad": 0,
                                         "miss": 0}]}, ensure_ascii=False))
        self.login()
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("APPEND Lv.31+", html)
        self.assertNotIn("Lv.99", html)
        resp = self.internal("POST", "/internal/entries/by-message",
                             {"user_id": USER, "message_id": "20"})
        player0 = resp.get_json()["entries"][0]["players"][0]
        self.assertEqual((player0["difficulty"], player0["level"]),
                         ("APPEND", "31+"))
        # 旧corrected複数人: トップ難易度は配らず逆引き
        calc_key = self.calc_multi_entry()
        store.upsert_entry_state(calc_key, USER, status="confirmed",
                                 corrected_json=json.dumps({
                                     "song_title": "Calc.",
                                     "difficulty": "MASTER", "level": "32",
                                     "players": [
                                         {"name": "Alice", "perfect": 1290,
                                          "great": 5, "good": 0, "bad": 0,
                                          "miss": 0},
                                         {"name": "Bob", "perfect": 1120,
                                          "great": 6, "good": 0, "bad": 0,
                                          "miss": 0},
                                         {"name": "Carol", "perfect": 0,
                                          "great": 0, "good": 0, "bad": 0,
                                          "miss": 0}]}, ensure_ascii=False))
        resp = self.internal("POST", "/internal/entries/by-message",
                             {"user_id": USER, "message_id": "70"})
        players = resp.get_json()["entries"][0]["players"]
        self.assertEqual([p["difficulty"] for p in players],
                         ["MASTER", "EXPERT", None])
        self.assertEqual([p["level"] for p in players], [32, 28, None])

    def test_write_label_five_players_via_labeling_api(self):
        # 5人マルチでも labeling-app API 経由で新形式ラベルを書く
        difficulties = ["MASTER", "EXPERT", "EXPERT", "MASTER", None]
        counts_list = [(1290, 5, 0, 0, 0), (1120, 6, 0, 0, 0),
                       (1120, 6, 0, 0, 0), (1290, 5, 0, 0, 0),
                       (0, 0, 0, 0, 0)]
        self.write_image("team5.png", {
            "recognized_at": iso(NOW),
            "results": [new_player(difficulty=d, counts=c,
                                   disconnected=d is None)
                        for d, c in zip(difficulties, counts_list)],
            "discord": {"channel_id": "10", "message_id": "73",
                        "original_message_id": "69", "author_id": USER,
                        "posted_at": iso(NOW), "format": "team-card"},
        })
        self.app = create_app({
            "images_dir": self.images,
            "discarded_dir": self.discarded,
            "card_state_dir": self.cards,
            "assets_dir": self.assets,
            "db_path": self.root / "dashboard" / "db.sqlite3",
            "api_keys_path": self.root / "api-keys.json",
            "labeling_app_url": "http://labeling-app:53750",
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "sekai_post": self.fake_post,
            "fetch_message_author": self.fake_fetch_author,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.login()
        form = {"song_title": "Calc."}
        for i, (difficulty, counts) in enumerate(
                zip(difficulties, counts_list)):
            form[f"p{i}_difficulty"] = difficulty or ""
            for k, v in zip(
                    ("perfect", "great", "good", "bad", "miss"), counts):
                form[f"p{i}_{k}"] = str(v)

        class FakeResponse:
            status = 200

            def read(self):
                return json.dumps(
                    {"ok": True, "discord_edit": "ok"}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse()) as mocked:
            self.post("/entries/img:team5.png/correct", form)
        self.assertEqual(mocked.call_count, 1)
        req = mocked.call_args[0][0]
        self.assertIn("/api/labels/team5.png", req.full_url)
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["song_title"], "Calc.")
        self.assertNotIn("difficulty", payload)
        self.assertNotIn("level", payload)
        self.assertEqual(len(payload["players"]), 5)
        self.assertEqual([p["difficulty"] for p in payload["players"]],
                         difficulties)
        # API 経由で書けたので直接書きフォールバックはしていない
        self.assertFalse((self.images / "team5.png.json").exists())

    def _recreate_app_with_labeling(self):
        self.app = create_app({
            "images_dir": self.images,
            "discarded_dir": self.discarded,
            "card_state_dir": self.cards,
            "assets_dir": self.assets,
            "db_path": self.root / "dashboard" / "db.sqlite3",
            "api_keys_path": self.root / "api-keys.json",
            "labeling_app_url": "http://labeling-app:53750",
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "sekai_post": self.fake_post,
            "fetch_message_author": self.fake_fetch_author,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.login()

    def test_correct_card_state_only_syncs_via_labeling(self):
        # 画像が無い card-state のみエントリの編集でも Discord 同期する
        (self.cards / "80.json").write_text(json.dumps({
            "type": "team", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "players": [
                new_player(difficulty="MASTER", counts=(1290, 5, 0, 0, 0),
                           name="Alice"),
                new_player(difficulty="EXPERT", counts=(1120, 6, 0, 0, 0),
                           name="Bob"),
            ]}), encoding="utf-8")
        self._recreate_app_with_labeling()
        calls = []

        class FakeResponse:
            status = 200

            def read(self):
                return json.dumps(
                    {"ok": True, "discord_edit": "ok"}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            return FakeResponse()

        form = {"song_title": "Calc."}
        for i, (difficulty, counts) in enumerate((
                ("MASTER", (1294, 1, 0, 0, 0)),
                ("EXPERT", (1100, 20, 6, 0, 0)))):
            form[f"p{i}_difficulty"] = difficulty
            for k, v in zip(
                    ("perfect", "great", "good", "bad", "miss"), counts):
                form[f"p{i}_{k}"] = str(v)
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.post("/entries/card:80/correct", form)
        self.assertEqual(len(calls), 1)
        self.assertIn("/api/sync-card-state/80", calls[0].full_url)
        payload = json.loads(calls[0].data.decode("utf-8"))
        self.assertEqual(payload["players"][0]["perfect"], 1294)
        self.assertEqual(
            [p["difficulty"] for p in payload["players"]],
            ["MASTER", "EXPERT"])
        # 同期結果が画面に出る
        page = self.client.get(
            "/entries/card:80/confirm").get_data(as_text=True)
        self.assertIn("Discordの表示も更新しました", page)

    def test_correct_sync_failure_is_shown(self):
        # ラベル経由も card-state 経由も失敗したら理由が画面に出る
        key = self.solo_entry()
        self._recreate_app_with_labeling()
        responses = iter([
            {"ok": True, "discord_edit": "skipped: 対象外"},
            {"ok": False, "discord_edit": "failed: HTTP 403: forbidden"},
        ])

        class FakeResponse:
            status = 200

            def __init__(self, body):
                self._body = json.dumps(body).encode()

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            return FakeResponse(next(responses))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.post(f"/entries/{key}/correct", {
                "song_title": "ジェヘナ", "p0_difficulty": "APPEND",
                "p0_perfect": "1620", "p0_great": "13", "p0_good": "0",
                "p0_bad": "0", "p0_miss": "0"})
        # ラベル同期 skipped → card-state 同期へフォールバックする
        self.assertEqual(len(calls), 2)
        self.assertIn("/api/labels/solo.png", calls[0])
        self.assertIn("/api/sync-card-state/20", calls[1])
        page = self.client.get(
            f"/entries/{key}/confirm").get_data(as_text=True)
        self.assertIn("Discordの表示は更新できていません", page)
        self.assertIn("HTTP 403", page)

    def test_correct_medley_card_state_passes_index(self):
        (self.cards / "90.json").write_text(json.dumps({
            "type": "medley", "channel_id": "10", "created_at": iso(NOW),
            "author_id": USER, "posted_at": iso(NOW),
            "image_names": ["a.png", "b.png"],
            "players": [
                new_player(title="曲A", difficulty="MASTER",
                           counts=(1000, 0, 0, 0, 0)),
                new_player(title="曲B", difficulty="EXPERT",
                           counts=(900, 10, 0, 0, 0)),
            ]}), encoding="utf-8")
        self._recreate_app_with_labeling()
        calls = []

        class FakeResponse:
            def __init__(self, status, body):
                self.status = status
                self._body = json.dumps(body).encode()

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            if "/api/labels/" in req.full_url:
                # 画像 b.png が無いので labeling-app は 404
                raise urllib.error.HTTPError(
                    req.full_url, 404, "not found", None,
                    io.BytesIO(b'{"error": "not found"}'))
            return FakeResponse(200, {"ok": True, "discord_edit": "ok"})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.post("/entries/card:90:1/correct", {
                "song_title": "曲B改", "p0_difficulty": "MASTER",
                "p0_perfect": "950", "p0_great": "2", "p0_good": "0",
                "p0_bad": "0", "p0_miss": "0"})
        self.assertEqual(len(calls), 2)
        self.assertIn("/api/labels/b.png", calls[0].full_url)
        self.assertIn("/api/sync-card-state/90", calls[1].full_url)
        payload = json.loads(calls[1].data.decode("utf-8"))
        self.assertEqual(payload["medley_index"], 1)
        self.assertEqual(payload["image_name"], "b.png")
        self.assertEqual(payload["song_title"], "曲B改")


class LabelingProxyTest(unittest.TestCase):
    """コミュニティ・ラベリング中継（ロール確認・CSRF・署名）のテスト。"""

    ROLE_ID = "1173971997798187018"
    OWNER = "999999999999999999"

    def setUp(self):
        import http.server
        import threading

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name in ("images", "discarded", "card-states", "assets"):
            (root / name).mkdir(parents=True)
        (root / "assets" / "musics.json").write_text("[]", encoding="utf-8")
        (root / "assets" / "musicDifficulties.json").write_text(
            "[]", encoding="utf-8")

        self.labeling_calls = []
        calls = self.labeling_calls

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                calls.append({
                    "method": self.command, "path": self.path,
                    "headers": dict(self.headers), "body": body,
                })
                payload = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle
            do_DELETE = _handle

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]

        self.member_roles = {}  # user_id -> roles list / None
        self.member_calls = []

        def fake_fetch_guild_member(guild_id, user_id, bot_tokens):
            self.member_calls.append((guild_id, user_id))
            roles = self.member_roles.get(user_id)
            if roles is None:
                return None
            return {"roles": roles}

        self.app = create_app({
            "images_dir": root / "images",
            "discarded_dir": root / "discarded",
            "card_state_dir": root / "card-states",
            "assets_dir": root / "assets",
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "labeling_app_url": f"http://127.0.0.1:{port}",
            "labeling_owner_id": self.OWNER,
            "fetch_guild_member": fake_fetch_guild_member,
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "sekai_post": lambda *a: None,
            "fetch_message_author": lambda *a: None,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def login(self, user_id):
        self.client.get(f"/dev-login?user_id={user_id}")

    def test_member_with_role_can_proxy_and_signs_headers(self):
        self.member_roles[USER] = [self.ROLE_ID]
        self.login(USER)
        resp = self.client.get("/labeling/api/queue")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.labeling_calls), 1)
        call = self.labeling_calls[0]
        self.assertEqual(call["path"], "/api/queue")
        self.assertEqual(call["headers"].get("X-Labeling-Role"), "member")
        self.assertEqual(call["headers"].get("X-Labeling-User-Id"), USER)
        self.assertTrue(call["headers"].get("X-Labeling-Signature"))
        # ロール確認はセッションキャッシュされ、2回目は API を叩かない
        self.client.get("/labeling/api/queue")
        self.assertEqual(len(self.member_calls), 1)

    def test_without_role_forbidden_fail_closed(self):
        self.member_roles[USER] = ["123456789012345678"]  # 別ロールのみ
        self.login(USER)
        self.assertEqual(
            self.client.get("/labeling/api/queue").status_code, 403)
        self.assertEqual(self.client.get("/labeling/").status_code, 403)
        self.assertEqual(len(self.labeling_calls), 0)

    def test_not_member_and_api_failure_forbidden(self):
        self.login(USER)  # member_roles 未設定 = None（取得失敗相当）
        self.assertEqual(
            self.client.get("/labeling/api/queue").status_code, 403)
        self.assertEqual(len(self.labeling_calls), 0)

    def test_owner_bypasses_role_check(self):
        self.login(self.OWNER)
        resp = self.client.get("/labeling/api/images")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.member_calls), 0)
        self.assertEqual(
            self.labeling_calls[0]["headers"].get("X-Labeling-Role"),
            "owner")

    def test_write_requires_csrf(self):
        self.member_roles[USER] = [self.ROLE_ID]
        self.login(USER)
        # CSRF なしの書き込みは中継前に 400
        resp = self.client.post("/labeling/api/labels/a.png", json={})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(len(self.labeling_calls), 0)
        # csrf-token を取って付けると通る
        token = self.client.get(
            "/labeling/csrf-token").get_json()["csrf_token"]
        resp = self.client.post(
            "/labeling/api/labels/a.png", json={"song_title": "Calc."},
            headers={"X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.labeling_calls), 1)

    def test_login_required(self):
        self.assertEqual(
            self.client.get("/labeling/api/queue").status_code, 401)

    def test_owner_id_falls_back_to_tts_owner_id(self):
        # LABELING_OWNER_ID 未設定なら既存の TTS_OWNER_ID を使う
        root = Path(self.tmp.name)
        with mock.patch.dict("os.environ",
                             {"TTS_OWNER_ID": self.OWNER}, clear=False):
            with mock.patch.dict("os.environ", {}, clear=False):
                import os
                os.environ.pop("LABELING_OWNER_ID", None)
                app = create_app({
                    "images_dir": root / "images",
                    "discarded_dir": root / "discarded",
                    "card_state_dir": root / "card-states",
                    "assets_dir": root / "assets",
                    "db_path": root / "dashboard2" / "db.sqlite3",
                    "api_keys_path": root / "api-keys2.json",
                    "dev_login": True,
                    "internal_secret": "test-internal-secret",
                    "cipher": TokenCipher(Fernet.generate_key().decode()),
                })
        self.assertEqual(app.config["DASH"]["labeling_owner_id"], self.OWNER)


class PlaygroundProxyTest(unittest.TestCase):
    """直撮りアンカー検出あそび場（/playground/ 中継）のテスト。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name in ("images", "discarded", "card-states", "assets"):
            (root / name).mkdir(parents=True)
        (root / "assets" / "musics.json").write_text("[]", encoding="utf-8")
        (root / "assets" / "musicDifficulties.json").write_text(
            "[]", encoding="utf-8")
        self.app = create_app({
            "images_dir": root / "images",
            "discarded_dir": root / "discarded",
            "card_state_dir": root / "card-states",
            "assets_dir": root / "assets",
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "playground_app_url": "http://anchor-playground:53753",
            "playground_max_body_bytes": 1024,
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "sekai_post": lambda *a: None,
            "fetch_message_author": lambda *a: None,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_urlopen(self, req, timeout=None):
        self.calls.append(req)

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "application/json"}

            def read(self):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return FakeResponse()

    def test_public_proxy_without_login(self):
        with mock.patch("urllib.request.urlopen", self.fake_urlopen):
            resp = self.client.get("/playground/api/models")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Robots-Tag"),
                         "noindex, nofollow")
        self.assertEqual(len(self.calls), 1)
        req = self.calls[0]
        self.assertEqual(
            req.full_url, "http://anchor-playground:53753/api/models")
        self.assertEqual(req.get_header("X-forwarded-prefix"), "/playground")

    def test_auth_headers_not_forwarded(self):
        with mock.patch("urllib.request.urlopen", self.fake_urlopen):
            resp = self.client.post(
                "/playground/api/infer", data=b"body",
                content_type="multipart/form-data; boundary=x",
                headers={
                    "Cookie": "session=secret",
                    "Authorization": "Bearer secret",
                    "CF-Connecting-IP": "203.0.113.9",
                })
        self.assertEqual(resp.status_code, 200)
        req = self.calls[0]
        self.assertIsNone(req.get_header("Cookie"))
        self.assertIsNone(req.get_header("Authorization"))
        self.assertEqual(
            req.get_header("X-playground-client-ip"), "203.0.113.9")
        self.assertEqual(req.data, b"body")

    def test_only_known_routes_and_methods(self):
        with mock.patch("urllib.request.urlopen", self.fake_urlopen):
            self.assertEqual(
                self.client.get("/playground/api/secret").status_code, 404)
            self.assertEqual(
                self.client.get("/playground/../labeling/").status_code, 404)
            self.assertEqual(
                self.client.post("/playground/api/models").status_code, 405)
            self.assertEqual(
                self.client.delete("/playground/api/infer").status_code, 405)
        self.assertEqual(self.calls, [])

    def test_body_size_limit(self):
        with mock.patch("urllib.request.urlopen", self.fake_urlopen):
            resp = self.client.post(
                "/playground/api/infer", data=b"x" * 2048,
                content_type="multipart/form-data; boundary=x")
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(self.calls, [])

    def test_redirect_and_static(self):
        self.assertEqual(self.client.get("/playground").status_code, 302)
        with mock.patch("urllib.request.urlopen", self.fake_urlopen):
            resp = self.client.get("/playground/static/app.js")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.calls[0].full_url,
            "http://anchor-playground:53753/static/app.js")


class NightlySiteTest(unittest.TestCase):
    """夜間検証レポート静的サイト（/nightly/）配信のテスト。"""

    ROLE_ID = "1173971997798187018"
    OWNER = "999999999999999999"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name in ("images", "discarded", "card-states", "assets"):
            (root / name).mkdir(parents=True)
        (root / "assets" / "musics.json").write_text("[]", encoding="utf-8")
        (root / "assets" / "musicDifficulties.json").write_text(
            "[]", encoding="utf-8")
        site = root / "nightly-site"
        (site / "runs").mkdir(parents=True)
        (site / "index.html").write_text(
            "<html>nightly index</html>", encoding="utf-8")
        (site / "runs" / "run1.html").write_text(
            "<html>run1</html>", encoding="utf-8")
        (site / "secret.json").write_text("{}", encoding="utf-8")
        (root / "outside.html").write_text(
            "<html>outside</html>", encoding="utf-8")

        def fake_fetch_guild_member(guild_id, user_id, bot_tokens):
            if user_id == USER:
                return {"roles": [self.ROLE_ID]}
            return None

        self.app = create_app({
            "images_dir": root / "images",
            "discarded_dir": root / "discarded",
            "card_state_dir": root / "card-states",
            "assets_dir": root / "assets",
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "nightly_site_dir": site,
            "labeling_owner_id": self.OWNER,
            "fetch_guild_member": fake_fetch_guild_member,
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "sekai_post": lambda *a: None,
            "fetch_message_author": lambda *a: None,
            "bot_tokens": ["dummy"],
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def assert_noindex(self, resp):
        self.assertEqual(
            resp.headers.get("X-Robots-Tag"), "noindex, nofollow")

    def test_public_without_login(self):
        resp = self.client.get("/nightly/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("nightly index", resp.get_data(as_text=True))
        self.assert_noindex(resp)
        self.assertEqual(
            resp.headers.get("Cache-Control"), "public, max-age=300")
        resp = self.client.get("/nightly/runs/run1.html")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("run1", resp.get_data(as_text=True))
        self.assert_noindex(resp)

    def test_public_without_role(self):
        self.client.get("/dev-login?user_id=222222222222222222")
        resp = self.client.get("/nightly/")
        self.assertEqual(resp.status_code, 200)
        self.assert_noindex(resp)

    def test_redirect_has_noindex(self):
        resp = self.client.get("/nightly")
        self.assertEqual(resp.status_code, 302)
        self.assert_noindex(resp)

    def test_non_html_and_traversal_not_served(self):
        self.assertEqual(
            self.client.get("/nightly/secret.json").status_code, 404)
        self.assertEqual(
            self.client.get("/nightly/../outside.html").status_code, 404)
        resp = self.client.get("/nightly/runs/missing.html")
        self.assertEqual(resp.status_code, 404)
        self.assert_noindex(resp)


if __name__ == "__main__":
    unittest.main()
