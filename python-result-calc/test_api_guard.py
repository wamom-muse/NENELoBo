"""api_guard（公開APIの認証・制限判定）の単体テスト。"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import api_guard


def empty_registry(tmp):
    """ユーザーキー無しのレジストリ（本番パスを読みに行かない）。"""
    return api_guard.UserKeyRegistry(
        keys_path=Path(tmp) / "api-keys.json",
        usage_path=Path(tmp) / "api-key-usage.json")


def registry_with_key(tmp, plaintext="nlo_testkey", clock=None):
    """ユーザーキー1件入りのレジストリと key_id を返す。"""
    keys_path = Path(tmp) / "api-keys.json"
    keys_path.write_text(json.dumps({"version": 1, "keys": [{
        "id": "key1",
        "user_id": "111",
        "label": "test",
        "prefix": plaintext[:8],
        "hash": hashlib.sha256(plaintext.encode()).hexdigest(),
        "created_at": "2026-12-17T00:00:00+00:00",
    }]}), encoding="utf-8")
    kwargs = {"clock": clock} if clock else {}
    registry = api_guard.UserKeyRegistry(
        keys_path=keys_path,
        usage_path=Path(tmp) / "api-key-usage.json", **kwargs)
    return registry, "key1"


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = empty_registry(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_key_configured_allows_everyone(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(api_guard.is_authorized({}, registry=self.registry))
            self.assertTrue(api_guard.is_authorized({"X-API-Key": "anything"}, registry=self.registry))

    def test_empty_key_is_treated_as_unset(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "  "}, clear=True):
            self.assertIsNone(api_guard.configured_api_key())
            self.assertTrue(api_guard.is_authorized({}, registry=self.registry))

    def test_key_required_when_configured(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "secret-key"}, clear=True):
            self.assertFalse(api_guard.is_authorized({}, registry=self.registry))
            self.assertFalse(api_guard.is_authorized({"X-API-Key": "wrong"}, registry=self.registry))
            self.assertTrue(api_guard.is_authorized({"X-API-Key": "secret-key"}, registry=self.registry))

    def test_bearer_token_accepted(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "secret-key"}, clear=True):
            self.assertTrue(
                api_guard.is_authorized(
                    {"Authorization": "Bearer secret-key"},
                    registry=self.registry))
            self.assertFalse(
                api_guard.is_authorized(
                    {"Authorization": "Bearer wrong"},
                    registry=self.registry))
            self.assertFalse(
                api_guard.is_authorized({"Authorization": "Basic secret-key"}, registry=self.registry))


class DebugAllowedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = empty_registry(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_debug_off_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(api_guard.debug_allowed({}, registry=self.registry))

    def test_debug_on_with_env_opt_in(self):
        with patch.dict(os.environ, {"OCR_ALLOW_DEBUG": "1"}, clear=True):
            self.assertTrue(api_guard.debug_allowed({}, registry=self.registry))

    def test_debug_on_with_valid_api_key(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "k"}, clear=True):
            self.assertTrue(api_guard.debug_allowed({"X-API-Key": "k"}, registry=self.registry))
            self.assertFalse(api_guard.debug_allowed({"X-API-Key": "wrong"}, registry=self.registry))
            self.assertFalse(api_guard.debug_allowed({}, registry=self.registry))


class UserKeyAuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry, self.key_id = registry_with_key(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_key_authenticates_as_user(self):
        with patch.dict(os.environ, {}, clear=True):
            auth = api_guard.authenticate(
                {"X-API-Key": "nlo_testkey"}, registry=self.registry)
            self.assertEqual(auth.kind, "user")
            self.assertEqual(auth.key_id, "key1")
            self.assertEqual(auth.user_id, "111")

    def test_issuing_user_key_makes_auth_required(self):
        # 運用者キー未設定でも、ユーザーキーがあれば匿名は通らない
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(api_guard.is_authorized(
                {}, registry=self.registry))
            self.assertFalse(api_guard.is_authorized(
                {"X-API-Key": "nlo_wrong"}, registry=self.registry))

    def test_operator_key_still_works_alongside(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "op-key"}, clear=True):
            auth = api_guard.authenticate(
                {"X-API-Key": "op-key"}, registry=self.registry)
            self.assertEqual(auth.kind, "operator")
            auth = api_guard.authenticate(
                {"X-API-Key": "nlo_testkey"}, registry=self.registry)
            self.assertEqual(auth.kind, "user")

    def test_revoked_key_stops_working_after_reload(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(api_guard.is_authorized(
                {"X-API-Key": "nlo_testkey"}, registry=self.registry))
        keys_path = Path(self.tmp.name) / "api-keys.json"
        keys_path.write_text(
            json.dumps({"version": 1, "keys": []}), encoding="utf-8")
        stat = keys_path.stat()
        os.utime(keys_path, (stat.st_atime + 2, stat.st_mtime + 2))
        with patch.dict(os.environ, {}, clear=True):
            # 失効済みキーは401相当（認証なし運用に戻っても通らない）
            self.assertFalse(api_guard.is_authorized(
                {"X-API-Key": "nlo_testkey"}, registry=self.registry))
            # キーが無くなればキー無しリクエストは認証なし運用に戻る
            self.assertTrue(api_guard.is_authorized(
                {}, registry=self.registry))

    def test_user_key_cannot_raise_priority_or_debug(self):
        with patch.dict(os.environ, {"OCR_ALLOW_DEBUG": "1"}, clear=True):
            headers = {"X-API-Key": "nlo_testkey",
                       "X-Nenelobo-Source": "bot"}
            auth = api_guard.authenticate(headers, registry=self.registry)
            self.assertEqual(api_guard.priority_for(auth, headers), "low")
            self.assertFalse(api_guard.debug_allowed(
                headers, auth=auth, registry=self.registry))

    def test_operator_bot_header_is_high_priority(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "op-key"}, clear=True):
            headers = {"X-API-Key": "op-key", "X-Nenelobo-Source": "bot"}
            auth = api_guard.authenticate(headers, registry=self.registry)
            self.assertEqual(api_guard.priority_for(auth, headers), "high")
            self.assertTrue(api_guard.debug_allowed(
                headers, auth=auth, registry=self.registry))
            # 運用者キーでも bot 以外は低優先
            headers = {"X-API-Key": "op-key",
                       "X-Nenelobo-Source": "bot-mini"}
            auth = api_guard.authenticate(headers, registry=self.registry)
            self.assertEqual(api_guard.priority_for(auth, headers), "low")


class UserKeyRateLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [1_800_000_000.0]  # 2027-01-15 頃
        self.registry, self.key_id = registry_with_key(
            self.tmp.name, clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_concurrent_one_and_interval(self):
        with patch.dict(os.environ, {}, clear=True):
            reservation = self.registry.reserve(self.key_id)
            with self.assertRaises(api_guard.RateLimitExceeded) as ctx:
                self.registry.reserve(self.key_id)
            self.assertEqual(ctx.exception.code, "rate_limited_concurrent")
            reservation.release()
            # 解放直後は最小間隔（既定15秒）で弾かれる
            with self.assertRaises(api_guard.RateLimitExceeded) as ctx:
                self.registry.reserve(self.key_id)
            self.assertEqual(ctx.exception.code, "rate_limited_interval")
            self.assertGreaterEqual(ctx.exception.retry_after, 14)
            self.now[0] += 15
            self.registry.reserve(self.key_id).release()

    def test_daily_limit_and_usage_file(self):
        env = {"OCR_USER_KEY_DAILY_LIMIT": "2",
               "OCR_USER_KEY_MIN_INTERVAL_SECONDS": "0"}
        with patch.dict(os.environ, env, clear=True):
            self.registry.reserve(self.key_id).release()
            self.registry.reserve(self.key_id).release()
            with self.assertRaises(api_guard.RateLimitExceeded) as ctx:
                self.registry.reserve(self.key_id)
            self.assertEqual(ctx.exception.code, "rate_limited_daily")
            self.assertGreater(ctx.exception.retry_after, 0)
        usage = json.loads(
            (Path(self.tmp.name) / "api-key-usage.json")
            .read_text(encoding="utf-8"))
        self.assertEqual(usage[self.key_id]["count"], 2)
        self.assertIsNotNone(usage[self.key_id]["last_used_at"])

    def test_rollback_refunds_quota(self):
        env = {"OCR_USER_KEY_DAILY_LIMIT": "1",
               "OCR_USER_KEY_MIN_INTERVAL_SECONDS": "15"}
        with patch.dict(os.environ, env, clear=True):
            self.registry.reserve(self.key_id).rollback()
            # 戻した分は間隔・日次とも消費していない
            self.registry.reserve(self.key_id).release()



class LimitsTest(unittest.TestCase):
    def test_max_upload_bytes_default_and_env(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(api_guard.max_upload_bytes(), 10 * 1024 * 1024)
        with patch.dict(os.environ, {"OCR_MAX_UPLOAD_MB": "3"}, clear=True):
            self.assertEqual(api_guard.max_upload_bytes(), 3 * 1024 * 1024)
        with patch.dict(os.environ, {"OCR_MAX_UPLOAD_MB": "abc"}, clear=True):
            self.assertEqual(api_guard.max_upload_bytes(), 10 * 1024 * 1024)

    def test_image_too_large(self):
        with patch.dict(os.environ, {}, clear=True):
            # iPad スクショと 4K は通す
            self.assertFalse(api_guard.image_too_large((1668, 2388, 3)))
            self.assertFalse(api_guard.image_too_large((2160, 3840, 3)))
            # 展開爆弾級は止める
            self.assertTrue(api_guard.image_too_large((20000, 20000, 3)))
            self.assertTrue(api_guard.image_too_large((0, 100, 3)))
            self.assertTrue(api_guard.image_too_large(None))

    def test_max_pixels_env(self):
        with patch.dict(os.environ, {"OCR_MAX_PIXELS": "1000000"}, clear=True):
            self.assertTrue(api_guard.image_too_large((1668, 2388, 3)))


if __name__ == "__main__":
    unittest.main()
