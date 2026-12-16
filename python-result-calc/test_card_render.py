"""card_render の単体テスト。

実行: python3 -m unittest test_card_render
（result-calc コンテナには同梱されるが、通常起動では使われない）
"""

import unittest
from io import BytesIO

from PIL import Image

from card_render import _ranked, format_rate, rate_from_counts, render_card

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
            (1280, 720),
        )

    def test_single_unknown_song_and_difficulty(self):
        player = {**SAMPLE, "song_title": None, "song_difficulty": None,
                  "song_level": None}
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


if __name__ == "__main__":
    unittest.main()
