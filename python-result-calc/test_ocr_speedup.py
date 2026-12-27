"""ocr_speedup.py の純粋ロジック単体テスト。"""

import unittest

from ocr_speedup import (
    evaluate_tesseract_counts,
    label_band_bounds,
    offset_positions,
    select_fuzzy_label_pair,
    select_tesseract_difficulty_labels,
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


class SelectTesseractDifficultyLabelsTest(unittest.TestCase):
    LABELS = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]

    def token(self, text, conf=95, left=100, top=10, width=120, height=30):
        return {"text": text, "confidence": conf, "left": left,
                "top": top, "width": width, "height": height}

    def select(self, tokens):
        return select_tesseract_difficulty_labels(tokens, self.LABELS)

    def test_adopts_exact_label_and_normalizes_confidence(self):
        adopted = self.select([self.token("MASTER", conf=95, left=321)])
        self.assertEqual(len(adopted), 1)
        self.assertEqual(adopted[0]["difficulty"], "MASTER")
        self.assertEqual(adopted[0]["confidence"], 0.95)
        self.assertEqual(adopted[0]["left"], 321)

    def test_adopts_lowercase_and_boundary_confidence(self):
        adopted = self.select([self.token("append", conf=70)])
        self.assertEqual([a["difficulty"] for a in adopted], ["APPEND"])
        self.assertEqual(adopted[0]["confidence"], 0.70)

    def test_rejects_low_or_missing_confidence(self):
        self.assertEqual(self.select([self.token("MASTER", conf=69.9)]), [])
        self.assertEqual(self.select([self.token("MASTER", conf=-1)]), [])
        self.assertEqual(self.select([self.token("MASTER", conf="x")]), [])

    def test_rejects_non_label_tokens(self):
        tokens = [self.token("MASTE"), self.token("MASTERX"),
                  self.token(""), self.token("LV")]
        self.assertEqual(self.select(tokens), [])

    def test_returns_all_adopted_for_caller_to_pick_max(self):
        tokens = [self.token("HARD", conf=75, left=50),
                  self.token("MASTER", conf=100, left=300),
                  self.token("EASY", conf=60, left=10)]
        adopted = self.select(tokens)
        self.assertEqual(
            [a["difficulty"] for a in adopted], ["HARD", "MASTER"])
        best = max(adopted, key=lambda a: a["confidence"])
        self.assertEqual(best["difficulty"], "MASTER")
        self.assertEqual(best["confidence"], 1.0)

    def test_rejects_broken_geometry(self):
        self.assertEqual(self.select([self.token("MASTER", width=0)]), [])
        self.assertEqual(self.select([self.token("MASTER", left="x")]), [])
        token = self.token("MASTER")
        del token["top"]
        self.assertEqual(self.select([token]), [])


if __name__ == "__main__":
    unittest.main()
