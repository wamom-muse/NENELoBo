"""リザルトエントリの読み込みと統一モデル化。

データの置き場所は2系統ある:
- labeling 画像 + .ocr.json（予測）+ ラベルJSON（確定値）。
  1人分はここに discord 情報（返信メッセージID・投稿者等）が付く。
  チーム／メドレーも今後は各画像に discord 情報が付く。
  過去投稿のバックフィル分は discord の代わりに backfill
  （channelId / messageId / authorId / postedAt の camelCase）に
  由来情報が入るため、こちらも discord 記録として読み取る
  （読まないと投稿者・チャンネル不明扱いで台帳に入らない）。
- card-states/<messageId>.json（画像カードの payload）。
  bot-mini の過去投稿や、discord 情報が付いていないチーム／メドレーは
  こちらにしか記録が無い。

両方にあるもの（.ocr.json の discord.message_id がカード状態と一致）は
画像側を正として1件にまとめ、カード状態だけのものはカードから展開する。
メドレーは曲単位のエントリに展開する。

難易度はプレイヤーごと（マルチでは人によって違う）。曲名は共通。
レベルは認識・保存せず、曲名×難易度からマスターデータ
（musics.json / musicDifficulties.json）で引いて表示用に付けるだけ。
引けない場合は level=None（レベル無し表示・楽曲Lv行なし送信）。

エントリモデル:
  {song_title, players: [{name, difficulty|None, level（マスター由来・
   表示/API用のみ）, perfect...miss, name_image_base64, disconnected}], ...}
エントリ直下の difficulty / level は持たない。メドレーは曲ごとの
エントリで players[0].difficulty を持つ。

旧形式の互換読み取り:
- 旧ラベル {song_title, difficulty, level, players:[判定数のみ]}:
  1人ならトップ難易度をそのプレイヤーへ。複数人なら配らず、
  判定合計が総ノーツ数と一意に一致する人だけ逆引きで埋め、残りは None。
- 旧予測（results[] に song_level が入る。マルチでは難易度が全員に
  コピーされている）: 判定合計から個別に逆引きを試み、一意に決まれば
  それを採用する。決まらない場合（総ノーツ数に一致なし／複数難易度で
  同数／マスターに曲が無い）は予測値を残す。コピー値が投稿者本人の
  難易度である可能性があり、合計が合わない行は送信時の総ノーツ数
  検証で止まるため、None にして全員に手入力を強いるより安全側に倒せる。
  ただし切断・全0の行は None。
- 旧card-state（players[] に song_level が入る）: song_level は捨て、
  team は旧予測と同じく個別逆引きを試みる。single / medley は
  その行の song_difficulty をそのまま使う。
- 新形式（song_level が無い予測／card-state、difficulty キーを持つ
  ラベル行）は値をそのまま信頼する（None は None のまま）。
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
COUNT_KEYS = ("perfect", "great", "good", "bad", "miss")
DIFFICULTIES = ("EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND")
CHART_TYPES = ("official", "custom", "unknown")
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


def normalize_difficulty(value):
    """難易度文字列を正規化する。不明・不正値は None。"""
    if not isinstance(value, str):
        return None
    difficulty = value.strip().upper()
    return difficulty if difficulty in DIFFICULTIES else None


def normalize_chart_type(value):
    """譜面種別を正規化する。不明・不正値は "unknown"。"""
    if isinstance(value, str) and value.strip().lower() in CHART_TYPES:
        return value.strip().lower()
    return "unknown"


def chart_fields(*holders):
    """chart_type 系フィールドを優先順に拾う。

    戻り値: {chart_type（手動ラベル優先の実効値）, chart_type_auto
    （画像マーカー等の自動判定）, custom_chart_confirmed（マーカー確定。
    手動でofficialへ変えてもランキング除外が解けない）,
    chart_type_reasons}。holders は優先順（ラベル→予測→カード等）。
    確定フラグはどの holder にあっても拾う（画像由来を正とする）。
    """
    chart_type = "unknown"
    chart_type_auto = "unknown"
    reasons = []
    confirmed = False
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        if holder.get("custom_chart_confirmed") is True:
            confirmed = True
        value = normalize_chart_type(holder.get("chart_type"))
        if chart_type == "unknown" and value != "unknown":
            chart_type = value
        raw_reasons = holder.get("chart_type_reasons")
        if isinstance(raw_reasons, list):
            for reason in raw_reasons:
                if isinstance(reason, str) and reason not in reasons:
                    reasons.append(reason)
    # 自動判定は確定フラグ・理由を持つ側（予測/カード）を正とする
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        if holder.get("custom_chart_confirmed") is True or \
                holder.get("chart_type_reasons"):
            chart_type_auto = normalize_chart_type(
                holder.get("chart_type"))
            break
    if confirmed:
        chart_type_auto = "custom"
        if chart_type == "unknown":
            chart_type = "custom"
    return {
        "chart_type": chart_type,
        "chart_type_auto": chart_type_auto,
        "custom_chart_confirmed": confirmed,
        "chart_type_reasons": reasons,
    }


def normalize_player(raw, default_name=None):
    raw = raw if isinstance(raw, dict) else {}
    player = {"name": raw.get("name") or default_name}
    # 新ラベル形式の行は difficulty キーを持つ。予測／card-state の
    # song_difficulty は呼び出し側で旧形式互換を判断してから入れる。
    player["difficulty"] = normalize_difficulty(raw.get("difficulty"))
    # level はマスター由来の表示用。attach_levels で後から付ける。
    player["level"] = None
    for key in COUNT_KEYS:
        player[key] = _int_or_none(raw.get(key))
    # マルチの名前切り抜き（PNG base64）。記号名はOCRが崩れるため
    # 行特定は切り抜き画像の目視が正。無ければ None（従来表示）。
    image = raw.get("name_image_base64")
    player["name_image_base64"] = image if isinstance(image, str) and image else None
    player["disconnected"] = bool(raw.get("disconnected"))
    return player


def player_total(player):
    """判定合計。全判定が整数でなければ None。"""
    values = [player.get(key) for key in COUNT_KEYS]
    if not all(isinstance(v, int) for v in values):
        return None
    return sum(values)


def infer_difficulty(song_title, player, song_table):
    """判定合計＝総ノーツ数で難易度を一意に逆引きする。

    一意に決まらなければ None（一致なし・複数難易度で総ノーツ数同数・
    マスターに曲が無い・切断・全0・判定欠け）。
    """
    if not song_title or not song_table or player.get("disconnected"):
        return None
    total = player_total(player)
    if not total:
        return None
    candidates = [
        difficulty for difficulty in DIFFICULTIES
        if (song_table.get((song_title, difficulty)) or {}).get(
            "total_notes") == total
    ]
    return candidates[0] if len(candidates) == 1 else None


def attach_levels(entry, song_table):
    """players[] にマスター由来の level を付ける（表示/API用のみ）。

    曲名×難易度で引けなければ None。保存はしない。isPlus の曲は
    「29+」の文字列で付ける（送信側は + を落として数値化する）。
    """
    song_table = song_table or {}
    for player in entry.get("players") or []:
        info = song_table.get(
            (entry.get("song_title"), player.get("difficulty"))) or {}
        level = info.get("level")
        if level is not None and info.get("plus"):
            level = f"{level}+"
        player["level"] = level
    return entry


def _resolve_legacy_multi_difficulties(song_title, players, predicted,
                                       song_table):
    """旧予測／旧card-state（team）の難易度をプレイヤーごとに決める。

    旧形式は1つの難易度が全員にコピーされているため鵜呑みにせず、
    判定合計から個別逆引きを試みる。一意に決まらなければ予測値を残す
    （理由はモジュール docstring 参照）。切断・全0は None。
    """
    for player, predicted_difficulty in zip(players, predicted):
        if player.get("disconnected") or player_total(player) == 0:
            player["difficulty"] = None
            continue
        player["difficulty"] = (
            infer_difficulty(song_title, player, song_table)
            or predicted_difficulty
        )


def apply_corrected(entry, corrected, song_table=None):
    """dashboard の修正済み状態（corrected）をエントリへ適用する。

    新形式 {song_title, players: [{difficulty|None, 判定...}]} と
    旧形式 {song_title, difficulty, level, players: [判定のみ]} の
    両方を読む。旧形式は旧ラベルと同じ扱い（1人はトップ難易度を
    そのプレイヤーへ、複数人は逆引きできた人だけ、level は捨てる）。
    名前切り抜き・切断フラグは元のエントリから引き継ぐ。
    """
    if not isinstance(corrected, dict):
        return entry
    entry["song_title"] = corrected.get("song_title")
    # 手動の譜面種別は実効値へ反映するが、マーカー確定
    # (custom_chart_confirmed) は画像由来を正として消さない。
    if "chart_type" in corrected:
        entry["chart_type"] = normalize_chart_type(
            corrected.get("chart_type"))
    rows = corrected.get("players") or []
    if rows:
        legacy_top_difficulty = normalize_difficulty(
            corrected.get("difficulty"))
        originals = entry.get("players") or []
        players = []
        for i, row in enumerate(rows):
            player = normalize_player(row)
            if i < len(originals):
                original = originals[i]
                player["name"] = player["name"] or original.get("name")
                if not player["name_image_base64"]:
                    player["name_image_base64"] = original.get(
                        "name_image_base64")
                player["disconnected"] = bool(original.get("disconnected"))
            if isinstance(row, dict) and "difficulty" in row:
                pass
            elif len(rows) == 1:
                player["difficulty"] = legacy_top_difficulty
            else:
                player["difficulty"] = infer_difficulty(
                    entry["song_title"], player, song_table)
            players.append(player)
        entry["players"] = players
    return attach_levels(entry, song_table)


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _filename_datetime(name):
    # bot が保存する画像名は ISO 時刻の ':' '.' を '-' に置換したもの。
    # 現在の形式は "<時刻>-<ハッシュ先頭8文字>.<拡張子>" なので
    # 先頭24文字だけでも時刻として読める。
    stem = Path(name).stem
    for candidate in (stem, stem[:24]):
        try:
            return datetime.strptime(
                candidate, "%Y-%m-%dT%H-%M-%S-%fZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            continue
    return None


def _snowflake_datetime(message_id):
    """Discord snowflake から投稿時刻を取り出す。読めなければ None。"""
    try:
        value = int(message_id)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    ms = (value >> 22) + 1420070400000
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _normalize_discord_record(raw):
    if not isinstance(raw, dict):
        return None
    return {
        "author_id": str(raw["author_id"]) if raw.get("author_id") else None,
        "guild_id": str(raw["guild_id"]) if raw.get("guild_id") else None,
        "channel_id": str(raw["channel_id"]) if raw.get("channel_id") else None,
        "message_id": str(raw["message_id"]) if raw.get("message_id") else None,
        "original_message_id": (
            str(raw["original_message_id"])
            if raw.get("original_message_id") else None
        ),
        "posted_at": parse_datetime(raw.get("posted_at")),
        "bot": raw.get("bot") if isinstance(raw.get("bot"), str) else None,
    }


def _backfill_record(prediction):
    """バックフィル由来情報（backfill）を discord 記録形式で返す。

    bot/backfill-result-history.js が書く camelCase 形式
    {channelId, messageId, authorId, postedAt}。messageId は
    bot の返信ではなく元の投稿そのものなので、message_id と
    original_message_id の両方に入れる。ギルドは記録されて
    いないため None（チャンネル解決キャッシュで補う）。
    """
    raw = (prediction or {}).get("backfill")
    if not isinstance(raw, dict):
        return None
    return _normalize_discord_record({
        "author_id": raw.get("authorId") or raw.get("author_id"),
        "guild_id": raw.get("guildId") or raw.get("guild_id"),
        "channel_id": raw.get("channelId") or raw.get("channel_id"),
        "message_id": raw.get("messageId") or raw.get("message_id"),
        "original_message_id": (
            raw.get("messageId") or raw.get("message_id")),
        "posted_at": raw.get("postedAt") or raw.get("posted_at"),
        "bot": None,
    })


def _discord_records(prediction):
    """現在の discord 情報と discord_history（再投稿前の記録）を返す。

    同じ画像の再投稿では discord が最新へ上書きされ、旧記録は
    discord_history へ退避される。新曲チャレンジのように
    「期間内の最初の投稿」で判定したい側のために両方を渡す。
    バックフィル由来情報も最古の記録として末尾に付ける
    （discord と同じメッセージなら重複させない）。
    """
    records = []
    current = _normalize_discord_record((prediction or {}).get("discord"))
    if current:
        records.append(current)
    for raw in (prediction or {}).get("discord_history") or []:
        record = _normalize_discord_record(raw)
        if record:
            records.append(record)
    backfill = _backfill_record(prediction)
    if backfill and not any(
            r.get("message_id") == backfill.get("message_id")
            and r.get("channel_id") == backfill.get("channel_id")
            for r in records):
        records.append(backfill)
    return records


def _entry_from_image(image_path, prediction, label, song_table=None):
    name = image_path.name
    discord = (prediction or {}).get("discord") or {}
    results = (prediction or {}).get("results") or []
    ok_results = [r for r in results if isinstance(r, dict) and not r.get("error")]
    fmt = discord.get("format") or ""

    if label:
        song_title = label.get("song_title") or None
        rows = label.get("players") or []
        # 旧ラベルはトップに difficulty / level を持つ（level は捨てる）
        legacy_top_difficulty = normalize_difficulty(label.get("difficulty"))
        players = []
        for i, row in enumerate(rows):
            player = normalize_player(row)
            if i < len(ok_results):
                player["name"] = ok_results[i].get("name") or player["name"]
                if not player["name_image_base64"]:
                    image = ok_results[i].get("name_image_base64")
                    if isinstance(image, str) and image:
                        player["name_image_base64"] = image
                player["disconnected"] = bool(
                    ok_results[i].get("disconnected"))
            if isinstance(row, dict) and "difficulty" in row:
                pass  # 新形式: 行の難易度（None 可）をそのまま使う
            elif len(rows) == 1:
                # 旧ラベル1人: トップ難易度をそのプレイヤーへ
                player["difficulty"] = legacy_top_difficulty
            else:
                # 旧ラベル複数人: トップ難易度は配らず、逆引きできた
                # 人だけ埋めて残りは None（確定値なので予測値の
                # フォールバックはしない）
                player["difficulty"] = infer_difficulty(
                    song_title, player, song_table)
            players.append(player)
        label_source = label.get("source")
    else:
        first = ok_results[0] if ok_results else {}
        song_title = first.get("song_title")
        players = [normalize_player(r) for r in ok_results]
        predicted = [normalize_difficulty(r.get("song_difficulty"))
                     for r in ok_results]
        # 旧予測は song_level を持つ（マルチでは難易度が全員コピー）
        legacy = any("song_level" in r for r in ok_results)
        if legacy and len(players) > 1:
            _resolve_legacy_multi_difficulties(
                song_title, players, predicted, song_table)
        else:
            for player, difficulty in zip(players, predicted):
                player["difficulty"] = (
                    None if player.get("disconnected") else difficulty)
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

    # discord 情報が無いバックフィル分は backfill 由来情報で補う
    backfill = _backfill_record(prediction) or {}

    def _field(key):
        value = discord.get(key) or backfill.get(key)
        return str(value) if value else None

    posted_at = (
        parse_datetime(discord.get("posted_at"))
        or backfill.get("posted_at")
        or parse_datetime((prediction or {}).get("recognized_at"))
        or _filename_datetime(name)
        or datetime.fromtimestamp(image_path.stat().st_mtime, tz=timezone.utc)
    )
    return attach_levels({
        "key": f"img:{name}",
        "kind": kind,
        "image_name": name,
        "song_title": song_title,
        "players": players,
        "author_id": _field("author_id"),
        "posted_at": posted_at,
        "channel_id": _field("channel_id"),
        "message_id": _field("message_id"),
        "original_message_id": _field("original_message_id"),
        "guild_id": _field("guild_id"),
        "format": fmt or None,
        "label_source": label_source,
        "has_label": label is not None,
        **chart_fields(label, ok_results[0] if ok_results else None,
                       prediction),
        "discord_records": _discord_records(prediction),
    }, song_table)


def _entries_from_card_state(message_id, state, song_table=None):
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
    base["discord_records"] = [{
        "author_id": base["author_id"],
        "guild_id": base["guild_id"],
        "channel_id": base["channel_id"],
        "message_id": base["message_id"],
        "original_message_id": base["original_message_id"],
        "posted_at": base["posted_at"],
        "bot": state.get("bot") if isinstance(state.get("bot"), str) else None,
    }]
    def card_player(raw):
        player = normalize_player(raw)
        if isinstance(raw, dict) and "song_difficulty" in raw:
            player["difficulty"] = normalize_difficulty(
                raw.get("song_difficulty"))
        if player.get("disconnected"):
            player["difficulty"] = None
        return player

    if card_type == "medley":
        # メドレーは曲ごとのエントリ。players[0].difficulty がその曲の
        # 難易度。旧形式の song_level は捨て、level はマスターから引く
        entries = []
        for i, raw in enumerate(players_raw):
            entries.append(attach_levels({
                **base,
                "key": f"card:{message_id}:{i}",
                "kind": "medley",
                "image_name": image_names[i] if i < len(image_names) else None,
                "medley_index": i,
                "song_title": raw.get("song_title"),
                **chart_fields(raw, state),
                "players": [card_player(raw)],
            }, song_table))
        return entries
    first = players_raw[0]
    song_title = first.get("song_title")
    players = [card_player(r) for r in players_raw]
    # 旧card-state（song_level 入り）の team は難易度が全員コピーされて
    # いるため、旧予測と同じく個別逆引きを試みる
    legacy = any(isinstance(r, dict) and "song_level" in r
                 for r in players_raw)
    if legacy and len(players) > 1:
        _resolve_legacy_multi_difficulties(
            song_title, players,
            [p["difficulty"] for p in players], song_table)
    return [attach_levels({
        **base,
        "key": f"card:{message_id}",
        "kind": "multi" if card_type == "team" or len(players_raw) > 1 else "solo",
        "image_name": image_names[0] if image_names else None,
        "song_title": song_title,
        **chart_fields(first, state),
        "players": players,
    }, song_table)]


def load_entries(images_dir, card_state_dir, song_table=None, window=None):
    """全エントリを読み込む（投稿者フィルタ・期限フィルタは呼び出し側）。

    song_table は load_song_data の表 {(曲名, 難易度): {level,
    total_notes}}。旧形式の難易度逆引きと level 付与に使う。
    無ければ逆引き・level 付与なしで読む。

    window=(開始, 終了) を渡すと、ファイル名の時刻（画像）と
    snowflake の時刻（card-state）で範囲外を読み飛ばす。
    ランキング集計のように期間が決まっている読み取りで、
    全件走査を避けるためのもの。時刻が読めないファイルは
    安全側で読み込む。呼び出し側は投稿時刻とのずれを見込んで
    window を少し広げて渡すこと。
    """
    images_dir = Path(images_dir)
    card_state_dir = Path(card_state_dir)
    entries = []
    covered_message_ids = set()

    def in_window(moment):
        if window is None or moment is None:
            return True
        return window[0] <= moment <= window[1]

    if images_dir.is_dir():
        for image_path in sorted(images_dir.iterdir()):
            if not image_path.is_file() or image_path.suffix.lower() not in IMAGE_EXTS:
                continue
            if not in_window(_filename_datetime(image_path.name)):
                continue
            prediction = _load_json(
                images_dir / (image_path.name + ".ocr.json"))
            if prediction is None:
                continue
            label = _load_json(images_dir / (image_path.name + ".json"))
            entry = _entry_from_image(
                image_path, prediction, label, song_table)
            entries.append(entry)
            if entry["message_id"]:
                covered_message_ids.add(entry["message_id"])

    if card_state_dir.is_dir():
        for state_path in sorted(card_state_dir.glob("*.json")):
            message_id = state_path.stem
            if message_id in covered_message_ids:
                continue
            if not in_window(_snowflake_datetime(message_id)):
                continue
            state = _load_json(state_path)
            if state is None:
                continue
            entries.extend(
                _entries_from_card_state(message_id, state, song_table))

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

    戻り値: (titles, {(曲名, 難易度): {"level": int, "plus": bool,
    "total_notes": int}})。level は数値のまま（点数計算用）。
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
                "plus": d.get("isPlus") is True,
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
