"""versus_check.py と対戦判定 trace 記録の単体テスト。"""

import unittest

import trace_logic
from versus_check import classify_versus_tokens, scaled_strip_size


class ScaledStripSizeTest(unittest.TestCase):
    def test_wide_strip_scales_to_max_width(self):
        self.assertEqual(scaled_strip_size(2560, 256), (1280, 128))

    def test_narrow_strip_is_unchanged(self):
        self.assertEqual(scaled_strip_size(1024, 100), (1024, 100))
        self.assertEqual(scaled_strip_size(1280, 100), (1280, 100))

    def test_height_is_at_least_one_pixel(self):
        self.assertEqual(scaled_strip_size(100000, 10), (1280, 1))

    def test_custom_max_width(self):
        self.assertEqual(
            scaled_strip_size(2000, 500, max_width=1000), (1000, 250))


class ClassifyVersusTokensTest(unittest.TestCase):
    def test_win_and_lose_is_positive(self):
        result = classify_versus_tokens(
            [("WIN", 0.98), ("LOSE", 0.95), ("Song", 0.5)])
        self.assertTrue(result["positive"])
        self.assertIsNone(result["fallback_reason"])
        self.assertEqual(result["hit_confidence"]["win"], 0.98)
        self.assertEqual(result["hit_confidence"]["lose"], 0.95)
        self.assertIsNone(result["hit_confidence"]["draw"])

    def test_two_draws_is_positive(self):
        result = classify_versus_tokens(
            [("DRAW", 0.9), ("draw", 0.8)])
        self.assertTrue(result["positive"])
        self.assertEqual(result["draw_count"], 2)
        self.assertEqual(result["hit_confidence"]["draw"], 0.9)

    def test_substring_match_is_kept(self):
        # 従来通り部分文字列一致（WINS / LOSES でも陽性側に数える）
        result = classify_versus_tokens([("WINS", 0.9), ("LOSES", 0.9)])
        self.assertTrue(result["positive"])

    def test_partial_pair_needs_fallback(self):
        for tokens in ([("WIN", 0.9)], [("LOSE", 0.9), ("MASTER", 0.9)]):
            result = classify_versus_tokens(tokens)
            self.assertFalse(result["positive"])
            self.assertEqual(result["fallback_reason"], "partial_pair")

    def test_single_draw_needs_fallback(self):
        result = classify_versus_tokens([("DRAW", 0.9), ("Song", 0.5)])
        self.assertFalse(result["positive"])
        self.assertEqual(result["fallback_reason"], "single_draw")

    def test_near_tokens_need_fallback(self):
        for token in ("W1N", "WN", "WIM", "L0SE", "LSE", "LOSF",
                      "DRW", "DRAX"):
            result = classify_versus_tokens([(token, 0.7)])
            self.assertFalse(result["positive"], token)
            self.assertEqual(
                result["fallback_reason"], "near_token", token)

    def test_unrelated_tokens_do_not_fallback(self):
        result = classify_versus_tokens([
            ("MASTER", 0.99), ("Song", 0.9), ("IN", 0.9),
            ("ON", 0.9), ("WONDER", 0.9), ("12345", 0.9),
        ])
        self.assertFalse(result["positive"])
        self.assertIsNone(result["fallback_reason"])

    def test_empty_tokens(self):
        result = classify_versus_tokens([])
        self.assertFalse(result["positive"])
        self.assertIsNone(result["fallback_reason"])

    def test_text_only_tokens(self):
        result = classify_versus_tokens(["WIN", "LOSE"])
        self.assertTrue(result["positive"])
        self.assertIsNone(result["hit_confidence"]["win"])


class VersusCheckTraceTest(unittest.TestCase):
    def make_collector(self):
        return trace_logic.TraceCollector(
            image_sha256="a" * 64, width=2560, height=1170,
            assets_dir="/nonexistent")

    def test_record_shape_and_no_token_text(self):
        collector = self.make_collector()
        with trace_logic.timing_collector_context(collector):
            trace_logic.record_versus_check(
                "fallback_positive",
                fallback_reason="near_token",
                input_size=[2560, 187],
                scaled_size=[1280, 94],
                hit_confidence={"win": 0.98, "lose": 0.95, "draw": None},
                scaled_hit_confidence={
                    "win": None, "lose": None, "draw": None})
        record = collector.finalize([])
        versus = record["performance"]["versus_check"]
        self.assertEqual(versus["path"], "fallback_positive")
        self.assertEqual(versus["fallback_reason"], "near_token")
        self.assertEqual(versus["input_size"], [2560, 187])
        self.assertEqual(versus["scaled_size"], [1280, 94])
        self.assertEqual(versus["hit_confidence"]["win"], 0.98)
        self.assertIsNone(versus["scaled_hit_confidence"]["win"])

    def test_absent_when_not_recorded(self):
        collector = self.make_collector()
        record = collector.finalize([])
        self.assertIsNone(record["performance"]["versus_check"])

    def test_unknown_path_is_ignored(self):
        collector = self.make_collector()
        collector.versus_check("bogus", fallback_reason="bogus")
        record = collector.finalize([])
        self.assertIsNone(record["performance"]["versus_check"])

    def test_no_collector_is_noop(self):
        # trace 無効時（公開経路）は何もしない・落ちない
        trace_logic.record_versus_check("scaled_negative")


if __name__ == "__main__":
    unittest.main()
