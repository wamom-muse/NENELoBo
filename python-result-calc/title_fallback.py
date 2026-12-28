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
from trace_logic import (
    select_jacket_candidate,
    timing_ocr_call,
    timing_stage,
)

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

# 広域OCRの検出キャンバス上限。EasyOCR既定は2560で、上35%全幅帯は
# ほぼ常に上限まで拡大されて検出される（v15: title_wide_ocr寄与
# dev 423ms・validation 401ms、発火19件で中央値約4.1秒）。
# 曲名・難易度ラベルは帯の中で大きい文字のため、検出側だけ1920へ
# 落としても文字高は十分残る想定で、#180で1920化済み。
# v21でも発火19件・中央値約4.1秒・最大約10秒・採用5件と裾に
# 残っているため、検出面積比約0.69になる1600へさらに落とす。
# 入力帯そのものは間引きstepが2へ跳ねて粗くなりすぎるため変えず、
# 検出解像度だけを落とす。採用が落ちれば300件リプレイの
# changed 0件ゲート（採用5件維持）で検出する。
TITLE_WIDE_OCR_CANVAS_SIZE = 1600

# portrait帯OCRの検出キャンバス上限。帯は高さ900px以上へ拡大済みで
# （_upscale_for_ocr）、長辺はおおむね1500〜2200pxある。EasyOCR既定
# 2560では検出側でさらに拡大されるため、広域OCRと同じ1920で頭打ち
# にしても元帯に対しては約1.8〜2.5倍の文字高が残る。v16では
# title_portrait_fallback発火6件・中央値約10.6秒・採用0件で裾の
# 主因のため、発火条件・帯・採用条件は変えず検出解像度だけ落とす。
# 採用0件のためchangedゲートでは弱化を検出できない点に注意し、
# これ以上の削減は実採用ケースが観測できてからにする。
TITLE_PORTRAIT_OCR_CANVAS_SIZE = 1920

# 1本目の帯で意味のある断片が取れなかった場合の2本目
# （content_contrast）の入力上限。v18（dev+validation）では
# title_portrait_fallback発火6件・中央値10.28秒・最大13.92秒・
# 合計61.5秒・採用0件で、帯OCR12回中9回が no_ocr_text だった。
# canvas 1920化（#181）で中央値がほぼ動かなかったのは、入力
# ピクセル数（最大約2.16Mpx/回）が変わらず認識側のコストが
# 残るため。1本目で断片ゼロのときの2本目は探索的な安全網
# なので、同じ範囲・同じコントラスト伸張のまま入力長辺だけ
# 1600へ落とす。検出は canvas 1920・mag_ratio 1.5 のため
# 入力1242px幅でも検出側は約1863pxまで拡大され、従来の
# 1920とほぼ同等。縮小側で断片が取れたのに採用へ至らない
# 場合は従来解像度（上限2560・最小高さ900）で同じ帯を
# 再確認するので、証拠が出たケースの採用経路は弱めない。
TITLE_PORTRAIT_REDUCED_BAND_MAX_SIZE = 1600
TITLE_PORTRAIT_REDUCED_BAND_MIN_HEIGHT = 450
TITLE_PORTRAIT_BAND_MAX_SIZE = 2560

# portrait 追加フォールバック。実データ（dev+validation）では
# ジャケット枠が x0.49〜0.67 / y0.26〜0.32 付近、曲情報が右寄り・
# 中段にあり、上35%全幅OCRの最上部クラスタ選別では断片を
# 取りこぼす。コンテンツ帯だけを切り出して拡大し、帯内の
# 意味のある断片をまとめて候補生成する。
PORTRAIT_BAND_X_RANGE = (0.30, 1.0)
PORTRAIT_BAND_Y_RANGE = (0.18, 0.45)
PORTRAIT_CONTENT_Y_RANGE = (0.22, 0.48)
# ジャケット単独では弱い候補でも、OCR候補と一致した場合だけ
# portrait 限定でここまで許す。通常閾値は距離16・margin6。
PORTRAIT_JACKET_MAX_DISTANCE_WITH_OCR = 20
PORTRAIT_JACKET_MIN_MARGIN_WITH_OCR = 3
PORTRAIT_JACKET_MAX_RANK_WITH_OCR = 3
# 帯OCR単独採用を許す強い読み取り理由。v4診断では誤判定2件が
# two_char_phrase / levenshtein_threshold の単独採用だったため、
# 短い断片と動的上限ぎりぎりの近似は共同仲裁の証拠にだけ使う。
# levenshtein_close は距離1以内、unique_phrase / reading_full は
# 3文字以上のユニーク断片・読み全文一致が根拠になる。
PORTRAIT_OCR_STRONG_REASONS = frozenset({
    "levenshtein_close", "unique_phrase", "reading_full",
})
PORTRAIT_OCR_WEAK_REASONS = frozenset({
    "two_char_phrase", "levenshtein_threshold",
})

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
    with timing_stage("jacket_wide_search"):
        return _choose_wide_jacket(img, analyze_jacket)


