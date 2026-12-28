"""ocr_speedup.py の純粋ロジック単体テスト。"""

import unittest

from ocr_speedup import (
    BLUR_LABEL_OCR_CANVAS_SIZE,
    COUNTS_OCR_CANVAS_SIZE,
    VERSUS_LABEL_OCR_CANVAS_SIZE,
    cap_counts_resize_ratio,
    evaluate_tesseract_counts,
    extract_versus_label_boxes,
    label_band_bounds,
    offset_positions,
    select_fuzzy_label_pair,
    should_fallback_versus_labels,
    should_retry_tesseract_counts,
    should_skip_unsharp,
    should_stop_lenient_recipes,
)


class LabelBandTest(unittest.TestCase):
    def test_bounds_for_normalized_image(self):
        self.assertEqual(label_band_bounds(1080), (410, 993))

    def test_bounds_never_empty(self):
        self.assertEqual(label_band_bounds(0), (0, 0))
        y0, y1 = label_band_bounds(10)
        self.assertLess(y0, y1)

    def test_offset_positions(self):
        self.assertEqual(
            offset_positions([(118, 172, 100, 30)], 410),
            [(118, 582, 100, 30)])


class EvaluateTesseractCountsTest(unittest.TestCase):
    def tokens(self, values, conf=95):
        return [(str(v), conf) for v in values]

    def test_adopted_when_sum_matches_and_confident(self):
        result = evaluate_tesseract_counts(
            self.tokens([900, 50, 10, 5, 5]), {970})
        self.assertEqual(result["reason"], "adopted")
        self.assertEqual(result["adopt_path"], "all_high_confidence")
        self.assertEqual(result["values"], [900, 50, 10, 5, 5])
        self.assertEqual(result["min_confidence"], 95.0)
        self.assertTrue(result["sum_match"])

    def test_adopted_relaxed_with_one_low_confidence(self):
        # 4つが70以上＋1つが0でも、合計一致なら緩和経路で採用
        tokens = self.tokens([900, 50, 10, 5, 5], conf=75)
        tokens[2] = ("10", 0)
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "adopted")
        self.assertEqual(result["adopt_path"], "relaxed")
        self.assertEqual(result["values"], [900, 50, 10, 5, 5])
        self.assertEqual(result["min_confidence"], 0.0)

    def test_adopted_relaxed_when_all_between_70_and_80(self):
        # 旧条件（全トークン80以上）では落ちた形も緩和経路で採用
        result = evaluate_tesseract_counts(
            self.tokens([900, 50, 10, 5, 5], conf=75), {970})
        self.assertEqual(result["reason"], "adopted")
        self.assertEqual(result["adopt_path"], "relaxed")

    def test_adopted_relaxed_with_one_missing_confidence(self):
        # confidence欠落は70以上に数えないが、残り1つの枠では許容
        tokens = self.tokens([900, 50, 10, 5, 5])
        tokens[0] = ("900", "-1")
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "adopted")
        self.assertEqual(result["adopt_path"], "relaxed")

    def test_fewer_than_5(self):
        result = evaluate_tesseract_counts(
            self.tokens([900, 50, 10]), {960})
        self.assertEqual(result["reason"], "fewer_than_5")
        self.assertIsNone(result["values"])
        self.assertIsNone(result["sum_match"])

    def test_invalid_values(self):
        for values in ([0, 50, 10, 5, 5], [100, 150, 0, 0, 0]):
            result = evaluate_tesseract_counts(
                self.tokens(values), {sum(values)})
            self.assertEqual(result["reason"], "invalid_values")

    def test_low_confidence_when_only_three_confident(self):
        # 70以上が3つだけなら合計一致でも不採用
        tokens = self.tokens([900, 50, 10, 5, 5])
        tokens[2] = ("10", 0)
        tokens[3] = ("5", 69)
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "low_confidence")
        self.assertIsNone(result["adopt_path"])
        self.assertEqual(result["min_confidence"], 0.0)
        # 合計は一致している（緩和の余地として数える）
        self.assertTrue(result["sum_match"])

    def test_missing_confidences_are_not_confident(self):
        # confidence欠落が2つあると70以上は3つだけになり不採用
        tokens = self.tokens([900, 50, 10, 5, 5])
        tokens[0] = ("900", "-1")
        tokens[1] = ("50", "")
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "low_confidence")

    def test_sum_mismatch(self):
        result = evaluate_tesseract_counts(
            self.tokens([900, 50, 10, 5, 5]), {1000})
        self.assertEqual(result["reason"], "sum_mismatch")
        self.assertFalse(result["sum_match"])

    def test_sum_mismatch_not_adopted_even_relaxed(self):
        # 1つ低confidenceでも合計不一致なら不採用
        tokens = self.tokens([900, 50, 10, 5, 5])
        tokens[2] = ("10", 0)
        result = evaluate_tesseract_counts(tokens, {1000})
        self.assertEqual(result["reason"], "sum_mismatch")
        self.assertIsNone(result["values"])

    def test_non_digit_tokens_are_skipped(self):
        tokens = [("", 95)] + self.tokens([900, 50, 10, 5, 5])
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "adopted")


class RetryTesseractCountsTest(unittest.TestCase):
    def test_retry_only_on_sum_mismatch(self):
        self.assertTrue(should_retry_tesseract_counts("sum_mismatch"))
        for reason in ("adopted", "fewer_than_5", "invalid_values",
                       "low_confidence", "error"):
            self.assertFalse(should_retry_tesseract_counts(reason))


