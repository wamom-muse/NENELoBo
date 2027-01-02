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
        labeling_app._invalidate_list_cache()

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
        self.assertEqual(data, {"titles": [{"title": "Calc.", "reading": "", "notes": {"EXPERT": 1126, "MASTER": 1295}}]})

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
            "chart_type": "custom",
            "source": "manual",
        })
        self.assertEqual(resp.status_code, 200)
        label = resp.get_json()["label"]
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        self.assertEqual(label["chart_type"], "custom")
        self.assertEqual(label["chart_type_source"], "manual")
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
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.", "chart_type": "bogus",
            "players": [dict(COUNTS, difficulty="MASTER")]})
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
        import views as labeling_views
        with mock.patch.object(
                labeling_views, "sync_card_state_edit",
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
            image_name="b.png", medley_index=1, chart_type=None)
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

    def test_boxes_save_get_and_label_save_keeps_boxes(self):
        self.write_image("a.png")
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        got = self.client.get("/api/boxes/a.png").get_json()
        self.assertIsNone(got["saved"])
        self.assertIsNone(got["draft"])
        self.assertEqual(got["coordinate_space"],
                         "original_image_normalized")
        resp = self.client.post("/api/boxes/a.png", json={
            "boxes": [box], "base_version": None})
        self.assertEqual(resp.status_code, 200)
        saved = resp.get_json()["saved"]
        self.assertEqual(saved["source"], "manual")
        self.assertEqual(saved["boxes"][0]["source"], "manual")
        self.assertIn("updated_at", saved)
        # 古い版での保存は競合
        resp = self.client.post("/api/boxes/a.png", json={
            "boxes": [box], "base_version": None})
        self.assertEqual(resp.status_code, 409)
        # ラベル保存（上書き）で座標が消えない
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")]})
        self.assertEqual(resp.status_code, 200)
        got = self.client.get("/api/boxes/a.png").get_json()
        self.assertEqual(got["saved"]["boxes"][0]["x0"], 0.1)
        # 不正な矩形は 400
        resp = self.client.post("/api/boxes/a.png", json={
            "boxes": [{"class": "GREAT", "x0": 0, "y0": 0,
                       "x1": 0.1, "y1": 0.1}]})
        self.assertEqual(resp.status_code, 400)
        # 空リストは「ラベルなし確認」として保存できる
        version = self.client.get("/api/boxes/a.png").get_json()["version"]
        resp = self.client.post("/api/boxes/a.png", json={
            "boxes": [], "base_version": version})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["saved"]["boxes"], [])

    def test_boxes_draft_from_prediction_and_auto_confirmed(self):
        box = {"class": "MISS", "x0": 0.1, "y0": 0.6,
               "x1": 0.3, "y1": 0.65}
        self.write_image("a.png", prediction={
            "results": [dict(COUNTS, song_title="Calc.",
                             song_difficulty="MASTER")],
            "label_boxes": [box]})
        got = self.client.get("/api/boxes/a.png").get_json()
        self.assertEqual(got["draft"]["source"], "prediction")
        self.assertEqual(got["draft"]["boxes"][0]["class"], "MISS")
        # 下書きそのまま保存すると auto-confirmed
        resp = self.client.post("/api/boxes/a.png", json={"boxes": [box]})
        self.assertEqual(resp.get_json()["saved"]["source"],
                         "auto-confirmed")
        self.assertEqual(resp.get_json()["saved"]["boxes"][0]["source"],
                         "auto")
        # 少しでも動かせば manual
        moved = dict(box, x0=0.11)
        version = resp.get_json()["version"]
        resp = self.client.post("/api/boxes/a.png", json={
            "boxes": [moved], "base_version": version})
        self.assertEqual(resp.get_json()["saved"]["source"], "manual")

    def test_boxes_draft_origin_preserved_on_get_and_save(self):
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        self.write_image("m.png")
        (_IMAGES / "m.png.boxes-draft.json").write_text(
            json.dumps({
                "image": "m.png",
                "coordinate_space": "original_image_normalized",
                "boxes": [box],
                "source": "auto",
                "draft_origin": "mismatch",
            }),
            encoding="utf-8")
        got = self.client.get("/api/boxes/m.png").get_json()
        self.assertEqual(got["draft"]["source"], "draft-sidecar")
        self.assertEqual(got["draft"]["draft_origin"], "mismatch")
        # そのまま確定 -> auto-confirmed + draft_origin=mismatch
        resp = self.client.post("/api/boxes/m.png", json={"boxes": [box]})
        saved = resp.get_json()["saved"]
        self.assertEqual(saved["source"], "auto-confirmed")
        self.assertEqual(saved["draft_origin"], "mismatch")
        # 修正して保存 -> manual + draft_origin=mismatch で由来を追える
        moved = dict(box, x0=0.12)
        resp2 = self.client.post("/api/boxes/m.png", json={"boxes": [moved]})
        saved2 = resp2.get_json()["saved"]
        self.assertEqual(saved2["source"], "manual")
        self.assertEqual(saved2["draft_origin"], "mismatch")

    def test_label_chart_type_source_manual_and_unknown(self):
        self.write_image("u.png")
        # unknown 保存では chart_type_source を付けない（夜間自動入力の対象に残る）
        r1 = self.client.post("/api/labels/u.png", json={
            "song_title": "Calc.",
            "chart_type": "unknown",
            "players": [dict(COUNTS, difficulty="MASTER")],
        })
        self.assertEqual(r1.status_code, 200)
        self.assertNotIn("chart_type_source", r1.get_json()["label"])
        # official をUIで設定したら chart_type_source="manual"
        r2 = self.client.post("/api/labels/u.png", json={
            "song_title": "Calc.",
            "chart_type": "official",
            "players": [dict(COUNTS, difficulty="MASTER")],
        })
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["label"]["chart_type"], "official")
        self.assertEqual(
            r2.get_json()["label"]["chart_type_source"], "manual")

    def test_boxes_queue_priority_and_exclusions(self):
        label = {"song_title": "Calc.",
                 "players": [dict(COUNTS, difficulty="MASTER")],
                 "source": "manual"}
        match_pred = {"results": [dict(
            COUNTS, song_title="Calc.", song_difficulty="MASTER")]}
        mismatch_pred = {"results": [dict(
            COUNTS, perfect=1, song_title="Calc.",
            song_difficulty="MASTER")]}
        # 整合性OK（オーナーには後回し）
        self.write_image("ok.png", label=label, prediction=match_pred)
        # 不一致（最優先）
        self.write_image("ng.png", label=label, prediction=mismatch_pred)
        # 座標入力済みは出ない
        self.write_image("done.png", label=label, prediction=mismatch_pred)
        (_IMAGES / "done.png.boxes.json").write_text(
            json.dumps({"boxes": []}), encoding="utf-8")
        labeling_app._invalidate_list_cache()
        data = self.client.get("/api/boxes-queue").get_json()
        self.assertEqual(data["boxes_done"], 1)
        self.assertEqual(data["boxes_draft"], 0)
        names = [q["name"] for q in data["queue"]]
        self.assertEqual(names, ["ng.png", "ok.png"])
        self.assertIn("不一致", data["queue"][0]["reasons"])
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="boxLayer"', html)
        self.assertIn('id="boxModeBtn"', html)
        self.assertIn("pointerToNormalized", html)

    def test_boxes_queue_counts_drafts_before_limit(self):
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        label = {"song_title": "Calc.",
                 "players": [dict(COUNTS, difficulty="MASTER")],
                 "source": "manual"}
        match_pred = {"results": [dict(
            COUNTS, song_title="Calc.", song_difficulty="MASTER")]}
        mismatch_pred = {"results": [dict(
            COUNTS, perfect=1, song_title="Calc.",
            song_difficulty="MASTER")]}
        # 不一致・要確認下書きあり（オーナー先頭）
        self.write_image("a_ng.png", label=label, prediction=mismatch_pred)
        (_IMAGES / "a_ng.png.boxes-draft.json").write_text(
            json.dumps({"boxes": [box], "draft_origin": "mismatch"}),
            encoding="utf-8")
        # 完全一致下書きファイルあり（未入力）
        self.write_image("b_draft.png", label=label, prediction=match_pred)
        (_IMAGES / "b_draft.png.boxes-draft.json").write_text(
            json.dumps({"boxes": [box], "draft_origin": "exact"}),
            encoding="utf-8")
        # 予測に下書き矩形あり（未入力・由来なし）
        self.write_image("c_pred_draft.png", label=label, prediction={
            **match_pred, "label_boxes": [box]})
        # 座標入力済みは下書きがあっても boxes_draft に含めない
        self.write_image("d_done.png", label=label, prediction=match_pred)
        (_IMAGES / "d_done.png.boxes-draft.json").write_text(
            json.dumps({"boxes": [box], "draft_origin": "exact"}),
            encoding="utf-8")
        (_IMAGES / "d_done.png.boxes.json").write_text(
            json.dumps({"boxes": [box]}), encoding="utf-8")
        labeling_app._invalidate_list_cache()
        data = self.client.get("/api/boxes-queue?limit=1").get_json()
        self.assertEqual(len(data["queue"]), 1)
        self.assertEqual(data["queue_total"], 3)
        self.assertEqual(data["boxes_done"], 1)
        self.assertEqual(data["boxes_draft"], 3)
        self.assertEqual(
            data["boxes_draft_by_origin"],
            {"exact": 1, "mismatch": 1, "unknown": 1})
        self.assertEqual(data["queue"][0]["draft_origin"], "mismatch")

    def test_boxes_queue_only_labeled_images(self):
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        label = {"song_title": "Calc.",
                 "players": [dict(COUNTS, difficulty="MASTER")],
                 "source": "manual"}
        match_pred = {"results": [dict(
            COUNTS, song_title="Calc.", song_difficulty="MASTER")]}
        # 通常入力済み・座標未入力 -> 出る
        self.write_image("a_labeled.png", label=label,
                         prediction=match_pred)
        # 通常未入力（下書きありでも）-> 出ない
        self.write_image("b_unlabeled_draft.png", prediction=match_pred)
        (_IMAGES / "b_unlabeled_draft.png.boxes-draft.json").write_text(
            json.dumps({"boxes": [box], "draft_origin": "exact"}),
            encoding="utf-8")
        # 通常未入力・座標入力済み -> 出ないし進捗にも数えない
        self.write_image("c_unlabeled_done.png", prediction=match_pred)
        (_IMAGES / "c_unlabeled_done.png.boxes.json").write_text(
            json.dumps({"boxes": [box]}), encoding="utf-8")
        # 通常入力済み・座標入力済み -> 進捗の分子に入る
        self.write_image("d_both_done.png", label=label,
                         prediction=match_pred)
        (_IMAGES / "d_both_done.png.boxes.json").write_text(
            json.dumps({"boxes": [box]}), encoding="utf-8")
        labeling_app._invalidate_list_cache()
        data = self.client.get("/api/boxes-queue").get_json()
        self.assertEqual([q["name"] for q in data["queue"]],
                         ["a_labeled.png"])
        self.assertEqual(data["queue_total"], 1)
        self.assertEqual(data["boxes_draft"], 0)
        self.assertEqual(data["labeled"], 2)
        self.assertEqual(data["boxes_done"], 1)
        self.assertEqual(data["boxes_total"], 2)

    def test_index_box_mode_auto_switch_shortcuts_and_draft_progress(self):
        html = self.client.get("/").get_data(as_text=True)
        # 描画確定（pointerup + mode='draw'）でのクラス自動切替
        self.assertIn("ev.type === 'pointerup' && dragMode === 'draw'", html)
        self.assertIn("drawClass = drawClass === 'PERFECT' ? 'MISS' : 'PERFECT'", html)
        # ショートカットとガード（Tab/P/M/Enter/N + IME/修飾キー）
        self.assertIn("function setNextDrawClass(", html)
        self.assertIn("ev.key === 'Tab'", html)
        self.assertIn("lower === 'p'", html)
        self.assertIn("lower === 'm'", html)
        self.assertIn("ev.key === 'Enter'", html)
        self.assertIn("lower === 'n'", html)
        self.assertIn("async function skipCurrent()", html)
        self.assertIn("ev.isComposing || ev.ctrlKey || ev.metaKey || ev.altKey", html)
        # キー表示
        self.assertIn("boxShortcuts", html)
        self.assertIn("Tab/P/M: クラス切替", html)
        self.assertIn("Enter: 保存して次へ", html)
        self.assertIn("N: スキップ", html)
        # 進捗表示（オーナー・メンバー両経路で下書き件数と由来別内訳を出す）
        self.assertGreaterEqual(html.count("下書きあり ${"), 2)
        self.assertGreaterEqual(html.count("boxes_draft"), 2)
        self.assertIn("下書き（完全一致）", html)
        self.assertIn("下書き（要確認）", html)
        self.assertIn("boxes_draft_by_origin", html)

    def test_index_box_mode_layout_and_draft_panel(self):
        html = self.client.get("/").get_data(as_text=True)
        style = html.split("<style>", 1)[1].split("</style>", 1)[0]
        base_css, mobile_css = style.split("@media (max-width: 760px)", 1)
        # 座標モードで通常フォーム行を隠すCSSがメディアクエリ外（全幅有効）にある
        self.assertIn("body.box-mode #form > .row { display: none; }", base_css)
        self.assertIn("body.box-mode #imageWrap", base_css)
        self.assertIn(
            "body.box-mode #imageWrap { min-height: 44dvh; flex: none; }",
            mobile_css)
        # スマホ座標モードは全体スクロールでパネルへ届く
        self.assertIn("body.box-mode { height: auto;", mobile_css)
        # 下書きなし時の理由文言（断定しない表現）と既存の矩形数表示
        self.assertIn(
            "座標未入力・下書きなし（予測が完全一致した画像だけ自動生成されます）",
            html)
        self.assertIn("PERFECT ${counts.PERFECT}・MISS ${counts.MISS}", html)
        # 座標パネル側でもキュー内の下書き件数を表示する
        box_panel = html.split('<div id="boxPanel">', 1)[1].split("</div>\n      </div>", 1)[0]
        self.assertIn('id="boxDraftSummary"', box_panel)
        self.assertIn("boxDraftCount = data.boxes_draft || 0", html)
        self.assertIn("boxDraftCount = queueData.boxes_draft || 0", html)
        self.assertIn("キュー内: 下書きあり ${boxDraftCount} 件", html)

    def test_index_box_layer_sync_and_pointerup_regression(self):
        html = self.client.get("/").get_data(as_text=True)
        # 1. pointerToNormalized は計測前に必ず syncBoxLayer() で同期する
        p2n = html.split("function pointerToNormalized(ev)", 1)[1].split(
            "\nlet boxDrag", 1)[0]
        self.assertIn("syncBoxLayer();", p2n)
        self.assertIn("getBoundingClientRect()", p2n)
        self.assertLess(
            p2n.index("syncBoxLayer();"),
            p2n.index("getBoundingClientRect()"))
        self.assertIn("boxScale", p2n)
        self.assertIn("-rotation * Math.PI / 180", p2n)
        # 2. renderBoxes() は DOM 更新完了後に syncBoxLayer() を呼ぶ
        rb = html.split("function renderBoxes()", 1)[1].split(
            "\nasync function loadBoxes", 1)[0]
        self.assertIn("boxStatusText();", rb)
        self.assertIn("boxClassMiss", rb)
        self.assertIn("syncBoxLayer();", rb)
        self.assertGreater(
            rb.index("syncBoxLayer();"),
            rb.index("boxStatusText();"))
        self.assertGreater(
            rb.index("syncBoxLayer();"),
            rb.index("boxClassMiss"))
        # 3. ResizeObserver で #view と #imageWrap を監視しつつ window resize も残す
        setup = html.split("function setupBoxLayer()", 1)[1].split(
            "\nfunction setNextDrawClass", 1)[0]
        self.assertIn("typeof ResizeObserver === 'function'", setup)
        self.assertIn("new ResizeObserver(() => syncBoxLayer())", setup)
        self.assertIn("ro.observe(view)", setup)
        self.assertIn("ro.observe(imageWrap)", setup)
        self.assertIn("window.addEventListener('resize', syncBoxLayer)", setup)
        # 4. pointerup 時は極小判定・クラス切替の前に最終位置を反映し、pointercancel では反映しない
        finish = setup.split("const finish = (ev) =>", 1)[1].split(
            "layer.addEventListener('pointerup', finish);", 1)[0]
        self.assertIn("ev.type === 'pointerup'", finish)
        self.assertIn("applyBoxDrag(ev);", finish)
        self.assertLess(
            finish.index("applyBoxDrag(ev);"),
            finish.index("b.x1 - b.x0 < 0.004"))
        self.assertLess(
            finish.index("b.x1 - b.x0 < 0.004"),
            finish.index("ev.type === 'pointerup' && dragMode === 'draw'"))
        self.assertIn("layer.addEventListener('pointercancel', finish);", setup)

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

    def test_ranking_updates_incrementally_and_evaluate_cached(self):
        # ランキングは保存・追記直後に反映し、精度表示は1時間キャッシュする
        import state
        self.assertFalse(hasattr(state, "RANKING_CACHE_TTL"))
        self.assertEqual(state.EVALUATE_CACHE_TTL, 3600)
        self.write_image(
            "a.png",
            label={"song_title": "Calc.",
                   "players": [dict(counts(1295), difficulty="MASTER")],
                   "source": "manual"},
            prediction={"results": [dict(
                counts(1295), song_title="Calc.",
                song_difficulty="MASTER")]})
        first_ranking = self.client.get("/api/ranking").get_json()["ranking"]
        self.assertNotIn(
            "987654321", [r["user_id"] for r in first_ranking])
        first_eval = self.client.get("/api/evaluate").get_json()

        # 通常保存と座標保存の両方を追記すると、次回取得で即反映される
        with open(labeling_app.AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "action": "label_save", "user_id": "987654321",
                "username": "ranking-late", "image": "a.png"}) + "\n")
            f.write(json.dumps({
                "action": "boxes_save", "user_id": "987654321",
                "username": "ranking-late", "image": "a.png"}) + "\n")
        ranking = self.client.get("/api/ranking").get_json()["ranking"]
        late = next(r for r in ranking if r["user_id"] == "987654321")
        self.assertEqual(
            (late["label_images"], late["boxes_images"], late["images"],
             late["saves"]),
            (1, 1, 2, 2))
        # 追記が無い再取得で二重集計しない
        ranking_again = self.client.get("/api/ranking").get_json()["ranking"]
        late_again = next(
            r for r in ranking_again if r["user_id"] == "987654321")
        self.assertEqual(late_again, late)

        # 追記途中の末尾行は数えず、行が完成した次回にだけ数える
        partial = json.dumps({
            "action": "label_save", "user_id": "987654321",
            "username": "ranking-late", "image": "b.png"})
        with open(labeling_app.AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(partial)
        ranking_partial = self.client.get("/api/ranking").get_json()["ranking"]
        late_partial = next(
            r for r in ranking_partial if r["user_id"] == "987654321")
        self.assertEqual(late_partial["label_images"], 1)
        with open(labeling_app.AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("\n")
        ranking_complete = self.client.get(
            "/api/ranking").get_json()["ranking"]
        late_complete = next(
            r for r in ranking_complete if r["user_id"] == "987654321")
        self.assertEqual(late_complete["label_images"], 2)

        # 精度表示は従来通りTTL内キャッシュを返す
        self.write_image(
            "b.png",
            label={"song_title": "Calc.",
                   "players": [dict(counts(1126), difficulty="EXPERT")],
                   "source": "manual"},
            prediction={"results": [dict(
                counts(1126), song_title="Calc.",
                song_difficulty="EXPERT")]})
        import time as _time
        state._evaluate_cache.update(result=first_eval)
        state._evaluate_cache["checked_at"] = _time.monotonic()
        self.assertEqual(
            self.client.get("/api/evaluate").get_json(), first_eval)

        # 自動更新は5分間隔・非表示タブでは止まり、light更新でも
        # 残量・進捗と一緒にランキングを取得する
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("document.hidden", html)
        self.assertIn("5 * 60 * 1000", html)
        self.assertIn("貢献ランキング（随時更新）", html)
        refresh_fn = html.split(
            "async function refresh(opts = {})", 1)[1].split(
                "async function loadDiscarded()", 1)[0]
        self.assertLess(
            refresh_fn.index("loadRanking();"),
            refresh_fn.index("if (!opts.light)"))

    def test_list_cache_patch_and_stale_while_revalidate(self):
        # 保存直後の再取得で古い未入力状態が見えないこと（パッチ即時反映）
        # と、キャッシュがある間は走査を待たずに返ること。
        import store
        import state
        self.write_image("a.png", prediction={"results": []})
        labeling_app._invalidate_list_cache()
        data = self.client.get("/api/images").get_json()
        self.assertEqual(data["labeled"], 0)
        resp = self.client.post("/api/labels/a.png", json={
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")],
            "source": "manual",
        })
        self.assertEqual(resp.status_code, 200)
        data = self.client.get("/api/images").get_json()
        self.assertEqual(data["labeled"], 1)
        # 走査が例外でもキャッシュがあれば即返る（SWR）
        with mock.patch.object(store, "list_images",
                               side_effect=RuntimeError("scan failed")):
            items = store._cached_list_images()
        self.assertEqual([i["name"] for i in items], ["a.png"])
        self.assertTrue(items[0]["labeled"])
        # 一覧項目に座標キューの指紋材料が含まれる
        item = store.list_images()[0]
        for field in ("has_draft", "label_mtime", "draft_mtime", "ocr_at"):
            self.assertIn(field, item)
        self.assertIsNotNone(state._list_cache["items"])

    def test_progress_apis_return_both_labeled_and_boxes_done(self):
        label = {"song_title": "Calc.",
                 "players": [dict(COUNTS, difficulty="MASTER")],
                 "source": "manual"}
        pred = {"results": [dict(
            COUNTS, song_title="Calc.", song_difficulty="MASTER")]}
        # 1: 通常ラベルのみ
        self.write_image("a_label_only.png", label=label, prediction=pred)
        # 2: 座標のみ
        self.write_image("b_boxes_only.png", prediction=pred)
        (_IMAGES / "b_boxes_only.png.boxes.json").write_text(
            json.dumps({"boxes": []}), encoding="utf-8")
        # 3: 通常ラベル + 座標の両方
        self.write_image("c_both.png", label=label, prediction=pred)
        (_IMAGES / "c_both.png.boxes.json").write_text(
            json.dumps({"boxes": []}), encoding="utf-8")
        # 4: 未入力
        self.write_image("d_none.png", prediction=pred)
        labeling_app._invalidate_list_cache()

        for path in ("/api/images", "/api/queue", "/api/boxes-queue"):
            data = self.client.get(path).get_json()
            self.assertEqual(data["total"], 4, path)
            self.assertEqual(data["labeled"], 2, path)
            # 座標進捗は通常入力済みが対象。座標のみ（b）は数えない
            self.assertEqual(data["boxes_done"], 1, path)
            self.assertEqual(data["boxes_total"], 2, path)

    def test_index_progress_5050_and_ranking_breakdown_ui(self):
        html = self.client.get("/").get_data(as_text=True)
        # 50/50 進捗計算・総合主表示・内訳・折り返し可能なスタイル
        self.assertIn(
            "function setProgress(labeled, boxesDone, total, boxesTotal",
            html)
        self.assertIn("((l / t + (bt > 0 ? b / bt : 0)) / 2 * 100)", html)
        self.assertIn("総合進捗: ${pct.toFixed(1)}%", html)
        self.assertIn("通常 ${l}/${t}件・座標 ${b}/${bt}件", html)
        self.assertIn("flex-wrap: wrap", html.split("#progress {", 1)[1].split("}", 1)[0])
        # ランキング内訳併記と textContent による安全な描画
        ranking_fn = html.split("async function loadRanking()", 1)[1].split(
            "async function loadNotResult()", 1)[0]
        self.assertIn("通常${labelCount}・座標${boxesCount}", ranking_fn)
        self.assertIn("div.textContent =", ranking_fn)
        self.assertNotIn("innerHTML", ranking_fn)

    def test_api_labeled_date_range_limit_and_validation(self):
        import store
        label_a = {"song_title": "Calc.", "source": "manual",
                   "players": [dict(COUNTS, difficulty="MASTER")]}
        label_b = {"song_title": "Tell Your World", "source": "ocr-confirmed",
                   "players": [dict(COUNTS, difficulty="EXPERT")]}
        # 範囲外（11/21, 11/27）
        self.write_image("2026-11-21T23-59-59-000Z-old.png", label=label_a)
        self.write_image("2026-11-27T00-00-00-000Z-new.png", label=label_a)
        # 範囲内（11/22, 11/24, 11/26）
        self.write_image("2026-11-22T10-00-00-000Z-1.png", label=label_a)
        self.write_image("2026-11-24T12-30-00-000Z-2.png", label=label_b)
        (_IMAGES / "2026-11-24T12-30-00-000Z-2.png.boxes.json").write_text(
            json.dumps({"boxes": []}), encoding="utf-8")
        (_IMAGES / "2026-11-24T12-30-00-000Z-2.png.boxes-draft.json").write_text(
            json.dumps({"boxes": []}), encoding="utf-8")
        self.write_image("2026-11-26T08-00-00-000Z-3.png", label=label_a)
        # 未入力・日付パース不能は除外
        self.write_image("2026-11-24T15-00-00-000Z-unlabeled.png")
        self.write_image("no-date-image.png", label=label_a)
        labeling_app._invalidate_list_cache()

        # キャッシュを温めた後、list_images を塞いでも _cached_list_images 再利用で動く
        store._cached_list_images()
        with mock.patch.object(store, "list_images",
                               side_effect=AssertionError("should not rescan")):
            resp = self.client.get("/api/labeled?date=2026-11-24&days=2")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["date"], "2026-11-24")
        self.assertEqual(data["days"], 2)
        self.assertEqual(data["from"], "2026-11-22")
        self.assertEqual(data["to"], "2026-11-26")
        self.assertEqual(data["total"], 3)
        self.assertEqual(
            [i["name"] for i in data["images"]],
            [
                "2026-11-22T10-00-00-000Z-1.png",
                "2026-11-24T12-30-00-000Z-2.png",
                "2026-11-26T08-00-00-000Z-3.png",
            ])
        mid = data["images"][1]
        self.assertTrue(mid["labeled"])
        self.assertTrue(mid["has_boxes"])
        self.assertTrue(mid["has_draft"])
        self.assertEqual(mid["source"], "ocr-confirmed")
        self.assertEqual(mid["song_title"], "Tell Your World")

        # days 上限（7日）と limit 上限・total の確認
        resp_cap = self.client.get("/api/labeled?date=2026-11-24&days=99&limit=2")
        self.assertEqual(resp_cap.status_code, 200)
        cap = resp_cap.get_json()
        self.assertEqual(cap["days"], 7)
        self.assertEqual(cap["limit"], 2)
        self.assertEqual(cap["total"], 5)
        self.assertEqual(len(cap["images"]), 2)

        # 不正日付は 400
        for bad in ("2026-13-99", "2026/11/24", "invalid"):
            r = self.client.get(f"/api/labeled?date={bad}")
            self.assertEqual(r.status_code, 400, bad)

    def test_index_search_panel_and_box_order_confirm_ui(self):
        html = self.client.get("/").get_data(as_text=True)
        # 入力済み検索・履歴 UI
        for token in (
            'id="searchToggle"', 'id="searchPanel"', 'id="searchDate"',
            'id="searchPrevDay"', 'id="searchNextDay"', 'id="searchRun"',
            'id="searchResults"', 'id="historyList"',
            "/api/labeled?date=", "/api/history?limit=50",
        ):
            self.assertIn(token, html)
        # PERFECT/MISS 入れ替え確認 UI
        for token in (
            'id="boxOrderDialog"',
            "PERFECTがMISSより下にあります。入れ替わっていませんか？",
            "入れ替えて保存", "このまま保存", "戻って直す",
            "function findInvertedPerfectMissPairs(",
            "boxOrderWarnIgnoredFor",
        ):
            self.assertIn(token, html)


class CommunityLabelingTest(unittest.TestCase):
    """コミュニティ公開（署名・権限・キュー・申告・ランキング）のテスト。"""

    SECRET = "test-internal-secret"

    def setUp(self):
        self.client = labeling_app.app.test_client()
        for path in _IMAGES.iterdir():
            path.unlink()
        labeling_app._invalidate_list_cache()
        for path in (labeling_app.AUDIT_LOG_PATH,
                     labeling_app.NOT_RESULT_PATH):
            if path.exists():
                path.unlink()
        labeling_app._claims.clear()
        labeling_app._skipped.clear()
        self._saved_env = {
            k: os.environ.get(k) for k in
            ("LABELING_REQUIRE_AUTH", "DASHBOARD_INTERNAL_SECRET")}
        os.environ["LABELING_REQUIRE_AUTH"] = "1"
        os.environ["DASHBOARD_INTERNAL_SECRET"] = self.SECRET

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def write_image(self, name, label=None, prediction=None):
        (_IMAGES / name).write_bytes(b"\x89PNG-fake")
        if label is not None:
            (_IMAGES / (name + ".json")).write_text(
                json.dumps(label, ensure_ascii=False), encoding="utf-8")
        if prediction is not None:
            (_IMAGES / (name + ".ocr.json")).write_text(
                json.dumps(prediction, ensure_ascii=False),
                encoding="utf-8")

    def headers(self, method, path, user_id="111", username="member1",
                role="member"):
        return labeling_app.sign_headers(
            self.SECRET, method, path, user_id, username, role)

    def get(self, path, **kw):
        return self.client.get(path, headers=self.headers("GET", path, **kw))

    def post(self, path, body=None, **kw):
        return self.client.post(
            path, json=body or {}, headers=self.headers("POST", path, **kw))

    def delete(self, path, **kw):
        return self.client.delete(
            path, headers=self.headers("DELETE", path, **kw))

    def prediction(self, title="Calc.", difficulty="MASTER", **extra):
        row = dict(COUNTS, song_title=title, song_difficulty=difficulty)
        row.update(extra)
        return {"results": [row]}

    def test_unsigned_rejected_when_require_auth(self):
        self.write_image("a.png", prediction=self.prediction())
        self.assertEqual(self.client.get("/api/queue").status_code, 401)
        self.assertEqual(self.client.get("/").status_code, 401)
        # 署名が壊れている場合も 401
        headers = self.headers("GET", "/api/queue")
        headers["X-Labeling-Role"] = "owner"
        resp = self.client.get("/api/queue", headers=headers)
        self.assertEqual(resp.status_code, 401)

    def test_member_permission_matrix(self):
        self.write_image("a.png", prediction=self.prediction())
        # 許可: キュー・画像・予測・ラベル表示・ランキング・申告一覧・入力済み検索・履歴
        for path in ("/api/queue", "/images/a.png", "/api/predictions/a.png",
                     "/api/labels/a.png", "/api/ranking", "/api/not-result",
                     "/api/labeled?date=2026-11-24", "/api/history",
                     "/api/titles", "/api/me"):
            self.assertEqual(self.get(path).status_code, 200, path)
        # 禁止: オーナー専用
        self.assertEqual(self.get("/api/images").status_code, 403)
        self.assertEqual(self.get("/api/export").status_code, 403)
        self.assertEqual(self.get("/api/evaluate").status_code, 403)
        self.assertEqual(self.get("/api/discarded").status_code, 403)
        self.assertEqual(self.delete("/api/labels/a.png").status_code, 403)
        self.assertEqual(self.post("/api/discard/a.png").status_code, 403)
        self.assertEqual(self.post("/api/restore/a.png").status_code, 403)
        self.assertEqual(
            self.post("/api/evaluate/replay", {"limit": 1}).status_code, 403)
        self.assertEqual(
            self.post("/api/sync-card-state/123", {}).status_code, 403)

    def test_owner_and_internal_permissions(self):
        self.write_image("a.png", prediction=self.prediction())
        owner = dict(user_id="999", username="owner", role="owner")
        self.assertEqual(self.get("/api/images", **owner).status_code, 200)
        self.assertEqual(self.get("/api/export", **owner).status_code, 200)
        self.assertEqual(self.delete("/api/labels/a.png", **owner).status_code, 200)
        internal = dict(user_id="111", username="member1", role="internal")
        # internal は保存・対象外・カード同期のみ
        self.assertEqual(self.get("/api/export", **internal).status_code, 403)
        resp = self.post("/api/labels/a.png", {
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")],
            "source": "manual",
        }, **internal)
        self.assertEqual(resp.status_code, 200)

    def test_member_save_records_labeled_by_audit_and_ranking(self):
        self.write_image("a.png", prediction=self.prediction())
        resp = self.post("/api/labels/a.png", {
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")],
            "source": "manual",
            "base_version": None,
        })
        self.assertEqual(resp.status_code, 200)
        label = json.loads((_IMAGES / "a.png.json").read_text("utf-8"))
        self.assertEqual(label["labeled_by"],
                         {"id": "111", "username": "member1"})
        # discord 情報が無い予測では新規投稿せず skipped
        self.assertTrue(resp.get_json()["discord_edit"].startswith("skipped"))
        audit = [json.loads(line) for line in
                 labeling_app.AUDIT_LOG_PATH.read_text("utf-8").splitlines()]
        self.assertEqual(audit[-1]["action"], "label_save")
        self.assertEqual(audit[-1]["user_id"], "111")
        ranking = self.get("/api/ranking").get_json()["ranking"]
        self.assertEqual(ranking[0]["username"], "member1")
        self.assertEqual(ranking[0]["images"], 1)

    def test_version_conflict_409(self):
        self.write_image("a.png", prediction=self.prediction())
        body = {
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")],
            "source": "manual",
            "base_version": None,
        }
        self.assertEqual(self.post("/api/labels/a.png", body).status_code, 200)
        # 古い版（null）のまま再保存すると 409
        resp = self.post("/api/labels/a.png", body,
                         user_id="222", username="member2")
        self.assertEqual(resp.status_code, 409)
        # 現在の版を渡せば保存できる
        version = self.get("/api/labels/a.png").get_json()["version"]
        body["base_version"] = version
        resp = self.post("/api/labels/a.png", body,
                         user_id="222", username="member2")
        self.assertEqual(resp.status_code, 200)

    def test_queue_newest_order(self):
        self.write_image("2026-01-01T00-00-00-000Z-1-1.png",
                         prediction=self.prediction())
        self.write_image("2026-03-01T00-00-00-000Z-3-3.png",
                         prediction=self.prediction())
        self.write_image("2026-02-01T00-00-00-000Z-2-2.png",
                         prediction=self.prediction())
        queue = self.get("/api/queue?order=newest").get_json()
        self.assertEqual(
            [i["name"] for i in queue["queue"]],
            ["2026-03-01T00-00-00-000Z-3-3.png",
             "2026-02-01T00-00-00-000Z-2-2.png",
             "2026-01-01T00-00-00-000Z-1-1.png"])

    def test_queue_order_claim_skip_and_not_result(self):
        self.write_image("ok.png", prediction=self.prediction())
        self.write_image("corrected.png", prediction=self.prediction(
            counts_corrected=True))
        self.write_image("null-title.png", prediction=self.prediction(
            title=None))
        self.write_image("null-diff.png", prediction=self.prediction(
            difficulty=None))
        self.write_image("no-result.png", prediction={"results": []})
        self.write_image("labeled.png", label={
            "song_title": "Calc.", "source": "manual",
            "players": [dict(COUNTS, difficulty="MASTER")]},
            prediction=self.prediction())
        queue = self.get("/api/queue").get_json()
        names = [i["name"] for i in queue["queue"]]
        # 鯖民: 整合性OKと結果なしが先、null系・補正ありは後
        self.assertEqual(set(names[:2]), {"ok.png", "no-result.png"})
        self.assertEqual(set(names[2:]),
                         {"null-title.png", "null-diff.png", "corrected.png"})
        self.assertNotIn("labeled.png", names)
        # オーナー: null系・補正ありが先、整合性OKと結果なしは後
        owner_queue = self.get("/api/queue", role="owner").get_json()
        owner_names = [i["name"] for i in owner_queue["queue"]]
        self.assertEqual(set(owner_names[:3]),
                         {"null-title.png", "null-diff.png", "corrected.png"})
        self.assertEqual(set(owner_names[3:]), {"ok.png", "no-result.png"})

        # 担当ロック: 他人のキューから消え、claim も 409
        self.assertEqual(
            self.post("/api/claims/null-title.png").status_code, 200)
        other_queue = self.get(
            "/api/queue", user_id="222", username="member2").get_json()
        self.assertNotIn("null-title.png",
                         [i["name"] for i in other_queue["queue"]])
        self.assertEqual(
            self.post("/api/claims/null-title.png",
                      user_id="222", username="member2").status_code, 409)

        # スキップ: 自分のキューでは後ろへ回る
        self.post("/api/queue/skip", {"name": "no-result.png"})
        queue = self.get("/api/queue").get_json()
        self.assertNotEqual(queue["queue"][0]["name"], "no-result.png")

        # 申告: キューから消え、自分の申告は取り消せる
        self.assertEqual(
            self.post("/api/not-result/null-diff.png").status_code, 200)
        queue = self.get("/api/queue").get_json()
        self.assertNotIn("null-diff.png",
                         [i["name"] for i in queue["queue"]])
        # 他人は取り消せない
        self.assertEqual(
            self.delete("/api/not-result/null-diff.png",
                        user_id="222", username="member2").status_code, 403)
        self.assertEqual(
            self.delete("/api/not-result/null-diff.png").status_code, 200)
        queue = self.get("/api/queue").get_json()
        self.assertIn("null-diff.png", [i["name"] for i in queue["queue"]])

    def test_member_boxes_queue_prefers_exact_over_mismatch_draft(self):
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        label = {"song_title": "Calc.",
                 "players": [dict(COUNTS, difficulty="MASTER")],
                 "source": "manual"}
        self.write_image("a_mismatch.png", label=label,
                         prediction=self.prediction(perfect=1))
        (_IMAGES / "a_mismatch.png.boxes-draft.json").write_text(
            json.dumps({"boxes": [box], "draft_origin": "mismatch"}),
            encoding="utf-8")
        self.write_image("b_exact.png", label=label,
                         prediction=self.prediction())
        (_IMAGES / "b_exact.png.boxes-draft.json").write_text(
            json.dumps({"boxes": [box], "draft_origin": "exact"}),
            encoding="utf-8")
        labeling_app._invalidate_list_cache()
        member_q = self.get("/api/boxes-queue").get_json()
        self.assertEqual(
            [q["name"] for q in member_q["queue"]],
            ["b_exact.png", "a_mismatch.png"])
        self.assertEqual(
            member_q["boxes_draft_by_origin"],
            {"exact": 1, "mismatch": 1, "unknown": 0})
        owner_q = self.get("/api/boxes-queue", role="owner").get_json()
        self.assertEqual(
            [q["name"] for q in owner_q["queue"]],
            ["a_mismatch.png", "b_exact.png"])
        self.assertEqual(owner_q["labeled"], 2)
        self.assertEqual(owner_q["boxes_done"], 0)

    def test_ranking_includes_boxes_save_auto_confirmed_and_manual(self):
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        moved = dict(box, x0=0.15)
        self.write_image("a.png", prediction={
            **self.prediction(), "label_boxes": [box]})
        self.write_image("b.png", prediction=self.prediction())
        self.write_image("c.png", prediction=self.prediction())

        label_body = {
            "song_title": "Calc.",
            "players": [dict(COUNTS, difficulty="MASTER")],
            "source": "manual",
        }
        # user_a: a.png を通常保存2回（同一画像再保存は増えない）
        #         + a.png を下書きそのまま座標保存（auto-confirmed）
        #         + b.png を座標手動保存2回（manual・同一画像再保存は増えない）
        #         -> label_images=1, boxes_images=2, images=3, saves=5
        u_a = dict(user_id="101", username="user_a", role="member")
        self.assertEqual(
            self.post("/api/labels/a.png", label_body, **u_a).status_code, 200)
        self.assertEqual(
            self.post("/api/labels/a.png", label_body, **u_a).status_code, 200)
        r_auto = self.post("/api/boxes/a.png", {"boxes": [box]}, **u_a)
        self.assertEqual(r_auto.status_code, 200)
        self.assertEqual(r_auto.get_json()["saved"]["source"], "auto-confirmed")
        r_man1 = self.post("/api/boxes/b.png", {"boxes": [moved]}, **u_a)
        self.assertEqual(r_man1.status_code, 200)
        self.assertEqual(r_man1.get_json()["saved"]["source"], "manual")
        r_man2 = self.post("/api/boxes/b.png", {"boxes": [box]}, **u_a)
        self.assertEqual(r_man2.status_code, 200)

        # user_b: c.png のみ通常保存1回 + b.png のみ通常保存1回 -> images=2, saves=2
        u_b = dict(user_id="102", username="user_b", role="member")
        self.assertEqual(
            self.post("/api/labels/b.png", label_body, **u_b).status_code, 200)
        self.assertEqual(
            self.post("/api/labels/c.png", label_body, **u_b).status_code, 200)

        # user_c: a.png を座標保存のみ2回 -> label_images=0, boxes_images=1, images=1, saves=2
        u_c = dict(user_id="103", username="user_c", role="member")
        self.assertEqual(
            self.post("/api/boxes/a.png", {"boxes": [moved]}, **u_c).status_code, 200)
        self.assertEqual(
            self.post("/api/boxes/a.png", {"boxes": [box]}, **u_c).status_code, 200)

        labeling_app._invalidate_list_cache()
        ranking = self.get("/api/ranking", **u_a).get_json()["ranking"]
        self.assertEqual([r["username"] for r in ranking],
                         ["user_a", "user_b", "user_c"])
        self.assertEqual(ranking[0], {
            "user_id": "101",
            "username": "user_a",
            "images": 3,
            "saves": 5,
            "label_images": 1,
            "boxes_images": 2,
            "label_saves": 2,
            "boxes_saves": 3,
        })
        self.assertEqual(ranking[1], {
            "user_id": "102",
            "username": "user_b",
            "images": 2,
            "saves": 2,
            "label_images": 2,
            "boxes_images": 0,
            "label_saves": 2,
            "boxes_saves": 0,
        })
        self.assertEqual(ranking[2], {
            "user_id": "103",
            "username": "user_c",
            "images": 1,
            "saves": 2,
            "label_images": 0,
            "boxes_images": 1,
            "label_saves": 0,
            "boxes_saves": 2,
        })

    def test_api_history_owner_member_and_chunk_read(self):
        import store
        self.write_image("2026-11-24T10-00-00-000Z-a.png",
                         prediction=self.prediction())
        self.write_image("2026-11-24T11-00-00-000Z-b.png",
                         prediction=self.prediction())
        label_body = {
            "song_title": "日本語曲名テスト",
            "players": [dict(COUNTS, difficulty="MASTER")],
            "source": "manual",
        }
        box = {"class": "PERFECT", "x0": 0.1, "y0": 0.2,
               "x1": 0.3, "y1": 0.25}
        u1 = dict(user_id="111", username="member1", role="member")
        u2 = dict(user_id="222", username="member2", role="member")
        owner = dict(user_id="999", username="owner", role="owner")

        self.assertEqual(
            self.post("/api/labels/2026-11-24T10-00-00-000Z-a.png",
                      label_body, **u1).status_code, 200)
        self.assertEqual(
            self.post("/api/not-result/2026-11-24T11-00-00-000Z-b.png",
                      **u1).status_code, 200)
        self.assertEqual(
            self.post("/api/boxes/2026-11-24T10-00-00-000Z-a.png",
                      {"boxes": [box]}, **u2).status_code, 200)
        self.assertEqual(
            self.post("/api/boxes/2026-11-24T11-00-00-000Z-b.png",
                      {"boxes": [box]}, **u1).status_code, 200)

        # owner: 全員の保存履歴（新しい順、not_result_report は除外）
        owner_hist = self.get("/api/history?limit=10", **owner).get_json()["items"]
        self.assertEqual(
            [(h["image"], h["action"], h["kind"], h["username"])
             for h in owner_hist],
            [
                ("2026-11-24T11-00-00-000Z-b.png", "boxes_save", "座標", "member1"),
                ("2026-11-24T10-00-00-000Z-a.png", "boxes_save", "座標", "member2"),
                ("2026-11-24T10-00-00-000Z-a.png", "label_save", "通常", "member1"),
            ])

        # member1: 自分の分だけ
        m1_hist = self.get("/api/history?limit=10", **u1).get_json()["items"]
        self.assertEqual(
            [(h["image"], h["action"], h["kind"]) for h in m1_hist],
            [
                ("2026-11-24T11-00-00-000Z-b.png", "boxes_save", "座標"),
                ("2026-11-24T10-00-00-000Z-a.png", "label_save", "通常"),
            ])

        # 小さいチャンクサイズでもマルチバイト文字を壊さず末尾から件数上限で取得できる
        chunked = store.read_recent_audit_history(limit=2, chunk_size=64)
        self.assertEqual(len(chunked), 2)
        self.assertEqual(
            [h["username"] for h in chunked], ["member1", "member2"])

        # internal は 403
        internal = dict(user_id="111", username="member1", role="internal")
        self.assertEqual(self.get("/api/history", **internal).status_code, 403)
        self.assertEqual(
            self.get("/api/labeled?date=2026-11-24", **internal).status_code,
            403)

    def test_sync_message_without_discord_info_never_posts(self):
        # discord 情報が無い予測では、Discord API を一切叩かず skipped
        import discord_edit
        with mock.patch.object(
                discord_edit, "_api_request",
                side_effect=AssertionError("Discord API called")):
            status = discord_edit.sync_message(
                {"results": []},
                {"song_title": "Calc.", "players": []},
                image_name="a.png")
        self.assertTrue(status.startswith("skipped"))



if __name__ == "__main__":
    unittest.main()


class ProgressThumbAutoPromoteTest(unittest.TestCase):
    def setUp(self):
        self.client = labeling_app.app.test_client()
        for path in _IMAGES.iterdir():
            path.unlink()
        labeling_app._invalidate_list_cache()

    def test_queue_includes_progress_totals_and_bar(self):
        (_IMAGES / "2026-12-01T00-00-00-a.webp").write_bytes(b"a")
        (_IMAGES / "2026-12-02T00-00-00-b.webp").write_bytes(b"b")
        (_IMAGES / "2026-12-02T00-00-00-b.webp.json").write_text(
            json.dumps({"song_title": "Calc.", "players": []}),
            encoding="utf-8")
        data = self.client.get("/api/queue").get_json()
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["labeled"], 1)
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="progressBar"', html)
        self.assertIn("thumbs/", html)

    def test_thumbnail_generated_and_cached(self):
        from PIL import Image
        name = "2026-12-03T00-00-00-c.png"
        Image.new("RGB", (800, 450), (10, 20, 30)).save(_IMAGES / name)
        resp = self.client.get(f"/thumbs/{name}")
        self.assertEqual(resp.status_code, 200)
        self.assertLess(len(resp.data), 20000)
        self.assertIn("max-age=86400", resp.headers["Cache-Control"])
        thumb = labeling_app.THUMBS_DIR / (name + ".jpg")
        self.assertTrue(thumb.is_file())

    def test_auto_promote_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "backfill" / "images"
            src.mkdir(parents=True)
            name = "2026-12-04T00-00-00-d.webp"
            (src / name).write_bytes(b"d")
            (src / (name + ".ocr.json")).write_text(json.dumps(
                {"results": [{"song_title": None}]}), encoding="utf-8")
            promoted = labeling_app._auto_promote_once(
                sources=[str(src)], dest=str(_IMAGES), limit=10)
            self.assertEqual(promoted, 1)
            self.assertTrue((_IMAGES / name).is_file())
            # 2回目は昇格済みなので0件
            self.assertEqual(labeling_app._auto_promote_once(
                sources=[str(src)], dest=str(_IMAGES), limit=10), 0)
