"""api_guard（公開APIの認証・制限判定）の単体テスト。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import api_guard


class AuthTest(unittest.TestCase):
    def test_no_key_configured_allows_everyone(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(api_guard.is_authorized({}))
            self.assertTrue(api_guard.is_authorized({"X-API-Key": "anything"}))

    def test_empty_key_is_treated_as_unset(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "  "}, clear=True):
            self.assertIsNone(api_guard.configured_api_key())
            self.assertTrue(api_guard.is_authorized({}))

    def test_key_required_when_configured(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "secret-key"}, clear=True):
            self.assertFalse(api_guard.is_authorized({}))
            self.assertFalse(api_guard.is_authorized({"X-API-Key": "wrong"}))
            self.assertTrue(api_guard.is_authorized({"X-API-Key": "secret-key"}))

    def test_bearer_token_accepted(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "secret-key"}, clear=True):
            self.assertTrue(
                api_guard.is_authorized(
                    {"Authorization": "Bearer secret-key"}))
            self.assertFalse(
                api_guard.is_authorized({"Authorization": "Bearer wrong"}))
            self.assertFalse(
                api_guard.is_authorized({"Authorization": "Basic secret-key"}))


class DebugAllowedTest(unittest.TestCase):
    def test_debug_off_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(api_guard.debug_allowed({}))

    def test_debug_on_with_env_opt_in(self):
        with patch.dict(os.environ, {"OCR_ALLOW_DEBUG": "1"}, clear=True):
            self.assertTrue(api_guard.debug_allowed({}))

    def test_debug_on_with_valid_api_key(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "k"}, clear=True):
            self.assertTrue(api_guard.debug_allowed({"X-API-Key": "k"}))
            self.assertFalse(api_guard.debug_allowed({"X-API-Key": "wrong"}))
            self.assertFalse(api_guard.debug_allowed({}))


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
