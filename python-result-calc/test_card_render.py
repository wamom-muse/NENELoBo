"""card_render の単体テスト。

実行: python3 -m unittest test_card_render
（result-calc コンテナには同梱されるが、通常起動では使われない）
"""

import json
import os
import shutil
import tempfile
import unittest
from io import BytesIO

from PIL import Image

from card_render import (
    BG,
    CARD,
    DIFFICULTY_COLORS,
    TRACK,
    _draw_stacked_bar,
    _segment_label,
    _difficulty_text,
    _first_phrase,
    _ranked,
    _team_subtitle,
    format_rate,
    rate_from_counts,
    render_card,
)
from difficulty_resolve import ASSETS_DIR_ENV, load_first_phrase_map

# レベルは payload ではなくマスターデータから引くので、フィクスチャを
# 環境変数で差し込む（APPEND Lv.31 / MASTER Lv.32 / EXPERT Lv.28）
_fixture_dir = None
_saved_assets_env = None


def setUpModule():
    global _fixture_dir, _saved_assets_env
    _fixture_dir = tempfile.mkdtemp(prefix="card-render-master-")
    with open(os.path.join(_fixture_dir, "musics.json"), "w",
              encoding="utf-8") as f:
        json.dump(
            [{"id": 1, "title": "ミルククラウン・オン・ソーネチカ"}],
            f, ensure_ascii=False)
    with open(os.path.join(_fixture_dir, "musicDifficulties.json"), "w",
              encoding="utf-8") as f:
        json.dump([
            {"musicId": 1, "musicDifficulty": "append",
             "playLevel": 31, "isPlus": True, "totalNoteCount": 1495},
            {"musicId": 1, "musicDifficulty": "master",
             "playLevel": 32, "totalNoteCount": 1295},
            {"musicId": 1, "musicDifficulty": "expert",
             "playLevel": 28, "totalNoteCount": 1126},
        ], f)
    with open(os.path.join(_fixture_dir, "song_pronunciation.json"), "w",
              encoding="utf-8") as f:
        json.dump([
            {"id": 1, "title": "ミルククラウン・オン・ソーネチカ",
             "songPronunciation": "みるくくらうんおんそーねちか",
             "search_phrases": ["そーね", "ねちか"], "phrases_count": 3},
            {"id": 2, "title": "Tell Your World",
             "songPronunciation": "てるゆあわーるど",
             "search_phrases": ["るゆ"], "phrases_count": 2},
            # ユニークフレーズ無しのフォールバック（読み全文）は除かれる
            {"id": 3, "title": "フォールバック曲",
             "songPronunciation": "ふぉーるばっくきょく",
             "search_phrases": ["ふぉーるばっくきょく"],
             "phrases_count": 6},
        ], f, ensure_ascii=False)
    _saved_assets_env = os.environ.get(ASSETS_DIR_ENV)
    os.environ[ASSETS_DIR_ENV] = _fixture_dir


def tearDownModule():
    if _saved_assets_env is None:
        os.environ.pop(ASSETS_DIR_ENV, None)
    else:
        os.environ[ASSETS_DIR_ENV] = _saved_assets_env
    shutil.rmtree(_fixture_dir, ignore_errors=True)


SAMPLE = {
    "song_title": "ミルククラウン・オン・ソーネチカ",
    "song_difficulty": "APPEND",
    "perfect": 1486,
    "great": 4,
    "good": 0,
    "bad": 0,
    "miss": 5,
    "score": 4466,
}


def png_size(data):
    img = Image.open(BytesIO(data))
    assert img.format == "PNG"
    return img.size


