"""名前切り抜き（name_extract）の単体テスト。実OCRはモック。"""
import base64
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from name_extract import clean_player_name, extract_player_name, name_crop_rect

# 1800x1080 正規化・5人マルチ実測値（1人目、iPad 2388x1668 実例）
# PERFECT/MISS はテキスト実寸の bbox。名前 y≈465-495、
# バッジ y≈512-548、スコア下端 y≈448
PERFECT = (105, 588, 110, 24)
MISS = (105, 788, 70, 24)  # 下端 812


class FakeReader:
    def __init__(self, results):
        self.results = results

    def readtext(self, image):
        return self.results


def bbox(x):
    return [[x, 0], [x + 50, 0], [x + 50, 20], [x, 20]]


class NameCropRectTest(unittest.TestCase):
    def test_rect_matches_measured_layout(self):
        # 名前 y≈465-495 が入り、スコア下端448・バッジ上端512を避ける。
        # base比例だった頃は帯が下へずれて名前上部が切れバッジが入った
        x1, y1, x2, y2 = name_crop_rect(PERFECT, MISS)
        self.assertLessEqual(y1, 465)
        self.assertGreater(y1, 448)
        self.assertGreaterEqual(y2, 495)
        self.assertLess(y2, 512)
        self.assertEqual((x1, x2), (84, 84 + 309))

    def test_rect_with_row_sized_bbox(self):
        # bbox が行全体（y≈575・base≈260）でも同じ帯になる
        x1, y1, x2, y2 = name_crop_rect(
            (120, 575, 110, 30), (120, 800, 70, 35))
        self.assertLessEqual(y1, 465)
        self.assertGreater(y1, 448)
        self.assertGreaterEqual(y2, 495)
        self.assertLess(y2, 512)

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
