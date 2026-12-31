"""ジャケット画像の pHash 照合による曲特定。"""
import json
import logging
import os
import threading
import time

import cv2
import numpy as np

from jacket_crop import detect_jacket_crop_with_info
from trace_logic import (
    DEFAULT_THRESHOLDS,
    MAX_JACKET_CANDIDATES,
    select_jacket_candidate,
)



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


def start_jacket_hash_refresher():
    """ジャケット参照ハッシュの定期再構築スレッドを開始する。"""
    threading.Thread(target=_jacket_hash_refresher, daemon=True).start()
