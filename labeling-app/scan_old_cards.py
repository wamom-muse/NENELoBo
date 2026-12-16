#!/usr/bin/env python3
"""チーム／メドレー含む過去カードメッセージを遡って調査・再描画する。

画像カードは 1280x720 横長＋M PLUS 1 に変更済みだが、チーム／メドレーの
旧カードは時期により記録が異なる:
- PR #47 反映後: カード状態（data/card-states/<messageId>.json）に
  channel_id がある
- PR #45〜#47 の間: 状態にメッセージIDのみで channel_id が無い
- それ以前: 状態自体が無い

このスクリプトは、カード状態を分類し、候補チャンネルの履歴を遡って
状態のメッセージIDと一致する投稿（確定マッチ）を特定する。状態に無い
自bot投稿でカードらしいものは「候補」として、返信参照先の元投稿と
教師データ（.ocr.json の recognized_at）から厳密一致で復元できるかを
判定する。--execute は確定マッチ分、--execute-candidates は厳密一致で
復元できた候補分だけを再描画する（両方指定も可）。曖昧な候補は
「復元不可」として理由を表示し、編集対象にしない。

候補チャンネルは .ocr.json の discord.channel_id 集合、--channel 指定、
環境変数 OLD_CARD_CHANNEL_IDS（カンマ区切り）の和集合。トークンは
DISCORD_TOKEN と、あれば MINI_DISCORD_TOKEN を使い、GET /users/@me で
自botのユーザーIDを特定して自投稿だけを対象にする（bot-mini 投稿は
mini のトークンで編集する）。

既定は dry-run（調査と一覧のみ。ファイル変更も編集もしない）。

使い方（labeling-app コンテナ内）:
    python scan_old_cards.py            # dry-run（履歴スキャン＋復元判定）
    python scan_old_cards.py --execute  # 確定マッチ分だけ再描画
    python scan_old_cards.py --execute-candidates
                                        # 復元できた候補分だけ再描画
"""
import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord_edit
import label_format

JST = timezone(timedelta(hours=9))

DEFAULT_DIR = Path(
    os.environ.get(
        "LABELING_IMAGES_DIR",
        str(Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
            / "images"),
    )
)

TARGET_WIDTH = 1280
TARGET_HEIGHT = 720


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_states(state_dir):
    """カード状態を読み、分類用 dict のリストと読めなかった件数を返す。"""
    states = []
    unreadable = 0
    state_dir = Path(state_dir)
    if not state_dir.is_dir():
        return states, unreadable
    for state_path in sorted(state_dir.glob("*.json")):
        message_id = state_path.name[: -len(".json")]
        try:
            state = _load_json(state_path)
        except Exception:
            unreadable += 1
            continue
        if not isinstance(state, dict):
            unreadable += 1
            continue
        created_at = state.get("created_at")
        if not created_at:
            created_at = datetime.fromtimestamp(
                state_path.stat().st_mtime, tz=JST).isoformat(
                    timespec="seconds")
        states.append({
            "message_id": message_id,
            "state": state,
            "state_path": state_path,
            "kind": state.get("type") or "unknown",
            "channel_id": (str(state["channel_id"])
                           if state.get("channel_id") else None),
            "rate_mode": state.get("rate_mode")
            if state.get("rate_mode") in ("100", "101") else "100",
            "created_at": created_at,
        })
    return states, unreadable


def collect_candidate_channels(images_dir, extra_channels=(), env=None):
    """候補チャンネルIDの集合を返す（.ocr.json 記録＋指定＋環境変数）。"""
    env = os.environ if env is None else env
    channels = set()
    images_dir = Path(images_dir)
    if images_dir.is_dir():
        for ocr_path in sorted(images_dir.glob("*.ocr.json")):
            try:
                prediction = _load_json(ocr_path)
            except Exception:
                continue
            if not isinstance(prediction, dict):
                continue
            discord_info = prediction.get("discord")
            if isinstance(discord_info, dict) \
                    and discord_info.get("channel_id"):
                channels.add(str(discord_info["channel_id"]))
    for channel_id in extra_channels or ():
        if channel_id:
            channels.add(str(channel_id))
    for channel_id in (env.get("OLD_CARD_CHANNEL_IDS") or "").split(","):
        channel_id = channel_id.strip()
        if channel_id:
            channels.add(channel_id)
    return channels


