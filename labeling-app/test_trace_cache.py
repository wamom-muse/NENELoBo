"""Phase 1 トレース保存・キャッシュ再評価のテスト。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import evaluation
import trace_cache
import trace_evaluate


def counts_candidate(values, phase="fixed", confidence=0.5,
                     source="fixed[0]", raw=None):
    return {
        "values": list(values),
        "total": sum(values),
        "confidence": confidence,
        "source": source,
        "recipe": source,
        "raw_texts": raw,
        "generation_phase": phase,
    }


def make_trace(**overrides):
    trace = {
        "trace_version": 1,
        "image_id": "sha256:" + "a" * 64,
        "image": {"width": 1920, "height": 1080, "aspect_ratio": 1.777778},
        "screen_type": "single",
        "code_version": "test-code",
        "master_data": {"musics.json": {"sha256": "x", "bytes": 1}},
        "thresholds": dict(trace_cache.DEFAULT_THRESHOLDS),
        "config_hash": "config-a",
        "timings_ms": {"total": 1.0},
        "regions": {},
        "jacket": {
            "selected": None,
            "reason": "margin_too_small",
            "candidates": [
                {"title": "Song A", "distance": 10},
                {"title": "Song B", "distance": 13},
            ],
        },
        "title": {
            "ocr_selected": None,
            "ocr_reason": "levenshtein_over_threshold",
            "candidates": [{
                "title": "Song A",
                "method": "levenshtein",
                "distance": 4,
            }],
        },
        "difficulty": {
            "label_candidates": [],
            "label_difficulty": None,
            "is_multi": False,
            "players": [],
        },
        "master_charts": {
            "Song A": {"MASTER": 100, "EXPERT": 80},
            "Song B": {"MASTER": 90},
        },
        "players": [{
            "player": 1,
            "counts_candidates": [
                counts_candidate([90, 10, 0, 0, 0])],
            "selected_counts": [90, 10, 0, 0, 0],
            "selection": "first_fixed_candidate",
            "counts_corrected": False,
        }],
        "arbitration": {},
        "final": {"results": [{
            "player": 1,
            "song_title": None,
            "song_difficulty": None,
            "perfect": 90,
            "great": 10,
            "good": 0,
            "bad": 0,
            "miss": 0,
            "score": 290,
        }]},
        "errors": [],
        "truncation": {},
    }
    trace.update(overrides)
    return trace


def label(title="Song A", difficulty="MASTER", values=(90, 10, 0, 0, 0)):
    return {
        "song_title": title,
        "players": [{
            "difficulty": difficulty,
            "perfect": values[0],
            "great": values[1],
            "good": values[2],
            "bad": values[3],
            "miss": values[4],
        }],
        "source": "manual",
    }


class ReconstructTraceTest(unittest.TestCase):
    def test_default_reproduces_final(self):
        prediction, info = trace_cache.reconstruct_trace(make_trace())
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], None)
        self.assertEqual(prediction["results"][0]["perfect"], 90)


    def test_primary_arbitration_ocr_wins_reproduces_final(self):
        trace = make_trace(
            jacket={"selected": "Song A", "reason": "accepted",
                    "candidates": [
                        {"title": "Song A", "distance": 14},
                        {"title": "Song C", "distance": 21}]},
            title={"ocr_selected": "Song B",
                   "ocr_reason": "levenshtein_close",
                   "candidates": [{"title": "Song B",
                                   "method": "levenshtein",
                                   "distance": 1}]},
        )
        trace["master_charts"]["Song B"] = {"MASTER": 100}
        trace["final"]["results"][0].update(
            song_title="Song B", song_difficulty="MASTER")
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], "Song B")
        self.assertEqual(info["title_source"], "ocr")


    def _ocr_only_trace(self, total_values, candidates):
        trace = make_trace(
            jacket={"selected": None, "reason": "margin_too_small",
                    "candidates": [
                        {"title": "Song C", "distance": 10},
                        {"title": "Song D", "distance": 13}]},
            title={"ocr_selected": "Song A",
                   "ocr_reason": "levenshtein_close",
                   "candidates": candidates},
            players=[{
                "player": 1,
                "counts_candidates": [
                    counts_candidate(total_values),
                    counts_candidate(
                        total_values, source="fixed[1]"),
                ],
                "selected_counts": list(total_values),
                "selection": "first_fixed_candidate",
                "counts_corrected": False,
            }],
        )
        return trace

    def test_ocr_total_notes_mismatch_keeps_custom_title(self):
        # カスタム譜面想定: 総ノーツ不一致でも曲名を維持する。
        trace = self._ocr_only_trace(
            [110, 13, 0, 0, 0],
            [{"title": "Song A", "method": "levenshtein",
              "distance": 0}])
        trace["final"]["results"][0].update(
            song_title="Song A", song_difficulty=None,
            perfect=110, great=13, score=356,
            custom_chart_suspected=True)
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")
        self.assertEqual(
            info["ocr_total_notes_validation"]["decision"],
            "mismatch_kept")

    def test_ocr_total_notes_strong_next_candidate_switches(self):
        trace = self._ocr_only_trace(
            [80, 10, 0, 0, 0],
            [{"title": "Song A", "method": "levenshtein",
              "distance": 2},
             {"title": "Song B", "method": "levenshtein",
              "distance": 1}])
        trace["final"]["results"][0].update(
            song_title="Song B", song_difficulty="MASTER",
            perfect=80, great=10, score=260)
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], "Song B")

    def test_ocr_total_notes_not_applied_with_jacket(self):
        trace = self._ocr_only_trace(
            [80, 10, 0, 0, 0],
            [{"title": "Song A", "method": "levenshtein",
              "distance": 2},
             {"title": "Song B", "method": "levenshtein",
              "distance": 1}])
        trace["jacket"] = {
            "selected": "Song A", "reason": "accepted",
            "candidates": [{"title": "Song A", "distance": 4},
                           {"title": "Song C", "distance": 20}]}
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")
        self.assertIsNone(info["ocr_total_notes_validation"])

    def test_primary_arbitration_not_applied_to_multi(self):
        trace = make_trace(
            screen_type="multi",
            jacket={"selected": "Song A", "reason": "accepted",
                    "candidates": [
                        {"title": "Song A", "distance": 14},
                        {"title": "Song C", "distance": 21}]},
            title={"ocr_selected": "Song B",
                   "ocr_reason": "levenshtein_close",
                   "candidates": [{"title": "Song B",
                                   "method": "levenshtein",
                                   "distance": 1}]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")

    def test_portrait_agreement_reproduces_final(self):
        trace = make_trace(
            jacket={
                "selected": "Song A",
                "reason": "accepted_portrait_ocr_agreement",
                "candidates": [
                    {"title": "Song A", "distance": 18,
                     "margin_to_second": 4},
                    {"title": "Song B", "distance": 22},
                ],
            },
            title={
                "ocr_selected": None,
                "ocr_reason": "levenshtein_over_threshold",
                "candidates": [
                    {"title": "Song A", "method": "levenshtein",
                     "distance": 2},
                    {"title": "Song B", "method": "levenshtein",
                     "distance": 6},
                ],
            },
            title_fallback={
                "executed": True,
                "selected": "Song A",
                "portrait": {
                    "executed": True,
                    "bands": [{
                        "variant": "jacket_surround",
                        "candidates": [
                            {"title": "Song A", "method": "levenshtein",
                             "distance": 2},
                        ],
                    }],
                    "arbitration": {
                        "decision": "accepted",
                        "reason": "portrait_jacket_ocr_agreement",
                        "jacket_title": "Song A",
                        "ocr_agreement": True,
                    },
                },
            },
            difficulty={
                "label_candidates": [],
                "label_difficulty": "MASTER",
                "is_multi": False,
                "players": [],
            },
            final={"results": [{
                "player": 1, "song_title": "Song A",
                "song_difficulty": "MASTER",
                "perfect": 90, "great": 10, "good": 0,
                "bad": 0, "miss": 0, "score": 290,
            }]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")
        self.assertEqual(
            info["jacket_reason"], "accepted_portrait_ocr_agreement")

    def test_portrait_agreement_without_ocr_evidence_not_reproduced(self):
        trace = make_trace(
            jacket={
                "selected": "Song A",
                "reason": "accepted_portrait_ocr_agreement",
                "candidates": [
                    {"title": "Song A", "distance": 18},
                    {"title": "Song B", "distance": 22},
                ],
            },
            title={
                "ocr_selected": None,
                "ocr_reason": "levenshtein_over_threshold",
                "candidates": [
                    {"title": "Song A", "method": "levenshtein",
                     "distance": 9},
                ],
            },
            title_fallback={
                "executed": True,
                "selected": "Song A",
                "portrait": {
                    "executed": True,
                    "bands": [],
                    "arbitration": {
                        "decision": "accepted",
                        "reason": "portrait_jacket_ocr_agreement",
                        "jacket_title": "Song A",
                        "ocr_agreement": True,
                    },
                },
            },
        )
        prediction, _info = trace_cache.reconstruct_trace(trace)
        self.assertIsNone(prediction["results"][0]["song_title"])

    def test_portrait_weak_ocr_reason_reproduces_null(self):
        trace = make_trace(
            title={
                "ocr_selected": "Song A",
                "ocr_reason": "levenshtein_threshold",
                "candidates": [
                    {"title": "Song A", "method": "levenshtein",
                     "distance": 2},
                    {"title": "Song B", "method": "levenshtein",
                     "distance": 6},
                ],
            },
            title_fallback={
                "executed": True,
                "selected": None,
                "portrait": {
                    "executed": True,
                    "bands": [{
                        "variant": "right_band",
                        "selected": "Song A",
                        "reason": "levenshtein_threshold",
                        "candidates": [
                            {"title": "Song A", "method": "levenshtein",
                             "distance": 2},
                        ],
                    }],
                    "arbitration": {
                        "decision": "withheld",
                        "reason": "portrait_ocr_weak_reason",
                        "ocr_agreement": False,
                        "ocr_selected_title": "Song A",
                        "ocr_reason": "levenshtein_threshold",
                    },
                },
            },
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertIsNone(prediction["results"][0]["song_title"])
        self.assertEqual(info["ocr_reason"], "portrait_ocr_weak_reason")

    def test_wide_fallback_effective_candidates_reproduce_final(self):
        trace = make_trace(
            jacket={
                "selected": "Song A",
                "reason": "accepted_wide_fallback",
                "candidates": [
                    {"title": "Song A", "distance": 2,
                     "margin_to_second": 18},
                    {"title": "Song B", "distance": 20},
                ],
            },
            title={
                "ocr_selected": "Song B",
                "ocr_reason": "levenshtein_close",
                "candidates": [{
                    "title": "Song B",
                    "method": "levenshtein",
                    "distance": 0,
                }],
            },
            title_fallback={
                "executed": True,
                "reason": "primary_title_null",
                "selected": "Song A",
                "title_source": "jacket_wide",
                "jacket": {"outcome": "accepted"},
                "ocr": {"token_count": 2, "selected": "Song B"},
            },
            difficulty={
                "label_candidates": [{
                    "difficulty": "MASTER",
                    "source": "wide_title_ocr",
                }],
                "label_difficulty": "MASTER",
                "is_multi": False,
                "players": [],
            },
            arbitration={
                "title_fallback_executed": True,
                "title_fallback_source": "jacket_wide",
            },
            final={"results": [{
                "player": 1,
                "song_title": "Song A",
                "song_difficulty": "MASTER",
                "perfect": 90,
                "great": 10,
                "good": 0,
                "bad": 0,
                "miss": 0,
                "score": 290,
            }]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")
        self.assertEqual(
            prediction["results"][0]["song_difficulty"], "MASTER")

    def test_multi_wide_jacket_without_ocr_agreement_reproduces_null(self):
        trace = make_trace(
            screen_type="multi",
            jacket={
                "selected": None,
                "reason": (
                    "wide_fallback_jacket_requires_ocr_agreement"),
                "candidates": [
                    {"title": "Song A", "distance": 2,
                     "margin_to_second": 18},
                    {"title": "Song B", "distance": 20},
                ],
            },
            title={
                "ocr_selected": None,
                "ocr_reason": "levenshtein_over_threshold",
                "candidates": [{
                    "title": "Song B",
                    "method": "levenshtein",
                    "distance": 9,
                }],
            },
            title_fallback={
                "executed": True,
                "selected": None,
                "title_source": None,
                "arbitration": {
                    "is_multi": True,
                    "jacket_title": "Song A",
                    "wide_ocr_selected": None,
                    "existing_ocr_candidate_titles": [],
                    "ocr_agreement": False,
                    "decision": "withheld",
                    "reason": (
                        "wide_fallback_jacket_requires_ocr_agreement"),
                },
            },
            difficulty={
                "label_candidates": [],
                "label_difficulty": None,
                "is_multi": True,
                "players": [],
            },
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertIsNone(prediction["results"][0]["song_title"])
        self.assertEqual(
            info["jacket_reason"],
            "wide_fallback_jacket_requires_ocr_agreement")

    def test_multi_wide_jacket_with_ocr_agreement_reproduces_title(self):
        trace = make_trace(
            screen_type="multi",
            jacket={
                "selected": "Song A",
                "reason": "accepted_wide_fallback",
                "candidates": [
                    {"title": "Song A", "distance": 2,
                     "margin_to_second": 18},
                    {"title": "Song B", "distance": 20},
                ],
            },
            title={
                "ocr_selected": None,
                "ocr_reason": "levenshtein_over_threshold",
                "candidates": [{
                    "title": "Song B",
                    "method": "levenshtein",
                    "distance": 9,
                }],
            },
            title_fallback={
                "executed": True,
                "selected": "Song A",
                "title_source": "jacket_wide",
                "arbitration": {
                    "is_multi": True,
                    "jacket_title": "Song A",
                    "wide_ocr_selected": None,
                    "existing_ocr_candidate_titles": ["Song A"],
                    "ocr_agreement": True,
                    "agreement_source": "existing_ocr_candidate",
                    "decision": "accepted",
                    "reason": "wide_fallback_jacket_ocr_agreement",
                },
            },
            difficulty={
                "label_candidates": [],
                "label_difficulty": None,
                "is_multi": True,
                "players": [],
            },
            final={"results": [{
                "player": 1,
                "song_title": "Song A",
                "song_difficulty": "MASTER",
                "perfect": 90,
                "great": 10,
                "good": 0,
                "bad": 0,
                "miss": 0,
                "score": 290,
            }]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")

    def test_jacket_margin_override_recovers_title_and_difficulty(self):
        prediction, info = trace_cache.reconstruct_trace(
            make_trace(), {"jacket_min_margin": 3})
        self.assertTrue(info["changed"])
        row = prediction["results"][0]
        self.assertEqual(row["song_title"], "Song A")
        self.assertEqual(row["song_difficulty"], "MASTER")

    def test_title_threshold_override_recovers_title(self):
        prediction, _info = trace_cache.reconstruct_trace(
            make_trace(), {"title_levenshtein_max_distance": 4})
        self.assertEqual(prediction["results"][0]["song_title"], "Song A")
        self.assertEqual(
            prediction["results"][0]["song_difficulty"], "MASTER")

    def test_counts_residual_correction_can_be_disabled(self):
        trace = make_trace(
            jacket={"selected": "Song A", "reason": "accepted",
                    "candidates": [{"title": "Song A", "distance": 1}]},
            players=[{
                "player": 1,
                "counts_candidates": [
                    counts_candidate(
                        [90, 911, 0, 0, 0], confidence=0.5,
                        raw=["0090", "911", "0000", "0000", "0000"]),
                    counts_candidate(
                        [90, 1, 0, 0, 0], confidence=0.49,
                        source="fixed[1]",
                        raw=["0090", "0001", "0000", "0000", "0000"]),
                ],
                "selected_counts": [90, 10, 0, 0, 0],
                "selection": "residual_correction",
                "counts_corrected": True,
            }],
            final={"results": [{
                "player": 1, "song_title": "Song A",
                "song_difficulty": "MASTER",
                "perfect": 90, "great": 10, "good": 0,
                "bad": 0, "miss": 0, "score": 290,
                "counts_corrected": True,
            }]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        prediction, info = trace_cache.reconstruct_trace(
            trace, {"counts_residual_correction_enabled": False})
        self.assertTrue(info["changed"])
        self.assertEqual(prediction["results"][0]["great"], 911)

    def test_multi_reverse_lookup_ambiguous_and_label_override(self):
        trace = make_trace(
            screen_type="multi",
            jacket={"selected": "Song A", "reason": "accepted",
                    "candidates": [{"title": "Song A", "distance": 1}]},
            difficulty={
                "label_candidates": [{"difficulty": "MASTER"}],
                "label_difficulty": "MASTER",
                "is_multi": True,
                "players": [],
            },
            master_charts={"Song A": {"MASTER": 100, "APPEND": 100}},
            players=[
                {"player": 1,
                 "counts_candidates": [counts_candidate([90, 10, 0, 0, 0])],
                 "selected_counts": [90, 10, 0, 0, 0]},
                {"player": 2,
                 "counts_candidates": [counts_candidate([70, 10, 0, 0, 0])],
                 "selected_counts": [70, 10, 0, 0, 0]},
            ],
            final={"results": [
                {"player": 1, "song_title": "Song A",
                 "song_difficulty": None, "perfect": 90, "great": 10,
                 "good": 0, "bad": 0, "miss": 0, "score": 290},
                {"player": 2, "song_title": "Song A",
                 "song_difficulty": None, "perfect": 70, "great": 10,
                 "good": 0, "bad": 0, "miss": 0, "score": 230,
                 "custom_chart_suspected": True},
            ]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        prediction, _info = trace_cache.reconstruct_trace(
            trace, {"difficulty_use_label_in_multi": True})
        self.assertEqual(
            [r["song_difficulty"] for r in prediction["results"]],
            ["MASTER", "MASTER"])

    def test_portrait_no_players_keeps_original_with_warning(self):
        trace = make_trace(
            screen_type="unknown_no_label_regions",
            players=[],
            final={"results": []},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertEqual(prediction, {"results": []})
        self.assertTrue(info["warnings"])

    def test_empty_final_with_rejected_blur_candidate_stays_empty(self):
        trace = make_trace(
            screen_type="unknown_no_label_regions",
            jacket={"selected": "Song A", "reason": "accepted",
                    "candidates": [{"title": "Song A", "distance": 1}]},
            players=[{
                "player": 1,
                "counts_candidates": [counts_candidate(
                    [80, 10, 0, 0, 0], phase="lenient",
                    confidence=0.5, source="lenient")],
                "selected_counts": [80, 10, 0, 0, 0],
                "selection": "blur_lenient",
                "counts_corrected": False,
            }],
            final={"results": []},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertEqual(prediction, {"results": []})
        self.assertFalse(info["changed"])
        self.assertTrue(any(
            "空結果を保持" in warning for warning in info["warnings"]))

        prediction, info = trace_cache.reconstruct_trace(
            trace, {"counts_min_confidence": 0.4})
        self.assertTrue(info["changed"])
        self.assertEqual(prediction["results"][0]["perfect"], 80)

    def test_rejected_candidate_keeps_original_error_row(self):
        trace = make_trace(
            jacket={"selected": "Song A", "reason": "accepted",
                    "candidates": [{"title": "Song A", "distance": 1}]},
            players=[{
                "player": 1,
                "counts_candidates": [counts_candidate(
                    [80, 10, 0, 0, 0], phase="lenient",
                    confidence=0.5, source="lenient")],
                "selected_counts": None,
                "selection": "failed",
                "counts_corrected": False,
            }],
            final={"results": [{
                "player": 1,
                "error": "スコア認識に失敗（すべての候補でNG）",
            }]},
        )
        prediction, info = trace_cache.reconstruct_trace(trace)
        self.assertFalse(info["changed"])
        self.assertEqual(prediction["results"], trace["final"]["results"])

    def test_unsupported_override_is_explicit(self):
        with self.assertRaises(trace_cache.TraceCacheError):
            trace_cache.reconstruct_trace(
                make_trace(), {"song_block_crop": 0.2})
        with self.assertRaises(trace_cache.TraceCacheError):
            trace_cache.validate_overrides({"unknown_threshold": 1})


class EvaluateTraceRecordsTest(unittest.TestCase):
    def test_jsonl_round_trip_and_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "traces.jsonl"
            trace_cache.write_trace_jsonl(path, [{
                "trace": make_trace(),
                "label": label(),
            }])
            records = trace_cache.load_trace_records(path)
            result = trace_cache.evaluate_trace_records(
                records, {"jacket_min_margin": 3})
            self.assertEqual(result["changed_count"], 1)
            self.assertEqual(
                result["metrics"]["images_full_match"]["match"], 1)

    def test_version_mismatch_is_error_and_mixed_versions_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.jsonl"
            path.write_text(json.dumps({"trace_version": 999}) + "\n")
            with self.assertRaises(trace_cache.TraceCacheError):
                trace_cache.load_trace_records(path)
        records = [
            {"trace": make_trace(), "label": label(), "line": 1},
            {"trace": make_trace(code_version="other"),
             "label": label(), "line": 2},
        ]
        result = trace_cache.evaluate_trace_records(records)
        self.assertTrue(any(
            "コード版が混在" in w["warning"] for w in result["warnings"]))


    def test_truncation_warning_only_when_relaxing_and_aggregated(self):
        records = []
        for i in range(20):
            trace = make_trace(image_id=f"sha256:{i:064x}")
            trace["jacket"] = dict(trace["jacket"], truncated=True)
            trace["title"] = dict(trace["title"], truncated=True)
            records.append({"trace": trace, "label": label(), "line": i + 1})

        default = trace_cache.evaluate_trace_records(records)
        self.assertFalse(any(
            "切り捨て" in w["warning"] for w in default["warnings"]))

        tightening = trace_cache.evaluate_trace_records(
            records, {"jacket_min_margin": 10})
        self.assertFalse(any(
            "切り捨て" in w["warning"] for w in tightening["warnings"]))

        relaxing = trace_cache.evaluate_trace_records(
            records, {"jacket_min_margin": 3})
        truncation = [
            w for w in relaxing["warnings"] if "切り捨て" in w["warning"]]
        self.assertEqual(len(truncation), 1)
        self.assertEqual(truncation[0]["count"], 20)
        self.assertEqual(len(truncation[0]["image_ids"]), 20)

    def test_no_player_warning_is_aggregated_in_result_and_cli(self):
        records = [
            {
                "trace": make_trace(
                    image_id=f"sha256:{i:064x}",
                    screen_type="unknown_no_label_regions",
                    players=[], final={"results": []}),
                "label": label(),
                "line": i + 1,
            }
            for i in range(3)
        ]
        result = trace_cache.evaluate_trace_records(records)
        warnings = [
            w for w in result["warnings"]
            if "プレイヤー候補が無い" in w["warning"]]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["count"], 3)
        self.assertEqual(len(warnings[0]["image_ids"]), 3)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "traces.jsonl"
            trace_cache.write_trace_jsonl(path, [
                {"trace": record["trace"], "label": record["label"]}
                for record in records
            ])
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                self.assertEqual(trace_evaluate.main([str(path)]), 0)
            lines = [
                line for line in stderr.getvalue().splitlines()
                if "プレイヤー候補が無い" in line]
            self.assertEqual(len(lines), 1)
            self.assertIn("（3件）", lines[0])


class ReplayTraceTest(unittest.TestCase):
    def test_replay_writes_trace_and_strips_prediction(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp) / "images"
            images.mkdir()
            (images / "a.png").write_bytes(b"fake")
            pairs = [{
                "image": "a.png",
                "label": label(),
                "prediction": None,
            }]
            response = {
                "results": [],
                "trace": make_trace(),
            }
            trace_path = Path(tmp) / "out" / "traces.jsonl"
            with patch.object(
                    evaluation, "fetch_prediction",
                    return_value=response) as fetch:
                out = evaluation.replay_pairs(
                    images, pairs, "http://example.invalid/ocr",
                    trace_path=trace_path)
            self.assertTrue(fetch.call_args.kwargs["trace"])
            self.assertNotIn("trace", out[0]["prediction"])
            records = trace_cache.load_trace_records(trace_path)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["label"]["song_title"], "Song A")

    def test_replay_missing_trace_is_loud(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            (images / "a.png").write_bytes(b"fake")
            pairs = [{"image": "a.png", "label": label(),
                      "prediction": None}]
            with patch.object(
                    evaluation, "fetch_prediction",
                    return_value={"results": []}):
                with self.assertRaises(RuntimeError):
                    evaluation.replay_pairs(
                        images, pairs, "http://example.invalid/ocr",
                        trace_path=Path(tmp) / "traces.jsonl")


if __name__ == "__main__":
    unittest.main()
