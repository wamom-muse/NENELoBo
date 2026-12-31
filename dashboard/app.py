"""NENELoBo ダッシュボード。

投稿者本人が自分のリザルトを確認・修正し、確定したものだけを
本人の SEKAI rec 連携トークンで送信するための Web サービス。
labeling-app（認証なし・内部向け）とは別サービスとして公開する。

公開経路は Cloudflare Tunnel（https 終端）→ localhost バインドの
このサービス。直接ポートを LAN に開けないこと。

Discord のリザルトメッセージに付く「プロセカレートへ送信」ボタン用に、
bot / bot-mini からの内部API（/internal/*）も持つ。送信ロジックと
トークン復号を bot 側に複製しないためで、Tunnel 経由の外部からは
叩けないよう共有シークレット（X-Internal-Secret）必須にする。
"""
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (
    Flask, abort, redirect, render_template_string, request, send_file,
    session, url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

import api_keys as api_keys_mod
import best_ledger as best_ledger_mod
import discord_api
import entries as entries_mod
import sekai_rec
from store import Store, TokenCipher, content_hash

JST = timezone(timedelta(hours=9))
COUNT_KEYS = sekai_rec.JUDGEMENT_KEYS
# 1回のリクエストで Discord API へ問い合わせる投稿者特定の上限（キャッシュで収束する）
AUTHOR_LOOKUP_LIMIT = 100


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class OneTimeRevealStore:
    """発行直後のAPIキー平文を一度だけ表示するための短命ストア。

    POSTで直接ページを返すと再読み込みでPOSTが再送され、キーが
    繰り返し発行されてしまう。PRG（POST→リダイレクト→GET）にし、
    平文はセッションcookieではなくこのサーバー側ストアに置いて、
    リダイレクト先のGETで消費（即削除）する。

    dashboardはgunicornワーカー1固定（Dockerfile参照）なので
    プロセス内ストアで足りる。ワーカーを増やす場合は共有ストアが要る。
    """

    def __init__(self, ttl_seconds=120, clock=time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._items = {}  # reveal_id -> (user_id, plaintext, expires_at)

    def _purge_locked(self, now):
        expired = [rid for rid, (_uid, _pt, exp) in self._items.items()
                   if exp <= now]
        for rid in expired:
            del self._items[rid]

    def put(self, user_id, plaintext):
        reveal_id = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            self._purge_locked(now)
            self._items[reveal_id] = (
                str(user_id), plaintext, now + self.ttl_seconds)
        return reveal_id

    def pop(self, reveal_id, user_id):
        """所有者が一致し期限内なら平文を返して即削除する。"""
        if not reveal_id:
            return None
        now = self.clock()
        with self._lock:
            self._purge_locked(now)
            item = self._items.get(reveal_id)
            if item is None or item[0] != str(user_id):
                return None
            del self._items[reveal_id]
            return item[1]


# bot / bot-mini との内部API用シークレットの導出ラベル（bot/sekai-send.js と共通）
INTERNAL_SECRET_LABEL = b"nenelobo-dashboard-internal-v1"


def derive_internal_secret(env=None):
    """内部APIの共有シークレットを返す。未設定なら None（内部API無効）。

    DASHBOARD_INTERNAL_SECRET があればそれを使う。無ければ
    DASHBOARD_SESSION_SECRET から HMAC で導出する（全コンテナが同じ
    .env を読むため、追加の .env 項目なしで bot と一致させられる。
    セッション署名鍵そのものは送らない）。
    """
    env = os.environ if env is None else env
    explicit = (env.get("DASHBOARD_INTERNAL_SECRET") or "").strip()
    if explicit:
        return explicit
    session_secret = (env.get("DASHBOARD_SESSION_SECRET") or "").strip()
    if not session_secret:
        return None
    return hmac.new(
        session_secret.encode("utf-8"), INTERNAL_SECRET_LABEL,
        hashlib.sha256).hexdigest()


def create_app(config=None):
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    # 台帳再構築の完了行など運用上見たい INFO を本番ログへ出す
    # （既定の WARNING では gunicorn 経由で表に出なかった）。
    # Flask 既定の stderr ハンドラが付いていない環境でも
    # docker compose logs に出るよう、無ければ明示的に付ける
    app.logger.setLevel(logging.INFO)
    if not app.logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(
            "[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
        app.logger.addHandler(handler)

    data_dir = Path(os.environ.get("DATA_DIR", "/app/data"))
    cfg = {
        "images_dir": Path(os.environ.get(
            "LABELING_IMAGES_DIR", data_dir / "labeling" / "images")),
        "discarded_dir": Path(os.environ.get(
            "LABELING_DISCARDED_DIR", data_dir / "labeling" / "discarded")),
        "card_state_dir": Path(os.environ.get(
            "CARD_STATE_DIR", data_dir / "card-states")),
        "assets_dir": Path(os.environ.get("ASSETS_DIR", "/app/assets")),
        "db_path": Path(os.environ.get(
            "DASHBOARD_DB_PATH", data_dir / "dashboard" / "dashboard.sqlite3")),
        # 公開API用ユーザーキー（result-calc と共有。api_keys.py 参照）
        "api_keys_path": Path(os.environ.get(
            "API_KEYS_PATH", data_dir / "api-keys.json")),
        # 運用者キー未設定のままユーザーキーを発行すると認証必須に
        # なり内部Botが止まるため、UIで警告するために見る
        "operator_key_set": bool(
            os.environ.get("OCR_API_KEY", "").strip()),
        # 発行直後の平文表示の有効期限（秒）。リダイレクト直後に
        # 消費される想定なので短くてよい
        "api_key_reveal_ttl_seconds": 120,
        "labeling_app_url": os.environ.get(
            "LABELING_APP_URL", "http://labeling-app:53750"),
        # コミュニティ・ラベリング公開（/labeling/ 中継）の設定。
        # ギルド/ロールは Top of the SEKAI の鯖民ロールが既定。
        # オーナーはロール確認を迂回して管理者になる。IDは
        # LABELING_OWNER_ID、無ければ既存の TTS_OWNER_ID を使う
        "labeling_guild_id": os.environ.get(
            "LABELING_GUILD_ID", "1069095722781253702"),
        "labeling_role_id": os.environ.get(
            "LABELING_ROLE_ID", "1173971997798187018"),
        "labeling_owner_id": os.environ.get("LABELING_OWNER_ID")
        or os.environ.get("TTS_OWNER_ID", ""),
        "labeling_role_cache_ttl": 600,
        # 夜間検証レポート静的サイト（/nightly/）の生成物置き場。
        # labeling-app の nightly_report_site.py が
        # /app/data/labeling/nightly-site へ生成する（共有ボリューム）。
        "nightly_site_dir": Path(os.environ.get(
            "NIGHTLY_SITE_DIR", data_dir / "labeling" / "nightly-site")),
        "fetch_guild_member": discord_api.fetch_guild_member,
        "public_url": os.environ.get(
            "DASHBOARD_PUBLIC_URL", "https://nenelobo.wamom.f5.si").rstrip("/"),
        "discord_client_id": os.environ.get("DASHBOARD_DISCORD_CLIENT_ID")
        or os.environ.get("CLIENT_ID", ""),
        "discord_client_secret": os.environ.get(
            "DASHBOARD_DISCORD_CLIENT_SECRET", ""),
        "bot_tokens": [
            os.environ.get("DISCORD_TOKEN", ""),
            os.environ.get("MINI_DISCORD_TOKEN", ""),
        ],
        "dev_login": _env_bool("DASHBOARD_DEV_LOGIN"),
        "internal_secret": derive_internal_secret(),
        "sekai_post": sekai_rec.post_result,
        "fetch_message_author": discord_api.fetch_message_author,
        "fetch_message_author_detailed":
            discord_api.fetch_message_author_detailed,
        "fetch_channel_guild": discord_api.fetch_channel_guild,
        # 自己ベスト台帳（best_ledger.py）。保存先は既定で状態DBと
        # 同じディレクトリ。鮮度を過ぎたら裏で全走査再構築する
        "best_ledger_path": (
            Path(os.environ["BEST_LEDGER_PATH"])
            if os.environ.get("BEST_LEDGER_PATH") else None),
        "best_ledger_max_age_seconds": int(
            os.environ.get("BEST_LEDGER_MAX_AGE_SECONDS", "3600")),
        "best_ledger_autobuild": _env_bool(
            "BEST_LEDGER_AUTOBUILD", default=True),
        # 起動直後の全走査で通常リクエストと競合しないよう少し待つ
        "best_ledger_autobuild_delay_seconds": int(os.environ.get(
            "BEST_LEDGER_AUTOBUILD_DELAY_SECONDS", "60")),
        # 帰属キャッシュ育成（投稿者不明・旧チャンネルのギルド不明を
        # 裏で少しずつ Discord API で特定する）のペース。
        # 再構築や通常リクエストを塞がないよう小バッチ＋間隔付き
        "best_ledger_cultivation_batch": int(os.environ.get(
            "BEST_LEDGER_CULTIVATION_BATCH", "20")),
        "best_ledger_cultivation_interval_seconds": float(os.environ.get(
            "BEST_LEDGER_CULTIVATION_INTERVAL_SECONDS", "30")),
        "best_ledger_cultivation_call_delay_seconds": float(
            os.environ.get(
                "BEST_LEDGER_CULTIVATION_CALL_DELAY_SECONDS", "0.5")),
        # ランキング有効ギルド許可リストとユーザー一覧。
        # 正は bot 側設定・メンバー一覧で、bot が内部APIで同期する
        "ranking_guilds_path": (
            Path(os.environ["RANKING_GUILDS_PATH"])
            if os.environ.get("RANKING_GUILDS_PATH") else None),
        "user_directory_path": (
            Path(os.environ["USER_DIRECTORY_PATH"])
            if os.environ.get("USER_DIRECTORY_PATH") else None),
    }
    if config:
        cfg.update(config)
    if not cfg.get("best_ledger_path"):
        cfg["best_ledger_path"] = (
            Path(cfg["db_path"]).parent / "best-ledger.json")
    cfg["best_ledger_path"] = Path(cfg["best_ledger_path"])
    if not cfg.get("ranking_guilds_path"):
        cfg["ranking_guilds_path"] = (
            Path(cfg["db_path"]).parent / "ranking-guilds.json")
    cfg["ranking_guilds_path"] = Path(cfg["ranking_guilds_path"])
    if not cfg.get("user_directory_path"):
        cfg["user_directory_path"] = (
            Path(cfg["db_path"]).parent / "user-directory.json")
    cfg["user_directory_path"] = Path(cfg["user_directory_path"])
    app.config["DASH"] = cfg

    secret = os.environ.get("DASHBOARD_SESSION_SECRET", "")
    if not secret:
        secret = secrets.token_hex(32)
        app.logger.warning(
            "DASHBOARD_SESSION_SECRET 未設定のため一時鍵を使います"
            "（再起動でログインが切れます）")
    app.secret_key = secret
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg["public_url"].startswith("https://"),
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )

    store = Store(cfg["db_path"], cipher=cfg.get("cipher") or TokenCipher())
    app.config["STORE"] = store
    api_key_store = api_keys_mod.ApiKeyStore(cfg["api_keys_path"])
    app.config["API_KEY_STORE"] = api_key_store
    reveal_store = OneTimeRevealStore(
        ttl_seconds=cfg["api_key_reveal_ttl_seconds"])
    app.config["API_KEY_REVEAL_STORE"] = reveal_store
    if not store.cipher.available:
        app.logger.warning(
            "DASHBOARD_TOKEN_ENCRYPTION_KEY 未設定/不正のため、"
            "SEKAI rec トークン登録は無効です")

    song_cache = {"mtime": None, "titles": [], "table": {}}

    def song_data():
        assets = cfg["assets_dir"]
        try:
            mtime = max(
                (assets / "musics.json").stat().st_mtime,
                (assets / "musicDifficulties.json").stat().st_mtime,
            )
        except OSError:
            return [], {}
        if song_cache["mtime"] != mtime:
            titles, table = entries_mod.load_song_data(assets)
            song_cache.update(mtime=mtime, titles=titles, table=table)
        return song_cache["titles"], song_cache["table"]

    # ---- 認証まわり ----
    def current_user():
        user = session.get("user")
        return user if isinstance(user, dict) and user.get("id") else None

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    def check_csrf():
        sent = request.form.get("csrf_token", "")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "CSRFトークンが不正です")

    def flash(message, kind="info"):
        session.setdefault("flashes", []).append({"kind": kind, "message": message})

    def pop_flashes():
        return session.pop("flashes", [])

    def redirect_uri():
        return os.environ.get("DASHBOARD_REDIRECT_URI") or (
            cfg["public_url"] + "/auth/callback")

    @app.route("/login")
    def login():
        if current_user():
            return redirect(url_for("index"))
        if not cfg["discord_client_id"] or not cfg["discord_client_secret"]:
            return render_template_string(
                LOGIN_HTML, flashes=pop_flashes(), oauth_ready=False,
                dev_login=cfg["dev_login"], csrf=csrf_token())
        state = secrets.token_urlsafe(32)
        session["oauth_state"] = state
        return redirect(discord_api.authorize_url(
            cfg["discord_client_id"], redirect_uri(), state))

    @app.route("/auth/callback")
    def auth_callback():
        state = request.args.get("state", "")
        if not state or not secrets.compare_digest(
                state, session.pop("oauth_state", "")):
            flash("ログインの状態確認に失敗しました。もう一度お試しください。", "error")
            return redirect(url_for("index"))
        code = request.args.get("code", "")
        access_token = discord_api.exchange_code(
            cfg["discord_client_id"], cfg["discord_client_secret"],
            code, redirect_uri()) if code else None
        user = discord_api.fetch_current_user(access_token) if access_token else None
        if not user:
            flash("Discordログインに失敗しました。", "error")
            return redirect(url_for("index"))
        session.permanent = True
        session["user"] = {
            "id": str(user["id"]),
            "username": user.get("global_name") or user.get("username") or "",
        }
        session["csrf"] = secrets.token_urlsafe(32)
        return redirect(url_for("index"))

    @app.route("/dev-login")
    def dev_login():
        # ローカル確認専用。DASHBOARD_DEV_LOGIN=1 のときだけ有効（本番では絶対に付けない）
        if not cfg["dev_login"]:
            abort(404)
        user_id = request.args.get("user_id", "100000000000000001")
        session.permanent = True
        session["user"] = {"id": str(user_id), "username": "dev-user"}
        session["csrf"] = secrets.token_urlsafe(32)
        return redirect(url_for("index"))

    @app.route("/logout", methods=["POST"])
    def logout():
        check_csrf()
        session.clear()
        return redirect(url_for("index"))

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

    # ---- 自己ベスト台帳 ----
    # 正は labeling 側データで、台帳は全走査再構築できる集約
    # キャッシュ。差分更新は持たず、鮮度（既定1時間）を過ぎたら
    # 裏スレッドで再構築する。修正・削除は再構築で必ず反映され、
    # 古い行が残らない代わりに、反映は最大で鮮度分だけ遅れる。
    # 台帳に入れるのはランキング有効ギルド（bot が同期する
    # 許可リスト）のデータだけ。未同期の間は空に保つ安全側。
    # 表示名はユーザー一覧（別ファイル）で持ち、参照時に join する。
    ledger_state = {"ledger": None, "building": False}
    ledger_lock = threading.Lock()
    sync_state = {
        # None は未同期。同期後は [{guild_id, result_channel_id}]
        "ranking_guilds": best_ledger_mod.load_ranking_guilds(
            cfg["ranking_guilds_path"]),
        "directory": best_ledger_mod.load_directory(
            cfg["user_directory_path"]),
    }
    sync_lock = threading.Lock()

    def current_ledger():
        if ledger_state["ledger"] is None:
            ledger_state["ledger"] = best_ledger_mod.load_ledger(
                cfg["best_ledger_path"])
        return ledger_state["ledger"]

    def ranking_guild_ids():
        guilds = sync_state["ranking_guilds"]
        if guilds is None:
            return None
        return sorted(g["guild_id"] for g in guilds)

    def channel_guild_map():
        """チャンネル→ギルド解決キャッシュの確定分 {channel: guild}。"""
        return {
            channel_id: row["guild_id"]
            for channel_id, row
            in store.get_channel_guild_cache_map().items()
            if row.get("found") and row.get("guild_id")
        }

    def rebuild_best_ledger():
        """全走査して台帳を作り直す。呼び出し側で ledger_lock を
        保持すること。マスターデータが読めないときは既存台帳を
        空で上書きせず None を返す。許可リスト未同期の間は
        他ギルドのデータを入れないよう空の台帳を書く。"""
        ranking_guilds = sync_state["ranking_guilds"]
        if ranking_guilds is None:
            ledger = best_ledger_mod.make_ledger(
                [], 0, ranking_guild_ids=None)
            best_ledger_mod.save_ledger(cfg["best_ledger_path"], ledger)
            ledger_state["ledger"] = ledger
            app.logger.info(
                "ランキング有効ギルド未同期のため台帳は空です")
            return ledger
        _titles, table = song_data()
        if not table:
            app.logger.warning(
                "マスターデータが読めないため台帳再構築を中止します")
            return None
        all_entries = entries_mod.load_entries(
            cfg["images_dir"], cfg["card_state_dir"], song_table=table)
        # 再構築では Discord API を叩かない（resolve_authors 参照）。
        # author不明のままの分は今回の台帳に入らず、通常経路で
        # キャッシュされた後の次回再構築で入る
        targets = [e for e in all_entries
                   if e.get("kind") in ("solo", "medley")]
        resolve_authors(targets, allow_api=False)
        now = datetime.now(timezone.utc)
        for i in range(0, len(all_entries), 500):
            decorate_entries(all_entries[i:i + 500], now)
            # 裏スレッドが通常リクエストの処理を譲る（GIL/I/O競合対策）
            time.sleep(0.01)
        stats = {}
        rows = best_ledger_mod.build_rows(
            all_entries, table,
            song_ids=best_ledger_mod.load_song_ids(cfg["assets_dir"]),
            ranking_guilds=ranking_guilds,
            channel_guilds=channel_guild_map(), stats=stats)
        ledger = best_ledger_mod.make_ledger(
            rows, len(all_entries),
            ranking_guild_ids=ranking_guild_ids())
        best_ledger_mod.save_ledger(cfg["best_ledger_path"], ledger)
        ledger_state["ledger"] = ledger
        app.logger.info(
            "自己ベスト台帳を再構築しました: %d行（元エントリ%d件、"
            "未収録: 帰属情報なし%d件・投稿者不明%d件・"
            "ギルド不明%d件・他ギルド%d件）",
            len(rows), len(all_entries),
            stats.get("missing_attribution", 0),
            stats.get("unknown_author", 0),
            stats.get("unknown_guild", 0), stats.get("other_guild", 0))
        return ledger

    def run_ledger_rebuild():
        if not ledger_lock.acquire(blocking=False):
            return False
        ledger_state["building"] = True
        try:
            rebuild_best_ledger()
        except Exception:
            app.logger.exception("自己ベスト台帳の再構築に失敗しました")
        finally:
            ledger_state["building"] = False
            ledger_lock.release()
        return True

    def ledger_is_stale():
        ledger = current_ledger()
        age = best_ledger_mod.ledger_age_seconds(ledger)
        if age is None or age > cfg["best_ledger_max_age_seconds"]:
            return True
        # 許可リストが構築時と変わっていたら鮮度内でも再構築する
        return ledger.get("ranking_guild_ids") != ranking_guild_ids()

    def ensure_ledger_fresh_async():
        if ledger_is_stale() and not ledger_state["building"]:
            threading.Thread(
                target=run_ledger_rebuild, daemon=True,
                name="best-ledger-rebuild").start()

    def run_ledger_rebuild_async():
        if ledger_state["building"]:
            return False
        threading.Thread(
            target=run_ledger_rebuild, daemon=True,
            name="best-ledger-rebuild").start()
        return True

    # ---- 帰属キャッシュ育成 ----
    # 投稿者不明・旧チャンネルのギルド不明のまま台帳に入らない
    # 過去分を、裏スレッドで少しずつ Discord API で特定して
    # author / channel-guild キャッシュを育てる。再構築本体では
    # API を叩かない（#219 の詰まり対策）ため、育成は再構築と
    # 別スレッドで小バッチ＋間隔付きで進め、特定できた分は
    # 次回再構築で台帳に入る。削除済み等で確定した否定は
    # definitive として記録し、二度と引かない。
    CULTIVATION_RETRY_DAYS = 1
    CULTIVATION_REBUILD_EVERY = 200

    def _cache_retry_due(cached, now):
        """否定キャッシュを再試行してよいか。確定分は再試行しない。"""
        if not cached:
            return True
        if cached.get("found"):
            return False
        if cached.get("definitive"):
            return False
        fetched_at = entries_mod.parse_datetime(cached.get("fetched_at"))
        return fetched_at is None or fetched_at <= (
            now - timedelta(days=CULTIVATION_RETRY_DAYS))

    def collect_cultivation_targets():
        """特定すべき (author対象, channel対象, 理由) を返す。

        理由は対象0件のときの切り分け用（"unsynced" 許可リスト
        未同期 / "no_song_table" マスター読めない / "ok" 通常）。
        """
        ranking_guilds = sync_state["ranking_guilds"]
        if ranking_guilds is None:
            return [], [], "unsynced"
        _titles, table = song_data()
        if not table:
            return [], [], "no_song_table"
        all_entries = entries_mod.load_entries(
            cfg["images_dir"], cfg["card_state_dir"], song_table=table)
        targets = [e for e in all_entries
                   if e.get("kind") in ("solo", "medley")]
        resolve_authors(targets, allow_api=False)
        now = datetime.now(timezone.utc)
        for i in range(0, len(all_entries), 500):
            decorate_entries(all_entries[i:i + 500], now)
            time.sleep(0.01)
        found = best_ledger_mod.attribution_targets(
            all_entries, table, ranking_guilds=ranking_guilds,
            channel_guilds=channel_guild_map())
        author_cache = store.get_author_cache_map()
        author_targets = [
            key for key in found["author"]
            if _cache_retry_due(author_cache.get(key), now)]
        channel_cache = store.get_channel_guild_cache_map()
        channel_targets = [
            channel_id for channel_id in found["channel"]
            if _cache_retry_due(channel_cache.get(channel_id), now)]
        return author_targets, channel_targets, "ok"

    def cultivate_batch(author_targets, channel_targets, batch):
        """対象を最大 batch 件だけ特定する。チャンネル解決を先に
        （1件で旧チャンネル分の大量の行が解けるため）。
        戻り値: (処理数, 解決数, 残りauthor対象, 残りchannel対象)。"""
        call_delay = cfg["best_ledger_cultivation_call_delay_seconds"]
        processed = resolved = 0
        remaining_channels = list(channel_targets)
        remaining_authors = list(author_targets)
        while remaining_channels and processed < batch:
            channel_id = remaining_channels.pop(0)
            cached = store.get_channel_guild_cache_map().get(channel_id)
            if not _cache_retry_due(
                    cached, datetime.now(timezone.utc)):
                continue
            guild_id, definitive = cfg["fetch_channel_guild"](
                channel_id, cfg["bot_tokens"])
            store.set_channel_guild_cache(
                channel_id, guild_id, guild_id is not None,
                definitive=definitive)
            processed += 1
            if guild_id:
                resolved += 1
            if call_delay:
                time.sleep(call_delay)
        while remaining_authors and processed < batch:
            channel_id, message_id = remaining_authors.pop(0)
            cached = store.get_author_cache(channel_id, message_id)
            if not _cache_retry_due(
                    cached, datetime.now(timezone.utc)):
                continue
            result, definitive = cfg["fetch_message_author_detailed"](
                channel_id, message_id, cfg["bot_tokens"])
            if result and result.get("author_id"):
                store.set_author_cache(
                    channel_id, message_id, result["author_id"],
                    result.get("posted_at"), result.get("guild_id"),
                    True, definitive=True)
                resolved += 1
            else:
                store.set_author_cache(
                    channel_id, message_id, None, None, None, False,
                    definitive=definitive)
            processed += 1
            if call_delay:
                time.sleep(call_delay)
        return processed, resolved, remaining_authors, remaining_channels

    def ledger_cultivation_loop():
        app.logger.info(
            "台帳帰属キャッシュ育成を開始します"
            "（%s秒後、バッチ%d件・間隔%s秒）",
            cfg["best_ledger_autobuild_delay_seconds"],
            max(1, int(cfg["best_ledger_cultivation_batch"])),
            cfg["best_ledger_cultivation_interval_seconds"])
        time.sleep(cfg["best_ledger_autobuild_delay_seconds"])
        batch = max(1, int(cfg["best_ledger_cultivation_batch"]))
        interval = max(
            0.0, float(cfg["best_ledger_cultivation_interval_seconds"]))
        resolved_since_rebuild = 0
        while True:
            try:
                if ledger_state["building"]:
                    time.sleep(10)
                    continue
                author_targets, channel_targets, reason = \
                    collect_cultivation_targets()
                if not author_targets and not channel_targets:
                    # 対象0件でも理由を残す（動いていないのか
                    # 特定すべきものが無いのかをログで切り分ける）
                    app.logger.info(
                        "台帳帰属キャッシュ育成: 対象なし（%s）",
                        {"unsynced": "ランキング有効ギルド未同期",
                         "no_song_table": "マスターデータが読めない",
                         "ok": "特定すべき過去分なし"}.get(
                             reason, reason))
                    time.sleep(600)
                    continue
                app.logger.info(
                    "台帳帰属キャッシュ育成: 対象 投稿者%d件・"
                    "チャンネル%d件",
                    len(author_targets), len(channel_targets))
                while author_targets or channel_targets:
                    while ledger_state["building"]:
                        time.sleep(10)
                    processed, resolved, author_targets, \
                        channel_targets = cultivate_batch(
                            author_targets, channel_targets, batch)
                    resolved_since_rebuild += resolved
                    app.logger.info(
                        "台帳帰属キャッシュ育成: %d件処理・%d件解決"
                        "（残り 投稿者%d件・チャンネル%d件）",
                        processed, resolved, len(author_targets),
                        len(channel_targets))
                    if resolved_since_rebuild and (
                            not author_targets and not channel_targets
                            or resolved_since_rebuild
                            >= CULTIVATION_REBUILD_EVERY):
                        # 特定できた分を台帳へ反映する
                        run_ledger_rebuild_async()
                        resolved_since_rebuild = 0
                    if author_targets or channel_targets:
                        time.sleep(interval)
                time.sleep(600)
            except Exception:
                app.logger.exception("台帳帰属キャッシュ育成に失敗しました")
                time.sleep(600)

    if cfg["best_ledger_autobuild"]:
        def ledger_watch_loop():
            app.logger.info(
                "自己ベスト台帳の鮮度確認を開始します（%s秒後）",
                cfg["best_ledger_autobuild_delay_seconds"])
            time.sleep(cfg["best_ledger_autobuild_delay_seconds"])
            while True:
                try:
                    stale = ledger_is_stale()
                    app.logger.info(
                        "自己ベスト台帳の鮮度確認: %s",
                        "古いため再構築します" if stale else "鮮度内")
                    if stale:
                        ensure_ledger_fresh_async()
                except Exception:
                    app.logger.exception("台帳の鮮度確認に失敗しました")
                time.sleep(600)

        threading.Thread(
            target=ledger_watch_loop, daemon=True,
            name="best-ledger-watch").start()
        threading.Thread(
            target=ledger_cultivation_loop, daemon=True,
            name="best-ledger-cultivation").start()
    else:
        app.logger.warning(
            "自己ベスト台帳の自動再構築・育成は無効です"
            "（BEST_LEDGER_AUTOBUILD）")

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

    # ---- 画面 ----
    def render_index(user, new_api_key=None):
        titles, _table = song_data()
        html = render_template_string(
            INDEX_HTML,
            user=user,
            flashes=pop_flashes(),
            csrf=csrf_token(),
            has_token=store.has_token(user["id"]),
            token_cipher_ready=store.cipher.available,
            entries=load_user_entries(user["id"]),
            titles=titles,
            difficulties=sekai_rec.DIFFICULTIES,
            count_keys=COUNT_KEYS,
            api_keys=api_key_store.list_for_user(user["id"]),
            api_key_max=api_keys_mod.MAX_KEYS_PER_USER,
            new_api_key=new_api_key,
            operator_key_set=cfg["operator_key_set"],
        )
        response = app.response_class(html)
        if new_api_key:
            # 平文を含むページをブラウザ／中間キャッシュに残さない
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.route("/")
    def index():
        user = current_user()
        if not user:
            return render_template_string(
                LOGIN_HTML, flashes=pop_flashes(),
                oauth_ready=bool(cfg["discord_client_id"]
                                 and cfg["discord_client_secret"]),
                dev_login=cfg["dev_login"], csrf=csrf_token())
        # 発行直後のリダイレクト先でのみ平文を一度だけ消費して表示。
        # 再読み込みでは消費済みなので平文は出ず、再発行もされない
        new_api_key = reveal_store.pop(
            request.args.get("issued", ""), user["id"])
        return render_index(user, new_api_key=new_api_key)

    @app.route("/api-keys", methods=["POST"])
    def issue_api_key():
        user = current_user() or abort(401)
        check_csrf()
        try:
            _record, plaintext = api_key_store.issue(
                user["id"], request.form.get("label", ""))
        except api_keys_mod.ApiKeyLimitExceeded as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        # PRG: 直接ページを返すと再読み込みでPOSTが再送され
        # キーが繰り返し発行されるため、必ずリダイレクトする。
        # 平文はcookieに載せず、短命の一度きりストア経由で
        # リダイレクト先のGETで一度だけ表示する。
        reveal_id = reveal_store.put(user["id"], plaintext)
        flash("APIキーを発行しました。この画面を離れると再表示できません。")
        return redirect(url_for("index", issued=reveal_id), code=303)

    @app.route("/api-keys/<key_id>/delete", methods=["POST"])
    def delete_api_key(key_id):
        user = current_user() or abort(401)
        check_csrf()
        if api_key_store.revoke(user["id"], key_id):
            flash("APIキーを失効させました。")
        else:
            flash("そのAPIキーは見つかりませんでした。", "error")
        return redirect(url_for("index"))

    # ---- コミュニティ・ラベリング（/labeling/ 中継） ----
    def labeling_role(user):
        """'owner' / 'member' / None を返す。API障害時は fail-closed。

        ロール確認結果はセッションに TTL キャッシュする
        （ロールを剥がされた場合は最大 TTL 分だけ遅れて失効）。
        """
        owner_id = str(cfg.get("labeling_owner_id") or "")
        if owner_id and str(user["id"]) == owner_id:
            return "owner"
        cached = session.get("labeling_role")
        now = time.time()
        if isinstance(cached, dict) and cached.get("user_id") == str(user["id"]) \
                and now - float(cached.get("checked_at") or 0) \
                < cfg["labeling_role_cache_ttl"]:
            return cached.get("role")
        role = None
        try:
            member = cfg["fetch_guild_member"](
                cfg["labeling_guild_id"], str(user["id"]),
                cfg["bot_tokens"])
        except Exception as e:
            app.logger.warning("ギルドメンバー確認に失敗: %s", e)
            member = None
        if isinstance(member, dict):
            roles = [str(r) for r in (member.get("roles") or [])]
            if str(cfg["labeling_role_id"]) in roles:
                role = "member"
        session["labeling_role"] = {
            "user_id": str(user["id"]), "role": role, "checked_at": now}
        return role

    @app.route("/labeling")
    def labeling_redirect():
        return redirect("/labeling/", code=302)

    @app.route("/labeling/csrf-token")
    def labeling_csrf_token():
        user = current_user()
        if not user:
            return {"error": "login_required"}, 401
        if labeling_role(user) is None:
            return {"error": "forbidden"}, 403
        return {"csrf_token": csrf_token()}

    @app.route("/labeling/", defaults={"path": ""},
               methods=["GET", "POST", "DELETE", "PUT", "PATCH"])
    @app.route("/labeling/<path:path>",
               methods=["GET", "POST", "DELETE", "PUT", "PATCH"])
    def labeling_proxy(path):
        """labeling-app への中継。ログイン＋鯖民ロール（またはオーナー）必須。

        権限の最終判定は labeling-app 側（署名ヘッダーの role）でも行う。
        書き込み系はセッション CSRF トークン（X-CSRF-Token）必須。
        """
        user = current_user()
        is_api = path.startswith("api/")
        if not user:
            if is_api:
                return {"error": "login_required"}, 401
            return redirect(url_for("login"))
        role = labeling_role(user)
        if role is None:
            if is_api:
                return {"error": "forbidden"}, 403
            return (
                "<!DOCTYPE html><html lang=\"ja\"><meta charset=\"utf-8\">"
                "<title>教師データ入力</title>"
                "<p>このページは Top of the SEKAI の鯖民ロール保持者"
                "向けだよ。ロールが付いたらまた来てね。</p>"
                "<p><a href=\"/\">ダッシュボードへ戻る</a></p>"), 403
        if request.method not in ("GET", "HEAD"):
            sent = request.headers.get("X-CSRF-Token", "")
            if not sent or not secrets.compare_digest(
                    sent, session.get("csrf", "")):
                return {"error": "csrf_token_invalid"}, 400
        if not cfg["labeling_app_url"]:
            return {"error": "labeling_app_unavailable"}, 503
        target_path = "/" + urllib.parse.quote(path, safe="/")
        query = request.query_string.decode("utf-8", "replace")
        sign_path = target_path + (("?" + query) if query else "")
        url = cfg["labeling_app_url"].rstrip("/") + sign_path
        headers = labeling_headers(request.method, sign_path, user, role)
        headers["X-Forwarded-Prefix"] = "/labeling"
        if request.content_type:
            headers["Content-Type"] = request.content_type
        body = request.get_data() if request.method not in ("GET", "HEAD") else None
        req = urllib.request.Request(
            url, data=body, headers=headers, method=request.method)
        # リプレイ計測（オーナー）は長くかかるため余裕を持たせる
        timeout = 900 if path.startswith("api/evaluate/replay") else 60
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                status = resp.status
                content_type = resp.headers.get("Content-Type")
                upstream_cache = resp.headers.get("Cache-Control")
        except urllib.error.HTTPError as e:
            data = e.read()
            status = e.code
            content_type = e.headers.get("Content-Type") if e.headers else None
            upstream_cache = None
        except Exception as e:
            app.logger.warning("labeling-app 中継に失敗: %s", e)
            return {"error": "labeling_app_unavailable"}, 502
        response = app.response_class(data, status=status)
        if content_type:
            response.headers["Content-Type"] = content_type
        # 画像・サムネイルは上流のキャッシュ指示を通す
        # （全部 no-store にすると一覧再描画のたび全サムネイル再取得になる）
        if (upstream_cache and request.method == "GET" and path.startswith(
                ("thumbs/", "medium/", "images/"))):
            response.headers["Cache-Control"] = upstream_cache
        else:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    # ---- 夜間検証レポート（/nightly/ 静的サイト） ----
    def nightly_response(response):
        # 集計HTMLは人によって表示が変わらないのでログインなしで公開する。
        # ただし検索エンジンには載せない。生成済みHTMLにも効くよう、
        # metaタグではなく応答ヘッダーで付ける。
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Cache-Control"] = "public, max-age=300"
        return response

    @app.route("/nightly")
    def nightly_redirect():
        return nightly_response(redirect("/nightly/", code=302))

    @app.route("/nightly/", defaults={"path": ""})
    @app.route("/nightly/<path:path>")
    def nightly_site(path):
        """夜間検証レポートの静的HTMLをログインなしで配信する。

        生成物は labeling-app の nightly_report_site.py が
        nightly_site_dir へ出す集計HTMLのみで、ここでは .html 以外を
        配信せず、nightly_site_dir の外も出さない。
        dashboard本体や /labeling/ の認証は変えない。
        """
        site_dir = Path(cfg["nightly_site_dir"]).resolve()
        rel = path or "index.html"
        if rel.endswith("/"):
            rel += "index.html"
        target = (site_dir / rel).resolve()
        if (target.suffix != ".html"
                or site_dir not in target.parents
                or not target.is_file()):
            return nightly_response(app.response_class(
                "<!DOCTYPE html><html lang=\"ja\"><meta charset=\"utf-8\">"
                "<title>夜間検証レポート</title>"
                "<p>まだレポートが生成されていないよ。"
                "夜間検証のあとにまた来てね。</p>"
                "<p><a href=\"/nightly/\">レポート一覧へ</a></p>",
                status=404, mimetype="text/html; charset=utf-8"))
        return nightly_response(
            send_file(target, mimetype="text/html; charset=utf-8"))

    @app.route("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.route("/token", methods=["POST"])
    def save_token():
        user = current_user() or abort(401)
        check_csrf()
        token = request.form.get("token", "").strip()
        if not token:
            flash("トークンが空です。", "error")
        elif not store.cipher.available:
            flash("サーバー側の暗号化鍵が未設定のため、トークンを保存できません。"
                  "管理者に連絡してください。", "error")
        else:
            store.set_token(user["id"], token)
            flash("SEKAI rec 連携トークンを保存しました。"
                  "正しいかどうかは初回送信時に確認されます。")
        return redirect(url_for("index"))

    @app.route("/token/delete", methods=["POST"])
    def delete_token():
        user = current_user() or abort(401)
        check_csrf()
        store.delete_token(user["id"])
        flash("SEKAI rec 連携トークンを削除しました。")
        return redirect(url_for("index"))

    @app.route("/entries/<path:key>/image")
    def entry_image(key):
        user = current_user() or abort(401)
        entry = find_user_entry(user["id"], key)
        if not entry or not entry.get("image_name"):
            abort(404)
        image_name = entry["image_name"]
        if image_name != Path(image_name).name:
            abort(404)
        path = cfg["images_dir"] / image_name
        if not path.is_file():
            abort(404)
        return send_file(path)

    @app.route("/entries/<path:key>/name-image/<int:player_index>")
    def entry_name_image(key, player_index):
        """マルチの名前切り抜き画像。本人のエントリの分だけ返す。"""
        user = current_user() or abort(401)
        entry = find_user_entry(user["id"], key)
        if not entry or not (0 <= player_index < len(entry["players"])):
            abort(404)
        encoded = entry["players"][player_index].get("name_image_base64")
        if not encoded:
            abort(404)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            abort(404)
        response = app.response_class(data, mimetype="image/png")
        response.headers["Cache-Control"] = "private, max-age=3600"
        return response

    def locked(entry):
        state = entry.get("state") or {}
        return state.get("status") == "sent" and state.get("sent_saved")

    @app.route("/entries/<path:key>/confirm-correct", methods=["POST"])
    def confirm_correct(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        if locked(entry):
            flash("送信済み（記録更新）のため変更できません。", "error")
            return redirect(url_for("index"))
        if not _values_complete(entry):
            flash("認識結果に不足があるため、そのままでは確定できません。"
                  "「認識できていません」から修正してください。", "error")
            return redirect(url_for("index"))
        sync_status = write_label(
            entry, entry["song_title"], entry["players"],
            entry.get("label_source") if entry.get("has_label")
            else "ocr-confirmed", user=user,
            chart_type=entry.get("chart_type"))
        flash_sync_result(sync_status, "確定しました。")
        store.upsert_entry_state(key, user["id"], status="confirmed",
                                 last_error=None)
        return redirect(url_for("confirm_page", key=key))

    @app.route("/entries/<path:key>/correct", methods=["POST"])
    def correct(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        if locked(entry):
            flash("送信済み（記録更新）のため修正できません。", "error")
            return redirect(url_for("index"))
        parsed, error = _parse_correction_form(request.form, entry)
        if error:
            flash(error, "error")
            return redirect(url_for("index"))
        sync_status = write_label(entry, parsed["song_title"],
                                  parsed["players"], "manual", user=user,
                                  chart_type=parsed.get("chart_type"))
        flash_sync_result(sync_status, "修正を保存しました。")
        store.upsert_entry_state(
            key, user["id"], status="confirmed",
            corrected_json=json.dumps(parsed, ensure_ascii=False),
            last_error=None)
        return redirect(url_for("confirm_page", key=key))

    @app.route("/entries/<path:key>/not-result", methods=["POST"])
    def not_result(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        if locked(entry):
            flash("送信済み（記録更新）のため変更できません。", "error")
            return redirect(url_for("index"))
        discard_image(entry, user=user)
        store.upsert_entry_state(key, user["id"], status="not_result")
        flash("リザルトではないものとして一覧から外しました。")
        return redirect(url_for("index"))

    @app.route("/entries/<path:key>/confirm")
    def confirm_page(key):
        user = current_user() or abort(401)
        entry = find_user_entry(user["id"], key) or abort(404)
        return render_template_string(
            CONFIRM_HTML, user=user, flashes=pop_flashes(), csrf=csrf_token(),
            entry=entry, has_token=store.has_token(user["id"]),
            count_keys=COUNT_KEYS)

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

    @app.route("/entries/<path:key>/send", methods=["POST"])
    def send(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        try:
            player_index = int(request.form.get("player_index", "0"))
        except ValueError:
            player_index = 0
        result = perform_send(user["id"], entry, player_index)
        flash(result["message"],
              "error" if not result["ok"] or result["problems"] else "info")
        if result.get("redirect_confirm"):
            return redirect(url_for("confirm_page", key=key))
        return redirect(url_for("index"))

    # ---- 内部API（bot / bot-mini の送信ボタン用） ----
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


_BASE_CSS = """
  :root {
    color-scheme: light;
    --bg: #f2f3f7;
    --surface: #ffffff;
    --surface-2: #eef0f5;
    --text: #1c1e26;
    --muted: #5b6070;
    --border: #d8dbe4;
    --accent: #5865f2;
    --accent-hover: #4752c4;
    --accent-text: #ffffff;
    --danger: #c62828;
    --danger-border: #e3a3a3;
    --danger-bg: #fdf0f0;
    --ok-bg: #e6f4ea;
    --ok-text: #1e6b34;
    --ok-border: #a8d5b5;
    --err-bg: #fdecec;
    --err-text: #a31d1d;
    --err-border: #f0b4b4;
    --warn-bg: #fff4e0;
    --warn-text: #8a5a00;
    --warn-border: #ecc987;
    --chip-bg: #eceef4;
    --chip-text: #3c4152;
    --shadow: 0 1px 3px rgba(20, 22, 40, .08);
    --j-perfect: #0e9bb5;
    --j-great: #d63384;
    --j-good: #1e7fd9;
    --j-bad: #1d9e57;
    --j-miss: #7a7f8f;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --bg: #16171d;
      --surface: #21232d;
      --surface-2: #2a2d3a;
      --text: #eceef4;
      --muted: #a6abbd;
      --border: #383c4d;
      --accent: #6b78ff;
      --accent-hover: #7d89ff;
      --accent-text: #ffffff;
      --danger: #ff8a8a;
      --danger-border: #7a3b3b;
      --danger-bg: #37232a;
      --ok-bg: #1d3325;
      --ok-text: #8fd6a4;
      --ok-border: #2f5c3d;
      --err-bg: #3a2226;
      --err-text: #ffa3a3;
      --err-border: #6e353c;
      --warn-bg: #3a2f1a;
      --warn-text: #f2c979;
      --warn-border: #6b5526;
      --chip-bg: #2c2f3e;
      --chip-text: #c9cede;
      --shadow: 0 1px 3px rgba(0, 0, 0, .45);
      --j-perfect: #4fd8ee;
      --j-great: #ff7ab8;
      --j-good: #6db9f5;
      --j-bad: #5fd68f;
      --j-miss: #a6abbd;
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #16171d;
    --surface: #21232d;
    --surface-2: #2a2d3a;
    --text: #eceef4;
    --muted: #a6abbd;
    --border: #383c4d;
    --accent: #6b78ff;
    --accent-hover: #7d89ff;
    --accent-text: #ffffff;
    --danger: #ff8a8a;
    --danger-border: #7a3b3b;
    --danger-bg: #37232a;
    --ok-bg: #1d3325;
    --ok-text: #8fd6a4;
    --ok-border: #2f5c3d;
    --err-bg: #3a2226;
    --err-text: #ffa3a3;
    --err-border: #6e353c;
    --warn-bg: #3a2f1a;
    --warn-text: #f2c979;
    --warn-border: #6b5526;
    --chip-bg: #2c2f3e;
    --chip-text: #c9cede;
    --shadow: 0 1px 3px rgba(0, 0, 0, .45);
    --j-perfect: #4fd8ee;
    --j-great: #ff7ab8;
    --j-good: #6db9f5;
    --j-bad: #5fd68f;
    --j-miss: #a6abbd;
  }
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans",
                 "Noto Sans JP", sans-serif;
    margin: 0; background: var(--bg); color: var(--text);
    line-height: 1.55; font-size: 15px;
  }
  a { color: var(--accent); }
  header {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    padding: 10px 16px; background: var(--surface);
    border-bottom: 1px solid var(--border);
    position: sticky; top: 0; z-index: 10;
  }
  header h1 { font-size: 17px; margin: 0; }
  header .spacer { margin-left: auto; display: flex; gap: 8px; align-items: center; }
  main { max-width: 920px; margin: 0 auto; padding: 16px 14px 40px; }
  h2.section { font-size: 16px; margin: 22px 0 10px; }
  .card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 14px; padding: 16px; margin-bottom: 14px;
    box-shadow: var(--shadow);
  }
  .card h2 { font-size: 15px; margin: 0 0 8px; }
  .card p { margin: 6px 0; }
  .login-card { max-width: 480px; margin: 48px auto 0; text-align: center;
                padding: 28px 22px; }
  .login-card .lead { color: var(--muted); margin-bottom: 18px; }
  .flash { padding: 10px 14px; border-radius: 10px; margin-bottom: 12px;
           background: var(--ok-bg); color: var(--ok-text);
           border: 1px solid var(--ok-border); }
  .flash.error { background: var(--err-bg); color: var(--err-text);
                 border-color: var(--err-border); }
  button {
    min-height: 42px; padding: 8px 16px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--surface-2);
    color: var(--text); cursor: pointer; font-size: 14px; font-weight: 600;
  }
  button:hover { filter: brightness(1.04); }
  button.primary { background: var(--accent); color: var(--accent-text);
                   border-color: var(--accent); }
  button.primary:hover { background: var(--accent-hover); }
  button.danger { color: var(--danger); border-color: var(--danger-border);
                  background: var(--danger-bg); }
  button:disabled { opacity: .5; cursor: not-allowed; }
  button:focus-visible, a:focus-visible, input:focus-visible,
  select:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  #theme-toggle { min-height: 36px; padding: 5px 12px; font-size: 13px; }
  input, select {
    min-height: 40px; padding: 7px 10px; border: 1px solid var(--border);
    border-radius: 8px; font-size: 15px; background: var(--surface);
    color: var(--text); max-width: 100%;
  }
  input[type="radio"] { min-height: auto; accent-color: var(--accent); }
  .token-row { display: flex; gap: 8px; flex-wrap: wrap; }
  .token-row input { flex: 1 1 260px; }
  .entry-head { display: grid; grid-template-columns: 240px minmax(0, 1fr); gap: 16px; }
  .entry-head > div { min-width: 0; }
  .entry-head img {
    width: 240px; max-width: 100%; aspect-ratio: 16 / 9; object-fit: cover;
    border-radius: 10px; border: 1px solid var(--border); display: block;
  }
  .entry-title { font-size: 17px; font-weight: 700; display: flex;
                 gap: 8px; align-items: center; flex-wrap: wrap; }
  .meta { font-size: 13px; color: var(--muted); }
  .meta-row { margin-top: 4px; display: flex; gap: 6px; flex-wrap: wrap;
              align-items: center; }
  .chip {
    display: inline-block; padding: 2px 10px; border-radius: 999px;
    background: var(--chip-bg); color: var(--chip-text);
    font-size: 12px; font-weight: 600; border: 1px solid transparent;
  }
  .chip.sent { background: var(--ok-bg); color: var(--ok-text);
               border-color: var(--ok-border); }
  .chip.confirmed { background: var(--warn-bg); color: var(--warn-text);
                    border-color: var(--warn-border); }
  .chip.error { background: var(--err-bg); color: var(--err-text);
                border-color: var(--err-border); }
  .chip.expiry { background: var(--warn-bg); color: var(--warn-text);
                 border-color: var(--warn-border); }
  .diff {
    display: inline-block; padding: 2px 10px; border-radius: 6px;
    font-size: 12px; font-weight: 800; letter-spacing: .04em; color: #fff;
  }
  .diff-easy { background: #2e9e5b; }
  .diff-normal { background: #1e7fd9; }
  .diff-hard { background: #e08a00; }
  .diff-expert { background: #d63a3a; }
  .diff-master { background: #8e44c9; }
  .diff-append { background: linear-gradient(90deg, #b06ee8, #ef7ac0); }
  .diff-unknown { background: var(--chip-bg); color: var(--chip-text); }
  .counts-wrap { overflow-x: auto; margin-top: 10px; max-width: 100%; }
  table.counts { border-collapse: collapse; font-size: 13px;
                 font-variant-numeric: tabular-nums; }
  table.counts td, table.counts th {
    border: 1px solid var(--border); padding: 4px 10px; text-align: right;
    white-space: nowrap;
  }
  table.counts th { background: var(--surface-2); text-align: left;
                    font-weight: 700; }
  table.counts th.j-perfect { color: var(--j-perfect); }
  table.counts th.j-great { color: var(--j-great); }
  table.counts th.j-good { color: var(--j-good); }
  table.counts th.j-bad { color: var(--j-bad); }
  table.counts th.j-miss { color: var(--j-miss); }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px;
             align-items: center; }
  .correction { display: none; margin-top: 14px;
                border-top: 1px dashed var(--border); padding-top: 14px; }
  .correction.open { display: block; }
  .field { display: flex; gap: 8px; align-items: center; margin-bottom: 10px;
           flex-wrap: wrap; }
  .field > label { width: 64px; font-size: 13px; color: var(--muted);
                   font-weight: 600; }
  .field .song-input { flex: 1 1 220px; }
  .count-grid { display: flex; gap: 10px; flex-wrap: wrap; }
  .count-field { display: flex; flex-direction: column; gap: 2px; }
  .count-field span { font-size: 11px; font-weight: 800; letter-spacing: .03em; }
  .count-field .j-perfect { color: var(--j-perfect); }
  .count-field .j-great { color: var(--j-great); }
  .count-field .j-good { color: var(--j-good); }
  .count-field .j-bad { color: var(--j-bad); }
  .count-field .j-miss { color: var(--j-miss); }
  .count-input { width: 84px; }
  .player-option {
    display: flex; gap: 10px; align-items: center; cursor: pointer;
    border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 8px; background: var(--surface);
  }
  .player-option:has(input:checked) {
    border-color: var(--accent);
    box-shadow: 0 0 0 1px var(--accent) inset;
    background: var(--surface-2);
  }
  .name-crop {
    display: block; height: 34px; max-width: 240px; object-fit: contain;
    object-position: left center; border-radius: 6px; margin-top: 4px;
    background: #565d7d;
  }
  table.counts .name-crop { height: 26px; max-width: 170px; }

  .api-key-new { margin-top: 10px; }
  .api-key-new .token-row input {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 13px;
  }
  .api-key-list { list-style: none; margin: 10px 0 0; padding: 0; }
  .api-key-item {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 8px; background: var(--surface);
  }
  .api-key-item .grow { flex: 1 1 220px; min-width: 0; }
  .api-key-prefix {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-weight: 700;
  }
  .api-key-item form { margin-left: auto; }
  .warn-note {
    background: var(--warn-bg); color: var(--warn-text);
    border: 1px solid var(--warn-border); border-radius: 10px;
    padding: 10px 14px; margin: 8px 0;
  }
  @media (max-width: 640px) {
    main { padding: 12px 10px 32px; }
    .card { padding: 13px; border-radius: 12px; }
    .entry-head { grid-template-columns: minmax(0, 1fr); gap: 10px; }
    table.counts { font-size: 12px; width: 100%; }
    table.counts td, table.counts th { padding: 4px 5px; }
    .entry-head img { width: 100%; }
    .actions button { flex: 1 1 auto; }
    .field > label { width: 100%; }
    .count-input { width: 72px; }
    header h1 { font-size: 15px; }
    .login-card { margin-top: 24px; }
  }
"""

_THEME_JS = """
<script>
(function () {
  var saved = null;
  try { saved = localStorage.getItem('nenelobo-theme'); } catch (e) {}
  if (saved === 'light' || saved === 'dark') {
    document.documentElement.dataset.theme = saved;
  }
})();
function currentThemeMode() {
  try { return localStorage.getItem('nenelobo-theme') || 'auto'; }
  catch (e) { return 'auto'; }
}
function renderThemeToggle() {
  var btn = document.getElementById('theme-toggle');
  if (!btn) return;
  var labels = { auto: 'テーマ: 自動', light: 'テーマ: ライト', dark: 'テーマ: ダーク' };
  btn.textContent = labels[currentThemeMode()] || labels.auto;
}
function cycleTheme() {
  var order = ['auto', 'light', 'dark'];
  var next = order[(order.indexOf(currentThemeMode()) + 1) % order.length];
  try {
    if (next === 'auto') localStorage.removeItem('nenelobo-theme');
    else localStorage.setItem('nenelobo-theme', next);
  } catch (e) {}
  if (next === 'auto') delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = next;
  renderThemeToggle();
}
document.addEventListener('DOMContentLoaded', renderThemeToggle);
</script>
"""

_THEME_TOGGLE = '<button type="button" id="theme-toggle" onclick="cycleTheme()">テーマ: 自動</button>'

LOGIN_HTML = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
""" + _THEME_JS + """<title>NENELoBo ダッシュボード</title><style>""" + _BASE_CSS + """</style></head>
<body><header><h1>NENELoBo ダッシュボード</h1><span class="spacer">""" + _THEME_TOGGLE + """</span></header>
<main>
{% for f in flashes %}<div class="flash {{ f.kind }}">{{ f.message }}</div>{% endfor %}
<div class="card login-card">
  <p class="lead">自分が投稿したリザルトを確認・修正して、SEKAI rec へ送信するためのページです。</p>
  {% if oauth_ready %}
  <p><a href="{{ url_for('login') }}"><button class="primary">Discordでログイン</button></a></p>
  {% else %}
  <p>Discordログインの設定が未完了です。管理者に連絡してください。</p>
  {% endif %}
  {% if dev_login %}<p class="meta">開発用ログインが有効です（本番では無効にしてください）。</p>{% endif %}
</div>
</main></body></html>"""

INDEX_HTML = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
""" + _THEME_JS + """<title>NENELoBo ダッシュボード</title><style>""" + _BASE_CSS + """</style></head>
<body>
<header>
  <h1>NENELoBo ダッシュボード</h1>
  <span class="meta">{{ user.username }} さん</span>
  <a href="/labeling/">教師データ入力</a>
  <span class="spacer">""" + _THEME_TOGGLE + """
  <form method="post" action="{{ url_for('logout') }}">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <button type="submit">ログアウト</button>
  </form></span>
</header>
<main>
{% for f in flashes %}<div class="flash {{ f.kind }}">{{ f.message }}</div>{% endfor %}

<div class="card">
  <h2>SEKAI rec 連携トークン</h2>
  {% if not token_cipher_ready %}
  <p>サーバー側の暗号化鍵が未設定のため、トークン登録は現在無効です。管理者に連絡してください。</p>
  {% elif has_token %}
  <p>登録済みです（トークンは再表示されません）。正しいかどうかは初回送信時に確認されます。</p>
  <form method="post" action="{{ url_for('delete_token') }}"
        onsubmit="return confirm('連携トークンを削除しますか？')">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <button type="submit" class="danger">トークンを削除</button>
  </form>
  {% else %}
  <p>SEKAI rec の連携トークンを登録してください。暗号化して保存し、再表示はしません。</p>
  <form method="post" action="{{ url_for('save_token') }}" class="token-row">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <input type="password" name="token" autocomplete="off" required
           placeholder="連携トークン">
    <button type="submit" class="primary">保存</button>
  </form>
  {% endif %}
</div>


<div class="card">
  <h2>公開APIキー（nenelobo-calc）</h2>
  <p>リザルト認識APIを自分のBotやスクリプトから使うためのキーです。
  発行したキーを <code>X-API-Key</code> ヘッダーに付けて
  <code>https://nenelobo-calc.wamom.f5.si/ocr</code> へ送ってください。
  レート制限は同時1件・15秒に1回・1日200回までです。</p>
  {% if not operator_key_set %}
  <p class="warn-note">注意: サーバー側の運用者キー（OCR_API_KEY）が未設定です。
  このままキーを発行するとAPI認証が必須になり、内部Botが止まる可能性があります。
  管理者が設定を終えるまで発行は控えてください。</p>
  {% endif %}
  {% if new_api_key %}
  <div class="api-key-new">
    <p><strong>発行したキー（この画面でのみ表示されます）</strong></p>
    <div class="token-row">
      <input type="text" id="new-api-key" readonly value="{{ new_api_key }}"
             onclick="this.select()">
      <button type="button" class="primary" onclick="copyApiKey(this)">コピー</button>
    </div>
    <p class="meta">単体bot-miniで使う場合は .env に
    <code>OCR_API_KEY=&lt;このキー&gt;</code> と入れてください。</p>
  </div>
  {% endif %}
  {% if api_keys %}
  <ul class="api-key-list">
    {% for key in api_keys %}
    <li class="api-key-item">
      <span class="grow">
        <span class="api-key-prefix">{{ key.prefix }}…</span>
        {% if key.label %}<span>{{ key.label }}</span>{% endif %}<br>
        <span class="meta">作成 {{ key.created_at_text }} /
        最終利用 {{ key.last_used_at_text }} / 利用 {{ key.use_count }}回</span>
      </span>
      <form method="post" action="{{ url_for('delete_api_key', key_id=key.id) }}"
            onsubmit="return confirm('このAPIキーを失効させますか？即時に使えなくなります。')">
        <input type="hidden" name="csrf_token" value="{{ csrf }}">
        <button type="submit" class="danger">失効</button>
      </form>
    </li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="meta">まだキーはありません。</p>
  {% endif %}
  {% if api_keys|length < api_key_max %}
  <form method="post" action="{{ url_for('issue_api_key') }}" class="token-row">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <input type="text" name="label" maxlength="40" autocomplete="off"
           placeholder="名前ラベル（任意、例: 自宅bot-mini）">
    <button type="submit" class="primary">APIキーを発行</button>
  </form>
  <p class="meta">キーは{{ api_key_max }}つまで発行できます。平文は発行時に一度だけ表示されます。</p>
  {% else %}
  <p class="meta">キーは{{ api_key_max }}つまでです。新しいキーが要る場合は古いものを失効させてください。</p>
  {% endif %}
</div>

<h2 class="section">あなたのリザルト（投稿から30日以内）</h2>
{% if not entries %}
<div class="card"><p>表示できるリザルトがありません。Discordにリザルト画像を投稿するとここに並びます。</p></div>
{% endif %}
{% for entry in entries %}
{% set state = entry.state or {} %}
{% set locked = entry.status == 'sent' and state.get('sent_saved') %}
<div class="card">
  <div class="entry-head">
    {% if entry.image_name %}
    <img src="{{ url_for('entry_image', key=entry.key) }}" alt="リザルト画像">
    {% endif %}
    <div>
      <div class="entry-title">
        <span>{{ entry.song_title or '曲名不明' }}</span>
      </div>
      <div class="meta meta-row">
        <span>{{ entry.posted_at_text }}</span>
        <span>{% if entry.kind == 'multi' %}マルチ{% elif entry.kind == 'medley' %}メドレー（曲別）{% else %}ソロ{% endif %}</span>
        {% if entry.days_left <= 3 %}<span class="chip expiry">あと{{ entry.days_left }}日で一覧から削除</span>{% else %}<span>あと{{ entry.days_left }}日で一覧から削除</span>{% endif %}
        {% if entry.discord_url %}<a href="{{ entry.discord_url }}" target="_blank" rel="noopener">Discordの投稿</a>{% endif %}
      </div>
      <div class="meta-row">
        {% if entry.status == 'sent' and state.get('sent_saved') %}
          <span class="chip sent">送信済み・記録更新</span>
        {% elif entry.status == 'sent' %}
          <span class="chip sent">送信済み・更新なし</span>
        {% elif entry.status == 'confirmed' %}
          <span class="chip confirmed">確定済み・未送信</span>
        {% elif entry.status == 'send_error' %}
          <span class="chip error">送信エラー: {{ state.get('last_error') }}</span>
        {% elif entry.status == 'not_result' %}
          <span class="chip">リザルトではない</span>
        {% else %}
          <span class="chip">未確認</span>
        {% endif %}
        {% if entry.has_label %}<span class="chip">ラベル確定済み</span>{% endif %}
        {% if entry.custom_chart_confirmed %}<span class="chip">創作譜面（自動検知・ランキング対象外）</span>{% elif entry.chart_type == 'custom' %}<span class="chip">創作譜面</span>{% elif entry.chart_type == 'official' %}<span class="chip">公式譜面</span>{% endif %}
      </div>
      <div class="counts-wrap"><table class="counts">
        <tr><th></th><th>難易度</th>{% for k in count_keys %}<th class="j-{{ k }}">{{ k.upper() }}</th>{% endfor %}</tr>
        {% for player in entry.players %}
        <tr>
          <th>{{ loop.index }}人目{% if player.name %} {{ player.name }}{% endif %}{% if player.disconnected %}（切断）{% endif %}
            {% if player.name_image_base64 %}<img class="name-crop" alt="{{ loop.index }}人目の名前" src="{{ url_for('entry_name_image', key=entry.key, player_index=loop.index0) }}">{% endif %}</th>
          <td>{% if player.difficulty %}<span class="diff diff-{{ player.difficulty|lower }}">{{ player.difficulty }}{% if player.level %} Lv.{{ player.level }}{% endif %}</span>{% else %}<span class="diff diff-unknown">難易度不明</span>{% endif %}</td>
          {% for k in count_keys %}<td>{{ player[k] if player[k] is not none else '?' }}</td>{% endfor %}
        </tr>
        {% endfor %}
      </table></div>
    </div>
  </div>

  {% if entry.status != 'not_result' %}
  <div class="actions">
    {% if locked %}
    <span class="meta">送信済み（記録更新）のため変更できません。</span>
    {% else %}
    <form method="post" action="{{ url_for('confirm_correct', key=entry.key) }}">
      <input type="hidden" name="csrf_token" value="{{ csrf }}">
      <button type="submit" class="primary">正しく認識できています</button>
    </form>
    <button type="button" onclick="toggleCorrection(this)">認識できていません</button>
    {% if entry.status in ('confirmed', 'send_error', 'sent') %}
    <a href="{{ url_for('confirm_page', key=entry.key) }}"><button type="button">送信確認へ</button></a>
    {% endif %}
    {% endif %}
  </div>

  {% if not locked %}
  <div class="correction">
    <form method="post" action="{{ url_for('correct', key=entry.key) }}">
      <input type="hidden" name="csrf_token" value="{{ csrf }}">
      <div class="field"><label>曲名</label>
        <input type="text" name="song_title" list="song-titles" required
               class="song-input" value="{{ entry.song_title or '' }}">
      </div>
      <div class="field"><label>譜面種別</label>
        <select name="chart_type" aria-label="譜面種別">
          <option value="unknown" {% if entry.chart_type not in ('official', 'custom') %}selected{% endif %}>不明</option>
          <option value="official" {% if entry.chart_type == 'official' %}selected{% endif %}>公式譜面</option>
          <option value="custom" {% if entry.chart_type == 'custom' %}selected{% endif %}>創作譜面</option>
        </select>
        {% if entry.custom_chart_confirmed %}<span class="meta">自動検知で創作譜面確定のため、公式に変えてもランキング対象外のままです</span>{% endif %}
      </div>
      {% for player in entry.players %}
      {% set pi = loop.index0 %}
      <div class="field">
        <label>{{ player.name or ('Player_' ~ loop.index) }}</label>
        <input type="hidden" name="p{{ pi }}_name" value="{{ player.name or '' }}">
        <select name="p{{ pi }}_difficulty" aria-label="{{ loop.index }}人目の難易度">
          <option value="" {% if not player.difficulty %}selected{% endif %}>難易度不明</option>
          {% for d in difficulties %}
          <option value="{{ d }}" {% if player.difficulty == d %}selected{% endif %}>{{ d }}</option>
          {% endfor %}
        </select>
        <span class="count-grid">
        {% for k in count_keys %}
        <span class="count-field"><span class="j-{{ k }}">{{ k.upper() }}</span>
        <input type="number" name="p{{ pi }}_{{ k }}" min="0" required class="count-input"
               value="{{ player[k] if player[k] is not none else '' }}"></span>
        {% endfor %}
        </span>
      </div>
      {% endfor %}
      <div class="actions">
        <button type="submit" class="primary">修正</button>
      </div>
    </form>
    <form method="post" action="{{ url_for('not_result', key=entry.key) }}"
          onsubmit="return confirm('リザルトではないものとして一覧から外しますか？')"
          class="actions">
      <input type="hidden" name="csrf_token" value="{{ csrf }}">
      <button type="submit" class="danger">これはリザルトではありません</button>
    </form>
  </div>
  {% endif %}
  {% endif %}
</div>
{% endfor %}
<datalist id="song-titles">
  {% for title in titles %}<option value="{{ title }}">{% endfor %}
</datalist>
</main>
<script>
function copyApiKey(button) {
  const input = document.getElementById('new-api-key');
  if (!input) return;
  input.select();
  const done = () => { button.textContent = 'コピーしました'; };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(input.value).then(done, () => {
      document.execCommand('copy'); done();
    });
  } else {
    document.execCommand('copy'); done();
  }
}
function toggleCorrection(button) {
  const card = button.closest('.card');
  const panel = card.querySelector('.correction');
  if (panel) panel.classList.toggle('open');
}
</script>
</body></html>"""

CONFIRM_HTML = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
""" + _THEME_JS + """<title>送信確認 - NENELoBo ダッシュボード</title><style>""" + _BASE_CSS + """</style></head>
<body>
<header><h1>NENELoBo ダッシュボード</h1>
<span class="meta">{{ user.username }} さん</span>
<span class="spacer">""" + _THEME_TOGGLE + """</span></header>
<main>
{% for f in flashes %}<div class="flash {{ f.kind }}">{{ f.message }}</div>{% endfor %}
<div class="card">
  <div class="entry-title"><span>{{ entry.song_title or '曲名不明' }}</span></div>
  <div class="counts-wrap"><table class="counts">
    <tr><th></th><th>難易度</th>{% for k in count_keys %}<th class="j-{{ k }}">{{ k.upper() }}</th>{% endfor %}</tr>
    {% for player in entry.players %}
    <tr><th>{{ loop.index }}人目{% if player.name %} {{ player.name }}{% endif %}{% if player.disconnected %}（切断）{% endif %}
      {% if player.name_image_base64 %}<img class="name-crop" alt="{{ loop.index }}人目の名前" src="{{ url_for('entry_name_image', key=entry.key, player_index=loop.index0) }}">{% endif %}</th>
      <td>{% if player.difficulty %}<span class="diff diff-{{ player.difficulty|lower }}">{{ player.difficulty }}{% if player.level %} Lv.{{ player.level }}{% endif %}</span>{% else %}<span class="diff diff-unknown">難易度不明</span>{% endif %}</td>
      {% for k in count_keys %}<td>{{ player[k] if player[k] is not none else '?' }}</td>{% endfor %}
    </tr>
    {% endfor %}
  </table></div>
  {% if not has_token %}
  <p>SEKAI rec 連携トークンが未登録です。先に一覧画面で登録してください。</p>
  {% endif %}
  <form method="post" action="{{ url_for('send', key=entry.key) }}">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    {% if entry.kind == 'multi' %}
    <p><strong>あなたはどれですか？</strong></p>
    {% for player in entry.players %}
    <label class="player-option">
      <input type="radio" name="player_index" value="{{ loop.index0 }}" required
             {% if (entry.state or {}).get('selected_player') == loop.index0 %}checked{% endif %}>
      <span><strong>{{ loop.index }}人目{% if player.name %} {{ player.name }}{% endif %}{% if player.disconnected %}（切断）{% endif %}</strong>
      {% if player.difficulty %}<span class="diff diff-{{ player.difficulty|lower }}">{{ player.difficulty }}{% if player.level %} Lv.{{ player.level }}{% endif %}</span>{% else %}<span class="diff diff-unknown">難易度不明（送信不可）</span>{% endif %}
      {% if player.name_image_base64 %}<img class="name-crop" alt="{{ loop.index }}人目の名前" src="{{ url_for('entry_name_image', key=entry.key, player_index=loop.index0) }}">{% endif %}<br>
      <span class="meta">{% for k in count_keys %}{{ k.upper() }} {{ player[k] }}{% if not loop.last %} / {% endif %}{% endfor %}</span></span>
    </label>
    {% endfor %}
    {% else %}
    <input type="hidden" name="player_index" value="0">
    {% if not entry.players[0].difficulty %}
    <p>難易度が不明のため送信できません。一覧に戻って「認識できていません」から難易度を修正してください。</p>
    {% endif %}
    {% endif %}
    <p><strong>SEKAI recに送信しますか？</strong></p>
    <p class="meta">送信後の取り消し・修正はできません。自己ベスト更新でない場合は保存されません（正常です）。</p>
    <div class="actions">
      <button type="submit" class="primary" {% if not has_token %}disabled{% endif %}>送信する</button>
      <a href="{{ url_for('index') }}"><button type="button">戻る</button></a>
    </div>
  </form>
</div>
</main></body></html>"""


try:
    app = create_app()
except Exception:  # テスト等でデータディレクトリが書けない環境向け
    app = None

if __name__ == "__main__":
    port = int(os.environ.get("DASHBOARD_PORT", "53751"))
    (app or create_app()).run(host="0.0.0.0", port=port)
