"""Phase 1 トレース共通部品と公開境界のテスト。"""

import json
import os
import unittest
from unittest.mock import patch

import numpy as np

import api_guard
import trace_logic
from jacket_crop import detect_jacket_crop_with_info


class TraceAllowedTest(unittest.TestCase):
    def test_requires_operator_and_env_opt_in(self):
        with patch.dict(os.environ, {"OCR_API_KEY": "op"}, clear=True):
            self.assertFalse(api_guard.trace_allowed({"X-API-Key": "op"}))
        with patch.dict(
                os.environ,
                {"OCR_API_KEY": "op", "OCR_ALLOW_TRACE": "1"},
                clear=True):
            self.assertTrue(api_guard.trace_allowed({"X-API-Key": "op"}))
            self.assertFalse(api_guard.trace_allowed({"X-API-Key": "wrong"}))
            self.assertFalse(api_guard.trace_allowed({}))
            self.assertFalse(api_guard.trace_allowed(
                {"X-Nenelobo-Source": "labeling-app"}))

    def test_anonymous_debug_opt_in_does_not_allow_trace(self):
        with patch.dict(
                os.environ,
                {"OCR_ALLOW_DEBUG": "1", "OCR_ALLOW_TRACE": "1"},
                clear=True):
            self.assertTrue(api_guard.debug_allowed({}))
            self.assertFalse(api_guard.trace_allowed({}))


class CandidateSelectionTest(unittest.TestCase):
    def test_jacket_margin_and_threshold_override(self):
        candidates = [
            {"title": "Song A", "distance": 15},
            {"title": "Song B", "distance": 18},
        ]
        self.assertEqual(
            trace_logic.select_jacket_candidate(candidates),
            (None, "margin_too_small"))
        self.assertEqual(
            trace_logic.select_jacket_candidate(
                candidates, {"jacket_min_margin": 3}),
            ("Song A", "accepted"))
        self.assertEqual(
            trace_logic.select_jacket_candidate(
                [{"title": "Song A", "distance": 17}]),
            (None, "distance_over_threshold"))

    def test_title_null_and_threshold_override(self):
        candidates = [{
            "title": "Song A",
            "method": "levenshtein",
            "distance": 4,
        }]
        self.assertEqual(
            trace_logic.select_title_candidate(candidates),
            (None, "levenshtein_over_threshold"))
        self.assertEqual(
            trace_logic.select_title_candidate(
                candidates, {"title_levenshtein_max_distance": 4}),
            ("Song A", "levenshtein_threshold"))

    def test_title_phrase_competition_is_null(self):
        candidates = [
            {"title": "Song A", "method": "unique_phrase",
             "phrase_length": 5, "phrase": "abcde"},
            {"title": "Song B", "method": "unique_phrase",
             "phrase_length": 5, "phrase": "fghij"},
        ]
        selected, _reason = trace_logic.select_title_candidate(candidates)
        self.assertIsNone(selected)


class TitleArbitrationTest(unittest.TestCase):
    def arbitrate(self, jacket_distance, jacket_margin, ocr_reason,
                  ocr_distance=1):
        return trace_logic.arbitrate_title_candidates(
            jacket_title="Song A",
            jacket_candidates=[
                {"title": "Song A", "distance": jacket_distance},
                {"title": "Song B",
                 "distance": jacket_distance + jacket_margin},
            ],
            ocr_title="Song B",
            ocr_reason=ocr_reason,
            ocr_candidates=[{
                "title": "Song B", "method": "levenshtein",
                "distance": ocr_distance,
            }],
        )

    def test_weak_jacket_strong_ocr_selects_ocr(self):
        result = self.arbitrate(14, 7, "levenshtein_close")
        self.assertEqual(result["selected"], "Song B")
        self.assertEqual(result["reason"], "ocr_strong_jacket_weak")

    def test_strong_jacket_weak_ocr_selects_jacket(self):
        result = self.arbitrate(4, 14, "two_char_phrase")
        self.assertEqual(result["selected"], "Song A")

    def test_both_strong_conflict_is_null(self):
        result = self.arbitrate(8, 10, "levenshtein_close")
        self.assertIsNone(result["selected"])
        self.assertEqual(result["reason"], "conflict_both_strong")

    def test_agreement_unchanged(self):
        result = trace_logic.arbitrate_title_candidates(
            jacket_title="Song A",
            jacket_candidates=[{"title": "Song A", "distance": 14}],
            ocr_title="Song A", ocr_reason="two_char_phrase",
            ocr_candidates=[])
        self.assertEqual(result["selected"], "Song A")
        self.assertFalse(result["conflict"])


