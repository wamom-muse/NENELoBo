"""リプレイ上限・層別サンプル・トレース再開のテスト。"""

import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import evaluate
import evaluation
import replay_sampling
import trace_cache

COUNTS = {"perfect": 90, "great": 10, "good": 0, "bad": 0, "miss": 0}


def make_label(source="manual", players=1):
    return {
        "song_title": "Song A",
        "players": [
            dict(COUNTS, difficulty="MASTER") for _ in range(players)
        ],
        "source": source,
    }


def success_prediction(players=1, **extra):
    prediction = {"results": [
        dict(COUNTS, player=i + 1, song_title="Song A",
             song_difficulty="MASTER")
        for i in range(players)
    ]}
    prediction.update(extra)
    return prediction


def write_image(images, name, size=(320, 180), color=(20, 30, 40)):
    path = images / name
    Image.new("RGB", size, color).save(path)
    return path


def make_pair(images, name, *, source="manual", players=1,
              prediction=None, size=(320, 180), color=(20, 30, 40)):
    write_image(images, name, size=size, color=color)
    return {
        "image": name,
        "label": make_label(source=source, players=players),
        "prediction": (
            success_prediction(players=players)
            if prediction is None else prediction),
    }


def make_trace(image_id):
    return {
        "trace_version": 1,
        "image_id": image_id,
        "final": {"results": [
            dict(COUNTS, player=1, song_title="Song A",
                 song_difficulty="MASTER", score=290)]},
    }


