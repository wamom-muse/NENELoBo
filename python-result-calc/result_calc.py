import base64
import glob
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import struct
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

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
)

app = Flask(__name__)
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


_LEVEL_MAP = None


def load_level_map():
    """musics.json と musicDifficulties.json から (曲名, 難易度) -> playLevel の表を作る。

    レベルはマスターデータで一意に決まる値なので、画像からの数字OCRより
    こちらを正とする。初回だけ読み込んでキャッシュする。
    """
    global _LEVEL_MAP
    if _LEVEL_MAP is not None:
        return _LEVEL_MAP
    level_map = {}
    try:
        with open("/app/assets/musics.json", encoding="utf-8") as f:
            musics = json.load(f)
        title_by_id = {m["id"]: m["title"] for m in musics if m.get("title")}
        with open("/app/assets/musicDifficulties.json", encoding="utf-8") as f:
            diffs = json.load(f)
        for d in diffs:
            title = title_by_id.get(d.get("musicId"))
            if title and d.get("musicDifficulty") and d.get("playLevel") is not None:
                level_map[(title, str(d["musicDifficulty"]).upper())] = d["playLevel"]
        logging.info(f"レベル表を読み込んだ: {len(level_map)} 件")
    except Exception as e:
        logging.warning(f"レベル表の読み込みに失敗: {e}")
    _LEVEL_MAP = level_map
    return _LEVEL_MAP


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


def detect_jacket_crop(img):
    """リザルト画面左上のジャケット（ピンク枠）を検出し、内側の画像を返す。"""
    h, w = img.shape[:2]
    region = img[: int(h * 0.20), : int(w * 0.19)]
    b = region[:, :, 0].astype(int)
    g = region[:, :, 1].astype(int)
    r = region[:, :, 2].astype(int)
    mask = (r > 200) & (g > 70) & (g < 180) & (b > 170)
    ys, xs = np.nonzero(mask)
    if len(xs) < 100:
        return None
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    bw, bh = x1 - x0 + 1, y1 - y0 + 1
    if bw < 40 or bh < 40 or not (0.75 <= bw / bh <= 1.33):
        return None
    pad_x = int(bw * 0.06)
    pad_y = int(bh * 0.06)
    return img[y0 + pad_y : y1 + 1 - pad_y, x0 + pad_x : x1 + 1 - pad_x]


def match_song_by_jacket(img):
    """ジャケット照合で曲名を返す。確信が持てなければ None。"""
    with _jacket_lock:
        hashes = dict(_jacket_hashes)
    if not hashes:
        return None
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


def warmup_loop():
    base_interval = 5  # 初期は5秒間隔でチェック（必要に応じて）
    while True:
        now = datetime.now(timezone(timedelta(hours=9)))

        # 成功レコードの数を確認して間隔を調整
        try:
            conn = sqlite3.connect("/app/data/warmup_success_params.sqlite")
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM warmup_params WHERE success_count >= 2")
            success_count = c.fetchone()[0]
            conn.close()
        except Exception:
            success_count = 0

        # 学習の進み具合に応じて sleep 間隔を変化させる（最大5分まで）
        min_interval = 60  # 秒
        max_interval = 300  # 秒（＝5分）
        max_success = 20000

        # Swap the order so that the condition for max_interval==300 is checked first if needed
        ratio = min(success_count / max_success, 1.0)
        sleep_interval = min_interval + int((max_interval - min_interval) * ratio)

        # 新しい条件ブロック: sleep_interval >= 300 の場合のみ5分ごとのタイミングを厳密にする
        if sleep_interval >= 300:
            if now.minute % 5 == 0 and now.second == 0:
                warmup_and_check_all_images()
                time.sleep(1)  # 秒ずれ防止
        else:
            warmup_and_check_all_images()

        time.sleep(sleep_interval)


def start_warmup_thread():
    thread = threading.Thread(target=warmup_loop, daemon=True)
    thread.start()