class JacketVeryStrongSkipTest(unittest.TestCase):
    def skip(self, candidates, *, jacket_title="Song A",
             is_portrait=False, label_difficulty="MASTER"):
        return trace_logic.should_skip_song_block_ocr(
            jacket_title=jacket_title,
            jacket_candidates=candidates,
            is_portrait=is_portrait,
            label_difficulty=label_difficulty)

    def candidates(self, distance, margin):
        return [
            {"title": "Song A", "distance": distance},
            {"title": "Song B", "distance": distance + margin},
        ]

    def test_boundary_distance_and_margin(self):
        self.assertTrue(self.skip(self.candidates(6, 12)))
        self.assertTrue(self.skip(self.candidates(0, 20)))
        self.assertFalse(self.skip(self.candidates(7, 12)))
        self.assertFalse(self.skip(self.candidates(6, 11)))

    def test_missing_jacket_or_candidates_do_not_skip(self):
        self.assertFalse(self.skip(
            self.candidates(6, 12), jacket_title=None))
        self.assertFalse(self.skip([]))
        self.assertFalse(self.skip(None))
        # 採用曲名が候補に無い場合は省略しない
        self.assertFalse(self.skip(
            [{"title": "Song B", "distance": 0},
             {"title": "Song C", "distance": 20}]))
        # 他候補が無く margin が取れない場合は省略しない
        self.assertFalse(self.skip([{"title": "Song A", "distance": 0}]))

    def test_same_title_candidates_excluded_from_margin(self):
        # 同名候補は margin 計算から除く（仲裁と同じ定義）
        self.assertTrue(self.skip([
            {"title": "Song A", "distance": 6},
            {"title": "Song A", "distance": 7},
            {"title": "Song B", "distance": 18},
        ]))
        self.assertFalse(self.skip([
            {"title": "Song A", "distance": 6},
            {"title": "Song A", "distance": 7},
            {"title": "Song B", "distance": 17},
        ]))

    def test_portrait_and_missing_label_do_not_skip(self):
        self.assertFalse(self.skip(
            self.candidates(6, 12), is_portrait=True))
        # ラベル候補なし・拮抗（select_label_difficulty が None）では
        # 全文OCRの難易度情報が要るため省略しない
        self.assertFalse(self.skip(
            self.candidates(6, 12), label_difficulty=None))

    def test_very_strong_jacket_wins_arbitration_regardless_of_ocr(self):
        # 省略の根拠: very strong 帯では OCR の強弱によらず
        # 最終曲名がジャケットになる
        for ocr_title, ocr_reason in (
                ("Song B", "levenshtein_close"),
                ("Song B", "unique_phrase"),
                ("Song B", "two_char_phrase"),
                ("Song B", "levenshtein_threshold"),
                (None, None)):
            result = trace_logic.arbitrate_title_candidates(
                jacket_title="Song A",
                jacket_candidates=self.candidates(6, 12),
                ocr_title=ocr_title,
                ocr_reason=ocr_reason,
                ocr_candidates=[{
                    "title": "Song B", "method": "levenshtein",
                    "distance": 0,
                }] if ocr_title else [])
            self.assertEqual(result["selected"], "Song A", ocr_reason)

    def test_skip_flag_recorded_without_title_text(self):
        collector = trace_logic.TraceCollector(
            image_sha256="c" * 64, width=1000, height=500,
            assets_dir="/nonexistent-assets")
        collector.flag(
            "song_block_ocr_skip_jacket_very_strong",
            executed=True, adopted=True)
        record = collector.finalize(
            [{"player": 1}], screen_type="single")
        flag = record["performance"]["fallbacks"][
            "song_block_ocr_skip_jacket_very_strong"]
        self.assertEqual(flag, {"executed": True, "adopted": True})


