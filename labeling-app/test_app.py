"""app.py（labeling UI/API）の単体テスト。

難易度はプレイヤーごと、レベル保存廃止の新形式を確認する。
flask が必要: python3 -m unittest test_app -v
"""
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

# app import 前にデータ・マスターの場所を一時ディレクトリへ向ける
_ROOT = Path(tempfile.mkdtemp(prefix="labeling-app-test-"))
_DATA = _ROOT / "labeling"
_IMAGES = _DATA / "images"
_ASSETS = _ROOT / "assets"
_IMAGES.mkdir(parents=True)
_ASSETS.mkdir(parents=True)
(_ASSETS / "musics.json").write_text(json.dumps([
    {"id": 1, "title": "Calc."},
], ensure_ascii=False), encoding="utf-8")
(_ASSETS / "musicDifficulties.json").write_text(json.dumps([
    {"musicId": 1, "musicDifficulty": "expert",
     "playLevel": 29, "totalNoteCount": 1126},
    {"musicId": 1, "musicDifficulty": "master",
     "playLevel": 32, "totalNoteCount": 1295},
], ensure_ascii=False), encoding="utf-8")
os.environ["LABELING_DATA_DIR"] = str(_DATA)
os.environ["MUSICS_JSON"] = str(_ASSETS / "musics.json")
os.environ["MUSIC_DIFFICULTIES_JSON"] = str(
    _ASSETS / "musicDifficulties.json")
os.environ.pop("DISCORD_TOKEN", None)

import app as labeling_app  # noqa: E402

COUNTS = {"perfect": 100, "great": 2, "good": 1, "bad": 0, "miss": 1}


def counts(total):
    if total == 0:
        return {"perfect": 0, "great": 0, "good": 0, "bad": 0, "miss": 0}
    return {"perfect": total - 15, "great": 10, "good": 2, "bad": 1,
            "miss": 2}


