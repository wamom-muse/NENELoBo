import base64
import glob
import hashlib
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import cv2
import easyocr
import numpy as np
import pytesseract
from flask import Flask, jsonify, request, send_file
from rapidfuzz.distance import Levenshtein

from difficulty_resolve import (
    derive_difficulty_by_total_notes as _derive_difficulty_by_total_notes,
)
from count_correction import (
    choose_counts,
    collect_label_positions,
    find_all_perfect_banners,
    merge_label_positions,
    pair_label_positions,
)
from difficulty_resolve import (
    custom_chart_suspected,
    load_total_notes_map,
    resolve_difficulties,
    select_label_difficulty,
)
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
from jacket_crop import detect_jacket_crop, detect_jacket_crop_with_info
from name_extract import extract_player_name
from title_fallback import (
    apply_wide_fallback_screen_guard,
    is_portrait_image,
    maybe_run_title_fallback,
    portrait_fallback_timing,
    run_portrait_title_fallback,
    run_title_wide_fallback,
)
from priority_queue import PriorityGate, QueueFull, QueueTimeout
from trace_logic import (
    DEFAULT_THRESHOLDS,
    MAX_COUNTS_CANDIDATES_PER_PLAYER,
    MAX_JACKET_CANDIDATES,
    MAX_OCR_TOKENS,
    MAX_TITLE_CANDIDATES,
    MAX_TOKEN_TEXT_LENGTH,
    TraceCollector,
    arbitrate_title_candidates,
    jacket_frame_song_block_crop_start,
    normalized_box,
    normalized_xywh,
    record_blur_label_search,
    record_counts_lenient_early_stop,
    record_counts_tesseract,
    record_label_retry_attempt,
    record_versus_check,
    select_jacket_candidate,
    select_title_candidate,
    should_skip_song_block_ocr,
    timing_collector_context,
    timing_ocr_call,
    timing_stage,
    validate_ocr_title_total_notes,
)
from ocr_speedup import (
    BLUR_LABEL_OCR_CANVAS_SIZE,
    COUNTS_TESSERACT_THRESHOLDS,
    VERSUS_LABEL_OCR_CANVAS_SIZE,
    cap_counts_resize_ratio,
    evaluate_tesseract_counts,
    extract_versus_label_boxes,
    should_fallback_versus_labels,
    should_retry_tesseract_counts,
    label_band_bounds,
    LABEL_RETRY_BAND_PARAM_LIMIT,
    LABEL_RETRY_FULL_PARAM_LIMIT,
    offset_positions,
    select_fuzzy_label_pair,
    should_skip_unsharp,
    should_stop_lenient_recipes,
)
from versus_check import classify_versus_tokens, scaled_strip_size
from nightly_wait import in_nightly_window, wait_message_if_needed
from custom_chart_marker import (
    UNKNOWN_MARKER,
    apply_chart_type,
    detect_chart_marker,
    marker_trace,
)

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

for _ in range(3):
    try:
        reader = easyocr.Reader(["en"], gpu=False)
        break
    except Exception as e:
        print("Retrying due to:", e)
        time.sleep(5)
else:
    raise RuntimeError("EasyOCR initialization failed after multiple attempts")


def convert_numpy(obj):
    if isinstance(obj, np.integer):
        return int(obj)
    elif isinstance(obj, np.floating):
        return float(obj)
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    return obj


def derive_difficulty_by_total_notes(title, total_notes):
    """曲名と判定カウント合計から難易度を逆引きする。一意に決まらなければ None。

    実体は difficulty_resolve（単体テスト可能な形に切り出し済み）。
    レベルは認識・保存せず、表示・送信時にマスターデータから引く。
    """
    return _derive_difficulty_by_total_notes(
        title, total_notes, load_total_notes_map()
    )


_PRONUNCIATION_DATA = None
_TITLES = None


def load_pronunciation_data():
    """song-pronu が生成した song_pronunciation.json を読み込む（キャッシュ付き）。

    各曲に、その曲だけに現れる読みの断片（search_phrases）が入っている。
    """
    global _PRONUNCIATION_DATA
    if _PRONUNCIATION_DATA is not None:
        return _PRONUNCIATION_DATA
    data = []
    try:
        with open("/app/assets/song_pronunciation.json", encoding="utf-8") as f:
            data = json.load(f)
        logging.info(f"曲読みデータを読み込んだ: {len(data)} 件")
    except Exception as e:
        logging.warning(f"曲読みデータの読み込みに失敗: {e}")
    _PRONUNCIATION_DATA = data
    return _PRONUNCIATION_DATA


def load_titles():
    global _TITLES
    if _TITLES is not None:
        return _TITLES
    titles = []
    try:
        with open("/app/assets/musics.json", encoding="utf-8") as f:
            titles = [song["title"] for song in json.load(f) if song.get("title")]
    except Exception as e:
        logging.warning(f"曲名一覧の読み込みに失敗: {e}")
    _TITLES = titles
    return _TITLES


def katakana_to_hiragana(text: str) -> str:
    """カタカナをひらがなに正規化する（song-pronu と同じ変換）。"""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text)
    katakana = "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヰヱヲンガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポァィゥェォッャュョヮヴヵヶー"
    hiragana = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわゐゑをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉっゃゅょゎゔゕゖー"
    return text.translate(str.maketrans(katakana, hiragana))


def normalize_for_phrase_match(text: str) -> str:
    """フレーズ照合用に、かなへ寄せて空白・記号を落とす。"""
    text = katakana_to_hiragana(text or "")
    return re.sub(r"[\s　・:：/／\-—_.,、。!！?？'\"“”‘’()（）\[\]【】]", "", text)


def analyze_song_title(target, fragments):
    """曲名候補を列挙し、従来優先順位で採用結果を返す。

    戻り値: {
      selected, reason, target,
      candidates: [{title, method, distance?, phrase_length?, phrase?}],
      candidate_total, truncated
    }
    候補はトレース／キャッシュ再評価用。選別自体は trace_logic の
    select_title_candidate に寄せ、閾値変更を再現できるようにする。
    """
    candidates = []
    full_candidates = []

    # Levenshtein 候補（選別は全件、トレースには上位だけ残す）
    lev_candidates = []
    if target:
        for title in load_titles():
            lev_candidates.append({
                "title": title,
                "method": "levenshtein",
                "distance": Levenshtein.distance(target, title),
            })
        lev_candidates.sort(key=lambda c: (c["distance"], c["title"]))
    full_candidates.extend(lev_candidates)
    candidates.extend(lev_candidates[:MAX_TITLE_CANDIDATES])
    candidate_total = len(lev_candidates)
    truncated = len(lev_candidates) > MAX_TITLE_CANDIDATES

    haystack = normalize_for_phrase_match("".join(fragments or []))
    if haystack:
        pron_data = load_pronunciation_data()
        # ユニークフレーズ／2文字フレーズは曲ごとに最長一致だけ残す。
        phrase_best = {}
        two_char_best = {}
        reading_best = {}
        for song in pron_data:
            title = song.get("title")
            if not title:
                continue
            for phrase in song.get("search_phrases") or []:
                normalized = normalize_for_phrase_match(phrase)
                if len(normalized) >= 3 and normalized in haystack:
                    current = phrase_best.get(title)
                    if current is None or len(normalized) > current[0]:
                        phrase_best[title] = (len(normalized), phrase)
                elif len(normalized) == 2 and normalized in haystack:
                    two_char_best.setdefault(title, phrase)
            reading = normalize_for_phrase_match(
                song.get("songPronunciation") or "")
            if len(reading) >= 3 and reading in haystack:
                if len(reading) > reading_best.get(title, 0):
                    reading_best[title] = len(reading)
        phrase_candidates = [{
            "title": title,
            "method": "unique_phrase",
            "phrase_length": length,
            "phrase": phrase,
        } for title, (length, phrase) in phrase_best.items()]
        phrase_candidates.extend({
            "title": title,
            "method": "two_char_phrase",
            "phrase_length": 2,
            "phrase": phrase,
        } for title, phrase in two_char_best.items())
        phrase_candidates.sort(key=lambda c: (
            -c["phrase_length"], c["title"]))
        full_candidates.extend(phrase_candidates)
        candidates.extend(phrase_candidates[:MAX_TITLE_CANDIDATES])
        candidate_total += len(phrase_candidates)
        truncated = truncated or len(phrase_candidates) > MAX_TITLE_CANDIDATES

        reading_candidates = [{
            "title": title,
            "method": "reading",
            "phrase_length": length,
        } for title, length in reading_best.items()]
        reading_candidates.sort(key=lambda c: (
            -c["phrase_length"], c["title"]))
        full_candidates.extend(reading_candidates)
        candidates.extend(reading_candidates[:MAX_TITLE_CANDIDATES])
        candidate_total += len(reading_candidates)
        truncated = truncated or len(reading_candidates) > MAX_TITLE_CANDIDATES

    selected, reason = select_title_candidate(full_candidates)
    if selected:
        logging.info(f"曲名: {selected} ({reason})")
    elif lev_candidates:
        best = lev_candidates[0]
        logging.info(
            f"曲名: 判定できず (最良候補: {best['title']} / "
            f"距離: {best['distance']})")
    return {
        "selected": selected,
        "reason": reason,
        "target": target,
        "candidates": candidates,
        "candidate_total": candidate_total,
        "truncated": truncated,
    }


def match_song_title(target, fragments):
    """曲名判定。Levenshtein 近接 → ユニークフレーズ → 読み全文 →
    2文字フレーズ → Levenshtein（閾値付き）の順に試す。

    target: 曲名らしい OCR テキスト（Levenshtein 用）
    fragments: 曲情報ブロックから読めたテキスト断片すべて（フレーズ照合用）
    どれでも確定できなければ None（不明）を返す。
    """
    return analyze_song_title(target, fragments)["selected"]


# --- ジャケット照合 -------------------------------------------------------
# リザルト画面左上のジャケット画像を pHash で参照ジャケットと照合し、
# OCR に依存せず曲を特定する。参照画像は assetdata-downloader が
# /app/assets/jackets/<assetbundleName>.png に用意する。

JACKETS_DIR = "/app/assets/jackets"
JACKET_HASH_CACHE_PATH = "/app/data/jacket_hashes.json"
JACKET_MATCH_MAX_DISTANCE = DEFAULT_THRESHOLDS["jacket_max_distance"]
JACKET_MATCH_MIN_MARGIN = DEFAULT_THRESHOLDS["jacket_min_margin"]

_DCT_MATRIX = None
_jacket_hashes = {}
_jacket_lock = threading.Lock()


def _dct_matrix():
    global _DCT_MATRIX
    if _DCT_MATRIX is None:
        n = 32
        k = np.arange(n)[:, None]
        nn = np.arange(n)[None, :]
        mat = np.cos((2 * nn + 1) * k * np.pi / (2 * n)) * np.sqrt(2.0 / n)
        mat[0, :] *= 1.0 / np.sqrt(2)
        _DCT_MATRIX = mat
    return _DCT_MATRIX


def compute_phash(bgr_img):
    """BGR 画像の pHash（64bit）を返す。"""
    gray = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(
        np.float64
    )
    mat = _dct_matrix()
    low = (mat @ small @ mat.T)[:8, :8]
    bits = (low > np.median(low)).flatten()
    h = 0
    for b in bits:
        h = (h << 1) | int(b)
    return h


def load_jacket_bundle_titles():
    """musics.json から assetbundleName -> 曲名 の対応を返す。"""
    mapping = {}
    try:
        with open("/app/assets/musics.json", encoding="utf-8") as f:
            for song in json.load(f):
                bundle = song.get("assetbundleName")
                if bundle:
                    mapping[bundle] = song.get("title")
    except Exception as e:
        logging.warning(f"ジャケット用 musics.json 読込失敗: {e}")
    return mapping


def build_jacket_hashes():
    """参照ジャケットの pHash 表を作る（ファイルサイズでキャッシュ）。"""
    cache = {}
    try:
        with open(JACKET_HASH_CACHE_PATH, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    hashes = {}
    changed = False
    for bundle, title in load_jacket_bundle_titles().items():
        if not title:
            continue
        path = os.path.join(JACKETS_DIR, bundle + ".png")
        if not os.path.exists(path):
            continue
        size = os.path.getsize(path)
        entry = cache.get(bundle)
        if entry and entry.get("size") == size:
            hashes[title] = int(entry["hash"])
            continue
        ref = cv2.imread(path)
        if ref is None:
            continue
        h = compute_phash(ref)
        hashes[title] = h
        cache[bundle] = {"size": size, "hash": str(h)}
        changed = True
    if changed:
        try:
            tmp_path = JACKET_HASH_CACHE_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp_path, JACKET_HASH_CACHE_PATH)
        except Exception as e:
            logging.warning(f"ジャケットハッシュのキャッシュ保存失敗: {e}")
    return hashes


def _jacket_hash_refresher():
    global _jacket_hashes
    while True:
        try:
            hashes = build_jacket_hashes()
            with _jacket_lock:
                _jacket_hashes = hashes
            logging.info(f"ジャケット参照ハッシュ: {len(hashes)} 件")
        except Exception as e:
            logging.warning(f"ジャケットハッシュ構築失敗: {e}")
        time.sleep(3600)


