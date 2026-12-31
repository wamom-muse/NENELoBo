"""対戦（ランクマッチ）画面の判定と左側プレイヤーの読み取り。"""
import logging
import math

import cv2

from difficulty_resolve import load_total_notes_map
from jacket_crop import detect_jacket_crop_with_info
from jacket_match import analyze_song_by_jacket
from ocr_counts import (
    derive_difficulty_by_total_notes,
    extract_counts_lenient,
    try_tesseract_counts,
)
from ocr_readers import reader
from ocr_speedup import (
    VERSUS_LABEL_OCR_CANVAS_SIZE,
    extract_versus_label_boxes,
    should_fallback_versus_labels,
)
from trace_attach import (
    _difficulty_trace,
    _master_charts_for_titles,
    _trace_counts_candidates,
    _trace_jacket,
)
from trace_logic import (
    normalized_box,
    record_versus_check,
    timing_ocr_call,
    timing_stage,
)
from versus_check import classify_versus_tokens, scaled_strip_size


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
