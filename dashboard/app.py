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
import logging
import os
import secrets
import sys
from datetime import timedelta

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

import api_keys as api_keys_mod
import entries as entries_mod
from auth import OneTimeRevealStore, register_auth
from config import build_config, derive_internal_secret
from entry_service import create_entry_service
from internal_api import register_internal_api
from ledger_service import create_ledger_service
from store import Store, TokenCipher
from views import register_views

# 既存の import 経路（テスト等）向けに再公開する
__all__ = ["create_app", "OneTimeRevealStore", "derive_internal_secret"]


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

    cfg = build_config(config)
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

    auth = register_auth(app, cfg)
    entry_service = create_entry_service(
        app, cfg, store, song_data, auth.flash)
    ledger_service = create_ledger_service(
        app, cfg, store, song_data, entry_service)
    register_views(app, cfg, store, song_data, auth, entry_service,
                   api_key_store, reveal_store)
    register_internal_api(app, cfg, store, song_data, entry_service,
                          ledger_service)
    return app


try:
    app = create_app()
except Exception:  # テスト等でデータディレクトリが書けない環境向け
    app = None

if __name__ == "__main__":
    port = int(os.environ.get("DASHBOARD_PORT", "53751"))
    (app or create_app()).run(host="0.0.0.0", port=port)