def analyze_song_by_jacket(img, crop=None, crop_info=None):
    """ジャケット候補を列挙し、採用結果とトレース情報を返す。"""
    with _jacket_lock:
        hashes = dict(_jacket_hashes)
    result = {
        "selected": None,
        "reason": None,
        "phash": None,
        "candidates": [],
        "candidate_total": len(hashes),
        "reference_count": len(hashes),
        "crop": crop_info,
        "thresholds": {
            "max_distance": JACKET_MATCH_MAX_DISTANCE,
            "min_margin": JACKET_MATCH_MIN_MARGIN,
        },
    }
    if not hashes:
        result["reason"] = "no_reference_hashes"
        return result
    if crop is None:
        crop, crop_info = detect_jacket_crop_with_info(img)
        result["crop"] = crop_info
    if crop is None or crop.size == 0:
        result["reason"] = (
            (crop_info or {}).get("failure_reason") or "crop_not_detected")
        return result
    target_hash = compute_phash(crop)
    result["phash"] = f"{target_hash:016x}"
    candidates = []
    for title, ref_hash in hashes.items():
        candidates.append({
            "title": title,
            "distance": bin(target_hash ^ ref_hash).count("1"),
        })
    candidates.sort(key=lambda c: (c["distance"], c["title"]))
    if len(candidates) >= 2:
        candidates[0]["margin_to_second"] = (
            candidates[1]["distance"] - candidates[0]["distance"])
    result["candidates"] = candidates[:MAX_JACKET_CANDIDATES]
    result["truncated"] = len(candidates) > MAX_JACKET_CANDIDATES
    selected, reason = select_jacket_candidate(candidates)
    result["selected"] = selected
    result["reason"] = reason
    if selected:
        second = candidates[1]["distance"] if len(candidates) > 1 else None
        logging.info(
            f"ジャケット照合で特定: {selected}"
            f"（距離 {candidates[0]['distance']}、2位 {second}）")
    else:
        best = candidates[0] if candidates else {}
        second = candidates[1]["distance"] if len(candidates) > 1 else None
        logging.info(
            f"ジャケット照合は不成立（最良 {best.get('title')} "
            f"距離 {best.get('distance')}、2位 {second}、理由 {reason}）")
    return result


def match_song_by_jacket(img, crop=None):
    """ジャケット照合で曲名を返す。確信が持てなければ None。

    crop を渡すとその切り抜き画像で照合する（対戦画面の上部中央ジャケット用）。
    """
    return analyze_song_by_jacket(img, crop=crop)["selected"]


threading.Thread(target=_jacket_hash_refresher, daemon=True).start()


# 前処理パラメータの固定リスト。
# 旧 warmup 学習（成功パラメータを SQLite に貯める自己学習）は、評価方法に
# 問題があり学習信号がノイズ同然だったため 2026-12-10 に廃止した。
# これは廃止時点の DB で成功回数が多かった上位10件を固定値として残したもので、
# 位置検出のリトライと判定カウント OCR の候補として順に試す。
# （gaussian_blur_ksize と use_clahe は preprocess_image_for_ocr が
#   現在は未使用のため実質は threshold / blur / contrast / resize の組）
FIXED_PREPROCESS_PARAMS = [
    {"threshold": 174, "blur_ksize": 7, "contrast": 1.3, "resize_ratio": 1.5, "gaussian_blur_ksize": 7, "use_clahe": True},
    {"threshold": 156, "blur_ksize": 5, "contrast": 1.1, "resize_ratio": 1.5, "gaussian_blur_ksize": 9, "use_clahe": False},
    {"threshold": 150, "blur_ksize": 9, "contrast": 1.1, "resize_ratio": 1.3, "gaussian_blur_ksize": 0, "use_clahe": False},
    {"threshold": 178, "blur_ksize": 7, "contrast": 1.7, "resize_ratio": 1.5, "gaussian_blur_ksize": 3, "use_clahe": True},
    {"threshold": 175, "blur_ksize": 1, "contrast": 1.6, "resize_ratio": 1.3, "gaussian_blur_ksize": 5, "use_clahe": False},
    {"threshold": 219, "blur_ksize": 5, "contrast": 1.8, "resize_ratio": 1.1, "gaussian_blur_ksize": 5, "use_clahe": True},
    {"threshold": 170, "blur_ksize": 1, "contrast": 1.7, "resize_ratio": 1.1, "gaussian_blur_ksize": 3, "use_clahe": False},
    {"threshold": 182, "blur_ksize": 3, "contrast": 1.7, "resize_ratio": 1.1, "gaussian_blur_ksize": 5, "use_clahe": False},
    {"threshold": 117, "blur_ksize": 3, "contrast": 0.9, "resize_ratio": 1.1, "gaussian_blur_ksize": 5, "use_clahe": False},
    {"threshold": 165, "blur_ksize": 3, "contrast": 1.6, "resize_ratio": 1.0, "gaussian_blur_ksize": 1, "use_clahe": True},
]


def preprocess_image_for_ocr(
    image, threshold, blur_ksize, contrast, resize_ratio, gaussian_blur_ksize, use_clahe
):
    img = image.copy()
    if img is None:
        print("画像読み込みに失敗しました")
        return None
    if img.size == 0:
        print("画像サイズが0です")
        return None
    if resize_ratio != 1.0:
        img = cv2.resize(
            img, None, fx=resize_ratio, fy=resize_ratio, interpolation=cv2.INTER_LINEAR
        )
    hsv_image = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    lower_bg1 = np.array([100, 20, 90])
    upper_bg1 = np.array([140, 50, 140])
    lower_bg2 = np.array([130, 20, 70])
    upper_bg2 = np.array([180, 50, 120])
    mask_bg1 = cv2.inRange(hsv_image, lower_bg1, upper_bg1)
    mask_bg2 = cv2.inRange(hsv_image, lower_bg2, upper_bg2)
    combined_mask = cv2.bitwise_or(mask_bg1, mask_bg2)
    result = cv2.bitwise_and(img, img, mask=cv2.bitwise_not(combined_mask))
    result[combined_mask != 0] = [255, 255, 255]
    gray_result = cv2.cvtColor(result, cv2.COLOR_BGR2GRAY)
    gray_result = cv2.convertScaleAbs(gray_result, alpha=contrast, beta=0)
    _, thresh = cv2.threshold(gray_result, threshold, 255, cv2.THRESH_BINARY_INV)
    if blur_ksize > 1:
        blurred = cv2.GaussianBlur(thresh, (blur_ksize, blur_ksize), 0)
    else:
        blurred = thresh
    del hsv_image, mask_bg1, mask_bg2, combined_mask  # メモリ解放
    return blurred


def preprocess_image_for_ocr_simple(image, threshold=180):
    gray_result = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(
        gray_result, threshold, 255, cv2.THRESH_BINARY_INV)
    blurred = cv2.GaussianBlur(thresh, (5, 5), 0)
    return blurred


# extract_perfect_miss_positions の呼び出し連番。trace の試行記録を
# 呼び出し単位で区切るためだけに使う（黒塗りループで複数回呼ばれる）。
_label_extract_call_counter = [0]
_label_extract_call_lock = threading.Lock()


def _next_label_extract_call_id():
    with _label_extract_call_lock:
        _label_extract_call_counter[0] += 1
        return _label_extract_call_counter[0]


def extract_perfect_miss_positions(image):
    call_id = _next_label_extract_call_id()

    def detect_positions(img):
        with timing_ocr_call(
                "tesseract", "label_detection", shape=img.shape):
            details = pytesseract.image_to_data(
                img, output_type=pytesseract.Output.DICT)
        banners = find_all_perfect_banners(details)
        if not banners:
            # バナーが無ければ黒塗り対象が無く、従来の2回目OCRは
            # 同一入力への再OCRで決定的に同じ結果しか返さない。
            # 1回目の結果から直接収集して2回目を省略する（等価）。
            return collect_label_positions(details)

        # バナーがある場合だけ従来通り黒塗りして2回目OCRを実行する。
        blackout_img = img.copy()
        for x, y, w, h, _perfect_index in banners:
            cv2.rectangle(blackout_img, (x, y), (x + w, y + h), (0, 0, 0), -1)

        with timing_ocr_call(
                "tesseract", "label_detection",
                shape=blackout_img.shape):
            details2 = pytesseract.image_to_data(
                blackout_img, output_type=pytesseract.Output.DICT
            )
        return collect_label_positions(details2)

    # 1回目（簡易前処理）
    with timing_stage("label_detection_initial"):
        if len(image.shape) == 2:
            preprocessed_img = image.copy()
        else:
            preprocessed_img = preprocess_image_for_ocr_simple(image)
        perfects, misses = detect_positions(preprocessed_img)
    if perfects or misses:
        return perfects, misses

    # 2回目（固定パラメータで再前処理）。まずラベル帯で最初の
    # LABEL_RETRY_BAND_PARAM_LIMIT 種だけ試し、失敗したら全画面
    # 再試行へ落とす。v5計測で帯10種の空振りが二度手間になり
    # 悪化したため帯は3種に限る。帯は高さ54%で、ALL PERFECT
    # バナーは上部にあるため帯内では通常検出されず黒塗りも
    # 発生しない。全画面も成功記録のある範囲＋余裕1種の
    # LABEL_RETRY_FULL_PARAM_LIMIT 種に限り、空振りの裾を削る。
    with timing_stage("label_detection_preprocess_retry"):
        y0, y1 = label_band_bounds(image.shape[0])
        perfects, misses = _extract_positions_retry(
            image[y0:y1], detect_positions,
            call_id=call_id, scope="band", y_offset=y0,
            param_limit=LABEL_RETRY_BAND_PARAM_LIMIT)
        if perfects or misses:
            return perfects, misses
        return _extract_positions_retry(
            image, detect_positions,
            call_id=call_id, scope="full", y_offset=0,
            param_limit=LABEL_RETRY_FULL_PARAM_LIMIT)


def _extract_positions_retry(image, detect_positions, *, call_id=None,
                             scope="full", y_offset=0, param_limit=None):
    params_list = FIXED_PREPROCESS_PARAMS
    if param_limit is not None:
        params_list = params_list[:max(0, param_limit)]
    for index, params in enumerate(params_list):
        started = time.perf_counter()
        perfects, misses = [], []
        error = False
        try:
            processed = preprocess_image_for_ocr(
                image,
                params["threshold"],
                params["blur_ksize"],
                params["contrast"],
                # 拡大はピクセル数を増やす割に効きが薄く、検出位置の
                # 座標系も元画像からずれるため1.0で頭打ちにする。
                min(params["resize_ratio"], 1.0),
                gaussian_blur_ksize=params["gaussian_blur_ksize"],
                use_clahe=params["use_clahe"],
            )
            perfects, misses = detect_positions(processed)
            if y_offset:
                perfects = offset_positions(perfects, y_offset)
                misses = offset_positions(misses, y_offset)
        except Exception as e:
            error = True
            perfects, misses = [], []
            logging.warning(f"[extract retry] 再処理エラー: {e}")
        finally:
            # 試行index・所要時間・位置件数・呼び出し連番・範囲だけを
            # trace計測内に記録する。
            record_label_retry_attempt(
                index,
                (time.perf_counter() - started) * 1000,
                len(perfects),
                len(misses),
                error=error,
                call_id=call_id,
                scope=scope,
            )
        if perfects or misses:
            return perfects, misses

    return [], []


def blackout_positions(image, positions):
    for x, y, w, h in positions:
        cv2.rectangle(image, (x, y), (x + w, y + h), (0, 0, 0), -1)
    return image


def extract_all_label_positions(image):
    """PERFECT / MISS 位置を黒塗りしながら最大5回まで集める。

    片方だけ見つかった場合は見つけた側を黒塗りして残りを探す。
    両方とも見つからなかった場合は黒塗り対象が無く画像が変わらない
    ため、同じ画像への再検出（前処理再試行13回込み）は決定的に
    同じ空結果しか返さない。繰り返さず打ち切る（等価）。
    v9計測では再試行発火18件に対して再試行付き検出が79回走り、
    うち76回が全試行空振りの同一画像繰り返しだった。
    image は黒塗りで書き換えるため、呼び出し側で複製を渡すこと。
    """
    processed_img = image
    all_perfect_positions, all_miss_positions = [], []
    for _ in range(5):
        perfect_positions, miss_positions = (
            extract_perfect_miss_positions(processed_img))
        all_perfect_positions.extend(perfect_positions)
        all_miss_positions.extend(miss_positions)
        if perfect_positions and miss_positions:
            break
        if not perfect_positions and not miss_positions:
            break
        processed_img = blackout_positions(
            processed_img, perfect_positions)
        processed_img = blackout_positions(
            processed_img, miss_positions)
    return all_perfect_positions, all_miss_positions


def detect_label_positions_easyocr(image):
    """EasyOCR で PERFECT / MISS ラベル位置を検出する補完用。

    切断プレイヤーのラベルは薄表示で tesseract が落とすことがある。
    マルチで領域が5人分に満たないときだけ呼び、欠けた列を補う。
    上部の ALL PERFECT / FULL COMBO バナーを拾わないよう、
    ラベル帯（y が高さの45〜85%）だけを切り出して対象にする。
    戻り値: (perfect_positions, miss_positions)
    """
    perfect_positions = []
    miss_positions = []
    # ラベル帯だけ切り出して読む（全画面 OCR は重いため）
    y0 = int(image.shape[0] * 0.45)
    y1 = int(image.shape[0] * 0.85)
    label_band = image[y0:y1]
    with timing_ocr_call(
            "en", "label_supplement", shape=label_band.shape):
        label_results = reader.readtext(label_band)
    for bbox, text, _conf in label_results:
        up = text.upper().strip()
        xs = [p[0] for p in bbox]
        ys = [p[1] + y0 for p in bbox]
        x, y = int(min(xs)), int(min(ys))
        pos = (x, y, int(max(xs)) - x, int(max(ys)) - y)
        if up == "PERFECT":
            perfect_positions.append(pos)
        elif up == "MISS":
            miss_positions.append(pos)
    return perfect_positions, miss_positions


def try_tesseract_counts(right_half, totals, context="counts"):
    """判定数を tesseract で先行読みし、裏が取れた場合だけ値を返す。

    合計が総ノーツ数に一致し5トークン中4つ以上が高信頼の場合だけ
    採用する（evaluate_tesseract_counts）。1回目（二値化閾値180）が
    合計不一致で落ちた場合だけ、閾値140で1回再試行する。採用
    ゲートは同一で、再試行でも条件を満たさなければ None を返し、
    呼び出し側は従来の EasyOCR 前処理ループへそのまま落ちる。
    """
    attempts = 0
    result = None
    try:
        for threshold in COUNTS_TESSERACT_THRESHOLDS:
            attempts += 1
            with timing_stage("counts_tesseract"):
                preprocessed = preprocess_image_for_ocr_simple(
                    right_half, threshold=threshold)
                with timing_ocr_call(
                        "tesseract", "counts_tesseract",
                        shape=preprocessed.shape):
                    details = pytesseract.image_to_data(
                        preprocessed,
                        config=(
                            "--psm 6 "
                            "-c tessedit_char_whitelist=0123456789"),
                        output_type=pytesseract.Output.DICT)
            tokens = list(zip(details["text"], details["conf"]))
            result = evaluate_tesseract_counts(tokens, totals)
            if not should_retry_tesseract_counts(result["reason"]):
                break
    except Exception as e:
        logging.warning(f"[counts tesseract] 先行読みで例外: {e}")
        record_counts_tesseract(
            "error", attempts=attempts, context=context)
        return None
    record_counts_tesseract(
        result["reason"], min_confidence=result["min_confidence"],
        sum_match=result.get("sum_match"),
        adopt_path=result.get("adopt_path"),
        attempts=attempts,
        retry_adopted=attempts > 1 and result["values"] is not None,
        context=context)
    return result["values"]


