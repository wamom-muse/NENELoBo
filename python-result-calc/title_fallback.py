"""曲名が通常経路で取れなかった画像向けの広域フォールバック。

通常の曲情報ブロック（左半分・上1/6）とジャケット探索
（左19%・上20%）は、portrait の上下余白や multi の中央配置では
対象を外すことがある。このモジュールは最終曲名が null の場合だけ
呼ばれ、上部帯の複数ウィンドウでジャケット枠を探し、上35%を
全幅 OCR して曲名候補を作り直す。

採用条件は通常経路と同じ pHash 距離・margin と曲名候補選別を使う。
複数ウィンドウで別々の曲が競合した場合は安全側に倒して null を
維持する。EasyOCR / OpenCV へ直接依存せず、解析関数と reader は
呼び出し側から注入する。
"""

import re

import numpy as np

from jacket_crop import detect_jacket_crop_with_info
from trace_logic import select_jacket_candidate

DIFFICULTY_LABELS = (
    "EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND",
)

# ジャケット枠は画面幅の1割前後。幅22%のウィンドウを13%刻みで
# ずらすと、左・中央・右のどこにあっても枠全体が入る窓がある。
# y は通常上部、少し下、portrait のコンテンツ開始位置（上27%付近）
# を含む3段だけに抑える。
JACKET_X_RANGES = tuple(
    (round(start, 2), round(start + 0.22, 2))
    for start in (0.0, 0.13, 0.26, 0.39, 0.52, 0.65, 0.78)
)
JACKET_Y_RANGES = ((0.0, 0.22), (0.08, 0.32), (0.18, 0.42))

TITLE_OCR_Y_RANGE = (0.0, 0.35)

_UI_TOKENS = {
    "RESULT", "SCORE", "COMBO", "FULLCOMBO", "FULL", "CLEAR",
    "PERFECT", "GREAT", "GOOD", "BAD", "MISS", "MAXCOMBO",
    "NEWRECORD", "RANK", "TOTAL", "NOTES",
}


def maybe_run_title_fallback(primary_title, runner):
    """通常経路で曲名が取れていれば runner を呼ばない。"""
    if primary_title:
        return {
            "executed": False,
            "reason": "primary_title_found",
            "selected": primary_title,
            "jacket_analysis": None,
            "title_analysis": None,
            "label_difficulty": None,
            "difficulty_label_candidates": [],
            "trace": {
                "executed": False,
                "reason": "primary_title_found",
            },
        }
    return runner()


def _magenta_mask(r, g, b):
    """対戦画面で使うマゼンタ枠マスク。"""
    return (r > 170) & (g < 110) & (b > 200)


def _downscale_by_stride(img, max_width=1600, max_height=1600):
    """色を保ったまま間引き、元座標への倍率も返す。"""
    h, w = img.shape[:2]
    step = 1
    while w // (step + 1) >= 1 and (
            w / (step + 1) > max_width or h / (step + 1) > max_height):
        step += 1
    # 上の条件だけでは step=1 のまま上限を超える場合があるため補正する。
    while w / step > max_width or h / step > max_height:
        step += 1
    if step == 1:
        return img, 1
    return img[::step, ::step], step


def _scale_box(box, scale):
    if not box:
        return None
    return tuple(int(round(float(value) * scale)) for value in box[:4])


def _scale_crop_info(info, scale):
    scaled = dict(info or {})
    for key in ("search_box", "bbox", "frame_bbox"):
        if scaled.get(key):
            scaled[key] = _scale_box(scaled[key], scale)
    return scaled


def _box_iou(a, b):
    if not a or not b:
        return 0.0
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    intersection = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(0, ax1 - ax0) * max(0, ay1 - ay0)
    area_b = max(0, bx1 - bx0) * max(0, by1 - by0)
    union = area_a + area_b - intersection
    return intersection / union if union else 0.0


