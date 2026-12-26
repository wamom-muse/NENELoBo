"""ocr_speedup.py の純粋ロジック単体テスト。"""

import unittest

from ocr_speedup import (
    evaluate_tesseract_counts,
    label_band_bounds,
    offset_positions,
    select_fuzzy_label_pair,
    should_skip_unsharp,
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
        self.assertEqual(result["values"], [900, 50, 10, 5, 5])
        self.assertEqual(result["min_confidence"], 95.0)
        self.assertTrue(result["sum_match"])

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

    def test_low_confidence(self):
        tokens = self.tokens([900, 50, 10, 5, 5])
        tokens[2] = ("10", 79)
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "low_confidence")
        self.assertEqual(result["min_confidence"], 79.0)
        # 合計は一致している（閾値を緩めたら採用できた件として数える）
        self.assertTrue(result["sum_match"])

    def test_missing_confidence_is_low(self):
        tokens = self.tokens([900, 50, 10, 5, 5])
        tokens[0] = ("900", "-1")
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "low_confidence")

    def test_sum_mismatch(self):
        result = evaluate_tesseract_counts(
            self.tokens([900, 50, 10, 5, 5]), {1000})
        self.assertEqual(result["reason"], "sum_mismatch")
        self.assertFalse(result["sum_match"])

    def test_non_digit_tokens_are_skipped(self):
        tokens = [("", 95)] + self.tokens([900, 50, 10, 5, 5])
        result = evaluate_tesseract_counts(tokens, {970})
        self.assertEqual(result["reason"], "adopted")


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


if __name__ == "__main__":
    unittest.main()