def get_bot_user_id(token):
    """GET /users/@me で bot 自身のユーザーIDを返す。失敗時は None。"""
    if not token:
        return None
    status, resp = discord_edit._api_request(
        "GET", "/users/@me", token=token)
    if status == 200 and isinstance(resp, dict) and resp.get("id"):
        return str(resp["id"])
    return None


def fetch_channel_history(channel_id, tokens, max_pages=3, interval=1.0,
                          sleep=time.sleep):
    """チャンネル履歴を新しい順にページング取得する。

    tokens のうち読めた最初のトークンで取得する。
    (メッセージのリスト, エラー理由 or None) を返す。
    """
    last_error = "トークンが無い"
    for token in tokens:
        if not token:
            continue
        messages = []
        before = None
        error = None
        for page in range(max(1, max_pages)):
            if page and interval > 0:
                sleep(interval)
            path = f"/channels/{channel_id}/messages?limit=100"
            if before:
                path += f"&before={before}"
            status, resp = discord_edit._api_request(
                "GET", path, token=token)
            if status != 200 or not isinstance(resp, list):
                error = (f"HTTP {status}: {resp}" if status
                         else str(resp))
                break
            messages.extend(resp)
            if len(resp) < 100:
                break
            before = resp[-1].get("id")
            if not before:
                break
        if error is None:
            return messages, None
        last_error = error
    return [], last_error


def _image_attachments(message):
    result = []
    for att in message.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        content_type = att.get("content_type") or ""
        filename = (att.get("filename") or "").lower()
        if content_type.startswith("image/") or filename.endswith(
                (".png", ".jpg", ".jpeg", ".webp", ".gif")):
            result.append(att)
    return result


def _is_converted(message):
    """添付が既に 1280x720 なら変換済みとみなす。"""
    return any(
        att.get("width") == TARGET_WIDTH
        and att.get("height") == TARGET_HEIGHT
        for att in _image_attachments(message)
    )


def _looks_like_old_card(message):
    """旧カードらしい画像添付か（1280x720 でない、カード寸法）。"""
    for att in _image_attachments(message):
        width, height = att.get("width"), att.get("height")
        if width == TARGET_WIDTH and height == TARGET_HEIGHT:
            continue
        if (att.get("filename") or "").lower() == "result-card.png":
            return True
        if isinstance(width, int) and isinstance(height, int) \
                and width >= 500 and height > 0 \
                and 0.8 <= width / height <= 1.6:
            return True
    return False


def _has_score_embed(message):
    for embed in message.get("embeds") or []:
        if not isinstance(embed, dict):
            continue
        title = embed.get("title") or ""
        if "スコア・達成率" in title or "メドレースコア" in title:
            return True
    return False


def classify(states, history_messages, bot_user_ids):
    """確定マッチ・候補・変換済みに仕分ける。

    history_messages: チャンネル横断で集めたメッセージ dict のリスト
    （各要素に channel_id が入っている前提）。
    返り値: (confirmed, candidates, converted_count, unmatched_states)
    confirmed の各要素は state dict に channel_id / message を補ったもの。
    """
    by_id = {}
    for message in history_messages:
        if isinstance(message, dict) and message.get("id"):
            by_id.setdefault(str(message["id"]), message)

    confirmed = []
    unmatched = []
    converted = 0
    state_ids = set()
    for entry in states:
        state_ids.add(entry["message_id"])
        message = by_id.get(entry["message_id"])
        channel_id = entry["channel_id"] or (
            str(message["channel_id"])
            if message and message.get("channel_id") else None)
        if message is not None and _is_converted(message):
            converted += 1
            continue
        if channel_id:
            confirmed.append(dict(
                entry,
                channel_id=channel_id,
                message=message,
                channel_recovered=not entry["channel_id"],
            ))
        else:
            unmatched.append(entry)

    candidates = []
    for message in history_messages:
        if not isinstance(message, dict):
            continue
        message_id = str(message.get("id") or "")
        if not message_id or message_id in state_ids:
            continue
        author_id = str((message.get("author") or {}).get("id") or "")
        if author_id not in bot_user_ids:
            continue
        if _is_converted(message):
            converted += 1
            continue
        reference = message.get("message_reference") or {}
        if not reference.get("message_id"):
            continue
        if _looks_like_old_card(message) or _has_score_embed(message):
            candidates.append(message)
    return confirmed, candidates, converted, unmatched