def detect_wide_jacket_crops(img):
    """上部帯の複数ウィンドウでジャケット枠候補を探す。

    戻り値は試行ごとの dict のリスト。crop が取れた試行だけ
    ``crop`` を持ち、同一枠の重複は ``duplicate`` として残すが
    照合対象からは外せるようにする。
    """
    search_img, scale = _downscale_by_stride(img)
    attempts = []
    unique_frames = []

    for y_range in JACKET_Y_RANGES:
        for x_range in JACKET_X_RANGES:
            for mask_kind, mask_fn in (
                    ("pink_or_dim", None), ("magenta", _magenta_mask)):
                crop, info = detect_jacket_crop_with_info(
                    search_img,
                    x_range=x_range,
                    y_range=y_range,
                    mask_fn=mask_fn,
                )
                scaled_info = _scale_crop_info(info, scale)
                attempt = {
                    "x_range": list(x_range),
                    "y_range": list(y_range),
                    "mask_kind": mask_kind,
                    "method": scaled_info.get("method"),
                    "failure_reason": scaled_info.get("failure_reason"),
                    "mask_pixels": scaled_info.get("mask_pixels") or 0,
                    "search_box": scaled_info.get("search_box"),
                    "frame_bbox": scaled_info.get("frame_bbox"),
                    "bbox": scaled_info.get("bbox"),
                    "crop_info": scaled_info,
                    "crop": crop,
                    "duplicate": False,
                }
                if crop is not None and scaled_info.get("frame_bbox"):
                    frame = scaled_info["frame_bbox"]
                    if any(_box_iou(frame, known) >= 0.7
                           for known in unique_frames):
                        attempt["duplicate"] = True
                    else:
                        unique_frames.append(frame)
                attempts.append(attempt)
                # 通常マスク（ピンク＋暗転紫）で取れた窓は、
                # マゼンタでもう一度探さない。
                if mask_kind == "pink_or_dim" and crop is not None:
                    break
    return attempts


def _best_candidate(analysis):
    candidates = [
        c for c in (analysis or {}).get("candidates") or []
        if c.get("title")
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""),
    )


def _merged_jacket_analysis(analyses, *, selected, reason, crop_info):
    """複数ウィンドウの候補を曲ごとに最小距離でまとめる。"""
    best_by_title = {}
    candidate_total = 0
    reference_count = 0
    thresholds = None
    for analysis in analyses or []:
        candidate_total = max(
            candidate_total, analysis.get("candidate_total") or 0)
        reference_count = max(
            reference_count, analysis.get("reference_count") or 0)
        thresholds = thresholds or analysis.get("thresholds")
        for candidate in analysis.get("candidates") or []:
            title = candidate.get("title")
            if not title:
                continue
            current = best_by_title.get(title)
            if current is None or (
                    candidate.get("distance", 10 ** 9)
                    < current.get("distance", 10 ** 9)):
                best_by_title[title] = dict(candidate)
    candidates = sorted(
        best_by_title.values(),
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""),
    )
    if len(candidates) >= 2:
        candidates[0]["margin_to_second"] = (
            candidates[1].get("distance", 0)
            - candidates[0].get("distance", 0))
    return {
        "selected": selected,
        "reason": reason,
        "phash": None,
        "candidates": candidates[:10],
        "candidate_total": candidate_total,
        "reference_count": reference_count,
        "truncated": len(candidates) > 10,
        "thresholds": thresholds,
        "crop": crop_info,
    }