class ReplaySamplingTest(unittest.TestCase):
    def test_limit_exact_and_unlimited(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            pairs = [
                make_pair(images, f"{i:02d}.png", color=(i, i, i))
                for i in range(5)
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            self.assertEqual(
                len(replay_sampling.select_pairs(candidates)), 5)
            selected = replay_sampling.select_pairs(candidates, limit=3)
            self.assertEqual(
                [p["image"] for p in selected],
                ["00.png", "01.png", "02.png"])
            with self.assertRaises(replay_sampling.ReplaySamplingError):
                replay_sampling.select_pairs(candidates, limit=0)

    def test_seed_is_deterministic_and_changes_within_stratum(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            pairs = [
                make_pair(
                    images, f"{i:02d}.png", source="ocr-confirmed",
                    color=(i, i, i))
                for i in range(50)
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            first = replay_sampling.select_pairs(
                candidates, limit=10, stratified=True, seed=1)
            again = replay_sampling.select_pairs(
                candidates, limit=10, stratified=True, seed=1)
            other = replay_sampling.select_pairs(
                candidates, limit=10, stratified=True, seed=2)
            self.assertEqual(
                [p["image"] for p in first],
                [p["image"] for p in again])
            self.assertNotEqual(
                {p["image"] for p in first},
                {p["image"] for p in other})

    def test_rare_strata_are_included(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            pairs = [
                make_pair(
                    images, f"filler-{i:03d}.png",
                    source="ocr-confirmed", color=(i % 256, 10, 10))
                for i in range(100)
            ]
            pairs.append(make_pair(
                images, "portrait.png", source="ocr-confirmed",
                size=(90, 160), color=(1, 2, 3)))
            pairs.append(make_pair(
                images, "multi.png", source="ocr-confirmed", players=2,
                color=(4, 5, 6)))
            pairs.append(make_pair(
                images, "old.png", source="ocr-confirmed",
                prediction=success_prediction(
                    backfill={"postedAt": "2023-05-01T00:00:00Z"}),
                color=(7, 8, 9)))
            pairs.append(make_pair(
                images, "quality-b.png", source="manual",
                color=(10, 11, 12)))
            title_null = success_prediction()
            title_null["results"][0]["song_title"] = None
            pairs.append(make_pair(
                images, "title-null.png", source="ocr-confirmed",
                prediction=title_null, color=(13, 14, 15)))
            pairs.append(make_pair(
                images, "no-result.png", source="ocr-confirmed",
                prediction={"results": []}, color=(16, 17, 18)))

            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            selected = replay_sampling.select_pairs(
                candidates, limit=20, stratified=True, seed=20261223)
            names = {p["image"] for p in selected}
            self.assertEqual(len(selected), 20)
            self.assertTrue({
                "portrait.png", "multi.png", "old.png", "quality-b.png",
                "title-null.png", "no-result.png",
            }.issubset(names))

    def test_manifest_representatives_and_unavailable_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, "a.png", color=(1, 1, 1)),
                make_pair(images, "b.png", color=(2, 2, 2)),
                make_pair(images, "c.png", color=(3, 3, 3)),
            ]
            sha = {
                name: hashlib.sha256(
                    (images / name).read_bytes()).hexdigest()
                for name in ("a.png", "b.png", "c.png")
            }

            def record(name, representative, group):
                return {
                    "image_id": "sha256:" + sha[name],
                    "sha256": sha[name],
                    "relative_path": f"images/{name}",
                    "evaluation_representative": representative,
                    "group_id": group,
                    "label_quality": "B",
                    "split": "dev",
                    "era_bucket": "2024",
                    "aspect_bucket": "wide_16_9",
                    "screen_type": "single",
                    "source_kind": "live",
                }

            unavailable_sha = "f" * 64
            manifest = {
                "dataset_version": "test",
                "records": [
                    record("a.png", True, "group:1"),
                    record("b.png", False, "group:1"),
                    record("c.png", False, "group:2"),
                    {
                        "image_id": "sha256:" + unavailable_sha,
                        "sha256": unavailable_sha,
                        "relative_path": "backfill-1/redacted.png",
                        "evaluation_representative": True,
                        "group_id": "group:3",
                        "label_quality": "C",
                        "split": "test",
                        "era_bucket": "2023",
                        "aspect_bucket": "portrait",
                        "screen_type": "multi",
                        "source_kind": "backfill-1",
                    },
                ],
            }
            manifest_path = root / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest), encoding="utf-8")

            candidates, info = replay_sampling.annotate_pairs(
                images, pairs, manifest_path=manifest_path)
            self.assertEqual([p["image"] for p in candidates], ["a.png"])
            self.assertEqual(info["manifest_unavailable"], 1)
            self.assertEqual(
                candidates[0]["_sampling"]["split"], "dev")

    def test_manifest_duplicate_sha_pairs_are_uniquified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            first = make_pair(images, "a.png", color=(1, 1, 1))
            (images / "b.png").write_bytes((images / "a.png").read_bytes())
            second = {
                "image": "b.png",
                "label": make_label(source="ocr-confirmed"),
                "prediction": success_prediction(),
            }
            sha = hashlib.sha256(
                (images / "a.png").read_bytes()).hexdigest()
            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps({
                "dataset_version": "test",
                "records": [{
                    "image_id": "sha256:" + sha,
                    "sha256": sha,
                    "relative_path": "images/b.png",
                    "evaluation_representative": True,
                    "group_id": "group:1",
                    "label_quality": "C",
                    "label_source": "ocr-confirmed",
                    "prediction_status": "present",
                    "split": "dev",
                    "era_bucket": "2024",
                    "aspect_bucket": "wide_16_9",
                    "screen_type": "single",
                    "source_kind": "live",
                }],
            }), encoding="utf-8")

            candidates, info = replay_sampling.annotate_pairs(
                images, [first, second], manifest_path=manifest_path)
            self.assertEqual([p["image"] for p in candidates], ["b.png"])
            self.assertEqual(info["candidate_total"], 1)
            self.assertEqual(info["duplicate_pair_excluded"], 1)
            self.assertEqual(info["matched_pair_total"], 2)
            self.assertEqual(
                info["candidate_total"] + info["manifest_unavailable"],
                info["manifest"]["representatives"])
            self.assertEqual(
                candidates[0]["label"]["source"], "ocr-confirmed")

    def test_stratified_without_manifest_uniquifies_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            first = make_pair(images, "a.png", color=(1, 1, 1))
            (images / "b.png").write_bytes((images / "a.png").read_bytes())
            second = {
                "image": "b.png",
                "label": make_label(source="ocr-confirmed"),
                "prediction": success_prediction(),
            }
            third = make_pair(images, "c.png", color=(2, 2, 2))
            candidates, info = replay_sampling.annotate_pairs(
                images, [first, second, third], dedupe_candidates=True)
            self.assertEqual(len(candidates), 2)
            self.assertEqual(info["duplicate_pair_excluded"], 1)
            selected = replay_sampling.select_pairs(
                candidates, limit=2, stratified=True)
            self.assertEqual(
                len({p["_sha256"] for p in selected}), 2)

    def test_stratified_does_not_select_same_group_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, "a.png", color=(1, 1, 1)),
                make_pair(images, "b.png", color=(2, 2, 2)),
                make_pair(images, "c.png", color=(3, 3, 3)),
            ]
            records = []
            for pair, group in zip(
                    pairs, ("group:1", "group:1", "group:2")):
                sha = hashlib.sha256(
                    (images / pair["image"]).read_bytes()).hexdigest()
                records.append({
                    "image_id": "sha256:" + sha,
                    "sha256": sha,
                    "relative_path": "images/" + pair["image"],
                    "evaluation_representative": True,
                    "group_id": group,
                    "label_quality": "B",
                    "split": "dev",
                    "era_bucket": "2024",
                    "aspect_bucket": "wide_16_9",
                    "screen_type": "single",
                    "source_kind": "live",
                })
            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps({
                "dataset_version": "test", "records": records,
            }), encoding="utf-8")
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs, manifest_path=manifest_path)
            selected = replay_sampling.select_pairs(
                candidates, limit=2, stratified=True)
            self.assertEqual(len(selected), 2)
            self.assertEqual(
                len({p["_sampling"]["group_id"] for p in selected}), 2)
            self.assertIn("c.png", {p["image"] for p in selected})

    def _synthetic_candidates(self, count, overrides=None):
        overrides = overrides or {}
        candidates = []
        for i in range(count):
            metadata = {
                "label_quality": "C",
                "split": "dev",
                "era": "2025",
                "aspect": "wide_16_9",
                "screen_type": "single",
                "source_kind": "live",
                "group_id": f"group:{i}",
                "failure_tags": [],
                "primary_failure": "success",
            }
            metadata.update(overrides.get(i, {}))
            candidates.append({
                "image": f"{i:04d}.png",
                "_sha256": hashlib.sha256(
                    f"img-{i}".encode()).hexdigest(),
                "_sampling": metadata,
            })
        return candidates

    def test_stratified_execution_order_is_seed_shuffled(self):
        candidates = self._synthetic_candidates(100)
        first = replay_sampling.select_pairs(
            candidates, limit=50, stratified=True, seed=7)
        again = replay_sampling.select_pairs(
            candidates, limit=50, stratified=True, seed=7)
        other = replay_sampling.select_pairs(
            candidates, limit=50, stratified=True, seed=8)
        self.assertEqual(
            [p["image"] for p in first],
            [p["image"] for p in again])
        # 実行順はファイル名順ではない（打ち切り時の代表性）。
        self.assertNotEqual(
            [p["image"] for p in first],
            sorted(p["image"] for p in first))
        self.assertNotEqual(
            [p["image"] for p in first],
            [p["image"] for p in other])

    def test_complement_hard_counts_1463(self):
        # 候補1463・limit1000 で補集合463＋難ケース537になる形。
        candidates = self._synthetic_candidates(1463)
        base = replay_sampling.select_pairs(
            candidates, limit=1000, stratified=True, seed=20261230)
        selected, stats = replay_sampling.select_complement_hard(
            candidates, limit=1000, base_seed=20261230, seed=20261231)
        self.assertEqual(len(selected), 1000)
        self.assertEqual(stats["complement_total"], 463)
        self.assertEqual(stats["complement_selected"], 463)
        self.assertEqual(stats["hard_fill"], 537)
        names = {p["image"] for p in selected}
        complement = {p["image"] for p in candidates} - {
            p["image"] for p in base}
        self.assertTrue(complement.issubset(names))
        # 1回目＋2回目で候補全体をカバーする。
        self.assertEqual(
            {p["image"] for p in base} | names,
            {p["image"] for p in candidates})

    def test_complement_hard_prefers_exception_layouts(self):
        overrides = {
            0: {"aspect": "portrait"},
            1: {"screen_type": "multi"},
            2: {"screen_type": "versus"},
            3: {"primary_failure": "title_null",
                "failure_tags": ["title_null"]},
            4: {"label_quality": "B"},
        }
        candidates = self._synthetic_candidates(30, overrides)
        base = replay_sampling.select_pairs(
            candidates, limit=20, stratified=True, seed=1)
        selected, stats = replay_sampling.select_complement_hard(
            candidates, limit=20, base_seed=1, seed=2)
        self.assertEqual(len(selected), 20)
        self.assertEqual(
            stats["complement_selected"] + stats["hard_fill"], 20)
        names = {p["image"] for p in selected}
        # 例外レイアウトは補集合か難ケース充当のどちらかで必ず入る。
        self.assertTrue(
            {"0000.png", "0001.png", "0002.png"}.issubset(names))
        complement = {p["image"] for p in candidates} - {
            p["image"] for p in base}
        self.assertTrue(complement.issubset(names))

    def test_screen_taxonomy_medley_single_versus_exception(self):
        medley_pair = {
            "label": make_label(),
            "prediction": success_prediction(
                discord={"format": "medley-card"}),
        }
        self.assertEqual(
            replay_sampling._screen_type(medley_pair), "single")
        versus_pair = {
            "label": make_label(),
            "prediction": success_prediction(
                discord={"format": "single-card"},
                trace={"screen_type": "versus"}),
        }
        self.assertEqual(
            replay_sampling._screen_type(versus_pair), "versus")

        candidates = self._synthetic_candidates(4, {
            0: {"screen_type": "medley"},
            1: {"screen_type": "versus"},
            2: {"screen_type": "multi"},
            3: {"aspect": "portrait"},
        })
        tiers = [
            replay_sampling._hard_priority_key(1, pair)[0]
            for pair in candidates]
        # medley は例外扱いせず、portrait/multi/versus は例外優先。
        self.assertEqual(tiers, [3, 0, 0, 0])
        breakdown = replay_sampling.breakdown(candidates)
        self.assertEqual(
            breakdown["screen_type"],
            {"multi": 1, "single": 2, "versus": 1})

    def test_complement_hard_large_complement_and_small_pool(self):
        candidates = self._synthetic_candidates(100)
        selected, stats = replay_sampling.select_complement_hard(
            candidates, limit=30, base_seed=1, seed=2)
        # 補集合70件 >= limit30 なので補集合から層別30件。
        self.assertEqual(len(selected), 30)
        self.assertEqual(stats["complement_total"], 70)
        self.assertEqual(stats["complement_selected"], 30)
        self.assertEqual(stats["hard_fill"], 0)

        small = self._synthetic_candidates(10)
        selected, stats = replay_sampling.select_complement_hard(
            small, limit=30, base_seed=1, seed=2)
        self.assertEqual(len(selected), 10)
        self.assertEqual(stats["hard_fill"], 0)

    def test_manifest_missing_is_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(replay_sampling.ReplaySamplingError):
                replay_sampling.annotate_pairs(
                    Path(tmp), [], manifest_path=Path(tmp) / "none.json")


