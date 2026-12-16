#!/usr/bin/env python3
"""記録済みの認識結果メッセージを一括で画像カードに差し替える。

data/labeling/images 配下の .ocr.json に discord.channel_id / message_id が
記録されているメッセージが対象:
- format が "single" / "single-embed": ラベルがあればラベル内容、
  無ければ予測内容でカード化する
- format が "failed": ラベルがある場合のみカード化（無ければスキップ）
- format が "single-card": 既定でスキップ（--force で再描画）
メッセージIDが記録されていない投稿（チーム・メドレー含む）は対象外。

既定は dry-run で、対象件数・スキップ集計・対象一覧だけを表示し、
Discord API も描画 API も呼ばない。実際に編集するには --execute を付ける。
成功した記録は .ocr.json の discord.format を "single-card" に更新するので、
二重実行しても移行済みはスキップされる。

使い方（labeling-app コンテナ内）:
    python migrate_cards.py            # dry-run
    python migrate_cards.py --execute  # 実際に差し替える
"""
import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

import discord_edit
import label_format

DEFAULT_DIR = Path(
    os.environ.get(
        "LABELING_IMAGES_DIR",
        str(Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
            / "images"),
    )
)

TARGET_FORMATS = ("single", "single-embed")


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _extract(prediction, label):
    """カード化に使う (counts, song_title, difficulty, source)。

    使えるデータが無ければ None。旧形式ラベル（トップ difficulty/level）
    も読める（複数人は判定合計から逆引き、できなければ None）。
    カード payload に song_level は含めない。
    """
    if label is not None:
        normalized = label_format.normalize_label(
            label, label_format.default_total_notes_map())
        rows = normalized.get("players") or []
        if not rows or not isinstance(rows[0], dict):
            return None
        return (
            rows[0],
            normalized.get("song_title"),
            rows[0].get("difficulty"),
            "label",
        )
    rows = prediction.get("results") or []
    if not rows or not isinstance(rows[0], dict):
        return None
    r0 = rows[0]
    return (
        r0,
        r0.get("song_title"),
        r0.get("song_difficulty"),
        "prediction",
    )


def collect(images_dir, force=False):
    """対象とスキップを仕分ける。(targets, skips) を返す。

    targets: dict のリスト（path / name / prediction / label / format /
    counts / song_title / difficulty / source）
    skips: スキップ理由 -> 件数 の Counter
    """
    targets = []
    skips = Counter()
    for ocr_path in sorted(Path(images_dir).glob("*.ocr.json")):
        name = ocr_path.name[: -len(".ocr.json")]
        try:
            prediction = _load_json(ocr_path)
        except Exception:
            skips["ocr.jsonが読めない"] += 1
            continue
        if not isinstance(prediction, dict):
            skips["ocr.jsonが読めない"] += 1
            continue
        discord_info = prediction.get("discord")
        if isinstance(discord_info, dict) \
                and discord_info.get("format") == "released":
            # 掃除スクリプトでメッセージIDを手放し済み
            skips["手放し済み"] += 1
            continue
        if (
            not isinstance(discord_info, dict)
            or not discord_info.get("channel_id")
            or not discord_info.get("message_id")
        ):
            skips["メッセージID未記録"] += 1
            continue
        fmt = discord_info.get("format")
        if fmt == "single-card" and not force:
            skips["カード化済み（single-card）"] += 1
            continue
        if fmt not in TARGET_FORMATS + ("failed", "single-card"):
            skips[f"対象外format（{fmt}）"] += 1
            continue

        label = None
        label_path = Path(images_dir) / (name + ".json")
        if label_path.exists():
            try:
                loaded = _load_json(label_path)
                label = loaded if isinstance(loaded, dict) else None
            except Exception:
                label = None
        if fmt == "failed" and label is None:
            skips["failedでラベル無し"] += 1
            continue
        extracted = _extract(prediction, label)
        if extracted is None:
            skips["使える判定データ無し"] += 1
            continue
        counts, song_title, difficulty, source = extracted
        targets.append(
            {
                "path": ocr_path,
                "name": name,
                "prediction": prediction,
                "label": label,
                "format": fmt,
                "counts": counts,
                "song_title": song_title,
                "difficulty": difficulty,
                "source": source,
            }
        )
    return targets, skips


