"""difficulty_resolve の単体テスト。

実行: python3 -m unittest test_difficulty_resolve
（result-calc コンテナには同梱されるが、通常起動では使われない）
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import difficulty_resolve as dr
from difficulty_resolve import (
    ASSETS_DIR_ENV,
    assets_dir,
    derive_difficulty_by_total_notes,
    load_level_map,
    load_total_notes_map,
    resolve_difficulties,
)

TITLE = "テスト曲"
# Calc. ケース: MASTER 合計 1295 / EXPERT 合計 1126
TOTAL_MAP = {
    TITLE: {
        "EASY": 300,
        "NORMAL": 500,
        "HARD": 800,
        "EXPERT": 1126,
        "MASTER": 1295,
    }
}


class DeriveByTotalNotesTest(unittest.TestCase):
    def test_calc_case_master_and_expert(self):
        self.assertEqual(
            derive_difficulty_by_total_notes(TITLE, 1295, TOTAL_MAP), "MASTER")
        self.assertEqual(
            derive_difficulty_by_total_notes(TITLE, 1126, TOTAL_MAP), "EXPERT")

    def test_disconnected_zero_is_none(self):
        self.assertIsNone(derive_difficulty_by_total_notes(TITLE, 0, TOTAL_MAP))

    def test_unknown_total_is_none(self):
        self.assertIsNone(
            derive_difficulty_by_total_notes(TITLE, 999, TOTAL_MAP))

    def test_unknown_title_is_none(self):
        self.assertIsNone(
            derive_difficulty_by_total_notes("無い曲", 1295, TOTAL_MAP))
        self.assertIsNone(
            derive_difficulty_by_total_notes(None, 1295, TOTAL_MAP))

    def test_ambiguous_total_is_none(self):
        # 同じ総ノーツ数の難易度が2つある曲では一意に決まらない
        ambiguous = {TITLE: {"EXPERT": 1000, "MASTER": 1000}}
        self.assertIsNone(
            derive_difficulty_by_total_notes(TITLE, 1000, ambiguous))


class ResolveDifficultiesTest(unittest.TestCase):
    def test_multi_pentatonic_case(self):
        # ペンタトニック実例（2388x1668 マルチ5人）: MASTER 合計1103 /
        # EXPERT 合計733。曲名さえ取れれば判定合計から全員付く
        total_map = {TITLE: {"EXPERT": 733, "MASTER": 1103}}
        result = resolve_difficulties(
            TITLE, [1103, 1103, 733, 1103, 733], total_map,
            is_multi=True, label_difficulty="MASTER")
        self.assertEqual(
            result, ["MASTER", "MASTER", "EXPERT", "MASTER", "EXPERT"])

    def test_multi_calc_case_with_disconnected(self):
        # MASTER / EXPERT 混在＋切断（合計0）。上部ラベルは全員に
        # コピーせず、プレイヤーごとに逆引きする
        result = resolve_difficulties(
            TITLE, [1295, 1126, 0], TOTAL_MAP,
            is_multi=True, label_difficulty="MASTER")
        self.assertEqual(result, ["MASTER", "EXPERT", None])

    def test_multi_unresolvable_and_error_row_are_none(self):
        # 逆引き不能（999）と認識失敗行（None）はどちらも None
        result = resolve_difficulties(
            TITLE, [1295, 999, None], TOTAL_MAP,
            is_multi=True, label_difficulty="MASTER")
        self.assertEqual(result, ["MASTER", None, None])

    def test_multi_without_title_is_all_none(self):
        result = resolve_difficulties(
            None, [1295, 1126], TOTAL_MAP,
            is_multi=True, label_difficulty="MASTER")
        self.assertEqual(result, [None, None])

    def test_single_label_wins_over_total_notes(self):
        # 1人ではラベル OCR を優先（総ノーツ数と食い違っても従来通り）
        result = resolve_difficulties(
            TITLE, [1126], TOTAL_MAP,
            is_multi=False, label_difficulty="MASTER")
        self.assertEqual(result, ["MASTER"])

    def test_single_without_label_derives_by_total_notes(self):
        result = resolve_difficulties(
            TITLE, [1126], TOTAL_MAP,
            is_multi=False, label_difficulty=None)
        self.assertEqual(result, ["EXPERT"])

    def test_single_unresolvable_is_none(self):
        result = resolve_difficulties(
            TITLE, [999], TOTAL_MAP,
            is_multi=False, label_difficulty=None)
        self.assertEqual(result, [None])


def write_master_fixture(directory):
    """musics.json / musicDifficulties.json の最小フィクスチャを書く。"""
    with open(os.path.join(directory, "musics.json"), "w",
              encoding="utf-8") as f:
        json.dump([{"id": 1, "title": TITLE}], f, ensure_ascii=False)
    with open(os.path.join(directory, "musicDifficulties.json"), "w",
              encoding="utf-8") as f:
        json.dump([
            {"musicId": 1, "musicDifficulty": "expert",
             "playLevel": 28, "totalNoteCount": 1126},
            {"musicId": 1, "musicDifficulty": "master",
             "playLevel": 32, "isPlus": True, "totalNoteCount": 1295},
            {"musicId": 1, "musicDifficulty": "append",
             "playLevel": 31, "totalNoteCount": 1495},
            # 曲名が引けない行は無視される
            {"musicId": 999, "musicDifficulty": "master",
             "playLevel": 30, "totalNoteCount": 1000},
        ], f)


class MasterDataLoadTest(unittest.TestCase):
    def test_load_maps_from_fixture_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_master_fixture(tmp)
            self.assertEqual(
                load_total_notes_map(tmp),
                {TITLE: {"EXPERT": 1126, "MASTER": 1295, "APPEND": 1495}})
            # isPlus の MASTER だけ「32+」文字列になる
            self.assertEqual(
                load_level_map(tmp),
                {(TITLE, "EXPERT"): 28, (TITLE, "MASTER"): "32+",
                 (TITLE, "APPEND"): 31})

    def test_missing_master_data_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_total_notes_map(tmp), {})
            self.assertEqual(load_level_map(tmp), {})

    def test_assets_dir_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_master_fixture(tmp)
            with mock.patch.dict(os.environ, {ASSETS_DIR_ENV: tmp}):
                self.assertEqual(assets_dir(), tmp)
                self.assertEqual(
                    load_level_map()[(TITLE, "MASTER")], "32+")


if __name__ == "__main__":
    unittest.main()


class CustomChartSuspectedTest(unittest.TestCase):
    MAP = {"アンチユー": {"EXPERT": 900, "MASTER": 1100}}

    def test_difficulty_not_in_master(self):
        self.assertTrue(dr.custom_chart_suspected(
            "アンチユー", "APPEND", 1042, self.MAP))

    def test_total_mismatch(self):
        self.assertTrue(dr.custom_chart_suspected(
            "アンチユー", "MASTER", 1042, self.MAP))

    def test_official_chart(self):
        self.assertFalse(dr.custom_chart_suspected(
            "アンチユー", "MASTER", 1100, self.MAP))

    def test_unknown_difficulty_multi(self):
        self.assertTrue(dr.custom_chart_suspected(
            "アンチユー", None, 1042, self.MAP))
        self.assertFalse(dr.custom_chart_suspected(
            "アンチユー", None, 1100, self.MAP))

    def test_no_material_no_suspicion(self):
        self.assertFalse(dr.custom_chart_suspected(None, "APPEND", 1042, self.MAP))
        self.assertFalse(dr.custom_chart_suspected("アンチユー", "APPEND", 0, self.MAP))
        self.assertFalse(dr.custom_chart_suspected("未知の曲", "APPEND", 1042, self.MAP))


class SelectLabelDifficultyTest(unittest.TestCase):
    def test_primary_wins(self):
        self.assertEqual(dr.select_label_difficulty(
            "master", [{"difficulty": "EXPERT", "confidence": 0.99}]),
            "MASTER")

    def test_candidate_fallback_when_primary_missing(self):
        self.assertEqual(dr.select_label_difficulty(None, [
            {"difficulty": "EXPERT", "confidence": 0.7},
            {"difficulty": "MASTER", "confidence": 0.9},
        ]), "MASTER")

    def test_ambiguous_candidates_are_none(self):
        self.assertIsNone(dr.select_label_difficulty(None, [
            {"difficulty": "EXPERT", "confidence": 0.90},
            {"difficulty": "MASTER", "confidence": 0.88},
        ]))

    def test_invalid_candidates_are_none(self):
        self.assertIsNone(dr.select_label_difficulty(None, [
            {"difficulty": "UNKNOWN", "confidence": 0.99},
        ]))