def init_warmup_db(db_path="/app/data/warmup_success_params.sqlite"):
    need_create = not os.path.exists(db_path)

    # タイムアウトを設定して接続
    conn = sqlite3.connect(db_path, timeout=10)  # 10秒のタイムアウト
    try:
        cursor = conn.cursor()

        if need_create:
            cursor.execute("""
                CREATE TABLE warmup_params (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    threshold INTEGER,
                    blur INTEGER,
                    contrast_scaled INTEGER,
                    resize_ratio_scaled INTEGER,
                    gaussian_blur INTEGER,
                    use_clahe INTEGER,
                    success_count INTEGER DEFAULT 0,
                    total_count INTEGER DEFAULT 0,
                    UNIQUE(threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe)
                )
            """)
            conn.commit()
        else:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='warmup_params'"
            )
            if cursor.fetchone() is None:
                cursor.execute("""
                    CREATE TABLE warmup_params (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        threshold INTEGER,
                        blur INTEGER,
                        contrast_scaled INTEGER,
                        resize_ratio_scaled INTEGER,
                        gaussian_blur INTEGER,
                        use_clahe INTEGER,
                        success_count INTEGER DEFAULT 0,
                        total_count INTEGER DEFAULT 0,
                        UNIQUE(threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe)
                    )
                """)
                conn.commit()

    except sqlite3.Error as e:
        print(f"SQLite error: {e}")
    finally:
        cursor.close()  # 明示的にカーソルを閉じる
        conn.close()  # 明示的にコネクションを閉じる


def decode_sqlite_int(val):
    if isinstance(val, bytes):
        return struct.unpack("<q", val)[
            0
        ]  # SQLite INTEGER は 8バイトリトルエンディアン
    return int(val)


def get_random_prob(param_db_path="/app/data/warmup_success_params.sqlite"):
    try:
        conn = sqlite3.connect(param_db_path)
        c = conn.cursor()
        # 成功回数2回以上のレコード数を取得
        c.execute("SELECT COUNT(*) FROM warmup_params WHERE success_count >= 2")
        count = c.fetchone()[0]
        conn.close()
    except Exception:
        return 1.0
    max_count = 20000
    if count >= max_count:
        return 0.1
    else:
        # 線形に0.9減らす
        return 1.0 - 0.9 * (count / max_count)


def float_to_stored_int(val: float) -> int:
    """小数を逆順で整数に変換（例: 1.2 → 21）"""
    whole = int(val)
    decimal = int((val - whole) * 10)
    return decimal * 10 + whole


def stored_int_to_float(stored: int) -> float:
    """保存された整数を小数に戻す（例: 21 → 1.2）"""
    whole = stored % 10
    decimal = stored // 10
    return whole + decimal / 10