def _choose_wide_jacket(img, analyze_jacket):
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
            with timing_stage("jacket_wide_match"):
                analysis = analyze_jacket(
                    img, crop=attempt["crop"],
                    crop_info=attempt["crop_info"])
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
    with timing_stage("title_wide_ocr"):
        with timing_ocr_call(
                "jp_en", "title_wide_fallback", shape=ocr_img.shape):
            results = reader.readtext(
                ocr_img, canvas_size=TITLE_WIDE_OCR_CANVAS_SIZE)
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


def is_portrait_image(img):
    """既存の portrait 定義（aspect < 1）に合わせる。"""
    h, w = img.shape[:2]
    return bool(h and w and w < h)


def portrait_fallback_timing(
        *, is_multi, song_title, is_portrait, wide_executed,
        has_label_regions):
    """portrait追加フォールバックをいつ走らせるか返す。

    戻り値は "now"（判定数読み取りの前に実行）/ "defer"（blur
    フォールバックでラベルが見つかった場合だけ実行）/ "skip"。

    ラベル領域が1つも無い画像では、曲名は blur フォールバックの
    判定数選別（総ノーツ数）でしか使われない。blur でもラベルが
    見つからなければ結果は空で曲名は使われないため、帯OCRを
    先に払う必要が無い。v18（dev+validation）では
    title_portrait_fallback 発火6件・中央値10.28秒・採用0件で、
    うち結果なし7件中4件でも走っていた（寄与5.87秒/件）。
    結果なしの実行中央値25.3秒の裾を、採用経路を弱めずに削る
    ため、ラベル領域ゼロのときだけ blur のラベル検出後へ遅らせる。
    """
    if is_multi or song_title or not is_portrait or not wide_executed:
        return "skip"
    return "now" if has_label_regions else "defer"


def _contrast_stretch(img):
    """numpyだけでグレースケール化＋コントラスト伸張する。"""
    if img.ndim == 3 and img.shape[2] >= 3:
        gray = (
            img[:, :, 0].astype(np.float32) * 0.114
            + img[:, :, 1].astype(np.float32) * 0.587
            + img[:, :, 2].astype(np.float32) * 0.299)
    else:
        gray = img.astype(np.float32)
    lo, hi = np.percentile(gray, [2, 98])
    if hi <= lo:
        stretched = gray
    else:
        stretched = np.clip((gray - lo) * 255.0 / (hi - lo), 0, 255)
    gray_u8 = stretched.astype(np.uint8)
    return np.stack([gray_u8, gray_u8, gray_u8], axis=2)


def _upscale_for_ocr(img, *, min_height=900):
    """小さい帯だけ最近傍で拡大し、倍率も返す。"""
    h = img.shape[0]
    factor = 1
    while h * factor < min_height and factor < 3:
        factor += 1
    if factor == 1:
        return img, 1
    return np.repeat(np.repeat(img, factor, axis=0), factor, axis=1), factor


