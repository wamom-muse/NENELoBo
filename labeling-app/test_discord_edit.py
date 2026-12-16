"""discord_edit.py の単体テスト（Discord API はモック）。

実行: python3 -m unittest test_discord_edit -v
"""
import io
import json
import tempfile
import os
import unittest
import urllib.error
from unittest import mock

import discord_edit

# 数字絵文字の環境変数（形式は混在させてパースを検証する）
EMOJI_ENV = {
    "EMOJI_1_1": "<:d1_1:111>",
    "EMOJI_2_2": "d2_2:222",
    "EMOJI_3_3": "333",
    "EMOJI_9_1": "<a:d9_1:999>",
    "EMOJI_8_2": "<:d8_2:888>",
    "EMOJI_7_3": "<:d7_3:777>",
}


class FakeResponse:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DiscordEditTest(unittest.TestCase):
    def setUp(self):
        self.calls = []  # (method, url)
        self.patch_bodies = []
        self.patch_raws = []
        self.render_payloads = []
        state_dir = tempfile.mkdtemp(prefix="card-states-")
        p = mock.patch.object(discord_edit, "CARD_STATE_DIR", state_dir)
        p.start()
        self.addCleanup(p.stop)
        self.state_dir = state_dir
        self.message_reactions = []
        self.fail_get = False
        env = mock.patch.dict(os.environ, EMOJI_ENV)
        env.start()
        self.addCleanup(env.stop)
        for target, value in [
            ("TOKEN", "test-token"),
            ("REACTION_INTERVAL_SEC", 0),
        ]:
            p = mock.patch.object(discord_edit, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(
            discord_edit.urllib.request, "urlopen", self.fake_urlopen
        )
        p.start()
        self.addCleanup(p.stop)

    def fake_urlopen(self, req, timeout=None):
        method = req.get_method()
        url = req.full_url
        self.calls.append((method, url))
        if "render-card" in url:
            self.render_payloads.append(json.loads(req.data.decode("utf-8")))
            return FakeResponse(200, b"\x89PNG-fake")
        if method == "PATCH":
            self.patch_raws.append(req.data)
            try:
                self.patch_bodies.append(json.loads(req.data.decode("utf-8")))
            except (ValueError, UnicodeDecodeError):
                pass  # multipart は patch_raws 側で検証する
            return FakeResponse(200, b"{}")
        if method == "GET":
            if self.fail_get:
                raise urllib.error.HTTPError(
                    url, 500, "err", None, io.BytesIO(b"boom")
                )
            body = json.dumps(
                {"reactions": self.message_reactions}
            ).encode()
            return FakeResponse(200, body)
        return FakeResponse(204)

    def reaction_calls(self):
        return [
            (m, u.split("/reactions/")[1].removesuffix("/@me"))
            for m, u in self.calls
            if "/reactions/" in u
        ]

    @staticmethod
    def prediction(fmt="single", original_id="orig1"):
        return {
            "results": [
                {
                    "perfect": 300,
                    "great": 10,
                    "good": 2,
                    "bad": 1,
                    "miss": 0,
                    "score": 922,
                    "song_title": "曲",
                    "song_difficulty": "MASTER",
                }
            ],
            "discord": {
                "channel_id": "ch1",
                "message_id": "msg1",
                "original_message_id": original_id,
                "format": fmt,
                "original_content": "OCR処理に失敗しました。",
            },
        }

    def test_parse_emoji(self):
        self.assertEqual(discord_edit.parse_emoji("<:d1_1:111>"), "d1_1:111")
        self.assertEqual(discord_edit.parse_emoji("<a:d1_1:111>"), "d1_1:111")
        self.assertEqual(discord_edit.parse_emoji("d1_1:111"), "d1_1:111")
        self.assertEqual(discord_edit.parse_emoji("111"), "_:111")
        self.assertIsNone(discord_edit.parse_emoji(""))
        self.assertIsNone(discord_edit.parse_emoji(None))
        self.assertIsNone(discord_edit.parse_emoji("👍"))

    def test_score_from_counts(self):
        counts = {"perfect": 10, "great": 3, "good": 2, "bad": 1, "miss": 1}
        self.assertEqual(discord_edit.score_from_counts(counts), 38)
        self.assertIsNone(discord_edit.score_from_counts({"perfect": 1}))

    def test_label_replaces_error_reaction_with_score(self):
        # OCR失敗だった投稿にラベルを付けたケース
        self.message_reactions = [
            {"me": True, "emoji": {"id": "1389800393332101311",
                                   "name": "ocr_error_api"}},
            # ユーザーのリアクションと無関係な絵文字には触らない
            {"me": False, "emoji": {"id": "1389800393332101311",
                                    "name": "ocr_error_api"}},
            {"me": True, "emoji": {"id": "555", "name": "other"}},
        ]
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 40, "great": 1,
                         "good": 1, "bad": 0, "miss": 0}],  # score = 123
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="failed"), label
        )
        self.assertEqual(result, "ok")
        self.assertEqual(
            self.reaction_calls(),
            [
                ("DELETE", "ocr_error_api%3A1389800393332101311"),
                ("PUT", "ocr_score%3A1389569033874968576"),
                ("PUT", "d1_1%3A111"),
                ("PUT", "d2_2%3A222"),
                ("PUT", "_%3A333"),
            ],
        )

    def test_label_delete_restores_prediction_score(self):
        self.message_reactions = [
            {"me": True, "emoji": {"id": "1389569033874968576",
                                   "name": "ocr_score"}},
            {"me": True, "emoji": {"id": "111", "name": "d1_1"}},
        ]
        # 予測スコア 922 → EMOJI_9_1 / EMOJI_2_2 / EMOJI_2_3(未設定でスキップ)
        result = discord_edit.sync_message(self.prediction(), None)
        self.assertEqual(result, "ok")
        puts = [u for m, u in self.reaction_calls() if m == "PUT"]
        self.assertEqual(
            puts,
            [
                "ocr_score%3A1389569033874968576",
                "d9_1%3A999",
                "d2_2%3A222",
            ],
        )

    def test_label_delete_failed_restores_error_reaction(self):
        self.message_reactions = [
            {"me": True, "emoji": {"id": "1389569033874968576",
                                   "name": "ocr_score"}},
        ]
        result = discord_edit.sync_message(
            self.prediction(fmt="failed"), None
        )
        self.assertEqual(result, "ok")
        self.assertEqual(
            self.reaction_calls(),
            [
                ("DELETE", "ocr_score%3A1389569033874968576"),
                ("PUT", "ocr_error_api%3A1389800393332101311"),
            ],
        )

    def test_no_original_id_skips_reactions(self):
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 1, "great": 0,
                         "good": 0, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(original_id=None), label
        )
        self.assertEqual(result, "ok")
        self.assertEqual([m for m, _ in self.calls], ["PATCH"])

    def test_already_synced_is_noop(self):
        self.message_reactions = [
            {"me": True, "emoji": {"id": "1389569033874968576",
                                   "name": "ocr_score"}},
            {"me": True, "emoji": {"id": "111", "name": "d1_1"}},
            {"me": True, "emoji": {"id": "222", "name": "d2_2"}},
            {"me": True, "emoji": {"id": "333", "name": "d3_3"}},
        ]
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 40, "great": 1,
                         "good": 1, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(self.prediction(), label)
        self.assertEqual(result, "ok")
        self.assertEqual(self.reaction_calls(), [])

    def test_reaction_failure_keeps_edit_ok(self):
        self.fail_get = True
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 1, "great": 0,
                         "good": 0, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(self.prediction(), label)
        self.assertTrue(result.startswith("ok; reactions failed:"), result)

    def test_render_single_embed(self):
        embed = discord_edit.render_single_embed(
            {"perfect": 1486, "great": 4, "good": 0, "bad": 0, "miss": 5},
            "ミルククラウン・オン・ソーネチカ",
            "APPEND",
        )
        self.assertEqual(embed["title"], "スコア・達成率")
        # Embed の難易度表示にレベルは付けない
        self.assertEqual(
            embed["description"],
            "**ミルククラウン・オン・ソーネチカ** ・ APPEND",
        )
        by_name = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertIn("**4,466** / 4,485", by_name["SCORE"])
        self.assertIn("**99.61%**", by_name["RATE"])

    def test_label_sync_sends_embed(self):
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 40, "great": 1,
                         "good": 1, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="single-embed", original_id=None), label
        )
        self.assertEqual(result, "ok")
        body = self.patch_bodies[-1]
        self.assertEqual(body["content"], discord_edit.RESULT_FORMULA_CONTENT)
        self.assertEqual(body["embeds"][0]["description"], "**曲** ・ MASTER")

    def test_legacy_single_format_migrates_to_embed(self):
        result = discord_edit.sync_message(
            self.prediction(fmt="single", original_id=None), None
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.patch_bodies[-1]["embeds"][0]["title"], "スコア・達成率")

    def test_single_card_label_replaces_attachment(self):
        # 101%表示中の状態を仕込んでおき、rate_mode が維持されるか見る
        discord_edit.save_card_state(
            "msg1", {"type": "single", "rate_mode": "101", "players": [{}]})
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 40, "great": 1,
                         "good": 1, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="single-card", original_id=None), label
        )
        self.assertEqual(result, "ok")
        # 描画 payload はラベル内容＋101%維持
        payload = self.render_payloads[-1]
        self.assertEqual(payload["rate_mode"], "101")
        self.assertEqual(payload["players"][0]["perfect"], 40)
        self.assertEqual(payload["players"][0]["song_title"], "曲")
        self.assertEqual(payload["players"][0]["song_difficulty"], "MASTER")
        self.assertNotIn("song_level", payload["players"][0])
        # multipart PATCH: payload_json + files[0]、attachments は新ファイルのみ
        raw = self.patch_raws[-1]
        self.assertIn(b'name="payload_json"', raw)
        self.assertIn(b'name="files[0]"', raw)
        self.assertIn(b"\x89PNG-fake", raw)
        body = json.loads(
            raw.split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0])
        self.assertEqual(body["attachments"],
                         [{"id": 0, "filename": "result-card.png"}])
        self.assertEqual(body["embeds"], [])
        button = body["components"][0]["components"][0]
        self.assertEqual(button["custom_id"], "result-card-rate:100")
        self.assertEqual(button["label"], "最大100%で見る")
        # 状態ファイルもラベル内容に更新される
        state = discord_edit.load_card_state("msg1")
        self.assertEqual(state["players"][0]["perfect"], 40)
        self.assertNotIn("song_level", state["players"][0])
        self.assertEqual(state["rate_mode"], "101")

    def test_failed_with_label_becomes_card(self):
        label = {
            "players": [{"difficulty": "EXPERT", "perfect": 10, "great": 0,
                         "good": 0, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="failed", original_id=None), label
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.render_payloads[-1]["rate_mode"], "100")
        self.assertIn(b'name="files[0]"', self.patch_raws[-1])

    def test_single_card_label_delete_restores_prediction_card(self):
        result = discord_edit.sync_message(
            self.prediction(fmt="single-card", original_id=None), None
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.render_payloads[-1]["players"][0]["perfect"], 300)
        self.assertIn(b'name="files[0]"', self.patch_raws[-1])

    def test_failed_restore_clears_embeds(self):
        result = discord_edit.sync_message(
            self.prediction(fmt="failed", original_id=None), None
        )
        self.assertEqual(result, "ok")
        body = self.patch_bodies[-1]
        self.assertEqual(body["content"], "OCR処理に失敗しました。")
        self.assertEqual(body["embeds"], [])
        self.assertEqual(body["components"], [])
        self.assertEqual(body["attachments"], [])

    def test_result_components_send_button(self):
        plain = discord_edit.result_components("100")[0]["components"]
        self.assertEqual(len(plain), 1)
        with_send = discord_edit.result_components(
            "100", {"sekai_send_button": True})[0]["components"]
        self.assertEqual(len(with_send), 2)
        self.assertEqual(with_send[1]["custom_id"], "sekai-send")
        self.assertEqual(with_send[1]["label"], "プロセカレートへ送信")
        self.assertNotIn("disabled", with_send[1])
        sent = discord_edit.result_components(
            "101", {"sekai_send_button": True, "sekai_sent": True}
        )[0]["components"]
        self.assertEqual(sent[1]["label"], "送信済み")
        self.assertTrue(sent[1]["disabled"])

    def test_card_sync_keeps_send_button_and_meta(self):
        # 送信ボタン付き状態でラベル同期してもボタンと付帯情報が残る
        discord_edit.save_card_state("msg1", {
            "type": "single", "rate_mode": "100", "players": [{}],
            "author_id": "555", "sekai_send_button": True,
            "image_names": ["a.png"],
        })
        label = {
            "players": [{"difficulty": "MASTER", "perfect": 40, "great": 1,
                         "good": 1, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="single-card", original_id=None), label
        )
        self.assertEqual(result, "ok")
        raw = self.patch_raws[-1]
        body = json.loads(
            raw.split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0])
        buttons = body["components"][0]["components"]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[1]["custom_id"], "sekai-send")
        state = discord_edit.load_card_state("msg1")
        self.assertEqual(state["author_id"], "555")
        self.assertTrue(state["sekai_send_button"])
        self.assertEqual(state["image_names"], ["a.png"])

    def test_old_format_label_still_syncs(self):
        # 旧形式ラベル（トップ difficulty/level）も読める
        label = {
            "players": [{"perfect": 40, "great": 1, "good": 1,
                         "bad": 0, "miss": 0}],
            "song_title": "曲",
            "difficulty": "EXPERT",
            "level": "29",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="single-card", original_id=None), label
        )
        self.assertEqual(result, "ok")
        player = self.render_payloads[-1]["players"][0]
        self.assertEqual(player["song_difficulty"], "EXPERT")
        self.assertNotIn("song_level", player)

    def test_old_prediction_song_level_not_sent(self):
        # 旧予測（song_level 入り）から戻す場合も payload に含めない
        pred = self.prediction(fmt="single-card", original_id=None)
        pred["results"][0]["song_level"] = 32
        result = discord_edit.sync_message(pred, None)
        self.assertEqual(result, "ok")
        player = self.render_payloads[-1]["players"][0]
        self.assertEqual(player["song_difficulty"], "MASTER")
        self.assertNotIn("song_level", player)
        state = discord_edit.load_card_state("msg1")
        self.assertNotIn("song_level", state["players"][0])

    def test_old_card_state_song_level_stripped_on_save(self):
        discord_edit.save_card_state("msg9", {
            "type": "team", "rate_mode": "100",
            "players": [{"song_title": "曲", "song_difficulty": "MASTER",
                         "song_level": 32, "perfect": 1}],
        })
        state = discord_edit.load_card_state("msg9")
        self.assertNotIn("song_level", state["players"][0])

    def test_null_difficulty_label(self):
        label = {
            "players": [{"difficulty": None, "perfect": 0, "great": 0,
                         "good": 0, "bad": 0, "miss": 0}],
            "song_title": "曲",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="single-embed", original_id=None), label
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.patch_bodies[-1]["embeds"][0]["description"],
                         "**曲** ・ 難易度不明")

    def test_team_format_not_synced(self):
        # マルチ（team）のラベル修正を Discord へ反映する経路は現行に無い
        label = {
            "players": [
                {"difficulty": "MASTER", "perfect": 40, "great": 1,
                 "good": 1, "bad": 0, "miss": 0},
                {"difficulty": "EXPERT", "perfect": 30, "great": 2,
                 "good": 0, "bad": 0, "miss": 1},
            ],
            "song_title": "曲",
        }
        for fmt in ("team-card", "team-embed", "medley-card"):
            result = discord_edit.sync_message(
                self.prediction(fmt=fmt, original_id=None), label
            )
            self.assertEqual(result, "skipped", fmt)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
