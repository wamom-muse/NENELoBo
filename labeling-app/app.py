"""教師データ入力（ラベリング）UI/API。

認証なし・内部向けとして始まったが、本番では dashboard 経由の
署名付きヘッダー必須（LABELING_REQUIRE_AUTH=1）で公開する。
責務別モジュール（state / auth / store / views / templates /
auto_promote）への配線だけをここに置く。
"""
import threading

from flask import Flask

from auth import _check_auth, sign_headers
from auto_promote import _auto_promote_once, _start_auto_promote
from state import (
    AUDIT_LOG_PATH, NOT_RESULT_PATH, PORT, THUMBS_DIR, _claims, _skipped,
)
from store import _cached_list_images, _invalidate_list_cache
from views import ROUTES

app = Flask(__name__)
app.before_request(_check_auth)
for _path, _endpoint, _func, _methods in ROUTES:
    app.add_url_rule(_path, endpoint=_endpoint, view_func=_func,
                     methods=_methods)

_auto_promote_thread = _start_auto_promote(app.logger)


def _prewarm_list_cache():
    # 起動直後の初回アクセスがHDD全走査を待たないよう裏で温める。
    # single-flight なので同時アクセスと二重走査にはならない。
    try:
        _cached_list_images()
    except Exception:
        app.logger.exception("list cache prewarm failed")


threading.Thread(target=_prewarm_list_cache, daemon=True,
                 name="labeling-list-prewarm").start()

# 既存の import 経路（テスト等）向けに再公開する
__all__ = [
    "app", "AUDIT_LOG_PATH", "NOT_RESULT_PATH", "THUMBS_DIR",
    "_auto_promote_once", "_claims", "_invalidate_list_cache",
    "_skipped", "sign_headers",
]

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