def extract_score_with_easyocr(image):
    with timing_ocr_call("en", "counts_fixed", shape=image.shape):
        results = reader.readtext(image, detail=0)
    numbers = [re.sub(r"\D", "", text) for text in results]
    numbers = [num for num in numbers if num]
    return numbers


def _unsharp(image, sigma=3, amount=1.5):
    """アンシャープマスクでぼけを補正する。"""
    blur = cv2.GaussianBlur(image, (0, 0), sigma)
    return cv2.addWeighted(image, 1 + amount, blur, -amount, 0)


def _wiener_deblur(gray, sigma=1.5, K=0.001):
    """ガウスPSFを仮定したWienerデコンボリューション（ぼけ補正）。"""
    rows, cols = gray.shape
    y, x = np.mgrid[-rows // 2 : rows // 2, -cols // 2 : cols // 2]
    psf = np.exp(-(x**2 + y**2) / (2 * sigma**2))
    psf /= psf.sum()
    H = np.fft.fft2(np.fft.ifftshift(psf))
    G = np.fft.fft2(gray.astype(np.float64))
    F = np.conj(H) / (np.abs(H) ** 2 + K) * G
    out = np.real(np.fft.ifft2(F))
    return np.clip(out, 0, 255).astype(np.uint8)


def _read_counts_candidate(gray, median_ksize, ocr_purpose="counts_lenient_candidate"):
    """グレースケール画像から数字allowlistで判定カウント候補を読む。

    受理条件は通常経路と同じ（5つ以上の数字・PERFECT が 0 でない・
    GREAT が PERFECT の1.5倍未満）。(値リスト, 平均信頼度) か None。
    """
    denoised = cv2.medianBlur(gray, median_ksize)
    numbers = []
    confidences = []
    with timing_ocr_call("en", ocr_purpose, shape=denoised.shape):
        count_results = reader.readtext(
            denoised, detail=1, allowlist="0123456789")
    for _, text, conf in count_results:
        digits = re.sub(r"\D", "", text)
        if digits:
            numbers.append(int(digits))
            confidences.append(conf)
    if len(numbers) < 5:
        return None
    values = numbers[:5]
    if values[0] == 0 or (values[0] > 0 and values[1] >= values[0] * 1.5):
        return None
    return values, sum(confidences[:5]) / 5


def extract_counts_candidates_detailed(
        right_half, ocr_purpose="counts_lenient_candidate", totals=None):
    """判定カウント候補をレシピ名付きで返す（トレース用）。

    戻り値: [{values, confidence, source, recipe, raw_texts}]
    同じ values は信頼度の高い方を残す（従来の extract_counts_candidates
    と同じ重複除去）。

    totals（総ノーツ数集合）が渡され、候補の合計が一致したら残り
    レシピを打ち切る。選別は一致候補を最優先で採るため、残りは
    別の一致候補による confidence 上書きの可能性しか無く、fixed
    前処理ループが一致で即 break するのと同じ方針に揃える
    （v10: counts_lenient_fallback 発火17件・中央値3.9秒・採用16件で、
    7レシピ全実行がその大半を占める）。
    """
    gray = cv2.cvtColor(right_half, cv2.COLOR_BGR2GRAY)

    def recipes():
        # 前処理（unsharp / Wiener FFT 含む）は使う直前まで遅らせる。
        # 早期打ち切り時に未使用レシピの前処理まで払わないため。
        yield ("lenient:median5", gray, 5)
        yield ("lenient:median3", gray, 3)
        yield ("lenient:unsharp_median5",
               cv2.cvtColor(_unsharp(right_half), cv2.COLOR_BGR2GRAY), 5)
        yield ("lenient:wiener_median5", _wiener_deblur(gray), 5)
        # 判定数字は薄いゼロ＋明るい実数字の4桁表示。二値化の閾値を振ると
        # 薄いゼロが落ちて実数字だけ読める候補（0021->21）と、ゼロまで
        # 残る候補（0021）の両方が得られる。総ノーツ数一致で選別する前提。
        for threshold in (150, 190, 220):
            _, binary = cv2.threshold(
                gray, threshold, 255, cv2.THRESH_BINARY_INV)
            yield (f"lenient:binary{threshold}_median3", binary, 3)

    recipes_total = 7
    candidates = {}
    for recipes_run, (recipe, image, median_ksize) in enumerate(
            recipes(), start=1):
        try:
            result = _read_counts_candidate(
                image, median_ksize, ocr_purpose=ocr_purpose)
        except Exception as e:
            logging.warning(f"[lenient] 候補読み取りで例外: {e}")
            continue
        if result is None:
            continue
        values, confidence = result
        key = tuple(values)
        candidate = {
            "values": list(values),
            "confidence": confidence,
            "source": "lenient",
            "recipe": recipe,
            "raw_texts": None,
        }
        if key not in candidates or confidence > candidates[key]["confidence"]:
            candidates[key] = candidate
        if should_stop_lenient_recipes(values, totals):
            if recipes_run < recipes_total:
                record_counts_lenient_early_stop(
                    recipes_run=recipes_run,
                    recipes_total=recipes_total,
                    purpose=ocr_purpose)
            break
    return list(candidates.values())


def extract_counts_candidates(right_half):
    """複数の前処理で判定カウント候補を集める（重複は信頼度の高い方を残す）。

    低画質・ぼけ画像では前処理ごとに誤読の出方が変わるため、候補を
    複数作って総ノーツ数との一致で選別する（select_counts）。
    """
    return [
        (c["values"], c["confidence"])
        for c in extract_counts_candidates_detailed(right_half)
    ]


def select_counts(candidates, title):
    """候補から判定カウントを選ぶ。(値リスト, 平均信頼度, 総ノーツ一致) か None。

    曲名が分かっていれば、合計がその曲の総ノーツ数（いずれかの難易度）に
    一致する候補を正とする。一致する候補が無く、最も信頼度の高い候補も
    低信頼度なら、誤った数値を返すより失敗として None を返す。
    """
    if not candidates:
        return None
    if title:
        totals = set(load_total_notes_map().get(title, {}).values())
        matched = [c for c in candidates if sum(c[0]) in totals]
        if matched:
            values, confidence = max(matched, key=lambda c: c[1])
            return values, confidence, True
        values, confidence = max(candidates, key=lambda c: c[1])
        if confidence >= DEFAULT_THRESHOLDS["counts_min_confidence"]:
            # マスターデータが古い等の可能性を考え、高信頼度なら採用する
            return values, confidence, False
        logging.warning(
            f"[lenient] 総ノーツ数に一致する候補が無く棄却: {candidates}"
        )
        return None
    values, confidence = max(candidates, key=lambda c: c[1])
    return values, confidence, False


def extract_counts_lenient(right_half, title=None, trace_out=None,
                           ocr_purpose="counts_lenient_fallback"):
    """低画質・ぼけ画像向けの最終フォールバック読み取り。

    複数の前処理で候補を作り、曲名が分かれば総ノーツ数との一致で
    選別する。読めなければ None を返す。
    """
    try:
        totals = (
            set(load_total_notes_map().get(title, {}).values())
            if title else set())
        detailed = extract_counts_candidates_detailed(
            right_half, ocr_purpose=ocr_purpose, totals=totals)
        candidates = [(c["values"], c["confidence"]) for c in detailed]
        if trace_out is not None:
            trace_out.extend(detailed)
        if title:
            chosen = choose_counts(
                [(values, confidence, "lenient", None)
                 for values, confidence in candidates],
                totals,
            )
            if chosen is not None:
                values, description = chosen
                logging.info(f"[lenient] 判定カウント選別: {description} {values}")
                return values
        selected = select_counts(candidates, title)
        return selected[0] if selected else None
    except Exception as e:
        logging.warning(f"[lenient] フォールバック読み取りで例外: {e}")
        return None


def _versus_ocr_tokens(image, purpose):
    """帯OCRを1回実行し、(テキスト, confidence) の列を返す。"""
    with timing_ocr_call("en", purpose, shape=image.shape):
        results = reader.readtext(image, detail=1)
    return [(text, conf) for _bbox, text, conf in results]


def is_versus_screen(img):
    """対戦リザルト画面かどうかを上部帯の WIN/LOSE（または DRAW×2）で判定する。

    帯を幅上限まで縮小してから OCR する（全件発火するため中央値に
    効く）。縮小側で陽性にならなくても、片方だけ読めた・DRAWが
    1つだけ・類似トークンが残った場合は原寸帯で再判定し、そちらを
    採用する。見逃すと相手側の数値を返してしまうため、縮小側の
    陰性をそのまま信じるのは痕跡が何も無い場合だけに限る。
    元幅が上限以下なら縮小は起きず、同一入力の再OCRはしない。
    """
    strip = img[: int(img.shape[0] * 0.16)]
    input_h, input_w = strip.shape[:2]
    scaled_w, scaled_h = scaled_strip_size(input_w, input_h)
    resized = (scaled_w, scaled_h) != (input_w, input_h)
    input_size = [input_w, input_h]
    scaled_size = [scaled_w, scaled_h]

    scaled = None
    fallback_reason = None
    try:
        image = (
            cv2.resize(
                strip, (scaled_w, scaled_h),
                interpolation=cv2.INTER_AREA)
            if resized else strip)
        scaled = classify_versus_tokens(
            _versus_ocr_tokens(image, "versus_check"))
    except Exception as e:
        if not resized:
            logging.warning(f"対戦画面判定で例外: {e}")
            record_versus_check(
                "scaled_negative",
                fallback_reason="scaled_error",
                input_size=input_size, scaled_size=scaled_size)
            return False
        logging.warning(f"対戦画面判定（縮小帯）で例外、原寸へ: {e}")
        fallback_reason = "scaled_error"

    if scaled is not None:
        if scaled["positive"]:
            record_versus_check(
                "scaled_positive",
                input_size=input_size, scaled_size=scaled_size,
                hit_confidence=scaled["hit_confidence"])
            return True
        fallback_reason = scaled["fallback_reason"]
        if fallback_reason is None or not resized:
            record_versus_check(
                "scaled_negative",
                input_size=input_size, scaled_size=scaled_size,
                hit_confidence=scaled["hit_confidence"])
            return False

    # 安全弁: 部分検出・類似トークン・縮小側例外のときだけ原寸判定。
    try:
        original = classify_versus_tokens(
            _versus_ocr_tokens(strip, "versus_check_fallback"))
    except Exception as e:
        logging.warning(f"対戦画面判定で例外: {e}")
        record_versus_check(
            "fallback_negative",
            fallback_reason=fallback_reason,
            input_size=input_size, scaled_size=scaled_size,
            scaled_hit_confidence=(
                scaled["hit_confidence"] if scaled else None))
        return False
    record_versus_check(
        "fallback_positive" if original["positive"]
        else "fallback_negative",
        fallback_reason=fallback_reason,
        input_size=input_size, scaled_size=scaled_size,
        hit_confidence=original["hit_confidence"],
        scaled_hit_confidence=(
            scaled["hit_confidence"] if scaled else None))
    return original["positive"]


def handle_versus_screen(img, trace=None):
    """対戦リザルト画面から投稿者（左側）の結果を抽出する。

    中央の PERFECT/MISS ラベルが見つからなければ None を返す
    （対戦画面ではない可能性があるので標準経路に回す）。
    ラベルはあるが数値が読めなければ空の results を返す
    （標準経路に落とすと相手側の数値を返してしまうため）。
    """
    h, w = img.shape[:2]
    cx0, cx1 = int(w * 0.25), int(w * 0.75)
    cy0, cy1 = int(h * 0.25), int(h * 0.80)
    center = img[cy0:cy1, cx0:cx1]
    # ラベル探索は検出キャンバス上限付きで先に試す（versus 11件・
    # 中央値約7.2秒のうちラベルOCRが約3.5秒/件）。両ラベルが
    # 揃わなければ見逃しの可能性があるため従来解像度で再確認し、
    # そちらを正とする。
    with timing_ocr_call("en", "versus_labels", shape=center.shape):
        versus_results = reader.readtext(
            center, detail=1,
            canvas_size=VERSUS_LABEL_OCR_CANVAS_SIZE)
    perfect_box, miss_box = extract_versus_label_boxes(
        versus_results, cx0, cy0)
    if should_fallback_versus_labels(perfect_box, miss_box):
        with timing_ocr_call(
                "en", "versus_labels_fallback", shape=center.shape):
            versus_results = reader.readtext(center, detail=1)
        perfect_box, miss_box = extract_versus_label_boxes(
            versus_results, cx0, cy0)
    if trace is not None:
        trace.update("regions", {
            "versus_center_search": normalized_box(
                (cx0, cy0, cx1, cy1), w, h),
            "versus_perfect_label": normalized_box(perfect_box, w, h),
            "versus_miss_label": normalized_box(miss_box, w, h),
        })
    if perfect_box is None or miss_box is None:
        if trace is not None:
            trace.update("arbitration", {
                "versus_failure_reason": "label_not_found",
            })
        return None

    # 曲名テキストは画面にないため、上部中央のジャケット照合で特定する
    # （数値候補の選別に総ノーツ数を使うので先に特定する）
    song_title = None
    jacket_analysis = None
    try:
        with timing_stage("jacket_versus"):
            crop, crop_info = detect_jacket_crop_with_info(
                img,
                x_range=(0.35, 0.65),
                y_range=(0.0, 0.20),
                mask_fn=lambda r, g, b: (
                    (r > 170) & (g < 110) & (b > 200)),
            )
            jacket_analysis = analyze_song_by_jacket(
                img, crop=crop, crop_info=crop_info)
        song_title = jacket_analysis["selected"]
    except Exception as e:
        logging.warning(f"対戦画面のジャケット照合で例外: {e}")
        if trace is not None:
            trace.error("versus_jacket", e)
    if trace is not None and jacket_analysis is not None:
        trace.set("jacket", _trace_jacket(jacket_analysis, w, h))

    # ラベルの左側が投稿者の数値列
    label_w = perfect_box[2] - perfect_box[0]
    row_span = miss_box[3] - perfect_box[1]
    col_x1 = int(perfect_box[0] - label_w * 0.08)
    col_x0 = max(0, int(perfect_box[0] - label_w * 1.25))
    col_y0 = max(0, int(perfect_box[1] - row_span * 0.08))
    col_y1 = min(h, int(miss_box[3] + row_span * 0.08))
    left_col = img[col_y0:col_y1, col_x0:col_x1]
    counts_candidates = []
    values = None
    selection = "failed"
    if left_col.size:
        # lenient は7レシピ常時実行で中央値約4秒かかる（versus 11件
        # 全採用でも毎回払っている）。通常経路と同じ tesseract
        # 先行読み（合計一致＋5トークン中4つ以上が高信頼）で裏が
        # 取れた場合だけ lenient を丸ごと省略し、取れなければ従来
        # 通り lenient へ落ちる。
        totals = (
            set(load_total_notes_map().get(song_title, {}).values())
            if song_title else set())
        if totals:
            values = try_tesseract_counts(
                left_col, totals, context="versus")
            if values is not None:
                selection = "tesseract"
        if values is None:
            with timing_stage("counts_versus_lenient"):
                values = extract_counts_lenient(
                    left_col, title=song_title,
                    trace_out=(
                        counts_candidates if trace is not None else None),
                    ocr_purpose="counts_versus_lenient")
            if values is not None:
                selection = "lenient"
    if trace is not None:
        trace.update("regions", {
            "versus_counts_column": normalized_box(
                (col_x0, col_y0, col_x1, col_y1), w, h),
        })
        trace.set("players", [{
            "player": 1,
            "counts_candidates": _trace_counts_candidates(
                counts_candidates),
            "selected_counts": list(values) if values else None,
            "selection": selection,
            "counts_corrected": False,
        }])
        trace.set("master_charts", _master_charts_for_titles([song_title]))
    if values is None:
        logging.warning("対戦画面: 左列の数値を読めなかった")
        return {"results": []}
    perfect_val, great_val, good_val, bad_val, miss_val = values
    score = math.floor(perfect_val * 3 + great_val * 2 + good_val * 1)

    # 難易度も表示されないため、総ノーツ数から逆引きする
    # （レベルは認識・保存せず、表示・送信時にマスターデータから引く）
    with timing_stage("difficulty_resolve"):
        song_difficulty = derive_difficulty_by_total_notes(
            song_title, sum(values))
    if trace is not None:
        trace.set("difficulty", _difficulty_trace(
            label_candidates=[],
            label_difficulty=None,
            song_title=song_title,
            player_totals=[sum(values)],
            difficulties=[song_difficulty],
            is_multi=False,
        ))
        trace.update("arbitration", {
            "title_source": "jacket" if song_title else None,
            "jacket_title": song_title,
            "ocr_title": None,
            "final_title": song_title,
            "title_null_reason": (
                None if song_title else
                (jacket_analysis or {}).get("reason")),
        })

    logging.info(
        f"対戦画面を認識: {song_title} {song_difficulty} {values} score={score}"
    )
    return {
        "results": [
            {
                "song_difficulty": song_difficulty,
                "song_title": song_title,
                "player": 1,
                "perfect": perfect_val,
                "great": great_val,
                "good": good_val,
                "bad": bad_val,
                "miss": miss_val,
                "score": score,
            }
        ]
    }


def _levenshtein(a, b):
    """編集距離（小さい文字列用）。"""
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(
                min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb))
            )
        previous = current
    return previous[-1]