def _parse_datetime(value):
    """ISO8601 文字列を aware datetime にする。読めなければ None。"""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_training_records(images_dir):
    """教師データ（.ocr.json＋任意のラベル）を recognized_at 付きで読む。

    recognized_at が読めないものは時刻窓で照合できないため除く。
    """
    records = []
    images_dir = Path(images_dir)
    if not images_dir.is_dir():
        return records
    for ocr_path in sorted(images_dir.glob("*.ocr.json")):
        name = ocr_path.name[: -len(".ocr.json")]
        try:
            prediction = _load_json(ocr_path)
        except Exception:
            continue
        if not isinstance(prediction, dict):
            continue
        recognized_at = _parse_datetime(prediction.get("recognized_at"))
        if recognized_at is None:
            continue
        label = None
        label_path = images_dir / (name + ".json")
        if label_path.exists():
            try:
                loaded = _load_json(label_path)
                label = loaded if isinstance(loaded, dict) else None
            except Exception:
                label = None
        records.append({
            "name": name,
            "prediction": prediction,
            "label": label,
            "recognized_at": recognized_at,
        })
    records.sort(key=lambda r: (r["recognized_at"], r["name"]))
    return records


_PLAYER_FIELDS = (
    "name", "song_title", "song_difficulty",
    "perfect", "great", "good", "bad", "miss", "score",
)


def _effective_players(record):
    """レコードから描画用プレイヤー dict のリストを作る。

    ラベルがあればラベル優先。使えるデータが無ければ None。
    難易度はプレイヤーごと、song_level は含めない。旧形式ラベル
    （トップ difficulty/level）・旧予測（難易度コピー・song_level 入り）
    も正規化して読む（複数人は判定合計から逆引き、できなければ None）。
    返り値: (players, source) / None
    """
    total_notes_map = label_format.default_total_notes_map()
    label = record.get("label")
    if label is not None:
        normalized = label_format.normalize_label(label, total_notes_map)
        rows = normalized.get("players")
        if not isinstance(rows, list) or not rows \
                or not all(isinstance(r, dict) for r in rows):
            return None
        players = []
        for row in rows:
            player = {
                "song_title": normalized.get("song_title"),
                "song_difficulty": row.get("difficulty"),
            }
            for key in ("perfect", "great", "good", "bad", "miss"):
                player[key] = discord_edit._count(row, key)
            score = discord_edit.score_from_counts(player)
            if score is not None:
                player["score"] = score
            players.append(player)
        return players, "label"
    prediction = label_format.normalize_prediction(
        record["prediction"], total_notes_map)
    rows = prediction.get("results")
    if not isinstance(rows, list) or not rows \
            or not all(isinstance(r, dict) for r in rows):
        return None
    players = []
    for row in rows:
        if row.get("error"):
            continue
        players.append({k: row[k] for k in _PLAYER_FIELDS if k in row})
    if not players:
        return None
    return players, "prediction"


