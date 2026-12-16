"""count_correction の単体テスト。

実行: python3 -m unittest test_count_correction
（result-calc コンテナには同梱されるが、通常起動では使われない）
"""

import unittest

from count_correction import (
    choose_counts,
    exact_match_candidate,
    merge_label_positions,
    pair_label_positions,
    residual_correction,
)

# 生きる実例（2026-12-16 マルチ）: MASTER 総ノーツ704 / APPEND 1131
IKIRU_TOTALS = {181, 165, 379, 536, 704, 1131}


class ExactMatchTest(unittest.TestCase):
    def test_append_great_911_vs_correct_candidate(self):
        # GREAT 0021 を 911 と誤読した候補と、正しく読めた候補
        candidates = [
            ([1106, 911, 0, 0, 4], 0.5, "fixed[0]", ["1106", "911", "0", "0", "0004"]),
            ([1106, 21, 0, 0, 4], 0.987, "lenient", None),
        ]
        chosen = choose_counts(candidates, IKIRU_TOTALS)
        self.assertEqual(chosen[0], [1106, 21, 0, 0, 4])
        self.assertIn("総ノーツ数一致", chosen[1])

    def test_master_great_1_vs_correct_candidate(self):
        candidates = [
            ([678, 1, 0, 0, 8], 0.5, "fixed[0]", ["0678", "1", "0", "0", "0008"]),
            ([678, 18, 0, 0, 8], 0.977, "lenient", None),
            ([678, 8, 0, 4, 8], 0.846, "lenient", None),
        ]
        chosen = choose_counts(candidates, IKIRU_TOTALS)
        self.assertEqual(chosen[0], [678, 18, 0, 0, 8])

    def test_no_match_returns_none(self):
        candidates = [([1106, 911, 0, 0, 4], 0.5, "fixed[0]", None)]
        self.assertIsNone(exact_match_candidate(candidates, IKIRU_TOTALS))
        self.assertIsNone(choose_counts(candidates, IKIRU_TOTALS))

    def test_empty_totals_returns_none(self):
        candidates = [([704, 0, 0, 0, 0], 0.99, "lenient", None)]
        self.assertIsNone(choose_counts(candidates, set()))


class ResidualCorrectionTest(unittest.TestCase):
    def test_append_residual_when_no_exact_candidate(self):
        # 正解候補が無くても、割れているのが GREAT だけなら残差で直せる
        candidates = [
            ([1106, 911, 0, 0, 4], 0.5, "fixed[0]",
             ["1106", "911", "0", "0", "0004"]),
            ([1106, 0, 0, 0, 4], 0.49, "fixed[1]",
             ["1106", "00", "0", "0", "0004"]),
        ]
        chosen = choose_counts(candidates, IKIRU_TOTALS)
        self.assertEqual(chosen[0], [1106, 21, 0, 0, 4])
        self.assertIn("残差補正", chosen[1])

    def test_master_residual_great_1_to_18(self):
        candidates = [
            ([678, 1, 0, 0, 8], 0.5, "fixed[0]",
             ["0678", "1", "0", "0", "0008"]),
            ([678, 0, 0, 0, 8], 0.49, "fixed[1]",
             ["0678", "0", "0", "0", "0008"]),
        ]
        chosen = choose_counts(candidates, IKIRU_TOTALS)
        self.assertEqual(chosen[0], [678, 18, 0, 0, 8])

    def test_no_residual_when_multiple_fields_vary(self):
        candidates = [
            ([678, 1, 0, 0, 8], 0.5, "fixed[0]", None),
            ([678, 8, 0, 4, 8], 0.846, "lenient", None),
        ]
        self.assertIsNone(residual_correction(candidates, IKIRU_TOTALS))

    def test_no_residual_when_perfect_varies(self):
        candidates = [
            ([678, 18, 0, 0, 8], 0.5, "fixed[0]", None),
            ([679, 18, 0, 0, 8], 0.49, "fixed[1]", None),
        ]
        # 合計704の候補が exact で選ばれるので残差自体を直接見る
        self.assertIsNone(residual_correction(candidates, IKIRU_TOTALS))

    def test_no_residual_when_single_candidate(self):
        candidates = [
            ([1106, 911, 0, 0, 4], 0.5, "fixed[0]",
             ["1106", "911", "0", "0", "0004"]),
        ]
        self.assertIsNone(residual_correction(candidates, IKIRU_TOTALS))

    def test_no_residual_when_ambiguous(self):
        # GREAT 10 -> 25（合計115）も 28（合計118）も桁違い2以内で
        # 一意に決まらないため補正しない
        candidates = [
            ([100, 10, 0, 0, 0], 0.5, "fixed[0]",
             ["0100", "0010", "0", "0", "0"]),
            ([100, 0, 0, 0, 0], 0.49, "fixed[1]",
             ["0100", "0", "0", "0", "0"]),
        ]
        self.assertIsNone(residual_correction(candidates, {115, 118}))

    def test_no_residual_when_digits_too_different(self):
        # GREAT 555 -> 21 は 4 桁表記で 3 桁違い（0555 vs 0021）なので不可
        candidates = [
            ([1106, 555, 0, 0, 4], 0.5, "fixed[0]",
             ["1106", "0555", "0", "0", "0004"]),
            ([1106, 0, 0, 0, 4], 0.49, "fixed[1]",
             ["1106", "0", "0", "0", "0004"]),
        ]
        self.assertIsNone(residual_correction(candidates, IKIRU_TOTALS))


class LabelPositionTest(unittest.TestCase):
    def test_merge_adds_missing_disconnected_column(self):
        existing = [(118, 582, 128, 32), (444, 581, 130, 32),
                    (772, 582, 130, 32), (1426, 582, 130, 32)]
        supplement = [(118, 582, 128, 32), (444, 581, 130, 32),
                      (772, 582, 130, 32), (1100, 582, 130, 32),
                      (1426, 582, 130, 32)]
        merged = merge_label_positions(existing, supplement)
        self.assertEqual([p[0] for p in merged],
                         [118, 444, 772, 1100, 1426])

    def test_pair_by_nearest_x(self):
        perfect = [(1426, 582, 130, 32), (118, 582, 128, 32),
                   (1100, 582, 130, 32)]
        miss = [(1100, 786, 72, 30), (1426, 786, 74, 30),
                (118, 784, 72, 32)]
        pairs = pair_label_positions(perfect, miss)
        self.assertEqual([(p[0], m[0]) for p, m in pairs],
                         [(118, 118), (1100, 1100), (1426, 1426)])


if __name__ == "__main__":
    unittest.main()
