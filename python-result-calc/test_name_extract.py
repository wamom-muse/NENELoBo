"""名前切り抜き（name_extract）の単体テスト。実OCRはモック。"""
import base64
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from name_extract import clean_player_name, extract_player_name, name_crop_rect

# 1800x1080 正規化・5人マルチ実測値（1人目）
PERFECT = (120, 575, 110, 30)
MISS = (120, 800, 70, 35)  # 下端 835


class FakeReader:
    def __init__(self, results):
        self.results = results

    def readtext(self, image):
        return self.results


def bbox(x):
    return [[x, 0], [x + 50, 0], [x + 50, 20], [x, 20]]


class NameCropRectTest(unittest.TestCase):
    def test_rect_matches_measured_layout(self):
        # 名前 y≈465-495 が入り、スコア下端450・バッジ上端515を避ける
        x1, y1, x2, y2 = name_crop_rect(PERFECT, MISS)
        self.assertLessEqual(y1, 465)
        self.assertGreater(y1, 450)
        self.assertGreaterEqual(y2, 495)
        self.assertLess(y2, 515)
        self.assertEqual((x1, x2), (94, 94 + 338))

    def test_rect_none_on_bad_positions(self):
        self.assertIsNone(name_crop_rect((0, 500, 10, 10), (0, 400, 10, 10)))


class CleanPlayerNameTest(unittest.TestCase):
    def test_keeps_symbol_names(self):
        self.assertEqual(clean_player_name("A(*≧ω≦)"), "A(*≧ω≦)")
        self.assertEqual(clean_player_name("、、。"), "、、。")
        self.assertEqual(clean_player_name(" わもむ? "), "わもむ?")

    def test_rejects_background_text(self):
        self.assertIsNone(clean_player_name("FULL COMBO"))
        self.assertIsNone(clean_player_name("MASTER"))
        self.assertIsNone(clean_player_name(""))
        self.assertIsNone(clean_player_name(None))
        self.assertIsNone(clean_player_name("あ" * 31))


class ExtractPlayerNameTest(unittest.TestCase):
    def setUp(self):
        self.img = np.full((1080, 1800, 3), 128, dtype=np.uint8)

    def test_extract_returns_name_and_crop(self):
        reader = FakeReader([(bbox(100), "にゃんこ", 0.9),
                             (bbox(0), "セカイの", 0.9)])
        name, crop_b64 = extract_player_name(
            self.img, PERFECT, MISS, lambda: reader)
        self.assertEqual(name, "セカイのにゃんこ")  # 左から右に連結
        self.assertTrue(base64.b64decode(crop_b64).startswith(b"\x89PNG"))

    def test_low_confidence_name_is_dropped(self):
        reader = FakeReader([(bbox(0), "~", 0.005)])
        name, crop_b64 = extract_player_name(
            self.img, PERFECT, MISS, reader)
        self.assertIsNone(name)
        self.assertIsNotNone(crop_b64)

    def test_ocr_failure_still_returns_crop(self):
        class BrokenReader:
            def readtext(self, image):
                raise RuntimeError("boom")

        name, crop_b64 = extract_player_name(
            self.img, PERFECT, MISS, BrokenReader())
        self.assertIsNone(name)
        self.assertIsNotNone(crop_b64)


if __name__ == "__main__":
    unittest.main()