def reconstruct_candidate(message, original, records):
    """候補メッセージを教師データから厳密一致で復元する。

    original: 返信参照先の元投稿 dict（取得できなければ None）。
    records: load_training_records の結果。
    返り値: (復元dict or None, 復元不可の理由 or None)
    復元dict: kind / payload / records（一致した教師データ）/ sources
    """
    if not isinstance(original, dict):
        return None, "元投稿を取得できない"
    attachment_count = len(_image_attachments(original))
    if attachment_count == 0:
        return None, "元投稿に画像添付が無い"
    start = _parse_datetime(original.get("timestamp"))
    end_base = _parse_datetime(message.get("timestamp"))
    if start is None or end_base is None:
        return None, "投稿時刻を読めない"
    end = end_base + timedelta(seconds=60)
    matches = [r for r in records if start <= r["recognized_at"] <= end]

    if attachment_count == 1:
        if len(matches) != 1:
            return None, (f"時刻窓内の教師データが{len(matches)}件"
                          "（チーム復元にはちょうど1件必要）")
        effective = _effective_players(matches[0])
        if effective is None:
            return None, "一致した教師データに使える判定データが無い"
        players, source = effective
        if len(players) < 2:
            return None, (f"プレイヤーが{len(players)}人"
                          "（チーム復元には2人以上必要）")
        kind = "team"
        sources = [source]
    else:
        if len(matches) != attachment_count:
            return None, (f"時刻窓内の教師データが{len(matches)}件"
                          f"（メドレー復元には添付{attachment_count}枚と"
                          "同数必要）")
        players = []
        sources = []
        for record in matches:
            effective = _effective_players(record)
            if effective is None:
                return None, (f"{record['name']} に使える判定データが無い")
            rows, source = effective
            if len(rows) != 1:
                return None, (f"{record['name']} のプレイヤーが"
                              f"{len(rows)}人（メドレー復元には各1人必要）")
            players.append(rows[0])
            sources.append(source)
        kind = "medley"

    if kind == "team":
        for i, player in enumerate(players):
            if not player.get("name"):
                player["name"] = f"Player_{i + 1}"
    payload = {"type": kind, "rate_mode": "100", "players": players}
    return {
        "kind": kind,
        "payload": payload,
        "records": matches,
        "sources": sources,
    }, None


def _ordered_tokens(message, tokens_by_user_id):
    """投稿者botのトークンを優先した並びを返す。"""
    author_id = str((message.get("author") or {}).get("id") or "")
    ordered = []
    if author_id in tokens_by_user_id:
        ordered.append(tokens_by_user_id[author_id])
    for token in tokens_by_user_id.values():
        if token not in ordered:
            ordered.append(token)
    return ordered


def fetch_original_message(message, history_by_id, tokens_by_user_id):
    """候補の返信参照先（元投稿）を取得する。失敗時は None。"""
    reference = message.get("message_reference") or {}
    reference_id = reference.get("message_id")
    if not reference_id:
        return None
    if str(reference_id) in history_by_id:
        return history_by_id[str(reference_id)]
    channel_id = reference.get("channel_id") or message.get("channel_id")
    if not channel_id:
        return None
    for token in _ordered_tokens(message, tokens_by_user_id):
        status, resp = discord_edit._api_request(
            "GET", f"/channels/{channel_id}/messages/{reference_id}",
            token=token)
        if status == 200 and isinstance(resp, dict):
            resp.setdefault("channel_id", channel_id)
            return resp
    return None


def _player_summary(player):
    counts = " - ".join(
        str(discord_edit._count(player, key))
        for key in ("perfect", "great", "good", "bad", "miss"))
    title = player.get("song_title") or "曲名不明"
    difficulty = player.get("song_difficulty") or "難易度不明"
    return f"{title} {difficulty} [{counts}]"


def _save_state_file(state_dir, message_id, payload, channel_id,
                     created_at=None):
    """カード状態ファイルを新規保存する（候補復元用）。"""
    state = label_format.strip_song_level(dict(payload))
    state["channel_id"] = str(channel_id)
    state["created_at"] = created_at or datetime.now(JST).isoformat(
        timespec="seconds")
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / f"{message_id}.json", "w",
              encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)


def _redraw_candidate(message, reconstruction, state_dir,
                      tokens_by_user_id):
    """復元できた候補1件を再描画して差し替え、状態を保存する。"""
    channel_id = message.get("channel_id")
    message_id = str(message.get("id"))
    ordered_tokens = _ordered_tokens(message, tokens_by_user_id)
    if not ordered_tokens:
        return False, "トークンが無い"
    payload = reconstruction["payload"]
    png = discord_edit.render_card_png(payload)
    if not png:
        return False, "card render failed"
    last_status = "編集できなかった"
    for token in ordered_tokens:
        ok, status = discord_edit.edit_message_card(
            channel_id, message_id, png, "100",
            content=message.get("content") or "", token=token)
        if ok:
            try:
                _save_state_file(
                    state_dir, message_id, payload, channel_id,
                    created_at=message.get("timestamp"))
            except Exception as e:
                return False, f"状態保存失敗: {e}"
            return True, "ok"
        last_status = status
    return False, last_status


