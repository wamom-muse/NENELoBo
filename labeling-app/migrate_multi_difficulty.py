#!/usr/bin/env python3
"""保存済みデータを「難易度はプレイヤーごと・レベル保存廃止」形式へ移行する。

対象:
- labeling 画像ディレクトリのラベル JSON（<画像名>.json）:
  旧形式 {song_title, difficulty, level, players} を
  {song_title, players: [{difficulty, ...}]} へ。1 人はトップ難易度を
  そのプレイヤーへ移し、複数人はトップ難易度を配らず判定合計が
  マスターデータの総ノーツ数と一意に一致した人だけ埋めて残りは null。
  level は削除。埋め込まれた prediction も同じ規則で揃える。
- 予測（<画像名>.ocr.json）: results[] から song_level を除去。
  マルチで全員に同じ難易度がコピーされている旧予測は、判定合計から
  個別に逆引きし直す（切断者=合計0は null）。1 人は難易度維持。
- カード状態（card-states/*.json）: players[] から song_level を除去。
  team で難易度が全員同一コピーの場合は判定合計から個別逆引き。
- dashboard DB の entry_states.corrected_json（--dashboard-db 指定時のみ）:
  旧形式 {song_title, difficulty, level, players} を新形式へ。

既定は dry-run で、対象件数と内訳（1人移行 / マルチ逆引き成功 /
不明残し / level削除 / 変更なし）だけを表示し、ファイルは変更しない。
--execute で書き換える。書き換え前に、変更対象ファイルのコピーを
タイムスタンプ付きバックアップディレクトリへ取る（既定は画像
ディレクトリの親配下 migrate-multi-difficulty-backup-<日時>/。
dashboard DB は sqlite のバックアップ機能でコピーする）。
新形式のデータは変更なしとして扱うため、再実行しても冪等。

マスターデータ（musics.json / musicDifficulties.json）は --assets-dir、
無ければ環境変数 MUSICS_JSON / MUSIC_DIFFICULTIES_JSON / ASSETS_DIR、
最後に既定 /app/assets から読む。読めない場合は逆引きがすべて
不明（null）になるので警告を出す。

使い方（labeling-app コンテナ内）:
    python migrate_multi_difficulty.py            # dry-run
    python migrate_multi_difficulty.py --execute \\
        --dashboard-db /app/data/dashboard/dashboard.db
"""
import argparse
import json
import os
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import label_format

JST = timezone(timedelta(hours=9))

DEFAULT_DIR = Path(
    os.environ.get(
        "LABELING_IMAGES_DIR",
        str(Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
            / "images"),
    )
)
DEFAULT_STATE_DIR = Path(
    os.environ.get("CARD_STATE_DIR", "/app/data/card-states"))

# 内訳カウンタの表示名（label_format の stats キー -> 表示）
_STAT_LABELS = (
    ("single_migrated", "1人移行（トップ難易度を移した人数）"),
    ("derived", "マルチ逆引き成功（人数）"),
    ("unknown_left", "不明残し（nullのままの人数）"),
    ("level_removed", "level削除（件数）"),
)


class Target:
    """移行対象 1 件。kind は label / prediction / card-state / corrected。"""

    def __init__(self, kind, name, before, after, stats, path=None,
                 entry_key=None):
        self.kind = kind
        self.name = name
        self.before = before
        self.after = after
        self.stats = stats
        self.path = path
        self.entry_key = entry_key

    @property
    def changed(self):
        return self.before != self.after


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def collect(images_dir, state_dir, dashboard_db, total_notes_map):
    """対象とスキップを仕分ける。(targets, skips) を返す。"""
    targets = []
    skips = Counter()
    images_dir = Path(images_dir)

    if images_dir.is_dir():
        for path in sorted(images_dir.glob("*.json")):
            is_prediction = path.name.endswith(".ocr.json")
            try:
                data = _load_json(path)
            except Exception:
                skips["JSONが読めない"] += 1
                continue
            if not isinstance(data, dict):
                skips["JSONが読めない"] += 1
                continue
            if is_prediction:
                if not isinstance(data.get("results"), list):
                    skips["予測でない（results無し）"] += 1
                    continue
                after, stats = label_format.convert_prediction(
                    data, total_notes_map)
                targets.append(Target(
                    "prediction", path.name, data, after, stats, path=path))
            else:
                if not isinstance(data.get("players"), list):
                    skips["ラベルでない（players無し）"] += 1
                    continue
                after, stats = label_format.convert_label(
                    data, total_notes_map)
                targets.append(Target(
                    "label", path.name, data, after, stats, path=path))
    else:
        skips["画像ディレクトリが無い"] += 1

    state_dir = Path(state_dir) if state_dir else None
    if state_dir is not None and state_dir.is_dir():
        for path in sorted(state_dir.glob("*.json")):
            try:
                data = _load_json(path)
            except Exception:
                skips["JSONが読めない"] += 1
                continue
            if not isinstance(data, dict) \
                    or not isinstance(data.get("players"), list):
                skips["カード状態でない（players無し）"] += 1
                continue
            after, stats = label_format.convert_card_state(
                data, total_notes_map)
            targets.append(Target(
                "card-state", path.name, data, after, stats, path=path))

    if dashboard_db:
        targets.extend(_collect_corrected(dashboard_db, total_notes_map,
                                          skips))
    return targets, skips