class JacketFrameCropStartTest(unittest.TestCase):
    # 2560x1170、枠 x270-443 / y22-195（マルチ実例と同程度の位置）
    FRAME = (270, 22, 443, 195)

    def crop_start(self, *, jacket_title=None, candidates=None,
                   crop_info="default", is_portrait=False,
                   width=2560, height=1170):
        if crop_info == "default":
            crop_info = {
                "method": "pink_frame_mask",
                "failure_reason": None,
                "frame_bbox": self.FRAME,
            }
        return trace_logic.jacket_frame_song_block_crop_start(
            jacket_title=jacket_title,
            jacket_candidates=candidates or [],
            jacket_crop_info=crop_info,
            image_width=width,
            image_height=height,
            is_portrait=is_portrait)

    def candidates(self, distance, margin):
        return [
            {"title": "Song A", "distance": distance},
            {"title": "Song B", "distance": distance + margin},
        ]

    def test_frame_right_edge_minus_pad(self):
        # 443 - 0.015*2560 = 443 - 38.4 → 404
        self.assertEqual(self.crop_start(), 404)

    def test_unmatched_jacket_still_uses_frame(self):
        # 照合不成立（曲名None）でも枠位置だけは代替に使える
        self.assertEqual(
            self.crop_start(jacket_title=None,
                            candidates=self.candidates(20, 2)),
            404)
        # 採用はあるが very strong でない場合も省略できる
        self.assertEqual(
            self.crop_start(jacket_title="Song A",
                            candidates=self.candidates(14, 7)),
            404)

    def test_dim_frame_projection_accepted(self):
        self.assertEqual(
            self.crop_start(crop_info={
                "method": "dim_frame_projection",
                "failure_reason": None,
                "frame_bbox": self.FRAME,
            }),
            404)

    def test_very_strong_keeps_label_ocr(self):
        # 全文OCR省略判定にラベル候補が要るため省略しない
        self.assertIsNone(
            self.crop_start(jacket_title="Song A",
                            candidates=self.candidates(6, 12)))

    def test_portrait_keeps_label_ocr(self):
        self.assertIsNone(self.crop_start(is_portrait=True))

    def test_untrusted_frame_keeps_label_ocr(self):
        for crop_info in (
                None,
                {},
                {"method": "pink_frame_mask",
                 "failure_reason": "frame_shape_rejected",
                 "frame_bbox": self.FRAME},
                {"method": "custom_frame_mask",
                 "failure_reason": None,
                 "frame_bbox": self.FRAME},
                {"method": "pink_frame_mask",
                 "failure_reason": None,
                 "frame_bbox": None},
                {"method": "pink_frame_mask",
                 "failure_reason": None,
                 "frame_bbox": (270, 22, 443)},
        ):
            self.assertIsNone(
                self.crop_start(crop_info=crop_info), crop_info)

    def test_out_of_range_frame_keeps_label_ocr(self):
        for frame in (
                (270, 22, 900, 195),    # 右端が右すぎる
                (10, 22, 100, 195),     # 右端が左すぎる
                (270, 300, 443, 470),   # 枠が下すぎる
                (443, 22, 270, 195),    # x0 > x1
        ):
            self.assertIsNone(
                self.crop_start(crop_info={
                    "method": "pink_frame_mask",
                    "failure_reason": None,
                    "frame_bbox": frame,
                }),
                frame)

    def test_skip_flags_recorded_without_title_text(self):
        collector = trace_logic.TraceCollector(
            image_sha256="d" * 64, width=2560, height=1170,
            assets_dir="/nonexistent-assets")
        collector.flag(
            "song_block_label_ocr_skip_jacket_frame",
            executed=True, adopted=True)
        collector.flag(
            "song_block_label_ocr_fallback_after_frame_crop",
            executed=True, adopted=False)
        record = collector.finalize(
            [{"player": 1}], screen_type="single")
        fallbacks = record["performance"]["fallbacks"]
        self.assertEqual(
            fallbacks["song_block_label_ocr_skip_jacket_frame"],
            {"executed": True, "adopted": True})
        self.assertEqual(
            fallbacks["song_block_label_ocr_fallback_after_frame_crop"],
            {"executed": True, "adopted": False})


