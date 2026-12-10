#!/usr/bin/env python3
"""評価ハーネスの CLI。

使い方:
  python3 evaluate.py [--data-dir DIR] [--json]
  python3 evaluate.py --replay [--url http://python-result-calc:53744/ocr]

既定では保存済みの予測（bot が記録した OCR 結果）と正解ラベルを突き合わせる。
--replay ではラベル画像を現在の result-calc に送り直して計測するので、
コード改修の前後比較ができる。
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from evaluation import evaluate_pairs, load_pairs, replay_pairs  # noqa: E402

DEFAULT_URL = os.environ.get("RESULT_CALC_URL", "http://python-result-calc:53744/ocr")


def pct(rate):
    return "  n/a" if rate is None else f"{rate * 100:5.1f}%"


def print_report(m, mode):
    print(f"== 精度レポート（{mode}） ==")
    print(f"ラベル総数: {m['total_labels']} / 予測と突き合わせできた件数: {m['evaluated']}"
          f"（予測なし: {m['without_prediction']}）")
    t, d = m["title"], m["difficulty"]
    print(f"曲名      : {pct(t['rate'])}  ({t['match']}/{t['total']}, 予測 null: {t['null_predictions']}件)")
    print(f"難易度    : {pct(d['rate'])}  ({d['match']}/{d['total']}, 予測 null: {d['null_predictions']}件)")
    c = m["counts"]
    counts_str = "  ".join(f"{k.upper()} {pct(c[k]['rate'])}" for k in ("perfect", "great", "good", "bad", "miss"))
    print(f"判定数    : {counts_str}")
    pr, im = m["player_rows"], m["images_full_match"]
    print(f"プレイヤー行の完全一致: {pct(pr['rate'])}  ({pr['match']}/{pr['total']})")
    print(f"画像単位の完全一致    : {pct(im['rate'])}  ({im['match']}/{im['total']})")
    misses = [x for x in m["details"] if not x["full_match"]]
    if misses:
        print("-- 不一致の内訳 --")
        for x in misses:
            parts = []
            if not x["title"]["ok"]:
                parts.append(f"曲名 pred={x['title']['pred']!r} truth={x['title']['truth']!r}")
            if not x["difficulty"]["ok"]:
                parts.append(f"難易度 pred={x['difficulty']['pred']!r} truth={x['difficulty']['truth']!r}")
            for pd in x["player_diffs"]:
                diffs = ", ".join(f"{k}: {v[0]!r}→{v[1]!r}" for k, v in pd["diffs"].items())
                parts.append(f"P{pd['player']} {diffs}")
            if x["extra_pred_players"]:
                parts.append(f"余分な予測プレイヤー {x['extra_pred_players']}件")
            print(f"  {x['image']}: " + "; ".join(parts))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
    ap.add_argument("--replay", action="store_true", help="現在の result-calc で予測を取り直す")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    images_dir = Path(args.data_dir) / "images"
    pairs = load_pairs(images_dir)
    mode = "保存済み予測"
    if args.replay:
        pairs = replay_pairs(images_dir, pairs, args.url)
        mode = f"リプレイ ({args.url})"
    m = evaluate_pairs(pairs)
    if args.json:
        print(json.dumps(m, ensure_ascii=False, indent=2))
    else:
        print_report(m, mode)


if __name__ == "__main__":
    main()