class LabelingAppTest(unittest.TestCase):
    def setUp(self):
        self.client = labeling_app.app.test_client()
        for path in _IMAGES.iterdir():
            path.unlink()

    def write_image(self, name, label=None, prediction=None):
        (_IMAGES / name).write_bytes(b"\x89PNG-fake")
        if label is not None:
            (_IMAGES / (name + ".json")).write_text(
                json.dumps(label, ensure_ascii=False), encoding="utf-8")
        if prediction is not None:
            (_IMAGES / (name + ".ocr.json")).write_text(
                json.dumps(prediction, ensure_ascii=False),
                encoding="utf-8")

    def test_index_has_per_player_difficulty_no_level(self):
        html = self.client.get("/").get_data(as_text=True)
        # 難易度セレクトは各プレイヤー行（JS で生成）、不明選択可
        self.assertIn('data-k="difficulty"', html)
        self.assertIn("不明", html)
        # レベル入力欄・fillLevel・トップ難易度セレクトは無い
        self.assertNotIn('id="level"', html)
        self.assertNotIn("fillLevel", html)
        self.assertNotIn('id="difficulty"', html)
        # プレイヤー上限 5
        self.assertIn("tbody.rows.length >= 5", html)
        self.assertIn("results.slice(0, 5)", html)

    def test_titles_only(self):
        data = self.client.get("/api/titles").get_json()
        self.assertEqual(data, {"titles": ["Calc."]})

    def test_post_label_new_format(self):
        self.write_image("a.png")
        players = [
            dict(COUNTS, difficulty="MASTER"),
            dict(COUNTS, difficulty="expert"),   # 小文字も正規化
            dict(COUNTS, difficulty=None),       # 不明
            dict(COUNTS, difficulty=""),         # 空も不明
            dict(COUNTS, difficulty="APPEND"),
        ]
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.",
            "difficulty": "MASTER",   # トップ難易度は受け取っても書かない
            "level": "32",            # レベルも書かない
            "players": players,
            "source": "manual",
        })
        self.assertEqual(resp.status_code, 200)
        label = resp.get_json()["label"]
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        self.assertEqual(
            [p["difficulty"] for p in label["players"]],
            ["MASTER", "EXPERT", None, None, "APPEND"])
        saved = json.loads(
            (_IMAGES / "a.png.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, label)
        # GET でも同じ新形式
        got = self.client.get("/api/labels/a.png").get_json()
        self.assertEqual(got["label"], label)

    def test_post_label_validation(self):
        self.write_image("a.png")
        six = [dict(COUNTS, difficulty="MASTER")] * 6
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.", "players": six})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="ULTRA")]})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.", "players": []})
        self.assertEqual(resp.status_code, 400)

    def test_get_old_label_normalized(self):
        # Calc. 旧形式複数人: MASTER 1295 / EXPERT 1126 / 切断 0
        self.write_image("calc.png", label={
            "song_title": "Calc.", "difficulty": "MASTER", "level": "32",
            "players": [counts(1295), counts(1126), counts(0)],
            "source": "manual",
        })
        label = self.client.get("/api/labels/calc.png").get_json()["label"]
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        self.assertEqual(
            [p["difficulty"] for p in label["players"]],
            ["MASTER", "EXPERT", None])

    def test_get_old_single_label_normalized(self):
        self.write_image("s.png", label={
            "song_title": "Calc.", "difficulty": "EXPERT", "level": "29",
            "players": [counts(1126)], "source": "manual",
        })
        label = self.client.get("/api/labels/s.png").get_json()["label"]
        self.assertEqual(label["players"][0]["difficulty"], "EXPERT")
        self.assertNotIn("level", label)

    def test_get_prediction_normalized(self):
        self.write_image("calc.png", prediction={
            "results": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
                dict(counts(1126), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
                dict(counts(0), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
            ],
        })
        data = self.client.get("/api/predictions/calc.png").get_json()
        results = data["prediction"]["results"]
        self.assertEqual(
            [r["song_difficulty"] for r in results],
            ["MASTER", "EXPERT", None])
        for row in results:
            self.assertNotIn("song_level", row)

    def test_sync_card_state_endpoint(self):
        # dashboard の card-state のみエントリ用同期エンドポイント
        with mock.patch.object(
                labeling_app, "sync_card_state_edit",
                return_value="ok") as mocked:
            resp = self.client.post("/api/sync-card-state/12345", json={
                "song_title": "Calc.",
                "players": [dict(COUNTS, difficulty="MASTER")],
                "image_name": "b.png",
                "medley_index": 1,
            })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(),
                         {"ok": True, "discord_edit": "ok"})
        mocked.assert_called_once_with(
            "12345", "Calc.",
            [dict(COUNTS, difficulty="MASTER")],
            image_name="b.png", medley_index=1)
        # 不正な難易度・message_id は 400 で理由が見える
        resp = self.client.post("/api/sync-card-state/12345", json={
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="ULTRA")]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("difficulty", resp.get_json()["discord_edit"])
        resp = self.client.post("/api/sync-card-state/abc", json={
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")]})
        self.assertEqual(resp.status_code, 400)

    def test_evaluate_endpoint_coverage(self):
        self.write_image(
            "calc.png",
            label={
                "song_title": "Calc.",
                "players": [
                    dict(counts(1295), difficulty="MASTER"),
                    dict(counts(1126), difficulty="EXPERT"),
                    dict(counts(0), difficulty=None),
                ],
                "source": "manual",
            },
            prediction={"results": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER"),
                dict(counts(1126), song_title="Calc.",
                     song_difficulty=None),
                dict(counts(0), song_title="Calc.",
                     song_difficulty=None),
            ]},
        )
        m = self.client.get("/api/evaluate").get_json()
        d = m["difficulty"]
        self.assertEqual((d["match"], d["total"]), (1, 2))
        self.assertEqual(d["null_predictions"], 1)
        self.assertEqual(d["unknown_truth"], 1)
        self.assertEqual(d["coverage"]["total"], 3)


if __name__ == "__main__":
    unittest.main()
