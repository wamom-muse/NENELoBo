"""song-pronu のフレーズ抽出と期間外除外のテスト。

pronunciation.py は flask / requests / python-dotenv を import するが、
除外ロジック自体はそれらに依存しないため、未インストール環境では
スタブを入れて import する。
"""

import json
import os
import sys
import tempfile
import types
import unittest


def _install_stubs():
    if "flask" not in sys.modules:
        try:
            import flask  # noqa: F401
        except ImportError:
            flask = types.ModuleType("flask")

            class _Flask:
                def __init__(self, name):
                    self.name = name

                def route(self, *args, **kwargs):
                    def decorator(func):
                        return func

                    return decorator

            flask.Flask = _Flask
            flask.jsonify = lambda *args, **kwargs: (args, kwargs)
            sys.modules["flask"] = flask
    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ImportError:
            sys.modules["requests"] = types.ModuleType("requests")
    if "dotenv" not in sys.modules:
        try:
            import dotenv  # noqa: F401
        except ImportError:
            dotenv = types.ModuleType("dotenv")
            dotenv.load_dotenv = lambda *args, **kwargs: None
            sys.modules["dotenv"] = dotenv


_install_stubs()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pronunciation  # noqa: E402


def entry(music_id, start_at, end_at):
    return {"id": music_id, "musicId": music_id, "startAt": start_at, "endAt": end_at}


class LimitedTimeExcludedIdsTest(unittest.TestCase):
    def test_inside_period_is_not_excluded(self):
        entries = [entry(388, 1000, 2000)]
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=1500), set()
        )

    def test_before_and_after_period_are_excluded(self):
        entries = [entry(388, 1000, 2000)]
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=999), {388}
        )
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=2001), {388}
        )

    def test_boundary_is_inside(self):
        entries = [entry(388, 1000, 2000)]
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=1000), set()
        )
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=2000), set()
        )

    def test_multiple_periods_one_inside_is_not_excluded(self):
        # 復刻で2つ目の期間に入っているケース
        entries = [entry(388, 1000, 2000), entry(388, 5000, 6000)]
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=5500), set()
        )
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=3000), {388}
        )

    def test_malformed_entries_are_ignored(self):
        entries = [
            None,
            "broken",
            {"musicId": "388", "startAt": 1000, "endAt": 2000},
            {"musicId": 674, "startAt": None, "endAt": 2000},
            entry(675, 1000, 2000),
        ]
        self.assertEqual(
            pronunciation.limited_time_excluded_ids(entries, now_ms=3000), {675}
        )
        self.assertEqual(
            pronunciation.limited_time_excluded_ids("not-a-list", now_ms=3000), set()
        )


class LoadLimitedTimeExcludedIdsTest(unittest.TestCase):
    def test_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "limitedTimeMusics.json")
            self.assertEqual(
                pronunciation.load_limited_time_excluded_ids(path, now_ms=1500),
                set(),
            )

    def test_broken_json_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "limitedTimeMusics.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{broken")
            self.assertEqual(
                pronunciation.load_limited_time_excluded_ids(path, now_ms=1500),
                set(),
            )

    def test_loads_real_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "limitedTimeMusics.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump([entry(388, 1000, 2000), entry(674, 1000, 9000)], f)
            self.assertEqual(
                pronunciation.load_limited_time_excluded_ids(path, now_ms=5000),
                {388},
            )


class BuildIntermediateDataTest(unittest.TestCase):
    def _music(self, music_id, title):
        return {
            "id": music_id,
            "title": title,
            "pronunciation": "てすと",
            "creatorArtistId": 1,
            "lyricist": "a",
            "composer": "a",
            "arranger": "a",
        }

    def test_limited_excluded_and_manual_skip_coexist(self):
        musics = [
            self._music(1, "通常曲"),
            self._music(388, "期間外の限定曲"),
            self._music(2, "手動スキップ曲"),
        ]
        artists = [{"id": 1, "name": "a", "pronunciation": "えー"}]
        original_skip = pronunciation.SKIP_JSON
        with tempfile.TemporaryDirectory() as tmp:
            skip_path = os.path.join(tmp, "music_skip.json")
            with open(skip_path, "w", encoding="utf-8") as f:
                json.dump([2], f)
            pronunciation.SKIP_JSON = skip_path
            try:
                result = pronunciation.build_intermediate_data(
                    musics, artists, limited_excluded_ids={388}
                )
            finally:
                pronunciation.SKIP_JSON = original_skip
        self.assertEqual([r["id"] for r in result], [1])


class GeneratePhrasesTest(unittest.TestCase):
    def test_small_kana_inside_phrase_is_kept(self):
        # 小書き文字を含むフレーズも候補になる（フリック入力で打てるため）
        self.assertEqual(
            pronunciation.generate_phrases("きゃく", 2), ["きゃ", "ゃく"]
        )
        self.assertEqual(
            pronunciation.generate_phrases("がっこう", 2),
            ["がっ", "っこ", "こう"],
        )
        self.assertEqual(
            pronunciation.generate_phrases("ふぉーる", 2), ["ふぉ", "ぉー"]
        )
        self.assertEqual(
            pronunciation.generate_phrases("しゃるる", 3), ["しゃる", "ゃるる"]
        )

    def test_katakana_small_kana_is_normalized_and_kept(self):
        self.assertEqual(
            pronunciation.generate_phrases("キャク", 2), ["きゃ", "ゃく"]
        )
        self.assertEqual(
            pronunciation.generate_phrases("ガッコウ", 2),
            ["がっ", "っこ", "こう"],
        )

    def test_phrase_starting_with_small_kana_is_kept(self):
        # プロセカの曲検索では小書き文字始まりでもヒットするため候補に残す
        self.assertIn("ゃるる", pronunciation.generate_phrases("しゃるる", 3))
        self.assertIn("っこ", pronunciation.generate_phrases("がっこう", 2))

    def test_phrase_starting_with_long_vowel_mark_is_still_excluded(self):
        # 「ー」始まりはプロセカの曲検索でヒットしないため除外を続ける
        self.assertEqual(pronunciation.generate_phrases("かーど", 2), ["かー"])
        self.assertEqual(pronunciation.generate_phrases("ーがー", 2), ["がー"])

    def test_symbols_are_still_excluded(self):
        self.assertEqual(pronunciation.generate_phrases("きゃ・く", 2), ["きゃ"])
        self.assertTrue(pronunciation.is_valid_phrase("きゃっ"))
        self.assertFalse(pronunciation.is_valid_phrase("きゃ!"))


class PhrasePriorityTest(unittest.TestCase):
    def _run_single(self, pronunciation_text):
        songs = [{"songPronunciation": pronunciation_text}]
        result = pronunciation.run_hash_generation_system(songs)
        return result[0]["search_phrases"]

    def test_fewer_small_kana_comes_first(self):
        # 「ゃく」(小書き1) より「くき」(小書き0) が先頭になる
        self.assertEqual(self._run_single("ゃくき"), ["くき", "ゃく"])

    def test_non_small_start_comes_first_on_tie(self):
        # 小書きの数が同じなら、先頭が小書き文字でないものを優先する
        self.assertEqual(
            self._run_single("きゃっく"), ["きゃ", "っく", "ゃっ"]
        )

    def test_priority_key_ordering(self):
        phrases = ["ゃっ", "ゃく", "きゃ", "くき"]
        self.assertEqual(
            sorted(phrases, key=pronunciation.phrase_priority_key),
            ["くき", "きゃ", "ゃく", "ゃっ"],
        )


if __name__ == "__main__":
    unittest.main()
