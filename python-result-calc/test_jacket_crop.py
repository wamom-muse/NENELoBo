"""jacket_crop の単体テスト。

実行: python3 -m unittest test_jacket_crop
（result-calc コンテナには同梱されるが、通常起動では使われない）

フィクスチャは実例（2388x1668 マルチ結果モーダル、ペンタトニック /
Calc.）の実測値: ジャケット枠 x270-443, y22-195、暗転した枠色
BGR=(132,71,96)。通常のピンクマスクでは0ピクセルになる。
"""

import unittest

import cv2
import numpy as np

from jacket_crop import detect_jacket_crop

DIM_FRAME_BGR = (132, 71, 96)
BRIGHT_FRAME_BGR = (200, 120, 240)


def make_screen(frame_bgr, extra_purple_blob=False):
    img = np.full((1668, 2388, 3), (110, 95, 95), dtype=np.uint8)
    # ジャケット内側（模様つき）と枠（太さ14）
    img[22:196, 270:444] = (180, 180, 180)
    # cv2.rectangle は太さの半分だけ外へ広がるので内側に描く
    cv2.rectangle(img, (277, 29), (436, 188), frame_bgr, 14)
    if extra_purple_blob:
        # Calc. 実例で枠下にあった紫要素（FULL COMBO 等）の再現
        img[250:300, 300:360] = DIM_FRAME_BGR
    return img


class DetectJacketCropTest(unittest.TestCase):
    def test_bright_pink_frame(self):
        crop = detect_jacket_crop(make_screen(BRIGHT_FRAME_BGR))
        self.assertIsNotNone(crop)
        # 枠174px、pad 10px → 内側154px四方
        self.assertEqual(crop.shape[:2], (154, 154))

    def test_dimmed_frame_fallback(self):
        # マルチ結果モーダルの暗転背景では通常マスクが0ピクセル。
        # フォールバックで同じ枠が取れること
        crop = detect_jacket_crop(make_screen(DIM_FRAME_BGR))
        self.assertIsNotNone(crop)
        self.assertEqual(crop.shape[:2], (154, 154))

    def test_dimmed_frame_with_purple_blob_below(self):
        crop = detect_jacket_crop(
            make_screen(DIM_FRAME_BGR, extra_purple_blob=True))
        self.assertIsNotNone(crop)
        self.assertEqual(crop.shape[:2], (154, 154))

    def test_no_frame_is_none(self):
        img = np.full((1668, 2388, 3), (110, 95, 95), dtype=np.uint8)
        self.assertIsNone(detect_jacket_crop(img))


if __name__ == "__main__":
    unittest.main()
