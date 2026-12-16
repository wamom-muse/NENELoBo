"""migrate_multi_difficulty.py の単体テスト。

フィクスチャで dry-run -> execute -> 再実行（冪等・変更なし）を実測する。
Calc. ケース（MASTER 合計1295 / EXPERT 合計1126 / 切断0、旧ラベル
複数人）を含む。

実行: python3 -m unittest test_migrate_multi_difficulty -v
"""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import migrate_multi_difficulty


def counts(total):
    # 合計が total になる判定カウント（内訳は適当）
    if total == 0:
        return {"perfect": 0, "great": 0, "good": 0, "bad": 0, "miss": 0}
    return {"perfect": total - 15, "great": 10, "good": 2, "bad": 1,
            "miss": 2}


class MigrateMultiDifficultyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="migrate-multi-"))
        self.images = self.root / "labeling" / "images"
        self.states = self.root / "card-states"
        self.assets = self.root / "assets"
        for d in (self.images, self.states, self.assets):
            d.mkdir(parents=True)
        self.db_path = self.root / "dashboard.db"
        self.lines = []
        self.write_master()
        self.write_fixtures()

    def write_master(self):
        (self.assets / "musics.json").write_text(json.dumps([
            {"id": 1, "title": "Calc."},
            {"id": 2, "title": "曖昧曲"},
        ], ensure_ascii=False), encoding="utf-8")
        (self.assets / "musicDifficulties.json").write_text(json.dumps([
            {"musicId": 1, "musicDifficulty": "hard",
             "playLevel": 25, "totalNoteCount": 800},
            {"musicId": 1, "musicDifficulty": "expert",
             "playLevel": 29, "totalNoteCount": 1126},
            {"musicId": 1, "musicDifficulty": "master",
             "playLevel": 32, "totalNoteCount": 1295},
            {"musicId": 1, "musicDifficulty": "append",
             "playLevel": 33, "totalNoteCount": 1400},
            # 曖昧曲は MASTER / EXPERT の総ノーツ数が同じ（逆引き不能）
            {"musicId": 2, "musicDifficulty": "expert",
             "playLevel": 28, "totalNoteCount": 1000},
            {"musicId": 2, "musicDifficulty": "master",
             "playLevel": 31, "totalNoteCount": 1000},
        ], ensure_ascii=False), encoding="utf-8")

    def write_json(self, path, data):
        path.write_text(json.dumps(data, ensure_ascii=False),
                        encoding="utf-8")

    def write_fixtures(self):
        # --- ラベル ---
        # Calc. 旧形式複数人: MASTER 1295 / EXPERT 1126 / 切断 0
        self.write_json(self.images / "calc.png.json", {
            "image": "calc.png",
            "song_title": "Calc.",
            "difficulty": "MASTER",
            "level": "32",
            "players": [counts(1295), counts(1126), counts(0)],
            "labeled_at": "2026-12-16T00:00:00+09:00",
            "source": "manual",
        })
        # 旧形式 1 人
        self.write_json(self.images / "single.png.json", {
            "image": "single.png",
            "song_title": "Calc.",
            "difficulty": "EXPERT",
            "level": "29",
            "players": [counts(1126)],
            "source": "manual",
        })
        # 新形式（変更なし）
        self.write_json(self.images / "new.png.json", {
            "image": "new.png",
            "song_title": "Calc.",
            "players": [dict(counts(1295), difficulty="MASTER")],
            "source": "manual",
        })
        # 逆引き不能（曖昧 + 一致なし）
        self.write_json(self.images / "amb.png.json", {
            "image": "amb.png",
            "song_title": "曖昧曲",
            "difficulty": "MASTER",
            "level": "31",
            "players": [counts(1000), counts(999)],
            "source": "manual",
        })
        # 新形式ラベル + 旧形式の埋め込み予測（song_level 入り）
        self.write_json(self.images / "emb.png.json", {
            "image": "emb.png",
            "song_title": "Calc.",
            "players": [dict(counts(1295), difficulty="MASTER")],
            "source": "ocr-confirmed",
            "prediction": {"results": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32)]},
        })
        # --- 予測 ---
        # 旧予測マルチ: 全員 MASTER コピー + song_level
        self.write_json(self.images / "calc.png.ocr.json", {
            "results": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
                dict(counts(1126), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
                dict(counts(0), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
            ],
            "discord": {"format": "team-card", "channel_id": "ch1",
                        "message_id": "m1"},
        })
        # 旧予測 1 人: 難易度維持、song_level 除去
        self.write_json(self.images / "single.png.ocr.json", {
            "results": [dict(counts(1126), song_title="Calc.",
                             song_difficulty="EXPERT", song_level=29)],
        })
        # 新予測（変更なし）
        self.write_json(self.images / "new.png.ocr.json", {
            "results": [dict(counts(1295), song_title="Calc.",
                             song_difficulty="MASTER")],
        })
        # 読めない JSON / ラベルでない JSON はスキップ
        (self.images / "broken.png.json").write_text(
            "{not json", encoding="utf-8")
        self.write_json(self.images / "other.json", {"foo": 1})

        # --- カード状態 ---
        self.write_json(self.states / "team1.json", {
            "type": "team", "rate_mode": "100", "channel_id": "ch1",
            "players": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32, name="A"),
                dict(counts(1126), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32, name="B"),
                dict(counts(0), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32, name="C"),
            ],
        })
        self.write_json(self.states / "medley1.json", {
            "type": "medley", "rate_mode": "100",
            "players": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER", song_level=32),
                dict(counts(1126), song_title="Calc.",
                     song_difficulty="EXPERT", song_level=29),
            ],
        })
        self.write_json(self.states / "single1.json", {
            "type": "single", "rate_mode": "101",
            "players": [dict(counts(1295), song_title="Calc.",
                             song_difficulty="MASTER", song_level=32)],
        })
        self.write_json(self.states / "new1.json", {
            "type": "team", "rate_mode": "100",
            "players": [
                dict(counts(1295), song_title="Calc.",
                     song_difficulty="MASTER"),
                dict(counts(1126), song_title="Calc.",
                     song_difficulty="EXPERT"),
            ],
        })

        # --- dashboard DB ---
        conn = sqlite3.connect(str(self.db_path))
        with conn:
            conn.execute(
                "CREATE TABLE entry_states ("
                "entry_key TEXT PRIMARY KEY, user_id TEXT NOT NULL, "
                "corrected_json TEXT, updated_at TEXT NOT NULL)")
            rows = [
                ("img:calc.png", {
                    "song_title": "Calc.", "difficulty": "MASTER",
                    "level": 32,
                    "players": [counts(1295), counts(1126), counts(0)],
                }),
                ("img:single.png", {
                    "song_title": "Calc.", "difficulty": "EXPERT",
                    "level": 29, "players": [counts(1126)],
                }),
                ("img:new.png", {
                    "song_title": "Calc.",
                    "players": [dict(counts(1295), difficulty="MASTER")],
                }),
                ("img:none.png", None),
            ]
            for key, corrected in rows:
                conn.execute(
                    "INSERT INTO entry_states VALUES (?, 'u1', ?, 'now')",
                    (key, json.dumps(corrected, ensure_ascii=False)
                     if corrected is not None else None))
        conn.close()

    def snapshot(self):
        result = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and "backup" not in str(path):
                result[str(path.relative_to(self.root))] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
        return result

    def run_migrate(self, **kwargs):
        kwargs.setdefault("state_dir", self.states)
        kwargs.setdefault("dashboard_db", self.db_path)
        kwargs.setdefault("assets_dir", self.assets)
        kwargs.setdefault("out", self.lines.append)
        return migrate_multi_difficulty.run(self.images, **kwargs)

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def corrected(self, key):
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT corrected_json FROM entry_states "
                "WHERE entry_key=?", (key,)).fetchone()
        finally:
            conn.close()
        return json.loads(row[0]) if row and row[0] else None

    def test_dry_run_reports_without_changes(self):
        before = self.snapshot()
        stats = self.run_migrate(execute=False)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(stats["executed"])
        self.assertIsNone(stats["backup_dir"])
        # 対象 15（ラベル5/予測3/状態4/corrected3）、変更あり 11
        self.assertEqual(stats["targets"], 15)
        self.assertEqual(stats["changed"], 11)
        self.assertEqual(stats["unchanged"], 4)
        self.assertEqual(stats["changed_by_kind"], {
            "label": 4, "prediction": 2, "card-state": 3, "corrected": 2})
        # 内訳
        self.assertEqual(stats["single_migrated"], 2)
        self.assertEqual(stats["derived"], 8)
        self.assertEqual(stats["unknown_left"], 6)
        self.assertEqual(stats["level_removed"], 16)
        self.assertEqual(stats["skips"]["JSONが読めない"], 1)
        self.assertEqual(stats["skips"]["ラベルでない（players無し）"], 1)
        output = "\n".join(self.lines)
        self.assertIn("dry-run", output)
        self.assertIn("変更なし: 4 件", output)

    def test_execute_then_idempotent(self):
        stats = self.run_migrate(execute=True)
        self.assertTrue(stats["executed"])
        self.assertEqual(stats["changed"], 11)

        # Calc. ラベル: MASTER / EXPERT / null、トップ difficulty/level 無し
        label = self.read(self.images / "calc.png.json")
        self.assertNotIn("difficulty", label)
        self.assertNotIn("level", label)
        self.assertEqual(
            [p["difficulty"] for p in label["players"]],
            ["MASTER", "EXPERT", None])
        # 1 人ラベル: トップ難易度が移る
        single = self.read(self.images / "single.png.json")
        self.assertEqual(single["players"][0]["difficulty"], "EXPERT")
        self.assertNotIn("level", single)
        # 逆引き不能は null
        amb = self.read(self.images / "amb.png.json")
        self.assertEqual([p["difficulty"] for p in amb["players"]],
                         [None, None])
        # 埋め込み予測の song_level 除去
        emb = self.read(self.images / "emb.png.json")
        self.assertNotIn("song_level", emb["prediction"]["results"][0])
        # 予測マルチ: 個別逆引き + song_level 除去、discord 記録は維持
        pred = self.read(self.images / "calc.png.ocr.json")
        self.assertEqual(
            [r["song_difficulty"] for r in pred["results"]],
            ["MASTER", "EXPERT", None])
        for row in pred["results"]:
            self.assertNotIn("song_level", row)
        self.assertEqual(pred["discord"]["format"], "team-card")
        # 予測 1 人: 難易度維持
        pred_single = self.read(self.images / "single.png.ocr.json")
        self.assertEqual(pred_single["results"][0]["song_difficulty"],
                         "EXPERT")
        self.assertNotIn("song_level", pred_single["results"][0])
        # カード状態 team: 個別逆引き、名前・付帯情報は維持
        team = self.read(self.states / "team1.json")
        self.assertEqual(
            [p["song_difficulty"] for p in team["players"]],
            ["MASTER", "EXPERT", None])
        self.assertEqual([p["name"] for p in team["players"]],
                         ["A", "B", "C"])
        self.assertEqual(team["channel_id"], "ch1")
        for player in team["players"]:
            self.assertNotIn("song_level", player)
        # medley / single は song_level 除去のみ
        medley = self.read(self.states / "medley1.json")
        self.assertEqual(
            [p["song_difficulty"] for p in medley["players"]],
            ["MASTER", "EXPERT"])
        self.assertNotIn(
            "song_level", self.read(self.states / "single1.json")
            ["players"][0])
        # corrected_json
        corrected = self.corrected("img:calc.png")
        self.assertNotIn("difficulty", corrected)
        self.assertNotIn("level", corrected)
        self.assertEqual(
            [p["difficulty"] for p in corrected["players"]],
            ["MASTER", "EXPERT", None])
        corrected_single = self.corrected("img:single.png")
        self.assertEqual(
            corrected_single["players"][0]["difficulty"], "EXPERT")

        # バックアップ: 変更対象の旧内容が残っている
        backup_dir = Path(stats["backup_dir"])
        self.assertTrue(backup_dir.is_dir())
        old_label = self.read(backup_dir / "images" / "calc.png.json")
        self.assertEqual(old_label["difficulty"], "MASTER")
        self.assertEqual(old_label["level"], "32")
        self.assertTrue((backup_dir / "card-states" / "team1.json").exists())
        self.assertTrue((backup_dir / "dashboard.db").exists())
        # 変更なしファイルはバックアップしない
        self.assertFalse((backup_dir / "images" / "new.png.json").exists())

        # 再実行: 冪等（変更なし、新しいバックアップも作らない）
        after_first = self.snapshot()
        stats2 = self.run_migrate(execute=True)
        self.assertEqual(stats2["changed"], 0)
        self.assertEqual(stats2["unchanged"], stats2["targets"])
        self.assertIsNone(stats2["backup_dir"])
        self.assertEqual(self.snapshot(), after_first)
        # dry-run でも変更なし
        stats3 = self.run_migrate(execute=False)
        self.assertEqual(stats3["changed"], 0)

    def test_without_dashboard_db(self):
        stats = migrate_multi_difficulty.run(
            self.images, state_dir=self.states,
            assets_dir=self.assets, out=self.lines.append)
        self.assertEqual(stats["targets"], 12)
        self.assertNotIn("corrected", stats["changed_by_kind"])

    def test_missing_master_warns_and_nulls(self):
        stats = migrate_multi_difficulty.run(
            self.images, state_dir=self.states,
            assets_dir=self.root / "no-assets", out=self.lines.append)
        self.assertEqual(stats["derived"], 0)
        self.assertIn("警告: マスターデータを読めませんでした",
                      "\n".join(self.lines))

    def test_main_dry_run(self):
        code = migrate_multi_difficulty.main([
            "--dir", str(self.images),
            "--state-dir", str(self.states),
            "--dashboard-db", str(self.db_path),
            "--assets-dir", str(self.assets),
        ])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
