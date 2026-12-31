"""リザルト画像認識 API（python-result-calc）の入口。

Flask アプリ生成、優先キュー、HTTP ルートだけを持ち、認識本体は
責務別モジュールへ分割してある:
- ocr_readers: EasyOCR Reader の生成・共有
- song_title: 曲名の読み・照合
- jacket_match: ジャケット pHash 照合
- ocr_counts: 前処理・ラベル位置・判定数読み取り
- versus_screen: 対戦画面の判定と読み取り
- blur_fallback: ぼやけ画面のラベル探索フォールバック
- trace_attach: 認識トレースの組み立て
- ocr_pipeline: 認識パイプライン本体
カード描画は card_render.py（/render-card から遅延 import）。
"""
import hashlib
import json
import logging
import os
import time
from io import BytesIO

import cv2
import numpy as np
from flask import Flask, jsonify, request, send_file

from api_guard import (
    API_VERSION,
    RateLimitExceeded,
    authenticate,
    debug_allowed,
    default_registry,
    image_too_large,
    max_upload_bytes,
    priority_for,
    trace_allowed,
)
from jacket_match import start_jacket_hash_refresher
from nightly_wait import in_nightly_window, wait_message_if_needed
from ocr_pipeline import _ocr_process
from priority_queue import PriorityGate, QueueFull, QueueTimeout

# 従来 result_calc 直下にあった名前の再公開（テストや外部参照の互換用）。
# 実体は各モジュールにある。
from blur_fallback import (
    _levenshtein,
    draw_labels,
    find_label_boxes_fuzzy,
    handle_blur_fallback,
)
from jacket_match import (
    analyze_song_by_jacket,
    build_jacket_hashes,
    compute_phash,
    load_jacket_bundle_titles,
    match_song_by_jacket,
)
from ocr_counts import (
    FIXED_PREPROCESS_PARAMS,
    blackout_positions,
    derive_difficulty_by_total_notes,
    detect_label_positions_easyocr,
    extract_all_label_positions,
    extract_counts_candidates,
    extract_counts_candidates_detailed,
    extract_counts_lenient,
    extract_perfect_miss_positions,
    extract_score_with_easyocr,
    preprocess_image_for_ocr,
    preprocess_image_for_ocr_simple,
    select_counts,
    try_tesseract_counts,
)
from ocr_readers import get_easyocr_reader, get_jp_en_reader, reader
from song_title import (
    analyze_song_title,
    katakana_to_hiragana,
    load_pronunciation_data,
    load_titles,
    match_song_title,
    normalize_for_phrase_match,
)
from versus_screen import handle_versus_screen, is_versus_screen

__all__ = [
    "_levenshtein",
    "draw_labels",
    "find_label_boxes_fuzzy",
    "handle_blur_fallback",
    "analyze_song_by_jacket",
    "build_jacket_hashes",
    "compute_phash",
    "load_jacket_bundle_titles",
    "match_song_by_jacket",
    "FIXED_PREPROCESS_PARAMS",
    "blackout_positions",
    "derive_difficulty_by_total_notes",
    "detect_label_positions_easyocr",
    "extract_all_label_positions",
    "extract_counts_candidates",
    "extract_counts_candidates_detailed",
    "extract_counts_lenient",
    "extract_perfect_miss_positions",
    "extract_score_with_easyocr",
    "preprocess_image_for_ocr",
    "preprocess_image_for_ocr_simple",
    "select_counts",
    "try_tesseract_counts",
    "analyze_song_title",
    "katakana_to_hiragana",
    "load_pronunciation_data",
    "load_titles",
    "match_song_title",
    "normalize_for_phrase_match",
    "get_easyocr_reader",
    "get_jp_en_reader",
    "reader",
    "handle_versus_screen",
    "is_versus_screen",
]

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
)

app = Flask(__name__)

# リクエストボディ全体の上限（multipart の境界等の余裕込み）。
# 超えたら Flask が 413 を返す。画像単体の上限は api_guard 側でも見る。
app.config["MAX_CONTENT_LENGTH"] = max_upload_bytes() + 1024 * 1024


def _error(message, status, code):
    """エラー応答。従来の {"error": ...} 形式に code を足したもの。"""
    return jsonify({"error": message, "code": code,
                    "api_version": API_VERSION}), status


@app.errorhandler(404)
def _not_found(_e):
    return _error("Not Found", 404, "not_found")


@app.errorhandler(405)
def _method_not_allowed(_e):
    return _error("Method Not Allowed", 405, "method_not_allowed")


@app.errorhandler(413)
def _payload_too_large(_e):
    return _error("Payload Too Large", 413, "payload_too_large")


