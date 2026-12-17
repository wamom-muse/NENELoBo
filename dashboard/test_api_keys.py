"""公開API用ユーザーキー（api_keys.py とダッシュボードUI）のテスト。"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from cryptography.fernet import Fernet

import api_keys as api_keys_mod
from api_keys import ApiKeyLimitExceeded, ApiKeyStore, hash_key
from app import OneTimeRevealStore, create_app
from store import TokenCipher

USER = "111111111111111111"
OTHER = "222222222222222222"


class ApiKeyStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = ApiKeyStore(self.root / "api-keys.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_issue_stores_hash_only(self):
        record, plaintext = self.store.issue(USER, "自宅bot-mini")
        self.assertTrue(plaintext.startswith("nlo_"))
        self.assertEqual(record["prefix"], plaintext[:8])
        raw = (self.root / "api-keys.json").read_text(encoding="utf-8")
        self.assertNotIn(plaintext, raw)
        self.assertIn(hash_key(plaintext), raw)
        listed = self.store.list_for_user(USER)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["label"], "自宅bot-mini")
        self.assertEqual(listed[0]["use_count"], 0)
        self.assertEqual(listed[0]["last_used_at_text"], "未使用")
        self.assertNotIn("hash", listed[0])

    def test_limit_three_per_user(self):
        for _ in range(api_keys_mod.MAX_KEYS_PER_USER):
            self.store.issue(USER)
        with self.assertRaises(ApiKeyLimitExceeded):
            self.store.issue(USER)
        # 他ユーザーは別枠
        self.store.issue(OTHER)
        self.assertEqual(len(self.store.list_for_user(OTHER)), 1)

    def test_revoke_only_own_key(self):
        record, _ = self.store.issue(USER)
        self.assertFalse(self.store.revoke(OTHER, record["id"]))
        self.assertTrue(self.store.revoke(USER, record["id"]))
        self.assertEqual(self.store.list_for_user(USER), [])
        self.assertFalse(self.store.revoke(USER, record["id"]))

    def test_list_merges_usage_file(self):
        record, _ = self.store.issue(USER)
        (self.root / "api-key-usage.json").write_text(json.dumps({
            record["id"]: {
                "count": 7,
                "last_used_at": "2026-12-17T00:30:00+00:00",
            },
        }), encoding="utf-8")
        listed = self.store.list_for_user(USER)
        self.assertEqual(listed[0]["use_count"], 7)
        # UTC 00:30 は JST 09:30
        self.assertEqual(listed[0]["last_used_at_text"], "2026/12/17 09:30")


class OneTimeRevealStoreTest(unittest.TestCase):
    def test_pop_once_owner_only_and_expiry(self):
        now = [1000.0]
        store = OneTimeRevealStore(ttl_seconds=120, clock=lambda: now[0])
        reveal_id = store.put(USER, "nlo_secret")
        self.assertGreaterEqual(len(reveal_id), 32)
        # 他ユーザーは取れない（消費もされない）
        self.assertIsNone(store.pop(reveal_id, OTHER))
        # 本人は一度だけ取れる
        self.assertEqual(store.pop(reveal_id, USER), "nlo_secret")
        self.assertIsNone(store.pop(reveal_id, USER))
        # 期限切れは取れない
        reveal_id = store.put(USER, "nlo_secret2")
        now[0] += 121
        self.assertIsNone(store.pop(reveal_id, USER))


class ApiKeyFlowTest(unittest.TestCase):
    """ダッシュボードUI経由の発行・一覧・失効。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        for d in ("images", "discarded", "card-states", "assets"):
            (root / d).mkdir(parents=True)
        self.app = create_app({
            "images_dir": root / "images",
            "discarded_dir": root / "discarded",
            "card_state_dir": root / "card-states",
            "assets_dir": root / "assets",
            "db_path": root / "dashboard" / "db.sqlite3",
            "api_keys_path": root / "api-keys.json",
            "labeling_app_url": "",
            "dev_login": True,
            "internal_secret": "test-internal-secret",
            "cipher": TokenCipher(Fernet.generate_key().decode()),
            "bot_tokens": ["dummy"],
            "operator_key_set": True,
        })
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.client.get(f"/dev-login?user_id={USER}")

    def tearDown(self):
        self.tmp.cleanup()

    def csrf(self):
        html = self.client.get("/").get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    def key_count(self):
        path = self.root / "api-keys.json"
        if not path.exists():
            return 0
        return len(json.loads(path.read_text(encoding="utf-8"))["keys"])

    def test_issue_shows_plaintext_once_then_prefix_only(self):
        resp = self.client.post("/api-keys", data={
            "csrf_token": self.csrf(), "label": "テスト用"})
        # PRG: POSTでは直接ページを返さずリダイレクトする
        # （再読み込みでPOSTが再送されて再発行されるのを防ぐ）
        self.assertEqual(resp.status_code, 303)
        location = resp.headers["Location"]
        self.assertIn("issued=", location)
        resp = self.client.get(location)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        html = resp.get_data(as_text=True)
        m = re.search(r'id="new-api-key" readonly value="(nlo_[^"]+)"', html)
        self.assertIsNotNone(m, "発行直後は平文が表示される")
        plaintext = m.group(1)
        # 同じURLを再読み込みしても平文は再表示されず、キーも増えない
        html = self.client.get(location).get_data(as_text=True)
        self.assertNotIn(plaintext, html)
        self.assertEqual(self.key_count(), 1)
        # 一覧を再表示しても平文は出ず、プレフィックスだけ
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn(plaintext, html)
        self.assertIn(plaintext[:8] + "…", html)
        self.assertIn("テスト用", html)
        self.assertEqual(self.key_count(), 1)
        # ファイルにも平文は無い
        raw = (self.root / "api-keys.json").read_text(encoding="utf-8")
        self.assertNotIn(plaintext, raw)

    def test_reveal_id_not_usable_by_other_user(self):
        resp = self.client.post("/api-keys", data={
            "csrf_token": self.csrf()})
        location = resp.headers["Location"]
        # 他ユーザーで同じURLを開いても平文は取れない
        self.client.get(f"/dev-login?user_id={OTHER}")
        html = self.client.get(location).get_data(as_text=True)
        self.assertNotIn('id="new-api-key"', html)
        # 本人ならまだ一度だけ表示できる
        self.client.get(f"/dev-login?user_id={USER}")
        html = self.client.get(location).get_data(as_text=True)
        self.assertIn('id="new-api-key"', html)
        self.assertEqual(self.key_count(), 1)

    def test_issue_requires_login_and_csrf(self):
        self.client.post("/logout", data={"csrf_token": self.csrf()})
        resp = self.client.post("/api-keys", data={"csrf_token": "x"})
        self.assertEqual(resp.status_code, 401)

    def test_revoke_via_ui(self):
        self.client.post("/api-keys", data={"csrf_token": self.csrf()})
        keys = json.loads(
            (self.root / "api-keys.json").read_text(encoding="utf-8"))["keys"]
        key_id = keys[0]["id"]
        resp = self.client.post(
            f"/api-keys/{key_id}/delete",
            data={"csrf_token": self.csrf()})
        self.assertEqual(resp.status_code, 302)
        keys = json.loads(
            (self.root / "api-keys.json").read_text(encoding="utf-8"))["keys"]
        self.assertEqual(keys, [])

    def test_limit_message(self):
        for _ in range(api_keys_mod.MAX_KEYS_PER_USER):
            self.client.post("/api-keys", data={"csrf_token": self.csrf()})
        resp = self.client.post(
            "/api-keys", data={"csrf_token": self.csrf()},
            follow_redirects=True)
        self.assertIn("3つまで", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