def _update_format(target):
    """成功した記録の discord.format を single-card に更新する。"""
    prediction = target["prediction"]
    prediction.setdefault("discord", {})["format"] = "single-card"
    with open(target["path"], "w", encoding="utf-8") as fh:
        json.dump(prediction, fh, ensure_ascii=False, indent=2)


def run(images_dir, execute=False, force=False, limit=None, interval=1.0,
        sleep=time.sleep, out=print):
    """一括カード化を実行し、集計 dict を返す。"""
    targets, skips = collect(images_dir, force=force)
    total_targets = len(targets)
    if limit is not None:
        targets = targets[:limit]

    mode = "実行" if execute else "dry-run"
    out(f"== 一括カード化（{mode}）: {images_dir} ==")
    out(f"対象: {total_targets} 件"
        + (f"（--limit で {len(targets)} 件に制限）"
           if limit is not None and len(targets) < total_targets else ""))
    for reason, count in sorted(skips.items()):
        out(f"スキップ: {reason}: {count} 件")
    for t in targets:
        out(f"  {t['name']}  format={t['format']}  "
            f"{'ラベル' if t['source'] == 'label' else '予測'}")

    stats = {
        "targets": total_targets,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "skips": dict(skips),
        "failures": [],
    }
    if not execute:
        out("dry-run のため編集していません。"
            "実行するには --execute を付けてください。")
        return stats
    if not discord_edit.TOKEN:
        out("DISCORD_TOKEN が無いため実行できません。")
        stats["failed"] = len(targets)
        stats["failures"] = [(t["name"], "DISCORD_TOKEN未設定")
                              for t in targets]
        return stats

    for i, t in enumerate(targets):
        if i and interval > 0:
            sleep(interval)
        stats["attempted"] += 1
        discord_info = t["prediction"]["discord"]
        try:
            ok, status = discord_edit.sync_card_message(
                discord_info, t["counts"], t["song_title"],
                t["difficulty"],
            )
        except Exception as e:  # 1件の失敗で全体を止めない
            ok, status = False, f"{type(e).__name__}: {e}"
        if not ok:
            stats["failed"] += 1
            stats["failures"].append((t["name"], status))
            out(f"失敗: {t['name']}: {status}")
            continue
        # 元投稿のリアクションも合わせる（failed→カード化でエラー絵文字を
        # スコア絵文字に替える等）。失敗してもカード化自体は成功扱い。
        original_id = discord_info.get("original_message_id")
        if original_id:
            desired = discord_edit.desired_reactions(
                t["prediction"], t["label"], discord_info)
            if desired is not None:
                r_ok, r_status = discord_edit.sync_reactions(
                    discord_info.get("channel_id"), original_id, desired)
                if not r_ok:
                    out(f"警告: {t['name']}: リアクション同期失敗: {r_status}")
        try:
            _update_format(t)
        except Exception as e:
            out(f"警告: {t['name']}: format更新失敗: {e}")
        stats["succeeded"] += 1
        out(f"完了: {t['name']}")

    out(f"結果: 成功 {stats['succeeded']} 件 / 失敗 {stats['failed']} 件")
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="記録済み認識結果メッセージを一括で画像カードに差し替える"
                    "（既定は dry-run）")
    parser.add_argument("--execute", action="store_true",
                        help="実際に編集する（付けないと dry-run）")
    parser.add_argument("--force", action="store_true",
                        help="カード化済み（single-card）も再描画する")
    parser.add_argument("--limit", type=int, default=None,
                        help="処理する対象の上限件数")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="編集間隔（秒、既定1）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR),
                        help="対象ディレクトリ（既定: data/labeling/images）")
    args = parser.parse_args(argv)
    stats = run(
        args.dir,
        execute=args.execute,
        force=args.force,
        limit=args.limit,
        interval=args.interval,
    )
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
