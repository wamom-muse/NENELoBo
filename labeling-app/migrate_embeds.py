"""記録済みの Discord 認識結果メッセージを Embed 形式へ一括移行する。

bot が .ocr.json に記録した discord 情報（channel_id / message_id / format）を
走査し、旧テキスト形式（"single"）のメッセージを discord_edit.sync_message で
Embed 形式に書き換える。ラベルがあればラベル内容、無ければ予測内容で描く。
"failed" はラベルがある場合だけ移行し、無い場合は失敗文のまま残す。
"single-embed" は移行済みとしてスキップする（--force で再描画）。

メッセージIDが記録されていない投稿（記録開始前・複数人・メドレー）は対象外。

使い方（labeling-app コンテナ内、DISCORD_TOKEN とデータボリュームがある前提）:
    python migrate_embeds.py            # dry-run（対象一覧だけ表示）
    python migrate_embeds.py --execute  # 実際に編集する
"""
import argparse
import json
import os
import time
from pathlib import Path

from discord_edit import sync_message

DEFAULT_DIR = Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling")) / "images"


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def collect_targets(images_dir, force=False):
    """移行対象の (prediction_path, prediction, label) 一覧とスキップ理由の集計を返す。"""
    targets = []
    skipped = {"no_discord_info": 0, "already_embed": 0, "failed_without_label": 0}
    for pred_path in sorted(Path(images_dir).glob("*.ocr.json")):
        prediction = _load_json(pred_path)
        if not isinstance(prediction, dict):
            skipped["no_discord_info"] += 1
            continue
        discord = prediction.get("discord")
        if (
            not isinstance(discord, dict)
            or discord.get("format") not in ("single", "single-embed", "failed")
            or not discord.get("channel_id")
            or not discord.get("message_id")
        ):
            skipped["no_discord_info"] += 1
            continue
        image_name = pred_path.name[: -len(".ocr.json")]
        label = _load_json(Path(images_dir) / (image_name + ".json"))
        if discord.get("format") == "single-embed" and not force:
            skipped["already_embed"] += 1
            continue
        if discord.get("format") == "failed" and not label:
            skipped["failed_without_label"] += 1
            continue
        targets.append((pred_path, prediction, label))
    return targets, skipped


def _mark_migrated(pred_path, prediction):
    """移行済みとして .ocr.json の format を single-embed に更新する。"""
    prediction["discord"]["format"] = "single-embed"
    with open(pred_path, "w", encoding="utf-8") as f:
        json.dump(prediction, f, ensure_ascii=False, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="画像ディレクトリ")
    parser.add_argument("--execute", action="store_true", help="実際に編集する（既定は dry-run）")
    parser.add_argument("--force", action="store_true", help="single-embed も再描画する")
    parser.add_argument("--limit", type=int, default=None, help="処理する最大件数")
    parser.add_argument(
        "--interval", type=float, default=1.0, help="メッセージ編集の間隔（秒）"
    )
    args = parser.parse_args(argv)

    targets, skipped = collect_targets(args.dir, force=args.force)
    if args.limit is not None:
        targets = targets[: args.limit]
    print(f"対象: {len(targets)} 件 / スキップ: {skipped}")

    if not args.execute:
        for pred_path, prediction, label in targets:
            discord = prediction["discord"]
            print(
                f"[dry-run] {pred_path.name} format={discord['format']} "
                f"label={'あり' if label else 'なし'} "
                f"message={discord['channel_id']}/{discord['message_id']}"
            )
        print("実際に編集するには --execute を付けてください。")
        return 0

    ok = failed = 0
    for i, (pred_path, prediction, label) in enumerate(targets):
        if i:
            time.sleep(args.interval)
        result = sync_message(prediction, label)
        if result.startswith("ok"):
            ok += 1
            try:
                _mark_migrated(pred_path, prediction)
            except Exception as e:
                print(f"[warn] {pred_path.name}: format 更新に失敗: {e}")
            print(f"[ok] {pred_path.name}: {result}")
        else:
            failed += 1
            print(f"[failed] {pred_path.name}: {result}")
    print(f"完了: 成功 {ok} 件 / 失敗 {failed} 件")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