class OcrTotalNotesValidationTest(unittest.TestCase):
    CHARTS = {
        "Song A": {"MASTER": 100, "EXPERT": 80},
        "Song B": {"MASTER": 90},
    }

    def validate(self, candidates, total, **kwargs):
        return trace_logic.validate_ocr_title_total_notes(
            selected_title="Song A", candidates=candidates,
            total_notes=total, master_charts=self.CHARTS, **kwargs)

    def test_match_keeps_title(self):
        result = self.validate(
            [{"title": "Song A", "method": "levenshtein",
              "distance": 1}], 100)
        self.assertEqual(result["decision"], "match")
        self.assertEqual(result["selected"], "Song A")

    def test_custom_chart_mismatch_keeps_title(self):
        # カスタム譜面想定: 曲名は正解だが総ノーツが公式と違う。
        # 次候補が無ければ曲名を維持する。
        result = self.validate(
            [{"title": "Song A", "method": "levenshtein",
              "distance": 0}], 123)
        self.assertEqual(result["decision"], "mismatch_kept")
        self.assertEqual(result["selected"], "Song A")

    def test_custom_difficulty_label_skips_validation(self):
        result = self.validate(
            [{"title": "Song A", "method": "levenshtein",
              "distance": 0}], 123, label_difficulty="APPEND")
        self.assertEqual(result["decision"], "unknown")
        self.assertEqual(result["reason"], "custom_chart_suspected")
        self.assertEqual(result["selected"], "Song A")

    def test_strong_next_candidate_switches(self):
        result = self.validate([
            {"title": "Song A", "method": "levenshtein",
             "distance": 2},
            {"title": "Song B", "method": "levenshtein",
             "distance": 1},
        ], 90)
        self.assertEqual(
            result["decision"], "mismatch_next_candidate")
        self.assertEqual(result["selected"], "Song B")

    def test_weak_next_candidate_does_not_switch(self):
        result = self.validate([
            {"title": "Song A", "method": "levenshtein",
             "distance": 0},
            {"title": "Song B", "method": "levenshtein",
             "distance": 3},
        ], 90)
        self.assertEqual(result["decision"], "mismatch_kept")
        self.assertEqual(result["selected"], "Song A")

    def test_unreliable_counts_keep_title(self):
        result = self.validate([
            {"title": "Song A", "method": "levenshtein",
             "distance": 2},
            {"title": "Song B", "method": "levenshtein",
             "distance": 1},
        ], 90, counts_reliable=False)
        self.assertEqual(result["decision"], "unknown")
        self.assertEqual(result["selected"], "Song A")

    def test_missing_counts_keep_title(self):
        result = self.validate(
            [{"title": "Song A", "method": "levenshtein",
              "distance": 0}], None)
        self.assertEqual(result["decision"], "unknown")
        self.assertEqual(result["selected"], "Song A")