class ReplayResumeTest(unittest.TestCase):
    def test_append_resume_skips_existing_image_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, "a.png", color=(1, 1, 1)),
                make_pair(images, "b.png", color=(2, 2, 2)),
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            trace_path = root / "nested" / "traces.jsonl"
            trace_path.parent.mkdir()
            existing_id = "sha256:" + candidates[0]["_sha256"]
            trace_path.write_text(json.dumps({
                "trace": make_trace(existing_id),
                "label": make_label(),
            }) + "\n", encoding="utf-8")
            response = {
                "results": success_prediction()["results"],
                "trace": make_trace("sha256:" + candidates[1]["_sha256"]),
            }
            with patch.object(
                    evaluation, "fetch_prediction",
                    return_value=response) as fetch:
                out = evaluation.replay_pairs(
                    images, candidates, "http://example.invalid/ocr",
                    trace_path=trace_path)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(len(out), 2)
            self.assertEqual(
                out[0]["prediction"]["results"][0]["song_title"],
                "Song A")
            self.assertEqual(
                len(trace_cache.load_trace_records(trace_path)), 2)

    def test_trace_is_appended_before_later_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, "a.png", color=(1, 1, 1)),
                make_pair(images, "b.png", color=(2, 2, 2)),
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            trace_path = root / "traces.jsonl"
            response = {
                "results": success_prediction()["results"],
                "trace": make_trace("sha256:" + candidates[0]["_sha256"]),
            }
            with patch.object(
                    evaluation, "fetch_prediction",
                    side_effect=[response, RuntimeError("boom")]):
                out = evaluation.replay_pairs(
                    images, candidates, "http://example.invalid/ocr",
                    trace_path=trace_path)
            self.assertEqual(len(trace_cache.load_trace_records(trace_path)), 1)
            self.assertIsNone(out[1]["prediction"])
            self.assertEqual(out[1]["_replay_error"], "boom")

    def test_broken_existing_trace_is_line_numbered_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [make_pair(images, "a.png")]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            trace_path = root / "traces.jsonl"
            trace_path.write_text(
                json.dumps({"trace": make_trace("sha256:" + "a" * 64)})
                + "\n{broken\n",
                encoding="utf-8")
            with self.assertRaises(trace_cache.TraceCacheError) as ctx:
                evaluation.replay_pairs(
                    images, candidates, "http://example.invalid/ocr",
                    trace_path=trace_path)
            self.assertIn(":2:", str(ctx.exception))

    def test_overwrite_waits_for_first_successful_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [make_pair(images, "a.png")]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            trace_path = root / "traces.jsonl"
            original = json.dumps({
                "trace": make_trace("sha256:" + "a" * 64),
                "label": make_label(),
            }) + "\n"
            trace_path.write_text(original, encoding="utf-8")
            with patch.object(
                    evaluation, "fetch_prediction",
                    return_value={"results": []}):
                with self.assertRaises(RuntimeError):
                    evaluation.replay_pairs(
                        images, candidates,
                        "http://example.invalid/ocr",
                        trace_path=trace_path, overwrite_trace=True)
            self.assertEqual(
                trace_path.read_text(encoding="utf-8"), original)


    def test_concurrency_two_preserves_order_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, f"{i}.png", color=(i, i, i))
                for i in range(6)
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            trace_path = root / "traces.jsonl"
            lock = threading.Lock()
            active = 0
            max_active = 0

            def fake_fetch(_url, filename, data, timeout=180, trace=False):
                nonlocal active, max_active
                self.assertTrue(trace)
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    # 完了順を選択順とずらしても結果順は保たれる。
                    time.sleep(0.01 * (6 - int(filename[0])))
                    image_id = "sha256:" + hashlib.sha256(data).hexdigest()
                    return {
                        "results": success_prediction()["results"],
                        "trace": make_trace(image_id),
                    }
                finally:
                    with lock:
                        active -= 1

            with patch.object(
                    evaluation, "fetch_prediction",
                    side_effect=fake_fetch) as fetch:
                out = evaluation.replay_pairs(
                    images, candidates, "http://example.invalid/ocr",
                    trace_path=trace_path, concurrency=2)
                self.assertEqual(
                    [p["image"] for p in out],
                    [f"{i}.png" for i in range(6)])
                self.assertGreaterEqual(max_active, 2)
                records = trace_cache.load_trace_records(trace_path)
                self.assertEqual(len(records), 6)
                self.assertEqual(
                    len({r["trace"]["image_id"] for r in records}), 6)

                out = evaluation.replay_pairs(
                    images, candidates, "http://example.invalid/ocr",
                    trace_path=trace_path, concurrency=2)
                self.assertEqual(fetch.call_count, 6)
                self.assertEqual(len(out), 6)

    def test_concurrency_trace_missing_stops_before_mass_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, f"{i}.png", color=(i, i, i))
                for i in range(5)
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            with patch.object(
                    evaluation, "fetch_prediction",
                    return_value={"results": []}) as fetch:
                with self.assertRaises(RuntimeError):
                    evaluation.replay_pairs(
                        images, candidates,
                        "http://example.invalid/ocr",
                        trace_path=root / "traces.jsonl",
                        concurrency=3)
            self.assertEqual(fetch.call_count, 1)

    def test_concurrency_individual_failure_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            pairs = [
                make_pair(images, f"{i}.png", color=(i, i, i))
                for i in range(5)
            ]
            candidates, _info = replay_sampling.annotate_pairs(
                images, pairs)
            trace_path = root / "traces.jsonl"

            def fake_fetch(_url, filename, data, timeout=180, trace=False):
                if filename == "2.png":
                    raise RuntimeError("boom")
                image_id = "sha256:" + hashlib.sha256(data).hexdigest()
                return {
                    "results": success_prediction()["results"],
                    "trace": make_trace(image_id),
                }

            with patch.object(
                    evaluation, "fetch_prediction",
                    side_effect=fake_fetch):
                out = evaluation.replay_pairs(
                    images, candidates, "http://example.invalid/ocr",
                    trace_path=trace_path, concurrency=2)
            self.assertEqual(
                [p["image"] for p in out],
                [f"{i}.png" for i in range(5)])
            self.assertIsNone(out[2]["prediction"])
            self.assertEqual(out[2]["_replay_error"], "boom")
            self.assertEqual(
                len(trace_cache.load_trace_records(trace_path)), 4)

    def test_invalid_concurrency_is_error(self):
        for concurrency in (0, 4, True, "2"):
            with self.subTest(concurrency=concurrency):
                with self.assertRaises(ValueError):
                    evaluation.replay_pairs(
                        Path("."), [], "http://example.invalid/ocr",
                        concurrency=concurrency)


