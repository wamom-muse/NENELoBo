#!/usr/bin/env python3
"""夜間検証の集計JSONから静的サイト（HTML）を生成するCLI。

入力: run JSONファイルの入ったディレクトリ。各ファイルは
  {"meta": {...}, "analysis": <trace_analyze.py --json の出力>}
または analysis 単体（metaなし）を受け付ける。

meta の項目（すべて任意）:
  run_id, started_at, ended_at, planned_records, completed_records,
  aborted (bool), abort_reason, seed, note

出力: <out>/index.html（過去分一覧＋最新結果）と
      <out>/runs/<run_id>.html（各回の詳細）。

集計値だけを表示し、投稿者名・曲名・生の数値データは出さない。
trace_analyze の出力自体が集計のみである前提を守る。

例:
  python nightly_report_site.py /app/data/labeling/nightly-runs \
      --out /app/data/labeling/nightly-site
"""

import argparse
import html
import json
import re
import sys
from pathlib import Path

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:#14161a;color:#e8eaf0;
 font-family:system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif;
 line-height:1.6}
main{max-width:860px;margin:0 auto}
h1{font-size:1.4rem;margin:0 0 4px}
h2{font-size:1.1rem;margin:24px 0 8px;border-bottom:1px solid #333842;
 padding-bottom:4px}
.sub{color:#9aa3b2;font-size:.9rem;margin:0 0 16px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
 gap:10px;margin:12px 0}
.card{background:#1d2026;border:1px solid #333842;border-radius:10px;
 padding:12px}
