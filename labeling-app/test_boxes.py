"""boxes.py（PERFECT/MISS 矩形の形式・変換）の単体テスト。

flask 不要: python3 -m unittest test_boxes -v
API 経由のテストは test_app.py 側にある。
"""
import unittest

import boxes


class NormalizeBoxTest(unittest.TestCase):
    def test_xyxy_clamped_and_swapped(self):
        b = boxes.normalize_box(
            {"class": "perfect", "x0": 1.2, "y0": 0.4, "x1": 0.1, "y1": 0.2})
        self.assertEqual(b, {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
                             "x1": 1.0, "y1": 0.4})

    def test_xywh_and_bbox_shapes(self):
        b = boxes.normalize_box(
            {"label": "MISS", "x": 0.1, "y": 0.2, "width": 0.3,
             "height": 0.05})
        self.assertEqual((b["x1"], b["y1"]), (0.4, 0.25))
        b = boxes.normalize_box({"class": "MISS", "bbox": [0.1, 0.2, 0.4, 0.25]})
        self.assertEqual(b["class"], "MISS")

    def test_invalid_rejected(self):
        for raw in ({"class": "GREAT", "x0": 0, "y0": 0, "x1": 0.1, "y1": 0.1},
                    {"class": "MISS", "x0": "a", "y0": 0, "x1": 0.1, "y1": 0.1},
                    {"class": "MISS", "x0": 0.5, "y0": 0.5, "x1": 0.5, "y1": 0.6},
                    "not-a-dict"):
            with self.assertRaises(ValueError):
                boxes.normalize_box(raw)

    def test_normalize_boxes_limits(self):
        self.assertEqual(boxes.normalize_boxes([]), [])
        with self.assertRaises(ValueError):
            boxes.normalize_boxes([{"class": "MISS", "x0": 0, "y0": 0,
                                    "x1": 0.1, "y1": 0.1}] * 21)
        with self.assertRaises(ValueError):
            boxes.normalize_boxes({"boxes": []})


class CropConversionTest(unittest.TestCase):
    def test_roundtrip_wide_and_portrait(self):
        box = {"class": "PERFECT", "x0": 0.4, "y0": 0.47,
               "x1": 0.6, "y1": 0.53}
        for width, height in ((2532, 1170), (1170, 2532), (1800, 1080),
                              (2360, 1640)):
            cropped = boxes.to_center_crop_box(box, width, height)
            self.assertIsNotNone(cropped, (width, height))
            back = boxes.from_center_crop_box(cropped, width, height)
            for k in ("x0", "y0", "x1", "y1"):
                self.assertAlmostEqual(back[k], box[k], places=5)

    def test_outside_crop_is_none(self):
        # 横長画像の左端は 5:3 中央切り抜きの外
        box = {"class": "MISS", "x0": 0.0, "y0": 0.3, "x1": 0.05, "y1": 0.36}
        self.assertIsNone(boxes.to_center_crop_box(box, 2532, 1170))

    def test_partial_overlap_clamped(self):
        box = {"class": "MISS", "x0": 0.05, "y0": 0.3, "x1": 0.2, "y1": 0.36}
        cropped = boxes.to_center_crop_box(box, 2532, 1170)
        self.assertIsNotNone(cropped)
        self.assertEqual(cropped["x0"], 0.0)

    def test_roundtrip_1800x1080_wide_and_portrait(self):
        box = {"class": "PERFECT", "x0": 0.4, "y0": 0.47,
               "x1": 0.6, "y1": 0.53, "source": "manual"}
        for width, height in ((2532, 1170), (1170, 2532), (1800, 1080),
                              (2360, 1640)):
            c1800 = boxes.to_center_crop_1800x1080_box(box, width, height)
            self.assertIsNotNone(c1800, (width, height))
            self.assertEqual(len(c1800["pixels"]), 4)
            px0, py0, px1, py1 = c1800["pixels"]
            self.assertTrue(0.0 <= px0 < px1 <= 1800.0)
            self.assertTrue(0.0 <= py0 < py1 <= 1080.0)
            self.assertAlmostEqual(px0, c1800["x0"] * 1800, places=3)
            self.assertAlmostEqual(py0, c1800["y0"] * 1080, places=3)

            # pixels のみから原画像正規化座標へ往復できること
            from_pixels = boxes.from_center_crop_1800x1080_box(
                {"class": c1800["class"], "pixels": c1800["pixels"]},
                width, height)
            for k in ("x0", "y0", "x1", "y1"):
                self.assertAlmostEqual(from_pixels[k], box[k], places=5)

            # pixels 無し（正規化座標のみ）からも往復できること
            from_norm = boxes.from_center_crop_1800x1080_box(
                {k: v for k, v in c1800.items() if k != "pixels"},
                width, height)
            for k in ("x0", "y0", "x1", "y1"):
                self.assertAlmostEqual(from_norm[k], box[k], places=5)

        # 範囲外は None
        outside = {"class": "MISS", "x0": 0.0, "y0": 0.3,
                   "x1": 0.05, "y1": 0.36}
        self.assertIsNone(
            boxes.to_center_crop_1800x1080_box(outside, 2532, 1170))