class EvaluateCliTest(unittest.TestCase):
    def _write_dataset(self, root):
        images = root / "images"
        images.mkdir(parents=True)
        for i in range(3):
            name = f"{i}.png"
            write_image(images, name, color=(i, i, i))
            label = make_label()
            label["prediction"] = success_prediction()
            (images / (name + ".json")).write_text(
                json.dumps(label), encoding="utf-8")
        return images

    def test_dry_run_sends_nothing_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_dataset(root)
            trace_path = root / "traces.jsonl"
            out = io.StringIO()
            with patch.object(evaluate, "replay_pairs") as replay, \
                    redirect_stdout(out):
                evaluate.main([
                    "--data-dir", str(root),
                    "--replay", "--limit", "2", "--stratified",
                    "--seed", "20261223",
                    "--trace-output", str(trace_path),
                    "--concurrency", "2",
                    "--dry-run",
                ])
            replay.assert_not_called()
            self.assertFalse(trace_path.exists())
            self.assertIn("重複pair除外: 0件", out.getvalue())
            self.assertIn("選択: 2件", out.getvalue())
            self.assertIn("並行数: 2", out.getvalue())
            self.assertIn("dry-run", out.getvalue())

    def test_dry_run_complement_hard_shows_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_dataset(root)  # 候補3件
            out = io.StringIO()
            with patch.object(evaluate, "replay_pairs") as replay, \
                    redirect_stdout(out):
                evaluate.main([
                    "--data-dir", str(root),
                    "--replay", "--limit", "2", "--stratified",
                    "--selection", "complement-hard",
                    "--base-seed", "20261230", "--seed", "20261231",
                    "--dry-run",
                ])
            replay.assert_not_called()
            text = out.getvalue()
            self.assertIn("選択方式: complement-hard", text)
            # 候補3・limit2: 補集合1件＋難ケース充当1件。
            self.assertIn("補集合: 1件（補集合全体 1件）", text)
            self.assertIn("例外・難ケース充当: 1件", text)

    def test_cli_trace_collection_resumes_with_same_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = self._write_dataset(root)
            trace_path = root / "traces.jsonl"
            argv = [
                "--data-dir", str(root),
                "--replay", "--limit", "2", "--stratified",
                "--seed", "20261223",
                "--trace-output", str(trace_path),
            ]

            def fake_fetch(_url, filename, data, timeout=180, trace=False):
                self.assertTrue(trace)
                image_id = "sha256:" + hashlib.sha256(data).hexdigest()
                return {
                    "results": success_prediction()["results"],
                    "trace": make_trace(image_id),
                }

            with patch.object(
                    evaluation, "fetch_prediction",
                    side_effect=fake_fetch) as fetch, \
                    redirect_stdout(io.StringIO()):
                evaluate.main(argv)
                evaluate.main(argv)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(
                len(trace_cache.load_trace_records(trace_path)), 2)
            self.assertTrue(images.is_dir())

    def test_invalid_combinations_are_errors(self):
        cases = [
            ["--replay", "--limit", "0"],
            ["--replay", "--stratified"],
            ["--replay", "--seed", "1"],
            ["--limit", "1"],
            ["--replay", "--overwrite-trace"],
            ["--replay", "--concurrency", "0"],
            ["--replay", "--concurrency", "4"],
            ["--concurrency", "2"],
            ["--replay", "--limit", "2", "--stratified",
             "--selection", "complement-hard"],
            ["--replay", "--stratified",
             "--selection", "complement-hard", "--base-seed", "1"],
            ["--replay", "--limit", "2", "--stratified",
             "--base-seed", "1"],
            ["--selection", "complement-hard", "--base-seed", "1"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        evaluate.main(argv)


if __name__ == "__main__":
    unittest.main()
