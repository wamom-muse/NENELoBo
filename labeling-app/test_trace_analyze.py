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
            counts["no_result_screen_type"]
            ["unknown_no_label_regions"], 1)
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

    def test_bad_manifest_is_explicit_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text("{}", encoding="utf-8")
            with self.assertRaises(trace_analyze.TraceAnalyzeError):
                trace_analyze.load_manifest(path)


if __name__ == "__main__":
    unittest.main()