def choose_wide_jacket(img, analyze_jacket):
    """広域ジャケット探索と競合時の安全側仲裁を行う。"""
    attempts = detect_wide_jacket_crops(img)
    analyses = []
    attempt_summaries = []

    for attempt in attempts:
        summary = {
            key: attempt.get(key)
            for key in (
                "x_range", "y_range", "mask_kind", "method",
                "failure_reason", "mask_pixels", "search_box",
                "frame_bbox", "bbox", "duplicate",
            )
        }
        if attempt.get("crop") is not None and not attempt.get("duplicate"):
            analysis = analyze_jacket(
                img, crop=attempt["crop"], crop_info=attempt["crop_info"])
            analyses.append(analysis)
            best = _best_candidate(analysis)
            summary.update({
                "selected": analysis.get("selected"),
                "reason": analysis.get("reason"),
                "candidate_count": len(analysis.get("candidates") or []),
                "best_distance": best.get("distance") if best else None,
                "margin_to_second": (
                    best.get("margin_to_second") if best else None),
            })
        attempt_summaries.append(summary)

    accepted = [a for a in analyses if a.get("selected")]
    trace = {
        "search_windows": attempt_summaries,
        "unique_crop_count": len(analyses),
        "accepted_titles": sorted({a["selected"] for a in accepted}),
    }

    if accepted:
        ranked = sorted(
            accepted,
            key=lambda a: (
                (_best_candidate(a) or {}).get("distance", 10 ** 9),
                a.get("selected") or "",
            ),
        )
        best_analysis = ranked[0]
        best_title = best_analysis["selected"]
        best_distance = (_best_candidate(best_analysis) or {}).get(
            "distance", 10 ** 9)
        competing = [
            a for a in ranked[1:] if a.get("selected") != best_title
        ]
        competing_distance = min(
            ((_best_candidate(a) or {}).get("distance", 10 ** 9)
             for a in competing),
            default=None,
        )
        # 別ウィンドウの別曲が十分離れていなければ曖昧として捨てる。
        # 候補を最小距離で統合した形でも同じ判定になるよう、
        # margin 閾値は通常ジャケット照合と同じ値を使う。
        min_margin = (
            (best_analysis.get("thresholds") or {}).get("min_margin", 6))
        if competing_distance is None or (
                competing_distance - best_distance >= min_margin):
            effective = _merged_jacket_analysis(
                analyses,
                selected=best_title,
                reason="accepted_wide_fallback",
                crop_info=best_analysis.get("crop"),
            )
            # 統合候補でも通常選別で同じ曲になることを保証する。
            # ならない場合は安全側に倒す。
            selected, _reason = select_jacket_candidate(
                effective.get("candidates"))
            if selected == best_title:
                trace["outcome"] = "accepted"
                return best_title, effective, trace
        effective = _merged_jacket_analysis(
            analyses,
            selected=None,
            reason="ambiguous_wide_jacket",
            crop_info=best_analysis.get("crop"),
        )
        trace["outcome"] = "ambiguous"
        return None, effective, trace

    if analyses:
        # どのウィンドウでも採用できなかった場合は、最良候補を持つ
        # 解析を代表にする。統合候補で偶然 margin が開いて採用へ
        # 転ばないよう、代表解析の候補をそのまま残す。
        representative = min(
            analyses,
            key=lambda a: (
                (_best_candidate(a) or {}).get("distance", 10 ** 9),
                a.get("reason") or "",
            ),
        )
        trace["outcome"] = "rejected"
        return None, representative, trace

    trace["outcome"] = "no_crop"
    return None, None, trace


def _token_box(bbox, *, x_offset=0, y_offset=0, scale=1):
    xs = [float(p[0]) * scale + x_offset for p in bbox]
    ys = [float(p[1]) * scale + y_offset for p in bbox]
    return min(xs), min(ys), max(xs), max(ys)