class RenderCardTest(unittest.TestCase):
    def test_single(self):
        self.assertEqual(
            png_size(render_card({"type": "single", "players": [SAMPLE]})),
            (1280, 720),
        )

    def test_single_unknown_song_and_difficulty(self):
        player = {**SAMPLE, "song_title": None, "song_difficulty": None}
        png_size(render_card({"type": "single", "players": [player]}))

    def test_single_long_title(self):
        player = {**SAMPLE, "song_title": "とても長い曲名" * 12}
        png_size(render_card({"type": "single", "players": [player]}))

    def test_team_fits_720(self):
        players = [dict(SAMPLE, name=f"Player_{i}") for i in range(1, 6)]
        self.assertEqual(
            png_size(render_card({"type": "team", "players": players})),
            (1280, 720))
        self.assertEqual(
            png_size(render_card({"type": "team", "players": players[:2]})),
            (1280, 720))

    def test_team_long_name(self):
        players = [dict(SAMPLE, name="とても長いプレイヤー名" * 8),
                   dict(SAMPLE, name="B")]
        self.assertEqual(
            png_size(render_card({"type": "team", "players": players})),
            (1280, 720))

    def test_team_tie_ranking(self):
        # 完全同点は同率、次の順位は飛ぶ（result-embed.js と同じ）
        players = [
            dict(SAMPLE, name="A"),
            dict(SAMPLE, name="B"),
            dict(SAMPLE, name="C", perfect=1000, miss=491),
        ]
        ranked = _ranked(players)
        self.assertEqual([r[0] for r in ranked], [1, 1, 3])
        self.assertEqual([r[1] for r in ranked], [False, True, False])
        png_size(render_card({"type": "team", "players": players}))

    def test_team_mixed_difficulties_and_disconnected(self):
        # MASTER / EXPERT 混在＋切断（難易度 null・判定全0）
        players = [
            dict(SAMPLE, name="A", song_difficulty="MASTER",
                 perfect=1280, great=10, good=2, bad=1, miss=2,
                 score=3862),
            dict(SAMPLE, name="B", song_difficulty="EXPERT",
                 perfect=1100, great=20, good=3, bad=1, miss=2,
                 score=3343),
            dict(SAMPLE, name="C", song_difficulty=None,
                 perfect=0, great=0, good=0, bad=0, miss=0, score=0),
        ]
        self.assertEqual(
            png_size(render_card({"type": "team", "players": players})),
            (1280, 720))
        # 見出しは曲名のみ（難易度を含めない）
        self.assertEqual(
            _team_subtitle(players), "ミルククラウン・オン・ソーネチカ")

    def test_team_subtitle(self):
        self.assertEqual(
            _team_subtitle([dict(SAMPLE, song_title=None)]), "曲名不明")
        self.assertEqual(
            _team_subtitle([SAMPLE, dict(SAMPLE, song_title="別の曲")]),
            "複数曲")

    def test_medley_variable_songs(self):
        for count in (2, 3, 5):
            players = [dict(SAMPLE) for _ in range(count)]
            self.assertEqual(
                png_size(render_card({"type": "medley", "players": players})),
                (1280, 720))

    def test_medley_many_songs_extends_height(self):
        players = [dict(SAMPLE) for _ in range(6)]
        width, height = png_size(
            render_card({"type": "medley", "players": players}))
        self.assertEqual(width, 1280)
        self.assertGreater(height, 720)

    def test_ranking_board_empty_single_and_my_rank(self):
        self.assertEqual(
            png_size(render_card({"type": "ranking-board", "songs": []})),
            (1280, 340))

        diffs = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]

        # 枠は譜面レベル^1.5÷4（E5/N12/H18/EX26/M30/APD32）
        caps = {d: round(lv ** 1.5 / 4, 2) for d, lv in
                zip(diffs, [5, 12, 18, 26, 30, 32])}
        max_points = round(sum(caps.values()), 2)

        def segments(specs):
            out = []
            for diff, spec in zip(diffs, specs):
                status = spec[0]
                cap = caps[diff]
                if status == "ap":
                    out.append({"difficulty": diff, "points": cap, "cap": cap,
                                "status": "ap", "rate": 101.0})
                elif status == "fc":
                    out.append({"difficulty": diff,
                                "points": round(cap * 0.9, 2), "cap": cap,
                                "status": "fc", "rate": spec[1]})
                elif status == "posted":
                    out.append({"difficulty": diff,
                                "points": round(cap * 0.2, 2), "cap": cap,
                                "status": "posted", "rate": spec[1]})
                else:
                    out.append({"difficulty": diff, "points": 0.0, "cap": cap,
                                "status": "missing", "rate": None})
            return out

        def row(rank, name, specs, size="large"):
            segs = segments(specs)
            return {
                "rank": rank,
                "name": name,
                "points": round(sum(s["points"] for s in segs), 2),
                "ap_count": sum(1 for s in segs if s["status"] == "ap"),
                "fc_count": sum(1 for s in segs if s["status"] == "fc"),
                "size": size,
                "segments": segs,
            }

        ap = ("ap",)
        song = {
            "title": "BOSS",
            "deadline": "2027/01/04 23:59 JST",
            "remaining": "あと3日",
            "phase": "active",
            "participants": 18,
            "all_ap_count": 2,
            "max_points": max_points,
            "jacket": None,
            "omitted_rows": 13,
            "rows": [
                row(1, "わも", [ap] * 6),
                row(1, "ねねこ", [ap] * 6),
                row(3, "doL", [ap, ap, ap, ap, ("fc", 100.64),
                               ("posted", 98.42)]),
                row(4, "そら", [ap, ap, ap, ("fc", 100.21),
                                ("posted", 96.85), ("missing",)],
                    size="small"),
                row(5, "ゆき", [ap, ap, ("fc", 100.5), ("posted", 95.3),
                                ("posted", 92.14), ("missing",)],
                    size="small"),
            ],
        }
        png = render_card({"type": "ranking-board", "songs": [song]})
        width, height = png_size(png)
        self.assertEqual(width, 1280)
        self.assertGreater(height, 600)
        # 全APのバーは各セグメントが難易度カラーで満ちている。
        # セグメント幅は枠に比例するので境界は等分にならない
        img = Image.open(BytesIO(png)).convert("RGB")
        # 外側背景は均一で、明るいパネルは置かない
        self.assertEqual(img.getpixel((32, 32)), BG)
        self.assertEqual(img.getpixel((64, 120)), BG)
        # ブロック開始104 + ヘッダ132 + 行内バー位置46 + バー中央17
        bar_y = 104 + 132 + 46 + 17
        bar_x, bar_w = 80, 1200 - 80
        acc = 0.0
        for diff in diffs:
            slot_w = bar_w * caps[diff] / max_points
            x = int(bar_x + bar_w * acc / max_points + min(12, slot_w / 2))
            self.assertEqual(img.getpixel((x, bar_y - 13)),
                             DIFFICULTY_COLORS[diff], diff)
            acc += caps[diff]
        # EASYの枠はMASTERよりずっと狭い
        self.assertLess(caps["EASY"] * 4, caps["MASTER"])

        # 最終結果（phase=final）も描ける
        final_song = dict(song, phase="final", remaining="終了")
        self.assertEqual(
            png_size(render_card(
                {"type": "ranking-board", "songs": [final_song]}))[0], 1280)

        # 自分の順位（参加済み・未参加）
        my_song = dict(song, rows=[song["rows"][2]], missing=[])
        self.assertEqual(
            png_size(render_card({
                "type": "ranking-board", "mode": "my-rank",
                "songs": [my_song]}))[0], 1280)
        empty_row = {
            "rank": None, "name": "わも", "points": 0.0,
            "ap_count": 0, "fc_count": 0, "size": "large",
            "segments": segments([("missing",)] * 6),
        }
        empty_song = dict(song, rows=[empty_row], missing=diffs)
        self.assertEqual(
            png_size(render_card({
                "type": "ranking-board", "mode": "my-rank",
                "songs": [empty_song]}))[0], 1280)


    def test_ranking_board_jacket_missing_omits_frame(self):
        # ジャケット資産が無い／読めないときは枠も豆腐も出さず、
        # タイトルが左端（ブロック内側 x=80）から始まる
        base_song = {
            "title": "BOSS",
            "deadline": "2027/01/04 23:59 JST",
            "remaining": "あと7日",
            "phase": "active",
            "participants": 2,
            "all_ap_count": 0,
            "max_points": 106.5,
            "omitted_rows": 0,
            "rows": [],
        }
        # ブロック開始 y=104、ジャケット枠は x=80..172, y=124..216
        for jacket in (None, "jacket_missing_dummy"):
            song = dict(base_song, jacket=jacket)
            img = Image.open(BytesIO(render_card(
                {"type": "ranking-board", "songs": [song]}))).convert("RGB")
            region = [img.getpixel((x, y))
                      for x in range(80, 172) for y in range(124, 216)]
            self.assertNotIn(TRACK, region, jacket)
            # 左端付近にタイトル文字（背景でない画素）がある
            title_region = [img.getpixel((x, y))
                            for x in range(80, 110) for y in range(126, 162)]
            self.assertTrue(any(px != BG for px in title_region), jacket)

        # 資産があればジャケットが貼られ、タイトルは右へ寄る
        jackets_dir = os.path.join(_fixture_dir, "jackets")
        os.makedirs(jackets_dir, exist_ok=True)
        Image.new("RGB", (200, 200), (220, 40, 40)).save(
            os.path.join(jackets_dir, "jacket_dummy.png"))
        song = dict(base_song, jacket="jacket_dummy")
        img = Image.open(BytesIO(render_card(
            {"type": "ranking-board", "songs": [song]}))).convert("RGB")
        self.assertEqual(img.getpixel((126, 170)), (220, 40, 40))
        jacket_region = [img.getpixel((x, y))
                         for x in range(90, 162) for y in range(140, 206)]
        self.assertTrue(all(px == (220, 40, 40) for px in jacket_region))

        # 「あなたの順位」も同じブロック描画で枠を出さない
        my_song = dict(base_song, jacket=None, rows=[{
            "rank": 1, "name": "わも", "points": 41.08,
            "ap_count": 1, "fc_count": 0, "size": "large",
            "segments": [],
        }], missing=[])
        img = Image.open(BytesIO(render_card({
            "type": "ranking-board", "mode": "my-rank",
            "songs": [my_song]}))).convert("RGB")
        region = [img.getpixel((x, y))
                  for x in range(80, 172) for y in range(124, 216)]
        self.assertNotIn(TRACK, region)

    def test_stacked_bar_segment_widths_follow_caps(self):
        # EASY枠2.8とMASTER枠41.08では、MASTERが大半を占める
        img = Image.new("RGB", (1120, 34), BG)
        segments = [
            {"difficulty": "EASY", "points": 2.8, "cap": 2.8,
             "status": "ap", "rate": 101.0},
            {"difficulty": "MASTER", "points": 41.08, "cap": 41.08,
             "status": "ap", "rate": 101.0},
        ]
        _draw_stacked_bar(img, 0, 0, 1120, 34, segments, 43.88)
        # EASY枠は約71px。x=40はEASY、x=200はMASTERの色
        self.assertEqual(img.getpixel((40, 4)), DIFFICULTY_COLORS["EASY"])
        self.assertEqual(img.getpixel((200, 4)),
                         DIFFICULTY_COLORS["MASTER"])
        # FC帯75%なら枠の左75%だけ濃く満ち、右は薄い色が残る
        img2 = Image.new("RGB", (1120, 34), BG)
        fc_segments = [
            {"difficulty": "MASTER", "points": 30.81, "cap": 41.08,
             "status": "fc", "rate": 98.0},
        ]
        _draw_stacked_bar(img2, 0, 0, 1120, 34, fc_segments, 41.08)
        self.assertEqual(img2.getpixel((400, 4)),
                         DIFFICULTY_COLORS["MASTER"])
        self.assertNotEqual(img2.getpixel((1000, 4)),
                            DIFFICULTY_COLORS["MASTER"])

    def test_segment_label_ap_only_and_rate_4decimals(self):
        self.assertEqual(_segment_label(
            {"difficulty": "EASY", "status": "ap", "rate": 101.0}), "E AP")
        # FCでもFC表記は出さず達成率4桁
        self.assertEqual(_segment_label(
            {"difficulty": "MASTER", "status": "fc", "rate": 100.0102}),
            "M 100.0102")
        self.assertEqual(_segment_label(
            {"difficulty": "APPEND", "status": "posted", "rate": 98.4}),
            "APD 98.4000")
        self.assertEqual(_segment_label(
            {"difficulty": "HARD", "status": "missing", "rate": None}),
            "H —")

    def test_event_card_single_medley_and_team_unchanged(self):
        diffs = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]
        caps = {d: round(lv ** 1.5 / 4, 2) for d, lv in
                zip(diffs, [5, 12, 18, 26, 30, 32])}
        segments = [
            {"difficulty": d, "points": caps[d], "cap": caps[d],
             "status": "ap", "rate": 101.0}
            for d in diffs[:4]
        ] + [
            {"difficulty": "MASTER", "points": round(caps["MASTER"] * 0.9, 2),
             "cap": caps["MASTER"], "status": "fc", "rate": 100.64},
            {"difficulty": "APPEND", "points": round(caps["APPEND"] * 0.2, 2),
             "cap": caps["APPEND"], "status": "posted", "rate": 98.42},
        ]
        event = {
            "name": "新曲チャレンジ",
            "songs": [{
                "title": "BOSS", "rank": 3,
                "points": round(sum(sg["points"] for sg in segments), 2),
                "ap_count": 4, "fc_count": 1,
                "max_points": round(sum(caps.values()), 2),
                "segments": segments, "missing": [],
                "improved": ["APPEND"], "provisional": False,
                "deadline": "2027/01/04 23:59 JST", "remaining": "あと3日",
            }],
        }
        plain_png = render_card({"type": "single", "players": [SAMPLE]})
        plain = png_size(plain_png)
        decorated_png = render_card(
            {"type": "single", "players": [SAMPLE], "event": event})
        decorated = png_size(decorated_png)
        self.assertEqual(plain, (1280, 720))
        self.assertEqual(decorated[0], 1280)
        self.assertGreater(decorated[1], 720)
        # 本体パネルが最上部で、明るいパネルは本体だけ。イベント名の行と
        # 順位帯は外側背景の上で、イベント名の下に区切り線はない。
        plain_img = Image.open(BytesIO(plain_png)).convert("RGB")
        self.assertEqual(plain_img.getpixel((40, 40)), CARD)
        decorated_img = Image.open(BytesIO(decorated_png)).convert("RGB")
        self.assertEqual(decorated_img.getpixel((40, 40)), CARD)
        # 本体パネル（24〜696）の下、イベント名の行の余白は外側背景
        self.assertEqual(decorated_img.getpixel((640, 772)), BG)
        self.assertEqual(
            decorated_img.getpixel((40, decorated[1] - 40)), BG)

        # メドレーで対象曲が複数なら帯が曲数分増える
        two_songs = {"name": "新曲チャレンジ",
                     "songs": event["songs"] + event["songs"]}
        medley = png_size(render_card(
            {"type": "medley", "players": [SAMPLE, SAMPLE],
             "event": two_songs}))
        medley_plain = png_size(render_card(
            {"type": "medley", "players": [SAMPLE, SAMPLE]}))
        self.assertGreater(medley[1], medley_plain[1] + 200)

        # チームは対象外で従来通り（eventが付いていても装飾しない）
        team = png_size(render_card(
            {"type": "team", "players": [SAMPLE, SAMPLE], "event": event}))
        team_plain = png_size(render_card(
            {"type": "team", "players": [SAMPLE, SAMPLE]}))
        self.assertEqual(team, team_plain)

        # 不正なeventは400相当（ValueError）
        for bad in ({"songs": []}, {"songs": [{}] * 9},
                    {"songs": [{"points": -1}]},
                    {"songs": [{"points": 1, "missing": ["ULTRA"]}]},
                    {"songs": [{"points": 1, "segments": [
                        {"difficulty": "EASY", "points": 104,
                         "status": "ap"}]}]},
                    {"songs": [{"points": 1, "segments": [
                        {"difficulty": "EASY", "points": 10, "cap": 2.8,
                         "status": "ap"}]}]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                render_card({"type": "single", "players": [SAMPLE],
                             "event": bad})

    def test_revival_board_and_event_card_badge(self):
        song = {
            "title": "既存曲A", "kind": "revival",
            "deadline": "2027/01/18 23:59 JST", "remaining": "あと7日",
            "phase": "active", "participants": 1, "all_ap_count": 0,
            "max_points": 41.08, "jacket": None, "omitted_rows": 0,
            "rows": [{
                "rank": 1, "name": "過去の人", "points": 41.08,
                "ap_count": 1, "fc_count": 0, "size": "large",
                "segments": [{
                    "difficulty": "MASTER", "points": 41.08, "cap": 41.08,
                    "status": "ap", "rate": 101.0}],
            }],
        }
        png = render_card({
            "type": "ranking-board", "mode": "board",
            "event_name": "復刻チャレンジ", "songs": [song]})
        img = Image.open(BytesIO(png)).convert("RGB")
        # 復刻バッジ（オレンジ）が描かれている
        colors = img.getcolors(maxcolors=1000000)
        self.assertIn((0xF2, 0x99, 0x4A), {c for _n, c in colors})
        # イベントカード側も kind=revival で描ける
        event = {"name": "復刻チャレンジ", "songs": [{
            "title": "既存曲A", "kind": "revival", "rank": 1,
            "points": 41.08, "ap_count": 1, "fc_count": 0,
            "max_points": 41.08, "segments": song["rows"][0]["segments"],
            "missing": [], "improved": [], "provisional": False,
            "deadline": "2027/01/18 23:59 JST", "remaining": "あと7日",
        }]}
        card = Image.open(BytesIO(render_card(
            {"type": "single", "players": [SAMPLE], "event": event})))
        colors = card.convert("RGB").getcolors(maxcolors=1000000)
        self.assertIn((0xF2, 0x99, 0x4A), {c for _n, c in colors})
        # 不正な kind は弾く
        with self.assertRaises(ValueError):
            render_card({"type": "ranking-board",
                         "songs": [{**song, "kind": "unknown"}]})

    def test_ranking_board_invalid_payloads(self):
        bad_payloads = [
            {"type": "ranking-board", "songs": {}},
            {"type": "ranking-board", "songs": [{}] * 9},
            {"type": "ranking-board", "songs": [{"rows": [{}] * 9}]},
            {"type": "ranking-board",
             "songs": [{"rows": [{"rank": 0, "points": 1}]}]},
            {"type": "ranking-board",
             "songs": [{"rows": [{"rank": 1, "points": -1}]}]},
            {"type": "ranking-board", "songs": [{"jacket": 123}]},
            {"type": "ranking-board", "mode": "unknown", "songs": []},
            {"type": "ranking-board", "songs": [{"phase": "unknown"}]},
            {"type": "ranking-board",
             "songs": [{"rows": [{"rank": 1, "points": 1,
                                  "size": "huge"}]}]},
            {"type": "ranking-board",
             "songs": [{"rows": [{"rank": 1, "points": 1, "segments": [
                 {"difficulty": "EASY", "points": 104,
                  "status": "ap"}]}]}]},
            {"type": "ranking-board",
             "songs": [{"rows": [{"rank": 1, "points": 1, "segments": [
                 {"difficulty": "ULTRA", "points": 1,
                  "status": "ap"}]}]}]},
            {"type": "ranking-board",
             "songs": [{"rows": [{"rank": 1, "points": 1, "segments": [
                 {"difficulty": "EASY", "points": 1,
                  "status": "unknown"}]}]}]},
        ]
        for payload in bad_payloads:
            with self.assertRaises(ValueError, msg=str(payload)):
                render_card(payload)

    def test_invalid_payloads(self):
        bad_payloads = [
            None,
            {},
            {"type": "unknown", "players": [SAMPLE]},
            {"type": "single", "players": []},
            {"type": "single", "players": [SAMPLE, SAMPLE]},
            {"type": "team", "players": [dict(SAMPLE)] * 11},
            {"type": "single", "players": [dict(SAMPLE, perfect=-1)]},
            {"type": "single", "players": [dict(SAMPLE, perfect="x")]},
            {"type": "single", "players": ["not-a-dict"]},
        ]
        for payload in bad_payloads:
            with self.assertRaises(ValueError, msg=str(payload)):
                render_card(payload)


class DifficultyTextTest(unittest.TestCase):
    def test_level_from_master_data(self):
        # isPlus の APPEND は Lv.31+、isPlus でない MASTER/EXPERT は + なし
        self.assertEqual(_difficulty_text(SAMPLE), "APPEND Lv.31+")
        self.assertEqual(
            _difficulty_text(dict(SAMPLE, song_difficulty="MASTER")),
            "MASTER Lv.32")
        self.assertEqual(
            _difficulty_text(dict(SAMPLE, song_difficulty="EXPERT")),
            "EXPERT Lv.28")

    def test_old_song_level_is_ignored(self):
        # 旧 payload の song_level があってもマスターデータを正とする
        self.assertEqual(
            _difficulty_text(dict(SAMPLE, song_level=99)), "APPEND Lv.31+")
        # マスターで引けない難易度は song_level があっても難易度のみ
        self.assertEqual(
            _difficulty_text(
                dict(SAMPLE, song_difficulty="HARD", song_level=20)),
            "HARD")

    def test_unresolvable_level_shows_difficulty_only(self):
        self.assertEqual(
            _difficulty_text(dict(SAMPLE, song_title="マスターに無い曲")),
            "APPEND")
        self.assertEqual(
            _difficulty_text(dict(SAMPLE, song_title=None)), "APPEND")

    def test_null_difficulty_is_unknown(self):
        # 切断・逆引き不能
        self.assertEqual(
            _difficulty_text(dict(SAMPLE, song_difficulty=None)),
            "難易度不明")


class FirstPhraseTest(unittest.TestCase):
    def test_phrase_map_from_search_phrases_head(self):
        phrase_map = load_first_phrase_map()
        self.assertEqual(phrase_map["Tell Your World"], "るゆ")
        self.assertEqual(
            phrase_map["ミルククラウン・オン・ソーネチカ"], "そーね")
        # 読み全文フォールバックはフレーズとして出さない
        self.assertNotIn("フォールバック曲", phrase_map)

    def test_first_phrase_lookup_and_override(self):
        self.assertEqual(
            _first_phrase(dict(SAMPLE, song_title="Tell Your World")),
            "るゆ")
        self.assertIsNone(
            _first_phrase(dict(SAMPLE, song_title="表に無い曲")))
        self.assertIsNone(_first_phrase(dict(SAMPLE, song_title=None)))
        # payload 上書きが優先、空文字列は表示なし
        self.assertEqual(
            _first_phrase(dict(SAMPLE, first_phrase="かすたむ")), "かすたむ")
        self.assertIsNone(_first_phrase(dict(SAMPLE, first_phrase="")))

    def test_render_all_types_with_phrase(self):
        tell = dict(SAMPLE, song_title="Tell Your World")
        for card_type, players in [
            ("single", [tell]),
            ("team", [dict(tell, name="A"), dict(tell, name="B")]),
            ("medley", [tell, SAMPLE]),
        ]:
            png_size(render_card({"type": card_type, "players": players}))

    def test_phrase_actually_drawn(self):
        # フレーズ有無で画像が変わる（描画されている）ことを確認
        tell = dict(SAMPLE, song_title="Tell Your World")
        with_phrase = render_card({"type": "single", "players": [tell]})
        without = render_card(
            {"type": "single",
             "players": [dict(tell, first_phrase="")]})
        self.assertNotEqual(with_phrase, without)

    def test_long_title_and_phrase_do_not_break_layout(self):
        player = dict(SAMPLE, song_title="とても長い曲名" * 12,
                      first_phrase="ながいふれーず" * 4)
        self.assertEqual(
            png_size(render_card({"type": "single", "players": [player]})),
            (1280, 720))
        players = [dict(player, name="A"), dict(player, name="B")]
        png_size(render_card({"type": "team", "players": players}))
        png_size(render_card({"type": "medley",
                              "players": [player, player]}))


class RateMode101Test(unittest.TestCase):
    def test_sample_101(self):
        counts = {"perfect": 1486, "great": 4, "good": 0, "bad": 0, "miss": 5}
        self.assertEqual(format_rate(rate_from_counts(counts, "101"), "101"),
                         "100.5946%")

    def test_ap_is_101(self):
        counts = {"perfect": 1495, "great": 0, "good": 0, "bad": 0, "miss": 0}
        self.assertEqual(format_rate(rate_from_counts(counts, "101"), "101"),
                         "101.0000%")
        self.assertEqual(format_rate(rate_from_counts(counts, "100"), "100"),
                         "100.00%")

    def test_bad_miss_are_zero_in_101(self):
        counts = {"perfect": 0, "great": 0, "good": 0, "bad": 5, "miss": 5}
        self.assertEqual(rate_from_counts(counts, "101"), 0.0)

    def test_render_all_types_101(self):
        for card_type, players in [
            ("single", [SAMPLE]),
            ("team", [dict(SAMPLE, name="A"), dict(SAMPLE, name="B")]),
            ("medley", [SAMPLE, SAMPLE]),
        ]:
            png_size(render_card({"type": card_type, "players": players,
                                  "rate_mode": "101"}))

    def test_invalid_rate_mode(self):
        with self.assertRaises(ValueError):
            render_card({"type": "single", "players": [SAMPLE],
                         "rate_mode": "102"})


class FontFallbackTest(unittest.TestCase):
    """主フォントに無い記号（♣等）をフォールバックで描く。"""

    def test_club_sign_uses_fallback_font(self):
        import card_render as cr
        from unittest import mock
        primary = cr._font_path(True)
        fallbacks = cr._fallback_paths(True)
        if not primary or not fallbacks:
            self.skipTest("フォントが無い環境")
        real_coverage = cr._coverage

        def fake_coverage(path):
            if path == primary:
                # 主フォントに ♣・★・♪ が無い状況を再現する
                return real_coverage(path) - {0x2663, 0x2605, 0x266A}
            return real_coverage(path)

        with mock.patch.object(cr, "_coverage", fake_coverage):
            runs = cr._segment_runs("クローバー♣クラブ ★♪", 30, True)
        joined = "".join(run for run, _font, _stroke in runs)
        self.assertEqual(joined, "クローバー♣クラブ ★♪")
        fallback_runs = [run for run, font, _s in runs
                         if getattr(font, "path", None) in fallbacks]
        self.assertTrue(any("♣" in run for run in fallback_runs))

    def test_uncovered_emoji_is_omitted_not_tofu(self):
        import card_render as cr
        runs = cr._segment_runs("名前✨テスト", 30, False)
        joined = "".join(run for run, _font, _stroke in runs)
        # ✨ を収録する候補があれば残り、無ければ省略される。
        # どちらでも豆腐（.notdef）描画にはならない。
        self.assertIn("名前", joined)
        self.assertIn("テスト", joined)

    def test_render_club_title(self):
        player = dict(SAMPLE, song_title="クローバー♣クラブ -C♣C-",
                      song_difficulty="MASTER", first_phrase="")
        png_size(render_card({"type": "single", "players": [player]}))


if __name__ == "__main__":
    unittest.main()
