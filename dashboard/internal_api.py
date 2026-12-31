"""内部API（/internal/*）。bot / bot-mini からの送信・ランキング
集計・台帳参照/同期を受ける。共有シークレット必須。

app.py から挙動不変で切り出したもの。入出力・エラーコードは変えない。
"""
import secrets
from datetime import datetime, timedelta, timezone

from flask import request

import best_ledger as best_ledger_mod
import entries as entries_mod
from entry_service import COUNT_KEYS, _values_complete


def register_internal_api(app, cfg, store, song_data, entry_service,
                          ledger_service):
    """内部APIルートを登録する。依存はローカル別名で受け、本体は移設前と同一。"""
    resolve_authors = entry_service.resolve_authors
    decorate_entries = entry_service.decorate_entries
    find_message_entries = entry_service.find_message_entries
    locked = entry_service.locked
    perform_send = entry_service.perform_send
    ledger_state = ledger_service.ledger_state
    ledger_lock = ledger_service.ledger_lock
    sync_state = ledger_service.sync_state
    sync_lock = ledger_service.sync_lock
    current_ledger = ledger_service.current_ledger
    rebuild_best_ledger = ledger_service.rebuild_best_ledger
    run_ledger_rebuild_async = ledger_service.run_ledger_rebuild_async
    ledger_is_stale = ledger_service.ledger_is_stale
    ensure_ledger_fresh_async = ledger_service.ensure_ledger_fresh_async
    def internal_authorized():
        """共有シークレットが一致すれば True。未設定なら None（無効）。"""
        secret = cfg.get("internal_secret")
        if not secret:
            return None
        sent = request.headers.get("X-Internal-Secret", "")
        return bool(sent) and secrets.compare_digest(sent, secret)

    def internal_guard():
        authorized = internal_authorized()
        if authorized is None:
            return {"error": "internal_disabled"}, 503
        if not authorized:
            return {"error": "forbidden"}, 403
        return None

    def serialize_entry(entry):
        state = entry.get("state") or {}
        return {
            "key": entry["key"],
            "kind": entry["kind"],
            "song_title": entry.get("song_title"),
            # 難易度はプレイヤーごと。level はマスター由来（表示用）
            "players": [
                {"name": p.get("name"),
                 "difficulty": p.get("difficulty"),
                 "level": p.get("level"),
                 "name_image_base64": p.get("name_image_base64"),
                 "disconnected": bool(p.get("disconnected")),
                 **{k: p.get(k) for k in COUNT_KEYS}}
                for p in entry["players"]
            ],
            "status": entry.get("status", "pending"),
            "sent_saved": bool(state.get("sent_saved")),
            "locked": locked(entry),
            "complete": _values_complete(entry),
            "selected_player": state.get("selected_player"),
        }

    @app.route("/internal/registered")
    def internal_registered():
        guard = internal_guard()
        if guard:
            return guard
        user_id = request.args.get("user_id", "")
        if not user_id:
            return {"error": "user_id_required"}, 400
        return {"registered": store.has_token(user_id)}

    @app.route("/internal/entries/by-message", methods=["POST"])
    def internal_entries_by_message():
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        user_id = str(body.get("user_id") or "")
        message_id = str(body.get("message_id") or "")
        if not user_id or not message_id:
            return {"error": "user_id_and_message_id_required"}, 400
        author_id, matched = find_message_entries(message_id)
        # エントリ内容は投稿者本人にだけ返す。author_id は bot が
        # 「投稿者本人のみ」の案内を出すための照合用
        entries = ([serialize_entry(e) for e in matched]
                   if author_id == user_id else [])
        return {
            "author_id": author_id,
            "has_token": store.has_token(user_id),
            "entries": entries,
        }

    @app.route("/internal/ranking-entries", methods=["POST"])
    def internal_ranking_entries():
        """新曲チャレンジ集計用。設定チャンネル・期間・対象曲の
        統一エントリ（修正・ラベル反映済み）を返す。

        走査はファイル名/snowflake 時刻の window で期間近辺に絞り、
        候補だけに修正適用（decorate）を行う。曲名フィルタは
        修正で曲名が変わる場合があるため decorate の後で行う。
        """
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        guild_id = str(body.get("guild_id") or "")
        channel_id = str(body.get("channel_id") or "")
        song_title = body.get("song_title")
        start_at = entries_mod.parse_datetime(body.get("start_at"))
        end_at = entries_mod.parse_datetime(body.get("end_at"))
        if not guild_id or not channel_id or not song_title \
                or start_at is None or end_at is None or end_at < start_at:
            return {"error": "invalid_params"}, 400
        if end_at - start_at > timedelta(days=31):
            return {"error": "range_too_large"}, 400

        _titles, table = song_data()
        # ファイル名時刻と投稿時刻のずれ・再投稿履歴を見込んで広げる
        window = (start_at - timedelta(days=2), end_at + timedelta(days=2))
        loaded = entries_mod.load_entries(
            cfg["images_dir"], cfg["card_state_dir"],
            song_table=table, window=window)

        def record_matches(record):
            if record.get("bot") == "mini":
                return False
            posted_at = record.get("posted_at")
            if posted_at is None or not (start_at <= posted_at <= end_at):
                return False
            if str(record.get("channel_id") or "") != channel_id:
                return False
            record_guild = record.get("guild_id")
            return not record_guild or str(record_guild) == guild_id

        candidates = []
        for entry in loaded:
            if entry.get("kind") not in ("solo", "medley"):
                continue
            records = entry.get("discord_records") or []
            if any(record_matches(r) for r in records):
                candidates.append(entry)

        # bot は15秒でタイムアウトするので、ここでも Discord API は
        # 叩かない。期間内の新規投稿は author_id が記録済みで、
        # 不明分はキャッシュされた後の次回集計で入る
        resolve_authors(candidates, allow_api=False)
        now = datetime.now(timezone.utc)
        decorate_entries(candidates, now)

        def serialize_ranking_entry(entry):
            records = []
            for record in entry.get("discord_records") or []:
                records.append({
                    "author_id": record.get("author_id") or entry.get("author_id"),
                    "guild_id": record.get("guild_id"),
                    "channel_id": record.get("channel_id"),
                    "message_id": record.get("message_id"),
                    "original_message_id": record.get("original_message_id"),
                    "posted_at": (
                        record["posted_at"].astimezone(timezone.utc).isoformat()
                        if record.get("posted_at") else None
                    ),
                    "bot": record.get("bot"),
                })
            return {
                "key": entry["key"],
                "kind": entry["kind"],
                "format": entry.get("format"),
                "song_title": entry.get("song_title"),
                "image_name": entry.get("image_name"),
                "chart_type": entry.get("chart_type") or "unknown",
                "chart_type_auto": entry.get("chart_type_auto") or "unknown",
                "custom_chart_confirmed": bool(
                    entry.get("custom_chart_confirmed")),
                "chart_type_reasons": entry.get("chart_type_reasons") or [],
                "players": [
                    {"difficulty": p.get("difficulty"),
                     **{k: p.get(k) for k in COUNT_KEYS}}
                    for p in entry["players"]
                ],
                "records": records,
            }

        matched = [e for e in candidates if e.get("song_title") == song_title]
        return {"entries": [serialize_ranking_entry(e) for e in matched]}

    @app.route("/internal/best-ledger", methods=["POST"])
    def internal_best_ledger():
        """自己ベスト台帳の参照。ギルド・チャンネル・曲を指定して
        その曲の全ユーザー×難易度ベストを返す（将来の復刻
        チャレンジで bot が初期順位用に引く想定）。

        台帳が無い・古い場合は裏で再構築を始め、手元の台帳
        （無ければ空）を stale/building フラグ付きで返す。
        通常リクエストを全走査で塞がないため。"""
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        guild_id = str(body.get("guild_id") or "")
        # channel_id は任意。無ければギルド単位（旧チャンネル分含む）
        channel_id = body.get("channel_id")
        if channel_id is not None:
            channel_id = str(channel_id)
        song_title = body.get("song_title")
        song_id = body.get("song_id")
        limit = body.get("limit", 1000)
        if not guild_id.isdigit() or len(guild_id) > 32 \
                or (channel_id is not None and (
                    not channel_id.isdigit() or len(channel_id) > 32)):
            return {"error": "invalid_params"}, 400
        if song_title is not None and (
                not isinstance(song_title, str)
                or not 1 <= len(song_title) <= 200):
            return {"error": "invalid_params"}, 400
        if song_id is not None and (
                not isinstance(song_id, int)
                or isinstance(song_id, bool) or song_id <= 0):
            return {"error": "invalid_params"}, 400
        if song_title is None and song_id is None:
            return {"error": "invalid_params"}, 400
        if not isinstance(limit, int) or isinstance(limit, bool) \
                or not 1 <= limit <= 5000:
            return {"error": "invalid_params"}, 400
        ensure_ledger_fresh_async()
        ledger = current_ledger()
        rows = best_ledger_mod.query_rows(
            ledger, guild_id, channel_id, song_title=song_title,
            song_id=song_id, limit=limit)
        # 表示名と在籍状態はユーザー一覧から join する
        # （保存は別。脱退済み・未知はセカイの住人表示）
        rows = best_ledger_mod.join_display_names(
            rows, sync_state["directory"], guild_id)
        return {
            "rows": rows,
            "built_at": ledger.get("built_at") if ledger else None,
            "stale": ledger_is_stale(),
            "building": ledger_state["building"],
        }

    @app.route("/internal/best-ledger/rebuild", methods=["POST"])
    def internal_best_ledger_rebuild():
        """台帳の全走査再構築。既定は裏で走らせて202を返す。
        wait=true なら完了まで待つ（運用・初回流し込み確認用）。"""
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        if body.get("wait") is True:
            with ledger_lock:
                ledger_state["building"] = True
                try:
                    ledger = rebuild_best_ledger()
                finally:
                    ledger_state["building"] = False
            if ledger is None:
                return {"error": "master_data_unavailable"}, 503
            return {
                "ok": True,
                "built_at": ledger["built_at"],
                "rows": len(ledger["rows"]),
                "source_entries": ledger["source_entries"],
            }
        started = run_ledger_rebuild_async()
        return {"ok": True, "building": True, "started": started}, 202

    @app.route("/internal/best-ledger/guilds", methods=["POST"])
    def internal_best_ledger_guilds():
        """ランキング有効ギルド許可リストの同期（bot から）。
        正は bot 側設定。変わったら台帳を裏で再構築し、
        対象外ギルドの行を消す。"""
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        guilds = best_ledger_mod.normalize_ranking_guilds(
            body.get("guilds"))
        if guilds is None:
            return {"error": "invalid_params"}, 400
        with sync_lock:
            changed = sync_state["ranking_guilds"] != guilds
            if changed:
                best_ledger_mod.save_ranking_guilds(
                    cfg["ranking_guilds_path"], guilds)
                sync_state["ranking_guilds"] = guilds
        if changed:
            run_ledger_rebuild_async()
        return {
            "ok": True,
            "changed": changed,
            "guild_ids": [g["guild_id"] for g in guilds],
        }

    @app.route("/internal/user-directory/sync", methods=["POST"])
    def internal_user_directory_sync():
        """ユーザー一覧の同期（bot から）。ランキング有効ギルドの
        メンバー全一覧を受け取り、載っていない既存ユーザーを
        脱退（present=false）にする。空・不正なペイロードは
        前回状態を維持したまま弾く。"""
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        guild_id = str(body.get("guild_id") or "")
        members = best_ledger_mod.normalize_members(body.get("members"))
        if not guild_id.isdigit() or len(guild_id) > 32 \
                or members is None:
            return {"error": "invalid_params"}, 400
        with sync_lock:
            present, departed = best_ledger_mod.apply_member_sync(
                sync_state["directory"], guild_id, members)
            best_ledger_mod.save_directory(
                cfg["user_directory_path"], sync_state["directory"])
        return {"ok": True, "present": present, "departed": departed}

    @app.route("/internal/send", methods=["POST"])
    def internal_send():
        guard = internal_guard()
        if guard:
            return guard
        body = request.get_json(silent=True) or {}
        user_id = str(body.get("user_id") or "")
        message_id = str(body.get("message_id") or "")
        entry_key = str(body.get("entry_key") or "")
        try:
            player_index = int(body.get("player_index", 0))
        except (TypeError, ValueError):
            player_index = -1
        if not user_id or not message_id or not entry_key:
            return {"error": "missing_fields"}, 400
        author_id, matched = find_message_entries(message_id)
        if author_id != user_id:
            return {"ok": False, "saved": False, "locked": False,
                    "error_code": "not_author",
                    "message": "投稿者本人のみ送信できます。",
                    "problems": []}, 403
        entry = next((e for e in matched if e["key"] == entry_key), None)
        if entry is None:
            return {"ok": False, "saved": False, "locked": False,
                    "error_code": "entry_not_found",
                    "message": "このリザルトが見つかりません。"
                               "投稿から30日を過ぎている可能性があります。",
                    "problems": []}, 404
        result = perform_send(user_id, entry, player_index,
                              require_confirmed=False)
        result.pop("redirect_confirm", None)
        return result

    return app
