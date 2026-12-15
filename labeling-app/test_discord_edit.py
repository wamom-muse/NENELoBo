"""discord_edit.py の単体テスト（Discord API はモック）。

実行: python3 -m unittest test_discord_edit -v
"""
import io
import json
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
        if method == "PATCH":
            self.patch_bodies.append(json.loads(req.data.decode("utf-8")))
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
            "players": [{"perfect": 40, "great": 1, "good": 1,
                         "bad": 0, "miss": 0}],  # score = 123
            "song_title": "曲",
            "difficulty": "MASTER",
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
            "players": [{"perfect": 1, "great": 0, "good": 0,
                         "bad": 0, "miss": 0}],
            "song_title": "曲",
            "difficulty": "MASTER",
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
            "players": [{"perfect": 40, "great": 1, "good": 1,
                         "bad": 0, "miss": 0}],
            "song_title": "曲",
            "difficulty": "MASTER",
        }
        result = discord_edit.sync_message(self.prediction(), label)
        self.assertEqual(result, "ok")
        self.assertEqual(self.reaction_calls(), [])

    def test_reaction_failure_keeps_edit_ok(self):
        self.fail_get = True
        label = {
            "players": [{"perfect": 1, "great": 0, "good": 0,
                         "bad": 0, "miss": 0}],
            "song_title": "曲",
            "difficulty": "MASTER",
        }
        result = discord_edit.sync_message(self.prediction(), label)
        self.assertTrue(result.startswith("ok; reactions failed:"), result)

    def test_render_single_embed(self):
        embed = discord_edit.render_single_embed(
            {"perfect": 1486, "great": 4, "good": 0, "bad": 0, "miss": 5},
            "ミルククラウン・オン・ソーネチカ",
            "APPEND",
            31,
        )
        self.assertEqual(embed["title"], "スコア・達成率")
        self.assertEqual(
            embed["description"],
            "**ミルククラウン・オン・ソーネチカ** ・ APPEND Lv.31+",
        )
        by_name = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertIn("**4,466** / 4,485", by_name["SCORE"])
        self.assertIn("**99.61%**", by_name["RATE"])

    def test_label_sync_sends_embed(self):
        label = {
            "players": [{"perfect": 40, "great": 1, "good": 1,
                         "bad": 0, "miss": 0}],
            "song_title": "曲",
            "difficulty": "MASTER",
            "level": "32",
        }
        result = discord_edit.sync_message(
            self.prediction(fmt="single-embed", original_id=None), label
        )
        self.assertEqual(result, "ok")
        body = self.patch_bodies[-1]
        self.assertEqual(body["content"], discord_edit.RESULT_FORMULA_CONTENT)
        self.assertEqual(body["embeds"][0]["description"], "**曲** ・ MASTER Lv.32")

    def test_legacy_single_format_migrates_to_embed(self):
        result = discord_edit.sync_message(
            self.prediction(fmt="single", original_id=None), None
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.patch_bodies[-1]["embeds"][0]["title"], "スコア・達成率")

    def test_failed_restore_clears_embeds(self):
        result = discord_edit.sync_message(
            self.prediction(fmt="failed", original_id=None), None
        )
        self.assertEqual(result, "ok")
        body = self.patch_bodies[-1]
        self.assertEqual(body["content"], "OCR処理に失敗しました。")
        self.assertEqual(body["embeds"], [])


if __name__ == "__main__":
    unittest.main()