def find_label_boxes_fuzzy(img):
    """ぼけ画像向けに PERFECT/MISS ラベル位置を曖昧一致で探す。

    img は 1800x1080 リサイズ済み画像。左60%×ラベル帯（高さ
    38〜92%）を素の画像で OCR し、両ラベルとも完全一致で妥当な組が
    取れたらアンシャープ側を省略する。取れなければアンシャープ画像
    でも OCR し、編集距離2以内のトークンを候補に加える。
    (perfect_box, miss_box) か None を返す。box は元画像座標の
    (x0, y0, x1, y1)。
    """
    h, w = img.shape[:2]
    y0, y1 = label_band_bounds(h)
    left = img[y0:y1, : int(w * 0.6)]
    perfect_candidates = []
    miss_candidates = []
    searches = 0
    early_exit = False
    pair = None
    for image in (left, None):
        if image is None:
            # 2回目はアンシャープ画像。素の画像で完全一致の組が
            # 取れていれば距離はこれ以上良くならないので省略する。
            if should_skip_unsharp(pair):
                early_exit = True
                break
            image = _unsharp(left)
        searches += 1
        with timing_ocr_call(
                "en", "blur_label_search", shape=image.shape):
            # 検出キャンバスだけ上限を付け、既定拡大（1620幅）の
            # ピクセル数を削る。根拠は ocr_speedup の定数コメント。
            blur_results = reader.readtext(
                image, detail=1,
                canvas_size=BLUR_LABEL_OCR_CANVAS_SIZE)
        for bbox, text, conf in blur_results:
            letters = re.sub(r"[^A-Z]", "", text.upper())
            if len(letters) < 4:
                continue
            xs = [p[0] for p in bbox]
            ys = [p[1] + y0 for p in bbox]
            box = (min(xs), min(ys), max(xs), max(ys))
            if box[0] > w * 0.5:
                continue
            d_perfect = _levenshtein(letters, "PERFECT")
            if d_perfect <= 2:
                perfect_candidates.append((d_perfect, -conf, box))
            d_miss = _levenshtein(letters, "MISS")
            if d_miss <= 2:
                miss_candidates.append((d_miss, -conf, box))
        pair = select_fuzzy_label_pair(
            perfect_candidates, miss_candidates, w, h)
    record_blur_label_search(searches=searches, early_exit=early_exit)
    if pair is None:
        return None
    return pair[0], pair[1]


