#!/usr/bin/env python3
"""評価ハーネスの CLI。

使い方:
  python3 evaluate.py [--data-dir DIR] [--json]
  python3 evaluate.py --replay [--url http://python-result-calc:53744/ocr]
  python3 evaluate.py --replay --limit 300 --stratified --seed 20261223 \
      --manifest /app/data/labeling/tuning/phase0/manifest.json \
      --trace-output traces.jsonl --dry-run
  python3 evaluate.py --replay --limit 1000 --stratified \
      --selection complement-hard --base-seed 20261230 --seed 20261231 \
      --manifest /app/data/labeling/tuning/phase0/manifest.json --dry-run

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
import label_format  # noqa: E402
import replay_sampling  # noqa: E402
import trace_cache  # noqa: E402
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
    cov = d["coverage"]
    print(f"難易度    : {pct(d['rate'])}  ({d['match']}/{d['total']}人, 予測 null: {d['null_predictions']}人, "
          f"真値不明: {d['unknown_truth']}人, カバー率: {pct(cov['rate'])} ({cov['match']}/{cov['total']}人))")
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
            for dp in x["difficulty"]["players"]:
                if dp["ok"] is False:
                    parts.append(f"P{dp['player']} 難易度 pred={dp['pred']!r} truth={dp['truth']!r}")
            for pd in x["player_diffs"]:
                diffs = ", ".join(f"{k}: {v[0]!r}→{v[1]!r}" for k, v in pd["diffs"].items())
                parts.append(f"P{pd['player']} {diffs}")
            if x["extra_pred_players"]:
                parts.append(f"余分な予測プレイヤー {x['extra_pred_players']}件")
            print(f"  {x['image']}: " + "; ".join(parts))


def _positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"正の整数で指定してください: {value!r}")
    if number <= 0:
        raise argparse.ArgumentTypeError(
            f"正の整数で指定してください: {value!r}")
    return number


def _format_counts(counts):
    if not counts:
        return "なし"
    return ", ".join(f"{key}={value}" for key, value in counts.items())


def print_selection_summary(summary, stream=None):
    stream = stream or sys.stdout
    print("== リプレイ選択 ==", file=stream)
    print(f"ラベル付きpair: {summary['pair_total']}件", file=stream)
    if summary.get("manifest"):
        manifest = summary["manifest"]
        print(
            f"manifest代表: {manifest['representatives']}件"
            f"（records {manifest['records']}件）",
            file=stream)
        print(
            "manifest代表のうち labeling/images に対応pairが無い件数: "
            f"{summary['manifest_unavailable']}件",
            file=stream)
    print(f"候補: {summary['candidate_total']}件", file=stream)
    if summary.get("manifest") or summary.get("stratified"):
        print(
            "重複pair除外: "
            f"{summary.get('duplicate_pair_excluded', 0)}件",
            file=stream)
    print(f"選択: {summary['selected']}件", file=stream)
    if summary.get("concurrency"):
        print(f"並行数: {summary['concurrency']}", file=stream)
    if summary.get("limit") is not None:
        print(f"上限: {summary['limit']}件", file=stream)
    if summary.get("stratified"):
        print(f"層別: seed={summary['seed']}", file=stream)
    if summary.get("selection"):
        print(f"選択方式: {summary['selection']}", file=stream)
    if summary.get("selection") == "complement-hard":
        print(
            f"補集合: {summary['complement_selected']}件"
            f"（補集合全体 {summary['complement_total']}件）",
            file=stream)
        print(
            f"例外・難ケース充当: {summary['hard_fill']}件",
            file=stream)
    if summary.get("trace_output"):
        print(f"トレース出力先: {summary['trace_output']}", file=stream)
        print(
            "既存トレース収録済みでスキップ予定: "
            f"{summary['resume_skip']}件",
            file=stream)
        if summary.get("overwrite_trace"):
            print(
                "既存トレース: 最初の取得成功後に上書き"
                f"（現在{summary['existing_trace_records']}件）",
                file=stream)
    labels = {
        "label_quality": "品質",
        "split": "split",
        "primary_failure": "主要失敗",
        "failure_tags": "失敗タグ",
        "era": "時期",
        "aspect": "アスペクト比",
        "screen_type": "画面種別",
        "source_kind": "取得元",
    }
    for key, label in labels.items():
        print(
            f"{label}: {_format_counts(summary['breakdown'][key])}",
            file=stream)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
    ap.add_argument("--replay", action="store_true", help="現在の result-calc で予測を取り直す")
    ap.add_argument("--limit", type=_positive_int, default=None,
                    help="リプレイ上限（正の整数。未指定なら候補全件）")
    ap.add_argument("--stratified", action="store_true",
                    help="品質×主要失敗タグを主層に層別サンプルする"
                         "（--limit 必須）")
    ap.add_argument("--seed", type=int, default=None,
                    help="層別サンプルのseed"
                         f"（既定: {replay_sampling.DEFAULT_SEED}）")
    ap.add_argument("--selection",
                    choices=("stratified", "complement-hard"),
                    default=None,
                    help="選択方式（既定: stratified）。"
                         "complement-hard は --base-seed の層別選択の"
                         "補集合＋例外・難ケースで上限件数を埋める")
    ap.add_argument("--base-seed", type=int, default=None,
                    help="complement-hard で再現する1回目の層別seed"
                         "（--selection complement-hard 必須）")
    ap.add_argument("--manifest", default=None,
                    help="Phase 0 manifest.json。指定時は"
                         "evaluation_representativeだけを候補にする")
    ap.add_argument("--dry-run", action="store_true",
                    help="OCRを送らず、選択内訳と再開スキップ件数だけ表示する")
    ap.add_argument("--trace-output", default=None,
                    help="リプレイ時に運用者専用トレースを保存するJSONL"
                         "（--replay 必須、明示指定時のみ保存）")
    ap.add_argument("--overwrite-trace", action="store_true",
                    help="既存トレースJSONLを上書きする"
                         "（既定は追記・再開）")
    ap.add_argument("--concurrency", type=int, choices=(1, 2, 3),
                    default=None,
                    help="リプレイ並行数（1〜3、既定: 1）")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--assets-dir", default=None,
                    help="マスターデータのディレクトリ（既定: /app/assets、"
                         "旧形式ラベル・旧予測の難易度逆引き用）")
    args = ap.parse_args(argv)

    replay_only = []
    if args.limit is not None:
        replay_only.append("--limit")
    if args.stratified:
        replay_only.append("--stratified")
    if args.seed is not None:
        replay_only.append("--seed")
    if args.manifest:
        replay_only.append("--manifest")
    if args.dry_run:
        replay_only.append("--dry-run")
    if args.trace_output:
        replay_only.append("--trace-output")
    if args.overwrite_trace:
        replay_only.append("--overwrite-trace")
    if args.concurrency is not None:
        replay_only.append("--concurrency")
    if args.selection is not None:
        replay_only.append("--selection")
    if args.base_seed is not None:
        replay_only.append("--base-seed")
    if replay_only and not args.replay:
        ap.error(
            ", ".join(replay_only)
            + " は --replay と一緒に指定してください")
    selection = args.selection or "stratified"
    if args.stratified and args.limit is None:
        ap.error("--stratified には --limit の指定が必要です")
    if selection == "complement-hard":
        if args.base_seed is None:
            ap.error(
                "--selection complement-hard には"
                " --base-seed の指定が必要です")
        if args.limit is None:
            ap.error(
                "--selection complement-hard には"
                " --limit の指定が必要です")
    elif args.base_seed is not None:
        ap.error(
            "--base-seed は --selection complement-hard と"
            "一緒に指定してください")
    if args.seed is not None and not args.stratified \
            and selection != "complement-hard":
        ap.error("--seed は --stratified と一緒に指定してください")
    if args.overwrite_trace and not args.trace_output:
        ap.error("--overwrite-trace には --trace-output が必要です")
    seed = (
        args.seed if args.seed is not None
        else replay_sampling.DEFAULT_SEED)

    images_dir = Path(args.data_dir) / "images"
    total_notes_map = label_format.default_total_notes_map(args.assets_dir)
    pairs = load_pairs(images_dir, total_notes_map)
    mode = "保存済み予測"
    selection_stats = {}
    if args.replay:
        try:
            if not args.manifest and not args.stratified \
                    and selection == "stratified" \
                    and args.limit is not None:
                # 単純上限では全画像のハッシュ・寸法走査を避け、
                # ファイル名順の先頭だけを注釈する。
                preselected = sorted(
                    pairs, key=lambda pair: pair["image"])[:args.limit]
                selected, info = replay_sampling.annotate_pairs(
                    images_dir, preselected)
                info["pair_total"] = len(pairs)
                info["candidate_total"] = len(pairs)
            else:
                candidates, info = replay_sampling.annotate_pairs(
                    images_dir, pairs, manifest_path=args.manifest,
                    dedupe_candidates=(
                        True if args.manifest or args.stratified
                        or selection == "complement-hard"
                        else None))
                if selection == "complement-hard":
                    selected, selection_stats = \
                        replay_sampling.select_complement_hard(
                            candidates, limit=args.limit,
                            base_seed=args.base_seed, seed=seed)
                else:
                    selected = replay_sampling.select_pairs(
                        candidates, limit=args.limit,
                        stratified=args.stratified, seed=seed)
            existing_ids = set()
            if args.trace_output:
                existing_ids = trace_cache.load_existing_trace_ids(
                    args.trace_output)
        except (replay_sampling.ReplaySamplingError,
                trace_cache.TraceCacheError) as e:
            ap.error(str(e))
        resume_skip = 0
        if args.trace_output and not args.overwrite_trace:
            resume_skip = sum(
                1 for pair in selected
                if "sha256:" + pair["_sha256"] in existing_ids)
        summary = {
            **info,
            "selected": len(selected),
            "concurrency": args.concurrency or 1,
            "limit": args.limit,
            "stratified": args.stratified,
            "seed": seed if args.stratified
            or selection == "complement-hard" else None,
            "selection": selection,
            "base_seed": args.base_seed,
            **selection_stats,
            "trace_output": args.trace_output,
            "overwrite_trace": args.overwrite_trace,
            "existing_trace_records": len(existing_ids),
            "resume_skip": resume_skip,
            "breakdown": replay_sampling.breakdown(selected),
        }
        if args.dry_run:
            if args.json:
                print(json.dumps(
                    {"dry_run": True, "selection": summary},
                    ensure_ascii=False, indent=2))
            else:
                print_selection_summary(summary)
                print("dry-run: OCR送信もファイル書き込みも行いません")
            return
        print_selection_summary(
            summary, stream=sys.stderr if args.json else sys.stdout)
        pairs = replay_pairs(
            images_dir, selected, args.url,
            trace_path=args.trace_output,
            overwrite_trace=args.overwrite_trace,
            progress=True,
            concurrency=args.concurrency or 1)
        mode = f"リプレイ ({args.url})"
    m = evaluate_pairs(pairs)
    if args.json:
        print(json.dumps(m, ensure_ascii=False, indent=2))
    else:
        print_report(m, mode)


if __name__ == "__main__":
    main()
