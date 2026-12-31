"""自己ベスト台帳。

全楽曲について「ギルド × チャンネル × 曲 × ユーザー × 難易度」
ごとの自己ベスト判定数を常時保管する集約キャッシュ。正は
labeling 側データ（dashboard/entries.py の統一エントリ）で、
台帳は全走査再構築でいつでも作り直せる。将来の復刻チャレンジで
過去ベストを初期順位へ入れるために使う。

自己ベストの判定は新曲チャレンジと同じ点数基準
（bot/announcement-ranking/logic.js の difficultyCap / bandRatio）。
点数自体は保存せず、判定数と由来情報だけを残す。参照側が
同じ式で点数を計算する。両実装がずれないよう、代表値を
test_best_ledger.py で固定している。

対象条件もランキングと揃える:
- kind が solo / medley（対戦は1人結果として solo / medley に現れる）
- bot-mini 経由は除外
- 創作譜面（custom_chart_confirmed / chart_type=custom）は除外
- 曲名が特定でき、判定合計がその難易度の総ノーツ数と一致
  （難易度不明でも総ノーツ数と一意に一致すればその難易度）
- 同じ画像の再投稿はチャンネル内で最も早い投稿だけを数える
- 同点の自己ベストは先に達成した方を残す
"""
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import entries as entries_mod

COUNT_KEYS = entries_mod.COUNT_KEYS
DIFFICULTIES = entries_mod.DIFFICULTIES
LEDGER_VERSION = 1
# 同点判定の許容誤差。浮動小数の計算順序差で同点が割れないようにする
POINTS_EPSILON = 1e-9


# ---- 点数（bot/announcement-ranking/logic.js と一致させる） ----

def achievement_rate(counts, total_notes):
    """既存の101%式。AP は 101.0000% になる。"""
    try:
        total = float(total_notes)
        perfect = float(counts["perfect"])
        great = float(counts["great"])
        good = float(counts["good"])
    except (KeyError, TypeError, ValueError):
        return None
    if total <= 0:
        return None
    return ((perfect * 100 + great * 75 + good * 50) / (total * 100)) * 101


def is_ap(counts, total_notes):
    return counts.get("perfect") == total_notes and all(
        counts.get(k) == 0 for k in COUNT_KEYS[1:])


def is_fc(counts):
    return counts.get("bad") == 0 and counts.get("miss") == 0


def difficulty_cap(level):
    """難易度ごとの枠（満点）。譜面レベル^1.5 ÷ 4。"""
    try:
        value = float(level)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return (value ** 1.5) / 4


def _clamp01(value):
    return min(1.0, max(0.0, value))


def band_ratio(rate, ap, fc):
    """枠内の割合。AP100%、FC75〜95%、クリア15〜25%（線形補間）。"""
    if ap:
        return 1.0
    if fc:
        return 0.75 + 0.20 * _clamp01((rate - 98) / 3)
    return 0.15 + 0.10 * _clamp01((rate - 95) / 6)


def difficulty_points(counts, total_notes, level):
    """難易度1つ分の点数。計算できなければ None。"""
    rate = achievement_rate(counts, total_notes)
    cap = difficulty_cap(level)
    if rate is None or cap is None:
        return None
    return cap * band_ratio(
        rate, is_ap(counts, total_notes), is_fc(counts))


# ---- 候補抽出 ----

def _is_custom_chart(entry):
    holders = [entry]
    players = entry.get("players") or []
    if players:
        holders.append(players[0])
    return any(
        isinstance(h, dict) and (
            h.get("custom_chart_confirmed") is True
            or h.get("chart_type") == "custom")
        for h in holders)


def _resolve_counts_and_difficulty(entry, song_table):
    """判定数と難易度を確定する。ランキングの
    resolveCountsAndDifficulty と同じ規則。対象外なら None。"""
    players = entry.get("players") or []
    if len(players) != 1:
        return None
    player = players[0]
    counts = {}
    for key in COUNT_KEYS:
        value = player.get(key)
        if not isinstance(value, int) or isinstance(value, bool) \
                or value < 0:
            return None
        counts[key] = value
    title = entry.get("song_title")
    if not title:
        return None
    total = sum(counts.values())
    difficulty = entries_mod.normalize_difficulty(player.get("difficulty"))
    if difficulty:
        info = song_table.get((title, difficulty))
        if not info or info.get("total_notes") != total:
            return None
        return counts, difficulty, info
    matched = [
        d for d in DIFFICULTIES
        if (song_table.get((title, d)) or {}).get("total_notes") == total]
    if len(matched) != 1:
        return None
    difficulty = matched[0]
    return counts, difficulty, song_table[(title, difficulty)]


def _records_of(entry):
    records = entry.get("discord_records")
    if isinstance(records, list) and records:
        return records
    return [{
        "author_id": entry.get("author_id"),
        "guild_id": entry.get("guild_id"),
        "channel_id": entry.get("channel_id"),
        "message_id": entry.get("message_id"),
        "original_message_id": entry.get("original_message_id"),
        "posted_at": entry.get("posted_at"),
        "bot": None,
    }]