def select_wide_title_tokens(results, *, image_width, image_height,
                             x_offset=0, y_offset=0, scale=1):
    """広域OCRトークンから曲名断片と難易度ラベルだけを選ぶ。

    プレイヤー名を混ぜないため、難易度ラベルがあればその近傍、
    無ければ最上部クラスタだけを使う。トークン本文は戻り値の
    fragments/target 以外（トレース用情報）には含めない。
    """
    tokens = []
    difficulty_candidates = []
    for bbox, text, conf in results or []:
        raw_text = str(text or "").strip()
        if not raw_text:
            continue
        try:
            confidence = float(conf)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 0.1:
            continue
        box = _token_box(
            bbox, x_offset=x_offset, y_offset=y_offset, scale=scale)
        token = {
            "text": raw_text,
            "confidence": confidence,
            "box": box,
            "y_center": (box[1] + box[3]) / 2,
            "height": max(1.0, box[3] - box[1]),
        }
        tokens.append(token)
        if raw_text.upper() in DIFFICULTY_LABELS:
            difficulty_candidates.append({
                "difficulty": raw_text.upper(),
                "confidence": confidence,
                "source": "wide_title_ocr",
                "box": box,
                "_y_center": token["y_center"],
                "_height": token["height"],
            })

    difficulty_candidates.sort(
        key=lambda c: (-c["confidence"], c["_y_center"]))
    label_difficulty = (
        difficulty_candidates[0]["difficulty"]
        if difficulty_candidates else None)

    meaningful = []
    for token in tokens:
        text = token["text"]
        compact = re.sub(r"[^A-Za-z0-9]", "", text).upper()
        if text.upper() in DIFFICULTY_LABELS:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?%?", text):
            continue
        if compact in _UI_TOKENS:
            continue
        if len(text) < 2:
            continue
        meaningful.append(token)

    if difficulty_candidates:
        anchor = difficulty_candidates[0]
        tolerance = max(image_height * 0.07, anchor["_height"] * 2.2)
        selected = [
            token for token in meaningful
            if abs(token["y_center"] - anchor["_y_center"]) <= tolerance
        ]
        cluster_reason = "near_difficulty_label"
    elif meaningful:
        top_y = min(token["y_center"] for token in meaningful)
        tolerance = image_height * 0.08
        selected = [
            token for token in meaningful
            if token["y_center"] <= top_y + tolerance
        ]
        cluster_reason = "topmost_cluster"
    else:
        selected = []
        cluster_reason = "no_meaningful_tokens"

    selected.sort(key=lambda t: (t["box"][1], t["box"][0]))
    fragments = [token["text"] for token in selected]
    target = None
    if selected:
        target = max(
            selected,
            key=lambda t: (len(t["text"]), t["confidence"]),
        )["text"]

    for candidate in difficulty_candidates:
        candidate.pop("_y_center", None)
        candidate.pop("_height", None)

    return {
        "target": target,
        "fragments": fragments,
        "label_difficulty": label_difficulty,
        "difficulty_label_candidates": difficulty_candidates,
        "token_count": len(tokens),
        "selected_fragment_count": len(selected),
        "cluster_reason": cluster_reason,
    }


def run_wide_title_ocr(img, *, reader, analyze_title):
    """上35%を全幅OCRし、既存の曲名候補選別で判定する。"""
    h, w = img.shape[:2]
    y0 = int(h * TITLE_OCR_Y_RANGE[0])
    y1 = int(h * TITLE_OCR_Y_RANGE[1])
    band = img[y0:y1, :]
    ocr_img, scale = _downscale_by_stride(
        band, max_width=2560, max_height=2560)
    results = reader.readtext(ocr_img)
    selected = select_wide_title_tokens(
        results,
        image_width=w,
        image_height=h,
        x_offset=0,
        y_offset=y0,
        scale=scale,
    )
    title_analysis = None
    if selected["fragments"]:
        title_analysis = analyze_title(
            selected["target"], selected["fragments"])
    trace = {
        "search_box": (0, y0, w, y1),
        "token_count": selected["token_count"],
        "selected_fragment_count": selected["selected_fragment_count"],
        "cluster_reason": selected["cluster_reason"],
        "label_difficulty": selected["label_difficulty"],
        "selected": (
            title_analysis.get("selected") if title_analysis else None),
        "reason": (
            title_analysis.get("reason") if title_analysis
            else "no_ocr_text"),
        "candidates": (
            title_analysis.get("candidates") or []
            if title_analysis else []),
        "candidate_total": (
            title_analysis.get("candidate_total") or 0
            if title_analysis else 0),
        "truncated": bool(
            title_analysis and title_analysis.get("truncated")),
    }
    return title_analysis, selected, trace


def _candidate_titles(analysis):
    titles = []
    for candidate in (analysis or {}).get("candidates") or []:
        title = candidate.get("title")
        if title and title not in titles:
            titles.append(title)
    return titles[:20]


