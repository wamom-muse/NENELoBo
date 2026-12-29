"""tuning_dataset.py / tuning_report.py（Phase 0）の単体テスト。

実行: python3 -m unittest test_tuning_dataset -v
"""
import json
import random
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

import tuning_dataset
import tuning_report

COUNTS = {"perfect": 100, "great": 2, "good": 1, "bad": 0, "miss": 1}
SECRET_USER_ID = "1" * 18
SECRET_MESSAGE_ID = "2" * 18
SECRET_CHANNEL_ID = "3" * 18
SECRET_USERNAME = "secret-labeler-name"
SECRET_PLAYER_NAME = "secret-player-name"


def make_image(path, width=64, height=36, pattern="horizontal",
               tweak=False):
    image = Image.new("RGB", (width, height))
    pixels = []
    for y in range(height):
        for x in range(width):
            if pattern == "horizontal":
                value = int(x / max(width - 1, 1) * 255)
            elif pattern == "vertical":
                value = int(y / max(height - 1, 1) * 255)
            elif pattern == "checker":
                value = 255 if (x // 4 + y // 4) % 2 else 0
            elif pattern.startswith("seed"):
                seed = int(pattern[4:])
                value = ((x // 4) * 73 + (y // 4) * 149
                         + seed * 31 + x) % 256
            else:  # blocks
                value = (x * 37 + y * 91) % 256
            pixels.append((value, value, value))
    image.putdata(pixels)
    if tweak:
        image.putpixel((0, 0), (1, 1, 1))
    image.save(path)
    return path


def write_json(path, data):
    path.write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")


def label(title="Song A", source="manual", **extra):
    data = {
        "song_title": title,
        "players": [dict(COUNTS, difficulty="MASTER")],
        "source": source,
        "labeled_by": {
            "id": SECRET_USER_ID,
            "username": SECRET_USERNAME,
        },
    }
    data.update(extra)
    return data


def prediction(title="Song A", difficulty="MASTER", counts=None, **extra):
    row = dict(counts or COUNTS)
    row.update({
        "song_title": title,
        "song_difficulty": difficulty,
        "name": SECRET_PLAYER_NAME,
        "name_image_base64": "secret-name-image",
    })
    data = {"results": [row]}
    data.update(extra)
    return data


def hash_with_bits(*positions):
    value = 0
    for position in positions:
        value |= 1 << position
    return f"{value:0128x}"


def grouping_record(name, sha, perceptual_hash, aspect_ratio=16 / 9,
                    title="Song A", quality="B"):
    return {
        "image_id": f"sha256:{sha}",
        "relative_path": f"images/{name}",
        "sha256": sha,
        "perceptual_hash": perceptual_hash,
        "group_id": None,
        "group_size": 1,
        "group_unique_sha_count": 1,
        "group_kind": "singleton",
        "duplicate_kind": "singleton",
        "group_label_conflict": False,
        "group_label_signature_count": 0,
        "aspect_ratio": aspect_ratio,
        "aspect_bucket": "wide_16_9",
        "era_bucket": "2026",
        "screen_type": "single",
        "source_kind": "live",
        "player_count_truth": 1,
        "label_status": "labeled" if title else "unlabeled",
        "label_quality": quality if title else None,
        "exclusion_reason": None,
        "evaluation_representative": False,
        "primary_evaluation": False,
        "dataset_version": tuning_dataset.DATASET_VERSION,
        "split": None,
        "_label": label(title=title) if title else None,
        "_label_conflict": False,
    }


def make_result_like(path, seed=0, counts=(1000, 20, 3, 1, 2),
                     title_width=300, jacket=(80, 120, 200)):
    image = Image.new("RGB", (1280, 720), (235, 240, 248))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 1280, 90), fill=(90, 120, 190))
    draw.rectangle((60, 120, 260, 320), fill=jacket)
    draw.rectangle((300, 140, 300 + title_width, 185), fill=(40, 40, 60))
    draw.rectangle((300, 210, 520, 245), fill=(180, 80, 120))
    for index, count in enumerate(counts):
        y = 390 + index * 55
        draw.rectangle((180, y, 420, y + 34), fill=(120, 140, 180))
        x = 700
        for char in f"{count:04d}":
            width = 12 + int(char) * 3
            draw.rectangle((x, y, x + width, y + 34), fill=(30, 30, 30))
            x += 55
    rng = random.Random(seed)
    for _ in range(25):
        x = rng.randrange(0, 1250)
        y = rng.randrange(100, 700)
        draw.ellipse((x, y, x + 18, y + 18), fill=(200, 210, 230))
    image.save(path)
    return image


class TuningDatasetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="tuning-dataset-"))
        self.data_dir = self.root / "labeling"
        self.images = self.data_dir / "images"
        self.discarded = self.data_dir / "discarded"
        self.extra = self.root / "backfill-2" / "images"
        self.images.mkdir(parents=True)
        self.discarded.mkdir(parents=True)
        self.extra.mkdir(parents=True)

        base_name = (
            f"2022-07-01-00-00-00-000Z-{SECRET_MESSAGE_ID}-"
            f"{SECRET_CHANNEL_ID}.png")
        self.base = make_image(self.images / base_name)
        base_label = label()
        write_json(Path(str(self.base) + ".json"), base_label)
        write_json(Path(str(self.base) + ".ocr.json"), prediction(
            title=None, difficulty=None,
            counts=dict(COUNTS, great=9),
            backfill={
                "channelId": SECRET_CHANNEL_ID,
                "messageId": SECRET_MESSAGE_ID,
                "authorId": SECRET_USER_ID,
                "postedAt": "2022-07-01T00:00:00Z",
            },
            discord={
                "channel_id": SECRET_CHANNEL_ID,
                "message_id": SECRET_MESSAGE_ID,
                "author_id": SECRET_USER_ID,
                "format": "single-card",
            },
        ))

        duplicate = self.images / "duplicate.png"
        duplicate.write_bytes(self.base.read_bytes())
        write_json(Path(str(duplicate) + ".json"), label())
        write_json(Path(str(duplicate) + ".ocr.json"), prediction())

        near = make_image(
            self.images / "near.png", pattern="horizontal", tweak=True)
        write_json(Path(str(near) + ".json"), label())
        write_json(Path(str(near) + ".ocr.json"), prediction())

        wrong = make_image(
            self.images / "wrong.png", width=36, height=64,
            pattern="seed2")
        write_json(Path(str(wrong) + ".json"), label(
            title="Song B", verified=True))
        write_json(Path(str(wrong) + ".ocr.json"), prediction(
            title="Wrong Song", difficulty="EXPERT",
            discord={
                "format": "single-card",
                "posted_at": "2023-01-01T00:00:00Z",
            }))

        confirmed = make_image(
            self.images / "confirmed.png", pattern="seed3")
        write_json(Path(str(confirmed) + ".json"), label(
            source="ocr-confirmed"))
        write_json(Path(str(confirmed) + ".ocr.json"), prediction())

        reported = make_image(
            self.images / "reported.png", pattern="seed4")
        write_json(Path(str(reported) + ".json"), label())
        write_json(Path(str(reported) + ".ocr.json"), prediction())
        write_json(self.data_dir / "not-result.json", {
            "reported.png": {
                "reported_by": {
                    "id": SECRET_USER_ID,
                    "username": SECRET_USERNAME,
                },
                "reported_at": "2026-01-01T00:00:00+09:00",
            },
        })

        make_image(self.images / "unlabeled.png", pattern="seed5")

        discarded = make_image(
            self.discarded / "discarded.png", pattern="seed6")
        write_json(Path(str(discarded) + ".json"), label())
        write_json(Path(str(discarded) + ".ocr.json"), prediction())

        extra = make_image(self.extra / "extra.png", pattern="seed7")
        write_json(Path(str(extra) + ".json"), label(title="Missing Song"))
        write_json(Path(str(extra) + ".ocr.json"), prediction(
            title="Missing Song",
            backfill={"postedAt": "2025-12-01T00:00:00Z"}))

        self.total_notes_map = {
            "Song A": {"MASTER": 104},
            "Song B": {"MASTER": 104, "EXPERT": 90},
        }
        self.master_titles = {"Song A", "Song B"}

    def build(self):
        return tuning_dataset.build_outputs(
            self.data_dir,
            extra_image_dirs=[("backfill-2", self.extra)],
            total_notes_map=self.total_notes_map,
            master_titles=self.master_titles,
            recent_days=180,
            reference_date="2026-01-01T00:00:00Z",
        )

    def test_manifest_groups_quality_and_privacy(self):
        manifest, report = self.build()
        records = manifest["records"]
        self.assertEqual(manifest["record_count"], 9)
        self.assertEqual(report["inventory"]["primary_evaluation_images"], 3)
        self.assertEqual(
            report["inventory"]["human_confirmed_representatives"], 4)
        self.assertEqual(manifest["dataset_version"],
                         "phase0-2026-12-23.2")
        self.assertEqual(manifest["near_duplicate_threshold"], 6)
        inventory = report["inventory"]
        self.assertEqual(inventory["unique_sha"], 8)
        self.assertEqual(inventory["groups"], 7)
        self.assertEqual(inventory["max_group_size"], 3)
        self.assertEqual(inventory["exact_duplicate_groups"], 1)
        self.assertEqual(inventory["exact_duplicate_images"], 3)
        self.assertEqual(inventory["near_duplicate_groups"], 1)
        self.assertEqual(inventory["near_duplicate_images"], 3)
        self.assertEqual(inventory["mixed_duplicate_groups"], 1)
        self.assertEqual(
            inventory["group_size_distribution_groups"],
            {"1": 6, "3-5": 1})
        quality_diag = inventory["label_quality_diagnostics"]
        self.assertEqual(quality_diag["B"]["records"], 4)
        self.assertEqual(quality_diag["B"]["unique_sha"], 3)
        self.assertEqual(quality_diag["B"]["groups"], 2)
        self.assertEqual(quality_diag["B"]["representative_dropped"], 2)
        self.assertEqual(quality_diag["C"]["records"], 1)
        self.assertEqual(quality_diag["C"]["unique_sha"], 1)
        self.assertEqual(quality_diag["C"]["groups"], 1)
        self.assertEqual(quality_diag["A_B"]["representatives"], 3)
        self.assertEqual(quality_diag["A_B"]["representative_dropped"], 2)
        self.assertEqual(quality_diag["A_B_C"]["representatives"], 4)
        self.assertEqual(quality_diag["A_B_C"]["representative_dropped"], 2)
        self.assertEqual(
            report["inventory"]["prediction_confirmed_representatives"], 1)
        self.assertTrue(all(c["ok"] for c in report["reconciliation"]))

        by_path = {r["relative_path"]: r for r in records}
        base = next(r for r in records if r["posted_at"] ==
                    "2022-07-01T00:00:00Z")
        duplicate = by_path["images/duplicate.png"]
        near = by_path["images/near.png"]
        self.assertEqual(base["group_id"], duplicate["group_id"])
        self.assertEqual(base["group_id"], near["group_id"])
        self.assertEqual(base["split"], duplicate["split"])
        self.assertEqual(base["split"], near["split"])
        self.assertEqual(base["group_size"], 3)
        self.assertEqual((base["width"], base["height"]), (64, 36))
        self.assertAlmostEqual(base["aspect_ratio"], 64 / 36, places=6)
        self.assertEqual(base["format"], "png")
        self.assertGreater(base["bytes"], 0)
        self.assertEqual(base["source_kind"], "backfill")
        self.assertEqual(base["screen_type"], "single")
        self.assertEqual(base["player_count_truth"], 1)
        self.assertTrue(base["master_title_present"])

        qualities = {
            r["relative_path"]: r["label_quality"] for r in records}
        self.assertEqual(qualities["images/wrong.png"], "A")
        self.assertEqual(qualities["images/confirmed.png"], "C")
        self.assertEqual(qualities["images/reported.png"], "X")
        self.assertEqual(qualities["discarded/discarded.png"], "X")
        self.assertIsNone(qualities["images/unlabeled.png"])
        self.assertEqual(qualities["backfill-2/extra.png"], "B")

        output = json.dumps(
            {"manifest": manifest, "report": report},
            ensure_ascii=False)
        output += tuning_dataset.render_markdown(report)
        for secret in (
                SECRET_USER_ID, SECRET_MESSAGE_ID, SECRET_CHANNEL_ID,
                SECRET_USERNAME, SECRET_PLAYER_NAME,
                "secret-name-image"):
            self.assertNotIn(secret, output)

    def test_failure_tags_and_slices(self):
        _manifest, report = self.build()
        tags = report["failure_tags"]
        self.assertEqual(tags["title_null"], 1)
        self.assertEqual(tags["title_wrong"], 1)
        self.assertEqual(tags["difficulty_null"], 1)
        self.assertEqual(tags["difficulty_wrong"], 1)
        self.assertEqual(tags["counts_mismatch"], 1)
        self.assertEqual(tags["master_title_absent"], 1)
        self.assertEqual(
            report["headline"]["primary_ab"]["overall_archive"]
            ["images"], 3)
        self.assertEqual(
            report["headline"]["primary_ab"]["recent"]["images"], 1)
        self.assertEqual(
            report["headline"]["primary_ab"]["older_or_unknown"]
            ["images"], 2)
        self.assertEqual(
            report["headline"]["human_confirmed_abc"]
            ["overall_archive"]["images"], 4)
        for summaries in report["slices"].values():
            self.assertEqual(
                sum(s["images"] for s in summaries.values()), 3)
        self.assertEqual(report["report_format_version"], 2)
        self.assertEqual(
            report["slices"], report["slices_by_cohort"]["A_B"])
        for summaries in report["slices_by_cohort"]["A_B_C"].values():
            self.assertEqual(
                sum(s["images"] for s in summaries.values()), 4)
        self.assertEqual(
            report["slices_by_cohort"]["A_B_C"]["era"]["unknown"]
            ["images"], 1)
        self.assertEqual(
            report["slices_by_cohort"]["A_B"]["era"].get(
                "unknown", {"images": 0})["images"], 0)
        cross = report["cross_tabs_by_cohort"]
        self.assertEqual(
            cross["A_B"]["title_by_difficulty"]["cells"]
            ["null"]["null"], 1)
        self.assertEqual(
            cross["A_B_C"]["title_by_counts"]["cells"]
            ["match"]["match"], 2)
        self.assertEqual(
            cross["A_B_C"]["era_by_aspect"]["cells"]
            ["2023"]["portrait"]["images"], 1)
        self.assertEqual(
            cross["A_B_C"]["quality_by_recent_period"]["cells"]
            ["B"]["recent"]["share_of_column_total"], 1.0)
        self.assertEqual(
            report["failure_tags_by_cohort"]["A_B_C"]["title_null"], 1)
        self.assertEqual(
            report["failure_tags_by_dimension"]["A_B_C"]["era"]
            ["2022"]["difficulty_null"], 1)
        markdown = tuning_dataset.render_markdown(report)
        self.assertIn("## 時期別（A/B・A/B/C比較）", markdown)
        self.assertIn("### 曲名状態 × 難易度状態（A/B/C）", markdown)
        self.assertIn("### ラベル品質 × 直近区分（A/B/C）", markdown)
        self.assertIn("## 失敗分類（A/B・A/B/C、複数タグ可）", markdown)
        self.assertEqual(report["label_quality"]["A"]["images"], 1)
        self.assertEqual(report["label_quality"]["B"]["images"], 2)
        self.assertEqual(report["label_quality"]["C"]["images"], 1)
        self.assertEqual(report["label_quality"]["A_B"]["images"], 3)
        self.assertEqual(report["label_quality"]["A_B_C"]["images"], 4)

    def test_abc_slices_and_cross_tabs_edge_cases(self):
        root = Path(tempfile.mkdtemp(prefix="tuning-cross-tabs-"))
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        def add_case(name, width, height, pattern, label_data,
                     prediction_data=None):
            path = make_image(
                images / name, width=width, height=height,
                pattern=pattern)
            write_json(Path(str(path) + ".json"), label_data)
            if prediction_data is not None:
                write_json(
                    Path(str(path) + ".ocr.json"), prediction_data)

        add_case(
            "match.png", 64, 36, "seed11", label(),
            prediction(backfill={"postedAt": "2026-12-01T00:00:00Z"}))

        multi_label = label(players=[
            dict(COUNTS, difficulty="MASTER"),
            dict(COUNTS, perfect=90, difficulty="EXPERT"),
        ])
        add_case(
            "multi.png", 36, 64, "seed12", multi_label,
            prediction(
                title=None, difficulty=None,
                counts=dict(COUNTS, great=9),
                backfill={"postedAt": "2023-05-01T00:00:00Z"},
                discord={"format": "team-card"}))

        add_case(
            "no-prediction.png", 96, 36, "seed13",
            label(source="ocr-confirmed"))

        add_case(
            "no-result.png", 48, 36, "seed14",
            label(source="ocr-confirmed"),
            {"results": [],
             "backfill": {"postedAt": "2024-05-01T00:00:00Z"}})

        add_case(
            "unknown-difficulty.png", 64, 36, "seed15",
            label(players=[dict(COUNTS, difficulty=None)]),
            prediction(
                title="Wrong Song", difficulty="EXPERT",
                backfill={"postedAt": "2026-01-01T00:00:00Z"}))

        error_prediction = prediction(
            backfill={"postedAt": "2025-12-01T00:00:00Z"},
            discord={"format": "team-card"})
        error_prediction["results"].append({"error": "boom"})
        add_case(
            "error-row.png", 96, 36, "seed16",
            label(source="ocr-confirmed", players=[
                dict(COUNTS, difficulty="MASTER"),
                dict(COUNTS, perfect=90, difficulty="EXPERT"),
            ]),
            error_prediction)

        manifest, report = tuning_dataset.build_outputs(
            data_dir,
            total_notes_map=self.total_notes_map,
            master_titles=self.master_titles,
            recent_days=180,
            reference_date="2026-12-23T00:00:00Z",
            near_duplicate_threshold=-1,
        )
        self.assertEqual(manifest["record_count"], 6)
        self.assertEqual(report["inventory"]["primary_evaluation_images"], 3)
        self.assertEqual(
            report["inventory"]["human_confirmed_representatives"], 6)
        self.assertTrue(all(c["ok"] for c in report["reconciliation"]))

        slices = report["slices_by_cohort"]["A_B_C"]
        self.assertEqual(slices["screen_type"]["multi"]["images"], 2)
        self.assertEqual(slices["screen_type"]["single"]["images"], 4)
        self.assertEqual(slices["aspect"]["portrait"]["images"], 1)
        self.assertEqual(slices["aspect"]["ultrawide"]["images"], 2)
        self.assertEqual(slices["era"]["2026"]["images"], 2)
        for summaries in slices.values():
            self.assertEqual(
                sum(s["images"] for s in summaries.values()), 6)

        cross = report["cross_tabs_by_cohort"]
        ab_title_diff = cross["A_B"]["title_by_difficulty"]
        self.assertEqual(ab_title_diff["total"], 3)
        self.assertEqual(ab_title_diff["cells"]["match"]["match"], 1)
        self.assertEqual(ab_title_diff["cells"]["null"]["null"], 1)
        self.assertEqual(
            ab_title_diff["cells"]["wrong"]["unknown_truth"], 1)
        ab_title_counts = cross["A_B"]["title_by_counts"]
        self.assertEqual(
            ab_title_counts["cells"]["null"]
            ["player_count_mismatch"], 1)
        self.assertEqual(ab_title_counts["column_totals"]["match"], 2)

        abc_title_diff = cross["A_B_C"]["title_by_difficulty"]
        self.assertEqual(abc_title_diff["total"], 6)
        self.assertEqual(abc_title_diff["evaluated"], 5)
        self.assertEqual(abc_title_diff["without_prediction"], 1)
        self.assertEqual(
            abc_title_diff["cells"]["no_prediction"]
            ["no_prediction"], 1)
        self.assertEqual(abc_title_diff["column_totals"]["null"], 3)
        abc_title_counts = cross["A_B_C"]["title_by_counts"]
        self.assertEqual(
            abc_title_counts["cells"]["null"]["no_result"], 1)
        self.assertEqual(
            abc_title_counts["cells"]["match"]["error_row"], 1)
        self.assertEqual(
            abc_title_counts["cells"]["no_prediction"]
            ["no_prediction"], 1)

        era_aspect = cross["A_B_C"]["era_by_aspect"]
        portrait_2023 = era_aspect["cells"]["2023"]["portrait"]
        self.assertEqual(portrait_2023["images"], 1)
        self.assertEqual(portrait_2023["title"]["null"], 1)
        self.assertEqual(portrait_2023["difficulty"]["null"], 2)
        self.assertEqual(
            cross["A_B_C"]["era_by_screen_type"]["cells"]
            ["2025"]["multi"]["images"], 1)
        self.assertEqual(
            cross["A_B_C"]["aspect_by_screen_type"]["cells"]
            ["ultrawide"]["multi"]["images"], 1)
        self.assertEqual(
            cross["A_B_C"]["aspect_by_screen_type"]["cells"]
            ["ultrawide"]["single"]["images"], 1)

        quality_era = cross["A_B_C"]["quality_by_era"]
        self.assertEqual(quality_era["cells"]["B"]["2026"]["images"], 2)
        self.assertEqual(quality_era["cells"]["C"]["2024"]["images"], 1)
        quality_recent = cross["A_B_C"]["quality_by_recent_period"]
        self.assertEqual(
            quality_recent["cells"]["B"]["recent"]["images"], 1)
        self.assertEqual(
            quality_recent["cells"]["B"]["recent"]
            ["share_of_column_total"], 1.0)
        self.assertEqual(
            quality_recent["cells"]["C"]["older_or_unknown"]
            ["share_of_column_total"], 0.6)

        tags = report["failure_tags_by_cohort"]["A_B_C"]
        self.assertEqual(tags["no_prediction"], 1)
        self.assertEqual(tags["no_result"], 1)
        self.assertEqual(tags["prediction_error_row"], 1)
        self.assertEqual(tags["player_count_mismatch"], 2)
        self.assertEqual(tags["title_null"], 2)
        self.assertEqual(tags["difficulty_null"], 3)
        by_dimension = report["failure_tags_by_dimension"]["A_B_C"]
        self.assertEqual(by_dimension["era"]["2023"]["title_null"], 1)
        self.assertEqual(
            by_dimension["screen_type"]["multi"]
            ["player_count_mismatch"], 1)
        self.assertEqual(
            by_dimension["aspect"]["portrait"]["difficulty_null"], 1)

        output = json.dumps(
            {"manifest": manifest, "report": report},
            ensure_ascii=False)
        output += tuning_dataset.render_markdown(report)
        for secret in (
                SECRET_USER_ID, SECRET_USERNAME, SECRET_PLAYER_NAME,
                "secret-name-image"):
            self.assertNotIn(secret, output)

    def test_chain_does_not_merge_all(self):
        # A-B距離6、B-C距離6、A-C距離12。推移的結合では3件が
        # 1グループになるが、完全連結チェックで止める。
        records = [
            grouping_record("a.png", "a" * 64, hash_with_bits()),
            grouping_record(
                "b.png", "b" * 64, hash_with_bits(0, 1, 2, 3, 4, 5)),
            grouping_record(
                "c.png", "c" * 64,
                hash_with_bits(0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)),
        ]
        tuning_dataset.assign_groups(records, near_duplicate_threshold=6)
        tuning_dataset.assign_splits(records)
        self.assertEqual(len({r["group_id"] for r in records}), 2)
        self.assertEqual(max(r["group_size"] for r in records), 2)
        splits_by_group = {}
        for record in records:
            splits_by_group.setdefault(
                record["group_id"], set()).add(record["split"])
        self.assertTrue(all(
            len(splits) == 1 for splits in splits_by_group.values()))

    def test_threshold_minus_one_exact_only(self):
        records = [
            grouping_record("a.png", "a" * 64, hash_with_bits()),
            grouping_record("a-copy.png", "a" * 64, hash_with_bits()),
            grouping_record(
                "near.png", "b" * 64, hash_with_bits(0)),
        ]
        tuning_dataset.assign_groups(records, near_duplicate_threshold=-1)
        self.assertEqual(records[0]["group_id"], records[1]["group_id"])
        self.assertNotEqual(records[0]["group_id"], records[2]["group_id"])
        self.assertEqual(records[0]["group_kind"], "exact_duplicate")
        self.assertEqual(records[2]["group_kind"], "singleton")

        _manifest, report = tuning_dataset.build_outputs(
            self.data_dir,
            extra_image_dirs=[("backfill-2", self.extra)],
            total_notes_map=self.total_notes_map,
            master_titles=self.master_titles,
            reference_date="2026-01-01T00:00:00Z",
            near_duplicate_threshold=-1,
        )
        self.assertEqual(report["parameters"]["grouping_method"],
                         "exact_sha_only")
        self.assertEqual(report["inventory"]["near_duplicate_groups"], 0)
        self.assertEqual(
            report["inventory"]["primary_evaluation_images"], 4)

    def test_label_signature_and_aspect_safeguards(self):
        different_label = [
            grouping_record("a.png", "a" * 64, hash_with_bits()),
            grouping_record(
                "b.png", "b" * 64, hash_with_bits(0), title="Song B"),
        ]
        tuning_dataset.assign_groups(
            different_label, near_duplicate_threshold=6)
        self.assertNotEqual(
            different_label[0]["group_id"],
            different_label[1]["group_id"])

        same_label = [
            grouping_record("a.png", "a" * 64, hash_with_bits()),
            grouping_record("b.png", "b" * 64, hash_with_bits(0)),
        ]
        tuning_dataset.assign_groups(same_label, near_duplicate_threshold=6)
        self.assertEqual(same_label[0]["group_id"],
                         same_label[1]["group_id"])

        different_aspect = [
            grouping_record("a.png", "a" * 64, hash_with_bits()),
            grouping_record(
                "b.png", "b" * 64, hash_with_bits(),
                aspect_ratio=4 / 3),
        ]
        tuning_dataset.assign_groups(
            different_aspect, near_duplicate_threshold=6)
        self.assertNotEqual(
            different_aspect[0]["group_id"],
            different_aspect[1]["group_id"])

    def test_recompressed_same_and_distinct_result_layout(self):
        root = Path(tempfile.mkdtemp(prefix="tuning-result-like-"))
        data_dir = root / "labeling"
        images = data_dir / "images"
        images.mkdir(parents=True)

        base_path = images / "base.png"
        base = make_result_like(base_path)
        write_json(Path(str(base_path) + ".json"), label())
        write_json(Path(str(base_path) + ".ocr.json"), prediction())

        recompressed_path = images / "recompressed.jpg"
        recompressed = base.resize((854, 480)).filter(
            ImageFilter.GaussianBlur(0.6))
        rng = random.Random(1)
        pixels = recompressed.load()
        for _ in range(5000):
            x = rng.randrange(recompressed.width)
            y = rng.randrange(recompressed.height)
            red, green, blue = pixels[x, y]
            delta = rng.randint(-10, 10)
            pixels[x, y] = tuple(
                max(0, min(255, value + delta))
                for value in (red, green, blue))
        recompressed.save(recompressed_path, quality=70)
        write_json(Path(str(recompressed_path) + ".json"), label())
        write_json(
            Path(str(recompressed_path) + ".ocr.json"), prediction())

        distinct_path = images / "distinct.png"
        make_result_like(
            distinct_path, seed=3, counts=(700, 200, 80, 20, 30),
            title_width=560, jacket=(40, 180, 90))
        write_json(
            Path(str(distinct_path) + ".json"), label(title="Song B"))
        write_json(
            Path(str(distinct_path) + ".ocr.json"),
            prediction(title="Song B"))

        manifest, report = tuning_dataset.build_outputs(
            data_dir, total_notes_map=self.total_notes_map,
            master_titles=self.master_titles,
            reference_date="2026-01-01T00:00:00Z")
        by_path = {
            r["relative_path"]: r for r in manifest["records"]}
        self.assertEqual(
            by_path["images/base.png"]["group_id"],
            by_path["images/recompressed.jpg"]["group_id"])
        self.assertNotEqual(
            by_path["images/base.png"]["group_id"],
            by_path["images/distinct.png"]["group_id"])
        self.assertEqual(report["inventory"]["groups"], 2)
        self.assertEqual(
            report["inventory"]["primary_evaluation_images"], 2)
        self.assertTrue(all(
            check["ok"] for check in report["reconciliation"]))

    def test_deterministic_outputs_and_cli(self):
        manifest1, report1 = self.build()
        manifest2, report2 = self.build()
        self.assertEqual(manifest1, manifest2)
        self.assertEqual(report1, report2)
        self.assertEqual(
            tuning_dataset.render_markdown(report1),
            tuning_dataset.render_markdown(report2))

        assets = self.root / "assets"
        assets.mkdir()
        write_json(assets / "musics.json", [
            {"id": 1, "title": "Song A"},
            {"id": 2, "title": "Song B"},
        ])
        write_json(assets / "musicDifficulties.json", [
            {"musicId": 1, "musicDifficulty": "master",
             "totalNoteCount": 104},
            {"musicId": 2, "musicDifficulty": "master",
             "totalNoteCount": 104},
            {"musicId": 2, "musicDifficulty": "expert",
             "totalNoteCount": 90},
        ])
        output = self.root / "output"
        argv = [
            "--data-dir", str(self.data_dir),
            "--output-dir", str(output),
            "--assets-dir", str(assets),
            "--extra-images-dir", f"backfill-2={self.extra}",
            "--reference-date", "2026-01-01T00:00:00Z",
        ]
        self.assertEqual(tuning_report.main(argv), 0)
        first = {
            name: (output / name).read_bytes()
            for name in (
                "manifest.json", "baseline-report.json",
                "baseline-report.md")
        }
        self.assertEqual(tuning_report.main(argv), 0)
        for name, data in first.items():
            self.assertEqual((output / name).read_bytes(), data)
            text = data.decode("utf-8")
            self.assertNotIn(SECRET_USER_ID, text)
            self.assertNotIn(SECRET_PLAYER_NAME, text)

        exact_only_output = self.root / "output-exact-only"
        self.assertEqual(tuning_report.main([
            "--data-dir", str(self.data_dir),
            "--output-dir", str(exact_only_output),
            "--assets-dir", str(assets),
            "--extra-images-dir", f"backfill-2={self.extra}",
            "--reference-date", "2026-01-01T00:00:00Z",
            "--near-duplicate-threshold", "-1",
        ]), 0)
        exact_report = json.loads(
            (exact_only_output / "baseline-report.json").read_text(
                encoding="utf-8"))
        self.assertEqual(exact_report["inventory"]["near_duplicate_groups"], 0)
        self.assertEqual(
            exact_report["inventory"]["primary_evaluation_images"], 4)
        markdown = (exact_only_output / "baseline-report.md").read_text(
            encoding="utf-8")
        self.assertIn("最大グループ", markdown)
        self.assertIn("A/B/C（人間確認済み全体）", markdown)


