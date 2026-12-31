"""エントリ解決と SEKAI rec 送信。

投稿者特定・統一エントリの読み込み/装飾・修正フォーム解析・
送信共通処理。app.py から挙動不変で切り出したもの。
"""
import hashlib
import hmac
import json
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import entries as entries_mod
import sekai_rec
from store import content_hash

JST = timezone(timedelta(hours=9))
COUNT_KEYS = sekai_rec.JUDGEMENT_KEYS
# 1回のリクエストで Discord API へ問い合わせる投稿者特定の上限（キャッシュで収束する）
AUTHOR_LOOKUP_LIMIT = 100


def _values_complete(entry):
    """エントリ全体をそのまま確定できるか。

    曲名と全員の判定数が揃い、少なくとも1人の難易度が分かっている
    こと。切断者・逆引き不能の行の難易度が None なのは正常な状態
    なので、全員の難易度は要求しない（送信時は選択行で検証する）。
    """
    if not entry.get("song_title"):
        return False
    if not any(player.get("difficulty") for player in entry["players"]):
        return False
    return all(
        isinstance(player.get(k), int)
        for player in entry["players"] for k in COUNT_KEYS
    )


def _player_values_complete(entry, player):
    """選択した行を送信できるか（曲名・その行の難易度・判定数）。"""
    if not entry.get("song_title") or not player.get("difficulty"):
        return False
    return all(isinstance(player.get(k), int) for k in COUNT_KEYS)


def _parse_correction_form(form, entry):
    """修正フォームを新形式 {song_title, players:[{difficulty,...}]} に。

    難易度は行ごと（空＝不明で None 可）。レベル入力は無い
    （表示・送信時にマスターから引く）。
    """
    song_title = form.get("song_title", "").strip()
    if not song_title:
        return None, "曲名を入力してください。"
    chart_type = form.get("chart_type", "unknown").strip().lower()
    if chart_type not in entries_mod.CHART_TYPES:
        return None, "譜面種別が不正です。"
    players = []
    for i, original in enumerate(entry["players"]):
        raw_difficulty = form.get(f"p{i}_difficulty", "").strip().upper()
        if raw_difficulty and raw_difficulty not in sekai_rec.DIFFICULTIES:
            return None, "難易度が不正です。"
        player = {
            "name": form.get(f"p{i}_name", "").strip()
            or original.get("name"),
            "difficulty": raw_difficulty or None,
        }
        for key in COUNT_KEYS:
            raw = form.get(f"p{i}_{key}", "").strip()
            try:
                value = int(raw)
            except ValueError:
                return None, f"{key.upper()} は整数で入力してください。"
            if value < 0:
                return None, f"{key.upper()} が負数です。"
            player[key] = value
        players.append(player)
    return {
        "song_title": song_title,
        "chart_type": chart_type,
        "players": players,
    }, None