@app.errorhandler(500)
def _internal_error(_e):
    return _error("Internal Server Error", 500, "internal_error")


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bool_env(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


# OCR の優先キュー。bot コンテナ由来を優先し、bot-mini / API 経由は
# 後回しにする（priority_queue.py 参照）。
# 同時実行数は既定で自動調整（初期2、範囲1〜3）。実測では同時2で
# CPU がほぼ飽和するため、狙いは他サービスが忙しいときに1へ
# 落とすこと。OCR_ADAPTIVE_CONCURRENCY=0 で固定動作になり、
# その場合の同時数は OCR_MAX_CONCURRENT（既定3）になるので、
# 従来の固定2にしたい場合は OCR_MAX_CONCURRENT=2 も併せて設定する。
# gunicorn 本番は workers=1 / threads=4。
OCR_GATE = PriorityGate(
    max_concurrent=_int_env("OCR_MAX_CONCURRENT", 3),
    min_concurrent=_int_env("OCR_MIN_CONCURRENT", 1),
    initial_concurrent=_int_env("OCR_INITIAL_CONCURRENT", 2),
    adaptive=_bool_env("OCR_ADAPTIVE_CONCURRENCY", True),
    mem_available_min_mb=_int_env("OCR_MEM_AVAILABLE_MIN_MB", 2048),
    max_waiting=_int_env("OCR_QUEUE_MAX", 20),
    aging_seconds=_int_env("OCR_AGING_SECONDS", 60),
    wait_timeout_seconds=_int_env("OCR_QUEUE_WAIT_SECONDS", 110),
)


def _rate_limited_response(exc):
    """ユーザーキーのレート制限超過（429）。"""
    resp = jsonify({
        "error": "rate_limited",
        "code": exc.code,
        "api_version": API_VERSION,
        "message": "レート制限に達しました。しばらくしてから"
                   "再度お試しください。",
        "retry_after": exc.retry_after,
    })
    resp.status_code = 429
    resp.headers["Retry-After"] = str(exc.retry_after)
    return resp

def convert_numpy(obj):
    if isinstance(obj, np.integer):
        return int(obj)
    elif isinstance(obj, np.floating):
        return float(obj)
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    return obj

start_jacket_hash_refresher()

@app.route("/", methods=["GET"])
def index():
    """サービス情報。仕様の詳細はリポジトリの docs/api.md。"""
    return jsonify({
        "service": "nenelobo-result-calc",
        "api_version": API_VERSION,
        "endpoints": {
            "GET /": "この情報",
            "GET /healthz": "疎通確認とOCRキューの状態",
            "POST /ocr": "リザルト画像の認識（multipart: image）",
            "POST /render-card": "認識結果の画像カード描画（JSON）",
        },
    })


@app.route("/healthz", methods=["GET"])
def healthz():
    """疎通確認用。bot-mini の /ping がキューの待ち件数も含めて表示する。

    認証は掛けない（状態とキュー件数だけのため）。
    """
    maintenance = {"in_window": in_nightly_window()}
    message = wait_message_if_needed(busy=True)
    if message:
        maintenance["wait_message"] = message
    return jsonify({"status": "ok", "api_version": API_VERSION,
                    "queue": OCR_GATE.stats(), "maintenance": maintenance})


def _attach_wait_message(resp, queue_wait_ms):
    """深夜枠でキュー待ちが長かった成功応答に表示用文面を載せる。"""
    message = wait_message_if_needed(queue_wait_ms=queue_wait_ms)
    if not message:
        return resp
    try:
        payload = resp.get_json(silent=True)
        if isinstance(payload, dict):
            payload["maintenance_wait_message"] = message
            resp.set_data(json.dumps(payload, ensure_ascii=False))
            resp.content_type = "application/json"
    except Exception:
        pass
    return resp


@app.route("/ocr", methods=["POST"])
def ocr_endpoint():
    auth = authenticate(request.headers)
    if not auth.authorized:
        return _error("API key required or invalid", 401, "unauthorized")

    if "image" not in request.files:
        logging.error("No image uploaded")
        return _error("No image uploaded", 400, "no_image")

    file = request.files["image"]

    # MIMEタイプチェック
    if file.mimetype not in ["image/png", "image/jpeg", "image/webp"]:
        logging.error("Invalid file type")
        return _error(
            "Invalid file type. Only PNG, JPEG and WebP are allowed.",
            400, "invalid_file_type")

    # 最大ファイルサイズのチェック。content_length は欠けることが
    # あるため、実バイト数を上限+1まで読んで判定する。
    limit = max_upload_bytes()
    decode_started = time.perf_counter()
    raw = file.stream.read(limit + 1)
    if len(raw) > limit:
        logging.error("File too large")
        return _error(
            f"File too large. Maximum size is {limit // (1024 * 1024)}MB.",
            413, "file_too_large")

    try:
        data = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)

        if img is None:
            logging.error("Image could not be decoded")
            return _error("Could not decode the image.",
                          400, "decode_failed")

        # 展開後のピクセル数上限（小さいファイルの巨大画像対策）
        if image_too_large(img.shape):
            logging.error(f"Image pixels too large: {img.shape}")
            return _error("Image dimensions too large.",
                          413, "image_too_large")

        logging.info(f"Image loaded successfully: img.shape={img.shape}")
        image_decode_ms = (time.perf_counter() - decode_started) * 1000
    except Exception as e:
        logging.error(f"Error processing image: {str(e)}")
        return _error("An error occurred while processing the image.",
                      500, "internal_error")

    # debug フラグはクエリ引数またはフォームから受け取れる（例: ?debug=1）。
    # ただし本番露出を抑えるため、許可条件（api_guard.debug_allowed）を
    # 満たさない場合は無視して通常レスポンスを返す。
    debug_param = request.args.get("debug", request.form.get("debug", "0"))
    debug = str(debug_param).lower() in ("1") and debug_allowed(
        request.headers, auth=auth)
    # tuning trace は debug と別条件。運用者キー AND
    # OCR_ALLOW_TRACE=1 のときだけ有効で、公開・ユーザーキー経路では
    # trace=1 を付けても無視される。
    trace_param = request.args.get("trace", request.form.get("trace", "0"))
    trace = str(trace_param).lower() in ("1") and trace_allowed(
        request.headers, auth=auth)
    image_sha256 = hashlib.sha256(raw).hexdigest() if trace else None
    # ここから先が重い処理。優先キューを通して同時実行数を絞る。
    # 検証（認証・MIME・サイズ・デコード）はキューに入る前に済ませてある。
    # ユーザーキーはキー別レート制限（同時1・最小間隔・1日上限）を
    # ここで予約し、優先度は常に低（ヘッダー詐称で上げられない）。
    reservation = None
    if auth.is_user:
        try:
            reservation = default_registry().reserve(auth.key_id)
        except RateLimitExceeded as exc:
            return _rate_limited_response(exc)
    try:
        with OCR_GATE.acquire(
                priority_for(auth, request.headers)) as slot:
            resp = _ocr_process(
                img, debug, trace=trace, image_sha256=image_sha256,
                queue_wait_ms=slot.wait_seconds * 1000,
                image_decode_ms=image_decode_ms)
            # 自動調整の正規化用に人数を伝える（ソロ1・マルチ最大5）。
            # 認識失敗で results が空なら1人分として扱う。
            resp = _attach_wait_message(resp, slot.wait_seconds * 1000)
            try:
                results = resp.get_json(silent=True).get("results") or []
                slot.report_work(max(1, len(results)))
            except Exception:
                pass
            return resp
    except QueueFull:
        resp = jsonify({
            "error": "busy",
            "code": "queue_full",
            "api_version": API_VERSION,
            "message": "OCRが混雑しています。しばらくしてから再度お試しください。",
            "queue": OCR_GATE.stats(),
            **({"maintenance_wait_message": m}
               if (m := wait_message_if_needed(busy=True)) else {}),
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = "30"
        if reservation is not None:
            reservation.rollback()
        return resp
    except QueueTimeout:
        resp = jsonify({
            "error": "busy",
            "code": "queue_timeout",
            "api_version": API_VERSION,
            "message": "OCRが混雑しています。しばらくしてから再度お試しください。",
            "queue": OCR_GATE.stats(),
            **({"maintenance_wait_message": m}
               if (m := wait_message_if_needed(busy=True)) else {}),
        })
        resp.status_code = 503
        resp.headers["Retry-After"] = "30"
        if reservation is not None:
            reservation.rollback()
        return resp
    finally:
        if reservation is not None:
            reservation.release()

@app.route("/render-card", methods=["POST"])
def render_card_endpoint():
    """リザルト認識結果の画像カードを描画して PNG を返す。

    bot / bot-mini が表示用に叩く。payload 形式は card_render.py 参照。
    不正な payload は 400。認証は /ocr と同じ（運用者キー／ユーザーキー）。
    レート制限は重い /ocr のみに掛け、描画は認証だけ通す
    （単体 bot-mini が OCR 直後に描画を呼ぶため）。
    """
    if not authenticate(request.headers).authorized:
        return _error("API key required or invalid", 401, "unauthorized")

    from card_render import render_card

    payload = request.get_json(silent=True)
    if payload is None:
        return _error("JSON body is required", 400, "invalid_json")
    try:
        png = render_card(payload)
    except ValueError as e:
        return _error(str(e), 400, "invalid_payload")
    return send_file(BytesIO(png), mimetype="image/png")


if __name__ == "__main__":
    logging.info("[Startup] OCR APIサーバー起動")
    app.run(host="0.0.0.0", port=53744)