def portrait_ocr_bands(img, jacket_analysis=None):
    """portrait曲情報帯の候補を返す。

    ジャケット枠が分かればその周辺帯を優先し、無ければ診断で
    曲情報があった右寄り・中段の固定帯を使う。2本目は
    コンテンツ帯全幅のコントラスト伸張版。
    """
    h, w = img.shape[:2]
    frame = ((jacket_analysis or {}).get("crop") or {}).get("frame_bbox")
    if frame:
        fx0, fy0, fx1, fy1 = [float(v) for v in frame[:4]]
        box = (
            max(0, int(fx0 - w * 0.08)),
            max(0, int(fy0 - h * 0.07)),
            w,
            min(h, int(fy1 + h * 0.12)),
        )
        first = {"variant": "jacket_surround", "box": box}
    else:
        first = {
            "variant": "right_band",
            "box": (
                int(w * PORTRAIT_BAND_X_RANGE[0]),
                int(h * PORTRAIT_BAND_Y_RANGE[0]),
                int(w * PORTRAIT_BAND_X_RANGE[1]),
                int(h * PORTRAIT_BAND_Y_RANGE[1]),
            ),
        }
    second = {
        "variant": "content_contrast",
        "box": (
            0,
            int(h * PORTRAIT_CONTENT_Y_RANGE[0]),
            w,
            int(h * PORTRAIT_CONTENT_Y_RANGE[1]),
        ),
    }
    return [first, second]