def handle_blur_fallback(img, song_title, trace=None, title_resolver=None):
    """ラベル領域が検出できなかった画像向けの最終フォールバック。

    ぼけで Tesseract が PERFECT/MISS を見つけられない場合に、曖昧一致で
    ラベル位置を推定し、候補読み取り＋総ノーツ数選別で数値を確定する。
    img は 1800x1080 リサイズ済み画像。結果 dict か None を返す。

    title_resolver は、ラベルが見つかって判定数選別に曲名が要る
    場合だけ呼ぶ遅延解決（portrait帯OCRの後回し用）。ラベルが
    見つからなければ呼ばないので、結果が空になる画像で曲名探索の
    コストを払わない。
    """
    found = find_label_boxes_fuzzy(img)
    if found is None:
        if trace is not None:
            trace.update("arbitration", {
                "blur_fallback_failure_reason": "label_not_found",
            })
        return None
    perfect_box, miss_box = found
    if trace is not None:
        trace.update("regions", {
            "blur_perfect_label": normalized_box(
                perfect_box, img.shape[1], img.shape[0]),
            "blur_miss_label": normalized_box(
                miss_box, img.shape[1], img.shape[0]),
        })
    base_length = miss_box[3] - perfect_box[1]
    square_width = int(base_length * 1.3)
    square_height = int(base_length * 1.2)
    x_label = max(0, int(perfect_box[0] - base_length * 0.1))
    y_label = max(0, int(perfect_box[1] - base_length * 0.1))
    crop = img[y_label : y_label + square_height, x_label : x_label + square_width]
    if crop.size == 0:
        return None
    if title_resolver is not None:
        song_title = title_resolver(song_title)
    right_half = crop[:, crop.shape[1] // 2 :]
    with timing_stage("counts_blur_fallback"):
        detailed_candidates = extract_counts_candidates_detailed(
            right_half, ocr_purpose="counts_blur_fallback",
            totals=(
                set(load_total_notes_map().get(song_title, {}).values())
                if song_title else set()))
        selected = select_counts(
            [(c["values"], c["confidence"])
             for c in detailed_candidates],
            song_title)
    if trace is not None:
        trace.set("players", [{
            "player": 1,
            "region": normalized_xywh(
                (x_label, y_label, square_width, square_height),
                img.shape[1], img.shape[0]),
            "counts_candidates": _trace_counts_candidates(
                detailed_candidates),
            "selected_counts": (
                list(selected[0]) if selected else None),
            "selection": "blur_lenient" if selected else "failed",
            "counts_corrected": False,
        }])
    if selected is None:
        return None
    values, confidence, total_matched = selected
    if not total_matched and confidence < DEFAULT_THRESHOLDS["counts_min_confidence"]:
        # 総ノーツ数で裏が取れず信頼度も低い読みは採用しない
        logging.warning(
            f"ぼけフォールバック: 裏付け不足のため棄却 {values} conf={confidence:.2f}"
        )
        return None
    perfect_val, great_val, good_val, bad_val, miss_val = values
    score = math.floor(perfect_val * 3 + great_val * 2 + good_val * 1)
    # 難易度は総ノーツ数から逆引きする（レベルは出さない）
    with timing_stage("difficulty_resolve"):
        song_difficulty = derive_difficulty_by_total_notes(
            song_title, sum(values))
    if trace is not None:
        trace.set("difficulty", _difficulty_trace(
            label_candidates=[],
            label_difficulty=None,
            song_title=song_title,
            player_totals=[sum(values)],
            difficulties=[song_difficulty],
            is_multi=False,
        ))
    logging.info(
        f"ぼけフォールバックで認識: {song_title} {song_difficulty} {values} score={score}"
    )
    return {
        "results": [
            {
                "song_difficulty": song_difficulty,
                "song_title": song_title,
                "player": 1,
                "perfect": perfect_val,
                "great": great_val,
                "good": good_val,
                "bad": bad_val,
                "miss": miss_val,
                "score": score,
            }
        ]
    }


def draw_labels(image, perfect_positions, miss_positions, labels=None):
    labeled_image = image.copy()
    for idx, (perfect_pos, miss_pos) in enumerate(
        zip(perfect_positions, miss_positions)
    ):
        _, y_perfect, _, h_perfect = perfect_pos
        _, y_miss, _, h_miss = miss_pos
        base_length = (y_miss + h_miss) - y_perfect
        square_width = int(base_length * 1.3)
        square_height = int(base_length * 1.2)
        x_perfect, y_perfect, _, _ = perfect_pos
        x_label = max(0, x_perfect - int(base_length * 0.1))
        y_label = max(0, y_perfect - int(base_length * 0.1))
        cv2.rectangle(
            labeled_image,
            (x_label, y_label),
            (x_label + square_width, y_label + square_height),
            (0, 255, 0),
            2,
        )
        label_text = labels[idx] if labels and idx < len(labels) else f"{idx + 1}"
        cv2.putText(
            labeled_image,
            label_text,
            (x_label + 5, y_label + 25),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.8,
            (0, 0, 255),
            2,
        )
    return labeled_image


def get_easyocr_reader():
    # 起動時に生成した共有 Reader（en）を返す。
    # リクエスト毎に Reader を生成するとモデルの読み込みが毎回走って
    # 遅くなるため、生成は起動時の1回だけにする。
    return reader


_reader_jp_en = None
_reader_jp_en_lock = threading.Lock()


def get_jp_en_reader():
    # ja/en Reader の共有インスタンスを返す（初回だけ遅延生成）。
    global _reader_jp_en
    if _reader_jp_en is None:
        with _reader_jp_en_lock:
            if _reader_jp_en is None:
                _reader_jp_en = easyocr.Reader(["ja", "en"], gpu=False)
    return _reader_jp_en



def _trace_jacket(analysis, width, height):
    """ジャケット解析結果をトレース形式へ整える。"""
    if not analysis:
        return {}
    crop = dict(analysis.get("crop") or {})
    for key in ("search_box", "bbox", "frame_bbox"):
        if crop.get(key):
            crop[key] = normalized_box(crop[key], width, height)
    return {
        "selected": analysis.get("selected"),
        "reason": analysis.get("reason"),
        "phash": analysis.get("phash"),
        "candidates": analysis.get("candidates") or [],
        "candidate_total": analysis.get("candidate_total"),
        "reference_count": analysis.get("reference_count"),
        "truncated": bool(analysis.get("truncated")),
        "thresholds": analysis.get("thresholds"),
        "crop": crop,
    }


def _trace_title_fallback(fallback_trace, width, height):
    """広域フォールバックのトレース座標を正規化する。

    OCRトークン本文やプレイヤー名は含めない。候補曲名は通常の
    jacket/title トレースと同じく、再評価に必要な範囲で残す。
    """
    if not fallback_trace:
        return {"executed": False}
    traced = dict(fallback_trace)
    jacket = traced.get("jacket")
    if isinstance(jacket, dict):
        jacket = dict(jacket)
        windows = []
        for window in jacket.get("search_windows") or []:
            item = dict(window)
            for key in ("search_box", "frame_bbox", "bbox"):
                if item.get(key):
                    item[key] = normalized_box(item[key], width, height)
            windows.append(item)
        jacket["search_windows"] = windows
        traced["jacket"] = jacket
    ocr = traced.get("ocr")
    if isinstance(ocr, dict):
        ocr = dict(ocr)
        if ocr.get("search_box"):
            ocr["search_box"] = normalized_box(
                ocr["search_box"], width, height)
        traced["ocr"] = ocr
    portrait = traced.get("portrait")
    if isinstance(portrait, dict):
        portrait = dict(portrait)
        bands = []
        for band in portrait.get("bands") or []:
            item = dict(band)
            if item.get("search_box"):
                item["search_box"] = normalized_box(
                    item["search_box"], width, height)
            bands.append(item)
        portrait["bands"] = bands
        traced["portrait"] = portrait
    return traced


def _master_charts_for_titles(titles):
    """候補曲名の総ノーツ数表だけをトレースへ入れる。"""
    total_map = load_total_notes_map()
    charts = {}
    for title in titles or []:
        if title and title in total_map:
            charts[title] = dict(total_map[title])
    return charts


def _difficulty_trace(*, label_candidates, label_difficulty, song_title,
                      player_totals, difficulties, is_multi):
    """難易度ラベル候補と総ノーツ数逆引き候補をトレース形式にする。"""
    chart = load_total_notes_map().get(song_title, {}) if song_title else {}
    players = []
    for index, (total, selected) in enumerate(
            zip(player_totals, difficulties), start=1):
        reverse_candidates = [
            {"difficulty": difficulty, "total_notes": notes}
            for difficulty, notes in sorted(chart.items())
            if total and notes == total
        ]
        if selected:
            reason = (
                "label" if (not is_multi and label_difficulty == selected)
                else "total_notes_reverse_lookup")
        elif not song_title:
            reason = "title_null"
        elif not total:
            reason = "counts_missing_or_zero"
        elif len(reverse_candidates) > 1:
            reason = "reverse_lookup_ambiguous"
        elif not chart:
            reason = "master_chart_missing"
        else:
            reason = "total_notes_not_in_chart"
        players.append({
            "player": index,
            "total_notes": total,
            "reverse_lookup_candidates": reverse_candidates,
            "selected": selected,
            "reason": reason,
        })
    return {
        "label_candidates": label_candidates or [],
        "label_difficulty": label_difficulty,
        "is_multi": bool(is_multi),
        "players": players,
    }


def _trace_counts_candidates(candidates):
    """判定数候補を上限付きでトレース形式にする。"""
    traced = []
    for candidate in list(candidates or [])[
            :MAX_COUNTS_CANDIDATES_PER_PLAYER]:
        if isinstance(candidate, dict):
            values = list(candidate.get("values") or [])
            traced.append({
                "values": values,
                "total": sum(values) if values else None,
                "confidence": candidate.get("confidence"),
                "source": candidate.get("source"),
                "recipe": candidate.get("recipe"),
                "raw_texts": candidate.get("raw_texts"),
                "generation_phase": candidate.get(
                    "generation_phase", "lenient"),
            })
        else:
            values = list(candidate[0])
            traced.append({
                "values": values,
                "total": sum(values),
                "confidence": candidate[1] if len(candidate) > 1 else None,
                "source": candidate[2] if len(candidate) > 2 else None,
                "recipe": candidate[2] if len(candidate) > 2 else None,
                "raw_texts": candidate[3] if len(candidate) > 3 else None,
                "generation_phase": "fixed",
            })
    return traced


def _detect_chart_marker(img, collector):
    """創作譜面マーカーを原画像で1回だけ判定し trace へ残す。

    通常・versus・blur fallback・multi の全経路で同じ判定を
    応答へ付けるため、経路分岐前に原画像（切り抜き・リサイズ前）
    で判定する。失敗しても unknown として通常認識を続ける。
    """
    try:
        if collector is not None:
            with collector.stage("chart_marker"):
                marker = detect_chart_marker(img)
        else:
            marker = detect_chart_marker(img)
    except Exception as e:
        logging.warning(f"創作譜面マーカー検知で例外: {e}")
        if collector is not None:
            collector.error("chart_marker", e)
        marker = dict(UNKNOWN_MARKER)
    if collector is not None:
        try:
            collector.set("chart_type", marker_trace(marker))
        except Exception as e:
            logging.warning(f"chart_type trace 記録に失敗: {e}")
    return marker


def _attach_trace(response, trace, results, *, screen_type=None,
                  arbitration=None, layout=None, player_count=None):
    """応答 dict へトレースを付ける。失敗しても最終結果は落とさない。"""
    if trace is None:
        return response
    try:
        response["trace"] = trace.finalize(
            results, screen_type=screen_type, arbitration=arbitration,
            layout=layout, player_count=player_count)
    except Exception as e:
        logging.warning(f"トレース生成に失敗: {e}")
        response["trace_error"] = {
            "code": "trace_generation_failed",
            "type": type(e).__name__,
        }
    return response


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


def _ocr_process(img, debug, trace=False, image_sha256=None,
                 queue_wait_ms=None, image_decode_ms=None):
    """OCR 本体。優先キューの実行枠の中で呼ばれる。

    trace=True は運用者キー＋OCR_ALLOW_TRACE=1 のときだけ endpoint が
    渡す。トレース生成は最終結果を変えず、失敗しても通常応答を返す。
    計測 collector は trace 有効時だけ作り、contextvar 経由で下位の
    OCR 呼び出しにも紐付ける（公開経路では計測自体を行わない）。
    """
    original_h, original_w = img.shape[:2]
    collector = None
    trace_init_error = None
    if trace:
        try:
            collector = TraceCollector(
                image_sha256=image_sha256,
                width=original_w,
                height=original_h,
                config_extra={
                    "fixed_preprocess_params": FIXED_PREPROCESS_PARAMS,
                },
                assets_dir=os.environ.get(
                    "RESULT_CALC_ASSETS_DIR", "/app/assets"),
            )
            collector.set_request_timing(
                queue_wait_ms=queue_wait_ms,
                image_decode_ms=image_decode_ms)
        except Exception as e:
            logging.warning(f"トレース初期化に失敗: {e}")
            trace_init_error = {
                "code": "trace_generation_failed",
                "type": type(e).__name__,
            }
            collector = None
    with timing_collector_context(collector):
        return _ocr_process_inner(
            img, debug, collector, trace_init_error)


def _ocr_process_inner(img, debug, collector, trace_init_error):
    original_h, original_w = img.shape[:2]
    original_img = img
    # 創作譜面マーカー（難易度ピル内ロゴ＋下部バー）。全応答経路で
    # 同じ判定を使うため分岐前に原画像で判定する。検知失敗は
    # unknown になるだけで曲名・難易度・判定数の経路は変えない。
    chart_marker = _detect_chart_marker(original_img, collector)
    # 対戦リザルト画面（WIN/LOSE ヘッダー）は専用経路で処理する。
    # 標準経路に流すと相手側の数値を投稿者のものとして返してしまう。
    versus = False
    if collector is not None:
        with collector.stage("versus_screen_check"):
            versus = is_versus_screen(img)
    else:
        versus = is_versus_screen(img)
    if versus:
        try:
            if collector is not None:
                with collector.stage("versus_screen"):
                    versus_result = handle_versus_screen(
                        img, trace=collector)
            else:
                versus_result = handle_versus_screen(img)
        except Exception as e:
            logging.warning(f"対戦画面処理で例外: {e}")
            if collector is not None:
                collector.error("versus_screen", e)
            versus_result = {"results": []}
        if versus_result is not None:
            versus_result["api_version"] = API_VERSION
            apply_chart_type(versus_result, chart_marker)
            _attach_trace(
                versus_result, collector,
                versus_result.get("results") or [],
                screen_type="versus", layout="versus",
                player_count=len(versus_result.get("results") or []))
            if trace_init_error:
                versus_result["trace_error"] = trace_init_error
            return jsonify(versus_result)
    # ジャケット照合（曲名の最優先ソース。失敗しても OCR にフォールバック）
    jacket_title = None
    jacket_analysis = None
    try:
        if collector is not None:
            with collector.stage("jacket"):
                jacket_analysis = analyze_song_by_jacket(img)
        else:
            jacket_analysis = analyze_song_by_jacket(img)
        jacket_title = jacket_analysis["selected"]
        if collector is not None:
            collector.set("jacket", _trace_jacket(
                jacket_analysis, original_w, original_h))
    except Exception as e:
        logging.warning(f"ジャケット照合で例外: {e}")
        if collector is not None:
            collector.error("jacket", e)

    song_h, song_w = img.shape[:2]
    song_1left = img[:, : song_w // 2]
    song_2h_left = song_1left.shape[0]
    song_3top_block = song_1left[: song_2h_left // 6, :]
    song_block_initial_box = (
        0, 0, song_3top_block.shape[1], song_3top_block.shape[0])
    song_4h_top_block = song_3top_block.shape[0]
    song_5top_under_block = song_3top_block[song_4h_top_block // 2 :, :]
    song_block_x_offset = 0

    labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]
    reader = get_easyocr_reader()

    def _read_song_block_labels():
        # 難易度ラベルは EasyOCR en で読む。tesseract 先行（#172）は
        # 採用率ほぼ0で overhead だけ乗ったため撤去した（v8実測:
        # 呼び出し約2回/件、中央値533ms→638ms）。
        # 戻り値は (ラベル, x_left, confidence 0-1, 下半分座標の box)。
        with timing_ocr_call(
                "en", "song_block_label",
                shape=song_5top_under_block.shape):
            results = reader.readtext(song_5top_under_block)
        entries = []
        for bbox, text, conf in results:
            text_up = text.upper()
            if text_up in labels:
                # bbox = [ [x1,y1], [x2,y2], [x3,y3], [x4,y4] ]
                xs = [p[0] for p in bbox]
                ys = [p[1] for p in bbox]
                entries.append((
                    text_up, min(xs), conf,
                    (min(xs), min(ys), max(xs), max(ys))))
        return entries

    def _lower_label_candidate(text_up, conf, box):
        x0, y0, x1, y1 = box
        return {
            "difficulty": text_up,
            "confidence": conf,
            "source": "song_block_lower_half",
            "box": normalized_box(
                (x0, y0 + song_4h_top_block // 2,
                 x1, y1 + song_4h_top_block // 2),
                original_w, original_h),
        }

    # ジャケット very strong でなく枠位置が信頼できる場合は、曲
    # ブロックの切り抜きを枠右端で代替して下半分ラベルOCRを省略
    # する（全文OCRで難易度ラベルを落とした場合だけ後段で
    # フォールバックする）。very strong・portrait・枠不明では
    # 従来通りラベルOCRを実行する。
    frame_crop_start = jacket_frame_song_block_crop_start(
        jacket_title=jacket_title,
        jacket_candidates=(
            jacket_analysis["candidates"] if jacket_analysis else []),
        jacket_crop_info=(
            jacket_analysis.get("crop") if jacket_analysis else None),
        image_width=original_w,
        image_height=original_h,
        is_portrait=is_portrait_image(original_img),
    )
    if frame_crop_start is not None:
        label_entries = []
        song_block_x_offset = frame_crop_start
        song_3top_block = song_3top_block[:, frame_crop_start:]
        if collector is not None:
            # 省略した事実だけを残す。曲名・OCR本文は記録しない。
            collector.flag(
                "song_block_label_ocr_skip_jacket_frame",
                executed=True, adopted=True)
    elif collector is not None:
        with collector.stage("song_block_label_ocr"):
            label_entries = _read_song_block_labels()
    else:
        label_entries = _read_song_block_labels()

    found = []
    # 下半分ラベル候補は全文OCR省略の判定と、省略時の難易度確定に
    # 使うため trace 有効時以外も作る。ただし difficulty_label_
    # candidates（trace記録と通常時の難易度選択用）は従来通り
    # trace 有効時だけにし、通常経路の挙動は変えない。
    lower_label_candidates = []
    for text_up, x_left, conf, box in label_entries:
        found.append((text_up, x_left, conf))
        lower_label_candidates.append(
            _lower_label_candidate(text_up, conf, box))
    difficulty_label_candidates = (
        list(lower_label_candidates) if collector is not None else [])

    # 最も確度の高いラベルを取る
    if found:
        found.sort(key=lambda x: x[2], reverse=True)
        label, x_local, conf = found[0]

        # song_5top_under_block の原点が song_3top_block 由来であることを反映
        # song_3top_block は song_1left の [0 : song_2h_left//6, :]
        # song_1left は img の [:, :song_w//2]
        x_global = x_local - 50  # 左半分の中での X → 元画像でも同じ

        # x_local を基準に song_3top_block を右端まで切り抜く
        # （負の x_global は従来通り Python slice の意味を保つ）
        slice_start, _slice_stop, _slice_step = slice(
            x_global, None).indices(song_3top_block.shape[1])
        song_block_x_offset = slice_start
        song_3top_block = song_3top_block[:, x_global:]

    # ジャケットが very strong 帯（distance<=6 かつ margin>=12）では
    # 仲裁で曲名OCRの強弱によらずジャケットが勝ち、最終曲名は
    # 変わらない。下半分ラベル候補から難易度も一意に決まる
    # 非portrait の場合だけ、曲ブロック全文OCRを省略する。
    # 省略時は results_full=[] となり、other_texts 空・
    # title_analysis/ocr_title は None、仲裁は single_source で
    # ジャケット選択、曲名があるため広域フォールバックも発火しない。
    skip_song_block_ocr = should_skip_song_block_ocr(
        jacket_title=jacket_title,
        jacket_candidates=(
            jacket_analysis["candidates"] if jacket_analysis else []),
        is_portrait=is_portrait_image(original_img),
        label_difficulty=select_label_difficulty(
            None, lower_label_candidates),
    )
    if skip_song_block_ocr:
        results_full = []
        logging.info(
            "ジャケット照合がvery strongのため曲ブロック全文OCRを省略")
        if collector is not None:
            # 省略した事実だけを残す。曲名・OCR本文は記録しない。
            collector.flag(
                "song_block_ocr_skip_jacket_very_strong",
                executed=True, adopted=True)
    else:
        # 日本語 + 英語モードで song_3top_block を OCR し、難易度ラベルと
        # 曲名を抽出する（レベル数字は認識しない。レベルは表示・送信時に
        # マスターデータから引く）
        reader_jp_en = get_jp_en_reader()
        if collector is not None:
            with collector.stage("song_block_ocr"):
                with timing_ocr_call(
                        "jp_en", "song_block_title",
                        shape=song_3top_block.shape):
                    results_full = reader_jp_en.readtext(song_3top_block)
        else:
            results_full = reader_jp_en.readtext(song_3top_block)

    target_labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]

    difficulty_info = None
    other_texts = []
    song_block_tokens = []

    for bbox, text, conf in results_full:
        y_center = sum(p[1] for p in bbox) / 4
        text_up = text.upper()
        if collector is not None:
            # 曲情報ブロック内のトークンだけを残す。プレイヤー名領域は
            # ここには含めない。長すぎる文字列は切り捨てを明示する。
            token_text = str(text)[:MAX_TOKEN_TEXT_LENGTH]
            xs = [p[0] + song_block_x_offset for p in bbox]
            ys = [p[1] for p in bbox]
            song_block_tokens.append({
                "text": token_text,
                "confidence": conf,
                "box": normalized_box(
                    (min(xs), min(ys), max(xs), max(ys)),
                    original_w, original_h),
                "truncated": len(str(text)) > MAX_TOKEN_TEXT_LENGTH,
            })

        if text_up in target_labels:
            difficulty_info = (text_up, y_center, bbox)
            if collector is not None:
                xs = [p[0] + song_block_x_offset for p in bbox]
                ys = [p[1] for p in bbox]
                difficulty_label_candidates.append({
                    "difficulty": text_up,
                    "confidence": conf,
                    "source": "song_block_full",
                    "box": normalized_box(
                        (min(xs), min(ys), max(xs), max(ys)),
                        original_w, original_h),
                })
        elif not re.fullmatch(r"\d+(\.\d+)?", text.strip()):
            # 数字だけのテキスト（レベル表示等）は曲名候補から外す
            other_texts.append((text.strip(), y_center, bbox))

    # 画面上部の難易度ラベル。1人リザルトではこれを優先するが、マルチでは
    # 誰の難易度か分からないので使わず、プレイヤーごとに総ノーツ数で
    # 逆引きする（判定読み取り後の resolve_difficulties で確定）。
    label_difficulty = None
    song_title = None
    target = None

    # 枠切り抜きで下半分ラベルOCRを省略した場合、全文OCRで難易度
    # ラベルを落としたときだけラベルOCRへフォールバックして候補を
    # 補う（難易度の救済経路は従来通り残す）。
    label_fallback_candidates = []
    if frame_crop_start is not None and difficulty_info is None:
        if collector is not None:
            with collector.stage("song_block_label_ocr"):
                fallback_entries = _read_song_block_labels()
        else:
            fallback_entries = _read_song_block_labels()
        label_fallback_candidates = [
            _lower_label_candidate(text_up, conf, box)
            for text_up, _x_left, conf, box in fallback_entries
        ]
        lower_label_candidates.extend(label_fallback_candidates)
        if collector is not None:
            difficulty_label_candidates.extend(label_fallback_candidates)
            collector.flag(
                "song_block_label_ocr_fallback_after_frame_crop",
                executed=True,
                adopted=bool(label_fallback_candidates))

    # 全文OCRでラベルを落としても、下半分OCRの候補が一意に強ければ使う。
    # マルチでは resolve_difficulties がラベルを使わないため影響しない。
    # 全文OCR省略時は difficulty_info が無いので下半分候補を直接渡す
    # （trace無効時は difficulty_label_candidates が空のため）。
    # フォールバック候補は trace 無効時も難易度選択に使う（trace
    # 有効時は difficulty_label_candidates 側へ入っている）。
    label_difficulty = select_label_difficulty(
        difficulty_info[0] if difficulty_info else None,
        lower_label_candidates if skip_song_block_ocr
        else difficulty_label_candidates + (
            [] if collector is not None else label_fallback_candidates),
    )
    if difficulty_info:
        _, diff_y, _ = difficulty_info

        # 曲名候補は難易度と最も y が遠いもの
        if other_texts:
            other_texts.sort(key=lambda x: abs(x[1] - diff_y), reverse=True)
            target = other_texts[0][0]

    else:
        label, x_local, x_global = None, None, None
        # 難易度ラベルが読めなくても、曲名だけでも判定を試みる
        if other_texts:
            target = max(other_texts, key=lambda x: len(x[0]))[0]

    # 曲名判定（ユニークフレーズ → 読み → Levenshtein 閾値付き）
    title_analysis = None
    if other_texts:
        if collector is not None:
            with collector.stage("title_match"):
                title_analysis = analyze_song_title(
                    target, [t for (t, _, _) in other_texts])
        else:
            title_analysis = analyze_song_title(
                target, [t for (t, _, _) in other_texts])
        song_title = title_analysis["selected"]
    ocr_title = song_title

    # 通常singleの競合だけ共同仲裁する。portrait追加フォールバックと
    # multi広域条件は変えない（multi確定時は従来優先へ戻す）。
    # medleyはcalc側でsingleと区別できないため同じ扱い。
    primary_arbitration = None
    if not is_portrait_image(original_img):
        _arb_started = (
            collector.begin_stage("title_arbitration")
            if collector is not None else None)
        primary_arbitration = arbitrate_title_candidates(
            jacket_title=jacket_title,
            jacket_candidates=(
                jacket_analysis["candidates"] if jacket_analysis else []),
            ocr_title=ocr_title,
            ocr_reason=(
                title_analysis["reason"] if title_analysis else None),
            ocr_candidates=(
                title_analysis["candidates"] if title_analysis else []),
        )
        song_title = primary_arbitration["selected"]
        if collector is not None:
            collector.end_stage("title_arbitration", _arb_started)
    elif jacket_title:
        song_title = jacket_title

    # Phase 3: 通常経路で曲名が取れなかった場合だけ、上部帯を
    # 広く探す。曲名が取れている画像の結果・仲裁・処理時間は変えない。
    # 誤判定の上書きもしない。multi かどうかはラベル領域検出後に
    # 分かるため、広域ジャケットの最終仲裁もその時点で確定する。
    primary_title_analysis = title_analysis

    def _run_title_fallback():
        return run_title_wide_fallback(
            img,
            analyze_jacket=analyze_song_by_jacket,
            analyze_title=analyze_song_title,
            reader_factory=get_jp_en_reader,
            existing_label_difficulty=label_difficulty,
            existing_title_analysis=primary_title_analysis,
        )

    arbitration_conflict = bool(
        primary_arbitration and primary_arbitration.get("conflict"))
    try:
        if arbitration_conflict:
            # 競合でnullに倒した場合は広域探索で蒸し返さない。
            title_fallback = {
                "executed": False,
                "reason": "arbitration_conflict",
                "selected": song_title,
                "jacket_title": jacket_title,
                "ocr_title": ocr_title,
                "jacket_analysis": None,
                "title_analysis": None,
                "label_difficulty": label_difficulty,
                "difficulty_label_candidates": [],
                "trace": {"executed": False,
                          "reason": "arbitration_conflict"},
            }
        elif collector is not None and not song_title:
            with collector.stage("title_wide_fallback"):
                title_fallback = maybe_run_title_fallback(
                    song_title, _run_title_fallback)
        else:
            title_fallback = maybe_run_title_fallback(
                song_title, _run_title_fallback)
    except Exception as e:
        logging.warning(f"曲名広域フォールバックで例外: {e}")
        if collector is not None:
            collector.error("title_wide_fallback", e)
        title_fallback = {
            "executed": True,
            "reason": "primary_title_null",
            "selected": None,
            "jacket_title": None,
            "ocr_title": None,
            "jacket_analysis": None,
            "title_analysis": None,
            "label_difficulty": label_difficulty,
            "difficulty_label_candidates": [],
            "trace": {
                "executed": True,
                "reason": "primary_title_null",
                "errors": [{
                    "stage": "title_wide_fallback",
                    "type": type(e).__name__,
                }],
            },
        }

    if title_fallback.get("executed"):
        if title_fallback.get("jacket_analysis") is not None:
            jacket_analysis = title_fallback["jacket_analysis"]
            jacket_title = title_fallback.get("jacket_title")
        if title_fallback.get("title_analysis") is not None:
            title_analysis = title_fallback["title_analysis"]
            ocr_title = title_fallback.get("ocr_title")
        if not label_difficulty:
            label_difficulty = title_fallback.get("label_difficulty")
        for candidate in title_fallback.get(
                "difficulty_label_candidates") or []:
            item = dict(candidate)
            if item.get("box"):
                item["box"] = normalized_box(
                    item["box"], original_w, original_h)
            difficulty_label_candidates.append(item)
        song_title = jacket_title or ocr_title
        if collector is not None:
            ocr_trace = (
                (title_fallback.get("trace") or {}).get("ocr") or {})
            if ocr_trace.get("search_box"):
                collector.update("regions", {
                    "wide_title_ocr": normalized_box(
                        ocr_trace["search_box"], original_w, original_h),
                })

    if collector is not None:
        song_block_box = (
            song_block_x_offset, 0,
            song_block_x_offset + song_3top_block.shape[1],
            song_3top_block.shape[0])
        collector.update("regions", {
            "song_block_initial": normalized_box(
                song_block_initial_box, original_w, original_h),
            "song_block": normalized_box(
                song_block_box, original_w, original_h),
        })
        capped_tokens = collector.cap(
            "song_block_tokens", song_block_tokens, MAX_OCR_TOKENS)

    # 画像のアスペクト比を調整して中央切り抜き
    _resize_started = (
        collector.begin_stage("image_normalize_resize")
        if collector is not None else None)
    h, w = img.shape[:2]
    center_crop_box = [0, 0, w, h]
    target_w = int(5 / 3 * h)
    target_h = int(3 / 5 * w)
    if w > target_w:
        # 幅が広すぎる場合、中央から target_w の幅で切り抜き
        x_start = (w - target_w) // 2
        img = img[:, x_start : x_start + target_w]
        center_crop_box[0] = x_start
        center_crop_box[2] = x_start + target_w
        w = target_w
    if h > target_h:
        # 高さが高すぎる場合、中央から target_h の高さで切り抜き
        y_start = (h - target_h) // 2
        img = img[y_start : y_start + target_h, :]
        center_crop_box[1] = y_start
        center_crop_box[3] = y_start + target_h
        h = target_h
    if collector is not None:
        collector.update("regions", {
            "center_crop": normalized_box(
                tuple(center_crop_box), original_w, original_h),
            "normalized_size": [1800, 1080],
        })
    # 1800x1080にリサイズ
    img = cv2.resize(img, (1800, 1080), interpolation=cv2.INTER_AREA)
    processed_img = img.copy()
    if collector is not None:
        collector.end_stage("image_normalize_resize", _resize_started)
    label_regions = []
    logging.info("perfect/miss 抽出処理開始")
    label_detection_started = (
        collector.begin_stage("label_detection")
        if collector is not None else None)
    all_perfect_positions, all_miss_positions = (
        extract_all_label_positions(processed_img))
    # マルチなのに5人分に満たない場合、切断プレイヤーの薄いラベルを
    # tesseract が落とした可能性があるため EasyOCR で補完する
    # （切断者がカードから消えるのを防ぐ）
    label_pairs = pair_label_positions(
        all_perfect_positions, all_miss_positions)
    if 2 <= len(label_pairs) < 5:
        try:
            if collector is not None:
                with collector.stage("label_detection_easyocr_supplement"):
                    extra_perfect, extra_miss = (
                        detect_label_positions_easyocr(img))
            else:
                extra_perfect, extra_miss = (
                    detect_label_positions_easyocr(img))
            if collector is not None:
                collector.flag(
                    "label_easyocr_supplement", executed=True,
                    adopted=False)
            merged_perfect = merge_label_positions(
                all_perfect_positions, extra_perfect)
            merged_miss = merge_label_positions(
                all_miss_positions, extra_miss)
            supplemented = pair_label_positions(merged_perfect, merged_miss)
            if len(supplemented) > len(label_pairs):
                if collector is not None:
                    collector.flag(
                        "label_easyocr_supplement", executed=True,
                        adopted=True)
                logging.info(
                    f"ラベル領域を EasyOCR で補完: "
                    f"{len(label_pairs)} -> {len(supplemented)}")
                all_perfect_positions = merged_perfect
                all_miss_positions = merged_miss
                label_pairs = supplemented
        except Exception as e:
            logging.warning(f"ラベル領域の補完に失敗: {e}")
    # 名前切り抜きに PERFECT/MISS の位置が要るので、領域と対で保持する
    region_entries = []
    for perfect_pos, miss_pos in label_pairs:
        x_perfect, y_perfect, _, _ = perfect_pos
        _, y_miss, _, h_miss = miss_pos
        base_length = (y_miss + h_miss) - y_perfect
        square_width = int(base_length * 1.3)
        square_height = int(base_length * 1.2)
        x_label = max(0, x_perfect - int(base_length * 0.1))
        y_label = max(0, y_perfect - int(base_length * 0.1))
        region_entries.append(
            ((x_label, y_label, square_width, square_height),
             perfect_pos, miss_pos))
    region_entries.sort(key=lambda e: e[0][0])
    label_regions = [e[0] for e in region_entries]
    if collector is not None:
        collector.end_stage("label_detection", label_detection_started)
        collector.update("regions", {
            "perfect_labels": [
                normalized_xywh(pos, 1800, 1080)
                for pos in all_perfect_positions],
            "miss_labels": [
                normalized_xywh(pos, 1800, 1080)
                for pos in all_miss_positions],
            "player_regions": [
                normalized_xywh(region, 1800, 1080)
                for region in label_regions],
            "label_pair_count": len(label_pairs),
            "label_detection_failure_reason": (
                None if label_regions else "no_label_regions"),
        })
    logging.info(
        f"抽出された perfect/miss の数: {len(all_perfect_positions)} / {len(all_miss_positions)}"
    )
    logging.info(f"生成されたラベル領域数: {len(label_regions)}")
    if not label_regions:
        logging.warning("ラベル領域が 0 件だったためスコア認識処理をスキップします")
    all_player_scores = []
    single_counts_pool = []
    single_counts_corrected = False
    player_number = 1
    summary_lines = []
    trace_players = []

    # 前処理パラメータは固定リストを使う（旧 warmup 学習DBは廃止）
    saved_params = FIXED_PREPROCESS_PARAMS

    # パラメータがある場合はそれらを順に使う（最大10件）
    is_multi = len(label_regions) > 1
    if is_multi and arbitration_conflict:
        song_title = jacket_title or ocr_title
        primary_arbitration = {
            **primary_arbitration,
            "selected": song_title,
            "source": "jacket" if jacket_title else "ocr",
            "decision": "accepted",
            "reason": "multi_legacy_priority",
        }
    if title_fallback.get("executed"):
        title_fallback = apply_wide_fallback_screen_guard(
            title_fallback,
            is_multi=is_multi,
            existing_title_analysis=primary_title_analysis,
        )
        if title_fallback.get("jacket_analysis") is not None:
            jacket_analysis = title_fallback["jacket_analysis"]
            jacket_title = title_fallback.get("jacket_title")
        song_title = jacket_title or ocr_title
    # portrait 追加フォールバックは multi でないことが確定してから。
    # 通常・広域で曲名が取れている画像と landscape には触らない。
    # ラベル領域がゼロの場合は曲名が blur フォールバックの判定数
    # 選別でしか使われないため、blur でラベルが見つかるまで帯OCRを
    # 遅らせる（portrait_fallback_timing）。見つからなければ結果は
    # 空で、帯OCR分（v18中央値10.28秒）を払わずに済む。
    def _apply_portrait_fallback():
        nonlocal title_fallback, jacket_analysis, jacket_title
        nonlocal title_analysis, ocr_title, label_difficulty, song_title
        try:
            if collector is not None:
                with collector.stage("title_portrait_fallback"):
                    title_fallback = run_portrait_title_fallback(
                        original_img,
                        title_fallback,
                        analyze_title=analyze_song_title,
                        reader_factory=get_jp_en_reader,
                        existing_title_analysis=primary_title_analysis,
                    )
            else:
                title_fallback = run_portrait_title_fallback(
                    original_img,
                    title_fallback,
                    analyze_title=analyze_song_title,
                    reader_factory=get_jp_en_reader,
                    existing_title_analysis=primary_title_analysis,
                )
        except Exception as e:
            logging.warning(f"portrait曲名フォールバックで例外: {e}")
            if collector is not None:
                collector.error("title_portrait_fallback", e)
        if title_fallback.get("jacket_analysis") is not None:
            jacket_analysis = title_fallback["jacket_analysis"]
            jacket_title = title_fallback.get("jacket_title")
        if title_fallback.get("title_analysis") is not None:
            title_analysis = title_fallback["title_analysis"]
            ocr_title = title_fallback.get("ocr_title")
        if not label_difficulty:
            label_difficulty = title_fallback.get("label_difficulty")
        known_candidates = {
            (c.get("difficulty"), c.get("source"))
            for c in difficulty_label_candidates
        }
        for candidate in title_fallback.get(
                "difficulty_label_candidates") or []:
            key = (candidate.get("difficulty"), candidate.get("source"))
            if key in known_candidates:
                continue
            item = dict(candidate)
            if item.get("box"):
                item["box"] = normalized_box(
                    item["box"], original_w, original_h)
            difficulty_label_candidates.append(item)
            known_candidates.add(key)
        song_title = jacket_title or ocr_title
        return song_title

    portrait_timing = portrait_fallback_timing(
        is_multi=is_multi,
        song_title=song_title,
        is_portrait=is_portrait_image(original_img),
        wide_executed=bool(title_fallback.get("executed")),
        has_label_regions=bool(label_regions),
    )
    portrait_deferred = portrait_timing == "defer"
    if portrait_timing == "now":
        _apply_portrait_fallback()
    elif portrait_deferred:
        _deferred_trace = dict(title_fallback.get("trace") or {})
        _deferred_trace["portrait"] = {
            "executed": False,
            "reason": "deferred_until_blur_labels",
            "bands": [],
            "errors": [],
            "arbitration": None,
        }
        title_fallback = {**title_fallback, "trace": _deferred_trace}

    def _resolve_deferred_portrait_title(current_title):
        if not portrait_deferred:
            return current_title
        resolved = _apply_portrait_fallback()
        _record_title_trace()
        return resolved

    def _record_title_trace():
        if collector is not None:
            # 有効候補を通常の jacket/title へ反映し、保存済みトレースの
            # 既定再構成でも同じ曲名になるようにする。
            if title_fallback.get("executed") and (
                    title_fallback.get("jacket_analysis") is not None):
                collector.set("jacket", _trace_jacket(
                    jacket_analysis, original_w, original_h))
            collector.set("title_fallback", _trace_title_fallback(
                title_fallback.get("trace"), original_w, original_h))
            collector.set("title", {
                "target": target,
                "ocr_selected": ocr_title,
                "ocr_reason": (
                    title_analysis["reason"] if title_analysis
                    else "no_ocr_text"),
                "candidates": (
                    title_analysis["candidates"] if title_analysis else []),
                "candidate_total": (
                    title_analysis["candidate_total"] if title_analysis else 0),
                "truncated": bool(
                    title_analysis and title_analysis.get("truncated")),
                "ocr_tokens": capped_tokens,
                "ocr_token_total": len(song_block_tokens),
            })
            candidate_titles = [jacket_title, ocr_title, song_title]
            if jacket_analysis:
                candidate_titles.extend(
                    c.get("title") for c in jacket_analysis["candidates"])
            if title_analysis:
                candidate_titles.extend(
                    c.get("title") for c in title_analysis["candidates"])
            if primary_title_analysis:
                candidate_titles.extend(
                    c.get("title")
                    for c in primary_title_analysis.get("candidates") or [])
            collector.set(
                "master_charts", _master_charts_for_titles(candidate_titles))
            fallback_arbitration = (
                (title_fallback.get("trace") or {}).get("arbitration") or {})
            collector.update("arbitration", {
                "jacket_title": jacket_title,
                "jacket_reason": (
                    jacket_analysis["reason"] if jacket_analysis else None),
                "ocr_title": ocr_title,
                "ocr_reason": (
                    title_analysis["reason"] if title_analysis
                    else "no_ocr_text"),
                "final_title": song_title,
                "title_source": (
                    (primary_arbitration or {}).get("source")
                    if arbitration_conflict and not is_multi else
                    "jacket" if song_title and song_title == jacket_title else
                    "ocr" if song_title and song_title == ocr_title else None),
                "title_null_reason": (
                    None if song_title else
                    ((primary_arbitration or {}).get("reason")
                     if arbitration_conflict and not is_multi else None)
                    or fallback_arbitration.get("reason")
                    or "jacket_and_ocr_rejected"),
                "primary_arbitration": primary_arbitration,
                "title_fallback_executed": bool(
                    title_fallback.get("executed")),
                "title_fallback_source": (
                    (title_fallback.get("trace") or {}).get("title_source")),
                "title_fallback_guard_reason": fallback_arbitration.get(
                    "reason"),
                "title_fallback_ocr_agreement": fallback_arbitration.get(
                    "ocr_agreement"),
            })

    _record_title_trace()
    counts_started = (
        collector.begin_stage("counts")
        if collector is not None else None)
    for region, perfect_pos, miss_pos in region_entries:
        logging.info(f"Player_{player_number} の領域開始: {region}")
        x_label, y_label, square_width, square_height = region
        # マルチのみ名前（OCR＋切り抜き）を取得する。失敗しても判定認識は続ける
        player_name, name_image_b64 = (None, None)
        if is_multi:
            if collector is not None:
                with collector.stage("player_name_ocr"):
                    player_name, name_image_b64 = extract_player_name(
                        img, perfect_pos, miss_pos, get_jp_en_reader)
            else:
                player_name, name_image_b64 = extract_player_name(
                    img, perfect_pos, miss_pos, get_jp_en_reader)
        name_fields = {}
        if player_name:
            name_fields["name"] = player_name
        if name_image_b64:
            name_fields["name_image_base64"] = name_image_b64
        crop = img[y_label : y_label + square_height, x_label : x_label + square_width]
        player_trace = None
        if collector is not None:
            player_trace = {
                "player": player_number,
                "region": normalized_xywh(region, 1800, 1080),
                "perfect_label": normalized_xywh(perfect_pos, 1800, 1080),
                "miss_label": normalized_xywh(miss_pos, 1800, 1080),
                "counts_attempts": [],
                "counts_candidates": [],
                "selected_counts": None,
                "selection": None,
                "counts_corrected": False,
                "failure_reason": None,
            }
        if crop.size == 0:
            logging.warning(
                f"Player_{player_number}: crop.size == 0 でスキップされました"
            )
            if player_trace is not None:
                player_trace["failure_reason"] = "empty_crop"
                trace_players.append(player_trace)
            player_number += 1
            continue
        half = crop.shape[1] // 2
        right_half = crop[:, half : crop.shape[1]]

        ocr_success = False
        debug_crop_b64 = None
        debug_pre_b64 = None
        # ループ外で ocr_text_list を初期化して未定義参照を防ぐ
        ocr_text_list = []
        # 曲名が特定できていれば総ノーツ数集合で候補を選別できる。
        # 最初の候補の合計が一致しない場合は、誤読（0021->911 等）の
        # 可能性があるため前処理を変えて候補を集め続ける。
        totals = set()
        if song_title:
            chart = load_total_notes_map().get(song_title, {})
            if (label_difficulty and chart
                    and str(label_difficulty).upper() not in chart):
                # その曲に無い難易度表示（カスタム譜面の疑い）。
                # 公式総ノーツ数への残差補正で正しい判定数を壊さないよう、
                # 総ノーツ数制約による選別・補正を無効化する。
                logging.info(
                    f"カスタム譜面の疑い: {song_title} {label_difficulty} "
                    "はマスターデータに無いため総ノーツ数補正を無効化")
            else:
                totals = set(chart.values())
        candidates = []
        trace_candidates = []
        saw_all_zero = False
        zero_token_count = 0
        nonzero_token_seen = False

        # totals で裏が取れる場合だけ tesseract 先行読みで確定し、
        # EasyOCR の前処理ループを省略する。取れなければ従来通り。
        tesseract_values = (
            try_tesseract_counts(right_half, totals) if totals else None)
        if tesseract_values is not None:
            candidates.append((
                tesseract_values, 0.5, "tesseract", None))
            trace_candidates.append({
                "values": list(tesseract_values),
                "confidence": 0.5,
                "source": "tesseract",
                "recipe": "tesseract",
                "generation_phase": "tesseract",
            })
            nonzero_token_seen = True
            if player_trace is not None:
                player_trace["counts_attempts"].append({
                    "attempt": -1,
                    "recipe": "tesseract",
                    "values": list(tesseract_values),
                    "accepted_candidate": True,
                    "rejection_reason": None,
                })
        _fixed_started = (
            collector.begin_stage("counts_fixed_attempts")
            if collector is not None and tesseract_values is None
            else None)
        for attempt, chosen in enumerate(
                [] if tesseract_values is not None else saved_params):
            threshold = chosen["threshold"]
            blur_ksize = chosen["blur_ksize"]
            contrast = chosen["contrast"]
            # 拡大はピクセル数を面積比で増やす割に、EasyOCR 検出側の
            # 既定拡大と二重になる。判定数字は大きいため1.0で頭打ち
            # にする（ラベル再試行の頭打ちと同方針。精度は300件
            # リプレイの changed 0件ゲートで確認する）。
            resize_ratio = cap_counts_resize_ratio(chosen["resize_ratio"])
            gaussian_blur_ksize = chosen["gaussian_blur_ksize"]
            use_clahe = chosen["use_clahe"]

            preprocessed_right = preprocess_image_for_ocr(
                right_half,
                threshold,
                blur_ksize,
                contrast,
                resize_ratio,
                gaussian_blur_ksize=gaussian_blur_ksize,
                use_clahe=use_clahe,
            )
            ocr_text_list = extract_score_with_easyocr(preprocessed_right)

            # 切断判定用: 最後の試行だけでなく全試行の数字を見る
            # （最後の前処理で数字が消えると切断行が落ちていた）
            numbers = []
            for text in ocr_text_list:
                digits = re.sub(r"\D", "", str(text))
                if digits:
                    numbers.append(int(digits))
            if len(numbers) >= 5 and all(v == 0 for v in numbers[:5]):
                saw_all_zero = True
            zero_token_count += sum(1 for v in numbers if v == 0)
            if any(v != 0 for v in numbers):
                nonzero_token_seen = True
            attempt_trace = None
            if player_trace is not None:
                attempt_trace = {
                    "attempt": attempt,
                    "recipe": f"fixed[{attempt}]",
                    "params": dict(chosen),
                    "ocr_texts": [str(t)[:32] for t in ocr_text_list[:10]],
                    "accepted_candidate": False,
                    "rejection_reason": None,
                }
                player_trace["counts_attempts"].append(attempt_trace)

            if len(ocr_text_list) >= 5:
                try:
                    values = [int(ocr_text_list[i]) for i in range(5)]
                except (TypeError, ValueError) as e:
                    logging.warning(
                        f"[Player_{player_number}] OCR試行中に例外が発生（attempt={attempt}）: {e}"
                    )
                    if attempt_trace is not None:
                        attempt_trace["rejection_reason"] = "non_numeric"
                    continue
                if values[0] == 0 or values[1] >= values[0] * 1.5:
                    if attempt_trace is not None:
                        attempt_trace["values"] = list(values)
                        attempt_trace["rejection_reason"] = (
                            "perfect_zero_or_great_too_large")
                    continue
                candidates.append((
                    values,
                    0.5 - attempt * 0.01,
                    f"fixed[{attempt}]",
                    list(ocr_text_list[:5]),
                ))
                trace_candidates.append({
                    "values": list(values),
                    "confidence": 0.5 - attempt * 0.01,
                    "source": f"fixed[{attempt}]",
                    "recipe": f"fixed[{attempt}]",
                    "params": dict(chosen),
                    "raw_texts": list(ocr_text_list[:5]),
                    "generation_phase": "fixed",
                })
                if attempt_trace is not None:
                    attempt_trace["values"] = list(values)
                    attempt_trace["accepted_candidate"] = True
                if debug and debug_crop_b64 is None:
                    _, crop_buf = cv2.imencode(".png", right_half)
                    debug_crop_b64 = base64.b64encode(
                        crop_buf.tobytes()).decode("utf-8")
                    _, pre_buf = cv2.imencode(".png", preprocessed_right)
                    debug_pre_b64 = base64.b64encode(
                        pre_buf.tobytes()).decode("utf-8")
                    debug_params = {
                        "threshold": threshold,
                        "blur_ksize": blur_ksize,
                        "contrast": round(contrast, 3),
                        "resize_ratio": round(resize_ratio, 3),
                        "gaussian_blur": gaussian_blur_ksize,
                        "use_clahe": use_clahe,
                    }
                if not totals or sum(values) in totals:
                    # 曲名不明なら従来通り最初の候補、一致すれば確定
                    break
                if len({tuple(c[0]) for c in candidates}) >= 3:
                    # 候補が3種集まったら lenient 候補との選別に進む
                    # （全前処理を回すと OCR 時間が膨らむため）
                    break
            elif attempt_trace is not None:
                attempt_trace["rejection_reason"] = "fewer_than_5_tokens"

        if collector is not None and _fixed_started is not None:
            collector.end_stage("counts_fixed_attempts", _fixed_started)
        chosen_values = None
        chosen_description = None
        counts_corrected = False
        if candidates and totals and sum(candidates[0][0]) not in totals:
            # 合計が総ノーツ数に合わない: 候補読み取り（lenient）も
            # 集めて、一致候補・残差補正で選別する。ただし fixed 側に
            # 既に一致候補があれば選別は一致候補を最優先で採るため、
            # lenient は別の一致候補による confidence 上書きの可能性
            # しか無く省略する（fixed ループの一致即 break と同じ方針）。
            if not any(sum(c[0]) in totals for c in candidates):
                try:
                    if collector is not None:
                        collector.flag(
                            "counts_lenient_selection", executed=True)
                        _lenient_started = collector.begin_stage(
                            "counts_lenient_selection")
                    for detailed in extract_counts_candidates_detailed(
                            right_half,
                            ocr_purpose="counts_lenient_selection",
                            totals=totals):
                        candidates.append((
                            detailed["values"], detailed["confidence"],
                            "lenient", None))
                        trace_candidates.append({
                            **detailed,
                            "generation_phase": "lenient_selection",
                        })
                except Exception as e:
                    logging.warning(
                        f"[Player_{player_number}] 候補読み取りで例外: {e}")
                    if collector is not None:
                        collector.error("counts_lenient_selection", e)
                finally:
                    if collector is not None:
                        collector.end_stage(
                            "counts_lenient_selection", _lenient_started)
            chosen = choose_counts(candidates, totals)
            if chosen is not None:
                chosen_values, chosen_description = chosen
                counts_corrected = chosen_description.startswith("残差補正")
                logging.info(
                    f"Player_{player_number}: 判定カウント選別 "
                    f"{chosen_description} {chosen_values} "
                    f"(候補: {[(c[0], c[2]) for c in candidates]})"
                )
        if chosen_values is None and candidates:
            # 一致も補正もできなければ従来通り最初の候補を採用する
            # （難易度不明のまま残し、ラベル修正に委ねる）
            chosen_values = candidates[0][0]
            chosen_description = f"最初の候補 ({candidates[0][2]})"

        if chosen_values is not None:
            perfect_val, great_val, good_val, bad_val, miss_val = \
                chosen_values
            score = math.floor(
                perfect_val * 3 + great_val * 2 + good_val * 1)
            ocr_success = True
            entry = {
                # 難易度は読み取り後にプレイヤーごとに確定
                "song_difficulty": None,
                "song_title": song_title,
                "player": player_number,
                "perfect": perfect_val,
                "great": great_val,
                "good": good_val,
                "bad": bad_val,
                "miss": miss_val,
                "score": score,
                **name_fields,
            }
            if counts_corrected:
                entry["counts_corrected"] = True
            all_player_scores.append(entry)
            summary_lines.append(
                f"Player_{player_number}: 状態=正常 \n-# PERFECT={perfect_val}, GREAT={great_val}, GOOD={good_val}, BAD={bad_val}, MISS={miss_val}, スコア={score}"
            )

        if not ocr_success:
            # 最終フォールバック（低画質・ぼけ向け: 候補読み取り＋総ノーツ数選別）
            fallback_candidates = []
            if collector is not None:
                with collector.stage("counts_lenient_fallback"):
                    fallback_values = extract_counts_lenient(
                        right_half, title=song_title,
                        trace_out=fallback_candidates)
                collector.flag(
                    "counts_lenient_fallback", executed=True,
                    adopted=fallback_values is not None)
            else:
                fallback_values = extract_counts_lenient(
                    right_half, title=song_title, trace_out=None)
            if collector is not None:
                for detailed in fallback_candidates:
                    trace_candidates.append({
                        **detailed,
                        "generation_phase": "fallback_lenient",
                    })
                if fallback_values is not None:
                    chosen_values = list(fallback_values)
                    chosen_description = "fallback_lenient"
            if fallback_values is not None:
                perfect_val, great_val, good_val, bad_val, miss_val = fallback_values
                score = math.floor(
                    perfect_val * 3 + great_val * 2 + good_val * 1
                )
                ocr_success = True
                logging.info(
                    f"Player_{player_number}: 低画質フォールバックで読み取り成功 "
                    f"{fallback_values}"
                )
                all_player_scores.append(
                    {
                        "song_difficulty": None,
                        "song_title": song_title,
                        "player": player_number,
                        "perfect": perfect_val,
                        "great": great_val,
                        "good": good_val,
                        "bad": bad_val,
                        "miss": miss_val,
                        "score": score,
                        **name_fields,
                    }
                )
                summary_lines.append(
                    f"Player_{player_number}: 状態=正常（低画質フォールバック） \n-# PERFECT={perfect_val}, GREAT={great_val}, GOOD={good_val}, BAD={bad_val}, MISS={miss_val}, スコア={score}"
                )

        if not ocr_success and is_multi:
            # 切断プレイヤーは判定が全て0で表示される。PERFECT=0 は通常経路で
            # 棄却されるため、全試行のどこかで数字5つ全て0が読めた場合と、
            # 非ゼロの数字が一切読めずゼロだけが複数読めた場合に切断行と
            # して残す（最後の試行だけ見ると前処理次第で数字が消えて
            # 切断者がカードから消えていた）。
            # 名前・切り抜きも付くので行特定に使える。送信は総ノーツ数
            # 検証で弾かれる。
            if saw_all_zero or (
                not nonzero_token_seen and zero_token_count >= 5
            ):
                ocr_success = True
                chosen_values = [0, 0, 0, 0, 0]
                chosen_description = "disconnected_all_zero"
                all_player_scores.append(
                    {
                        "song_difficulty": None,
                        "song_title": song_title,
                        "player": player_number,
                        "perfect": 0,
                        "great": 0,
                        "good": 0,
                        "bad": 0,
                        "miss": 0,
                        "score": 0,
                        "disconnected": True,
                        **name_fields,
                    }
                )
                summary_lines.append(
                    f"Player_{player_number}: 状態=切断（判定全て0）"
                )

        if not ocr_success:
            all_player_scores.append(
                {
                    "player": player_number,
                    "error": "スコア認識に失敗（すべての候補でNG）",
                    "ocr_result": ocr_text_list,
                    **name_fields,
                    **(
                        {
                            "crop_image_base64": debug_crop_b64,
                            "preprocessed_image_base64": debug_pre_b64,
                        }
                        if debug
                        else {}
                    ),
                }
            )
            summary_lines.append(f"Player_{player_number}: 状態=認識失敗")
        if player_trace is not None:
            capped_raw = collector.cap(
                f"player_{player_number}_counts_candidates",
                trace_candidates,
                MAX_COUNTS_CANDIDATES_PER_PLAYER)
            player_trace["counts_candidates"] = _trace_counts_candidates(
                capped_raw)
            player_trace["counts_candidate_total"] = len(trace_candidates)
            player_trace["selected_counts"] = (
                list(chosen_values) if chosen_values is not None else None)
            player_trace["selection"] = chosen_description
            player_trace["counts_corrected"] = bool(counts_corrected)
            player_trace["disconnect_signals"] = {
                "saw_all_zero": saw_all_zero,
                "zero_token_count": zero_token_count,
                "nonzero_token_seen": nonzero_token_seen,
            }
            if not ocr_success:
                player_trace["failure_reason"] = "counts_not_recognized"
            trace_players.append(player_trace)
        if player_number == 1:
            single_counts_pool = list(candidates)
            single_counts_corrected = bool(counts_corrected)
        player_number += 1

    # ラベル領域が検出できなかった場合の最終フォールバック（ぼけ画像向け）
    if collector is not None:
        collector.end_stage("counts", counts_started)
        collector.set("players", trace_players)
    if not label_regions:
        try:
            if collector is not None:
                with collector.stage("blur_fallback"):
                    blur_result = handle_blur_fallback(
                        img, song_title, trace=collector,
                        title_resolver=(
                            _resolve_deferred_portrait_title
                            if portrait_deferred else None))
            else:
                blur_result = handle_blur_fallback(
                    img, song_title,
                    title_resolver=(
                        _resolve_deferred_portrait_title
                        if portrait_deferred else None))
        except Exception as e:
            logging.warning(f"ぼけフォールバックで例外: {e}")
            if collector is not None:
                collector.error("blur_fallback", e)
            blur_result = None
        if blur_result is not None:
            blur_result["api_version"] = API_VERSION
            apply_chart_type(blur_result, chart_marker)
            _attach_trace(
                blur_result, collector,
                blur_result.get("results") or [],
                screen_type="single_blur_fallback",
                layout=(
                    "portrait" if is_portrait_image(original_img)
                    else "normal"),
                player_count=len(blur_result.get("results") or []))
            if trace_init_error:
                blur_result["trace_error"] = trace_init_error
            return jsonify(blur_result)

    # 難易度をプレイヤーごとに確定する。マルチでは画面上部のラベルを
    # 全員にコピーせず、各人の判定合計（総ノーツ数）から個別に逆引き
    # する（切断・逆引き不能は None）。1人ではラベルを優先し、読めて
    # いなければ総ノーツ数で逆引きする。
    # OCR単独採用曲名の総ノーツ検証。カスタム譜面では正しい曲名でも
    # 公式総ノーツ数と一致しないため、不一致だけでは曲名を落とさず、
    # 強い次候補が総ノーツ一致する場合だけ切り替える。
    ocr_validation = None
    if (not is_multi and len(label_regions) == 1
            and not is_portrait_image(original_img)
            and not jacket_title and ocr_title
            and song_title == ocr_title
            and not title_fallback.get("executed")
            and len(all_player_scores) == 1
            and "perfect" in all_player_scores[0]):
        total = sum(
            all_player_scores[0][key]
            for key in ("perfect", "great", "good", "bad", "miss"))
        pool_totals = [sum(c[0]) for c in single_counts_pool]
        counts_reliable = (
            pool_totals.count(total) >= 2
            or any(
                sum(c[0]) == total and (c[1] or 0) >= 0.75
                for c in single_counts_pool))
        _validation_started = (
            collector.begin_stage("title_total_notes_validation")
            if collector is not None else None)
        ocr_validation = validate_ocr_title_total_notes(
            selected_title=song_title,
            candidates=(
                title_analysis["candidates"] if title_analysis else []),
            total_notes=total,
            master_charts=load_total_notes_map(),
            label_difficulty=label_difficulty,
            counts_reliable=counts_reliable,
            counts_corrected=single_counts_corrected,
        )
        if collector is not None:
            collector.end_stage(
                "title_total_notes_validation", _validation_started)
        if ocr_validation["decision"] == "mismatch_next_candidate":
            song_title = ocr_validation["selected"]
            all_player_scores[0]["song_title"] = song_title
            # 誤った曲名の総ノーツで選別・補正された判定数を、
            # 切り替え先の総ノーツで選び直す。
            totals = set(
                load_total_notes_map().get(song_title, {}).values())
            chosen = choose_counts(single_counts_pool, totals)
            if chosen is not None:
                values, description = chosen
                entry = all_player_scores[0]
                for key, value in zip(
                        ("perfect", "great", "good", "bad", "miss"),
                        values):
                    entry[key] = value
                entry["score"] = math.floor(
                    values[0] * 3 + values[1] * 2 + values[2])
                if description.startswith("残差補正"):
                    entry["counts_corrected"] = True
                else:
                    entry.pop("counts_corrected", None)
        if collector is not None:
            collector.update("arbitration", {
                "final_title": song_title,
                "title_source": (
                    "ocr" if song_title else None),
                "ocr_total_notes_validation": ocr_validation,
            })
    player_totals = [
        sum(ps[key] for key in ("perfect", "great", "good", "bad", "miss"))
        if "perfect" in ps
        else None
        for ps in all_player_scores
    ]
    _difficulty_started = (
        collector.begin_stage("difficulty_resolve")
        if collector is not None else None)
    difficulties = resolve_difficulties(
        song_title,
        player_totals,
        load_total_notes_map(),
        is_multi=is_multi,
        label_difficulty=label_difficulty,
    )
    for ps, difficulty, total in zip(
            all_player_scores, difficulties, player_totals):
        if "perfect" in ps:
            ps["song_difficulty"] = difficulty
            if custom_chart_suspected(
                    song_title, difficulty, total, load_total_notes_map()):
                ps["custom_chart_suspected"] = True
    if collector is not None:
        collector.end_stage("difficulty_resolve", _difficulty_started)
    if all_player_scores:
        logging.info(
            f"難易度確定: 曲名={song_title} ラベル={label_difficulty} "
            f"マルチ={is_multi} 結果={difficulties}"
        )

    if collector is not None:
        with collector.stage("difficulty_trace_build"):
            collector.set("difficulty", _difficulty_trace(
                label_candidates=difficulty_label_candidates,
                label_difficulty=label_difficulty,
                song_title=song_title,
                player_totals=player_totals,
                difficulties=difficulties,
                is_multi=is_multi,
            ))
    response = {"results": all_player_scores, "api_version": API_VERSION}
    # custom_chart_suspected 付与後に呼ぶことで、疑いのある行には
    # 根拠 total_notes_mismatch も付く（確定とは区別したまま）。
    apply_chart_type(response, chart_marker)
    _attach_trace(
        response, collector, all_player_scores,
        screen_type=(
            "multi" if is_multi else
            "single" if label_regions else "unknown_no_label_regions"),
        layout=(
            "multi" if is_multi else
            "no_result" if not label_regions else
            "portrait" if is_portrait_image(original_img) else "normal"),
        player_count=len(label_regions) or len(all_player_scores))
    if trace_init_error:
        response["trace_error"] = trace_init_error
    if debug and label_regions:
        # 通常処理で認識できた場合のみラベル画像を返す
        labeled_image = draw_labels(
            img,
            all_perfect_positions,
            all_miss_positions,
            labels=[f"Player_{i + 1}" for i in range(len(label_regions))],
        )
        _, encoded_img = cv2.imencode(".png", labeled_image)
        img_bytes = encoded_img.tobytes()
        img_b64 = base64.b64encode(img_bytes).decode("utf-8")
        response["debug_image_base64"] = img_b64
        response["debug_summary"] = "\n".join(summary_lines)
    elif (
        debug
        and len(response.get("results", [])) > 0
        and response["results"][0].get("note") == "simple preprocess fallback"
    ):
        # シンプル下処理で認識できた場合は上記で枠線画像を返す（summaryは空）
        response["debug_summary"] = "simple preprocess fallback"
    return jsonify(response)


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