.card .label{color:#9aa3b2;font-size:.8rem}
.card .value{font-size:1.5rem;font-weight:700}
.card .note{color:#9aa3b2;font-size:.8rem}
table{width:100%;border-collapse:collapse;margin:8px 0;font-size:.95rem}
th,td{border-bottom:1px solid #2b2f38;padding:6px 8px;text-align:right}
th:first-child,td:first-child{text-align:left}
th{color:#9aa3b2;font-weight:600}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;
 font-size:.8rem;font-weight:700}
.badge.ok{background:#1d3a2a;color:#7ee2a8}
.badge.aborted{background:#3a2a1d;color:#f2c078}
.bar{height:10px;background:#2b2f38;border-radius:5px;overflow:hidden}
.bar>i{display:block;height:100%;background:#5b8def}
a{color:#8db4f2}
footer{color:#9aa3b2;font-size:.8rem;margin-top:32px}
"""


def _esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(
        value, bool) else None


def _fmt_int(value):
    number = _num(value)
    return f"{int(number):,}" if number is not None else "-"


def _fmt_sec(ms):
    number = _num(ms)
    return f"{number / 1000:.2f}秒" if number is not None else "-"


def _fmt_rate(match, total):
    match_n, total_n = _num(match), _num(total)
    if match_n is None or not total_n:
        return "-"
    return f"{match_n / total_n * 100:.1f}%"


def _safe_id(value, fallback):
    text = _SAFE_ID_RE.sub("-", str(value or "")).strip("-.")
    return text or fallback


def load_run(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: JSONオブジェクトではない")
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    analysis = data.get("analysis")
    if not isinstance(analysis, dict):
        analysis = data
    run_id = _safe_id(meta.get("run_id"), Path(path).stem)
    return {"run_id": run_id, "meta": meta, "analysis": analysis}


def summarize(run):
    """表示用の集計値だけを取り出す。生データは持ち回らない。"""
    meta, analysis = run["meta"], run["analysis"]
    overall = analysis.get("overall") or {}
    perf = ((analysis.get("performance") or {}).get("by_scope") or {})
    scope = perf.get("dev_validation") or perf.get("dev") or {}
    execution = scope.get("execution") or {}
    planned = _num(meta.get("planned_records"))
    completed = _num(meta.get("completed_records"))
    if completed is None:
        completed = _num(analysis.get("records"))
    return {
        "run_id": run["run_id"],
        "started_at": meta.get("started_at"),
        "ended_at": meta.get("ended_at"),
        "planned": planned,
        "completed": completed,
        "aborted": bool(meta.get("aborted")),
        "abort_reason": meta.get("abort_reason"),
        "seed": meta.get("seed"),
        "note": meta.get("note"),
        "records": _num(analysis.get("records")),
        "labeled": _num(analysis.get("labeled_records")),
        "overall": overall,
        "by_split": analysis.get("by_split") or {},
        "dimensions": analysis.get("dimensions") or {},
        "execution": execution,
        "test_records_excluded": _num(
            (analysis.get("performance") or {}).get(
                "test_records_excluded")),
    }


def _card(label, value, note=""):
    note_html = f'<div class="note">{_esc(note)}</div>' if note else ""
    return (f'<div class="card"><div class="label">{_esc(label)}</div>'
            f'<div class="value">{_esc(value)}</div>{note_html}</div>')


def _progress(summary):
    planned, completed = summary["planned"], summary["completed"]
    if not planned or completed is None:
        return ""
    ratio = max(0.0, min(1.0, completed / planned))
    return (f'<div class="bar"><i style="width:{ratio * 100:.1f}%"></i>'
            f'</div><p class="sub">{_fmt_int(completed)} / '
            f'{_fmt_int(planned)}件（{ratio * 100:.1f}%）</p>')


def _status_badge(summary):
    if summary["aborted"]:
        reason = summary["abort_reason"] or "理由未記録"
        return f'<span class="badge aborted">打ち切り: {_esc(reason)}</span>'
    return '<span class="badge ok">完走</span>'


def _summary_cards(summary):
    overall = summary["overall"]
    full = overall.get("full_match") or {}
    title = overall.get("title") or {}
    difficulty = overall.get("difficulty") or {}
    execution = summary["execution"]
    cards = [
        _card("実行件数", _fmt_int(summary["completed"]),
              f"計画 {_fmt_int(summary['planned'])}件"),
        _card("完全一致",
              f"{_fmt_int(full.get('match'))}/{_fmt_int(full.get('total'))}",
              _fmt_rate(full.get("match"), full.get("total"))),
        _card("曲名",
              f"{_fmt_int(title.get('match'))}/{_fmt_int(title.get('total'))}",
              _fmt_rate(title.get("match"), title.get("total"))),
        _card("難易度",
              f"{_fmt_int(difficulty.get('match'))}/"
              f"{_fmt_int(difficulty.get('total'))}",
              _fmt_rate(difficulty.get("match"), difficulty.get("total"))),
        _card("1枚あたり中央値", _fmt_sec(execution.get("median")),
              f"p90 {_fmt_sec(execution.get('p90'))}"),
        _card("1枚あたり平均", _fmt_sec(execution.get("mean")),
              f"最大 {_fmt_sec(execution.get('max'))}"),
    ]
    return '<div class="cards">' + "".join(cards) + "</div>"


def _split_table(summary):
    rows = []
    for name in ("dev", "validation", "test", "unknown"):
        split = summary["by_split"].get(name)
        if not isinstance(split, dict) or not split.get("records"):
            continue
        full = split.get("full_match") or {}
        title = split.get("title") or {}
        rows.append(
            f"<tr><td>{_esc(name)}</td>"
            f"<td>{_fmt_int(split.get('records'))}</td>"
            f"<td>{_fmt_int(full.get('match'))}/"
            f"{_fmt_int(full.get('total'))}"
            f"（{_fmt_rate(full.get('match'), full.get('total'))}）</td>"
            f"<td>{_fmt_int(title.get('match'))}/"
            f"{_fmt_int(title.get('total'))}</td>"
            f"<td>{_fmt_int(split.get('no_result'))}</td></tr>")
    if not rows:
        return ""
    return ("<h2>split別</h2><table><tr><th>split</th><th>件数</th>"
            "<th>完全一致</th><th>曲名</th><th>結果なし</th></tr>"
            + "".join(rows) + "</table>")


def _dimension_table(summary, key, heading):
    groups = summary["dimensions"].get(key)
    if not isinstance(groups, dict) or not groups:
        return ""
    rows = []
    for name in sorted(groups):
        group = groups[name]
        if not isinstance(group, dict) or not group.get("records"):
            continue
        full = group.get("full_match") or {}
        rows.append(
            f"<tr><td>{_esc(name)}</td>"
            f"<td>{_fmt_int(group.get('records'))}</td>"
            f"<td>{_fmt_int(full.get('match'))}/"
            f"{_fmt_int(full.get('total'))}"
            f"（{_fmt_rate(full.get('match'), full.get('total'))}）</td>"
            f"<td>{_fmt_int(group.get('no_result'))}</td></tr>")
    if not rows:
        return ""
    return (f"<h2>{_esc(heading)}</h2><table><tr><th>区分</th><th>件数</th>"
            "<th>完全一致</th><th>結果なし</th></tr>"
            + "".join(rows) + "</table>")


def _page(title, body):
    return ("<!DOCTYPE html>\n<html lang=\"ja\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,"
            "initial-scale=1\">"
            f"<title>{_esc(title)}</title><style>{_CSS}</style></head>"
            f"<body><main>{body}"
            "<footer>NENELoBo 夜間検証レポート（集計値のみ）</footer>"
            "</main></body></html>\n")


def render_run(summary):
    started = summary["started_at"] or "開始時刻未記録"
    ended = summary["ended_at"] or "終了時刻未記録"
    body = [
        f"<h1>夜間検証 {_esc(summary['run_id'])}</h1>",
        f'<p class="sub">{_esc(started)} 〜 {_esc(ended)} '
        f'{_status_badge(summary)}</p>',
        _progress(summary),
        _summary_cards(summary),
        _split_table(summary),
        _dimension_table(summary, "aspect", "アスペクト比別"),
        _dimension_table(summary, "screen_type", "画面種別"),
        '<p><a href="../index.html">一覧へ戻る</a></p>',
    ]
    if summary["note"]:
        body.insert(2, f'<p class="sub">{_esc(summary["note"])}</p>')
    return _page(f"夜間検証 {summary['run_id']}", "".join(body))


def render_index(summaries):
    rows = []
    for summary in summaries:
        full = summary["overall"].get("full_match") or {}
        rows.append(
            f'<tr><td><a href="runs/{_esc(summary["run_id"])}.html">'
            f'{_esc(summary["run_id"])}</a></td>'
            f"<td>{_esc(summary['started_at'] or '-')}</td>"
            f"<td>{_fmt_int(summary['completed'])}/"
            f"{_fmt_int(summary['planned'])}</td>"
            f"<td>{_fmt_rate(full.get('match'), full.get('total'))}</td>"
            f"<td>{_fmt_sec(summary['execution'].get('median'))}</td>"
            f"<td>{_status_badge(summary)}</td></tr>")
    latest = summaries[0] if summaries else None
    body = ["<h1>NENELoBo 夜間検証レポート</h1>",
            '<p class="sub">何件やって何件あったか、1枚どれくらい'
            "かかったか、打ち切られたらどうなったか。</p>"]
    if latest:
        body += [f"<h2>最新: {_esc(latest['run_id'])}</h2>",
                 _progress(latest), _summary_cards(latest)]
    body += ["<h2>過去分</h2><table><tr><th>run</th><th>開始</th>"
             "<th>実行/計画</th><th>完全一致率</th><th>中央値</th>"
             "<th>状態</th></tr>", "".join(rows), "</table>"]
    return _page("NENELoBo 夜間検証レポート", "".join(body))


def build_site(input_dir, out_dir):
    input_path, out_path = Path(input_dir), Path(out_dir)
    summaries = []
    for path in sorted(input_path.glob("*.json")):
        summaries.append(summarize(load_run(path)))
    summaries.sort(key=lambda s: str(s["started_at"] or s["run_id"]),
                   reverse=True)
    (out_path / "runs").mkdir(parents=True, exist_ok=True)
    for summary in summaries:
        (out_path / "runs" / f"{summary['run_id']}.html").write_text(
            render_run(summary), encoding="utf-8")
    (out_path / "index.html").write_text(
        render_index(summaries), encoding="utf-8")
    return summaries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", help="run JSONの入ったディレクトリ")
    parser.add_argument("--out", required=True, help="出力ディレクトリ")
    args = parser.parse_args(argv)
    summaries = build_site(args.input_dir, args.out)
    print(f"generated {len(summaries)} runs -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
