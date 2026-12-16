"""ダッシュボードの単体テスト。Discord OAuth と SEKAI rec 実送信はモック。"""
import base64
import json
import re
import sys
import tempfile
import unittest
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

        loaded = entries_mod.load_entries(self.images, self.cards)
        kinds = sorted((e["key"], e["kind"]) for e in loaded)
        self.assertEqual(kinds, [
            ("card:30", "multi"),
            ("card:40:0", "medley"),
            ("card:40:1", "medley"),
            ("img:a.png", "solo"),
        ])
        team = next(e for e in loaded if e["key"] == "card:30")
        self.assertEqual([p["name"] for p in team["players"]], ["Alice", "Bob"])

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
        loaded = entries_mod.load_entries(self.images, self.cards)
        self.assertEqual(loaded[0]["players"][0]["perfect"], 1614)
        self.assertTrue(loaded[0]["has_label"])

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
        self.images = root / "images"
        self.discarded = root / "discarded"
        self.cards = root / "card-states"
        self.assets = root / "assets"
        for d in (self.images, self.discarded, self.cards, self.assets):
            d.mkdir(parents=True)
        (self.assets / "musics.json").write_text(json.dumps([
            {"id": 272, "title": "ジェヘナ"},
            {"id": 627, "title": "テトリス"},
        ], ensure_ascii=False), encoding="utf-8")
        (self.assets / "musicDifficulties.json").write_text(json.dumps([
            {"musicId": 272, "musicDifficulty": "append",
             "playLevel": 31, "totalNoteCount": 1633},
            {"musicId": 627, "musicDifficulty": "append",
             "playLevel": 29, "totalNoteCount": 938},
        ]), encoding="utf-8")
        self.sent = []
        self.saved = True
        self.app = create_app({
            "images_dir": self.images,
            "discarded_dir": self.discarded,
            "card_state_dir": self.cards,
            "assets_dir": self.assets,
            "db_path": root / "dashboard" / "db.sqlite3",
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
            "song_title": "ジェヘナ", "difficulty": "APPEND", "level": "31",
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
            "song_title": "ジェヘナ", "difficulty": "APPEND", "level": "31",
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


if __name__ == "__main__":
    unittest.main()
