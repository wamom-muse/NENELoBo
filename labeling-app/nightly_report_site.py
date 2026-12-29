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
import math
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
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;margin:8px 0;font-size:.95rem}
th,td{border-bottom:1px solid #2b2f38;padding:6px 8px;text-align:right;
 white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{color:#9aa3b2;font-weight:600}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;
 font-size:.8rem;font-weight:700}
.badge.ok{background:#1d3a2a;color:#7ee2a8}
.badge.aborted{background:#3a2a1d;color:#f2c078}
.bar{height:10px;background:#2b2f38;border-radius:5px;overflow:hidden}
.bar>i{display:block;height:100%;background:#5b8def}
.chart{background:#1d2026;border:1px solid #333842;border-radius:10px;
 padding:12px;margin:10px 0}
.chart h3{font-size:1rem;margin:0 0 10px}
.chart-note{color:#9aa3b2;font-size:.85rem;margin:8px 0 0}
.chart-row{display:grid;grid-template-columns:minmax(120px,180px) 1fr
 minmax(170px,230px);gap:10px;align-items:center;margin:8px 0}
.chart-label{overflow-wrap:anywhere}
.chart-value{color:#c7cedb;font-size:.9rem;text-align:right}
.rate-track{position:relative;height:18px;background:#2b2f38;
 border-radius:5px}
.rate-fill{position:absolute;inset:0 auto 0 0;background:#5b8def;
 border-radius:5px;min-width:2px}
.ci{position:absolute;top:50%;height:2px;background:#f2c078;
 transform:translateY(-50%)}
.ci:before,.ci:after{content:"";position:absolute;top:-4px;width:2px;
 height:10px;background:#f2c078}
.ci:before{left:0}.ci:after{right:0}
.stack{display:flex;height:24px;background:#2b2f38;border-radius:6px;
 overflow:hidden;margin:6px 0}
.stack>span{display:block;height:100%;min-width:0}
.stack .match{background:#4caf7d}.stack .null{background:#e0a458}
.stack .wrong{background:#d96a6a}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:.9rem;
 color:#c7cedb}
.swatch{display:inline-block;width:10px;height:10px;border-radius:2px;
 margin-right:5px}
.swatch.match{background:#4caf7d}.swatch.null{background:#e0a458}
.swatch.wrong{background:#d96a6a}
.speed-track{height:18px;background:#2b2f38;border-radius:5px;
 overflow:hidden}
.speed-fill{display:block;height:100%;background:#7a6fd0;min-width:2px}
@media (max-width:640px){
 body{padding:12px}
 .cards{grid-template-columns:repeat(2,minmax(0,1fr))}
 .chart-row{grid-template-columns:1fr;gap:4px}
 .chart-value{text-align:left}
 .table-wrap{overflow-x:visible}
 table{table-layout:fixed;font-size:.78rem}
 th,td{padding:6px 3px;white-space:normal;overflow-wrap:anywhere;
  vertical-align:top}
 th:first-child,td:first-child{width:29%}
 .cell-sub{display:block;white-space:nowrap}
 .badge{white-space:nowrap;padding:1px 5px}
 .history th:first-child,.history td:first-child{width:22%}
 .history th:nth-child(2),.history td:nth-child(2){width:24%}
 .history th:nth-child(3),.history td:nth-child(3){width:16%}
 .history th:nth-child(4),.history td:nth-child(4){width:14%}
 .history th:nth-child(5),.history td:nth-child(5){width:12%}
 .history th:nth-child(6),.history td:nth-child(6){width:12%}
}
a{color:#8db4f2}
footer{color:#9aa3b2;font-size:.8rem;margin-top:32px}
"""


def _esc(value):
    return html.escape("" if value is None else str(value), quote=True)


_DIMENSION_LABELS = {
    "aspect": {
        "portrait": "縦長（portrait）",
        "landscape": "横長（landscape）",
        "ultrawide": "超横長（ultrawide）",
        "wide_16_9": "16:9横長（wide_16_9）",
        "squareish": "ほぼ正方形（squareish）",
        "unknown": "不明（unknown）",
    },
    "screen_type": {
        "single": "ソロ（single）",
        "multi": "マルチ（multi）",
        "versus": "ランクマ（versus）",
        "unknown": "不明（unknown）",
    },
    "chart_type": {
        "official": "公式（official）",
        "custom": "カスタム（custom）",
        "unknown": "不明（unknown）",
    },
    "label_quality": {
        "A": "A",
        "B": "B（手入力・修正）",
        "C": "C（予測確定）",
        "X": "X",
        "unknown": "不明（unknown）",
    },
}

_DIMENSION_ORDER = {
    "aspect": ("portrait", "ultrawide", "landscape", "wide_16_9",
               "squareish", "unknown"),
    "screen_type": ("single", "multi", "versus", "unknown"),
    "chart_type": ("official", "custom", "unknown"),
    "label_quality": ("B", "C", "A", "X", "unknown"),
}

_SPLIT_LABELS = {
    "dev": "dev（仮説）",
    "validation": "validation（確認）",
    "test": "test（holdout・チューニング対象外）",
    "unknown": "unknown（split不明）",
}


def _num(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return value if math.isfinite(value) else None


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


def _wilson_interval(match, total, z=1.959964):
    """二項比率のWilson 95%区間。標本が小さいほど幅が広くなる。"""
    match_n, total_n = _num(match), _num(total)
    if match_n is None or total_n is None or total_n <= 0:
        return None
    match_n = max(0.0, min(float(total_n), float(match_n)))
    total_n = float(total_n)
    p = match_n / total_n
    denom = 1 + z * z / total_n
    center = (p + z * z / (2 * total_n)) / denom
    margin = (z * math.sqrt(
        p * (1 - p) / total_n + z * z / (4 * total_n * total_n))
        / denom)
    return max(0.0, center - margin), min(1.0, center + margin)


def _fmt_ci(match, total):
    interval = _wilson_interval(match, total)
    if interval is None:
        return "95%区間 -"
    low, high = interval
    return f"95%区間 {low * 100:.1f}–{high * 100:.1f}%"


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


def _canonical_dimension_value(key, name):
    """旧 run JSON の区分値を現行taxonomyへ寄せる。

    medley は投稿形式であり画面種別ではないため single へ合算する。
    """
    text = str(name or "").strip().lower()
    if key == "screen_type":
        if text.startswith(("single", "medley")):
            return "single"
        if text.startswith(("multi", "team")):
            return "multi"
        if text.startswith("versus"):
            return "versus"
        return "unknown"
    if key == "chart_type":
        if text.startswith("official"):
            return "official"
        if text.startswith("custom"):
            return "custom"
        return "unknown"
    return name


def _merge_group(target, group):
    """集計グループ同士を数値だけ再帰的に合算する。"""
    for field, value in group.items():
        current = target.get(field)
        if isinstance(value, dict) and isinstance(current, dict):
            _merge_group(current, value)
        elif _num(value) is not None and _num(current) is not None:
            target[field] = current + value
        elif field not in target:
            target[field] = value
    return target


def _normalized_dimensions(dimensions):
    if not isinstance(dimensions, dict):
        return {}
    normalized = {}
    for key, groups in dimensions.items():
        if key not in ("screen_type", "chart_type") \
                or not isinstance(groups, dict):
            normalized[key] = groups
            continue
        merged = {}
        for name, group in groups.items():
            if not isinstance(group, dict):
                continue
            canonical = _canonical_dimension_value(key, name)
            if canonical in merged:
                _merge_group(merged[canonical], group)
            else:
                # 元の run JSON を書き換えないよう複製してから合算する。
                merged[canonical] = json.loads(json.dumps(group))
        normalized[key] = merged
    return normalized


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
        "dimensions": _normalized_dimensions(
            analysis.get("dimensions") or {}),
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


def _rate_row(label, match, total):
    match_n, total_n = _num(match), _num(total)
    if match_n is None or total_n is None or total_n <= 0:
        return ""
    ratio = max(0.0, min(1.0, match_n / total_n))
    low, high = _wilson_interval(match_n, total_n)
    value = (f"{ratio * 100:.1f}%（{_fmt_int(match_n)}/"
             f"{_fmt_int(total_n)}、n={_fmt_int(total_n)}、"
             f"{_fmt_ci(match_n, total_n)}）")
    aria = f"{label} 完全一致率 {value}"
    return (
        '<div class="chart-row">'
        f'<div class="chart-label">{_esc(label)}</div>'
        f'<div class="rate-track" role="img" aria-label="{_esc(aria)}">'
        f'<span class="rate-fill" aria-hidden="true" '
        f'style="width:{ratio * 100:.2f}%"></span>'
        f'<span class="ci" aria-hidden="true" '
        f'style="left:{low * 100:.2f}%;width:{(high - low) * 100:.2f}%">'
        "</span></div>"
        f'<div class="chart-value">{_esc(value)}</div></div>')


def _rate_chart(title, rows, note=""):
    rows = [row for row in rows if row]
    if not rows:
        return ""
    note_html = (f'<p class="chart-note">{_esc(note)}</p>' if note else "")
    return (f'<section class="chart"><h3>{_esc(title)}</h3>'
            + "".join(rows) + note_html + "</section>")


def _stacked_chart(summary):
    overall = summary["overall"]
    sections = []
    for key, label in (("title", "曲名"), ("difficulty", "難易度")):
        data = overall.get(key) or {}
        counts = {name: _num(data.get(name)) or 0
                   for name in ("match", "null", "wrong")}
        total = _num(data.get("total"))
        if total is None:
            total = sum(counts.values())
        if not total:
            continue
        segments = []
        legend = []
        aria_parts = []
        for name, ja in (("match", "一致"), ("null", "未判定"),
                         ("wrong", "誤判定")):
            count = counts[name]
            width = max(0.0, min(100.0, count / total * 100))
            segments.append(
                f'<span class="{name}" aria-hidden="true" '
                f'style="width:{width:.2f}%"></span>')
            text = f"{ja} {_fmt_int(count)}（{width:.1f}%）"
            legend.append(
                f'<span><i class="swatch {name}"></i>{_esc(text)}</span>')
            aria_parts.append(text)
        aria = f"{label}の内訳 n={_fmt_int(total)}: " + "、".join(aria_parts)
        sections.append(
            f'<div class="chart-label">{_esc(label)}'
            f'（n={_fmt_int(total)}）</div>'
            f'<div class="stack" role="img" aria-label="{_esc(aria)}">'
            + "".join(segments) + '</div><div class="legend">'
            + "".join(legend) + "</div>")
    if not sections:
        return ""
    return ('<section class="chart"><h3>曲名・難易度の内訳</h3>'
            + "".join(sections)
            + '<p class="chart-note">難易度は人数分を数えるため、'
              '分母が画像件数と異なる場合があります。</p></section>')


def _speed_chart(summary):
    execution = summary["execution"]
    values = []
    for key, label in (("median", "中央値"), ("p90", "p90"),
                       ("p95", "p95")):
        value = _num(execution.get(key))
        if value is not None and value >= 0:
            values.append((label, value))
    if not values:
        return ""
    scale = max(value for _, value in values) or 1
    rows = []
    for label, value in values:
        width = max(0.0, min(100.0, value / scale * 100))
        aria = f"1枚あたり{label} {_fmt_sec(value)}"
        rows.append(
            '<div class="chart-row">'
            f'<div class="chart-label">{_esc(label)}</div>'
            f'<div class="speed-track" role="img" '
            f'aria-label="{_esc(aria)}"><span class="speed-fill" '
            f'aria-hidden="true" style="width:{width:.2f}%"></span></div>'
            f'<div class="chart-value">{_esc(_fmt_sec(value))}</div></div>')
    count = _num(execution.get("count"))
    max_value = _num(execution.get("max"))
    notes = []
    if count is not None:
        notes.append(f"対象 n={_fmt_int(count)}")
    if summary.get("test_records_excluded"):
        notes.append(
            f"test {_fmt_int(summary['test_records_excluded'])}件は"
            "速度集計から除外")
    if max_value is not None:
        notes.append(f"最大 {_fmt_sec(max_value)}（外れ値のため棒の尺度外）")
    note = "／".join(notes)
    note_html = f'<p class="chart-note">{_esc(note)}</p>' if note else ""
    return ('<section class="chart"><h3>1枚あたり処理時間</h3>'
            + "".join(rows) + note_html + "</section>")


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
            f"<tr><td>{_esc(_SPLIT_LABELS.get(name, name))}</td>"
            f"<td>{_fmt_int(split.get('records'))}</td>"
            f"<td>{_fmt_int(full.get('match'))}/"
            f"{_fmt_int(full.get('total'))}"
            f'<span class="cell-sub">'
            f"（{_fmt_rate(full.get('match'), full.get('total'))}）"
            "</span></td>"
            f"<td>{_fmt_int(title.get('match'))}/"
            f"{_fmt_int(title.get('total'))}</td>"
            f"<td>{_fmt_int(split.get('no_result'))}</td></tr>")
    if not rows:
        return ""
    return ('<div class="table-wrap"><table><tr><th>split</th><th>件数</th>'
            "<th>完全一致</th><th>曲名</th><th>結果なし</th></tr>"
            + "".join(rows) + "</table></div>")


def _split_section(summary):
    rows = []
    for name in ("dev", "validation", "test", "unknown"):
        split = summary["by_split"].get(name)
        if not isinstance(split, dict) or not split.get("records"):
            continue
        full = split.get("full_match") or {}
        rows.append(_rate_row(
            _SPLIT_LABELS.get(name, name),
            full.get("match"), full.get("total")))
    chart = _rate_chart(
        "split別 完全一致率", rows,
        "橙色の線はWilson 95%区間。testはholdoutで、"
        "チューニングの判断には使いません。")
    table = _split_table(summary)
    if not chart and not table:
        return ""
    return "<h2>split別</h2>" + chart + table


def _ordered_groups(summary, key):
    groups = summary["dimensions"].get(key)
    if not isinstance(groups, dict):
        return []
    preferred = _DIMENSION_ORDER.get(key, ())
    names = [name for name in preferred if name in groups]
    names += sorted(name for name in groups if name not in preferred)
    result = []
    for name in names:
        group = groups[name]
        if isinstance(group, dict) and group.get("records"):
            result.append((name, group))
    return result


def _dimension_label(key, name):
    return _DIMENSION_LABELS.get(key, {}).get(name, name)


def _dimension_table(summary, key):
    rows = []
    for name, group in _ordered_groups(summary, key):
        full = group.get("full_match") or {}
        rows.append(
            f"<tr><td>{_esc(_dimension_label(key, name))}</td>"
            f"<td>{_fmt_int(group.get('records'))}</td>"
            f"<td>{_fmt_int(full.get('match'))}/"
            f"{_fmt_int(full.get('total'))}"
            f'<span class="cell-sub">'
            f"（{_fmt_rate(full.get('match'), full.get('total'))}）"
            "</span></td>"
            f"<td>{_esc(_fmt_ci(full.get('match'), full.get('total')))}</td>"
            f"<td>{_fmt_int(group.get('no_result'))}</td></tr>")
    if not rows:
        return ""
    return ('<div class="table-wrap"><table><tr><th>区分</th><th>件数</th>'
            "<th>完全一致</th><th>95%区間</th><th>結果なし</th></tr>"
            + "".join(rows) + "</table></div>")


def _dimension_section(summary, key, heading, note=""):
    rows = []
    for name, group in _ordered_groups(summary, key):
        full = group.get("full_match") or {}
        rows.append(_rate_row(
            _dimension_label(key, name),
            full.get("match"), full.get("total")))
    chart = _rate_chart(
        f"{heading} 完全一致率", rows,
        note or "橙色の線はWilson 95%区間。nが小さい区分ほど"
                "偶然の幅が大きいため、率だけで比べないでください。")
    table = _dimension_table(summary, key)
    if not chart and not table:
        return ""
    return f"<h2>{_esc(heading)}</h2>" + chart + table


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
        _stacked_chart(summary),
        _speed_chart(summary),
        _split_section(summary),
        _dimension_section(summary, "screen_type", "画面種別"),
        _dimension_section(summary, "chart_type", "譜面種別"),
        _dimension_section(summary, "aspect", "アスペクト比別"),
        _dimension_section(
            summary, "label_quality", "ラベル品質別",
            "Bは手入力・修正、Cは予測確定。構成が違うため、"
            "品質間の率の差をそのまま認識性能の差とは読めません。"),
        '<p><a href="../index.html">一覧へ戻る</a></p>',
    ]
    if summary["note"]:
        body.insert(2, f'<p class="sub">{_esc(summary["note"])}</p>')
    return _page(f"夜間検証 {summary['run_id']}", "".join(body))


def _trend_section(summaries):
    chronological = list(reversed(summaries))
    valid = []
    for summary in chronological:
        full = summary["overall"].get("full_match") or {}
        if _num(full.get("match")) is not None and _num(full.get("total")):
            valid.append(summary)
    note = ("各runはランダム／層別抽出のため、run間の差には標本差と"
            "レイアウト・ラベル品質・split構成の差が含まれます。"
            "95%区間とnを見て、単純な改善・悪化と断定しないでください。")
    if len(valid) < 2:
        return ("<h2>推移</h2><p class=\"sub\">runが2件以上たまると、"
                "完全一致率と中央値の推移をnと95%区間つきで表示します。"
                f"</p><p class=\"sub\">{_esc(note)}</p>")
    rate_rows = []
    for summary in valid:
        full = summary["overall"].get("full_match") or {}
        rate_rows.append(_rate_row(
            summary["run_id"], full.get("match"), full.get("total")))
    rate_chart = _rate_chart("完全一致率の推移", rate_rows, note)

    medians = []
    for summary in valid:
        median = _num(summary["execution"].get("median"))
        if median is not None and median >= 0:
            medians.append((summary, median))
    speed_chart = ""
    if len(medians) >= 2:
        scale = max(value for _, value in medians) or 1
        rows = []
        for summary, median in medians:
            width = max(0.0, min(100.0, median / scale * 100))
            count = _num(summary["execution"].get("count"))
            value = _fmt_sec(median)
            if count is not None:
                value += f"（n={_fmt_int(count)}）"
            aria = f"{summary['run_id']} 1枚あたり中央値 {value}"
            rows.append(
                '<div class="chart-row">'
                f'<div class="chart-label">{_esc(summary["run_id"])}</div>'
                f'<div class="speed-track" role="img" '
                f'aria-label="{_esc(aria)}"><span class="speed-fill" '
                f'aria-hidden="true" style="width:{width:.2f}%"></span>'
                "</div>"
                f'<div class="chart-value">{_esc(value)}</div></div>')
        speed_chart = ('<section class="chart"><h3>1枚あたり中央値の推移'
                       "</h3>" + "".join(rows)
                       + '<p class="chart-note">負荷込み実測で、'
                         '抽出構成とサーバー負荷の影響を受けます。</p>'
                         "</section>")
    return "<h2>推移</h2>" + rate_chart + speed_chart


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
    body.append(_trend_section(summaries))
    body += ['<h2>過去分</h2><div class="table-wrap">'
             '<table class="history">'
             "<tr><th>run</th><th>開始</th>"
             "<th>実行/計画</th><th>完全一致率</th><th>中央値</th>"
             "<th>状態</th></tr>", "".join(rows), "</table></div>"]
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