def select_portrait_title_tokens(results, *, image_width, image_height,
                                 x_offset=0, y_offset=0, scale=1):
    """portrait帯内トークンから曲名断片を選ぶ。

    帯自体が曲情報周辺に限定されているため、最上部クラスタでは
    切らず、難易度ラベル近傍か帯内の意味のある断片をまとめる。
    UI語・数字だけ・難易度ラベルは既存選別と同じく除く。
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
                "source": "portrait_title_ocr",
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
    else:
        selected = list(meaningful)
        cluster_reason = "portrait_band_all" if selected else "no_meaningful_tokens"

    selected.sort(key=lambda t: (t["box"][1], t["box"][0]))
    fragments = [token["text"] for token in selected]
    target = None
    if selected:
        target = max(
            selected, key=lambda t: (len(t["text"]), t["confidence"]))["text"]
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


def _ocr_evidence_for_title(title, analyses):
    """OCR候補群に title への裏付けがあるか返す。

    裏付けは、通常の動的Levenshtein上限以内で最良級か、
    3文字以上のユニークフレーズ／読み一致。候補に居るだけでは
    裏付けにしない。
    """
    lev = []
    phrase = False
    for analysis in analyses or []:
        for candidate in (analysis or {}).get("candidates") or []:
            if candidate.get("method") == "levenshtein":
                lev.append(candidate)
            if candidate.get("title") == title and candidate.get(
                    "method") in ("unique_phrase", "reading") and (
                    candidate.get("phrase_length") or 0) >= 3:
                phrase = True
    if phrase:
        return True, "phrase"
    own = [c for c in lev if c.get("title") == title]
    if not own or not lev:
        return False, None
    own_best = min(c.get("distance", 10 ** 9) for c in own)
    overall_best = min(c.get("distance", 10 ** 9) for c in lev)
    limit = max(2, len(title) // 3)
    if own_best <= limit and own_best <= overall_best + 1:
        return True, "levenshtein"
    return False, None


def _portrait_joint_arbitration(jacket_analysis, ocr_analyses):
    """弱いジャケット候補をOCR一致時だけ採用できるか判定する。"""
    candidates = sorted(
        [c for c in (jacket_analysis or {}).get("candidates") or []
         if c.get("title")],
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""))
    for rank, candidate in enumerate(candidates, start=1):
        if rank > PORTRAIT_JACKET_MAX_RANK_WITH_OCR:
            break
        title = candidate["title"]
        distance = candidate.get("distance", 10 ** 9)
        if distance > PORTRAIT_JACKET_MAX_DISTANCE_WITH_OCR:
            continue
        second = next(
            (c.get("distance", 10 ** 9) for c in candidates
             if c.get("title") != title),
            None)
        margin = None if second is None else second - distance
        if margin is not None and margin < (
                PORTRAIT_JACKET_MIN_MARGIN_WITH_OCR):
            continue
        evidence, source = _ocr_evidence_for_title(title, ocr_analyses)
        if evidence:
            return {
                "decision": "accepted",
                "reason": "portrait_jacket_ocr_agreement",
                "jacket_title": title,
                "jacket_distance": distance,
                "jacket_margin": margin,
                "jacket_rank": rank,
                "ocr_agreement": True,
                "agreement_source": source,
            }
    best = candidates[0] if candidates else {}
    return {
        "decision": "withheld",
        "reason": "portrait_no_ocr_agreement",
        "jacket_title": best.get("title"),
        "jacket_distance": best.get("distance"),
        "jacket_margin": best.get("margin_to_second"),
        "jacket_rank": 1 if candidates else None,
        "ocr_agreement": False,
        "agreement_source": None,
    }


def run_portrait_title_fallback(img, fallback, *, analyze_title,
                                reader_factory,
                                existing_title_analysis=None):
    """portraitかつ曲名nullの場合だけ追加帯OCRと共同仲裁を行う。

    呼び出し側で multi でないことを確定してから呼ぶ想定。
    landscape・曲名確定済みでは何もしない。
    """
    result = dict(fallback or {})
    trace = dict(result.get("trace") or {})
    h, w = img.shape[:2]
    portrait_trace = {
        "executed": False,
        "reason": None,
        "aspect": round(w / h, 6) if h else None,
        "bands": [],
        "errors": [],
        "arbitration": None,
    }
    if result.get("selected"):
        portrait_trace["reason"] = "title_already_found"
        trace["portrait"] = portrait_trace
        result["trace"] = trace
        return result
    if not is_portrait_image(img):
        portrait_trace["reason"] = "not_portrait"
        trace["portrait"] = portrait_trace
        result["trace"] = trace
        return result

    portrait_trace["executed"] = True
    portrait_trace["reason"] = "portrait_title_null"
    ocr_analyses = [
        a for a in (
            existing_title_analysis,
            result.get("title_analysis"),
        ) if a
    ]
    portrait_analysis = None
    weak_portrait_analysis = None
    difficulty_label_candidates = list(
        result.get("difficulty_label_candidates") or [])
    label_difficulty = result.get("label_difficulty")

    try:
        reader = reader_factory()
    except Exception as e:
        portrait_trace["errors"].append({
            "stage": "portrait_reader", "type": type(e).__name__})
        reader = None

    if reader is not None:
        band_queue = [
            dict(band, reduced=False)
            for band in portrait_ocr_bands(
                img, result.get("jacket_analysis"))
        ]
        band_index = 0
        first_band_had_analysis = False
        while band_index < len(band_queue):
            band = band_queue[band_index]
            band_index += 1
            # 1本目で断片が取れなかった場合だけ、2本目は縮小入力で
            # 探索する。1本目に証拠がある場合は従来通り全解像度。
            reduced = bool(band.get("reduced")) or (
                band_index == 2
                and band["variant"] == "content_contrast"
                and not first_band_had_analysis)
            variant = (
                "content_contrast_reduced" if reduced
                else band["variant"])
            x0, y0, x1, y1 = band["box"]
            crop = img[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            if band["variant"] == "content_contrast":
                crop = _contrast_stretch(crop)
            ocr_img, factor = _upscale_for_ocr(
                crop,
                min_height=(
                    TITLE_PORTRAIT_REDUCED_BAND_MIN_HEIGHT
                    if reduced else 900))
            max_size = (
                TITLE_PORTRAIT_REDUCED_BAND_MAX_SIZE
                if reduced else TITLE_PORTRAIT_BAND_MAX_SIZE)
            ocr_img, stride = _downscale_by_stride(
                ocr_img, max_width=max_size, max_height=max_size)
            scale = stride / factor
            try:
                with timing_stage("title_portrait_band_ocr"):
                    with timing_ocr_call(
                            "jp_en", "title_portrait_band",
                            shape=ocr_img.shape):
                        results = reader.readtext(
                            ocr_img,
                            canvas_size=TITLE_PORTRAIT_OCR_CANVAS_SIZE)
            except Exception as e:
                portrait_trace["errors"].append({
                    "stage": "portrait_title_ocr",
                    "variant": variant,
                    "type": type(e).__name__,
                })
                continue
            selected = select_portrait_title_tokens(
                results,
                image_width=w,
                image_height=h,
                x_offset=x0,
                y_offset=y0,
                scale=scale,
            )
            analysis = None
            if selected["fragments"]:
                analysis = analyze_title(
                    selected["target"], selected["fragments"])
                ocr_analyses.append(analysis)
                if analysis.get("selected") and analysis.get(
                        "reason") in PORTRAIT_OCR_STRONG_REASONS:
                    portrait_analysis = analysis
                elif analysis.get("selected") and (
                        weak_portrait_analysis is None):
                    # 弱い単独採用は確定せず、次帯の強い読み取りと
                    # ジャケット共同仲裁の証拠としてだけ残す。
                    weak_portrait_analysis = analysis
            if band_index == 1 and analysis is not None:
                first_band_had_analysis = True
            portrait_trace["bands"].append({
                "variant": variant,
                "search_box": band["box"],
                "upscale_factor": factor,
                "input_max_size": max_size,
                "reduced": reduced,
                "token_count": selected["token_count"],
                "selected_fragment_count": selected[
                    "selected_fragment_count"],
                "cluster_reason": selected["cluster_reason"],
                "label_difficulty": selected["label_difficulty"],
                "selected": analysis.get("selected") if analysis else None,
                "reason": (
                    analysis.get("reason") if analysis else "no_ocr_text"),
                "candidates": (
                    analysis.get("candidates") or [] if analysis else []),
                "candidate_total": (
                    analysis.get("candidate_total") or 0 if analysis else 0),
                "truncated": bool(analysis and analysis.get("truncated")),
            })
            for candidate in selected["difficulty_label_candidates"]:
                if candidate not in difficulty_label_candidates:
                    difficulty_label_candidates.append(candidate)
            if not label_difficulty:
                label_difficulty = selected["label_difficulty"]
            if portrait_analysis is not None:
                break
            # 1本目で共同仲裁が成立すれば2本目のOCRは省く。
            joint = _portrait_joint_arbitration(
                result.get("jacket_analysis"), ocr_analyses)
            if joint["decision"] == "accepted":
                break
            if reduced and analysis is not None:
                # 縮小探索で証拠が出たのに採用へ至らなければ、
                # 同じ帯を従来解像度で再確認する。
                band_queue.append(dict(band, reduced=False))

    arbitration = _portrait_joint_arbitration(
        result.get("jacket_analysis"), ocr_analyses)
    portrait_trace["arbitration"] = arbitration

    if portrait_analysis is not None and portrait_analysis.get("selected"):
        ocr_title = portrait_analysis["selected"]
        result["title_analysis"] = portrait_analysis
        result["ocr_title"] = ocr_title
        result["selected"] = ocr_title
        trace["selected"] = ocr_title
        trace["title_source"] = "ocr_portrait"
        arbitration = {
            **arbitration,
            "decision": "accepted",
            "reason": "portrait_ocr_selected",
            "ocr_agreement": True,
            "agreement_source": "portrait_ocr_selected",
        }
        portrait_trace["arbitration"] = arbitration
    elif arbitration["decision"] == "accepted":
        title = arbitration["jacket_title"]
        jacket_analysis = dict(result.get("jacket_analysis") or {})
        jacket_analysis["selected"] = title
        jacket_analysis["reason"] = "accepted_portrait_ocr_agreement"
        result["jacket_analysis"] = jacket_analysis
        result["jacket_title"] = title
        result["selected"] = title
        # 再構成でOCR候補を参照できるよう、最後のportrait解析が
        # あれば title 側へ反映する。無ければ既存解析を残す。
        last_band = (
            portrait_trace["bands"][-1] if portrait_trace["bands"] else None)
        if last_band and last_band.get("candidates"):
            result["title_analysis"] = {
                "selected": None,
                "reason": last_band.get("reason"),
                "candidates": last_band["candidates"],
                "candidate_total": last_band.get("candidate_total") or 0,
                "truncated": bool(last_band.get("truncated")),
            }
        trace["selected"] = title
        trace["title_source"] = "jacket_portrait_ocr_agreement"
    elif weak_portrait_analysis is not None:
        arbitration = {
            **arbitration,
            "decision": "withheld",
            "reason": "portrait_ocr_weak_reason",
            "ocr_agreement": False,
            "agreement_source": None,
            "ocr_selected_title": weak_portrait_analysis.get("selected"),
            "ocr_reason": weak_portrait_analysis.get("reason"),
        }
        portrait_trace["arbitration"] = arbitration

    result["label_difficulty"] = label_difficulty
    result["difficulty_label_candidates"] = difficulty_label_candidates
    trace["portrait"] = portrait_trace
    result["trace"] = trace
    return result
