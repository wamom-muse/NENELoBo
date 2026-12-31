"""署名付きヘッダー認証（dashboard と共通の導出・署名）。"""
import hashlib
import hmac
import os
import time
import urllib.parse

from flask import g, jsonify, request

from state import INTERNAL_SECRET_LABEL

def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def require_auth():
    """LABELING_REQUIRE_AUTH=1 のとき署名付きヘッダー必須にする。

    本番 compose では常に 1。ローカル開発・既存テストでは未設定で
    従来通り認証なし（オーナー扱い）になる。
    """
    return _env_bool("LABELING_REQUIRE_AUTH")


def internal_secret():
    """dashboard と共有する内部シークレット（dashboard 側と同導出）。"""
    explicit = (os.environ.get("DASHBOARD_INTERNAL_SECRET") or "").strip()
    if explicit:
        return explicit
    session_secret = (os.environ.get("DASHBOARD_SESSION_SECRET") or "").strip()
    if not session_secret:
        return None
    return hmac.new(
        session_secret.encode("utf-8"), INTERNAL_SECRET_LABEL,
        hashlib.sha256).hexdigest()


def signing_payload(method, path, timestamp, user_id, username, role):
    return "\n".join([
        str(timestamp), method.upper(), path,
        str(user_id or ""), urllib.parse.quote(username or "", safe=""),
        role or "",
    ])


def sign_headers(secret, method, path, user_id, username, role,
                 timestamp=None):
    """dashboard 側と共通の署名ヘッダーを作る（テストでも使う）。"""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_payload(method, path, ts, user_id, username, role)
        .encode("utf-8"),
        hashlib.sha256).hexdigest()
    return {
        "X-Labeling-User-Id": str(user_id or ""),
        "X-Labeling-Username": urllib.parse.quote(username or "", safe=""),
        "X-Labeling-Role": role or "",
        "X-Labeling-Timestamp": str(ts),
        "X-Labeling-Signature": signature,
    }


def _actor_from_request():
    """署名付きヘッダーを検証して actor を返す。不正なら None。"""
    secret = internal_secret()
    if not secret:
        return None
    user_id = request.headers.get("X-Labeling-User-Id", "")
    username_quoted = request.headers.get("X-Labeling-Username", "")
    role = request.headers.get("X-Labeling-Role", "")
    timestamp = request.headers.get("X-Labeling-Timestamp", "")
    signature = request.headers.get("X-Labeling-Signature", "")
    if role not in ("owner", "member", "internal") or not signature:
        return None
    try:
        ts = int(timestamp)
    except ValueError:
        return None
    if abs(time.time() - ts) > 300:
        return None
    path = request.path
    if request.query_string:
        path += "?" + request.query_string.decode("utf-8", "replace")
    expected = hmac.new(
        secret.encode("utf-8"),
        signing_payload(request.method, path, ts, user_id,
                        urllib.parse.unquote(username_quoted), role)
        .encode("utf-8"),
        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    return {
        "id": user_id or None,
        "username": urllib.parse.unquote(username_quoted),
        "role": role,
    }


# 権限マトリクス。member はキュー作業のみ、internal は dashboard の
# サーバー側呼び出し（ラベル保存・対象外移動・カード同期）だけ。
OWNER_ONLY_ENDPOINTS = {
    "api_images", "delete_label", "api_export", "api_discarded",
    "serve_discarded_image", "api_discard", "api_restore",
    "api_evaluate", "api_evaluate_replay",
}
INTERNAL_ENDPOINTS = {"save_label", "api_discard", "sync_card_state"}


def _check_auth():
    if not require_auth():
        g.actor = {"id": None, "username": "", "role": "owner"}
        return None
    actor = _actor_from_request()
    if actor is None:
        return jsonify({"error": "認証が必要です"}), 401
    g.actor = actor
    endpoint = request.endpoint or ""
    if actor["role"] == "owner":
        return None
    if actor["role"] == "internal":
        if endpoint in INTERNAL_ENDPOINTS:
            return None
        return jsonify({"error": "権限がありません"}), 403
    # member
    if endpoint in OWNER_ONLY_ENDPOINTS or endpoint == "sync_card_state":
        return jsonify({"error": "権限がありません"}), 403
    return None


def actor():
    return getattr(g, "actor", {"id": None, "username": "", "role": "owner"})
