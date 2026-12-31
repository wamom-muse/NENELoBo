"""ぼやけた画面向けのラベル探索フォールバックとデバッグ描画。"""
import logging
import math
import re

import cv2

from difficulty_resolve import load_total_notes_map
from ocr_counts import (
    _unsharp,
    derive_difficulty_by_total_notes,
    extract_counts_candidates_detailed,
    select_counts,
)
from ocr_readers import reader
from ocr_speedup import (
    BLUR_LABEL_OCR_CANVAS_SIZE,
    label_band_bounds,
    select_fuzzy_label_pair,
    should_skip_unsharp,
)
from trace_attach import _difficulty_trace, _trace_counts_candidates
from trace_logic import (
    DEFAULT_THRESHOLDS,
    normalized_box,
    normalized_xywh,
    record_blur_label_search,
    timing_ocr_call,
    timing_stage,
)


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