def build_rows(entries, song_table, song_ids=None):
    """統一エントリ一覧から台帳行を作る。

    song_table は entries.load_song_data の表
    {(曲名, 難易度): {level, total_notes}}。song_ids は
    {曲名: 曲ID}（任意。無ければ song_id は None）。
    戻り値は行 dict のリスト（キー順にソート済み）。
    """
    song_ids = song_ids or {}
    candidates = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") not in ("solo", "medley"):
            continue
        if _is_custom_chart(entry):
            continue
        resolved = _resolve_counts_and_difficulty(entry, song_table)
        if not resolved:
            continue
        counts, difficulty, info = resolved
        points = difficulty_points(
            counts, info.get("total_notes"), info.get("level"))
        if points is None:
            continue
        title = entry["song_title"]
        for record in _records_of(entry):
            if not isinstance(record, dict) or record.get("bot") == "mini":
                continue
            author_id = record.get("author_id") or entry.get("author_id")
            channel_id = record.get("channel_id") or entry.get("channel_id")
            posted_at = entries_mod.parse_datetime(record.get("posted_at"))
            if not author_id or not channel_id or posted_at is None:
                continue
            candidates.append({
                "guild_id": (str(record["guild_id"])
                             if record.get("guild_id")
                             else (str(entry["guild_id"])
                                   if entry.get("guild_id") else None)),
                "channel_id": str(channel_id),
                "song_id": song_ids.get(title),
                "song_title": title,
                "user_id": str(author_id),
                "difficulty": difficulty,
                **counts,
                "posted_at": posted_at,
                "message_id": (str(record["message_id"])
                               if record.get("message_id") else None),
                "original_message_id": (
                    str(record["original_message_id"])
                    if record.get("original_message_id") else None),
                "entry_key": entry.get("key"),
                "image_name": entry.get("image_name"),
                "_points": points,
            })

    # 同じ画像の再投稿はチャンネル内で最も早い投稿だけを数える
    # （ランキングの画像重複排除と同じ考え方。他人の画像の
    # 再投稿で自己ベストを奪えないようにもなる）
    candidates.sort(key=lambda c: c["posted_at"])
    seen_images = set()
    best = {}
    for cand in candidates:
        image_key = cand["image_name"] or cand["entry_key"]
        if image_key:
            dedupe_key = (image_key, cand["channel_id"])
            if dedupe_key in seen_images:
                continue
            seen_images.add(dedupe_key)
        key = (cand["guild_id"], cand["channel_id"], cand["song_title"],
               cand["user_id"], cand["difficulty"])
        current = best.get(key)
        # 投稿順に処理しているので、同点は先に達成した方が残る
        if current is None \
                or cand["_points"] > current["_points"] + POINTS_EPSILON:
            best[key] = cand

    rows = []
    for cand in best.values():
        row = {k: v for k, v in cand.items() if not k.startswith("_")}
        row["posted_at"] = cand["posted_at"].astimezone(
            timezone.utc).isoformat()
        rows.append(row)
    rows.sort(key=lambda r: (
        r["guild_id"] or "", r["channel_id"], r["song_title"],
        r["user_id"], DIFFICULTIES.index(r["difficulty"])))
    return rows


# ---- 保存・読み込み ----

def make_ledger(rows, source_entries, built_at=None):
    built_at = built_at or datetime.now(timezone.utc)
    return {
        "version": LEDGER_VERSION,
        "built_at": built_at.astimezone(timezone.utc).isoformat(),
        "source_entries": int(source_entries),
        "rows": rows,
    }


def save_ledger(path, ledger):
    """同一ディレクトリ内の一時ファイル経由で atomic に書く。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(ledger, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_ledger(path):
    """台帳を読む。無い・壊れている・形が違う場合は None
    （呼び出し側が再構築で復旧する）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) \
            or data.get("version") != LEDGER_VERSION \
            or not isinstance(data.get("rows"), list) \
            or entries_mod.parse_datetime(data.get("built_at")) is None:
        return None
    if not all(isinstance(row, dict) for row in data["rows"]):
        return None
    return data


def ledger_age_seconds(ledger, now=None):
    if not ledger:
        return None
    built_at = entries_mod.parse_datetime(ledger.get("built_at"))
    if built_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    return (now - built_at).total_seconds()


def query_rows(ledger, guild_id, channel_id, song_title=None,
               song_id=None, limit=1000):
    """ギルド・チャンネル・曲で絞って台帳行を返す。

    旧記録は guild_id が欠けることがある。チャンネル一致を正とし、
    guild_id がある行だけ不一致を弾く（ランキングと同じ扱い）。
    """
    if not ledger:
        return []
    rows = []
    for row in ledger.get("rows") or []:
        if str(row.get("channel_id") or "") != str(channel_id):
            continue
        row_guild = row.get("guild_id")
        if row_guild and str(row_guild) != str(guild_id):
            continue
        if song_title is not None and row.get("song_title") != song_title:
            continue
        if song_id is not None and row.get("song_id") != song_id:
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def load_song_ids(assets_dir):
    """musics.json から {曲名: 曲ID} を作る。読めなければ空。"""
    musics = entries_mod._load_json_list(Path(assets_dir) / "musics.json")
    ids = {}
    for song in musics or []:
        if isinstance(song, dict) and song.get("title") \
                and isinstance(song.get("id"), int):
            ids.setdefault(song["title"], song["id"])
    return ids