def _write_back_channel(entry):
    """特定できた channel_id を状態ファイルへ書き戻す。"""
    state = dict(entry["state"])
    if state.get("channel_id") == entry["channel_id"]:
        return
    state["channel_id"] = entry["channel_id"]
    state.setdefault("created_at", entry["created_at"])
    with open(entry["state_path"], "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)


def _redraw(entry, tokens_by_user_id):
    """確定マッチ1件を再描画して差し替える。(成功か, 理由) を返す。"""
    channel_id = entry["channel_id"]
    message_id = entry["message_id"]
    message = entry.get("message") or {}
    author_id = str((message.get("author") or {}).get("id") or "")
    # 投稿者botのトークンを優先し、不明なら全トークンを順に試す
    # （他bot名義の編集は403になるだけで副作用は無い）。
    ordered_tokens = []
    if author_id in tokens_by_user_id:
        ordered_tokens.append(tokens_by_user_id[author_id])
    for token in tokens_by_user_id.values():
        if token not in ordered_tokens:
            ordered_tokens.append(token)
    if not ordered_tokens:
        return False, "トークンが無い"

    payload = {k: v for k, v in entry["state"].items()
               if k not in ("channel_id", "created_at")}
    # 旧カード状態の song_level は描画 payload に含めない
    payload = label_format.strip_song_level(payload)
    payload["rate_mode"] = entry["rate_mode"]
    png = discord_edit.render_card_png(payload)
    if not png:
        return False, "card render failed"

    content = message.get("content")
    last_status = "編集できなかった"
    for token in ordered_tokens:
        if content is None:
            ok, status, fetched = discord_edit.get_message_content(
                channel_id, message_id, token=token)
            if not ok:
                last_status = status
                continue
            content = fetched
        ok, status = discord_edit.edit_message_card(
            channel_id, message_id, png, entry["rate_mode"],
            content=content or "", token=token,
            components=discord_edit.result_components(
                entry["rate_mode"], entry.get("state")))
        if ok:
            return True, "ok"
        last_status = status
    return False, last_status


def run(images_dir, state_dir=None, execute=False,
        execute_candidates=False, extra_channels=(),
        max_pages=3, limit=None, interval=1.0, env=None,
        sleep=time.sleep, out=print):
    """調査と再描画を実行し集計を返す。

    execute: 確定マッチ分を再描画。execute_candidates: 厳密一致で
    復元できた候補分を再描画。どちらも無ければ dry-run。
    limit は確定マッチ／候補それぞれへの上限。
    """
    env = os.environ if env is None else env
    if state_dir is None:
        state_dir = discord_edit.CARD_STATE_DIR
    states, unreadable = load_states(state_dir)
    channels = collect_candidate_channels(images_dir, extra_channels, env)

    mode = "実行" if (execute or execute_candidates) else "dry-run"
    out(f"== 過去カード遡り調査（{mode}） ==")
    kind_counts = Counter(s["kind"] for s in states)
    with_channel = sum(1 for s in states if s["channel_id"])
    out(f"カード状態: {len(states)} 件"
        + (f"（読めない状態ファイル {unreadable} 件）" if unreadable else ""))
    for kind, count in sorted(kind_counts.items()):
        out(f"  kind={kind}: {count} 件")
    out(f"  channel_id 記録あり: {with_channel} 件 / "
        f"無し: {len(states) - with_channel} 件")
    out(f"  rate_mode=101: "
        f"{sum(1 for s in states if s['rate_mode'] == '101')} 件")
    out(f"候補チャンネル: {len(channels)} 件")

    tokens = []
    for name in ("DISCORD_TOKEN", "MINI_DISCORD_TOKEN"):
        token = env.get(name) or (
            discord_edit.TOKEN if name == "DISCORD_TOKEN" else "")
        if token and token not in tokens:
            tokens.append(token)
    tokens_by_user_id = {}
    for token in tokens:
        user_id = get_bot_user_id(token)
        if user_id:
            tokens_by_user_id[user_id] = token
    if tokens and not tokens_by_user_id:
        out("警告: トークンで自botを特定できませんでした"
            "（履歴スキャンは行いますが候補抽出はできません）")
    if not tokens:
        out("警告: DISCORD_TOKEN が無いため履歴スキャンをスキップします")

    history = []
    channel_errors = []
    for i, channel_id in enumerate(sorted(channels)):
        if i and interval > 0:
            sleep(interval)
        if not tokens:
            break
        messages, error = fetch_channel_history(
            channel_id, tokens, max_pages=max_pages,
            interval=interval, sleep=sleep)
        if error:
            channel_errors.append((channel_id, error))
            out(f"警告: チャンネル {channel_id} の履歴取得失敗: {error}")
            continue
        for message in messages:
            if isinstance(message, dict):
                message.setdefault("channel_id", channel_id)
        history.extend(messages)
    out(f"履歴スキャン: {len(history)} 件のメッセージを確認")

    confirmed, candidates, converted, unmatched = classify(
        states, history, set(tokens_by_user_id))
    recovered = sum(1 for c in confirmed if c["channel_recovered"])
    out(f"確定マッチ（再描画可能）: {len(confirmed)} 件"
        f"（うち履歴から channel_id 特定: {recovered} 件）")
    for entry in confirmed:
        out(f"  {entry['message_id']}  kind={entry['kind']}  "
            f"channel={entry['channel_id']}  "
            f"rate_mode={entry['rate_mode']}  作成={entry['created_at']}")
    out(f"変換済み（1280x720）: {converted} 件")
    out(f"状態はあるが特定できない: {len(unmatched)} 件")
    for entry in unmatched:
        out(f"  {entry['message_id']}  kind={entry['kind']}  "
            f"作成={entry['created_at']}")
    # 候補は元投稿と教師データから厳密一致で復元できるか判定する
    records = load_training_records(images_dir)
    history_by_id = {
        str(m["id"]): m for m in history
        if isinstance(m, dict) and m.get("id")
    }
    candidate_results = []  # (message, reconstruction or None, reason)
    for i, message in enumerate(candidates):
        if i and interval > 0:
            sleep(interval)
        try:
            original = fetch_original_message(
                message, history_by_id, tokens_by_user_id)
            reconstruction, reason = reconstruct_candidate(
                message, original, records)
        except Exception as e:  # 1件の失敗で全体を止めない
            reconstruction, reason = None, f"{type(e).__name__}: {e}"
        candidate_results.append((message, reconstruction, reason))
    reconstructable = [r for r in candidate_results if r[1] is not None]
    out(f"候補（状態に無い旧カード）: {len(candidates)} 件"
        f"（うち厳密一致で復元可能: {len(reconstructable)} 件）")
    for message, reconstruction, reason in candidate_results:
        atts = _image_attachments(message)
        dims = ", ".join(
            f"{a.get('width')}x{a.get('height')}" for a in atts) or "添付なし"
        reference = (message.get("message_reference") or {}).get(
            "message_id")
        out(f"  {message.get('id')}  channel={message.get('channel_id')}  "
            f"日時={message.get('timestamp')}  添付={dims}  "
            f"embed={len(message.get('embeds') or [])}  "
            f"参照先={reference}")
        if reconstruction is None:
            out(f"    復元不可: {reason}")
        else:
            names = ", ".join(r["name"] for r in reconstruction["records"])
            sources = "/".join(
                "ラベル" if s == "label" else "予測"
                for s in reconstruction["sources"])
            out(f"    復元: kind={reconstruction['kind']}  "
                f"教師データ={names}（{sources}）")
            for player in reconstruction["payload"]["players"]:
                out(f"      {_player_summary(player)}")

    stats = {
        "states": len(states),
        "confirmed": len(confirmed),
        "channel_recovered": recovered,
        "candidates": len(candidates),
        "candidates_reconstructed": len(reconstructable),
        "candidates_unreconstructable":
            len(candidates) - len(reconstructable),
        "converted": converted,
        "unmatched": len(unmatched),
        "channel_errors": channel_errors,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "failures": [],
        "candidate_attempted": 0,
        "candidate_succeeded": 0,
        "candidate_failed": 0,
        "candidate_failures": [],
    }
    if not execute and not execute_candidates:
        out("dry-run のため編集もファイル変更もしていません。"
            "確定マッチ分は --execute、復元できた候補分は "
            "--execute-candidates を付けてください。")
        return stats

    if execute:
        targets = confirmed[:limit] if limit is not None else confirmed
        if limit is not None and len(targets) < len(confirmed):
            out(f"--limit で確定マッチを {len(targets)} 件に制限します")
        for i, entry in enumerate(targets):
            if i and interval > 0:
                sleep(interval)
            stats["attempted"] += 1
            try:
                ok, status = _redraw(entry, tokens_by_user_id)
            except Exception as e:  # 1件の失敗で全体を止めない
                ok, status = False, f"{type(e).__name__}: {e}"
            # channel_id が特定できた事実自体は、編集成否によらず記録する
            # （次回以降の掃除・再描画で使えるため）。
            try:
                _write_back_channel(entry)
            except Exception as e:
                out(f"警告: {entry['message_id']}: "
                    f"channel_id書き戻し失敗: {e}")
            if not ok:
                stats["failed"] += 1
                stats["failures"].append((entry["message_id"], status))
                out(f"失敗: {entry['message_id']}: {status}")
                continue
            stats["succeeded"] += 1
            out(f"再描画完了: {entry['message_id']}  kind={entry['kind']}")
        out(f"確定マッチ結果: 成功 {stats['succeeded']} 件 / "
            f"失敗 {stats['failed']} 件")

    if execute_candidates:
        targets = reconstructable[:limit] \
            if limit is not None else reconstructable
        if limit is not None and len(targets) < len(reconstructable):
            out(f"--limit で候補を {len(targets)} 件に制限します")
        for i, (message, reconstruction, _reason) in enumerate(targets):
            if i and interval > 0:
                sleep(interval)
            stats["candidate_attempted"] += 1
            try:
                ok, status = _redraw_candidate(
                    message, reconstruction, state_dir, tokens_by_user_id)
            except Exception as e:  # 1件の失敗で全体を止めない
                ok, status = False, f"{type(e).__name__}: {e}"
            if not ok:
                stats["candidate_failed"] += 1
                stats["candidate_failures"].append(
                    (str(message.get("id")), status))
                out(f"候補の再描画失敗: {message.get('id')}: {status}")
                continue
            stats["candidate_succeeded"] += 1
            out(f"候補の再描画完了: {message.get('id')}  "
                f"kind={reconstruction['kind']}")
        out(f"候補結果: 成功 {stats['candidate_succeeded']} 件 / "
            f"失敗 {stats['candidate_failed']} 件"
            f"（復元不可 {stats['candidates_unreconstructable']} 件は"
            "編集していません）")
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="過去カードメッセージを遡って調査し、確定マッチ分と"
                    "厳密一致で復元できた候補分を再描画する"
                    "（既定は dry-run）")
    parser.add_argument("--execute", action="store_true",
                        help="確定マッチ分を実際に再描画する")
    parser.add_argument("--execute-candidates", action="store_true",
                        help="厳密一致で復元できた候補分を実際に再描画する")
    parser.add_argument("--channel", action="append", default=[],
                        help="候補チャンネルID（複数指定可）")
    parser.add_argument("--max-pages", type=int, default=3,
                        help="チャンネルごとの履歴取得ページ数"
                             "（1ページ100件、既定3）")
    parser.add_argument("--limit", type=int, default=None,
                        help="再描画する上限件数（確定マッチ／候補それぞれ）")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="API呼び出し間隔（秒、既定1）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR),
                        help="対象ディレクトリ（既定: data/labeling/images）")
    parser.add_argument("--state-dir", default=None,
                        help="カード状態ディレクトリ（既定: data/card-states）")
    args = parser.parse_args(argv)
    stats = run(
        args.dir,
        state_dir=args.state_dir,
        execute=args.execute,
        execute_candidates=args.execute_candidates,
        extra_channels=args.channel,
        max_pages=args.max_pages,
        limit=args.limit,
        interval=args.interval,
    )
    return 1 if stats["failed"] or stats["candidate_failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
