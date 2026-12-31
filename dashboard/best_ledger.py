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
- ランキング有効ギルドのデータだけを入れる（bot が同期する
  許可リストで絞る。未同期の間は台帳を空に保つ）。guild_id
  欠落の旧記録は、チャンネル→ギルド解決キャッシュで許可ギルド
  所属と確認できたもの、または許可ギルドのリザルトチャンネル
  投稿と分かるものだけ入れる（旧リザルトチャンネル分も拾う）

表示名は台帳行に持たず、ユーザー一覧（ディレクトリ）を別ファイルで
管理する。脱退済み・未知のユーザーは「セカイの住人#xxxx」
（ユーザーIDの sha256 先頭4桁）と表示する。
"""
import hashlib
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


def _allowed_guilds(ranking_guilds):
    """(許可ギルドID集合, {リザルトチャンネルID: ギルドID}) を返す。
    ranking_guilds が None なら (None, {})（絞り込みなし）。"""
    if ranking_guilds is None:
        return None, {}
    allowed_guild_ids = set()
    result_channel_guilds = {}
    for guild in ranking_guilds:
        if not isinstance(guild, dict):
            continue
        guild_id = str(guild["guild_id"]) if guild.get("guild_id") else None
        if guild_id:
            allowed_guild_ids.add(guild_id)
        if guild.get("result_channel_id") and guild_id:
            result_channel_guilds[str(guild["result_channel_id"])] = guild_id
    return allowed_guild_ids, result_channel_guilds


def _eligible_entry(entry, song_table):
    """対象条件（kind・創作譜面・判定合計）を満たすエントリなら
    (counts, difficulty, info, points) を、対象外なら None を返す。"""
    if not isinstance(entry, dict):
        return None
    if entry.get("kind") not in ("solo", "medley"):
        return None
    if _is_custom_chart(entry):
        return None
    resolved = _resolve_counts_and_difficulty(entry, song_table)
    if not resolved:
        return None
    counts, difficulty, info = resolved
    points = difficulty_points(
        counts, info.get("total_notes"), info.get("level"))
    if points is None:
        return None
    return counts, difficulty, info, points


def _record_guild_id(record, entry, channel_guilds,
                     result_channel_guilds):
    """記録のギルドIDを確定する。記録・エントリに無ければ
    チャンネル→ギルド解決キャッシュ、それも無ければ許可ギルドの
    リザルトチャンネル対応で補う。分からなければ None。"""
    if record.get("guild_id"):
        return str(record["guild_id"])
    if entry.get("guild_id"):
        return str(entry["guild_id"])
    channel_id = record.get("channel_id") or entry.get("channel_id")
    if not channel_id:
        return None
    channel_id = str(channel_id)
    resolved = (channel_guilds or {}).get(channel_id)
    if resolved:
        return str(resolved)
    return result_channel_guilds.get(channel_id)


def build_rows(entries, song_table, song_ids=None, ranking_guilds=None,
               channel_guilds=None, stats=None):
    """統一エントリ一覧から台帳行を作る。

    song_table は entries.load_song_data の表
    {(曲名, 難易度): {level, total_notes}}。song_ids は
    {曲名: 曲ID}（任意。無ければ song_id は None）。
    ranking_guilds はランキング有効ギルド一覧
    [{guild_id, result_channel_id}]。渡された場合はそのギルドの
    データだけを入れる（guild_id 欠落の旧記録は、channel_guilds
    {チャンネルID: ギルドID} の解決キャッシュで許可ギルド所属と
    確認できたもの、またはリザルトチャンネル一致のものだけ
    入れる）。None は絞り込みなし
    （単体テスト用。dashboard 経由では常に渡す）。
    stats を渡すと、対象条件を満たしながら帰属不明等で落ちた
    記録数を missing_attribution（チャンネル・投稿時刻の記録なし）/
    unknown_author / unknown_guild / other_guild に数える。
    戻り値は行 dict のリスト（キー順にソート済み）。
    """
    song_ids = song_ids or {}
    allowed_guild_ids, result_channel_guilds = _allowed_guilds(
        ranking_guilds)
    if stats is not None:
        for key in ("missing_attribution", "unknown_author",
                    "unknown_guild", "other_guild"):
            stats.setdefault(key, 0)
    candidates = []
    for entry in entries or []:
        eligible = _eligible_entry(entry, song_table)
        if not eligible:
            continue
        counts, difficulty, _info, points = eligible
        title = entry["song_title"]
        for record in _records_of(entry):
            if not isinstance(record, dict) or record.get("bot") == "mini":
                continue
            author_id = record.get("author_id") or entry.get("author_id")
            channel_id = record.get("channel_id") or entry.get("channel_id")
            posted_at = entries_mod.parse_datetime(record.get("posted_at"))
            if not channel_id or posted_at is None:
                # 帰属情報そのものが無い記録。育成でも特定できない
                # ため、未収録内訳で見えるように数える
                if stats is not None:
                    stats["missing_attribution"] += 1
                continue
            if not author_id:
                if stats is not None:
                    stats["unknown_author"] += 1
                continue
            guild_id = _record_guild_id(
                record, entry, channel_guilds, result_channel_guilds)
            if allowed_guild_ids is not None:
                # ランキング有効ギルド以外は台帳に入れない。
                # guild_id 欠落の旧記録は、チャンネル解決キャッシュ
                # かリザルトチャンネル対応で許可ギルド所属と
                # 確認できた場合だけ入れる
                if guild_id is None:
                    if stats is not None:
                        stats["unknown_guild"] += 1
                    continue
                if guild_id not in allowed_guild_ids:
                    if stats is not None:
                        stats["other_guild"] += 1
                    continue
            candidates.append({
                "guild_id": guild_id,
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


def attribution_targets(entries, song_table, ranking_guilds=None,
                        channel_guilds=None):
    """帰属（投稿者・ギルド）が分かれば台帳に入る記録のうち、
    Discord API で特定すべき対象を集める（キャッシュ育成用）。

    戻り値: {"author": [(channel_id, message_id), ...],
             "channel": [channel_id, ...]}
    - author: 投稿者不明のエントリ（エントリ単位。キャッシュキーは
      resolve_authors と同じ original_message_id 優先）。
      投稿者特定でギルドも一緒に分かるため、ギルド不明でもこちら。
    - channel: 投稿者は分かるがギルド不明で、チャンネル解決
      キャッシュにもリザルトチャンネル対応にも無いチャンネル。
    既に他ギルドと分かる記録、対象条件を満たさない記録、
    bot-mini は対象にしない。どちらも重複なし・投稿の古い順。
    キャッシュ済み（確定した否定含む）の除外は呼び出し側で行う。
    """
    allowed_guild_ids, result_channel_guilds = _allowed_guilds(
        ranking_guilds)
    author_targets = {}
    channel_targets = {}
    for entry in entries or []:
        if not _eligible_entry(entry, song_table):
            continue
        for record in _records_of(entry):
            if not isinstance(record, dict) or record.get("bot") == "mini":
                continue
            channel_id = record.get("channel_id") or entry.get("channel_id")
            posted_at = entries_mod.parse_datetime(record.get("posted_at"))
            if not channel_id or posted_at is None:
                continue
            channel_id = str(channel_id)
            guild_id = _record_guild_id(
                record, entry, channel_guilds, result_channel_guilds)
            if allowed_guild_ids is not None and guild_id is not None \
                    and guild_id not in allowed_guild_ids:
                continue  # 他ギルド確定分は特定しても入らない
            author_id = record.get("author_id") or entry.get("author_id")
            if not author_id:
                message_id = (entry.get("original_message_id")
                              or entry.get("message_id"))
                # author キャッシュのキーは resolve_authors と同じ
                # エントリ側チャンネルで引く
                key_channel = str(entry.get("channel_id") or channel_id)
                if message_id:
                    key = (key_channel, str(message_id))
                    if key not in author_targets \
                            or posted_at < author_targets[key]:
                        author_targets[key] = posted_at
                continue
            if guild_id is None and allowed_guild_ids is not None:
                if channel_id not in channel_targets \
                        or posted_at < channel_targets[channel_id]:
                    channel_targets[channel_id] = posted_at
    return {
        "author": [key for key, _ in sorted(
            author_targets.items(), key=lambda item: item[1])],
        "channel": [key for key, _ in sorted(
            channel_targets.items(), key=lambda item: item[1])],
    }


# ---- 保存・読み込み ----

def make_ledger(rows, source_entries, built_at=None,
                ranking_guild_ids=None):
    built_at = built_at or datetime.now(timezone.utc)
    return {
        "version": LEDGER_VERSION,
        "built_at": built_at.astimezone(timezone.utc).isoformat(),
        "source_entries": int(source_entries),
        # 構築時に使ったランキング有効ギルド一覧（未同期なら None）。
        # 許可リストが変わったら鮮度内でも再構築するための記録
        "ranking_guild_ids": (
            sorted(str(g) for g in ranking_guild_ids)
            if ranking_guild_ids is not None else None),
        "rows": rows,
    }


def save_json_atomic(path, data):
    """同一ディレクトリ内の一時ファイル経由で atomic に書く。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_ledger(path, ledger):
    save_json_atomic(path, ledger)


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