def create_entry_service(app, cfg, store, song_data, flash):
    """エントリ解決・ラベル反映・送信のクロージャ群を作る。"""
    # ---- エントリ解決 ----
    def resolve_authors(entry_list, allow_api=True):
        """author_id 不明のエントリをキャッシュ／Discord APIで特定する。

        allow_api=False では Discord API へ問い合わせず、キャッシュ済み
        分だけ埋める。台帳再構築は全履歴が対象で、未知authorが上限
        100件×2トークン分のAPI取得（5並列でも数十秒）になり、通常
        リクエストまで巻き込んで詰まらせたため（2026-12-31実測）。
        未知分は通常経路でキャッシュされた後の次回再構築で入る。
        """
        cache_map = store.get_author_cache_map()
        pending = []
        for entry in entry_list:
            if entry["author_id"]:
                continue
            channel_id = entry.get("channel_id")
            message_id = entry.get("original_message_id") or entry.get("message_id")
            if not channel_id or not message_id:
                continue
            cached = cache_map.get((str(channel_id), str(message_id)))
            if cached:
                if cached["found"] and cached["author_id"]:
                    entry["author_id"] = cached["author_id"]
                    if not entry.get("guild_id"):
                        entry["guild_id"] = cached.get("guild_id")
                    continue
                if cached.get("definitive"):
                    continue  # 削除済み等で確定。再試行しない
                fetched_at = entries_mod.parse_datetime(cached["fetched_at"])
                if fetched_at and fetched_at > datetime.now(timezone.utc) - timedelta(days=1):
                    continue  # 見つからなかった分は1日置いて再試行
            if allow_api:
                pending.append((entry, channel_id, message_id))
        pending = pending[:AUTHOR_LOOKUP_LIMIT]
        if not pending:
            return

        def lookup(item):
            entry, channel_id, message_id = item
            result = cfg["fetch_message_author"](
                channel_id, message_id, cfg["bot_tokens"])
            return entry, channel_id, message_id, result

        with ThreadPoolExecutor(max_workers=5) as pool:
            for entry, channel_id, message_id, result in pool.map(lookup, pending):
                if result and result.get("author_id"):
                    entry["author_id"] = result["author_id"]
                    if not entry.get("guild_id"):
                        entry["guild_id"] = result.get("guild_id")
                    store.set_author_cache(
                        channel_id, message_id, result["author_id"],
                        result.get("posted_at"), result.get("guild_id"), True)
                else:
                    store.set_author_cache(
                        channel_id, message_id, None, None, None, False)

    def load_fresh_entries():
        now = datetime.now(timezone.utc)
        _titles, table = song_data()
        all_entries = entries_mod.load_entries(
            cfg["images_dir"], cfg["card_state_dir"], song_table=table)
        fresh = [e for e in all_entries if entries_mod.is_within_expiry(e, now)]
        resolve_authors(fresh)
        return fresh, now

    def decorate_entries(entry_list, now):
        _titles, table = song_data()
        states = store.get_entry_states([e["key"] for e in entry_list])
        for entry in entry_list:
            state = states.get(entry["key"])
            entry["state"] = state
            entry["days_left"] = entries_mod.days_left(entry, now)
            if state and state.get("corrected"):
                # 新旧 corrected 両対応。level はマスターから付け直す
                entries_mod.apply_corrected(
                    entry, state["corrected"], song_table=table)
            else:
                entries_mod.attach_levels(entry, table)
            entry["status"] = (state or {}).get("status", "pending")
            entry["posted_at_text"] = (
                entry["posted_at"].astimezone(JST).strftime("%Y/%m/%d %H:%M")
                if entry.get("posted_at") else "")
            entry["discord_url"] = _discord_url(entry)
        return entry_list

    def load_user_entries(user_id):
        fresh, now = load_fresh_entries()
        mine = [e for e in fresh if e["author_id"] == str(user_id)]
        return decorate_entries(mine, now)

    def find_message_entries(message_id):
        """返信メッセージIDに紐付くエントリと投稿者IDを返す（内部API用）。

        メドレーは曲ごとのエントリが同じ message_id を共有する。
        投稿者が特定できない場合は author_id=None。
        """
        fresh, now = load_fresh_entries()
        matched = [e for e in fresh
                   if e.get("message_id") == str(message_id)]
        author_id = next(
            (e["author_id"] for e in matched if e.get("author_id")), None)
        return author_id, decorate_entries(matched, now)

    def find_user_entry(user_id, key):
        for entry in load_user_entries(user_id):
            if entry["key"] == key:
                return entry
        return None

    def _discord_url(entry):
        channel_id = entry.get("channel_id")
        message_id = entry.get("original_message_id") or entry.get("message_id")
        if not channel_id or not message_id:
            return None
        guild = entry.get("guild_id") or "@me"
        return f"https://discord.com/channels/{guild}/{channel_id}/{message_id}"

    # ---- labeling-app への署名付きヘッダー ----
    def labeling_headers(method, path, user, role):
        """labeling-app が検証する署名付きユーザー情報ヘッダーを作る。

        内部シークレットが無い場合は空（labeling 側が
        LABELING_REQUIRE_AUTH=1 なら 401 になる）。
        """
        secret = cfg.get("internal_secret")
        if not secret:
            return {}
        ts = int(time.time())
        user_id = str((user or {}).get("id") or "")
        username = (user or {}).get("username") or ""
        payload = "\n".join([
            str(ts), method.upper(), path, user_id,
            urllib.parse.quote(username, safe=""), role,
        ])
        signature = hmac.new(
            secret.encode("utf-8"), payload.encode("utf-8"),
            hashlib.sha256).hexdigest()
        return {
            "X-Labeling-User-Id": user_id,
            "X-Labeling-Username": urllib.parse.quote(username, safe=""),
            "X-Labeling-Role": role,
            "X-Labeling-Timestamp": str(ts),
            "X-Labeling-Signature": signature,
        }

    # ---- ラベル反映 ----
    def _labeling_post(path, payload, user=None):
        """labeling-app API を叩き、(HTTPステータス, JSON or None) を返す。

        internal 署名を付ける（labeling 側の認証必須化に対応）。
        user は監査・labeled_by 用に実行ユーザーを渡す。
        """
        req = urllib.request.Request(
            f"{cfg['labeling_app_url']}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                **labeling_headers("POST", path, user, "internal"),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                try:
                    return resp.status, json.loads(body) if body else None
                except ValueError:
                    return resp.status, None
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            except Exception:
                return e.code, None

    def sync_card_state(entry, song_title, label_players, user=None,
                        chart_type=None):
        """card-state 経由で Discord カードを更新する。状態文字列を返す。

        画像・予測が無いエントリや、ラベル経由の同期が skipped だった
        エントリでも、card-state があればここで更新できる。
        """
        message_id = entry.get("message_id")
        if not message_id or not cfg["labeling_app_url"]:
            return None
        try:
            _status, body = _labeling_post(
                f"/api/sync-card-state/{urllib.parse.quote(str(message_id))}",
                {
                    "song_title": song_title,
                    "players": label_players,
                    "chart_type": chart_type,
                    "image_name": entry.get("image_name"),
                    "medley_index": entry.get("medley_index"),
                    "user_id": (user or {}).get("id"),
                    "username": (user or {}).get("username"),
                }, user=user)
        except Exception as e:
            app.logger.warning("card-state 同期に失敗: %s", e)
            return f"failed: labeling-app に接続できません（{e}）"
        if isinstance(body, dict) and body.get("discord_edit"):
            return body["discord_edit"]
        return "failed: labeling-app の応答が読めません"

    def write_label(entry, song_title, players, source, user=None,
                    chart_type=None):
        """修正内容をラベルJSONへ反映し、Discord 表示も更新する。

        labeling-app API 経由を優先し、その discord_edit 結果を見る。
        同期が skipped / 失敗で card-state がある場合は card-state
        経由の同期にフォールバックする。画像が無いエントリは最初から
        card-state 経由。戻り値は同期状態文字列
        （"ok" / "skipped: ..." / "failed: ..."）。
        """
        label_players = [
            {"difficulty": entries_mod.normalize_difficulty(
                p.get("difficulty")),
             **{k: p.get(k) for k in COUNT_KEYS}}
            for p in players
        ]
        image_name = entry.get("image_name")
        sync_status = None
        if image_name and cfg["labeling_app_url"]:
            try:
                status, body = _labeling_post(
                    f"/api/labels/{urllib.parse.quote(image_name)}",
                    {
                        "song_title": song_title,
                        "players": label_players,
                        "chart_type": chart_type,
                        "source": source,
                    }, user=user)
                if status == 200 and isinstance(body, dict):
                    sync_status = body.get("discord_edit") or "ok"
                elif status == 404:
                    # 画像ファイルが無い（card-state のみのエントリ等）
                    sync_status = None
                else:
                    sync_status = (
                        (body or {}).get("discord_edit")
                        or f"failed: labeling-app HTTP {status}")
            except Exception as e:
                app.logger.warning("labeling-app へのラベル反映に失敗: %s", e)
                sync_status = f"failed: labeling-app に接続できません（{e}）"
        if sync_status is None or sync_status.startswith(
                ("skipped", "failed")):
            # ラベル経由で更新できなかった分を card-state 経由で試す
            card_status = sync_card_state(
                entry, song_title, label_players, user=user,
                chart_type=chart_type)
            if card_status == "ok":
                sync_status = "ok"
            elif card_status and sync_status is None:
                sync_status = card_status
            elif card_status and sync_status.startswith("skipped"):
                sync_status = card_status
        if sync_status == "ok":
            return "ok"
        if image_name and not (
                cfg["labeling_app_url"] and sync_status
                and not sync_status.startswith(
                    "failed: labeling-app に接続できません")):
            # labeling-app 経由で書けなかった場合はラベルJSONを直接書く
            # （Discord 同期は効かないので、状態文字列で理由を返す）
            label = {
                "image": image_name,
                "song_title": song_title,
                "chart_type": chart_type or "unknown",
                "players": label_players,
                "labeled_at": datetime.now(JST).isoformat(timespec="seconds"),
                "source": source,
            }
            if user and user.get("id"):
                label["labeled_by"] = {
                    "id": str(user["id"]),
                    "username": user.get("username") or "",
                }
            prediction_path = cfg["images_dir"] / (image_name + ".ocr.json")
            try:
                with open(prediction_path, encoding="utf-8") as f:
                    label["prediction"] = json.load(f)
            except Exception:
                pass
            try:
                with open(cfg["images_dir"] / (image_name + ".json"), "w",
                          encoding="utf-8") as f:
                    json.dump(label, f, ensure_ascii=False, indent=2)
            except Exception as e:
                app.logger.warning("ラベルJSONの直接書き込みに失敗: %s", e)
        return sync_status or "skipped: Discordメッセージ情報がありません"

    def flash_sync_result(sync_status, saved_message):
        """保存＋Discord同期の結果を画面に出す。"""
        if sync_status == "ok":
            flash(f"{saved_message}Discordの表示も更新しました。")
        elif sync_status and sync_status.startswith("ok"):
            flash(f"{saved_message}Discordの表示は更新しましたが"
                  f"注意があります: {sync_status}")
        else:
            flash(f"{saved_message}ただしDiscordの表示は更新できて"
                  f"いません: {sync_status}", "error")

    def discard_image(entry, user=None):
        image_name = entry.get("image_name")
        if not image_name:
            return
        if cfg["labeling_app_url"]:
            try:
                discard_path = (
                    f"/api/discard/{urllib.parse.quote(image_name)}")
                req = urllib.request.Request(
                    f"{cfg['labeling_app_url']}{discard_path}",
                    data=b"", method="POST",
                    headers=labeling_headers(
                        "POST", discard_path, user, "internal"))
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        return
            except Exception as e:
                app.logger.warning("labeling-app への対象外移動に失敗: %s", e)
        cfg["discarded_dir"].mkdir(parents=True, exist_ok=True)
        for suffix in ("", ".json", ".ocr.json"):
            src = cfg["images_dir"] / (image_name + suffix)
            if src.exists():
                shutil.move(str(src), str(cfg["discarded_dir"] / src.name))


    def locked(entry):
        state = entry.get("state") or {}
        return state.get("status") == "sent" and state.get("sent_saved")


    def perform_send(user_id, entry, player_index, require_confirmed=True):
        """SEKAI rec へ1件送信する共通処理（Web画面／内部API共用）。

        require_confirmed=False のときは Discord の確認画面での確定を
        「正しく認識できています」と同等として扱い、未確定なら確定してから送る。
        戻り値 dict: ok（受理されたか）/ saved / locked / error_code /
        message（利用者向け文面）/ problems（parsed 不一致の説明）。
        """
        key = entry["key"]
        state = entry.get("state") or {}

        def failure(message, error_code="invalid", locked_flag=False):
            return {"ok": False, "saved": False, "locked": locked_flag,
                    "error_code": error_code, "message": message,
                    "problems": []}

        if locked(entry):
            return failure("送信済み（記録更新）のため再送できません。",
                           "already_sent", locked_flag=True)
        if state.get("status") == "not_result":
            return failure("リザルトではないものとして外されています。",
                           "not_result")
        if require_confirmed and state.get("status") not in (
                "confirmed", "send_error", "sent"):
            return failure(
                "先に「正しく認識できています」か修正で確定してください。",
                "not_confirmed")
        token = store.get_token(user_id)
        if not token:
            return failure(
                "SEKAI rec 連携トークンが未登録です。先に登録してください。",
                "token_missing")
        if not (0 <= player_index < len(entry["players"])):
            result = failure("プレイヤーの選択が不正です。",
                             "invalid_player")
            result["redirect_confirm"] = True
            return result
        # 検証は選択した行の基準（他プレイヤーの難易度不明・判定欠けで
        # 本人の送信を止めない）
        player = entry["players"][player_index]
        if not player.get("difficulty"):
            return failure(
                "選択した行の難易度が不明のため送信できません。"
                "ダッシュボードで難易度を修正してください。",
                "difficulty_unknown")
        if not _player_values_complete(entry, player):
            return failure(
                "認識結果に不足があるため、そのままでは送信できません。"
                "ダッシュボードで修正してください。", "incomplete")
        if not require_confirmed and state.get("status") in (None, "pending"):
            # Discord の確認画面で確定した扱い。ラベルにも反映する
            if entry.get("image_name") and not entry.get("has_label"):
                sync_status = write_label(
                    entry, entry["song_title"], entry["players"],
                    "ocr-confirmed", user={"id": user_id})
                if sync_status != "ok":
                    app.logger.warning(
                        "送信確定時のDiscord同期結果: %s", sync_status)
            store.upsert_entry_state(key, user_id, status="confirmed",
                                     last_error=None)
        difficulty = player["difficulty"]
        counts = {k: player.get(k) for k in COUNT_KEYS}
        _titles, table = song_data()
        song_info = table.get((entry["song_title"], difficulty)) or {}
        # レベルは保存値ではなくマスターから引く。引けなければ
        # 楽曲Lv行なしで送る
        level = song_info.get("level")
        total_notes = song_info.get("total_notes")
        if total_notes and all(isinstance(v, int) for v in counts.values()):
            if sum(counts.values()) != int(total_notes):
                return failure(
                    f"判定合計（{sum(counts.values())}）が総ノーツ数"
                    f"（{total_notes}）と合いません。修正してください。",
                    "total_notes_mismatch")
        try:
            full_text = sekai_rec.build_full_text(
                entry["song_title"], difficulty, level, counts)
        except ValueError as e:
            return failure(f"送信できません: {e}", "invalid_values")
        taken_at = entry["posted_at"].astimezone(timezone.utc).isoformat(
            timespec="seconds")
        digest = content_hash(entry["song_title"], difficulty,
                              counts, taken_at)
        duplicate = store.find_sent_by_content_hash(
            user_id, digest, exclude_entry_key=key)
        if duplicate:
            return failure(
                "同じ内容の記録が既に送信済み（記録更新）のため、"
                "二重送信を止めました。", "duplicate", locked_flag=True)

        result = cfg["sekai_post"](token, full_text, taken_at)
        if not result.ok:
            store.upsert_entry_state(
                key, user_id, status="send_error",
                selected_player=player_index, content_hash=digest,
                last_error=result.error_code,
                sent_parsed_json=json.dumps(result.parsed, ensure_ascii=False))
            return failure(
                f"SEKAI rec への送信に失敗しました（{result.error_code}）。"
                "内容を確認して修正・再送してください。",
                result.error_code or "send_failed")
        problems = result.verify_against(
            entry["song_title"], difficulty, counts)
        store.upsert_entry_state(
            key, user_id, status="sent", selected_player=player_index,
            content_hash=digest, sent_saved=1 if result.saved else 0,
            sent_parsed_json=json.dumps(result.parsed, ensure_ascii=False),
            sent_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            last_error="; ".join(problems) if problems else None)
        if problems:
            message = ("送信は受理されましたが、parsed が送信値と一致しません: "
                       + "; ".join(problems))
        elif result.saved:
            message = "SEKAI rec に送信しました。自己ベスト更新として保存されました。"
        else:
            message = ("SEKAI rec に送信しました。自己ベスト更新ではなかったため"
                       "保存はされていません（正常です）。")
        return {"ok": True, "saved": bool(result.saved),
                "locked": bool(result.saved), "error_code": None,
                "message": message, "problems": problems}

    return SimpleNamespace(
        resolve_authors=resolve_authors,
        load_fresh_entries=load_fresh_entries,
        decorate_entries=decorate_entries,
        load_user_entries=load_user_entries,
        find_message_entries=find_message_entries,
        find_user_entry=find_user_entry,
        labeling_headers=labeling_headers,
        write_label=write_label,
        flash_sync_result=flash_sync_result,
        discard_image=discard_image,
        locked=locked,
        perform_send=perform_send)
