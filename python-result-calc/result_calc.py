import base64
import glob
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
    merge_label_positions,
    pair_label_positions,
)
from difficulty_resolve import (
    custom_chart_suspected,
    load_total_notes_map,
    resolve_difficulties,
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
)
from jacket_crop import detect_jacket_crop
from name_extract import extract_player_name
from priority_queue import PriorityGate, QueueFull, QueueTimeout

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


def match_song_title(target, fragments):
    """曲名判定。Levenshtein 近接 → ユニークフレーズ → 読み全文 →
    2文字フレーズ → Levenshtein（閾値付き）の順に試す。

    target: 曲名らしい OCR テキスト（Levenshtein 用）
    fragments: 曲情報ブロックから読めたテキスト断片すべて（フレーズ照合用）
    どれでも確定できなければ None（不明）を返す。
    """
    # Levenshtein の最良候補を先に1回だけ計算する
    lev_best = None  # (distance, title)
    lev_close = set()  # 距離1以内の曲（複数あれば近接では確定しない）
    if target:
        for title in load_titles():
            d = Levenshtein.distance(target, title)
            if lev_best is None or d < lev_best[0]:
                lev_best = (d, title)
            if d <= 1:
                lev_close.add(title)
    # 0) 完全一致・ほぼ完全一致が1曲だけなら、それが最も確実
    if len(lev_close) == 1:
        title = lev_close.pop()
        logging.info(f"曲名: {title} (Levenshtein 近接で確定)")
        return title

    haystack = normalize_for_phrase_match("".join(fragments or []))
    if haystack:
        pron_data = load_pronunciation_data()
        # 1) ユニークフレーズ（3文字以上）: 最も長い一致が1曲だけのときに採用
        best_len = 0
        best_titles = set()
        for song in pron_data:
            for phrase in song.get("search_phrases") or []:
                p = normalize_for_phrase_match(phrase)
                if len(p) >= 3 and p in haystack:
                    if len(p) > best_len:
                        best_len = len(p)
                        best_titles = {song.get("title")}
                    elif len(p) == best_len:
                        best_titles.add(song.get("title"))
        if len(best_titles) == 1:
            title = best_titles.pop()
            logging.info(f"曲名: {title} (ユニークフレーズ {best_len} 文字で確定)")
            return title
        # 2) 読み全文が含まれていれば、最長の読みの曲を採用（同点なら確定しない）
        read_hits = {}
        for song in pron_data:
            reading = normalize_for_phrase_match(song.get("songPronunciation") or "")
            if len(reading) >= 3 and reading in haystack:
                read_hits[song.get("title")] = len(reading)
        if read_hits:
            longest = max(read_hits.values())
            winners = [t for t, ln in read_hits.items() if ln == longest]
            if len(winners) == 1:
                logging.info(f"曲名: {winners[0]} (読み全文で確定)")
                return winners[0]
        # 3) 2文字フレーズ: ちょうど1曲だけが一致する場合のみ採用
        hits = set()
        for song in pron_data:
            for phrase in song.get("search_phrases") or []:
                p = normalize_for_phrase_match(phrase)
                if len(p) == 2 and p in haystack:
                    hits.add(song.get("title"))
        if len(hits) == 1:
            title = hits.pop()
            logging.info(f"曲名: {title} (2文字ユニークフレーズで確定)")
            return title
    # 4) Levenshtein: 閾値を超えたら誤判定より「不明」を選ぶ
    if lev_best is not None:
        best_distance, best_title = lev_best
        if best_distance <= max(2, len(best_title) // 3):
            logging.info("曲名: {} (精度: {})".format(best_title, best_distance))
            return best_title
        logging.info(f"曲名: 判定できず (最良候補: {best_title} / 距離: {best_distance})")
    return None


# --- ジャケット照合 -------------------------------------------------------
# リザルト画面左上のジャケット画像を pHash で参照ジャケットと照合し、
# OCR に依存せず曲を特定する。参照画像は assetdata-downloader が
# /app/assets/jackets/<assetbundleName>.png に用意する。

JACKETS_DIR = "/app/assets/jackets"
JACKET_HASH_CACHE_PATH = "/app/data/jacket_hashes.json"
JACKET_MATCH_MAX_DISTANCE = 16
JACKET_MATCH_MIN_MARGIN = 6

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


def match_song_by_jacket(img, crop=None):
    """ジャケット照合で曲名を返す。確信が持てなければ None。

    crop を渡すとその切り抜き画像で照合する（対戦画面の上部中央ジャケット用）。
    """
    with _jacket_lock:
        hashes = dict(_jacket_hashes)
    if not hashes:
        return None
    if crop is None:
        crop = detect_jacket_crop(img)
    if crop is None or crop.size == 0:
        return None
    target_hash = compute_phash(crop)
    best_title, best, second = None, None, None
    for title, ref_hash in hashes.items():
        d = bin(target_hash ^ ref_hash).count("1")
        if best is None or d < best:
            second, best, best_title = best, d, title
        elif second is None or d < second:
            second = d
    if (
        best is not None
        and best <= JACKET_MATCH_MAX_DISTANCE
        and (second is None or second - best >= JACKET_MATCH_MIN_MARGIN)
    ):
        logging.info(
            f"ジャケット照合で特定: {best_title}（距離 {best}、2位 {second}）"
        )
        return best_title
    logging.info(f"ジャケット照合は不成立（最良 {best_title} 距離 {best}、2位 {second}）")
    return None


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


def preprocess_image_for_ocr_simple(image):
    gray_result = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(gray_result, 180, 255, cv2.THRESH_BINARY_INV)
    blurred = cv2.GaussianBlur(thresh, (5, 5), 0)
    return blurred


def extract_perfect_miss_positions(image):
    def detect_positions(img):
        details = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        perfect_positions = []
        miss_positions = []
        perfect_text_positions = []

        for i, word in enumerate(details["text"]):
            if "ALL" in word.upper():
                if (
                    i + 1 < len(details["text"])
                    and "PERFECT" in details["text"][i + 1].upper()
                ):
                    x = details["left"][i]
                    y = details["top"][i]
                    w = details["width"][i] + details["width"][i + 1]
                    h = max(details["height"][i], details["height"][i + 1])
                    perfect_text_positions.append((x, y, w, h))

        blackout_img = img.copy()
        for x, y, w, h in perfect_text_positions:
            cv2.rectangle(blackout_img, (x, y), (x + w, y + h), (0, 0, 0), -1)

        details2 = pytesseract.image_to_data(
            blackout_img, output_type=pytesseract.Output.DICT
        )
        for i, word in enumerate(details2["text"]):
            if "PERFECT" in word.upper():
                (x, y, w, h) = (
                    details2["left"][i],
                    details2["top"][i],
                    details2["width"][i],
                    details2["height"][i],
                )
                perfect_positions.append((x, y, w, h))
            if "MISS" in word.upper():
                (x, y, w, h) = (
                    details2["left"][i],
                    details2["top"][i],
                    details2["width"][i],
                    details2["height"][i],
                )
                miss_positions.append((x, y, w, h))
        return perfect_positions, miss_positions

    # 1回目（簡易前処理）
    if len(image.shape) == 2:
        preprocessed_img = image.copy()
    else:
        preprocessed_img = preprocess_image_for_ocr_simple(image)
    perfects, misses = detect_positions(preprocessed_img)
    if perfects or misses:
        return perfects, misses

    # 2回目（固定パラメータで再前処理）
    for params in FIXED_PREPROCESS_PARAMS:
        try:
            processed = preprocess_image_for_ocr(
                image,
                params["threshold"],
                params["blur_ksize"],
                params["contrast"],
                params["resize_ratio"],
                gaussian_blur_ksize=params["gaussian_blur_ksize"],
                use_clahe=params["use_clahe"],
            )
            perfects, misses = detect_positions(processed)
            if perfects or misses:
                return perfects, misses
        except Exception as e:
            logging.warning(f"[extract retry] 再処理エラー: {e}")

    return [], []


def blackout_positions(image, positions):
    for x, y, w, h in positions:
        cv2.rectangle(image, (x, y), (x + w, y + h), (0, 0, 0), -1)
    return image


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
    for bbox, text, _conf in reader.readtext(image[y0:y1]):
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


def extract_score_with_easyocr(image):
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


def _read_counts_candidate(gray, median_ksize):
    """グレースケール画像から数字allowlistで判定カウント候補を読む。

    受理条件は通常経路と同じ（5つ以上の数字・PERFECT が 0 でない・
    GREAT が PERFECT の1.5倍未満）。(値リスト, 平均信頼度) か None。
    """
    denoised = cv2.medianBlur(gray, median_ksize)
    numbers = []
    confidences = []
    for _, text, conf in reader.readtext(
        denoised, detail=1, allowlist="0123456789"
    ):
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


def extract_counts_candidates(right_half):
    """複数の前処理で判定カウント候補を集める（重複は信頼度の高い方を残す）。

    低画質・ぼけ画像では前処理ごとに誤読の出方が変わるため、候補を
    複数作って総ノーツ数との一致で選別する（select_counts）。
    """
    gray = cv2.cvtColor(right_half, cv2.COLOR_BGR2GRAY)
    recipes = [
        (gray, 5),  # 縦筋ノイズ除去（低画質の基本形）
        (gray, 3),
        (cv2.cvtColor(_unsharp(right_half), cv2.COLOR_BGR2GRAY), 5),
        (_wiener_deblur(gray), 5),  # ぼけ補正
    ]
    # 判定数字は薄いゼロ＋明るい実数字の4桁表示。二値化の閾値を振ると
    # 薄いゼロが落ちて実数字だけ読める候補（0021->21）と、ゼロまで
    # 残る候補（0021）の両方が得られる。総ノーツ数一致で選別する前提。
    for threshold in (150, 190, 220):
        _, binary = cv2.threshold(
            gray, threshold, 255, cv2.THRESH_BINARY_INV)
        recipes.append((binary, 3))
    candidates = {}
    for image, median_ksize in recipes:
        try:
            result = _read_counts_candidate(image, median_ksize)
        except Exception as e:
            logging.warning(f"[lenient] 候補読み取りで例外: {e}")
            continue
        if result is None:
            continue
        values, confidence = result
        key = tuple(values)
        if key not in candidates or confidence > candidates[key][1]:
            candidates[key] = (values, confidence)
    return list(candidates.values())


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
        if confidence >= 0.75:
            # マスターデータが古い等の可能性を考え、高信頼度なら採用する
            return values, confidence, False
        logging.warning(
            f"[lenient] 総ノーツ数に一致する候補が無く棄却: {candidates}"
        )
        return None
    values, confidence = max(candidates, key=lambda c: c[1])
    return values, confidence, False


def extract_counts_lenient(right_half, title=None):
    """低画質・ぼけ画像向けの最終フォールバック読み取り。

    複数の前処理で候補を作り、曲名が分かれば総ノーツ数との一致で
    選別する。読めなければ None を返す。
    """
    try:
        candidates = extract_counts_candidates(right_half)
        if title:
            totals = set(load_total_notes_map().get(title, {}).values())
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


def is_versus_screen(img):
    """対戦リザルト画面かどうかを上部帯の WIN/LOSE（または DRAW×2）で判定する。"""
    try:
        strip = img[: int(img.shape[0] * 0.16)]
        tokens = [t.upper() for t in reader.readtext(strip, detail=0)]
    except Exception as e:
        logging.warning(f"対戦画面判定で例外: {e}")
        return False
    has_win = any("WIN" in t for t in tokens)
    has_lose = any("LOSE" in t for t in tokens)
    draw_count = sum(1 for t in tokens if "DRAW" in t)
    return (has_win and has_lose) or draw_count >= 2


def handle_versus_screen(img):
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
    perfect_box = miss_box = None
    for bbox, text, conf in reader.readtext(center, detail=1):
        up = text.upper()
        xs = [p[0] + cx0 for p in bbox]
        ys = [p[1] + cy0 for p in bbox]
        box = (min(xs), min(ys), max(xs), max(ys))
        if "PERFECT" in up and perfect_box is None:
            perfect_box = box
        elif "MISS" in up and miss_box is None:
            miss_box = box
    if perfect_box is None or miss_box is None:
        return None

    # 曲名テキストは画面にないため、上部中央のジャケット照合で特定する
    # （数値候補の選別に総ノーツ数を使うので先に特定する）
    song_title = None
    try:
        crop = detect_jacket_crop(
            img,
            x_range=(0.35, 0.65),
            y_range=(0.0, 0.20),
            mask_fn=lambda r, g, b: (r > 170) & (g < 110) & (b > 200),
        )
        if crop is not None:
            song_title = match_song_by_jacket(img, crop=crop)
    except Exception as e:
        logging.warning(f"対戦画面のジャケット照合で例外: {e}")

    # ラベルの左側が投稿者の数値列
    label_w = perfect_box[2] - perfect_box[0]
    row_span = miss_box[3] - perfect_box[1]
    col_x1 = int(perfect_box[0] - label_w * 0.08)
    col_x0 = max(0, int(perfect_box[0] - label_w * 1.25))
    col_y0 = max(0, int(perfect_box[1] - row_span * 0.08))
    col_y1 = min(h, int(miss_box[3] + row_span * 0.08))
    left_col = img[col_y0:col_y1, col_x0:col_x1]
    values = (
        extract_counts_lenient(left_col, title=song_title)
        if left_col.size
        else None
    )
    if values is None:
        logging.warning("対戦画面: 左列の数値を読めなかった")
        return {"results": []}
    perfect_val, great_val, good_val, bad_val, miss_val = values
    score = math.floor(perfect_val * 3 + great_val * 2 + good_val * 1)

    # 難易度も表示されないため、総ノーツ数から逆引きする
    # （レベルは認識・保存せず、表示・送信時にマスターデータから引く）
    song_difficulty = derive_difficulty_by_total_notes(song_title, sum(values))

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

    img は 1800x1080 リサイズ済み画像。素の画像とアンシャープ画像の
    両方で OCR し、編集距離2以内のトークンをラベル候補とする。
    (perfect_box, miss_box) か None を返す。box は (x0, y0, x1, y1)。
    """
    h, w = img.shape[:2]
    left = img[:, : int(w * 0.6)]
    perfect_candidates = []
    miss_candidates = []
    for image in (left, _unsharp(left)):
        for bbox, text, conf in reader.readtext(image, detail=1):
            letters = re.sub(r"[^A-Z]", "", text.upper())
            if len(letters) < 4:
                continue
            xs = [p[0] for p in bbox]
            ys = [p[1] for p in bbox]
            box = (min(xs), min(ys), max(xs), max(ys))
            if box[0] > w * 0.5:
                continue
            d_perfect = _levenshtein(letters, "PERFECT")
            if d_perfect <= 2:
                perfect_candidates.append((d_perfect, -conf, box))
            d_miss = _levenshtein(letters, "MISS")
            if d_miss <= 2:
                miss_candidates.append((d_miss, -conf, box))
    if not perfect_candidates or not miss_candidates:
        return None
    perfect_box = min(perfect_candidates)[2]
    miss_box = min(miss_candidates)[2]
    # 位置関係の妥当性（MISS が PERFECT より十分下、左端が揃っている）
    if miss_box[1] < perfect_box[1] + h * 0.1:
        return None
    if abs(miss_box[0] - perfect_box[0]) > w * 0.05:
        return None
    return perfect_box, miss_box


def handle_blur_fallback(img, song_title):
    """ラベル領域が検出できなかった画像向けの最終フォールバック。

    ぼけで Tesseract が PERFECT/MISS を見つけられない場合に、曖昧一致で
    ラベル位置を推定し、候補読み取り＋総ノーツ数選別で数値を確定する。
    img は 1800x1080 リサイズ済み画像。結果 dict か None を返す。
    """
    found = find_label_boxes_fuzzy(img)
    if found is None:
        return None
    perfect_box, miss_box = found
    base_length = miss_box[3] - perfect_box[1]
    square_width = int(base_length * 1.3)
    square_height = int(base_length * 1.2)
    x_label = max(0, int(perfect_box[0] - base_length * 0.1))
    y_label = max(0, int(perfect_box[1] - base_length * 0.1))
    crop = img[y_label : y_label + square_height, x_label : x_label + square_width]
    if crop.size == 0:
        return None
    right_half = crop[:, crop.shape[1] // 2 :]
    selected = select_counts(extract_counts_candidates(right_half), song_title)
    if selected is None:
        return None
    values, confidence, total_matched = selected
    if not total_matched and confidence < 0.75:
        # 総ノーツ数で裏が取れず信頼度も低い読みは採用しない
        logging.warning(
            f"ぼけフォールバック: 裏付け不足のため棄却 {values} conf={confidence:.2f}"
        )
        return None
    perfect_val, great_val, good_val, bad_val, miss_val = values
    score = math.floor(perfect_val * 3 + great_val * 2 + good_val * 1)
    # 難易度は総ノーツ数から逆引きする（レベルは出さない）
    song_difficulty = derive_difficulty_by_total_notes(song_title, sum(values))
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
    return jsonify({"status": "ok", "api_version": API_VERSION,
                    "queue": OCR_GATE.stats()})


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
            resp = _ocr_process(img, debug)
            # 自動調整の正規化用に人数を伝える（ソロ1・マルチ最大5）。
            # 認識失敗で results が空なら1人分として扱う。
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
        })
        resp.status_code = 503
        resp.headers["Retry-After"] = "30"
        if reservation is not None:
            reservation.rollback()
        return resp
    finally:
        if reservation is not None:
            reservation.release()


def _ocr_process(img, debug):
    """OCR 本体。優先キューの実行枠の中で呼ばれる。"""
    # 対戦リザルト画面（WIN/LOSE ヘッダー）は専用経路で処理する。
    # 標準経路に流すと相手側の数値を投稿者のものとして返してしまう。
    if is_versus_screen(img):
        try:
            versus_result = handle_versus_screen(img)
        except Exception as e:
            logging.warning(f"対戦画面処理で例外: {e}")
            versus_result = {"results": []}
        if versus_result is not None:
            versus_result["api_version"] = API_VERSION
            return jsonify(versus_result)
    # ジャケット照合（曲名の最優先ソース。失敗しても OCR にフォールバック）
    jacket_title = None
    try:
        jacket_title = match_song_by_jacket(img)
    except Exception as e:
        logging.warning(f"ジャケット照合で例外: {e}")

    song_h, song_w = img.shape[:2]
    song_1left = img[:, : song_w // 2]
    song_2h_left = song_1left.shape[0]
    song_3top_block = song_1left[: song_2h_left // 6, :]
    song_4h_top_block = song_3top_block.shape[0]
    song_5top_under_block = song_3top_block[song_4h_top_block // 2 :, :]

    labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]
    reader = get_easyocr_reader()

    results = reader.readtext(song_5top_under_block)

    found = []
    for bbox, text, conf in results:
        text_up = text.upper()
        if text_up in labels:
            # bbox = [ [x1,y1], [x2,y2], [x3,y3], [x4,y4] ]
            x_left = min(p[0] for p in bbox)
            found.append((text_up, x_left, conf))

    # 最も確度の高いラベルを取る
    if found:
        found.sort(key=lambda x: x[2], reverse=True)
        label, x_local, conf = found[0]

        # song_5top_under_block の原点が song_3top_block 由来であることを反映
        # song_3top_block は song_1left の [0 : song_2h_left//6, :]
        # song_1left は img の [:, :song_w//2]
        x_global = x_local - 50  # 左半分の中での X → 元画像でも同じ

        # x_local を基準に song_3top_block を右端まで切り抜く
        song_3top_block = song_3top_block[:, x_global:]

    # 日本語 + 英語モードで song_3top_block を OCR し、難易度ラベルと曲名を抽出
    # （レベル数字は認識しない。レベルは表示・送信時にマスターデータから引く）
    reader_jp_en = get_jp_en_reader()
    results_full = reader_jp_en.readtext(song_3top_block)

    target_labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]

    difficulty_info = None
    other_texts = []

    for bbox, text, conf in results_full:
        y_center = sum(p[1] for p in bbox) / 4
        text_up = text.upper()

        if text_up in target_labels:
            difficulty_info = (text_up, y_center, bbox)
        elif not re.fullmatch(r"\d+(\.\d+)?", text.strip()):
            # 数字だけのテキスト（レベル表示等）は曲名候補から外す
            other_texts.append((text.strip(), y_center, bbox))

    # 画面上部の難易度ラベル。1人リザルトではこれを優先するが、マルチでは
    # 誰の難易度か分からないので使わず、プレイヤーごとに総ノーツ数で
    # 逆引きする（判定読み取り後の resolve_difficulties で確定）。
    label_difficulty = None
    song_title = None
    target = None

    if difficulty_info:
        _, diff_y, _ = difficulty_info
        label_difficulty = difficulty_info[0]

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
    if other_texts:
        song_title = match_song_title(target, [t for (t, _, _) in other_texts])

    # ジャケット照合が成功していれば、そちらを正とする
    if jacket_title:
        song_title = jacket_title

    # 画像のアスペクト比を調整して中央切り抜き
    h, w = img.shape[:2]
    target_w = int(5 / 3 * h)
    target_h = int(3 / 5 * w)
    if w > target_w:
        # 幅が広すぎる場合、中央から target_w の幅で切り抜き
        x_start = (w - target_w) // 2
        img = img[:, x_start : x_start + target_w]
        w = target_w
    if h > target_h:
        # 高さが高すぎる場合、中央から target_h の高さで切り抜き
        y_start = (h - target_h) // 2
        img = img[y_start : y_start + target_h, :]
        h = target_h
    # 1800x1080にリサイズ
    img = cv2.resize(img, (1800, 1080), interpolation=cv2.INTER_AREA)
    processed_img = img.copy()
    all_perfect_positions, all_miss_positions = [], []
    label_regions = []
    logging.info("perfect/miss 抽出処理開始")
    for _ in range(5):
        perfect_positions, miss_positions = extract_perfect_miss_positions(
            processed_img
        )
        all_perfect_positions.extend(perfect_positions)
        all_miss_positions.extend(miss_positions)
        if perfect_positions and miss_positions:
            break
        processed_img = blackout_positions(processed_img, perfect_positions)
        processed_img = blackout_positions(processed_img, miss_positions)
    # マルチなのに5人分に満たない場合、切断プレイヤーの薄いラベルを
    # tesseract が落とした可能性があるため EasyOCR で補完する
    # （切断者がカードから消えるのを防ぐ）
    label_pairs = pair_label_positions(
        all_perfect_positions, all_miss_positions)
    if 2 <= len(label_pairs) < 5:
        try:
            extra_perfect, extra_miss = detect_label_positions_easyocr(img)
            merged_perfect = merge_label_positions(
                all_perfect_positions, extra_perfect)
            merged_miss = merge_label_positions(
                all_miss_positions, extra_miss)
            supplemented = pair_label_positions(merged_perfect, merged_miss)
            if len(supplemented) > len(label_pairs):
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
    logging.info(
        f"抽出された perfect/miss の数: {len(all_perfect_positions)} / {len(all_miss_positions)}"
    )
    logging.info(f"生成されたラベル領域数: {len(label_regions)}")
    if not label_regions:
        logging.warning("ラベル領域が 0 件だったためスコア認識処理をスキップします")
    all_player_scores = []
    player_number = 1
    summary_lines = []

    # 前処理パラメータは固定リストを使う（旧 warmup 学習DBは廃止）
    saved_params = FIXED_PREPROCESS_PARAMS

    # パラメータがある場合はそれらを順に使う（最大10件）
    is_multi = len(label_regions) > 1
    for region, perfect_pos, miss_pos in region_entries:
        logging.info(f"Player_{player_number} の領域開始: {region}")
        x_label, y_label, square_width, square_height = region
        # マルチのみ名前（OCR＋切り抜き）を取得する。失敗しても判定認識は続ける
        player_name, name_image_b64 = (None, None)
        if is_multi:
            player_name, name_image_b64 = extract_player_name(
                img, perfect_pos, miss_pos, get_jp_en_reader)
        name_fields = {}
        if player_name:
            name_fields["name"] = player_name
        if name_image_b64:
            name_fields["name_image_base64"] = name_image_b64
        crop = img[y_label : y_label + square_height, x_label : x_label + square_width]
        if crop.size == 0:
            logging.warning(
                f"Player_{player_number}: crop.size == 0 でスキップされました"
            )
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
        saw_all_zero = False
        zero_token_count = 0
        nonzero_token_seen = False

        for attempt, chosen in enumerate(saved_params):
            threshold = chosen["threshold"]
            blur_ksize = chosen["blur_ksize"]
            contrast = chosen["contrast"]
            resize_ratio = chosen["resize_ratio"]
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

            if len(ocr_text_list) >= 5:
                try:
                    values = [int(ocr_text_list[i]) for i in range(5)]
                except (TypeError, ValueError) as e:
                    logging.warning(
                        f"[Player_{player_number}] OCR試行中に例外が発生（attempt={attempt}）: {e}"
                    )
                    continue
                if values[0] == 0 or values[1] >= values[0] * 1.5:
                    continue
                candidates.append((
                    values,
                    0.5 - attempt * 0.01,
                    f"fixed[{attempt}]",
                    list(ocr_text_list[:5]),
                ))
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

        chosen_values = None
        chosen_description = None
        counts_corrected = False
        if candidates and totals and sum(candidates[0][0]) not in totals:
            # 合計が総ノーツ数に合わない: 候補読み取り（lenient）も
            # 集めて、一致候補・残差補正で選別する
            try:
                for values, confidence in extract_counts_candidates(
                        right_half):
                    candidates.append(
                        (values, confidence, "lenient", None))
            except Exception as e:
                logging.warning(
                    f"[Player_{player_number}] 候補読み取りで例外: {e}")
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
            fallback_values = extract_counts_lenient(right_half, title=song_title)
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
        player_number += 1

    # ラベル領域が検出できなかった場合の最終フォールバック（ぼけ画像向け）
    if not label_regions:
        try:
            blur_result = handle_blur_fallback(img, song_title)
        except Exception as e:
            logging.warning(f"ぼけフォールバックで例外: {e}")
            blur_result = None
        if blur_result is not None:
            blur_result["api_version"] = API_VERSION
            return jsonify(blur_result)

    # 難易度をプレイヤーごとに確定する。マルチでは画面上部のラベルを
    # 全員にコピーせず、各人の判定合計（総ノーツ数）から個別に逆引き
    # する（切断・逆引き不能は None）。1人ではラベルを優先し、読めて
    # いなければ総ノーツ数で逆引きする。
    player_totals = [
        sum(ps[key] for key in ("perfect", "great", "good", "bad", "miss"))
        if "perfect" in ps
        else None
        for ps in all_player_scores
    ]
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
    if all_player_scores:
        logging.info(
            f"難易度確定: 曲名={song_title} ラベル={label_difficulty} "
            f"マルチ={is_multi} 結果={difficulties}"
        )

    response = {"results": all_player_scores, "api_version": API_VERSION}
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