def query_rows(ledger, guild_id, channel_id=None, song_title=None,
               song_id=None, limit=1000):
    """ギルド・曲で絞って台帳行を返す。

    channel_id を渡すとそのチャンネル分だけに絞る（旧記録は
    guild_id が欠けることがあるため、チャンネル一致を正とし
    guild_id がある行だけ不一致を弾く）。
    channel_id 無しではギルド単位で引く。復刻チャレンジの
    初期順位は旧リザルトチャンネル分も含めるためで、その場合は
    guild_id が確定している行だけを返す（他ギルド混入防止）。
    """
    if not ledger:
        return []
    rows = []
    for row in ledger.get("rows") or []:
        if channel_id is not None and \
                str(row.get("channel_id") or "") != str(channel_id):
            continue
        row_guild = row.get("guild_id")
        if channel_id is None:
            if not row_guild or str(row_guild) != str(guild_id):
                continue
        elif row_guild and str(row_guild) != str(guild_id):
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


# ---- ランキング有効ギルド許可リスト ----
# 正は bot 側の設定（新曲チャレンジ ranking.enabled）。
# bot が内部APIで同期し、dashboard は永続化して再構築時の
# フィルタに使う。未同期の間は None（台帳を空に保つ安全側）。

def _is_id(value):
    return isinstance(value, str) and value.isdigit() and len(value) <= 32


