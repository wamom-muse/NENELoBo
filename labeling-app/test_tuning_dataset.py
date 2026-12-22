"""tuning_dataset.py / tuning_report.py（Phase 0）の単体テスト。

実行: python3 -m unittest test_tuning_dataset -v
"""
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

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
            report["headline"]["overall_archive"]["images"], 3)
        self.assertEqual(report["headline"]["recent"]["images"], 1)
        self.assertEqual(
            report["headline"]["older_or_unknown"]["images"], 2)
        for summaries in report["slices"].values():
            self.assertEqual(
                sum(s["images"] for s in summaries.values()), 3)
        self.assertEqual(report["label_quality"]["A"]["images"], 1)
        self.assertEqual(report["label_quality"]["B"]["images"], 2)
        self.assertEqual(report["label_quality"]["C"]["images"], 1)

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


if __name__ == "__main__":
    unittest.main()