class TraceCollectorTest(unittest.TestCase):
    def test_finalize_strips_private_fields_and_caps(self):
        collector = trace_logic.TraceCollector(
            image_sha256="a" * 64, width=1000, height=500,
            assets_dir="/nonexistent-assets")
        capped = collector.cap("tokens", list(range(10)), 3)
        self.assertEqual(capped, [0, 1, 2])
        record = collector.finalize([{
            "player": 1,
            "song_title": "Song A",
            "song_difficulty": "MASTER",
            "perfect": 10,
            "great": 0,
            "good": 0,
            "bad": 0,
            "miss": 0,
            "score": 30,
            "name": "Secret Player",
            "name_image_base64": "secret-image",
        }], screen_type="multi")
        dumped = json.dumps(record, ensure_ascii=False)
        self.assertNotIn("Secret Player", dumped)
        self.assertNotIn("secret-image", dumped)
        self.assertEqual(record["image_id"], "sha256:" + "a" * 64)
        self.assertEqual(record["truncation"]["tokens"]["total"], 10)
        self.assertIn("total", record["timings_ms"])
        self.assertTrue(record["config_hash"])
        self.assertTrue(record["master_data"]["musics.json"]["missing"])


class CountsLenientEarlyStopTest(unittest.TestCase):
    def test_records_recipe_counts_and_purpose_only(self):
        collector = trace_logic.TraceCollector(
            image_sha256="c" * 64, width=1800, height=1080,
            assets_dir="/nonexistent-assets")
        with trace_logic.timing_collector_context(collector):
            trace_logic.record_counts_lenient_early_stop(
                recipes_run=2, recipes_total=7,
                purpose="counts_lenient_fallback")
            trace_logic.record_counts_lenient_early_stop(
                recipes_run=1, recipes_total=7,
                purpose="unknown_purpose")
        record = collector.finalize([], screen_type="single")
        stops = record["performance"]["counts_lenient_early_stops"]
        self.assertEqual(stops, [
            {"recipes_run": 2, "recipes_total": 7,
             "purpose": "counts_lenient_fallback"},
            {"recipes_run": 1, "recipes_total": 7, "purpose": None},
        ])


