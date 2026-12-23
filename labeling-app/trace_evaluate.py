#!/usr/bin/env python3
"""保存済みPhase 1トレースをOCR再実行なしで再評価するCLI。

例:
  python trace_evaluate.py traces.jsonl
  python trace_evaluate.py traces.jsonl --set jacket_max_distance=20
  python trace_evaluate.py traces.jsonl \
      --thresholds-json '{"title_levenshtein_max_distance": 3}' --json
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import trace_cache  # noqa: E402


def _parse_value(raw):
    lowered = raw.strip().lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def _parse_overrides(args):
    overrides = {}
    if args.thresholds_json:
        try:
            data = json.loads(args.thresholds_json)
        except ValueError as e:
            raise trace_cache.TraceCacheError(
                f"--thresholds-json がJSONとして読めません: {e}")
        if not isinstance(data, dict):
            raise trace_cache.TraceCacheError(
                "--thresholds-json は object で指定してください")
        overrides.update(data)
    for item in args.set or []:
        if "=" not in item:
            raise trace_cache.TraceCacheError(
                f"--set は key=value 形式で指定してください: {item}")
        key, raw = item.split("=", 1)
        overrides[key.strip()] = _parse_value(raw)
    return trace_cache.validate_overrides(overrides)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Phase 1トレースJSONLをキャッシュ再評価する")
    parser.add_argument("input", help="トレースJSONL")
    parser.add_argument(
        "--set", action="append", default=[], metavar="KEY=VALUE",
        help="閾値上書き（複数可）。例: jacket_max_distance=20")
    parser.add_argument(
        "--thresholds-json", default=None,
        help="閾値上書きJSON object")
    parser.add_argument("--json", action="store_true", help="JSONで出す")
    parser.add_argument(
        "--expected-code-version", default=None,
        help="期待するコード版。違う場合は警告する")
    parser.add_argument(
        "--expected-config-hash", default=None,
        help="期待する設定ハッシュ。違う場合は警告する")
    args = parser.parse_args(argv)

    try:
        overrides = _parse_overrides(args)
        records = trace_cache.load_trace_records(args.input)
        result = trace_cache.evaluate_trace_records(
            records, overrides,
            expected_code_version=args.expected_code_version,
            expected_config_hash=args.expected_config_hash)
    except (OSError, trace_cache.TraceCacheError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"トレース: {result['records']}件 / "
          f"ラベル付き: {result['labeled_records']}件")
    print(f"上書き: {json.dumps(result['overrides'], ensure_ascii=False)}")
    print(f"結果が変わった画像: {result['changed_count']}件")
    for image_id in result["changed_image_ids"][:20]:
        print(f"  changed: {image_id}")
    metrics = result.get("metrics")
    if metrics:
        title = metrics["title"]
        difficulty = metrics["difficulty"]
        full = metrics["images_full_match"]
        print(f"曲名: {title['match']}/{title['total']} "
              f"(null {title['null_predictions']})")
        print(f"難易度: {difficulty['match']}/{difficulty['total']} "
              f"(null {difficulty['null_predictions']})")
        print(f"完全一致: {full['match']}/{full['total']}")
    for warning in result["warnings"]:
        count = warning.get("count", 1)
        suffix = f"（{count}件）" if count != 1 else ""
        print(f"警告: {warning['warning']}{suffix}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