class ScreenTaxonomyTest(unittest.TestCase):
    def test_medley_is_posting_format_not_screen_type(self):
        metadata = [{"discord": {"format": "medley-card"}}]
        self.assertEqual(
            tuning_dataset._screen_type(metadata, label(), prediction()),
            "single")
        # 投稿形式そのものは posting_format として残る。
        self.assertEqual(
            tuning_dataset._posting_format(metadata), "medley-card")
        team = [{"discord": {"format": "team-embed"}}]
        self.assertEqual(
            tuning_dataset._screen_type(team, label(), prediction()),
            "multi")

    def test_versus_signal_beats_single_posting_format(self):
        metadata = [{
            "discord": {"format": "single-card"},
            "trace": {"performance": {"layout": "versus"}},
        }]
        self.assertEqual(
            tuning_dataset._screen_type(metadata, label(), prediction()),
            "versus")

    def test_taxonomy_change_does_not_move_existing_splits(self):
        def records(screen_type, posting_format):
            return [{
                "group_id": "group:taxonomy",
                "era_bucket": "2024",
                "aspect_bucket": "wide_16_9",
                "screen_type": screen_type,
                "posting_format": posting_format,
                "source_kind": "live",
                "dataset_version": tuning_dataset.DATASET_VERSION,
                "split": None,
            }]

        legacy_medley = tuning_dataset.assign_splits(
            records("medley", None))[0]["split"]
        new_medley = tuning_dataset.assign_splits(
            records("single", "medley-card"))[0]["split"]
        self.assertEqual(legacy_medley, new_medley)
        legacy_single = tuning_dataset.assign_splits(
            records("single", "single-card"))[0]["split"]
        new_versus = tuning_dataset.assign_splits(
            records("versus", "single-card"))[0]["split"]
        self.assertEqual(legacy_single, new_versus)


if __name__ == "__main__":
    unittest.main()
