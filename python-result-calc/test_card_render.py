"""card_render の単体テスト。

実行: python3 -m unittest test_card_render
（result-calc コンテナには同梱されるが、通常起動では使われない）
"""

import unittest
from io import BytesIO

from PIL import Image

from card_render import _ranked, render_card

SAMPLE = {
    "song_title": "ミルククラウン・オン・ソーネチカ",
    "song_difficulty": "APPEND",
    "song_level": 31,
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
            (920, 760),
        )

    def test_single_unknown_song_and_difficulty(self):
        player = {**SAMPLE, "song_title": None, "song_difficulty": None,
                  "song_level": None}
        png_size(render_card({"type": "single", "players": [player]}))

    def test_single_long_title(self):
        player = {**SAMPLE, "song_title": "とても長い曲名" * 12}
        png_size(render_card({"type": "single", "players": [player]}))

    def test_team_height_scales(self):
        players = [dict(SAMPLE, name=f"Player_{i}") for i in range(1, 6)]
        width, height5 = png_size(
            render_card({"type": "team", "players": players}))
        _, height2 = png_size(
            render_card({"type": "team", "players": players[:2]}))
        self.assertEqual(width, 920)
        self.assertGreater(height5, height2)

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

    def test_medley_variable_songs(self):
        for count in (2, 3, 5):
            players = [dict(SAMPLE) for _ in range(count)]
            png_size(render_card({"type": "medley", "players": players}))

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


if __name__ == "__main__":
    unittest.main()