class ExtractDraftTest(unittest.TestCase):
    def test_draft_sidecar_priority_and_crop_space(self):
        draft = {
            "coordinate_space": boxes.CROP_COORDINATE_SPACE,
            "boxes": [{"class": "PERFECT", "x0": 0.4, "y0": 0.3,
                       "x1": 0.6, "y1": 0.36}],
        }
        prediction = {"label_boxes": [
            {"class": "MISS", "x0": 0.1, "y0": 0.1, "x1": 0.2, "y1": 0.15}]}
        got = boxes.extract_draft(draft, prediction, 2532, 1170)
        self.assertEqual(got["source"], "draft-sidecar")
        self.assertEqual(got["boxes"][0]["source"], "auto")
        # 切り抜き基準から原画像基準へ寄っている（横長なので x が内側へ）
        self.assertGreater(got["boxes"][0]["x0"], 0.4)
        self.assertLess(got["boxes"][0]["x1"], 0.6)

    def test_prediction_shapes(self):
        prediction = {
            "perfect_label_boxes": [
                {"x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.25}],
            "miss_label_boxes": [
                {"x0": 0.1, "y0": 0.6, "x1": 0.3, "y1": 0.65}],
        }
        got = boxes.extract_draft(None, prediction)
        self.assertEqual([b["class"] for b in got["boxes"]],
                         ["PERFECT", "MISS"])
        prediction = {"results": [{"label_boxes": [
            {"class": "MISS", "x0": 0.1, "y0": 0.6, "x1": 0.3, "y1": 0.65}]}]}
        got = boxes.extract_draft(None, prediction)
        self.assertEqual(got["boxes"][0]["class"], "MISS")

    def test_no_draft_or_broken_draft(self):
        self.assertIsNone(boxes.extract_draft(None, {"results": []}))
        self.assertIsNone(boxes.extract_draft(
            {"boxes": [{"class": "GREAT", "x0": 0, "y0": 0,
                        "x1": 0.1, "y1": 0.1}]}, None))

    def test_draft_origin_and_legacy_compatibility(self):
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        # 新形式 exact / mismatch
        got_exact = boxes.extract_draft(
            {"boxes": [box], "draft_origin": "exact"}, None)
        self.assertEqual(got_exact["draft_origin"], "exact")
        got_mismatch = boxes.extract_draft(
            {"boxes": [box], "draft_origin": "MISMATCH"}, None)
        self.assertEqual(got_mismatch["draft_origin"], "mismatch")
        # 旧形式（draft_origin なし）も読めて draft_origin は None
        got_legacy = boxes.extract_draft({"boxes": [box]}, None)
        self.assertIsNotNone(got_legacy)
        self.assertIsNone(got_legacy["draft_origin"])
        # 不正な draft_origin は None として互換を保つ
        got_invalid = boxes.extract_draft(
            {"boxes": [box], "draft_origin": "other"}, None)
        self.assertIsNone(got_invalid["draft_origin"])
        self.assertIsNone(boxes.normalize_draft_origin(None))
        self.assertIsNone(boxes.normalize_draft_origin("invalid"))


class MismatchTest(unittest.TestCase):
    LABEL = {"song_title": "Calc.", "players": [
        {"difficulty": "MASTER", "perfect": 100, "great": 2, "good": 1,
         "bad": 0, "miss": 1}]}

    def test_match_and_mismatch(self):
        pred = {"results": [
            {"song_title": "Calc.", "song_difficulty": "MASTER",
             "perfect": 100, "great": 2, "good": 1, "bad": 0, "miss": 1}]}
        self.assertFalse(boxes.prediction_mismatch(self.LABEL, pred))
        pred["results"][0]["perfect"] = 99
        self.assertTrue(boxes.prediction_mismatch(self.LABEL, pred))

    def test_unknown_truth_difficulty_not_mismatch(self):
        label = {"song_title": "Calc.", "players": [
            {"difficulty": None, "perfect": 0, "great": 0, "good": 0,
             "bad": 0, "miss": 0}]}
        pred = {"results": [
            {"song_title": "Calc.", "song_difficulty": None,
             "perfect": 0, "great": 0, "good": 0, "bad": 0, "miss": 0}]}
        self.assertFalse(boxes.prediction_mismatch(label, pred))

    def test_not_comparable(self):
        self.assertIsNone(boxes.prediction_mismatch(None, {"results": []}))
        self.assertIsNone(boxes.prediction_mismatch(self.LABEL, None))


if __name__ == "__main__":
    unittest.main()
