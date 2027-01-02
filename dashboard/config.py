"""ダッシュボードの設定読み込み。

環境変数から cfg dict を組み立てる。キー名・既定値は
app.py 時代のまま変えない（テストや他サービスが参照する）。
"""
import hashlib
import hmac
import os
from pathlib import Path

import discord_api
import sekai_rec


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")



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



def build_config(config=None):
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
        # 直撮りアンカー検出あそび場（/playground/ 中継）の転送先。
        # 認証なし公開だが、転送先は botnet 内の別コンテナのみ。
        "playground_app_url": os.environ.get(
            "ANCHOR_PLAYGROUND_URL", "http://anchor-playground:53753"),
        # 中継で受け付ける本文上限（playground 側の画像上限12MB＋余裕）
        "playground_max_body_bytes": int(
            os.environ.get("PLAYGROUND_MAX_BODY_BYTES", str(13 * 1024 * 1024))),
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
    return cfg
