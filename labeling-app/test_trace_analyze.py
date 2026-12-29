"""trace_analyze.py の集計・秘匿・CLIテスト。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import trace_analyze
import trace_cache


def candidate(values, phase="fixed"):
    return {
        "values": list(values),
        "total": sum(values),
        "confidence": 0.9,
        "generation_phase": phase,
    }


def make_trace(sha_char="a", **overrides):
    trace = {
        "trace_version": 1,
        "image_id": "sha256:" + sha_char * 64,
        "image": {"width": 1920, "height": 1080, "aspect_ratio": 1.777778},
        "screen_type": "single",
        "regions": {},
        "jacket": {
            "selected": None,
            "reason": "margin_too_small",
            "candidates": [
                {"title": "Song A", "distance": 10},
                {"title": "Song B", "distance": 13},
            ],
            "truncated": False,
        },
        "title": {
            "ocr_selected": None,
            "ocr_reason": "levenshtein_over_threshold",
            "candidates": [{
                "title": "Song A",
                "method": "levenshtein",
                "distance": 4,
            }],
            "truncated": False,
        },
        "difficulty": {
            "label_candidates": [],
            "label_difficulty": None,
            "is_multi": False,
            "players": [{
                "player": 1,
                "total_notes": 100,
                "reverse_lookup_candidates": [],
                "selected": None,
                "reason": "title_null",
            }],
        },
        "master_charts": {
            "Song A": {"MASTER": 100, "EXPERT": 80},
            "Song B": {"MASTER": 90},
        },
        "players": [{
            "player": 1,
            "counts_candidates": [candidate([90, 10, 0, 0, 0])],
            "selected_counts": [90, 10, 0, 0, 0],
            "selection": "first_fixed_candidate",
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
    }
    trace.update(overrides)
    return trace


def make_label(**overrides):
    label = {
        "image": "private-file-name.webp",
        "song_title": "Song A",
        "source": "manual",
        "labeled_by": {"id": "123456789", "username": "private-user"},
        "prediction": {
            "backfill": {
                "authorId": "987654321",
                "postedAt": "2024-01-02T00:00:00Z",
            },
            "results": [],
        },
        "players": [{
            "difficulty": "MASTER",
            "perfect": 90,
            "great": 10,
            "good": 0,
            "bad": 0,
            "miss": 0,
        }],
    }
    label.update(overrides)
    return label


def manifest_record(sha_char, split, **overrides):
    record = {
        "image_id": "sha256:" + sha_char * 64,
        "sha256": sha_char * 64,
        "evaluation_representative": True,
        "label_status": "labeled",
        "label_quality": "B",
        "split": split,
        "era_bucket": "2024",
        "aspect_bucket": "wide_16_9",
        "screen_type": "single",
        "source_kind": "backfill-1",
    }
    record.update(overrides)
    return record


class TraceAnalyzeTest(unittest.TestCase):
    def analyze(self, records, manifest_records=None):
        manifest = trace_analyze.load_manifest(None)
        if manifest_records is not None:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "manifest.json"
                path.write_text(json.dumps({
                    "dataset_version": "phase0-test",
                    "records": manifest_records,
                }), encoding="utf-8")
                manifest = trace_analyze.load_manifest(path)
        return trace_analyze.analyze_records(records, manifest)

    def test_split_title_difficulty_and_counts_aggregation(self):
        wrong_jacket = make_trace(
            "b",
            jacket={
                "selected": "Song B",
                "reason": "accepted",
                "candidates": [
                    {"title": "Song B", "distance": 1},
                    {"title": "Song A", "distance": 20},
                ],
            },
            title={
                "ocr_selected": "Song A",
                "ocr_reason": "levenshtein_close",
                "candidates": [{
                    "title": "Song A",
                    "method": "levenshtein",
                    "distance": 1,
                }],
            },
            difficulty={
                "label_candidates": [],
                "label_difficulty": None,
                "is_multi": False,
                "players": [{
                    "player": 1,
                    "total_notes": 100,
                    "reverse_lookup_candidates": [],
                    "selected": None,
                    "reason": "total_notes_not_in_chart",
                }],
            },
            final={"results": [{
                "player": 1,
                "song_title": "Song B",
                "song_difficulty": None,
                "perfect": 90,
                "great": 10,
                "good": 0,
                "bad": 0,
                "miss": 0,
            }]},
        )
        records = [
            {"trace": make_trace("a"), "label": make_label(), "line": 1},
            {"trace": wrong_jacket, "label": make_label(), "line": 2},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "validation", label_quality="C"),
        ])

        self.assertEqual(result["manifest"]["matched_records"], 2)
        self.assertEqual(result["by_split"]["dev"]["title"]["null"], 1)
        self.assertEqual(
            result["by_split"]["validation"]["title"]["wrong"], 1)
        self.assertEqual(result["overall"]["difficulty"]["null"], 2)
        self.assertEqual(
            result["dimensions"]["label_quality"]["C"]["records"], 1)

        title = result["title_failures"]["overall"]
        self.assertEqual(title["presence"]["both"], 2)
        self.assertEqual(title["jacket_truth_rank_band"]["1"], 1)
        self.assertEqual(title["jacket_truth_rank_band"]["2"], 1)
        self.assertEqual(
            title["arbitration"][
                "jacket_selected_wrong_ocr_selected_truth"], 1)

        difficulty = result["difficulty_null"]["overall"]
        self.assertEqual(difficulty["primary_reason"]["title_null"], 1)
        self.assertEqual(
            difficulty["primary_reason"]["reverse_lookup_none"], 1)
        counts = result["counts"]["overall"]
        self.assertEqual(counts["rows"]["selected_correct"], 2)
        self.assertEqual(counts["rows"]["candidate_contains_truth"], 2)

    def test_screen_taxonomy_medley_single_and_versus_priority(self):
        # medley は投稿形式なので single。ランクマは manifest が
        # single でも trace 側の判定（screen_type / layout /
        # versus_check 陽性）で versus になる。
        records = [
            {"trace": make_trace("a"), "label": make_label(),
             "line": 1},
            {"trace": make_trace("b", screen_type="versus"),
             "label": make_label(), "line": 2},
            {"trace": make_trace(
                "c", performance={"layout": "versus"}),
             "label": make_label(), "line": 3},
            {"trace": make_trace("d", performance={
                "layout": "normal",
                "versus_check": {"path": "fallback_positive"}}),
             "label": make_label(), "line": 4},
            {"trace": make_trace("e", screen_type="multi"),
             "label": make_label(), "line": 5},
        ]
        manifest = [
            manifest_record("a", "dev", screen_type="medley"),
            manifest_record("b", "dev", screen_type="single"),
            manifest_record("c", "dev", screen_type="single"),
            manifest_record("d", "dev", screen_type="single"),
            manifest_record("e", "dev", screen_type="unknown"),
        ]
        result = self.analyze(records, manifest)
        screen = result["dimensions"]["screen_type"]
        self.assertNotIn("medley", screen)
        self.assertEqual(screen["single"]["records"], 1)
        self.assertEqual(screen["versus"]["records"], 3)
        self.assertEqual(screen["multi"]["records"], 1)

    def test_chart_type_breakdown_forward_compatible(self):
        # trace → label → manifest の順。記録が無ければ unknown。
        records = [
            {"trace": make_trace("a", chart_type="custom"),
             "label": make_label(chart_type="official"), "line": 1},
            {"trace": make_trace("b"),
             "label": make_label(chart_type="official"), "line": 2},
            {"trace": make_trace("c"), "label": make_label(),
             "line": 3},
            {"trace": make_trace("d"), "label": make_label(),
             "line": 4},
        ]
        manifest = [
            manifest_record("a", "dev"),
            manifest_record("b", "dev"),
            manifest_record("c", "dev", chart_type="custom"),
            manifest_record("d", "dev"),
        ]
        result = self.analyze(records, manifest)
        chart = result["dimensions"]["chart_type"]
        self.assertEqual(chart["custom"]["records"], 2)
        self.assertEqual(chart["official"]["records"], 1)
        self.assertEqual(chart["unknown"]["records"], 1)
        self.assertIn("譜面種別", trace_analyze.render_text(result))

    def test_no_result_and_candidate_missing_truth(self):
        trace = make_trace(
            "c",
            screen_type="unknown_no_label_regions",
            regions={"label_detection_failure_reason": "no_label_regions"},
            jacket={"selected": None, "reason": "no_candidates",
                    "candidates": [], "truncated": True},
            title={"ocr_selected": None, "ocr_reason": "no_candidates",
                   "candidates": [], "truncated": False},
            players=[{
                "player": 1,
                "counts_candidates": [
                    candidate([80, 10, 0, 0, 0], phase="lenient")],
                "selected_counts": None,
                "failure_reason": "counts_not_recognized",
            }],
            final={"results": []},
        )
        result = self.analyze([
            {"trace": trace, "label": make_label(), "line": 1},
        ])

        self.assertEqual(result["by_split"]["unknown"]["records"], 1)
        self.assertEqual(result["overall"]["no_result"], 1)
        self.assertEqual(
            result["title_failures"]["overall"]["presence"]["neither"], 1)
        self.assertEqual(
            result["title_failures"]["overall"]
            ["truncated_among_neither"]["jacket"], 1)
        self.assertEqual(
            result["difficulty_null"]["overall"]["primary_reason"]
            ["no_result_or_missing_row"], 1)
        counts = result["counts"]["overall"]
        self.assertEqual(counts["rows"]["candidate_missing_truth"], 1)
        self.assertEqual(
            counts["no_result_screen_type"]["unknown"], 1)
        self.assertEqual(
            counts["no_result_label_detection_failure_reason"]
            ["no_label_regions"], 1)

    def test_output_does_not_include_identifiers_or_titles(self):
        result = self.analyze([
            {"trace": make_trace("a"), "label": make_label(), "line": 1},
        ], [manifest_record("a", "test")])
        rendered = trace_analyze.render_text(result)
        encoded = json.dumps(result, ensure_ascii=False)
        for secret in (
                "private-file-name", "private-user", "123456789",
                "987654321", "a" * 64, "Song A", "Song B"):
            self.assertNotIn(secret, rendered)
            self.assertNotIn(secret, encoded)
        self.assertIn("testはholdout", rendered)
        self.assertEqual(
            result["split_policy"]["test"], "holdout_do_not_tune")

    def test_cli_json_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "traces.jsonl"
            manifest_path = Path(tmp) / "manifest.json"
            trace_cache.write_trace_jsonl(trace_path, [{
                "trace": make_trace("a"),
                "label": make_label(),
            }])
            manifest_path.write_text(json.dumps({
                "records": [manifest_record("a", "dev")],
            }), encoding="utf-8")

            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                self.assertEqual(trace_analyze.main([
                    str(trace_path), "--manifest", str(manifest_path),
                    "--json",
                ]), 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["by_split"]["dev"]["records"], 1)

            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    trace_analyze.main([str(trace_path)]), 0)
            self.assertIn("manifest: なし", stdout.getvalue())

    def test_layout_diagnostics_cross_tabs_groups_and_holdout(self):
        def box(x0, y0, x1, y1):
            return {"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                    "pixels": [0, 0, 10, 10]}

        def layout_trace(sha, *, width, height, screen, jacket_reason,
                         method, mask_pixels, token_total, pair_count):
            return make_trace(
                sha,
                image={
                    "width": width,
                    "height": height,
                    "aspect_ratio": width / height,
                },
                screen_type=screen,
                regions={
                    "song_block_initial": box(0, 0, 0.5, 0.166667),
                    "song_block": box(0.1, 0, 0.5, 0.166667),
                    "center_crop": box(0, 0.2, 1, 0.8),
                    "label_pair_count": pair_count,
                    "perfect_labels": [box(0.4, 0.4, 0.5, 0.43)],
                    "miss_labels": [box(0.4, 0.6, 0.5, 0.63)],
                },
                jacket={
                    "selected": None,
                    "reason": jacket_reason,
                    "candidates": [
                        {"title": "Song A", "distance": 20,
                         "margin_to_second": 3},
                        {"title": "Song B", "distance": 23},
                    ],
                    "crop": {
                        "search_box": box(0, 0, 0.19, 0.2),
                        "frame_bbox": None,
                        "bbox": None,
                        "method": method,
                        "mask_pixels": mask_pixels,
                        "failure_reason": (
                            jacket_reason
                            if jacket_reason == "frame_mask_too_small"
                            else None),
                    },
                    "truncated": False,
                },
                title={
                    "ocr_selected": None,
                    "ocr_reason": "no_ocr_text",
                    "candidates": [],
                    "ocr_tokens": [{"text": "private-token-text"}],
                    "ocr_token_total": token_total,
                    "truncated": False,
                },
                difficulty={
                    "label_candidates": [],
                    "label_difficulty": None,
                    "is_multi": screen == "multi",
                    "players": [],
                },
            )

        records = [
            {"trace": layout_trace(
                "a", width=1080, height=2400, screen="multi",
                jacket_reason="frame_mask_too_small", method=None,
                mask_pixels=0, token_total=0, pair_count=5),
             "label": make_label(), "line": 1},
            {"trace": layout_trace(
                "b", width=1080, height=1920, screen="single",
                jacket_reason="frame_mask_too_small", method=None,
                mask_pixels=12, token_total=1, pair_count=0),
             "label": make_label(), "line": 2},
            {"trace": layout_trace(
                "c", width=2388, height=1668, screen="multi",
                jacket_reason="distance_over_threshold",
                method="dim_frame_projection", mask_pixels=500,
                token_total=4, pair_count=5),
             "label": make_label(), "line": 3},
            {"trace": layout_trace(
                "d", width=1080, height=2400, screen="multi",
                jacket_reason="frame_mask_too_small", method=None,
                mask_pixels=0, token_total=0, pair_count=5),
             "label": make_label(), "line": 4},
        ]
        result = self.analyze(records, [
            manifest_record(
                "a", "dev", aspect_bucket="portrait",
                screen_type="multi"),
            manifest_record(
                "b", "validation", aspect_bucket="portrait",
                screen_type="single"),
            manifest_record(
                "c", "validation", aspect_bucket="landscape",
                screen_type="multi"),
            manifest_record(
                "d", "test", aspect_bucket="portrait",
                screen_type="multi"),
        ])

        layout = result["layout_diagnostics"]
        self.assertEqual(layout["test_records_excluded"], 1)
        combined = layout["by_scope"]["dev_validation"]
        self.assertEqual(combined["records"], 3)
        cross = combined["cross_tabs"]
        self.assertEqual(
            cross["aspect_x_screen"]["portrait"]["multi"]["records"], 1)
        self.assertEqual(
            cross["aspect_x_jacket_outcome"]["portrait"]
            ["frame_mask_too_small"], 2)
        self.assertEqual(
            cross["screen_x_jacket_method"]["multi"]
            ["dim_frame_projection"], 1)
        self.assertEqual(
            cross["aspect_x_title_ocr_reason"]["portrait"]
            ["no_ocr_text"], 2)

        groups = combined["groups"]
        self.assertEqual(groups["portrait"]["records"], 2)
        self.assertEqual(groups["multi"]["records"], 2)
        self.assertEqual(groups["portrait_multi"]["records"], 1)
        self.assertEqual(groups["neither"]["records"], 0)
        portrait = groups["portrait"]
        self.assertEqual(portrait["image"]["width"]["median"], 1080)
        self.assertEqual(portrait["jacket"]["mask_pixels"]["max"], 12)
        self.assertEqual(portrait["jacket"]["best_distance"]["median"], 20)
        self.assertEqual(portrait["jacket"]["margin"]["median"], 3)
        self.assertEqual(
            portrait["boxes"]["jacket_frame_bbox"]["absent"], 2)
        self.assertEqual(
            portrait["boxes"]["song_block"]["x0"]["median"], 0.1)
        self.assertEqual(
            portrait["song_block"]["ocr_token_total"]["median"], 0.5)
        self.assertEqual(
            portrait["labels"]["label_pair_count"]["max"], 5)
        self.assertEqual(
            portrait["labels"]["perfect_label_boxes"]["present"], 2)

        rendered = trace_analyze.render_text(result)
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertIn("[portrait/multi交差表・領域診断（dev+validation）]",
                      rendered)
        self.assertIn("testはholdoutのため詳細診断から除外", rendered)
        self.assertNotIn("private-token-text", rendered)
        self.assertNotIn("private-token-text", encoded)
        self.assertIn("layout_diagnostics", result)



    def test_portrait_fallback_route_diagnostics_and_holdout(self):
        def portrait_trace(sha, pred_title, fallback):
            trace = make_trace(
                sha,
                image={"width": 1080, "height": 1920,
                       "aspect_ratio": 1080 / 1920},
                screen_type="single",
            )
            trace["final"]["results"][0]["song_title"] = pred_title
            if fallback is not None:
                trace["title_fallback"] = fallback
            return trace

        def fallback(source, agreement, distance, margin, rank):
            return {
                "executed": True,
                "title_source": source,
                "selected": "Private Song Title",
                "arbitration": {"reason": "wide_fallback_jacket_single"},
                "portrait": {
                    "executed": True,
                    "reason": "portrait_title_null",
                    "bands": [{
                        "variant": "jacket_right",
                        "reason": "levenshtein_threshold",
                        "selected": "Private Song Title",
                        "candidates": [{"title": "Private Song Title"}],
                    }],
                    "arbitration": {
                        "decision": "accepted",
                        "reason": "portrait_jacket_ocr_agreement",
                        "jacket_title": "Private Song Title",
                        "jacket_distance": distance,
                        "jacket_margin": margin,
                        "jacket_rank": rank,
                        "agreement_source": agreement,
                    },
                },
            }

        records = [
            {"trace": portrait_trace(
                "a", "Song A",
                fallback("ocr_portrait", "portrait_ocr_selected",
                         18, 4, 2)),
             "label": make_label(), "line": 1},
            {"trace": portrait_trace(
                "b", "Song B",
                fallback("jacket_portrait_ocr_agreement", "phrase",
                         19, 3, 1)),
             "label": make_label(), "line": 2},
            {"trace": portrait_trace(
                "c", "Song B",
                fallback("jacket_wide", None, None, None, None)),
             "label": make_label(), "line": 3},
            {"trace": portrait_trace("d", None, None),
             "label": make_label(), "line": 4},
            {"trace": portrait_trace(
                "e", "Song B",
                fallback("jacket_portrait_ocr_agreement",
                         "levenshtein", 20, 3, 3)),
             "label": make_label(), "line": 5},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev", aspect_bucket="portrait"),
            manifest_record("b", "dev", aspect_bucket="portrait"),
            manifest_record("c", "validation",
                            aspect_bucket="portrait"),
            manifest_record("d", "validation",
                            aspect_bucket="portrait"),
            manifest_record("e", "test", aspect_bucket="portrait"),
        ])
        layout = result["layout_diagnostics"]
        self.assertEqual(layout["test_records_excluded"], 1)
        diag = layout["by_scope"]["dev_validation"][
            "portrait_fallback"]["by_title_status"]
        self.assertEqual(diag["match"]["route"], {"ocr_standalone": 1})
        self.assertEqual(
            diag["wrong"]["route"],
            {"jacket_ocr_joint": 1, "wide_fallback_jacket": 1})
        self.assertEqual(diag["wrong"]["agreement_source"],
                         {"absent": 1, "phrase": 1})
        self.assertEqual(diag["wrong"]["jacket_distance_band"],
                         {"18-20": 1, "absent": 1})
        self.assertEqual(diag["wrong"]["jacket_margin_band"],
                         {"3-5": 1, "absent": 1})
        self.assertEqual(diag["wrong"]["jacket_rank_band"],
                         {"1": 1, "absent": 1})
        self.assertEqual(diag["null"]["executed"], {"absent": 1})
        self.assertEqual(diag["null"]["route"], {"absent": 1})
        rendered = trace_analyze.render_text(result)
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertIn("portrait追加フォールバック経路診断", rendered)
        self.assertIn("route=jacket_ocr_joint=1", rendered)
        self.assertNotIn("Private Song Title", rendered)
        self.assertNotIn("Private Song Title", encoded)
        self.assertNotIn("private-file-name", rendered)
        self.assertNotIn("123456789", encoded)



    def test_primary_arbitration_diagnostics_and_holdout(self):
        def trace_with_primary(sha, pred_title, primary, jacket_title,
                               ocr_title, ocr_reason):
            trace = make_trace(
                sha,
                jacket={"selected": jacket_title, "reason": "accepted",
                        "candidates": []},
                title={"ocr_selected": ocr_title,
                       "ocr_reason": ocr_reason, "candidates": []},
                arbitration={
                    "jacket_title": jacket_title,
                    "ocr_title": ocr_title,
                    "ocr_reason": ocr_reason,
                    "title_fallback_executed": False,
                    "primary_arbitration": primary,
                },
            )
            trace["final"]["results"][0]["song_title"] = pred_title
            return trace

        records = [
            {"trace": trace_with_primary(
                "a", "Song B",
                {"conflict": True, "reason": "jacket_very_strong",
                 "decision": "accepted", "source": "jacket",
                 "jacket_distance": 4, "jacket_margin": 14,
                 "jacket_rank": 1},
                "Song B", "Song A", "levenshtein_close"),
             "label": make_label(), "line": 1},
            {"trace": trace_with_primary(
                "b", None,
                {"conflict": False, "reason": "single_source",
                 "decision": "accepted", "source": "ocr",
                 "jacket_distance": None, "jacket_margin": None,
                 "jacket_rank": None},
                None, "Song A", "levenshtein_close"),
             "label": make_label(), "line": 2},
            {"trace": trace_with_primary(
                "c", "Song B",
                {"conflict": True, "reason": "ocr_strong_jacket_weak",
                 "decision": "accepted", "source": "ocr",
                 "jacket_distance": 14, "jacket_margin": 7,
                 "jacket_rank": 1},
                "Song B", "Song A", "levenshtein_close"),
             "label": make_label(), "line": 3},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "validation"),
            manifest_record("c", "test"),
        ])
        diag = result["layout_diagnostics"]["by_scope"][
            "dev_validation"]["primary_arbitration"]["by_title_status"]
        self.assertEqual(diag["wrong"]["firing"],
                         {"fired_conflict": 1})
        self.assertEqual(diag["wrong"]["reason"],
                         {"jacket_very_strong": 1})
        self.assertEqual(diag["wrong"]["jacket_strength"],
                         {"strong": 1})
        self.assertEqual(diag["wrong"]["ocr_strength"], {"strong": 1})
        self.assertEqual(diag["wrong"]["jacket_selected_status"],
                         {"wrong": 1})
        self.assertEqual(diag["wrong"]["ocr_selected_status"],
                         {"match": 1})
        self.assertEqual(diag["null"]["firing"], {"ocr_only": 1})
        rendered = trace_analyze.render_text(result)
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertIn("通常neither仲裁診断", rendered)
        self.assertIn("firing=fired_conflict=1", rendered)
        self.assertNotIn("Song A", rendered)
        self.assertNotIn("Song B", encoded)

    def test_bad_manifest_is_explicit_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text("{}", encoding="utf-8")
            with self.assertRaises(trace_analyze.TraceAnalyzeError):
                trace_analyze.load_manifest(path)



class PerformanceDiagnosticsTest(unittest.TestCase):
    def perf_trace(self, sha_char, *, execution, stages, layout="normal",
                   player_count=1, fallbacks=None, label_retry_attempts=None):
        return make_trace(
            sha_char,
            timings_ms={"total": execution, **stages},
            performance={
                "queue_wait_ms": 10,
                "image_decode_ms": 5,
                "execution_ms": execution,
                "residual_ms": 7,
                "layout": layout,
                "player_count": player_count,
                "stage_calls": {name: 1 for name in stages},
                "ocr_calls": {
                    "count": 3,
                    "by_reader": {
                        "en": {"count": 2, "total_ms": 30,
                               "pixels_total": 1000,
                               "pixels_max": 600, "errors": 0},
                        "jp_en": {"count": 1, "total_ms": 20,
                                  "pixels_total": 500,
                                  "pixels_max": 500, "errors": 0},
                    },
                    "by_purpose": {
                        "counts_fixed": {
                            "count": 2, "total_ms": 30,
                            "pixels_total": 1000, "pixels_max": 600,
                            "errors": 0},
                    },
                },
                "fallbacks": fallbacks or {},
                **({"label_retry_attempts": label_retry_attempts}
                   if label_retry_attempts is not None else {}),
            })

    def analyze(self, records, manifest_records):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text(json.dumps({
                "dataset_version": "phase0-test",
                "records": manifest_records,
            }), encoding="utf-8")
            manifest = trace_analyze.load_manifest(path)
        return trace_analyze.analyze_records(records, manifest)

    def test_stage_distribution_contribution_and_groups(self):
        records = [
            {"trace": self.perf_trace(
                "a", execution=100,
                stages={"counts": 60, "jacket": 10},
                fallbacks={"title_wide_fallback": {
                    "executed": True, "adopted": True}}),
             "label": make_label(), "line": 1},
            {"trace": self.perf_trace(
                "b", execution=200,
                stages={"counts": 120, "jacket": 10},
                layout="multi", player_count=5),
             "label": make_label(), "line": 2},
            {"trace": self.perf_trace(
                "c", execution=300,
                stages={"counts": 180},
                layout="portrait"),
             "label": make_label(), "line": 3},
            # 旧トレース: performance 無しでも落ちず absent として数える
            {"trace": make_trace("d", timings_ms={"total": 50}),
             "label": make_label(), "line": 4},
            {"trace": self.perf_trace(
                "e", execution=999, stages={"counts": 900}),
             "label": make_label(), "line": 5},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "dev"),
            manifest_record("c", "validation"),
            manifest_record("d", "validation"),
            manifest_record("e", "test"),
        ])
        performance = result["performance"]
        combined = performance["by_scope"]["dev_validation"]
        self.assertEqual(combined["records"], 4)
        self.assertEqual(combined["performance_present"], 3)
        self.assertEqual(combined["performance_absent"], 1)
        self.assertEqual(combined["execution_ms"]["median"], 150)
        self.assertEqual(combined["execution_ms"]["p90"], 270)
        self.assertEqual(combined["execution_ms"]["max"], 300)
        stages = {stage["stage"]: stage for stage in combined["stages"]}
        self.assertEqual(stages["counts"]["count"], 3)
        self.assertEqual(stages["counts"]["absent"], 1)
        self.assertEqual(stages["counts"]["median"], 120)
        self.assertEqual(stages["counts"]["firing_rate"], 0.75)
        self.assertEqual(
            stages["counts"]["contribution_ms_per_record"], 90)
        self.assertAlmostEqual(
            stages["counts"]["share_of_execution"], 360 / 650, places=5)
        self.assertEqual(combined["stages"][0]["stage"], "counts")
        self.assertIn("queue_wait", stages)
        self.assertIn("residual", stages)
        self.assertEqual(
            combined["ocr_calls"]["by_purpose"]["counts_fixed"]
            ["calls_total"], 6)
        self.assertEqual(
            combined["fallbacks"]["title_wide_fallback"]["executed"], 1)
        self.assertEqual(
            combined["by_layout"]["multi"]["records"], 1)
        self.assertEqual(
            combined["by_layout"]["portrait"]["records"], 1)
        self.assertEqual(
            combined["by_player_count"]["5"]["records"], 1)
        # test は詳細に入らず、件数と総時間だけ
        self.assertEqual(performance["test_records_excluded"], 1)
        self.assertEqual(performance["test_execution_total_ms"], 999)
        rendered = trace_analyze.render_text(result)
        self.assertIn("段階別処理時間", rendered)
        self.assertIn("counts: fired=3/4", rendered)
        self.assertNotIn("Song A", rendered)
        self.assertNotIn("private-user", rendered)

    def test_label_retry_rescue_rate(self):
        retry = "label_detection_preprocess_retry"
        full = self.perf_trace(
            "a", execution=11000, stages={retry: 10000})
        full["final"]["results"][0]["song_title"] = "Song A"
        full["final"]["results"][0]["song_difficulty"] = "MASTER"
        partial = self.perf_trace(
            "b", execution=21000, stages={retry: 20000})
        unrescued = self.perf_trace(
            "c", execution=31000, stages={retry: 30000},
            layout="no_result", player_count=0)
        unrescued["final"]["results"] = []
        test_fired = self.perf_trace(
            "e", execution=41000, stages={retry: 40000},
            layout="no_result", player_count=0)
        test_fired["final"]["results"] = []
        records = [
            {"trace": full, "label": make_label(), "line": 1},
            {"trace": partial, "label": make_label(), "line": 2},
            {"trace": unrescued, "label": make_label(), "line": 3},
            # 旧トレースは absent として数え、発火には入れない
            {"trace": make_trace("d", timings_ms={"total": 50}),
             "label": make_label(), "line": 4},
            {"trace": self.perf_trace(
                "f", execution=100, stages={"counts": 60}),
             "label": make_label(), "line": 5},
            # test は holdout なので救済率集計に入れない
            {"trace": test_fired, "label": make_label(), "line": 6},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "dev"),
            manifest_record("c", "validation"),
            manifest_record("d", "validation"),
            manifest_record("f", "dev"),
            manifest_record("e", "test"),
        ])
        rescue = result["performance"]["label_retry_rescue"]
        combined = rescue["by_scope"]["dev_validation"]
        self.assertEqual(combined["records"], 5)
        self.assertEqual(combined["performance_absent"], 1)
        self.assertEqual(combined["fired"], 3)
        self.assertEqual(combined["rescued"], 2)
        self.assertAlmostEqual(combined["rescue_rate"], 2 / 3, places=5)
        self.assertAlmostEqual(
            combined["full_match_rate_of_fired"], 1 / 3, places=5)
        outcomes = combined["outcomes"]
        self.assertEqual(outcomes["rescued_full_match"]["count"], 1)
        self.assertEqual(outcomes["rescued_partial_match"]["count"], 1)
        self.assertEqual(outcomes["unrescued_no_result"]["count"], 1)
        self.assertEqual(
            outcomes["unrescued_no_result"]["retry_ms"]["total"], 30000)
        self.assertEqual(combined["counts_complete"]["count"], 2)
        self.assertEqual(combined["counts_complete"]["share_of_rescued"], 1)
        self.assertEqual(combined["retry_ms"]["median"], 20000)
        self.assertEqual(combined["retry_ms"]["p90"], 28000)
        self.assertEqual(combined["retry_ms"]["max"], 30000)
        self.assertEqual(combined["unrescued_retry_time_share"], 0.5)
        self.assertEqual(
            rescue["by_scope"]["dev"]["rescue_rate"], 1)
        self.assertEqual(
            rescue["by_scope"]["validation"]["rescue_rate"], 0)
        self.assertEqual(
            combined["by_layout"]["normal"]["fired"], 2)
        self.assertEqual(
            combined["by_layout"]["no_result"]["rescued"], 0)
        self.assertIn("rescued / fired",
                      rescue["definition"]["rescue_rate"])
        rendered = trace_analyze.render_text(result)
        self.assertIn("ラベル検出前処理再試行の救済率", rendered)
        self.assertIn("rescue_rate=66.7%", rendered)
        self.assertNotIn("Song A", rendered)
        self.assertNotIn("Song A", json.dumps(result, ensure_ascii=False))

    def test_label_retry_success_index_distribution(self):
        retry = "label_detection_preprocess_retry"

        def attempt(index, perfect, miss, ms=1000):
            return {"index": index, "elapsed_ms": ms,
                    "perfect_count": perfect, "miss_count": miss,
                    "error": False}

        rescued_late = self.perf_trace(
            "a", execution=11000, stages={retry: 10000},
            label_retry_attempts=[
                attempt(0, 0, 0), attempt(1, 0, 0), attempt(2, 1, 1)])
        rescued_first = self.perf_trace(
            "b", execution=21000, stages={retry: 20000},
            label_retry_attempts=[attempt(0, 1, 1)])
        # 試行記録の無い旧トレース（performance はある）は absent
        unrescued_old = self.perf_trace(
            "c", execution=31000, stages={retry: 30000},
            layout="no_result", player_count=0)
        unrescued_old["final"]["results"] = []
        unrescued = self.perf_trace(
            "f", execution=41000, stages={retry: 40000},
            layout="no_result", player_count=0,
            label_retry_attempts=[
                attempt(0, 0, 0), attempt(1, 0, 0)])
        unrescued["final"]["results"] = []
        # test は holdout なので分布にも入れない
        test_fired = self.perf_trace(
            "e", execution=51000, stages={retry: 50000},
            label_retry_attempts=[attempt(0, 1, 1)])
        records = [
            {"trace": rescued_late, "label": make_label(), "line": 1},
            {"trace": rescued_first, "label": make_label(), "line": 2},
            {"trace": unrescued_old, "label": make_label(), "line": 3},
            {"trace": unrescued, "label": make_label(), "line": 4},
            {"trace": test_fired, "label": make_label(), "line": 5},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "dev"),
            manifest_record("c", "validation"),
            manifest_record("f", "validation"),
            manifest_record("e", "test"),
        ])
        combined = result["performance"]["label_retry_rescue"][
            "by_scope"]["dev_validation"]
        attempts = combined["attempts"]
        self.assertEqual(attempts["records_with_attempts"], 3)
        self.assertEqual(attempts["attempts_absent"], 1)
        self.assertEqual(attempts["attempt_count_distribution"],
                         {"1": 1, "2": 1, "3": 1})
        self.assertEqual(attempts["success_index_distribution"],
                         {"0": 1, "2": 1})
        self.assertEqual(
            attempts["by_index"]["unknown:0"]["executed"], 3)
        self.assertEqual(attempts["by_index"]["unknown:0"]["success"], 1)
        self.assertEqual(
            attempts["by_index"]["unknown:2"]["executed"], 1)
        self.assertEqual(attempts["by_index"]["unknown:2"]["success"], 1)
        self.assertEqual(
            attempts["by_index"]["unknown:0"]["total_ms"], 3000)
        rendered = trace_analyze.render_text(result)
        self.assertIn("success_index=0:1,2:1", rendered)
        self.assertIn("attempts_absent=1", rendered)

    def test_versus_check_and_structural_gate(self):
        def box(x0):
            return {"x0": x0, "y0": 0.5, "x1": x0 + 0.09, "y1": 0.53}

        def versus_record(path, reason=None, win=None, lose=None):
            return {
                "path": path,
                "fallback_reason": reason,
                "input_size": [2560, 187],
                "scaled_size": [1280, 94],
                "hit_confidence": {
                    "win": win, "lose": lose, "draw": None},
                "scaled_hit_confidence": None,
            }

        # a: 通常画面・縮小で陰性・ラベル左1組（ゲート通過可能）
        normal = self.perf_trace(
            "a", execution=100, stages={"versus_screen_check": 60})
        normal["performance"]["versus_check"] = versus_record(
            "scaled_negative")
        normal["regions"] = {
            "perfect_labels": [box(0.10)],
            "miss_labels": [box(0.10)],
        }
        # b: 対戦画面・フォールバックで陽性・中央ラベルx0=0.45
        versus = self.perf_trace(
            "b", execution=200, stages={"versus_screen_check": 70},
            layout="versus")
        versus["screen_type"] = "versus"
        versus["performance"]["versus_check"] = versus_record(
            "fallback_positive", reason="near_token",
            win=0.98, lose=0.95)
        versus["regions"] = {"versus_perfect_label": box(0.45)}
        # c: 旧トレース（versus_check記録なし・regionsなし）
        old = self.perf_trace(
            "c", execution=300, stages={"versus_screen_check": 80})
        # d: test は holdout で集計に入らない
        test = self.perf_trace(
            "d", execution=400, stages={"versus_screen_check": 90})
        test["performance"]["versus_check"] = versus_record(
            "scaled_positive", win=0.99, lose=0.99)
        test["regions"] = {
            "perfect_labels": [box(0.10)],
            "miss_labels": [box(0.10)],
        }
        records = [
            {"trace": normal, "label": make_label(), "line": 1},
            {"trace": versus, "label": make_label(), "line": 2},
            {"trace": old, "label": make_label(), "line": 3},
            {"trace": test, "label": make_label(), "line": 4},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            # 実manifestでは対戦画像も screen_type=single になる。
            # trace側の screen_type/layout で対戦と判定できること。
            manifest_record("b", "dev"),
            manifest_record("c", "validation"),
            manifest_record("d", "test"),
        ])
        diag = result["performance"]["versus_check"]
        combined = diag["by_scope"]["dev_validation"]
        self.assertEqual(combined["records"], 3)
        self.assertEqual(combined["recorded"], 2)
        self.assertEqual(combined["absent"], 1)
        self.assertEqual(combined["paths"]["scaled_negative"], 1)
        self.assertEqual(combined["paths"]["fallback_positive"], 1)
        self.assertEqual(combined["paths"]["scaled_positive"], 0)
        self.assertEqual(combined["fallback_fired"], 1)
        self.assertEqual(combined["fallback_rate"], 0.5)
        self.assertEqual(
            combined["fallback_reasons"]["near_token"], 1)
        self.assertEqual(combined["positive"], 1)
        win_conf = combined["positive_hit_confidence"]["win"]
        self.assertEqual(win_conf["count"], 1)
        self.assertEqual(win_conf["median"], 0.98)

        gate = diag["structural_gate"]["by_scope"]["dev_validation"]
        self.assertEqual(gate["standard"]["records"], 2)
        self.assertEqual(gate["standard"]["absent"], 1)
        for threshold in ("0.15", "0.2", "0.25"):
            self.assertEqual(
                gate["standard"]["thresholds"][threshold]["passable"], 1)
        self.assertEqual(
            gate["by_layout"]["normal"]["thresholds"]["0.2"]
            ["passable"], 1)
        self.assertEqual(gate["versus"]["records"], 1)
        self.assertEqual(gate["versus"]["absent"], 0)
        self.assertEqual(
            gate["versus"]["perfect_label_x0"]["median"], 0.45)
        rendered = trace_analyze.render_text(result)
        self.assertIn("対戦画面判定", rendered)
        self.assertIn("fallback_rate=50.0%", rendered)
        self.assertIn("構造ゲート判断材料", rendered)
        self.assertIn("perfect_label_x0 min/median/max=0.45/0.45/0.45",
                      rendered)
        self.assertNotIn("Song A", rendered)

    def test_speedup_diagnostics_and_retry_calls(self):
        retry = "label_detection_preprocess_retry"

        def attempt(index, perfect, miss, call_id, scope):
            return {"index": index, "elapsed_ms": 100,
                    "perfect_count": perfect, "miss_count": miss,
                    "error": False, "call_id": call_id, "scope": scope}

        # 1件の中で extract が2回呼ばれ、帯で失敗して全画面で成功、
        # 次の呼び出しは帯 index0 で成功する形
        trace_a = self.perf_trace(
            "a", execution=5000, stages={retry: 3000, "counts": 100},
            label_retry_attempts=[
                attempt(0, 0, 0, 10, "band"),
                attempt(1, 0, 0, 10, "band"),
                attempt(0, 1, 1, 10, "full"),
                attempt(0, 1, 1, 11, "band"),
            ])
        trace_a["performance"]["counts_tesseract"] = [
            {"reason": "adopted", "adopt_path": "relaxed",
             "min_confidence": 3.0, "sum_match": True,
             "attempts": 2, "retry_adopted": True},
            {"reason": "adopted", "adopt_path": "all_high_confidence",
             "min_confidence": 92.0, "sum_match": True},
            # 旧trace形式（adopt_path記録なし）の採用は absent に数える
            {"reason": "adopted", "min_confidence": 88.0,
             "sum_match": True},
            {"reason": "sum_mismatch", "min_confidence": 95.0,
             "sum_match": False, "attempts": 2, "retry_adopted": False},
            # 対戦画面の先行読みは通常経路の分母に混ぜず別集計
            {"reason": "adopted", "context": "versus",
             "min_confidence": 90.0, "sum_match": True},
            {"reason": "sum_mismatch", "context": "versus",
             "min_confidence": 90.0, "sum_match": False},
        ]
        trace_a["performance"]["blur_label_search"] = {
            "searches": 1, "early_exit": True}
        trace_b = self.perf_trace(
            "b", execution=6000, stages={"counts": 200})
        trace_b["performance"]["counts_tesseract"] = [
            {"reason": "low_confidence", "min_confidence": 40.0,
             "sum_match": True},
            # 旧trace形式（sum_match記録なし）でも落ちない
            {"reason": "low_confidence", "min_confidence": 65.0}]
        trace_b["performance"]["blur_label_search"] = {
            "searches": 2, "early_exit": False}
        # test は holdout で集計に入らない
        trace_test = self.perf_trace(
            "e", execution=7000, stages={"counts": 300})
        trace_test["performance"]["counts_tesseract"] = [
            {"reason": "adopted", "min_confidence": 99.0}]
        records = [
            {"trace": trace_a, "label": make_label(), "line": 1},
            {"trace": trace_b, "label": make_label(), "line": 2},
            {"trace": trace_test, "label": make_label(), "line": 3},
        ]
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "validation"),
            manifest_record("e", "test"),
        ])
        speedup = result["performance"]["speedup"]
        counts_tess = speedup["counts_tesseract"]["dev_validation"]
        self.assertEqual(counts_tess["executed_players"], 6)
        self.assertEqual(counts_tess["adopted"], 3)
        self.assertEqual(counts_tess["versus_executed"], 2)
        self.assertEqual(counts_tess["versus_adopted"], 1)
        self.assertEqual(counts_tess["adopt_paths"], {
            "all_high_confidence": 1, "relaxed": 1, "absent": 1})
        self.assertEqual(counts_tess["reasons"]["sum_mismatch"], 1)
        self.assertEqual(counts_tess["reasons"]["low_confidence"], 2)
        self.assertEqual(counts_tess["min_confidence_buckets"],
                         {"0-9": 1, "40-49": 1, "60-69": 1,
                          "80-89": 1, "90-99": 2})
        cross = counts_tess["sum_match_by_confidence_bucket"]
        self.assertEqual(cross["0-9"]["sum_match"], 1)
        self.assertEqual(cross["40-49"]["sum_match"], 1)
        self.assertEqual(cross["60-69"]["sum_match_absent"], 1)
        self.assertEqual(cross["80-89"]["sum_match"], 1)
        self.assertEqual(cross["90-99"]["sum_match"], 1)
        self.assertEqual(cross["90-99"]["sum_mismatch"], 1)
        self.assertEqual(counts_tess["low_confidence_sum_match"], 1)
        self.assertEqual(counts_tess["retry_attempted"], 2)
        self.assertEqual(counts_tess["retry_adopted"], 1)
        blur = speedup["blur_label_search"]["dev_validation"]
        self.assertEqual(blur["fired"], 2)
        self.assertEqual(blur["early_exit"], 1)
        self.assertEqual(
            blur["searches_distribution"], {"1": 1, "2": 1})
        attempts = result["performance"]["label_retry_rescue"][
            "by_scope"]["dev_validation"]["attempts"]
        self.assertEqual(attempts["call_count"], 2)
        self.assertEqual(attempts["attempt_count_distribution"],
                         {"1": 1, "3": 1})
        self.assertEqual(attempts["success_index_distribution"],
                         {"0": 2})
        self.assertEqual(attempts["success_by_scope"]["band"], {"0": 1})
        self.assertEqual(attempts["success_by_scope"]["full"], {"0": 1})
        rendered = trace_analyze.render_text(result)
        self.assertIn("判定数tesseract先行", rendered)
        self.assertIn(
            "adopted=3 (all_high_confidence=1,relaxed=1,absent=1)",
            rendered)
        self.assertIn("adoption_rate=50.0%", rendered)
        self.assertIn(
            "min_confidence分布: 0-9:1,40-49:1,60-69:1,80-89:1,90-99:2",
            rendered)
        self.assertIn("low_confidenceかつ合計一致=1", rendered)
        self.assertIn("blur_label_search: fired=2 early_exit=1", rendered)
        self.assertIn("success_band=0:1", rendered)

    def test_old_traces_only_do_not_crash(self):
        records = [
            {"trace": make_trace("a"), "label": make_label(), "line": 1},
        ]
        result = self.analyze(records, [manifest_record("a", "dev")])
        combined = result["performance"]["by_scope"]["dev_validation"]
        self.assertEqual(combined["performance_absent"], 1)
        self.assertEqual(combined["stages"], [])
        self.assertIsNone(combined["execution_ms"]["median"])
        rescue = result["performance"]["label_retry_rescue"][
            "by_scope"]["dev_validation"]
        self.assertEqual(rescue["fired"], 0)
        self.assertEqual(rescue["performance_absent"], 1)
        self.assertIsNone(rescue["rescue_rate"])
        versus = result["performance"]["versus_check"][
            "by_scope"]["dev_validation"]
        self.assertEqual(versus["absent"], 1)
        self.assertIsNone(versus["fallback_rate"])
        gate = result["performance"]["versus_check"][
            "structural_gate"]["by_scope"]["dev_validation"]
        self.assertEqual(gate["standard"]["absent"], 1)
        self.assertEqual(gate["versus"]["records"], 0)
        rendered = trace_analyze.render_text(result)
        self.assertIn("段階別処理時間", rendered)

if __name__ == "__main__":
    unittest.main()


class DifficultyReverseDiagnosisTest(unittest.TestCase):
    def analyze(self, records, manifest_records):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text(json.dumps({"records": manifest_records}),
                            encoding="utf-8")
            manifest = trace_analyze.load_manifest(path)
        return trace_analyze.analyze_records(records, manifest)

    def reverse_trace(self, sha, *, label_candidates=None,
                      counts=(85, 10, 0, 0, 0), candidates=None):
        return make_trace(
            sha,
            difficulty={
                "label_candidates": label_candidates or [],
                "label_difficulty": None,
                "is_multi": False,
                "players": [{
                    "player": 1,
                    "total_notes": sum(counts),
                    "reverse_lookup_candidates": [],
                    "selected": None,
                    "reason": "total_notes_not_in_chart",
                }],
            },
            players=[{
                "player": 1,
                "counts_candidates": candidates or [candidate(counts)],
                "selected_counts": list(counts),
            }],
            final={"results": [{
                "player": 1,
                "song_title": "Song A",
                "song_difficulty": None,
                "perfect": counts[0],
                "great": counts[1],
                "good": counts[2],
                "bad": counts[3],
                "miss": counts[4],
            }]},
        )

    def test_classifies_label_custom_and_counts_candidate(self):
        records = [
            {"trace": self.reverse_trace(
                "a", label_candidates=[{
                    "difficulty": "MASTER", "confidence": 0.9}]),
             "label": make_label(), "line": 1},
            {"trace": self.reverse_trace(
                "b", counts=(90, 10, 0, 0, 0)),
             "label": make_label(players=[{
                 "difficulty": "MASTER", "perfect": 90, "great": 10,
                 "good": 0, "bad": 0, "miss": 0}]),
             "line": 2},
            {"trace": self.reverse_trace(
                "c", candidates=[
                    candidate([85, 10, 0, 0, 0]),
                    candidate([90, 10, 0, 0, 0]),
                ]),
             "label": make_label(), "line": 3},
            {"trace": self.reverse_trace("d"),
             "label": make_label(), "line": 4},
        ]
        # bは真値合計100がchart MASTER=100と合うため公式譜面になる。
        # カスタム想定にするためchart側だけ別合計へ差し替える。
        records[1]["trace"]["master_charts"] = {
            "Song A": {"MASTER": 110, "EXPERT": 80}}
        result = self.analyze(records, [
            manifest_record("a", "dev"),
            manifest_record("b", "dev"),
            manifest_record("c", "validation"),
            manifest_record("d", "test"),
        ])
        diagnosis = result["difficulty_reverse_diagnosis"]
        combined = diagnosis["by_scope"]["dev_validation"]
        self.assertEqual(combined["total"], 3)
        self.assertEqual(
            combined["classification"]["label_candidate_truth_unused"], 1)
        self.assertEqual(
            combined["classification"]["custom_chart_likely"], 1)
        self.assertEqual(
            combined["classification"]
            ["counts_candidate_truth_not_selected"], 1)
        self.assertEqual(diagnosis["test_records_excluded"], 1)
        rendered = trace_analyze.render_text(result)
        self.assertIn("難易度逆引き失敗診断", rendered)
        self.assertNotIn("Song A", rendered)