def apply_wide_fallback_screen_guard(
        fallback, *, is_multi, existing_title_analysis=None):
    """画面種別確定後に multi の広域ジャケット単独採用を止める。

    実データでは portrait/single の広域ジャケット採用は有効だった一方、
    multi では null を誤判定へ変えた。multi では広域OCRの採用候補か
    通常OCR候補のどちらかと一致した場合だけジャケットを採用する。
    """
    result = dict(fallback or {})
    trace = dict(result.get("trace") or {})
    jacket_title = result.get("jacket_title")
    wide_ocr_selected = result.get("ocr_title")
    existing_titles = _candidate_titles(existing_title_analysis)
    agreement_source = None
    if jacket_title and wide_ocr_selected == jacket_title:
        agreement_source = "wide_ocr_selected"
    elif jacket_title and jacket_title in existing_titles:
        agreement_source = "existing_ocr_candidate"
    ocr_agreement = agreement_source is not None

    arbitration = {
        "is_multi": bool(is_multi),
        "jacket_title": jacket_title,
        "wide_ocr_selected": wide_ocr_selected,
        "existing_ocr_candidate_titles": existing_titles,
        "ocr_agreement": ocr_agreement,
        "agreement_source": agreement_source,
        "decision": "not_applicable",
        "reason": None,
    }

    if result.get("executed") and jacket_title:
        if not is_multi:
            arbitration["decision"] = "accepted"
            arbitration["reason"] = "wide_fallback_jacket_single"
        elif ocr_agreement:
            arbitration["decision"] = "accepted"
            arbitration["reason"] = "wide_fallback_jacket_ocr_agreement"
        else:
            arbitration["decision"] = "withheld"
            arbitration["reason"] = (
                "wide_fallback_jacket_requires_ocr_agreement")
            jacket_analysis = dict(result.get("jacket_analysis") or {})
            jacket_analysis["selected"] = None
            jacket_analysis["reason"] = arbitration["reason"]
            result["jacket_analysis"] = jacket_analysis
            result["withheld_jacket_title"] = jacket_title
            result["jacket_title"] = None
            result["selected"] = wide_ocr_selected
            trace["selected"] = wide_ocr_selected
            trace["title_source"] = (
                "ocr_wide" if wide_ocr_selected else None)
            jacket_trace = dict(trace.get("jacket") or {})
            jacket_trace["guard_outcome"] = "withheld"
            jacket_trace["guard_reason"] = arbitration["reason"]
            trace["jacket"] = jacket_trace

    trace["arbitration"] = arbitration
    result["trace"] = trace
    return result


def run_title_wide_fallback(img, *, analyze_jacket, analyze_title,
                            reader_factory, existing_label_difficulty=None,
                            existing_title_analysis=None):
    """ジャケット広域探索と曲名広域OCRを安全側に仲裁する。"""
    trace = {
        "executed": True,
        "reason": "primary_title_null",
        "jacket": None,
        "ocr": None,
        "errors": [],
        "existing_ocr_candidate_titles": _candidate_titles(
            existing_title_analysis),
    }
    jacket_title = None
    jacket_analysis = None
    title_analysis = None
    label_difficulty = existing_label_difficulty
    difficulty_label_candidates = []

    try:
        jacket_title, jacket_analysis, jacket_trace = choose_wide_jacket(
            img, analyze_jacket)
        trace["jacket"] = jacket_trace
    except Exception as e:  # フォールバック失敗で認識全体を落とさない
        trace["errors"].append({
            "stage": "wide_jacket",
            "type": type(e).__name__,
        })

    # ジャケットで確定し、難易度ラベルも既にある場合はOCRを省く。
    if not jacket_title or not label_difficulty:
        try:
            reader = reader_factory()
            title_analysis, selected, ocr_trace = run_wide_title_ocr(
                img, reader=reader, analyze_title=analyze_title)
            trace["ocr"] = ocr_trace
            difficulty_label_candidates = selected[
                "difficulty_label_candidates"]
            if not label_difficulty:
                label_difficulty = selected["label_difficulty"]
        except Exception as e:
            trace["errors"].append({
                "stage": "wide_title_ocr",
                "type": type(e).__name__,
            })

    ocr_title = title_analysis.get("selected") if title_analysis else None
    selected_title = jacket_title or ocr_title
    trace["selected"] = selected_title
    trace["title_source"] = (
        "jacket_wide" if jacket_title
        else "ocr_wide" if ocr_title else None)
    return {
        "executed": True,
        "reason": "primary_title_null",
        "selected": selected_title,
        "jacket_title": jacket_title,
        "ocr_title": ocr_title,
        "jacket_analysis": jacket_analysis,
        "title_analysis": title_analysis,
        "label_difficulty": label_difficulty,
        "difficulty_label_candidates": difficulty_label_candidates,
        "trace": trace,
    }
