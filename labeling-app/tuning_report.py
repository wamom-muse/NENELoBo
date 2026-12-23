#!/usr/bin/env python3
"""認識チューニング Phase 0 のマニフェスト／ベースライン生成 CLI。

例（labeling-app コンテナ内）:
  python tuning_report.py \
    --data-dir /app/data/labeling \
    --output-dir /app/data/labeling/tuning/phase0 \
    --assets-dir /app/assets

未昇格のバックフィルも含める場合:
  python tuning_report.py \
    --extra-images-dir backfill-1=/app/data/backfill/images \
    --extra-images-dir backfill-2=/app/data/backfill-2/images

教師データは読み取り専用で扱い、出力先へ manifest.json /
baseline-report.json / baseline-report.md を書く。
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import label_format  # noqa: E402
import tuning_dataset  # noqa: E402


def _parse_extra_image_dir(value):
    if "=" not in value:
        raise argparse.ArgumentTypeError(
            "--extra-images-dir は NAME=PATH 形式で指定してください")
    name, path = value.split("=", 1)
    if not name.strip() or not path.strip():
        raise argparse.ArgumentTypeError(
            "--extra-images-dir は NAME=PATH 形式で指定してください")
    return name.strip(), Path(path)


def _load_master_titles(assets_dir):
    musics_path, _diffs_path = label_format.master_paths(assets_dir)
    try:
        with open(musics_path, encoding="utf-8") as f:
            musics = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(musics, list):
        return None
    titles = {
        item["title"] for item in musics
        if isinstance(item, dict) and isinstance(item.get("title"), str)
        and item["title"].strip()
    }
    return titles or None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Phase 0 データセット・マニフェストと"
                    "保存済み予測ベースラインを生成する")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"),
        help="labeling データディレクトリ（images / discarded を含む）")
    parser.add_argument(
        "--output-dir", default=None,
        help="出力先（既定: <data-dir>/tuning/phase0）")
    parser.add_argument(
        "--extra-images-dir", action="append", default=[],
        type=_parse_extra_image_dir, metavar="NAME=PATH",
        help="追加の images ディレクトリ（複数可）。"
             "例: backfill-1=/app/data/backfill/images")
    parser.add_argument(
        "--assets-dir", default=None,
        help="マスターデータのディレクトリ（既定: 環境変数または /app/assets）")
    parser.add_argument(
        "--recent-days", type=int,
        default=tuning_dataset.DEFAULT_RECENT_DAYS,
        help="直近期間の日数（既定: 180）")
    parser.add_argument(
        "--reference-date", default=None,
        help="直近期間の基準日時（ISO形式。既定: 主評価対象の最新投稿日時）")
    parser.add_argument(
        "--generated-at", default=None,
        help="生成日時として記録するISO文字列。"
             "未指定なら決定的出力のため省略する")
    parser.add_argument(
        "--dataset-version", default=tuning_dataset.DATASET_VERSION,
        help="データセット版（分割規則を変えたら上げる）")
    parser.add_argument(
        "--near-duplicate-threshold", type=int,
        default=tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        help="512bit知覚ハッシュの近重複しきい値（既定: 6、-1で無効化）")
    args = parser.parse_args(argv)

    if args.recent_days < 0:
        parser.error("--recent-days は0以上で指定してください")
    if not (-1 <= args.near_duplicate_threshold <= 512):
        parser.error(
            "--near-duplicate-threshold は-1〜512で指定してください"
            "（-1で近重複を無効化）")

    if (args.reference_date
            and tuning_dataset.parse_datetime(args.reference_date) is None):
        parser.error("--reference-date はISO形式で指定してください")
    data_dir = Path(args.data_dir)
    if not (data_dir / "images").is_dir():
        parser.error(f"images ディレクトリがありません: {data_dir / 'images'}")
    for _name, path in args.extra_images_dir:
        if not path.is_dir():
            parser.error(f"追加 images ディレクトリがありません: {path}")
    output_dir = Path(args.output_dir) if args.output_dir else (
        data_dir / "tuning" / "phase0")
    total_notes_map = label_format.default_total_notes_map(args.assets_dir)
    master_titles = _load_master_titles(args.assets_dir)

    manifest, report = tuning_dataset.build_outputs(
        data_dir,
        extra_image_dirs=args.extra_images_dir,
        total_notes_map=total_notes_map,
        master_titles=master_titles,
        dataset_version=args.dataset_version,
        recent_days=args.recent_days,
        reference_date=args.reference_date,
        generated_at=args.generated_at,
        near_duplicate_threshold=args.near_duplicate_threshold,
    )
    paths = tuning_dataset.write_outputs(output_dir, manifest, report)
    inventory = report["inventory"]
    print(
        f"走査 {inventory['scanned_images']}件 / "
        f"ユニークSHA {inventory['unique_sha']}件 / "
        f"グループ {inventory['groups']}件 / "
        f"最大グループ {inventory['max_group_size']}件 / "
        f"主評価A/B {inventory['primary_evaluation_images']}件 / "
        f"人間確認A/B/C "
        f"{inventory['human_confirmed_representatives']}件")
    for path in paths.values():
        print(path)
    failed = [c for c in report["reconciliation"] if not c["ok"]]
    if failed:
        print(f"件数照合NG: {len(failed)}件", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
