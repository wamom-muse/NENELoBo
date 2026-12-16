"""evaluation.py / evaluate.py の単体テスト（難易度はプレイヤー単位）。

実行: python3 -m unittest test_evaluation -v
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import evaluate
from evaluation import evaluate_pairs, load_pairs

COUNTS = {"perfect": 100, "great": 2, "good": 1, "bad": 0, "miss": 1}


def pair(label_players, pred_rows, title="曲"):
    return {
        "image": "a.png",
        "label": {"song_title": title, "players": label_players},
        "prediction": {"results": pred_rows},
    }


class EvaluationTest(unittest.TestCase):
    def test_difficulty_per_player_with_unknown_truth(self):
        # 真値 [MASTER, EXPERT, null] / 予測 [MASTER, null, MASTER]
        # -> 分母は真値判明の2人、一致1人、予測null1人、真値不明1人
        m = evaluate_pairs([pair(
            [dict(COUNTS, difficulty="MASTER"),
             dict(COUNTS, difficulty="EXPERT"),
             dict(COUNTS, difficulty=None)],
            [dict(COUNTS, song_title="曲", song_difficulty="MASTER"),
             dict(COUNTS, song_title="曲", song_difficulty=None),
             dict(COUNTS, song_title="曲", song_difficulty="MASTER")],
        )])
        d = m["difficulty"]
        self.assertEqual((d["match"], d["total"]), (1, 2))
        self.assertEqual(d["rate"], 0.5)
        self.assertEqual(d["null_predictions"], 1)
        self.assertEqual(d["unknown_truth"], 1)
        self.assertEqual(d["coverage"]["match"], 2)
        self.assertEqual(d["coverage"]["total"], 3)
        self.assertEqual(d["coverage"]["rate"], round(2 / 3, 4))
        # 難易度が1人でも違えば完全一致ではない
        self.assertEqual(m["images_full_match"]["match"], 0)
        players = m["details"][0]["difficulty"]["players"]
        self.assertEqual([p["ok"] for p in players], [True, False, None])

    def test_unknown_truth_does_not_block_full_match(self):
        m = evaluate_pairs([pair(
            [dict(COUNTS, difficulty="MASTER"),
             dict(COUNTS, difficulty=None)],
            [dict(COUNTS, song_title="曲", song_difficulty="MASTER"),
             dict(COUNTS, song_title="曲", song_difficulty=None)],
        )])
        self.assertEqual(m["difficulty"]["rate"], 1.0)
        self.assertEqual(m["images_full_match"]["match"], 1)

    def test_old_single_label_top_difficulty(self):
        p = pair([dict(COUNTS)],
                 [dict(COUNTS, song_title="曲", song_difficulty="MASTER")])
        p["label"]["difficulty"] = "MASTER"
        p["label"]["level"] = "32"
        m = evaluate_pairs([p])
        self.assertEqual(m["difficulty"]["match"], 1)
        self.assertEqual(m["difficulty"]["total"], 1)

    def test_old_multi_label_without_master_is_unknown(self):
        # マスター無しでは旧形式複数人の真値難易度は不明（分母から外す）
        p = pair([dict(COUNTS), dict(COUNTS)],
                 [dict(COUNTS, song_title="曲", song_difficulty="MASTER"),
                  dict(COUNTS, song_title="曲", song_difficulty="MASTER")])
        p["label"]["difficulty"] = "MASTER"
        m = evaluate_pairs([p])
        d = m["difficulty"]
        self.assertEqual(d["total"], 0)
        self.assertIsNone(d["rate"])
        self.assertEqual(d["unknown_truth"], 2)
        self.assertEqual(d["coverage"]["rate"], 0.0)

    def test_load_pairs_normalizes_with_master(self):
        images = Path(tempfile.mkdtemp(prefix="eval-images-"))
        (images / "a.png").write_bytes(b"png")
        # Calc. 旧ラベル複数人 + 旧予測コピー
        (images / "a.png.json").write_text(json.dumps({
            "song_title": "Calc.", "difficulty": "MASTER", "level": "32",
            "players": [
                {"perfect": 1280, "great": 10, "good": 2, "bad": 1,
                 "miss": 2},
                {"perfect": 1110, "great": 10, "good": 2, "bad": 1,
                 "miss": 3},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        (images / "a.png.ocr.json").write_text(json.dumps({
            "results": [
                {"perfect": 1280, "great": 10, "good": 2, "bad": 1,
                 "miss": 2, "song_title": "Calc.",
                 "song_difficulty": "MASTER", "song_level": 32},
                {"perfect": 1110, "great": 10, "good": 2, "bad": 1,
                 "miss": 3, "song_title": "Calc.",
                 "song_difficulty": "MASTER", "song_level": 32},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        total_map = {"Calc.": {"MASTER": 1295, "EXPERT": 1126}}
        pairs = load_pairs(images, total_map)
        m = evaluate_pairs(pairs)
        # 真値も予測も MASTER / EXPERT に逆引きされ、両方一致
        self.assertEqual(m["difficulty"]["match"], 2)
        self.assertEqual(m["difficulty"]["total"], 2)
        self.assertEqual(m["images_full_match"]["match"], 1)

    def test_print_report_shows_coverage(self):
        m = evaluate_pairs([pair(
            [dict(COUNTS, difficulty="MASTER"),
             dict(COUNTS, difficulty=None)],
            [dict(COUNTS, song_title="曲", song_difficulty=None),
             dict(COUNTS, song_title="曲", song_difficulty="MASTER")],
        )])
        out = io.StringIO()
        with redirect_stdout(out):
            evaluate.print_report(m, "テスト")
        text = out.getvalue()
        self.assertIn("カバー率", text)
        self.assertIn("真値不明: 1人", text)
        self.assertIn("P1 難易度 pred=None truth='MASTER'", text)


if __name__ == "__main__":
    unittest.main()
