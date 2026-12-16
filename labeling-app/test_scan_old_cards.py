"""scan_old_cards.py の単体テスト（Discord / 描画 API はモック）。

実行: python3 -m unittest test_scan_old_cards -v
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import discord_edit
import scan_old_cards

MAIN_TOKEN = "main-token"
MINI_TOKEN = "mini-token"
MAIN_ID = "bot-main"
MINI_ID = "bot-mini"


def message(mid, author=MAIN_ID, channel="ch1", attachments=None,
            embeds=None, reference="orig1", content=""):
    msg = {
        "id": mid,
        "channel_id": channel,
        "author": {"id": author},
        "timestamp": "2026-12-16T00:30:00+09:00",
        "content": content,
        "attachments": attachments or [],
        "embeds": embeds or [],
    }
    if reference:
        msg["message_reference"] = {"message_id": reference}
    return msg


def card_attachment(width=920, height=760):
    return [{
        "filename": "result-card.png",
        "content_type": "image/png",
        "width": width,
        "height": height,
    }]


class ScanOldCardsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="scan-images-"))
        self.state_dir = Path(tempfile.mkdtemp(prefix="scan-states-"))
        (self.dir / "a.ocr.json").write_text(json.dumps({
            "discord": {"channel_id": "ch1", "message_id": "single1",
                        "format": "single-card"},
        }), encoding="utf-8")
        self.history = {"ch1": [], "ch2": []}
        self.edit_calls = []
        self.render_calls = []
        self.api_calls = []
        for target, fn in [
            ("_api_request", self.fake_api),
            ("render_card_png", self.fake_render),
            ("edit_message_card", self.fake_edit),
        ]:
            p = mock.patch.object(discord_edit, target, fn)
            p.start()
            self.addCleanup(p.stop)
        self.lines = []
        self.env = {"DISCORD_TOKEN": MAIN_TOKEN,
                    "MINI_DISCORD_TOKEN": MINI_TOKEN}

    def fake_api(self, method, path, body=None, raw_data=None,
                 content_type=None, token=None):
        self.api_calls.append((method, path, token))
        if path == "/users/@me":
            user_id = {MAIN_TOKEN: MAIN_ID, MINI_TOKEN: MINI_ID}.get(token)
            if user_id:
                return 200, {"id": user_id}
            return 401, "unauthorized"
        if path.startswith("/channels/") and "/messages/" in path:
            channel_id = path.split("/")[2]
            message_id = path.split("/messages/")[1]
            for msg in self.history.get(channel_id, []):
                if msg["id"] == message_id:
                    return 200, msg
            # 履歴の範囲外でも実在するメッセージとして本文だけ返す
            return 200, {"id": message_id, "channel_id": channel_id,
                         "content": ""}
        if path.startswith("/channels/"):
            channel_id = path.split("/")[2]
            messages = self.history.get(channel_id)
            if messages is None:
                return 404, "Unknown Channel"
            if "before=" in path:
                before = path.split("before=")[1]
                idx = [m["id"] for m in messages].index(before)
                return 200, messages[idx + 1: idx + 101]
            return 200, messages[:100]
        return 404, "not found"

    def fake_render(self, payload):
        self.render_calls.append(payload)
        return b"\x89PNG-fake"

    def fake_edit(self, channel_id, message_id, png, rate_mode, content="",
                  components=None, token=None):
        self.edit_calls.append({
            "channel_id": channel_id,
            "message_id": message_id,
            "rate_mode": rate_mode,
            "content": content,
            "token": token,
        })
        return True, "ok"

    def write_state(self, message_id, **overrides):
        state = {
            "type": "team",
            "rate_mode": "100",
            "players": [{"perfect": 300}],
            "created_at": "2026-12-16T00:30:00+09:00",
        }
        state.update(overrides)
        path = self.state_dir / f"{message_id}.json"
        path.write_text(json.dumps(state, ensure_ascii=False),
                        encoding="utf-8")
        return path

    def write_ocr(self, name, recognized_at, results, label=None):
        (self.dir / f"{name}.ocr.json").write_text(json.dumps({
            "recognized_at": recognized_at,
            "results": results,
        }, ensure_ascii=False), encoding="utf-8")
        if label is not None:
            (self.dir / f"{name}.json").write_text(
                json.dumps(label, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def player(perfect=1000, title="曲A", difficulty="MASTER"):
        return {
            "song_title": title,
            "song_difficulty": difficulty,
            "perfect": perfect, "great": 10, "good": 2,
            "bad": 1, "miss": 3,
            "score": perfect * 3 + 22,
        }

    def setup_team_candidate(self, label=None):
        # 元投稿（1枚）→ チーム候補カード。教師データは窓内に1件・2人
        original = message(
            "orig-team", author="someone", reference=None,
            attachments=[{"filename": "result.jpg",
                          "content_type": "image/jpeg",
                          "width": 1179, "height": 2556}])
        original["timestamp"] = "2026-12-16T00:01:00+09:00"
        candidate = message(
            "old-team", reference="orig-team",
            attachments=card_attachment(920, 880))
        candidate["timestamp"] = "2026-12-16T00:01:50+09:00"
        self.history["ch1"] = [candidate, original]
        self.write_ocr(
            "team.webp", "2026-12-16T00:01:30+09:00",
            [self.player(1000), self.player(900, difficulty="EXPERT")],
            label=label)

    def setup_medley_candidate(self):
        # 元投稿（2枚）→ メドレー候補カード。教師データは窓内に2件・各1人
        original = message(
            "orig-medley", author="someone", reference=None,
            attachments=[
                {"filename": "a.jpg", "content_type": "image/jpeg",
                 "width": 1179, "height": 2556},
                {"filename": "b.jpg", "content_type": "image/jpeg",
                 "width": 1179, "height": 2556},
            ])
        original["timestamp"] = "2026-12-16T00:03:00+09:00"
        candidate = message(
            "old-medley", reference="orig-medley",
            attachments=card_attachment(920, 708),
            content="<@123> の 2曲メドレースコア")
        candidate["timestamp"] = "2026-12-16T00:03:50+09:00"
        self.history["ch1"] = [candidate, original]
        # recognized_at 順（ファイル名順とは逆）に並ぶことを確認する
        self.write_ocr("z-first.webp", "2026-12-16T00:03:20+09:00",
                       [self.player(1000, title="1曲目")])
        self.write_ocr("a-second.webp", "2026-12-16T00:03:40+09:00",
                       [self.player(800, title="2曲目")])

    def run_scan(self, **kwargs):
        kwargs.setdefault("env", self.env)
        kwargs.setdefault("interval", 0)
        kwargs.setdefault("out", self.lines.append)
        return scan_old_cards.run(self.dir, state_dir=self.state_dir,
                                  **kwargs)

    def setup_scenario(self):
        # team: channel_id 無し、履歴で特定できる確定マッチ（mini投稿）
        self.write_state("team1", type="team")
        # medley: channel_id 記録あり、履歴に無くても確定マッチ
        self.write_state("medley1", type="medley", channel_id="ch2",
                         rate_mode="101")
        # single: 履歴で1280x720確認 → 変換済み
        self.write_state("single1", type="single", channel_id="ch1")
        # unmatched: channel_id 無し、履歴にも無い
        self.write_state("lost1", type="team")
        self.history["ch1"] = [
            message("team1", author=MINI_ID,
                    attachments=card_attachment(920, 880)),
            message("single1",
                    attachments=card_attachment(1280, 720)),
            # 候補: 状態に無い旧カード（返信参照あり）
            message("old1", attachments=card_attachment()),
            # 候補: Embed時代
            message("old2", embeds=[{"title": "スコア・達成率"}]),
            # 除外: 変換済み（状態なし）
            message("new1", attachments=card_attachment(1280, 720)),
            # 除外: 他人の投稿
            message("other1", author="someone",
                    attachments=card_attachment()),
            # 除外: 返信参照なし
            message("noref1", attachments=card_attachment(),
                    reference=None),
        ]

    def test_dry_run_classifies_without_editing(self):
        self.setup_scenario()
        stats = self.run_scan()
        self.assertEqual(stats["states"], 4)
        self.assertEqual(stats["confirmed"], 2)
        self.assertEqual(stats["channel_recovered"], 1)
        self.assertEqual(stats["candidates"], 2)
        self.assertEqual(stats["converted"], 2)
        self.assertEqual(stats["unmatched"], 1)
        # dry-run では編集も描画も書き戻しもしない
        self.assertEqual(self.edit_calls, [])
        self.assertEqual(self.render_calls, [])
        state = json.loads(
            (self.state_dir / "team1.json").read_text(encoding="utf-8"))
        self.assertNotIn("channel_id", state)

    def test_execute_redraws_confirmed_only_and_writes_back(self):
        self.setup_scenario()
        stats = self.run_scan(execute=True)
        self.assertEqual(stats["succeeded"], 2)
        self.assertEqual(stats["failed"], 0)
        edited = {c["message_id"]: c for c in self.edit_calls}
        self.assertEqual(set(edited), {"team1", "medley1"})
        # mini投稿はminiトークン、rate_mode維持
        self.assertEqual(edited["team1"]["token"], MINI_TOKEN)
        self.assertEqual(edited["team1"]["channel_id"], "ch1")
        self.assertEqual(edited["medley1"]["rate_mode"], "101")
        # channel_id が状態へ書き戻される
        state = json.loads(
            (self.state_dir / "team1.json").read_text(encoding="utf-8"))
        self.assertEqual(state["channel_id"], "ch1")
        self.assertEqual(state["created_at"], "2026-12-16T00:30:00+09:00")
        # 候補は編集されない
        self.assertNotIn("old1", edited)
        self.assertNotIn("old2", edited)

    def test_execute_limit(self):
        self.setup_scenario()
        stats = self.run_scan(execute=True, limit=1)
        self.assertEqual(stats["attempted"], 1)
        self.assertEqual(len(self.edit_calls), 1)

    def test_history_paging(self):
        self.history["ch1"] = [message(f"m{i}") for i in range(150)]
        messages, error = scan_old_cards.fetch_channel_history(
            "ch1", [MAIN_TOKEN], max_pages=3, interval=0)
        self.assertIsNone(error)
        self.assertEqual(len(messages), 150)
        # max_pages で打ち切る
        messages, error = scan_old_cards.fetch_channel_history(
            "ch1", [MAIN_TOKEN], max_pages=1, interval=0)
        self.assertEqual(len(messages), 100)

    def test_candidate_channels_from_env_and_option(self):
        channels = scan_old_cards.collect_candidate_channels(
            self.dir, extra_channels=["ch9"],
            env={"OLD_CARD_CHANNEL_IDS": "ch7, ch8"})
        self.assertEqual(channels, {"ch1", "ch7", "ch8", "ch9"})

    def test_dry_run_reconstructs_team_candidate(self):
        self.setup_team_candidate()
        stats = self.run_scan()
        self.assertEqual(stats["candidates"], 1)
        self.assertEqual(stats["candidates_reconstructed"], 1)
        self.assertEqual(stats["candidates_unreconstructable"], 0)
        # dry-run では編集も描画も状態保存もしない
        self.assertEqual(self.edit_calls, [])
        self.assertEqual(self.render_calls, [])
        self.assertFalse((self.state_dir / "old-team.json").exists())
        output = "\n".join(self.lines)
        self.assertIn("復元: kind=team", output)
        self.assertIn("team.webp", output)
        self.assertIn("曲A MASTER [", output)
        self.assertIn("曲A EXPERT [", output)

    def test_dry_run_reconstructs_medley_candidate(self):
        self.setup_medley_candidate()
        stats = self.run_scan()
        self.assertEqual(stats["candidates_reconstructed"], 1)
        output = "\n".join(self.lines)
        self.assertIn("復元: kind=medley", output)
        # recognized_at 順に並ぶ（z-first が先）
        self.assertLess(output.index("1曲目"), output.index("2曲目"))

    def test_label_takes_priority_over_prediction(self):
        label = {
            "song_title": "ラベル曲",
            "players": [
                {"difficulty": "APPEND", "perfect": 1111, "great": 1,
                 "good": 0, "bad": 0, "miss": 0},
                {"difficulty": "MASTER", "perfect": 999, "great": 2,
                 "good": 1, "bad": 0, "miss": 1},
            ],
        }
        self.setup_team_candidate(label=label)
        stats = self.run_scan(execute_candidates=True)
        self.assertEqual(stats["candidate_succeeded"], 1)
        payload = self.render_calls[0]
        self.assertEqual(payload["type"], "team")
        self.assertEqual(payload["players"][0]["song_title"], "ラベル曲")
        self.assertEqual(payload["players"][0]["perfect"], 1111)
        self.assertEqual(payload["players"][0]["name"], "Player_1")
        self.assertEqual(
            [p["song_difficulty"] for p in payload["players"]],
            ["APPEND", "MASTER"])
        for p in payload["players"]:
            self.assertNotIn("song_level", p)

    def test_ambiguous_candidate_is_unreconstructable(self):
        self.setup_team_candidate()
        # 窓内にもう1件あると、どちらか決められないので復元不可
        self.write_ocr("other.webp", "2026-12-16T00:01:40+09:00",
                       [self.player(500), self.player(400)])
        stats = self.run_scan(execute_candidates=True)
        self.assertEqual(stats["candidates_reconstructed"], 0)
        self.assertEqual(stats["candidates_unreconstructable"], 1)
        self.assertEqual(stats["candidate_attempted"], 0)
        self.assertEqual(self.edit_calls, [])
        self.assertIn("復元不可", "\n".join(self.lines))

    def test_execute_candidates_redraws_and_saves_state(self):
        self.setup_medley_candidate()
        # 確定マッチも置き、--execute-candidates では触らないことを見る
        self.write_state("medley1", type="medley", channel_id="ch2")
        stats = self.run_scan(execute_candidates=True)
        self.assertEqual(stats["candidate_succeeded"], 1)
        self.assertEqual(stats["candidate_failed"], 0)
        self.assertEqual([c["message_id"] for c in self.edit_calls],
                         ["old-medley"])
        self.assertEqual(self.edit_calls[0]["rate_mode"], "100")
        self.assertEqual(self.edit_calls[0]["content"],
                         "<@123> の 2曲メドレースコア")
        payload = self.render_calls[0]
        self.assertEqual(payload["type"], "medley")
        self.assertEqual(
            [p["song_title"] for p in payload["players"]],
            ["1曲目", "2曲目"])
        for p in payload["players"]:
            self.assertNotIn("song_level", p)
        state = json.loads(
            (self.state_dir / "old-medley.json").read_text(
                encoding="utf-8"))
        self.assertEqual(state["type"], "medley")
        self.assertEqual(state["channel_id"], "ch1")
        self.assertEqual(state["rate_mode"], "100")
        self.assertEqual(state["created_at"],
                         "2026-12-16T00:03:50+09:00")

    def test_no_token_still_classifies_states(self):
        self.write_state("medley1", type="medley", channel_id="ch2")
        self.write_state("lost1", type="team")
        stats = self.run_scan(env={})
        self.assertEqual(stats["confirmed"], 1)
        self.assertEqual(stats["unmatched"], 1)
        self.assertEqual(stats["candidates"], 0)

    def test_old_prediction_copy_rederived_with_master(self):
        # 旧予測（全員 MASTER コピー＋song_level）は判定合計から
        # 個別逆引きし、song_level は落とす
        record = {
            "label": None,
            "prediction": {"results": [
                dict(self.player(1280), song_level=32,
                     perfect=1280, great=10, good=2, bad=1, miss=2),
                dict(self.player(1110), song_level=32,
                     perfect=1110, great=10, good=2, bad=1, miss=3),
                dict(self.player(0), song_level=32,
                     perfect=0, great=0, good=0, bad=0, miss=0),
            ]},
        }
        # 合計 1295 = MASTER、1126 = EXPERT、0 = 切断
        total_map = {"曲A": {"MASTER": 1295, "EXPERT": 1126}}
        with mock.patch.object(
                scan_old_cards.label_format, "default_total_notes_map",
                return_value=total_map):
            players, source = scan_old_cards._effective_players(record)
        self.assertEqual(source, "prediction")
        self.assertEqual(
            [p["song_difficulty"] for p in players],
            ["MASTER", "EXPERT", None])
        for p in players:
            self.assertNotIn("song_level", p)

    def test_old_label_multi_rederived_with_master(self):
        record = {
            "label": {
                "song_title": "曲A",
                "difficulty": "MASTER",
                "level": "32",
                "players": [
                    {"perfect": 1280, "great": 10, "good": 2,
                     "bad": 1, "miss": 2},
                    {"perfect": 1110, "great": 10, "good": 2,
                     "bad": 1, "miss": 3},
                ],
            },
            "prediction": {"results": []},
        }
        total_map = {"曲A": {"MASTER": 1295, "EXPERT": 1126}}
        with mock.patch.object(
                scan_old_cards.label_format, "default_total_notes_map",
                return_value=total_map):
            players, source = scan_old_cards._effective_players(record)
        self.assertEqual(source, "label")
        self.assertEqual(
            [p["song_difficulty"] for p in players], ["MASTER", "EXPERT"])
        for p in players:
            self.assertNotIn("song_level", p)


if __name__ == "__main__":
    unittest.main()