class FuzzyLabelPairTest(unittest.TestCase):
    def test_selects_best_and_validates_positions(self):
        pair = select_fuzzy_label_pair(
            [(1, -0.9, (100, 500, 260, 530)),
             (0, -0.8, (118, 582, 278, 612))],
            [(0, -0.9, (118, 786, 200, 816))],
            1800, 1080)
        self.assertEqual(pair[0], (118, 582, 278, 612))
        self.assertEqual(pair[2:], (0, 0))
        self.assertTrue(should_skip_unsharp(pair))

    def test_rejects_misaligned_pair(self):
        pair = select_fuzzy_label_pair(
            [(0, -0.9, (118, 582, 278, 612))],
            [(0, -0.9, (400, 786, 482, 816))],
            1800, 1080)
        self.assertIsNone(pair)
        self.assertFalse(should_skip_unsharp(pair))

    def test_no_skip_when_distance_positive(self):
        pair = select_fuzzy_label_pair(
            [(1, -0.9, (118, 582, 278, 612))],
            [(0, -0.9, (118, 786, 200, 816))],
            1800, 1080)
        self.assertIsNotNone(pair)
        self.assertFalse(should_skip_unsharp(pair))



class BlurLabelCanvasSizeTest(unittest.TestCase):
    def test_canvas_caps_default_magnification(self):
        # 探索画像は常に幅1080（1800の左60%）。既定 mag_ratio 1.5
        # では検出幅1620になるため、上限はそれ未満で、かつ元画像幅
        # 以上（縮小はしない）に保つ。
        self.assertEqual(BLUR_LABEL_OCR_CANVAS_SIZE, 1280)
        self.assertGreaterEqual(BLUR_LABEL_OCR_CANVAS_SIZE, 1080)
        self.assertLess(BLUR_LABEL_OCR_CANVAS_SIZE, 1080 * 1.5)


class VersusLabelCanvasSizeTest(unittest.TestCase):
    def test_canvas_caps_default_magnification(self):
        # 探索範囲は1800の中央50%で幅900。既定 mag_ratio 1.5
        # では検出幅1350になるため、上限はそれ未満で、かつ元画像
        # 幅以上（縮小はしない）に保つ。
        self.assertEqual(VERSUS_LABEL_OCR_CANVAS_SIZE, 1280)
        self.assertGreaterEqual(VERSUS_LABEL_OCR_CANVAS_SIZE, 900)
        self.assertLess(VERSUS_LABEL_OCR_CANVAS_SIZE, 900 * 1.5)

    def test_extract_boxes_with_offset(self):
        results = [
            ([[10, 20], [110, 20], [110, 50], [10, 50]],
             "PERFECT", 0.9),
            ([[10, 200], [80, 200], [80, 230], [10, 230]],
             "miss", 0.8),
            ([[10, 300], [80, 300], [80, 330], [10, 330]],
             "MISS", 0.7),
        ]
        perfect, miss = extract_versus_label_boxes(results, 450, 270)
        self.assertEqual(perfect, (460, 290, 560, 320))
        # 最初の MISS を採用する
        self.assertEqual(miss, (460, 470, 530, 500))

    def test_fallback_unless_both_labels_found(self):
        box = (0, 0, 10, 10)
        self.assertFalse(should_fallback_versus_labels(box, box))
        self.assertTrue(should_fallback_versus_labels(box, None))
        self.assertTrue(should_fallback_versus_labels(None, box))
        self.assertTrue(should_fallback_versus_labels(None, None))


class CountsOcrCanvasSizeTest(unittest.TestCase):
    def test_canvas_caps_default_magnification(self):
        # 判定数列の右半分は1800x1080正規化後で長辺約400px。
        # 既定 mag_ratio 1.5 では検出長辺約600になるため、上限は
        # それ未満で、かつ元画像の長辺以上（縮小はしない）に保つ。
        self.assertEqual(COUNTS_OCR_CANVAS_SIZE, 512)
        self.assertGreaterEqual(COUNTS_OCR_CANVAS_SIZE, 400)
        self.assertLess(COUNTS_OCR_CANVAS_SIZE, 400 * 1.5)


class StopLenientRecipesTest(unittest.TestCase):
    def test_stops_when_sum_matches_total(self):
        self.assertTrue(should_stop_lenient_recipes(
            [900, 50, 10, 5, 5], {970, 1200}))

    def test_continues_when_sum_mismatches(self):
        self.assertFalse(should_stop_lenient_recipes(
            [900, 50, 10, 5, 6], {970, 1200}))

    def test_never_stops_without_totals(self):
        self.assertFalse(should_stop_lenient_recipes(
            [900, 50, 10, 5, 5], set()))
        self.assertFalse(should_stop_lenient_recipes(
            [900, 50, 10, 5, 5], None))
        self.assertFalse(should_stop_lenient_recipes([], {970}))


class CapCountsResizeRatioTest(unittest.TestCase):
    def test_caps_above_one(self):
        self.assertEqual(cap_counts_resize_ratio(1.5), 1.0)
        self.assertEqual(cap_counts_resize_ratio(1.3), 1.0)
        self.assertEqual(cap_counts_resize_ratio(1.1), 1.0)

    def test_keeps_at_or_below_one(self):
        self.assertEqual(cap_counts_resize_ratio(1.0), 1.0)
        self.assertEqual(cap_counts_resize_ratio(0.8), 0.8)


if __name__ == "__main__":
    unittest.main()
