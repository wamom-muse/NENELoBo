"""リザルト投稿時刻のヒートマップ集計（曜日×時間帯、JST）。

labeling manifest（records[].posted_at）や JSONL（posted_at/postedAt）を
読み、時刻だけを集計する。投稿者・曲名・数値などの個人情報は読まない・
出力しない。空き時間に検証・チューニングを回すための材料。

使い方:
  python posting_heatmap.py /app/data/labeling/tuning/phase0/manifest.json
  python posting_heatmap.py manifest.json --days 90 --png heatmap.png
"""
import argparse
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]


def parse_posted_at(value):
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST)


def extract_times(payload):
    records = []
    if isinstance(payload, dict):
        records = payload.get("records") or payload.get("items") or []
    elif isinstance(payload, list):
        records = payload
    times = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for key in ("posted_at", "postedAt", "created_at"):
            dt = parse_posted_at(rec.get(key))
            if dt:
                times.append(dt)
                break
    return times


def load_times(path):
    text = Path(path).read_text(encoding="utf-8")
    try:
        return extract_times(json.loads(text))
    except json.JSONDecodeError:
        times = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                times.extend(extract_times([json.loads(line)]))
        return times


def build_heatmap(times, days=None, now=None):
    now = now or datetime.now(JST)
    if days:
        cutoff = now - timedelta(days=days)
        times = [t for t in times if t >= cutoff]
    grid = [[0] * 24 for _ in range(7)]
    for t in times:
        grid[t.weekday()][t.hour] += 1
    return grid, len(times)


def quiet_slots(grid, top=10):
    slots = [(grid[d][h], d, h) for d in range(7) for h in range(24)]
    return sorted(slots)[:top]


def format_table(grid, total):
    lines = [f"投稿時刻ヒートマップ（JST、合計{total}件）",
             "    " + " ".join(f"{h:3d}" for h in range(24))]
    for d in range(7):
        lines.append(f"{WEEKDAYS[d]}  " + " ".join(
            f"{grid[d][h]:3d}" for h in range(24)))
    lines.append("")
    lines.append("空き時間候補（件数の少ない順）:")
    for count, d, h in quiet_slots(grid):
        lines.append(f"  {WEEKDAYS[d]}曜 {h:02d}時台: {count}件")
    hour_totals = Counter()
    for d in range(7):
        for h in range(24):
            hour_totals[h] += grid[d][h]
    lines.append("時間帯合計（少ない順）: " + ", ".join(
        f"{h:02d}時={c}" for h, c in sorted(
            hour_totals.items(), key=lambda kv: kv[1])[:8]))
    return "\n".join(lines)


def save_png(grid, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(12, 4.5))
    ax.imshow(grid, aspect="auto", cmap="viridis")
    ax.set_xticks(range(24), [f"{h}" for h in range(24)])
    ax.set_yticks(range(7), WEEKDAYS)
    ax.set_xlabel("hour (JST)")
    ax.set_title("Result posting heatmap (weekday x hour, JST)")
    for d in range(7):
        for h in range(24):
            if grid[d][h]:
                ax.text(h, d, str(grid[d][h]), ha="center", va="center",
                        fontsize=7, color="white")
    fig.tight_layout()
    fig.savefig(path, dpi=150)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="manifest JSON or JSONL path")
    parser.add_argument("--days", type=int, default=None,
                        help="直近N日だけ集計")
    parser.add_argument("--png", default=None, help="PNG出力先")
    args = parser.parse_args()
    grid, total = build_heatmap(load_times(args.input), days=args.days)
    print(format_table(grid, total))
    if args.png:
        save_png(grid, args.png)
        print(f"PNG: {args.png}")


if __name__ == "__main__":
    main()
