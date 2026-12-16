"""公開API（/ocr・/render-card）の認証・制限まわりの判定。

result_calc.py は EasyOCR 等の重い依存を import するため、判定ロジックだけ
ここに切り出して単体テストできるようにしている。仕様は docs/api.md 参照。

- 認証: 環境変数 OCR_API_KEY が設定されている場合のみ X-API-Key
  （または Authorization: Bearer）を必須にする。未設定なら従来通り
  認証なし（後方互換）。有効化手順は docs/api.md。
- debug 出力: OCR_ALLOW_DEBUG=1 のとき、または APIキー認証が有効で
  正しいキーが提示されたときだけ許可する。既定では無効
  （公開APIから誰でも debug 画像を引き出せないようにするため）。
- サイズ制限: アップロードのバイト数と、デコード後のピクセル数。
  content_length は欠けることがあるので、実バイト数で判定する。
"""
import hmac
import os

# レスポンスに付ける識別子。破壊的変更を入れたら上げる。
API_VERSION = "1"

DEFAULT_MAX_UPLOAD_MB = 10
# 2388x1668（iPad）や 3840x2160 のスクショは通し、展開爆弾は止める値
DEFAULT_MAX_PIXELS = 40_000_000


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def configured_api_key():
    """設定済み APIキー。未設定・空なら None（認証なし運用）。"""
    key = os.environ.get("OCR_API_KEY", "").strip()
    return key or None


def presented_api_key(headers):
    """リクエストが提示した APIキー。無ければ None。"""
    key = headers.get("X-API-Key", "").strip()
    if key:
        return key
    auth = headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def is_authorized(headers):
    """認証を通してよいか。

    APIキー未設定なら常に True（従来互換）。設定済みなら提示キーの
    一致が必須（定数時間比較）。
    """
    configured = configured_api_key()
    if configured is None:
        return True
    presented = presented_api_key(headers)
    if presented is None:
        return False
    return hmac.compare_digest(presented, configured)


def debug_allowed(headers):
    """debug 出力（注釈画像・要約）を返してよいか。

    OCR_ALLOW_DEBUG=1 で明示許可された場合と、APIキー認証が有効で
    正しいキーが提示された場合のみ。キー未設定かつ環境変数も無ければ
    debug=1 を無視する（通常レスポンスはそのまま返す）。
    """
    if os.environ.get("OCR_ALLOW_DEBUG", "").strip() == "1":
        return True
    if configured_api_key() is not None and is_authorized(headers):
        return True
    return False


def max_upload_bytes():
    mb = _int_env("OCR_MAX_UPLOAD_MB", DEFAULT_MAX_UPLOAD_MB)
    return max(1, mb) * 1024 * 1024


def max_pixels():
    return max(1, _int_env("OCR_MAX_PIXELS", DEFAULT_MAX_PIXELS))


def image_too_large(shape):
    """デコード済み画像の shape（h, w, ...）がピクセル上限を超えるか。"""
    if not shape or len(shape) < 2:
        return True
    height, width = int(shape[0]), int(shape[1])
    if height <= 0 or width <= 0:
        return True
    return height * width > max_pixels()
