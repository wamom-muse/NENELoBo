"""認証まわり（Discord OAuth・セッション・CSRF・APIキー平文の一度きり表示）。

app.py から挙動不変で切り出したもの。ルートのエンドポイント名は
関数名のまま（url_for("login") 等）変えない。
"""
import os
import secrets
import threading
import time
from types import SimpleNamespace

from flask import abort, redirect, render_template_string, request, session, url_for

import discord_api
from templates import LOGIN_HTML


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



def register_auth(app, cfg):
    """認証ルートを登録し、他モジュールが使うヘルパーを返す。"""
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

    return SimpleNamespace(
        current_user=current_user, csrf_token=csrf_token,
        check_csrf=check_csrf, flash=flash, pop_flashes=pop_flashes)