class StageTimingTest(unittest.TestCase):
    def make_collector(self):
        return trace_logic.TraceCollector(
            image_sha256="b" * 64, width=1000, height=2000,
            assets_dir="/nonexistent-assets")

    def test_stage_accumulates_nested_and_residual(self):
        collector = self.make_collector()
        collector.set_request_timing(
            queue_wait_ms=12.5, image_decode_ms=3.25)
        with collector.stage("counts"):
            with collector.stage("counts_fixed_attempts"):
                pass
            with collector.stage("counts_fixed_attempts"):
                pass
        with self.assertRaises(RuntimeError):
            with collector.stage("jacket"):
                raise RuntimeError("boom")
        record = collector.finalize(
            [{"player": 1, "song_title": "Song A"}],
            screen_type="single", layout="portrait", player_count=1)
        perf = record["performance"]
        self.assertEqual(perf["queue_wait_ms"], 12.5)
        self.assertEqual(perf["image_decode_ms"], 3.25)
        self.assertEqual(perf["layout"], "portrait")
        self.assertEqual(perf["player_count"], 1)
        self.assertEqual(perf["stage_calls"]["counts_fixed_attempts"], 2)
        self.assertIn("counts", perf["top_level_stages"])
        self.assertNotIn(
            "counts_fixed_attempts", perf["top_level_stages"])
        self.assertIn("jacket", record["timings_ms"])
        self.assertAlmostEqual(
            perf["accounted_ms"] + perf["residual_ms"],
            perf["execution_ms"], places=2)
        self.assertAlmostEqual(
            perf["request_measured_ms"],
            12.5 + 3.25 + perf["execution_ms"], places=2)

    def test_ocr_call_counts_pixels_and_errors(self):
        collector = self.make_collector()
        with trace_logic.timing_collector_context(collector):
            with trace_logic.timing_ocr_call(
                    "en", "counts_fixed", shape=(10, 20, 3)):
                pass
            with self.assertRaises(ValueError):
                with trace_logic.timing_ocr_call(
                        "jp_en", "player_name", shape=(5, 4)):
                    raise ValueError("ocr failed")
        # collector 無効時は素通しで、例外もそのまま伝播する
        with trace_logic.timing_stage("counts"):
            pass
        record = collector.finalize([], screen_type="unknown_no_label_regions")
        ocr = record["performance"]["ocr_calls"]
        self.assertEqual(ocr["count"], 2)
        self.assertEqual(ocr["pixels_total"], 220)
        self.assertEqual(ocr["pixels_max"], 200)
        self.assertEqual(ocr["by_reader"]["en"]["count"], 1)
        self.assertEqual(
            ocr["by_purpose"]["player_name"]["errors"], 1)
        self.assertEqual(record["performance"]["layout"], "no_result")
        dumped = json.dumps(record["performance"], ensure_ascii=False)
        self.assertNotIn("Song", dumped)

    def test_label_retry_attempts_recorded_only_with_collector(self):
        collector = self.make_collector()
        # collector 無効時は何も記録されない（公開経路に漏らさない）
        trace_logic.record_label_retry_attempt(0, 100.0, 1, 1)
        with trace_logic.timing_collector_context(collector):
            trace_logic.record_label_retry_attempt(0, 1234.5678, 0, 0)
            trace_logic.record_label_retry_attempt(
                1, 2000.0, 1, 1, error=False)
            trace_logic.record_label_retry_attempt(
                2, 10.0, 0, 0, error=True)
        record = collector.finalize(
            [{"player": 1}], screen_type="single")
        attempts = record["performance"]["label_retry_attempts"]
        self.assertEqual(
            [(a["index"], a["perfect_count"], a["miss_count"],
              a["error"]) for a in attempts],
            [(0, 0, 0, False), (1, 1, 1, False), (2, 0, 0, True)])
        self.assertEqual(attempts[0]["elapsed_ms"], 1234.568)
        # index・時間・件数・呼び出し連番・範囲だけ。OCR本文等は含めない
        self.assertEqual(
            set(attempts[0]),
            {"index", "elapsed_ms", "perfect_count", "miss_count",
             "error", "call_id", "scope"})

    def test_fallback_flags_derive_from_trace(self):
        collector = self.make_collector()
        collector.set("title_fallback", {
            "executed": True,
            "title_source": "ocr_wide",
            "portrait": {"executed": True},
        })
        collector.flag(
            "label_easyocr_supplement", executed=True, adopted=True)
        record = collector.finalize(
            [{"player": 1}], screen_type="multi")
        fallbacks = record["performance"]["fallbacks"]
        self.assertTrue(fallbacks["title_wide_fallback"]["executed"])
        self.assertTrue(fallbacks["title_wide_fallback"]["adopted"])
        self.assertTrue(
            fallbacks["title_portrait_fallback"]["executed"])
        self.assertTrue(
            fallbacks["label_easyocr_supplement"]["adopted"])
        self.assertEqual(record["performance"]["layout"], "multi")


class JacketCropInfoTest(unittest.TestCase):
    def test_pink_frame_bbox_and_method(self):
        img = np.zeros((600, 1000, 3), dtype=np.uint8)
        # BGRでピンク枠相当。枠の内側は別色にする。
        img[10:110, 20:120] = (220, 120, 240)
        img[25:95, 35:105] = (30, 30, 30)
        crop, info = detect_jacket_crop_with_info(img)
        self.assertIsNotNone(crop)
        self.assertEqual(info["method"], "pink_frame_mask")
        self.assertIsNotNone(info["bbox"])
        self.assertGreater(info["mask_pixels"], 100)

    def test_portrait_like_no_frame_failure_reason(self):
        img = np.zeros((1200, 600, 3), dtype=np.uint8)
        crop, info = detect_jacket_crop_with_info(img)
        self.assertIsNone(crop)
        self.assertEqual(info["failure_reason"], "frame_mask_too_small")


if __name__ == "__main__":
    unittest.main()
