"""リザルトエントリの読み込みと統一モデル化。

データの置き場所は2系統ある:
- labeling 画像 + .ocr.json（予測）+ ラベルJSON（確定値）。
  1人分はここに discord 情報（返信メッセージID・投稿者等）が付く。
  チーム／メドレーも今後は各画像に discord 情報が付く。
- card-states/<messageId>.json（画像カードの payload）。
  bot-mini の過去投稿や、discord 情報が付いていないチーム／メドレーは
  こちらにしか記録が無い。

両方にあるもの（.ocr.json の discord.message_id がカード状態と一致）は
画像側を正として1件にまとめ、カード状態だけのものはカードから展開する。
メドレーは曲単位のエントリに展開する。
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
COUNT_KEYS = ("perfect", "great", "good", "bad", "miss")
EXPIRY_DAYS = 30


def parse_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def normalize_player(raw, default_name=None):
    raw = raw if isinstance(raw, dict) else {}
    player = {"name": raw.get("name") or default_name}
    for key in COUNT_KEYS:
        player[key] = _int_or_none(raw.get(key))
    # マルチの名前切り抜き（PNG base64）。記号名はOCRが崩れるため
    # 行特定は切り抜き画像の目視が正。無ければ None（従来表示）。
    image = raw.get("name_image_base64")
    player["name_image_base64"] = image if isinstance(image, str) and image else None
    player["disconnected"] = bool(raw.get("disconnected"))
    return player


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _filename_datetime(name):
    # bot が保存する画像名は ISO 時刻の ':' '.' を '-' に置換したもの
    stem = Path(name).stem
    try:
        return datetime.strptime(stem, "%Y-%m-%dT%H-%M-%S-%fZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def _entry_from_image(image_path, prediction, label):
    name = image_path.name
    discord = (prediction or {}).get("discord") or {}
    results = (prediction or {}).get("results") or []
    ok_results = [r for r in results if isinstance(r, dict) and not r.get("error")]
    fmt = discord.get("format") or ""

    if label:
        song_title = label.get("song_title") or None
        difficulty = (label.get("difficulty") or "").upper() or None
        level = label.get("level")
        players = []
        for i, row in enumerate(label.get("players") or []):
            player = normalize_player(row)
            if i < len(ok_results):
                player["name"] = ok_results[i].get("name") or player["name"]
                if not player["name_image_base64"]:
                    image = ok_results[i].get("name_image_base64")
                    if isinstance(image, str) and image:
                        player["name_image_base64"] = image
                player["disconnected"] = bool(
                    ok_results[i].get("disconnected"))
            players.append(player)
        label_source = label.get("source")
    else:
        first = ok_results[0] if ok_results else {}
        song_title = first.get("song_title")
        difficulty = (first.get("song_difficulty") or "").upper() or None
        level = first.get("song_level")
        players = [normalize_player(r) for r in ok_results]
        label_source = None

    if fmt.startswith("medley"):
        kind = "medley"
    elif len(players) > 1 or fmt.startswith("team"):
        kind = "multi"
    else:
        kind = "solo"
    if not players:
        # 認識失敗。修正フォームで入力できるよう空の1行を用意する
        players = [normalize_player({})]
        kind = "solo"

    posted_at = (
        parse_datetime(discord.get("posted_at"))
        or parse_datetime((prediction or {}).get("recognized_at"))
        or _filename_datetime(name)
        or datetime.fromtimestamp(image_path.stat().st_mtime, tz=timezone.utc)
    )
    return {
        "key": f"img:{name}",
        "kind": kind,
        "image_name": name,
        "song_title": song_title,
        "difficulty": difficulty,
        "level": level,
        "players": players,
        "author_id": str(discord["author_id"]) if discord.get("author_id") else None,
        "posted_at": posted_at,
        "channel_id": str(discord["channel_id"]) if discord.get("channel_id") else None,
        "message_id": str(discord["message_id"]) if discord.get("message_id") else None,
        "original_message_id": (
            str(discord["original_message_id"])
            if discord.get("original_message_id") else None
        ),
        "guild_id": str(discord["guild_id"]) if discord.get("guild_id") else None,
        "format": fmt or None,
        "label_source": label_source,
        "has_label": label is not None,
    }


def _entries_from_card_state(message_id, state):
    players_raw = state.get("players") or []
    if not players_raw:
        return []
    card_type = state.get("type") or "single"
    image_names = state.get("image_names") or []
    base = {
        "author_id": str(state["author_id"]) if state.get("author_id") else None,
        "posted_at": parse_datetime(state.get("posted_at"))
        or parse_datetime(state.get("created_at")),
        "channel_id": str(state["channel_id"]) if state.get("channel_id") else None,
        "message_id": str(message_id),
        "original_message_id": (
            str(state["original_message_id"])
            if state.get("original_message_id") else None
        ),
        "guild_id": str(state["guild_id"]) if state.get("guild_id") else None,
        "format": f"{card_type}-card",
        "label_source": None,
        "has_label": False,
    }
    if card_type == "medley":
        entries = []
        for i, raw in enumerate(players_raw):
            entries.append({
                **base,
                "key": f"card:{message_id}:{i}",
                "kind": "medley",
                "image_name": image_names[i] if i < len(image_names) else None,
                "song_title": raw.get("song_title"),
                "difficulty": (raw.get("song_difficulty") or "").upper() or None,
                "level": raw.get("song_level"),
                "players": [normalize_player(raw)],
            })
        return entries
    first = players_raw[0]
    return [{
        **base,
        "key": f"card:{message_id}",
        "kind": "multi" if card_type == "team" or len(players_raw) > 1 else "solo",
        "image_name": image_names[0] if image_names else None,
        "song_title": first.get("song_title"),
        "difficulty": (first.get("song_difficulty") or "").upper() or None,
        "level": first.get("song_level"),
        "players": [normalize_player(r) for r in players_raw],
    }]


def load_entries(images_dir, card_state_dir):
    """全エントリを読み込む（投稿者フィルタ・期限フィルタは呼び出し側）。"""
    images_dir = Path(images_dir)
    card_state_dir = Path(card_state_dir)
    entries = []
    covered_message_ids = set()

    if images_dir.is_dir():
        for image_path in sorted(images_dir.iterdir()):
            if not image_path.is_file() or image_path.suffix.lower() not in IMAGE_EXTS:
                continue
            prediction = _load_json(
                images_dir / (image_path.name + ".ocr.json"))
            if prediction is None:
                continue
            label = _load_json(images_dir / (image_path.name + ".json"))
            entry = _entry_from_image(image_path, prediction, label)
            entries.append(entry)
            if entry["message_id"]:
                covered_message_ids.add(entry["message_id"])

    if card_state_dir.is_dir():
        for state_path in sorted(card_state_dir.glob("*.json")):
            message_id = state_path.stem
            if message_id in covered_message_ids:
                continue
            state = _load_json(state_path)
            if state is None:
                continue
            entries.extend(_entries_from_card_state(message_id, state))

    entries.sort(key=lambda e: e["posted_at"] or datetime.min.replace(
        tzinfo=timezone.utc), reverse=True)
    return entries


def is_within_expiry(entry, now=None):
    posted_at = entry.get("posted_at")
    if posted_at is None:
        return False
    now = now or datetime.now(timezone.utc)
    return posted_at >= now - timedelta(days=EXPIRY_DAYS)


def days_left(entry, now=None):
    posted_at = entry.get("posted_at")
    if posted_at is None:
        return 0
    now = now or datetime.now(timezone.utc)
    remaining = posted_at + timedelta(days=EXPIRY_DAYS) - now
    return max(0, remaining.days)


def load_song_data(assets_dir):
    """musics.json / musicDifficulties.json から曲データ表を作る。

    戻り値: (titles, {(曲名, 難易度): {"level": int, "total_notes": int}})
    読めない場合は空を返す（検証をスキップする）。
    """
    assets_dir = Path(assets_dir)
    titles = []
    table = {}
    musics = _load_json_list(assets_dir / "musics.json")
    if musics is None:
        return titles, table
    by_id = {}
    for song in musics:
        if isinstance(song, dict) and song.get("title"):
            titles.append(song["title"])
            by_id[song.get("id")] = song["title"]
    diffs = _load_json_list(assets_dir / "musicDifficulties.json") or []
    for d in diffs:
        if not isinstance(d, dict):
            continue
        title = by_id.get(d.get("musicId"))
        difficulty = str(d.get("musicDifficulty") or "").upper()
        if title and difficulty:
            table[(title, difficulty)] = {
                "level": d.get("playLevel"),
                "total_notes": d.get("totalNoteCount"),
            }
    return titles, table


def _load_json_list(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else None
    except Exception:
        return None
