#!/usr/bin/env python3
"""夜間検証の結果を /nightly/ 静的サイトへ一続きで公開するCLI。

trace JSONL → trace_analyze集計 → run JSON保存 → HTML生成
（nightly-site配置）までを1コマンドで行う。夜間検証タスクの
最後に呼ぶ想定で、生成ステップの手作業漏れを防ぐ。

例（昨夜の1000件を後から公開する場合）:
  python nightly_publish.py \
      /app/data/labeling/tuning/traces-full-nightly-20261229.jsonl \
      --manifest /app/data/labeling/tuning/phase0/manifest.json \
      --run-id 20261229-nightly --planned 2000 \
      --started-at 2026-12-29T00:05:00+09:00

既定の配置先:
  run JSON: /app/data/labeling/nightly-runs/<run_id>.json
  HTML:     /app/data/labeling/nightly-site/（dashboardが /nightly/ 配信）

集計値だけを扱い、投稿者名・曲名・生データは出さない。
"""

import argparse
import json
import sys
from pathlib import Path

import nightly_report_site
import trace_analyze
import trace_cache

DEFAULT_RUNS_DIR = "/app/data/labeling/nightly-runs"
DEFAULT_SITE_DIR = "/app/data/labeling/nightly-site"


def publish(trace_path, manifest_path, meta, runs_dir, site_dir):
    records = trace_cache.load_trace_records(trace_path)
    manifest = trace_analyze.load_manifest(manifest_path)
    analysis = trace_analyze.analyze_records(records, manifest)
    meta = dict(meta)
    meta.setdefault("completed_records", analysis.get("records"))
    run_id = nightly_report_site._safe_id(
        meta.get("run_id"), Path(trace_path).stem)
    meta["run_id"] = run_id
    runs_path = Path(runs_dir)
    runs_path.mkdir(parents=True, exist_ok=True)
    run_file = runs_path / f"{run_id}.json"
    run_file.write_text(
        json.dumps({"meta": meta, "analysis": analysis},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")
    summaries = nightly_report_site.build_site(runs_path, site_dir)
    return run_file, summaries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", help="検証trace JSONL")
    parser.add_argument("--manifest", default=None,
                        help="Phase 0 manifest JSON")
    parser.add_argument("--run-id", required=True, help="run識別子")
    parser.add_argument("--planned", type=int, default=None,
                        help="計画件数")
    parser.add_argument("--started-at", default=None, help="開始時刻ISO")
    parser.add_argument("--ended-at", default=None, help="終了時刻ISO")
    parser.add_argument("--aborted", action="store_true",
                        help="打ち切りで終わった場合")
    parser.add_argument("--abort-reason", default=None, help="打ち切り理由")
    parser.add_argument("--seed", default=None, help="抽出seed")
    parser.add_argument("--note", default=None, help="備考")
    parser.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR,
                        help="run JSON保存先")
    parser.add_argument("--out", default=DEFAULT_SITE_DIR,
                        help="HTML生成先（nightly-site）")
    args = parser.parse_args(argv)
    meta = {
        "run_id": args.run_id,
        "started_at": args.started_at,
        "ended_at": args.ended_at,
        "planned_records": args.planned,
        "aborted": args.aborted,
        "abort_reason": args.abort_reason,
        "seed": args.seed,
        "note": args.note,
    }
    meta = {k: v for k, v in meta.items() if v is not None}
    try:
        run_file, summaries = publish(
            args.trace, args.manifest, meta, args.runs_dir, args.out)
    except (OSError, trace_cache.TraceCacheError,
            trace_analyze.TraceAnalyzeError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    print(f"published {run_file} ({len(summaries)} runs) -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
