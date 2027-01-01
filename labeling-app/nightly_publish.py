#!/usr/bin/env python3
"""夜間検証の結果を /nightly/ 静的サイトへ一続きで公開するCLI。

trace JSONL → trace_analyze集計 → run JSON保存 → HTML生成
（nightly-site配置）→ 集計全文のmuse-drop配置までを1コマンドで
行う。夜間検証タスクの最後に呼ぶ想定で、生成ステップの
手作業漏れを防ぐ。

例（昨夜の1000件を後から公開する場合）:
  python nightly_publish.py \
      /app/data/labeling/tuning/traces-full-nightly-20261229.jsonl \
      --manifest /app/data/labeling/tuning/phase0/manifest.json \
      --run-id 20261229-nightly --planned 2000 \
      --started-at 2026-12-29T00:05:00+09:00

既定の配置先:
  run JSON: /app/data/labeling/nightly-runs/<run_id>.json
  HTML:     /app/data/labeling/nightly-site/（dashboardが /nightly/ 配信）
  集計全文: /app/muse-drop/nightly-<run_id>-analyze.txt
            （prod composeがホスト ~/muse-drop をここへmountする）

集計値だけを扱い、投稿者名・曲名・生データは出さない。
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import dataset_export
import nightly_report_site
import trace_analyze
import trace_cache

DEFAULT_RUNS_DIR = "/app/data/labeling/nightly-runs"
DEFAULT_SITE_DIR = "/app/data/labeling/nightly-site"
DEFAULT_DROP_DIR = "/app/muse-drop"
TRACE_IMPORT_ENV = "NIGHTLY_TRACE_IMPORT"
# drop-catの上限。MB/MiBどちらの解釈でも収まるよう小さい方を使う。
DROP_MAX_BYTES = 2_000_000


class DropWriteError(RuntimeError):
    """サイト公開後に集計全文をmuse-dropへ置けなかった場合。"""

    def __init__(self, message, run_file=None, summaries=None,
                 drop_file=None):
        super().__init__(message)
        self.run_file = run_file
        self.summaries = summaries or []
        self.drop_file = drop_file


def _drop_filename(run_id):
    # run_idは_safe_id済み（英数字と . _ - のみ）。drop-catの
    # ファイル名制約に収まるよう、長すぎる場合は末尾を保って切る。
    suffix = "-analyze.txt"
    prefix = "nightly-"
    max_run_id = 180 - len(prefix) - len(suffix)
    safe_run_id = nightly_report_site._safe_id(run_id, "run")
    return f"{prefix}{safe_run_id[:max_run_id]}{suffix}"


def _render_trace_import_section(import_summary):
    """trace 自動取り込み後処理の結果を muse-drop 追記用テキストにする。"""
    if not isinstance(import_summary, dict):
        return ""
    status = import_summary.get("status")
    if status == "ok":
        return dataset_export.render_import_traces_summary(import_summary)
    if status == "skipped":
        reason = import_summary.get("reason") or "unknown"
        return (
            "== trace 自動取り込みサマリ ==\n"
            f"状態: スキップ (理由: {reason})"
        )
    if status == "failed":
        error = import_summary.get("error") or import_summary.get(
            "error_type") or "unknown"
        return (
            "== trace 自動取り込みサマリ ==\n"
            f"状態: 失敗 ({error})"
        )
    return (
        "== trace 自動取り込みサマリ ==\n"
        f"状態: {status or 'unknown'}"
    )


def _write_drop_file(drop_dir, run_id, analysis, import_summary=None):
    drop_path = Path(drop_dir)
    drop_file = drop_path / _drop_filename(run_id)
    if not drop_path.is_dir():
        raise DropWriteError(
            f"muse-drop配置先がディレクトリではない: {drop_path}"
            "（prod composeのmountとlabeling-app再作成を確認）",
            drop_file=drop_file)
    # 手作業の `trace_analyze.py ... > ~/muse-drop/...txt` と同じ内容の末尾へ
    # trace 自動取り込みサマリを追記する。
    text = trace_analyze.render_text(analysis)
    section = _render_trace_import_section(import_summary)
    if section:
        text = text.rstrip("\n") + "\n\n" + section
    content = (text + "\n").encode("utf-8")
    if len(content) > DROP_MAX_BYTES:
        raise DropWriteError(
            f"集計全文がdrop-cat上限を超える: {len(content)} bytes"
            f" > {DROP_MAX_BYTES} bytes（切り捨てず未配置）",
            drop_file=drop_file)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="wb", dir=drop_path,
                prefix=".nightly-analyze-", suffix=".tmp",
                delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
        tmp_path.chmod(0o644)
        os.replace(tmp_path, drop_file)
    except OSError as e:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise DropWriteError(
            f"muse-dropへ書き込めない: {drop_file}: {e}",
            drop_file=drop_file) from e
    return drop_file


def _trace_import_enabled(env=None):
    """NIGHTLY_TRACE_IMPORT 環境変数（既定有効、0/false/no/off で無効）。"""
    env = os.environ if env is None else env
    raw = env.get(TRACE_IMPORT_ENV)
    if raw is None or raw == "":
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _resolve_data_dir(data_dir, runs_dir):
    if data_dir is not None:
        return Path(data_dir)
    if str(runs_dir) == DEFAULT_RUNS_DIR:
        return Path(dataset_export._default_data_dir())
    return Path(runs_dir).parent


def _run_trace_import_postprocess(records, *, runs_dir, data_dir=None,
                                  enabled=None, env=None):
    """サイト公開後の後処理として trace 自動取り込みを実行する。

    失敗しても例外を外へ出さず、失敗内容を標準エラーと戻り値集計に残す。
    画像ディレクトリが無い環境では静かにスキップする。
    """
    is_enabled = _trace_import_enabled(env) if enabled is None else bool(
        enabled)
    if not is_enabled:
        return {"status": "skipped", "reason": "disabled"}

    resolved_data_dir = _resolve_data_dir(data_dir, runs_dir)
    if not (resolved_data_dir / "images").is_dir():
        return {"status": "skipped", "reason": "images_dir_missing"}

    try:
        summary = dataset_export.import_trace_records(
            records, resolved_data_dir)
    except Exception as e:
        error_text = f"{type(e).__name__}: {e}"[:300]
        print(
            "警告: 夜間traceの自動取り込みに失敗しました（公開自体は成功）: "
            f"{error_text}",
            file=sys.stderr,
        )
        return {
            "status": "failed",
            "error_type": type(e).__name__,
            "error": error_text,
        }

    result = {"status": "ok", **summary}
    print(dataset_export.render_import_traces_summary(summary))
    return result


def _record_trace_import_summary(run_file, payload, import_summary):
    """run JSON へ後処理集計（個人情報なし）を追記する。失敗しても公開は止めない。"""
    try:
        updated = dict(payload)
        updated["trace_import"] = import_summary
        content = json.dumps(
            updated, ensure_ascii=False, indent=2).encode("utf-8")
        dataset_export._atomic_write_bytes(run_file, content)
    except Exception as e:
        print(
            f"警告: trace_import 集計の run JSON 記録に失敗しました: {e}",
            file=sys.stderr,
        )


def publish(trace_path, manifest_path, meta, runs_dir, site_dir,
            drop_dir=None, *, data_dir=None, import_traces=None):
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
    run_payload = {"meta": meta, "analysis": analysis}
    run_file.write_text(
        json.dumps(run_payload, ensure_ascii=False, indent=2),
        encoding="utf-8")
    summaries = nightly_report_site.build_site(runs_path, site_dir)
    import_summary = _run_trace_import_postprocess(
        records, runs_dir=runs_dir, data_dir=data_dir,
        enabled=import_traces)
    _record_trace_import_summary(run_file, run_payload, import_summary)
    drop_file = None
    if drop_dir is not None:
        try:
            drop_file = _write_drop_file(
                drop_dir, run_id, analysis, import_summary=import_summary)
        except DropWriteError as e:
            # サイト公開と trace 自動取り込みは済んでいる。
            # 失敗を握り潰さず、公開済み情報を持たせて呼び出し側へ伝える。
            e.run_file = run_file
            e.summaries = summaries
            raise
    return run_file, summaries, drop_file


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
    parser.add_argument("--drop-dir", default=DEFAULT_DROP_DIR,
                        help="集計全文の配置先（prodではホスト"
                             " ~/muse-drop のmount先）")
    parser.add_argument("--no-drop", action="store_true",
                        help="集計全文をmuse-dropへ置かない")
    parser.add_argument("--data-dir", default=None,
                        help="後処理の trace 自動取り込み対象データディレクトリ"
                             "（未指定時は LABELING_DATA_DIR または runs-dir 親）")
    parser.add_argument("--no-trace-import", action="store_true",
                        help="後処理の trace 自動取り込みを行わない"
                             f"（{TRACE_IMPORT_ENV}=0 でも無効化可）")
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
        run_file, summaries, drop_file = publish(
            args.trace, args.manifest, meta, args.runs_dir, args.out,
            drop_dir=None if args.no_drop else args.drop_dir,
            data_dir=args.data_dir,
            import_traces=False if args.no_trace_import else None)
    except DropWriteError as e:
        if e.run_file is not None:
            print(f"published {e.run_file} ({len(e.summaries)} runs)"
                  f" -> {args.out}")
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    except (OSError, trace_cache.TraceCacheError,
            trace_analyze.TraceAnalyzeError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    print(f"published {run_file} ({len(summaries)} runs) -> {args.out}")
    if drop_file is not None:
        print(f"analyze text -> {drop_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