def warmup_and_check_all_images():
    warmup_dir = "/app/data/warmup"
    param_db_path = "/app/data/warmup_success_params.sqlite"
    if not os.path.isdir(warmup_dir):
        logging.warning(f"[Warmup] フォルダが存在しません: {warmup_dir}")
        return

    extensions = ["*.png", "*.PNG", "*.jpg", "*.JPG", "*.jpeg", "*.JPEG"]
    png_files = []
    for ext in extensions:
        png_files.extend(glob.glob(os.path.join(warmup_dir, ext)))
    png_files = sorted(png_files)
    if not png_files:
        logging.warning(f"[Warmup] ファイルが見つかりません: {warmup_dir}")
        return

    # ランダムに10枚の画像を選択
    np.random.shuffle(png_files)
    png_files = png_files[:10]

    jst = timezone(timedelta(hours=9))
    now = datetime.now(jst).strftime("%Y-%m-%d %H:%M:%S")

    mistake_count = 0

    for img_path in png_files:
        label_regions = []
        fname = os.path.basename(img_path)
        name, _ = os.path.splitext(fname)
        try:
            expected = list(map(int, name.split("-")))
            if len(expected) != 5:
                logging.warning(f"[Warmup] 無効なファイル名形式: {fname}")
                mistake_count += 1
                continue
        except Exception as e:
            logging.warning(f"[Warmup] ファイル名解析失敗: {fname} → {e}")
            mistake_count += 1
            continue

        img = cv2.imread(img_path, cv2.IMREAD_COLOR)
        if img is None:
            logging.warning(f"[Warmup] 読み込み失敗: {fname}")
            mistake_count += 1
            continue

        # 解像度を下げてメモリ使用量を削減
        img = cv2.resize(img, (900, 540), interpolation=cv2.INTER_AREA)

        processed_img = img.copy()
        all_perfect_positions, all_miss_positions = [], []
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
        for perfect_pos, miss_pos in zip(all_perfect_positions, all_miss_positions):
            x_perfect, y_perfect, _, _ = perfect_pos
            _, y_miss, _, h_miss = miss_pos
            base_length = (y_miss + h_miss) - y_perfect
            square_width = int(base_length * 1.3)
            square_height = int(base_length * 1.2)
            x_label = max(0, x_perfect - int(base_length * 0.1))
            y_label = max(0, y_perfect - int(base_length * 0.1))
            label_regions.append((x_label, y_label, square_width, square_height))
        label_regions.sort(key=lambda r: r[0])

        if not label_regions:
            logging.warning(f"[Warmup] ラベル領域が0件のためスキップ: {fname}")
            mistake_count += 1
            continue
        for region in label_regions:
            x, y, w_, h_ = region
            crop = img[y : y + h_, x : x + w_]
            if crop.size == 0:
                continue
            right_half = crop[:, crop.shape[1] // 2 :]

        success = False

        # SQLiteからパラメータ候補を取得
        if os.path.exists(param_db_path):
            conn = sqlite3.connect(param_db_path)
            c = conn.cursor()
            c.execute(
                "SELECT id, threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe, success_count, total_count FROM warmup_params"
            )
            rows = c.fetchall()
            conn.close()
        else:
            rows = []

        # 既存パラメータを元に探索精度を段階的に広げる
        expanded_rows = []
        # 定数の定義
        MAX_SUCCESS_COUNT = 30  # 実績の十分な基準値

        # 成功率計算式の修正
        for row in rows:
            (
                row_id,
                th,
                bl,
                contrast_scaled,
                resize_ratio_scaled,
                gb,
                uc,
                success_count,
                total_count,
            ) = row
            if total_count == 0:
                continue

            effective_success = min(success_count, MAX_SUCCESS_COUNT)
            success_rate = (success_count / total_count) * (
                success_count / (success_count + 5)
            )

            # 0.1単位の基本行は常に含める
            expanded_rows.append(row)

            # 条件に応じて精度を上げて追加
            if total_count >= 10 and success_rate > 0.6:
                for delta_c in [-5, 0, 5]:
                    for delta_r in [-5, 0, 5]:
                        new_contrast_scaled = (
                            contrast_scaled + delta_c
                        )  # 0.01単位で調整（×100）
                        new_resize_ratio_scaled = resize_ratio_scaled + delta_r
                        if delta_c != 0 or delta_r != 0:
                            expanded_rows.append(
                                (
                                    row_id,
                                    th,
                                    bl,
                                    new_contrast_scaled,
                                    new_resize_ratio_scaled,
                                    gb,
                                    uc,
                                    success_count,
                                    total_count,
                                )
                            )
        rows = expanded_rows

        chosen_row = None

        rand_val = np.random.rand()
        use_ucb = rand_val < 0.2 and rows  # 20%の確率でUCBを使用
        use_low_count = (
            0.2 <= rand_val < 0.6 and rows
        )  # 40%の確率で低カウント優先、残りはランダム

        if use_ucb:
            total_trials = sum(row[-1] for row in rows) or 1
            best_score = -float("inf")
            best_rows = []

            for row in rows:
                (
                    _,
                    th,
                    bl,
                    contrast_scaled,
                    resize_ratio_scaled,
                    gb,
                    uc,
                    success_count,
                    total_count,
                ) = row
                if total_count == 0 or (success_count == 0 and total_count > 10):
                    continue

                average = success_count / total_count
                weight = success_count / (success_count + 5)
                weighted_average = average * weight

                ucb_score = (
                    weighted_average
                    + 1.0 / (1 + total_count)
                    + math.sqrt(2 * math.log(total_trials) / total_count)
                )

                if ucb_score > best_score:
                    best_score = ucb_score
                    best_rows = [row]
                elif ucb_score == best_score:
                    best_rows.append(row)

            if best_rows:
                chosen_row = best_rows[np.random.randint(len(best_rows))]

        elif use_low_count:
            # トータルカウントが少ない順にソートして上位100個からランダム選択
            sorted_rows = sorted(rows, key=lambda r: r[8])  # total_countがインデックス8
            top_100 = sorted_rows[:100]
            if top_100:
                chosen_row = top_100[np.random.randint(len(top_100))]

        if chosen_row:
            _, th, bl, contrast_scaled, resize_ratio_scaled, gb, uc, _, _ = chosen_row
            contrast = stored_int_to_float(contrast_scaled)
            resize_ratio = stored_int_to_float(resize_ratio_scaled)
            threshold = decode_sqlite_int(th)
            blur_ksize = decode_sqlite_int(bl)
            gaussian_blur_ksize = decode_sqlite_int(gb)
            use_clahe = bool(decode_sqlite_int(uc))
        else:
            threshold = np.random.randint(100, 220)
            blur_ksize = np.random.choice([1, 3, 5, 7, 9])
            contrast = np.random.uniform(0.6, 2.0)
            resize_ratio = np.random.uniform(0.6, 1.6)
            gaussian_blur_ksize = np.random.choice([0, 1, 3, 5, 7, 9])
            use_clahe = np.random.rand() < 0.5

        contrast_scaled = float_to_stored_int(contrast)
        resize_ratio_scaled = float_to_stored_int(resize_ratio)

        # OCR処理
        preprocessed = preprocess_image_for_ocr(
            right_half,
            threshold,
            blur_ksize,
            contrast,
            resize_ratio,
            gaussian_blur_ksize=gaussian_blur_ksize,
            use_clahe=use_clahe,
        )
        ocr_result = extract_score_with_easyocr(preprocessed)
        # 結果確認
        if len(ocr_result) >= 5:
            try:
                ocr_nums = list(map(int, ocr_result[:5]))
                if ocr_nums == expected:
                    success = True
                    # 成功パラメータの挿入（存在しなければ）
                    try:
                        conn = sqlite3.connect(param_db_path)
                        c = conn.cursor()
                        c.execute(
                            """
                            INSERT OR IGNORE INTO warmup_params (
                                threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe, success_count, total_count
                            ) VALUES (?, ?, ?, ?, ?, ?, 0, 0)
                        """,
                            (
                                threshold,
                                blur_ksize,
                                contrast_scaled,
                                resize_ratio_scaled,
                                gaussian_blur_ksize,
                                int(use_clahe),
                            ),
                        )
                        c.execute(
                            """
                            UPDATE warmup_params
                            SET success_count = success_count + 1,
                                total_count = total_count + 1
                            WHERE threshold = ? AND blur = ? AND contrast_scaled = ? AND resize_ratio_scaled = ?
                            AND gaussian_blur = ? AND use_clahe = ?
                        """,
                            (
                                threshold,
                                blur_ksize,
                                contrast_scaled,
                                resize_ratio_scaled,
                                gaussian_blur_ksize,
                                int(use_clahe),
                            ),
                        )
                        conn.commit()
                        conn.close()
                    except Exception as e:
                        logging.warning(f"[Warmup] SQLite成功統計保存失敗: {e}")
            except Exception as e:
                mistake_count += 1

        if not success:
            mistake_count += 1

            try:
                conn = sqlite3.connect(param_db_path)
                c = conn.cursor()

                if chosen_row:
                    # 既存の行を更新
                    c.execute(
                        """
                        INSERT OR IGNORE INTO warmup_params (
                            threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe, success_count, total_count
                        ) VALUES (?, ?, ?, ?, ?, ?, 0, 0)
                    """,
                        (
                            threshold,
                            blur_ksize,
                            contrast_scaled,
                            resize_ratio_scaled,
                            gaussian_blur_ksize,
                            int(use_clahe),
                        ),
                    )

                    c.execute(
                        """
                        UPDATE warmup_params
                        SET total_count = total_count + 1
                        WHERE threshold = ? AND blur = ? AND contrast_scaled = ? AND resize_ratio_scaled = ?
                        AND gaussian_blur = ? AND use_clahe = ?
                    """,
                        (
                            threshold,
                            blur_ksize,
                            contrast_scaled,
                            resize_ratio_scaled,
                            gaussian_blur_ksize,
                            int(use_clahe),
                        ),
                    )
                else:
                    # 新規ランダム生成パラメータとしてINSERTまたはUPDATE
                    c.execute(
                        """
                        INSERT INTO warmup_params (
                            threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe, success_count, total_count
                        ) VALUES (?, ?, ?, ?, ?, ?, 0, 1)
                        ON CONFLICT(threshold, blur, contrast_scaled, resize_ratio_scaled, gaussian_blur, use_clahe) DO UPDATE SET
                            total_count = total_count + 1
                    """,
                        (
                            threshold,
                            blur_ksize,
                            contrast_scaled,
                            resize_ratio_scaled,
                            gaussian_blur_ksize,
                            int(use_clahe),
                        ),
                    )

                conn.commit()
                conn.close()
            except Exception as e:
                logging.warning(f"[Warmup] SQLite失敗統計更新失敗: {e}")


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
    def get_saved_params():
        saved_params = []
        db_path = "/app/data/warmup_success_params.sqlite"
        try:
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("""
                SELECT *,
                    CASE WHEN total_count = 0 THEN 0 ELSE CAST(success_count AS FLOAT)/total_count END AS success_rate
                FROM warmup_params
                WHERE total_count > 0
                ORDER BY success_rate DESC
                LIMIT 10
            """)
            saved_params = [dict(row) for row in cur.fetchall()]
            conn.close()
        except Exception as e:
            logging.warning(f"[extract] SQLite 読み込み失敗: {e}")
        return saved_params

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

    # 2回目（SQLiteからパラメータ取得して再前処理）
    saved_params = get_saved_params()

    def to_int_safe(val):
        if isinstance(val, bytes):
            return int.from_bytes(val, byteorder="little")
        return int(val)

    for params in saved_params:
        try:
            blur_ksize = to_int_safe(params.get("blur", 0))
            threshold = to_int_safe(params.get("threshold", 128))
            contrast_scaled = to_int_safe(params.get("contrast_scaled", 10))
            resize_ratio_scaled = to_int_safe(params.get("resize_ratio_scaled", 10))
            contrast = stored_int_to_float(contrast_scaled)
            resize_ratio = stored_int_to_float(resize_ratio_scaled)
            gaussian_blur = to_int_safe(params.get("gaussian_blur", 0))
            use_clahe = bool(params.get("use_clahe", False))

            processed = preprocess_image_for_ocr(
                image,
                threshold,
                blur_ksize,
                contrast,
                resize_ratio,
                gaussian_blur_ksize=gaussian_blur,
                use_clahe=use_clahe,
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


def extract_score_with_easyocr(image):
    results = reader.readtext(image, detail=0)
    numbers = [re.sub(r"\D", "", text) for text in results]
    numbers = [num for num in numbers if num]
    return numbers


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


def to_int_safe(value):
    if isinstance(value, bytes):
        return int.from_bytes(value, byteorder="little")
    return int(value)


def to_float_safe(value, scale=1.0):
    if isinstance(value, bytes):
        return int.from_bytes(value, byteorder="little") / scale
    return float(value) / scale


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


@app.route("/ocr", methods=["POST"])
def ocr_endpoint():
    if "image" not in request.files:
        logging.error("No image uploaded")
        return jsonify({"error": "No image uploaded"}), 400

    file = request.files["image"]

    # MIMEタイプチェック
    if file.mimetype not in ["image/png", "image/jpeg"]:
        logging.error("Invalid file type")
        return jsonify(
            {"error": "Invalid file type. Only PNG and JPEG are allowed."}
        ), 400

    # 最大ファイルサイズのチェック
    if file.content_length > 10 * 1024 * 1024:
        logging.error("File too large")
        return jsonify({"error": "File too large. Maximum size is 10MB."}), 400

    try:
        in_memory_file = BytesIO()
        file.save(in_memory_file)
        data = np.frombuffer(in_memory_file.getvalue(), dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)

        if img is None:
            logging.error("Image could not be decoded")
            return jsonify({"error": "Could not decode the image."}), 400

        logging.info(f"Image loaded successfully: img.shape={img.shape}")
    except Exception as e:
        logging.error(f"Error processing image: {str(e)}")
        return jsonify({"error": "An error occurred while processing the image."}), 500

    logging.info(
        f"画像読み込み成功: img.shape={img.shape if img is not None else 'None'}"
    )
    # debug フラグはクエリ引数またはフォームから受け取れる（例: ?debug=1）
    debug_param = request.args.get("debug", request.form.get("debug", "0"))
    debug = str(debug_param).lower() in ("1")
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

    # 日本語 + 英語モードで song_3top_block を OCR し、3つのラベル（難易度・レベル値・曲名）を抽出
    reader_jp_en = get_jp_en_reader()
    results_full = reader_jp_en.readtext(song_3top_block)

    target_labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]

    difficulty_info = None
    numeric_candidates = []
    other_texts = []

    for bbox, text, conf in results_full:
        y_center = sum(p[1] for p in bbox) / 4
        text_up = text.upper()

        if text_up in target_labels:
            difficulty_info = (text_up, y_center, bbox)
        else:
            # 数字ラベル候補
            if re.fullmatch(r"\d+(\.\d+)?", text.strip()):
                numeric_candidates.append((text.strip(), y_center, bbox))
            else:
                other_texts.append((text.strip(), y_center, bbox))

    song_difficulty = None
    song_level = None
    song_title = None
    target = None

    if difficulty_info:
        _, diff_y, _ = difficulty_info
        song_difficulty = difficulty_info[0]

        # レベル（数字）は難易度と最も y が近いもの
        if numeric_candidates:
            numeric_candidates.sort(key=lambda x: abs(x[1] - diff_y))
            numeric_text = numeric_candidates[0][0]
            numbers = re.findall(r"\d+", numeric_text)
            song_level = numbers[-1] if numbers else None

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

    # 難易度が読めなかった場合、曲名とレベル数字から逆引きする
    # （その曲のレベル表で、読めた数字に一致する難易度が1つだけのときのみ）
    if song_title and not song_difficulty and numeric_candidates:
        level_values = set()
        for text, _, _ in numeric_candidates:
            for num in re.findall(r"\d+", text):
                level_values.add(int(num))
        matched = {
            d
            for lv in level_values
            for (t, d), play_level in load_level_map().items()
            if t == song_title and play_level == lv
        }
        if len(matched) == 1:
            song_difficulty = matched.pop()
            logging.info(f"難易度をレベルから逆引き: {song_difficulty}")

    # レベルはマスターデータから引く（数字OCRは不安定なため、引けたらそちらを正とする）
    if song_title and song_difficulty:
        master_level = load_level_map().get((song_title, song_difficulty))
        if master_level is not None:
            song_level = master_level
    if isinstance(song_level, str) and song_level.isdigit():
        song_level = int(song_level)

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
    for perfect_pos, miss_pos in zip(all_perfect_positions, all_miss_positions):
        x_perfect, y_perfect, _, _ = perfect_pos
        _, y_miss, _, h_miss = miss_pos
        base_length = (y_miss + h_miss) - y_perfect
        square_width = int(base_length * 1.3)
        square_height = int(base_length * 1.2)
        x_label = max(0, x_perfect - int(base_length * 0.1))
        y_label = max(0, y_perfect - int(base_length * 0.1))
        label_regions.append((x_label, y_label, square_width, square_height))
    label_regions.sort(key=lambda r: r[0])
    logging.info(
        f"抽出された perfect/miss の数: {len(all_perfect_positions)} / {len(all_miss_positions)}"
    )
    logging.info(f"生成されたラベル領域数: {len(label_regions)}")
    if not label_regions:
        logging.warning("ラベル領域が 0 件だったためスコア認識処理をスキップします")
    all_player_scores = []
    player_number = 1
    summary_lines = []

    # SQLiteから最も安定しているパラメータを取得（成功率＝success_count/total_countが最大）
    saved_params = []
    db_path = "/app/data/warmup_success_params.sqlite"
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        # 成功率でソート（total_count=0防止にCASE文）、上位10件取得
        cur.execute("""
            SELECT *,
                CASE
                    WHEN total_count = 0 THEN 0
                    ELSE (CAST(success_count AS FLOAT) / total_count) *
                        (CAST(success_count AS FLOAT) / (success_count + 5))
                END AS weighted_score
            FROM warmup_params
            WHERE total_count > 5
            ORDER BY weighted_score DESC
            LIMIT 10
        """)
        saved_params = [dict(row) for row in cur.fetchall()]
        conn.close()
        if not saved_params:
            raise ValueError("安定したパラメータが見つかりません")
    except Exception as e:
        logging.warning(f"[Retry-OCR] 成功パラメータDB読み込み失敗または未取得: {e}")
        saved_params = []

    # パラメータがある場合はそれらを順に使う（最大10件）
    for region in label_regions:
        logging.info(f"Player_{player_number} の領域開始: {region}")
        x_label, y_label, square_width, square_height = region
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

        for attempt, chosen in enumerate(saved_params):
            threshold = to_int_safe(chosen["threshold"])
            blur_ksize = to_int_safe(chosen["blur"])
            contrast = stored_int_to_float(chosen["contrast_scaled"])
            resize_ratio = stored_int_to_float(chosen["resize_ratio_scaled"])
            gaussian_blur_ksize = to_int_safe(chosen.get("gaussian_blur", 0))
            use_clahe = bool(chosen.get("use_clahe", False))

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

            if len(ocr_text_list) >= 5:
                try:
                    perfect_val = int(ocr_text_list[0])
                    great_val = int(ocr_text_list[1])
                    good_val = int(ocr_text_list[2])
                    bad_val = int(ocr_text_list[3])
                    miss_val = int(ocr_text_list[4])

                    if perfect_val == 0 or (
                        perfect_val > 0 and great_val >= perfect_val * 1.5
                    ):
                        continue

                    score_raw = (
                        perfect_val * 3
                        + great_val * 2
                        + good_val * 1
                        + bad_val * 0
                        + miss_val * 0
                    )
                    score = math.floor(score_raw)
                    ocr_success = True

                    if debug:
                        _, crop_buf = cv2.imencode(".png", right_half)
                        debug_crop_b64 = base64.b64encode(crop_buf.tobytes()).decode(
                            "utf-8"
                        )
                        _, pre_buf = cv2.imencode(".png", preprocessed_right)
                        debug_pre_b64 = base64.b64encode(pre_buf.tobytes()).decode(
                            "utf-8"
                        )
                        debug_params = {
                            "threshold": threshold,
                            "blur_ksize": blur_ksize,
                            "contrast": round(contrast, 3),
                            "resize_ratio": round(resize_ratio, 3),
                            "gaussian_blur": gaussian_blur_ksize,
                            "use_clahe": use_clahe,
                        }

                    all_player_scores.append(
                        {
                            "song_difficulty": song_difficulty,
                            "song_title": song_title,
                            "song_level": song_level,
                            "player": player_number,
                            "perfect": perfect_val,
                            "great": great_val,
                            "good": good_val,
                            "bad": bad_val,
                            "miss": miss_val,
                            "score": score,
                        }
                    )
                    summary_lines.append(
                        f"Player_{player_number}: 状態=正常 \n-# PERFECT={perfect_val}, GREAT={great_val}, GOOD={good_val}, BAD={bad_val}, MISS={miss_val}, スコア={score}"
                    )
                    break
                except Exception as e:
                    logging.warning(
                        f"[Player_{player_number}] OCR試行中に例外が発生（attempt={attempt}）: {e}"
                    )
                    continue

        if not ocr_success:
            all_player_scores.append(
                {
                    "player": player_number,
                    "error": "スコア認識に失敗（すべての候補でNG）",
                    "ocr_result": ocr_text_list,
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

    response = {"results": all_player_scores}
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


if __name__ == "__main__":
    # EasyOCRモデルの初期化を遅延実行に変更
    logging.info("[Startup] OCR APIサーバー起動")
    init_warmup_db()
    logging.info("[Startup] ウォームアップDB初期化完了")
    warmup_and_check_all_images()
    logging.info("[Startup] ウォームアップ処理完了")
    start_warmup_thread()
    logging.info("[Startup] ウォームアップスレッド開始")
    app.run(host="0.0.0.0", port=53744)