def normalize_ranking_guilds(raw):
    """同期ペイロードを検証して正規化する。不正なら None。"""
    if not isinstance(raw, list) or len(raw) > 16:
        return None
    guilds = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            return None
        guild_id = str(item.get("guild_id") or "")
        if not _is_id(guild_id) or guild_id in seen:
            return None
        seen.add(guild_id)
        channel_id = item.get("result_channel_id")
        if channel_id is not None:
            channel_id = str(channel_id)
            if not _is_id(channel_id):
                return None
        guilds.append({
            "guild_id": guild_id,
            "result_channel_id": channel_id,
        })
    guilds.sort(key=lambda g: g["guild_id"])
    return guilds


def load_ranking_guilds(path):
    """許可リストを読む。無い・壊れている場合は None（未同期扱い）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return normalize_ranking_guilds(data.get("guilds"))


def save_ranking_guilds(path, guilds, now=None):
    now = now or datetime.now(timezone.utc)
    save_json_atomic(path, {
        "version": 1,
        "updated_at": now.astimezone(timezone.utc).isoformat(),
        "guilds": guilds,
    })


# ---- ユーザー一覧（ディレクトリ） ----
# 台帳行はユーザーIDだけを持ち、表示名はここで別に管理する。
# bot がランキング有効ギルドのメンバー一覧を定期同期し、
# 同期で見えなくなったユーザーは present=False（行は消さない）。

DIRECTORY_VERSION = 1


def fallback_display_name(user_id):
    """脱退済み・未知ユーザーの表示名。IDから安定して決まる
    短いハッシュ付き（ID末尾そのままは使わない）。
    bot 側 logic.js の fallbackDisplayName と一致させる。"""
    digest = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()
    return f"セカイの住人#{digest[:4]}"


def empty_directory():
    return {"version": DIRECTORY_VERSION, "guilds": {}}


def load_directory(path):
    """ユーザー一覧を読む。無い・壊れている場合は空
    （次のメンバー同期で復旧する）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return empty_directory()
    if not isinstance(data, dict) \
            or data.get("version") != DIRECTORY_VERSION \
            or not isinstance(data.get("guilds"), dict):
        return empty_directory()
    return data


def save_directory(path, directory):
    save_json_atomic(path, directory)


def normalize_members(raw):
    """メンバー同期ペイロードを検証して正規化する。不正なら None。
    空リストは全員脱退と誤認しないよう不正として扱う。"""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 20000:
        return None
    members = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            return None
        user_id = str(item.get("user_id") or "")
        if not _is_id(user_id) or user_id in seen:
            return None
        seen.add(user_id)
        names = {}
        for key in ("display_name", "username"):
            value = item.get(key)
            if value is not None and (
                    not isinstance(value, str) or len(value) > 100):
                return None
            names[key] = value or None
        members.append({"user_id": user_id, **names})
    return members


def apply_member_sync(directory, guild_id, members, now=None):
    """メンバー全一覧を反映する。載っている人は present=True で
    名前を更新し、載っていない既存ユーザーは present=False にする
    （行は消さない）。members は normalize_members 済み前提。
    戻り値は (present数, 脱退数)。"""
    now = now or datetime.now(timezone.utc)
    now_iso = now.astimezone(timezone.utc).isoformat()
    guilds = directory.setdefault("guilds", {})
    guild = guilds.setdefault(str(guild_id), {"members": {}})
    stored = guild.setdefault("members", {})
    seen = set()
    for member in members:
        user_id = member["user_id"]
        seen.add(user_id)
        stored[user_id] = {
            "display_name": member.get("display_name"),
            "username": member.get("username"),
            "present": True,
            "last_seen_at": now_iso,
        }
    departed = 0
    for user_id, record in stored.items():
        if user_id not in seen:
            record["present"] = False
            departed += 1
    guild["synced_at"] = now_iso
    return len(seen), departed


def resolve_display(directory, guild_id, user_id):
    """(表示名, 在籍中か) を返す。在籍中は現在の表示名、
    脱退済み・ディレクトリに無い場合はセカイの住人表示。"""
    record = ((directory or {}).get("guilds") or {}) \
        .get(str(guild_id), {}).get("members", {}) \
        .get(str(user_id))
    if isinstance(record, dict) and record.get("present"):
        name = record.get("display_name") or record.get("username")
        if name:
            return name, True
    return fallback_display_name(user_id), False


def join_display_names(rows, directory, guild_id):
    """台帳行へ表示名と在籍状態を join したコピーを返す。"""
    joined = []
    for row in rows:
        name, present = resolve_display(
            directory, guild_id, row.get("user_id"))
        joined.append({**row, "display_name": name, "present": present})
    return joined
