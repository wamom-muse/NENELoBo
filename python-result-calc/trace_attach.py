"""認識トレース（デバッグ用）の組み立て。最終結果には影響しない。"""
import logging

from custom_chart_marker import (
    UNKNOWN_MARKER,
    detect_chart_marker,
    marker_trace,
)
from difficulty_resolve import load_total_notes_map
from trace_logic import (
    MAX_COUNTS_CANDIDATES_PER_PLAYER,
    normalized_box,
)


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
