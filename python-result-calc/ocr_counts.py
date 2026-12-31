"""画像前処理、判定ラベル位置検出、判定カウントの読み取り。"""
import logging
import re
import threading
import time

import cv2
import numpy as np
import pytesseract

from count_correction import (
    choose_counts,
    collect_label_positions,
    find_all_perfect_banners,
)
from difficulty_resolve import (
    derive_difficulty_by_total_notes as _derive_difficulty_by_total_notes,
    load_total_notes_map,
)
from ocr_readers import reader
from ocr_speedup import (
    COUNTS_TESSERACT_THRESHOLDS,
    LABEL_RETRY_BAND_PARAM_LIMIT,
    LABEL_RETRY_FULL_PARAM_LIMIT,
    evaluate_tesseract_counts,
    label_band_bounds,
    offset_positions,
    should_retry_tesseract_counts,
    should_stop_lenient_recipes,
)
from trace_logic import (
    DEFAULT_THRESHOLDS,
    record_counts_lenient_early_stop,
    record_counts_tesseract,
    record_label_retry_attempt,
    timing_ocr_call,
    timing_stage,
)


def derive_difficulty_by_total_notes(title, total_notes):
    """曲名と判定カウント合計から難易度を逆引きする。一意に決まらなければ None。

    実体は difficulty_resolve（単体テスト可能な形に切り出し済み）。
    レベルは認識・保存せず、表示・送信時にマスターデータから引く。
    """
    return _derive_difficulty_by_total_notes(
        title, total_notes, load_total_notes_map()
    )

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