def _collect_corrected(dashboard_db, total_notes_map, skips):
    targets = []
    conn = sqlite3.connect(f"file:{dashboard_db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT entry_key, corrected_json FROM entry_states "
            "WHERE corrected_json IS NOT NULL ORDER BY entry_key"
        ).fetchall()
    except sqlite3.Error:
        skips["dashboard DBが読めない"] += 1
        return targets
    finally:
        conn.close()
    for entry_key, corrected_json in rows:
        try:
            data = json.loads(corrected_json)
        except (TypeError, ValueError):
            skips["corrected_jsonが読めない"] += 1
            continue
        if not isinstance(data, dict) \
                or not isinstance(data.get("players"), list):
            skips["correctedでない（players無し）"] += 1
            continue
        after, stats = label_format.convert_corrected(data, total_notes_map)
        targets.append(Target(
            "corrected", f"corrected:{entry_key}", data, after, stats,
            entry_key=entry_key))
    return targets


def _default_backup_dir(images_dir, now):
    stamp = now.strftime("%Y%m%d-%H%M%S")
    return Path(images_dir).parent / f"migrate-multi-difficulty-backup-{stamp}"


def _backup(changed, images_dir, state_dir, dashboard_db, backup_dir):
    """変更対象の現状をバックアップする。失敗したら例外で止める。"""
    backup_dir = Path(backup_dir)
    file_targets = [t for t in changed if t.path is not None]
    for target in file_targets:
        if target.kind == "card-state":
            rel = Path("card-states") / target.path.name
        else:
            rel = Path("images") / target.path.name
        dest = backup_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target.path, dest)
    if dashboard_db and any(t.kind == "corrected" for t in changed):
        backup_dir.mkdir(parents=True, exist_ok=True)
        dest = backup_dir / Path(dashboard_db).name
        src = sqlite3.connect(f"file:{dashboard_db}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    return backup_dir


def _apply(changed, dashboard_db):
    for target in changed:
        if target.path is not None:
            with open(target.path, "w", encoding="utf-8") as fh:
                json.dump(target.after, fh, ensure_ascii=False, indent=2)
    corrected = [t for t in changed if t.kind == "corrected"]
    if corrected:
        conn = sqlite3.connect(str(dashboard_db))
        try:
            with conn:
                for target in corrected:
                    conn.execute(
                        "UPDATE entry_states SET corrected_json=? "
                        "WHERE entry_key=?",
                        (json.dumps(target.after, ensure_ascii=False),
                         target.entry_key))
        finally:
            conn.close()


def run(images_dir, state_dir=None, dashboard_db=None, assets_dir=None,
        execute=False, backup_dir=None, now=None, out=print):
    """移行（既定 dry-run）を実行し、集計 dict を返す。"""
    now = now or datetime.now(JST)
    if state_dir is None:
        state_dir = DEFAULT_STATE_DIR
    musics_path, diffs_path = label_format.master_paths(assets_dir)
    total_notes_map = label_format.load_total_notes_map(
        musics_path, diffs_path)

    targets, skips = collect(
        images_dir, state_dir, dashboard_db, total_notes_map)
    changed = [t for t in targets if t.changed]
    unchanged = [t for t in targets if not t.changed]

    mode = "実行" if execute else "dry-run"
    out(f"== マルチ難易度移行（{mode}） ==")
    out(f"画像ディレクトリ: {images_dir}")
    out(f"カード状態ディレクトリ: {state_dir}")
    if not Path(state_dir).is_dir():
        out("警告: カード状態ディレクトリが無いため、カード状態は"
            "対象外になります。")
    if dashboard_db:
        out(f"dashboard DB: {dashboard_db}")
    if total_notes_map:
        out(f"マスターデータ: {musics_path} / {diffs_path}"
            f"（{len(total_notes_map)} 曲）")
    else:
        out(f"警告: マスターデータを読めませんでした"
            f"（{musics_path} / {diffs_path}）。"
            "マルチの逆引きはすべて不明（null）になります。")
    kind_counts = Counter(t.kind for t in targets)
    changed_counts = Counter(t.kind for t in changed)
    out(f"対象: {len(targets)} 件"
        f"（ラベル {kind_counts['label']} / 予測 {kind_counts['prediction']}"
        f" / カード状態 {kind_counts['card-state']}"
        f" / corrected {kind_counts['corrected']}）")
    out(f"変更あり: {len(changed)} 件"
        f"（ラベル {changed_counts['label']}"
        f" / 予測 {changed_counts['prediction']}"
        f" / カード状態 {changed_counts['card-state']}"
        f" / corrected {changed_counts['corrected']}）")
    out(f"変更なし: {len(unchanged)} 件")
    totals = Counter()
    for target in changed:
        totals.update(target.stats)
    for key, label in _STAT_LABELS:
        out(f"内訳: {label}: {totals[key]}")
    for reason, count in sorted(skips.items()):
        out(f"スキップ: {reason}: {count} 件")
    for target in changed:
        out(f"  {target.kind}: {target.name}")

    stats = {
        "targets": len(targets),
        "changed": len(changed),
        "unchanged": len(unchanged),
        "changed_by_kind": dict(changed_counts),
        "single_migrated": totals["single_migrated"],
        "derived": totals["derived"],
        "unknown_left": totals["unknown_left"],
        "level_removed": totals["level_removed"],
        "skips": dict(skips),
        "backup_dir": None,
        "executed": False,
    }
    if not execute:
        out("dry-run のため変更していません。"
            "実行するには --execute を付けてください。")
        return stats
    if not changed:
        out("変更対象が無いため、何もしていません。")
        stats["executed"] = True
        return stats

    if backup_dir is None:
        backup_dir = _default_backup_dir(images_dir, now)
        # 同じ秒に再実行しても前回のバックアップを上書きしない
        suffix = 2
        while Path(backup_dir).exists() and any(Path(backup_dir).iterdir()):
            backup_dir = Path(
                f"{_default_backup_dir(images_dir, now)}-{suffix}")
            suffix += 1
    backup_path = _backup(
        changed, images_dir, state_dir, dashboard_db, backup_dir)
    out(f"バックアップ: {backup_path}")
    _apply(changed, dashboard_db)
    out(f"結果: {len(changed)} 件を書き換えました。")
    stats["backup_dir"] = str(backup_path)
    stats["executed"] = True
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="保存済みデータを難易度プレイヤー別・レベル保存廃止の"
                    "形式へ移行する（既定は dry-run）")
    parser.add_argument("--execute", action="store_true",
                        help="実際に書き換える（付けないと dry-run）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR),
                        help="labeling 画像ディレクトリ"
                             "（既定: data/labeling/images）")
    parser.add_argument("--state-dir", default=None,
                        help="カード状態ディレクトリ"
                             "（既定: data/card-states）")
    parser.add_argument("--dashboard-db", default=None,
                        help="dashboard DB のパス"
                             "（指定時のみ corrected_json も移行）")
    parser.add_argument("--assets-dir", default=None,
                        help="マスターデータのディレクトリ（既定: /app/assets、"
                             "環境変数 MUSICS_JSON / MUSIC_DIFFICULTIES_JSON"
                             " / ASSETS_DIR でも指定可）")
    parser.add_argument("--backup-dir", default=None,
                        help="バックアップ先（既定: 画像ディレクトリの親配下"
                             " migrate-multi-difficulty-backup-<日時>）")
    args = parser.parse_args(argv)
    run(
        args.dir,
        state_dir=args.state_dir,
        dashboard_db=args.dashboard_db,
        assets_dir=args.assets_dir,
        execute=args.execute,
        backup_dir=args.backup_dir,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
