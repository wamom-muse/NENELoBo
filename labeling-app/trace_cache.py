"""Phase 1 トレースJSONLのオフライン再評価。

result-calc が運用者専用で返したトレース（候補・領域・閾値・最終結果）を
読み、OCRを再実行せずに候補選別だけをやり直す。対応していない閾値や
切り抜き・前処理の変更は黙って無視せず、明示的にエラー／警告にする。
"""

import json
import math
from pathlib import Path

import evaluation

TRACE_VERSION = 1
COUNT_KEYS = ("perfect", "great", "good", "bad", "miss")

DEFAULT_THRESHOLDS = {
    "jacket_max_distance": 16,
    "jacket_min_margin": 6,
    "title_levenshtein_close_distance": 1,
    "title_levenshtein_max_distance": None,
    "title_phrase_min_length": 3,
    "title_two_char_phrase_enabled": True,
    "difficulty_reverse_lookup_enabled": True,
    "difficulty_use_label_in_multi": False,
    "counts_min_confidence": 0.75,
    "counts_residual_correction_enabled": True,
    "counts_fallback_first_candidate_enabled": True,
}

# 切り抜き・OCR・候補生成そのものを変える項目は、保存済み候補だけでは
# 再現できない。指定されたら unsupported として止める。
UNSUPPORTED_OVERRIDES = {
    "song_block_crop",
    "jacket_crop",
    "label_region_detection",
    "counts_preprocess",
    "ocr_model",
    "candidate_generation",
}


class TraceCacheError(ValueError):
    pass


def validate_overrides(overrides):
    overrides = dict(overrides or {})
    unsupported = sorted(set(overrides) & UNSUPPORTED_OVERRIDES)
    unknown = sorted(
        set(overrides) - set(DEFAULT_THRESHOLDS) - UNSUPPORTED_OVERRIDES)
    if unsupported:
        raise TraceCacheError(
            "保存済みトレースだけでは再評価できない項目です: "
            + ", ".join(unsupported)
            + "（切り抜き・OCR・候補生成の変更は再OCRが必要です）")
    if unknown:
        raise TraceCacheError(
            "未対応の閾値です: " + ", ".join(unknown)
            + " / 対応: " + ", ".join(sorted(DEFAULT_THRESHOLDS)))
    for key, value in overrides.items():
        default = DEFAULT_THRESHOLDS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise TraceCacheError(f"{key} は bool で指定してください")
        elif key == "title_levenshtein_max_distance":
            if value is not None and (
                    not isinstance(value, int) or isinstance(value, bool)
                    or value < 0):
                raise TraceCacheError(
                    f"{key} は0以上の整数か null で指定してください")
        elif isinstance(default, int):
            if not isinstance(value, int) or isinstance(value, bool):
                raise TraceCacheError(f"{key} は整数で指定してください")
            if value < 0:
                raise TraceCacheError(f"{key} は0以上で指定してください")
        elif isinstance(default, float):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise TraceCacheError(f"{key} は数値で指定してください")
            if not 0 <= float(value) <= 1:
                raise TraceCacheError(f"{key} は0〜1で指定してください")
    return overrides


def _thresholds(trace, overrides):
    base = dict(DEFAULT_THRESHOLDS)
    recorded = trace.get("thresholds") or {}
    for key in DEFAULT_THRESHOLDS:
        if key in recorded:
            base[key] = recorded[key]
    base.update(validate_overrides(overrides))
    return base


def _recorded_thresholds(trace):
    base = dict(DEFAULT_THRESHOLDS)
    recorded = trace.get("thresholds") or {}
    for key in DEFAULT_THRESHOLDS:
        if key in recorded:
            base[key] = recorded[key]
    return base


def _truncation_may_affect(trace, overrides):
    """切り捨て候補が、緩める方向の上書きで結果へ影響し得るか。

    既定条件・同値・厳しくする方向では、保存候補の外側にある候補が
    新たに採用されることはないため警告しない。ジャケット／曲名の
    どちらの候補が切り捨てられたかと、対応する閾値の方向を分ける。
    """
    overrides = validate_overrides(overrides)
    if not overrides:
        return False
    base = _recorded_thresholds(trace)
    jacket = trace.get("jacket") or {}
    title = trace.get("title") or {}

    jacket_relaxed = (
        ("jacket_max_distance" in overrides
         and overrides["jacket_max_distance"]
         > base["jacket_max_distance"])
        or ("jacket_min_margin" in overrides
            and overrides["jacket_min_margin"]
            < base["jacket_min_margin"])
    )
    if jacket.get("truncated") and jacket_relaxed:
        return True

    title_relaxed = (
        ("title_levenshtein_close_distance" in overrides
         and overrides["title_levenshtein_close_distance"]
         > base["title_levenshtein_close_distance"])
        or ("title_phrase_min_length" in overrides
            and overrides["title_phrase_min_length"]
            < base["title_phrase_min_length"])
        or ("title_two_char_phrase_enabled" in overrides
            and overrides["title_two_char_phrase_enabled"] is True
            and base["title_two_char_phrase_enabled"] is False)
    )
    if "title_levenshtein_max_distance" in overrides:
        override_value = overrides["title_levenshtein_max_distance"]
        base_value = base["title_levenshtein_max_distance"]
        if override_value is None and base_value is not None:
            title_relaxed = True
        elif override_value is not None and base_value is None:
            # 既定は曲名長依存のため、固定値が緩める方向かは
            # 候補ごとに変わる。影響し得るものとして扱う。
            title_relaxed = True
        elif (override_value is not None and base_value is not None
              and override_value > base_value):
            title_relaxed = True
    return bool(title.get("truncated") and title_relaxed)


def load_trace_records(path):
    """JSONLを読む。各行は trace 単体か {trace, label} envelope。"""
    records = []
    with open(path, encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError as e:
                raise TraceCacheError(
                    f"{path}:{line_number}: JSONとして読めません: {e}")
            if isinstance(data, dict) and isinstance(data.get("trace"), dict):
                trace = data["trace"]
                label = data.get("label")
            elif isinstance(data, dict):
                trace = data
                label = data.get("label")
            else:
                raise TraceCacheError(
                    f"{path}:{line_number}: trace object ではありません")
            if trace.get("trace_version") != TRACE_VERSION:
                raise TraceCacheError(
                    f"{path}:{line_number}: trace_version="
                    f"{trace.get('trace_version')!r} は未対応です"
                    f"（対応: {TRACE_VERSION}）")
            records.append({
                "trace": trace,
                "label": label,
                "line": line_number,
            })
    return records


def _select_jacket(candidates, th):
    ordered = sorted(
        [c for c in candidates or [] if c.get("title")],
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""))
    if not ordered:
        return None, "no_candidates"
    best = ordered[0]
    if best.get("distance", 10 ** 9) > th["jacket_max_distance"]:
        return None, "distance_over_threshold"
    if len(ordered) > 1:
        margin = ordered[1].get("distance", 0) - best.get("distance", 0)
        if margin < th["jacket_min_margin"]:
            return None, "margin_too_small"
    return best.get("title"), "accepted"

OCR_STRONG_REASONS = frozenset({
    "levenshtein_close", "unique_phrase", "reading_full",
})
OCR_WEAK_REASONS = frozenset({
    "two_char_phrase", "levenshtein_threshold",
})


def arbitrate_title_candidates(*, jacket_title, jacket_candidates,
                               ocr_title, ocr_reason, ocr_candidates):
    """通常singleのジャケット/OCR競合を共同仲裁する。

    競合が無い場合（一致・片方だけ）は従来通り。競合時は
    ジャケット距離/marginとOCR採用理由から強弱を見て、明確な
    場合だけ勝者を決め、拮抗・両弱は誤判定よりnullを優先する。
    medleyはcalc側でsingleと区別できないため同じ扱いになる。
    """
    ordered = sorted(
        [c for c in jacket_candidates or [] if c.get("title")],
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""))
    jacket_distance = jacket_margin = jacket_rank = None
    for index, candidate in enumerate(ordered, start=1):
        if candidate.get("title") == jacket_title:
            jacket_distance = candidate.get("distance")
            jacket_rank = index
            others = [c.get("distance", 10 ** 9) for c in ordered
                      if c.get("title") != jacket_title]
            if others and jacket_distance is not None:
                jacket_margin = min(others) - jacket_distance
            break
    ocr_distance = ocr_phrase_length = None
    for candidate in ocr_candidates or []:
        if candidate.get("title") != ocr_title:
            continue
        if candidate.get("method") == "levenshtein":
            distance = candidate.get("distance")
            if distance is not None and (
                    ocr_distance is None or distance < ocr_distance):
                ocr_distance = distance
        length = candidate.get("phrase_length")
        if length is not None and (
                ocr_phrase_length is None or length > ocr_phrase_length):
            ocr_phrase_length = length
    jacket_score = None
    if jacket_distance is not None:
        jacket_score = round(
            max(0, 16 - jacket_distance)
            + min(jacket_margin or 0, 16) * 0.5, 3)
    ocr_score = None
    if ocr_reason == "levenshtein_close":
        ocr_score = 16 - (ocr_distance or 0)
    elif ocr_reason == "unique_phrase":
        ocr_score = 14 + min(ocr_phrase_length or 3, 6) * 0.5
    elif ocr_reason == "reading_full":
        ocr_score = 15 + min(ocr_phrase_length or 3, 6) * 0.5
    elif ocr_reason == "levenshtein_threshold":
        ocr_score = 8 - (ocr_distance or 0) * 0.5
    elif ocr_reason == "two_char_phrase":
        ocr_score = 6
    result = {
        "selected": jacket_title or ocr_title,
        "source": "jacket" if jacket_title else "ocr" if ocr_title else None,
        "decision": "accepted" if (jacket_title or ocr_title) else "none",
        "reason": "agreement" if jacket_title and jacket_title == ocr_title
                  else "single_source" if (jacket_title or ocr_title)
                  else "neither_selected",
        "conflict": bool(jacket_title and ocr_title
                         and jacket_title != ocr_title),
        "jacket_score": jacket_score,
        "ocr_score": ocr_score,
        "jacket_distance": jacket_distance,
        "jacket_margin": jacket_margin,
        "jacket_rank": jacket_rank,
        "ocr_distance": ocr_distance,
        "ocr_phrase_length": ocr_phrase_length,
        "ocr_reason": ocr_reason,
        "jacket_strength": (
            "strong" if jacket_distance is not None
            and jacket_distance <= 8 and (jacket_margin or 0) >= 10
            else "weak" if jacket_distance is None
            or jacket_distance >= 12 or (jacket_margin or 0) <= 8
            else "middle"),
        "ocr_strength": (
            "strong" if ocr_reason in OCR_STRONG_REASONS
            else "weak" if ocr_reason in OCR_WEAK_REASONS
            else "none"),
    }
    if not result["conflict"]:
        return result
    ocr_strong = ocr_reason in OCR_STRONG_REASONS
    ocr_weak = ocr_reason in OCR_WEAK_REASONS
    jacket_strong = (
        jacket_distance is not None and jacket_distance <= 8
        and (jacket_margin or 0) >= 10)
    jacket_weak = (
        jacket_distance is None or jacket_distance >= 12
        or (jacket_margin or 0) <= 8)
    if ocr_strong and jacket_weak:
        selected, source, reason = ocr_title, "ocr", "ocr_strong_jacket_weak"
    elif jacket_strong and not ocr_strong:
        selected, source, reason = (
            jacket_title, "jacket", "jacket_strong_ocr_weak")
    elif ocr_strong and jacket_strong:
        if jacket_distance <= 6 and (jacket_margin or 0) >= 12:
            selected, source, reason = (
                jacket_title, "jacket", "jacket_very_strong")
        elif (ocr_distance == 0 or ocr_reason == "reading_full") \
                and jacket_distance >= 10:
            selected, source, reason = ocr_title, "ocr", "ocr_exact"
        else:
            selected, source, reason = None, None, "conflict_both_strong"
    elif ocr_weak and jacket_weak:
        selected, source, reason = None, None, "conflict_both_weak"
    elif jacket_score is not None and ocr_score is not None \
            and abs(jacket_score - ocr_score) >= 5:
        if jacket_score > ocr_score:
            selected, source, reason = jacket_title, "jacket", "score_jacket"
        else:
            selected, source, reason = ocr_title, "ocr", "score_ocr"
    else:
        selected, source, reason = None, None, "conflict_close_scores"
    result.update({
        "selected": selected,
        "source": source,
        "decision": "accepted" if selected else "withheld",
        "reason": reason,
    })
    return result


def _ocr_candidate_evidence(candidates, title):
    """候補曲名のOCR根拠を (score, lev_distance, phrase_length) で返す。"""
    score = None
    lev_distance = None
    phrase_length = None
    for candidate in candidates or []:
        if candidate.get("title") != title:
            continue
        method = candidate.get("method")
        if method == "levenshtein":
            distance = candidate.get("distance")
            if distance is not None and (
                    lev_distance is None or distance < lev_distance):
                lev_distance = distance
            value = 80 - (distance or 0) * 5
        elif method in ("unique_phrase", "reading"):
            length = candidate.get("phrase_length") or 0
            if phrase_length is None or length > phrase_length:
                phrase_length = length
            value = 100 + min(length, 10)
        elif method == "two_char_phrase":
            value = 50
        else:
            continue
        if score is None or value > score:
            score = value
    return score, lev_distance, phrase_length


def validate_ocr_title_total_notes(
        *, selected_title, candidates, total_notes, master_charts,
        label_difficulty=None, counts_reliable=True,
        counts_corrected=False):
    """OCR単独採用曲名を総ノーツ数で保守的に検証する。

    カスタム譜面では正しい曲名でも公式総ノーツ数と一致しないため、
    不一致だけでは曲名を落とさない。次候補へ切り替えるのは、
    次候補が総ノーツ一致し、OCR根拠が強く（フレーズ/読み4文字以上
    または編集距離1以内）、元候補との根拠差が小さい場合だけ。
    それ以外は曲名を維持し、不一致を記録する。
    """
    result = {
        "selected": selected_title,
        "decision": "not_applicable",
        "reason": "no_selected_title",
        "total_notes": total_notes,
        "counts_reliable": bool(counts_reliable),
    }
    if not selected_title:
        return result
    chart = (master_charts or {}).get(selected_title)
    if not chart:
        result.update(decision="unknown",
                      reason="master_chart_missing")
        return result
    if (label_difficulty
            and str(label_difficulty).upper() not in chart):
        # PR #100 のカスタム譜面ガード: その曲に無い難易度表示では
        # 公式総ノーツ数を信用しない。
        result.update(decision="unknown",
                      reason="custom_chart_suspected")
        return result
    if not total_notes:
        result.update(decision="unknown", reason="counts_missing")
        return result
    if total_notes in chart.values():
        result.update(decision="match", reason="total_notes_match")
        return result
    if counts_corrected:
        result.update(decision="unknown", reason="counts_corrected")
        return result
    if not counts_reliable:
        result.update(decision="unknown", reason="counts_unreliable")
        return result

    selected_score, selected_lev, _ = _ocr_candidate_evidence(
        candidates, selected_title)
    alternatives = []
    titles = {
        c.get("title") for c in candidates or []
        if c.get("title") and c.get("title") != selected_title
    }
    for title in titles:
        alt_chart = (master_charts or {}).get(title)
        if not alt_chart or total_notes not in alt_chart.values():
            continue
        if (label_difficulty
                and str(label_difficulty).upper() not in alt_chart):
            continue
        score, lev, phrase = _ocr_candidate_evidence(candidates, title)
        strong = (
            (phrase is not None and phrase >= 4)
            or (lev is not None and lev <= 1))
        if not strong or score is None:
            continue
        # 元候補との差が小さい場合だけ。編集距離同士で比べられる
        # 場合は距離差1以内、そうでなければ根拠スコア差10以内。
        if lev is not None and selected_lev is not None:
            close = lev <= selected_lev + 1
        elif selected_score is not None:
            close = score >= selected_score - 10
        else:
            close = False
        if close:
            alternatives.append((score, title))
    if alternatives:
        alternatives.sort(reverse=True)
        if len(alternatives) == 1 or (
                alternatives[0][0] > alternatives[1][0]):
            result.update(
                selected=alternatives[0][1],
                decision="mismatch_next_candidate",
                reason="strong_next_candidate_total_notes_match")
            return result
    result.update(
        decision="mismatch_kept",
        reason="custom_chart_possible_no_strong_next_candidate")
    return result




def _portrait_agreement_title(trace, overrides):
    """portrait共同仲裁で採用されたジャケット曲名を再現する。

    本番では portrait かつ曲名nullの場合だけ、距離20以内・
    margin3以上・上位3位以内のジャケット候補を、OCR候補の
    裏付け（動的Levenshtein上限以内の最良級、または3文字以上の
    フレーズ／読み一致）がある場合に採用する。記録された仲裁を
    そのまま信じず、保存候補で条件を再確認する。ジャケット閾値の
    上書き時は通常選別を優先し、この特例は使わない。
    """
    overrides = overrides or {}
    if "jacket_max_distance" in overrides or "jacket_min_margin" in overrides:
        return None
    fallback = trace.get("title_fallback") or {}
    portrait = fallback.get("portrait") or {}
    arbitration = portrait.get("arbitration") or {}
    if not portrait.get("executed"):
        return None
    if arbitration.get("decision") != "accepted":
        return None
    if arbitration.get("reason") != "portrait_jacket_ocr_agreement":
        return None
    title = arbitration.get("jacket_title")
    if not title:
        return None
    jacket = trace.get("jacket") or {}
    if jacket.get("reason") != "accepted_portrait_ocr_agreement":
        return None
    candidates = sorted(
        [c for c in jacket.get("candidates") or [] if c.get("title")],
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""))
    own = None
    rank = None
    for index, candidate in enumerate(candidates, start=1):
        if candidate.get("title") == title:
            own = candidate
            rank = index
            break
    if own is None or rank > 3:
        return None
    distance = own.get("distance", 10 ** 9)
    if distance > 20:
        return None
    second = next(
        (c.get("distance", 10 ** 9) for c in candidates
         if c.get("title") != title),
        None)
    if second is not None and second - distance < 3:
        return None
    ocr_candidates = list(
        (trace.get("title") or {}).get("candidates") or [])
    for band in portrait.get("bands") or []:
        ocr_candidates.extend(band.get("candidates") or [])
    lev = [c for c in ocr_candidates if c.get("method") == "levenshtein"]
    phrase = any(
        c.get("title") == title
        and c.get("method") in ("unique_phrase", "reading")
        and (c.get("phrase_length") or 0) >= 3
        for c in ocr_candidates)
    if phrase:
        return title
    own_lev = [c for c in lev if c.get("title") == title]
    if not own_lev or not lev:
        return None
    own_best = min(c.get("distance", 10 ** 9) for c in own_lev)
    overall_best = min(c.get("distance", 10 ** 9) for c in lev)
    if own_best <= max(2, len(title) // 3) and own_best <= overall_best + 1:
        return title
    return None


def _select_title(candidates, th):
    candidates = [c for c in candidates or [] if c.get("title")]
    lev = [c for c in candidates if c.get("method") == "levenshtein"]
    close = [
        c for c in lev
        if c.get("distance", 10 ** 9)
        <= th["title_levenshtein_close_distance"]
    ]
    if len({c["title"] for c in close}) == 1:
        return close[0]["title"], "levenshtein_close"
    for method, reason in (
            ("unique_phrase", "unique_phrase"),
            ("reading", "reading_full")):
        group = [
            c for c in candidates
            if c.get("method") == method
            and (c.get("phrase_length") or 0)
            >= th["title_phrase_min_length"]
        ]
        if not group:
            continue
        best_len = max(c.get("phrase_length") or 0 for c in group)
        winners = {
            c["title"] for c in group
            if (c.get("phrase_length") or 0) == best_len
        }
        if len(winners) == 1:
            return next(iter(winners)), reason
    if th["title_two_char_phrase_enabled"]:
        winners = {
            c["title"] for c in candidates
            if c.get("method") == "two_char_phrase"
            and (c.get("phrase_length") or 0) == 2
        }
        if len(winners) == 1:
            return next(iter(winners)), "two_char_phrase"
    if lev:
        best = min(
            lev, key=lambda c: (c.get("distance", 10 ** 9), c["title"]))
        limit = th["title_levenshtein_max_distance"]
        if limit is None:
            limit = max(2, len(best["title"]) // 3)
        if best.get("distance", 10 ** 9) <= limit:
            return best["title"], "levenshtein_threshold"
        return None, "levenshtein_over_threshold"
    return None, "no_candidates"


def _candidate_values(candidate):
    return list(candidate.get("values") or [])


def _exact_candidate(candidates, totals):
    matched = [
        c for c in candidates
        if totals and sum(_candidate_values(c)) in totals
    ]
    if not matched:
        return None
    return max(matched, key=lambda c: c.get("confidence") or 0)


def _digit_hamming(raw_text, corrected_value):
    raw = str(raw_text).zfill(4)[-4:]
    corrected = str(corrected_value).zfill(4)[-4:]
    return sum(1 for a, b in zip(raw, corrected) if a != b)


def _residual_correction(candidates, totals):
    distinct = {tuple(_candidate_values(c)) for c in candidates}
    if len(distinct) < 2 or not totals:
        return None
    varying = [
        i for i in range(5)
        if len({values[i] for values in distinct}) > 1
    ]
    if len(varying) != 1 or varying[0] == 0:
        return None
    index = varying[0]
    base_candidate = max(
        candidates, key=lambda c: c.get("confidence") or 0)
    base = _candidate_values(base_candidate)
    raw_texts = base_candidate.get("raw_texts")
    raw = (
        raw_texts[index]
        if raw_texts and index < len(raw_texts) else str(base[index]))
    corrections = {}
    for total in totals:
        new_value = base[index] + (total - sum(base))
        if new_value < 0 or new_value == base[index]:
            continue
        if new_value > total // 2:
            continue
        if _digit_hamming(raw, new_value) > 2:
            continue
        corrected = list(base)
        corrected[index] = new_value
        corrections[tuple(corrected)] = corrected
    if len(corrections) != 1:
        return None
    return next(iter(corrections.values()))


def _choose_counts(candidates, totals, th):
    exact = _exact_candidate(candidates, totals)
    if exact is not None:
        return _candidate_values(exact), "total_notes_exact", False
    if th["counts_residual_correction_enabled"]:
        corrected = _residual_correction(candidates, totals)
        if corrected is not None:
            return corrected, "residual_correction", True
    return None


def _select_lenient(candidates, totals, th):
    if not candidates:
        return None
    chosen = _choose_counts(candidates, totals, th)
    if chosen is not None:
        return chosen
    best = max(candidates, key=lambda c: c.get("confidence") or 0)
    if totals:
        if (best.get("confidence") or 0) >= th["counts_min_confidence"]:
            return _candidate_values(best), "lenient_high_confidence", False
        return None
    return _candidate_values(best), "lenient_best", False


def _reconstruct_counts(player, *, title, chart, label_difficulty, th):
    candidates = player.get("counts_candidates") or []
    if player.get("selection") == "disconnected_all_zero":
        return [0, 0, 0, 0, 0], "disconnected_all_zero", False
    if not candidates:
        selected = player.get("selected_counts")
        if selected:
            return list(selected), "original_selected_no_candidates", False
        return None, "no_candidates", False

    totals = set((chart or {}).values())
    if (label_difficulty and chart
            and str(label_difficulty).upper() not in chart):
        # カスタム譜面の疑いでは総ノーツ数制約を無効化する従来仕様。
        totals = set()

    fixed = [
        c for c in candidates
        if c.get("generation_phase") == "fixed"]
    if fixed:
        first = fixed[0]
        if totals and sum(_candidate_values(first)) not in totals:
            selection_pool = [
                c for c in candidates
                if c.get("generation_phase")
                in ("fixed", "lenient_selection")]
            chosen = _choose_counts(selection_pool, totals, th)
            if chosen is not None:
                return chosen
            if th["counts_fallback_first_candidate_enabled"]:
                return (
                    _candidate_values(first),
                    "fallback_first_candidate", False)
            return None, "counts_rejected_by_threshold", False
        return _candidate_values(first), "first_fixed_candidate", False

    chosen = _select_lenient(candidates, totals, th)
    if chosen is None:
        return None, "lenient_rejected_by_threshold", False
    return chosen


def _core_results(results):
    core = []
    for row in results or []:
        if not isinstance(row, dict):
            continue
        core.append({
            key: row.get(key)
            for key in (
                "player", "song_title", "song_difficulty",
                *COUNT_KEYS, "score", "disconnected",
                "counts_corrected", "custom_chart_suspected", "error")
            if key in row
        })
    return core


def reconstruct_trace(trace, overrides=None):
    """トレースから最終予測を再計算する。

    戻り値: (prediction, info)。prediction は {"results": [...]}。
    info には changed / warnings / title_source 等を入れる。
    """
    if trace.get("trace_version") != TRACE_VERSION:
        raise TraceCacheError(
            f"trace_version={trace.get('trace_version')!r} は未対応です")
    th = _thresholds(trace, overrides)
    warnings = []
    screen_type = trace.get("screen_type")
    final_results = (trace.get("final") or {}).get("results") or []

    jacket = trace.get("jacket") or {}
    jacket_title, jacket_reason = _select_jacket(
        jacket.get("candidates"), th)
    title_trace = trace.get("title") or {}
    ocr_title, ocr_reason = _select_title(
        title_trace.get("candidates"), th)
    # portrait帯OCRの弱い単独採用（two_char_phrase /
    # levenshtein_threshold）は本番で不採用になる。帯候補が
    # title側へ残っているトレースでも同じ結果を再現する。
    _portrait = (trace.get("title_fallback") or {}).get("portrait") or {}
    _arbitration = _portrait.get("arbitration") or {}
    if (_portrait.get("executed")
            and _arbitration.get("reason") == "portrait_ocr_weak_reason"
            and ocr_reason in ("two_char_phrase", "levenshtein_threshold")
            and ocr_title is not None
            and ocr_title == _arbitration.get("ocr_selected_title")):
        ocr_title = None
        ocr_reason = "portrait_ocr_weak_reason"
    if not jacket_title:
        portrait_title = _portrait_agreement_title(trace, overrides)
        if portrait_title:
            jacket_title = portrait_title
            jacket_reason = "accepted_portrait_ocr_agreement"

    # multi の広域ジャケットは、広域OCR採用候補か通常OCR候補と
    # 一致した場合だけ採用する本番ガードを再構成でも守る。閾値
    # 上書きで別曲が選ばれた場合も、記録済み一致を流用しない。
    fallback_trace = trace.get("title_fallback") or {}
    fallback_arbitration = fallback_trace.get("arbitration") or {}
    wide_jacket_recorded = bool(
        fallback_arbitration.get("jacket_title")
        or jacket.get("reason") in (
            "accepted_wide_fallback",
            "wide_fallback_jacket_requires_ocr_agreement"))
    if jacket_title and fallback_trace.get("executed") and (
            wide_jacket_recorded) and (
            fallback_arbitration.get("is_multi")
            or screen_type == "multi"):
        existing_titles = (
            fallback_arbitration.get("existing_ocr_candidate_titles")
            or fallback_trace.get("existing_ocr_candidate_titles")
            or [])
        ocr_agreement = (
            ocr_title == jacket_title or jacket_title in existing_titles)
        if not ocr_agreement:
            jacket_title = None
            jacket_reason = (
                "wide_fallback_jacket_requires_ocr_agreement")

    # 通常singleの競合仲裁を再現する。portrait（aspect<1）・multi・
    # 広域フォールバック実行時は本番でも適用しない。
    aspect = (trace.get("image") or {}).get("aspect_ratio")
    primary_arbitration = None
    if (screen_type not in ("versus", "multi")
            and not fallback_trace.get("executed")
            and not (aspect is not None and aspect < 1)):
        primary_arbitration = arbitrate_title_candidates(
            jacket_title=jacket_title,
            jacket_candidates=jacket.get("candidates"),
            ocr_title=ocr_title,
            ocr_reason=ocr_reason,
            ocr_candidates=title_trace.get("candidates"),
        )
    if screen_type == "versus":
        title = jacket_title
        title_source = "jacket" if title else None
    elif primary_arbitration and primary_arbitration.get("conflict"):
        title = primary_arbitration["selected"]
        title_source = primary_arbitration["source"]
    else:
        title = jacket_title or ocr_title
        title_source = (
            "jacket" if jacket_title else "ocr" if ocr_title else None)

    charts = trace.get("master_charts") or {}
    chart = charts.get(title, {}) if title else {}
    if title and title not in charts:
        warnings.append(
            "master_charts に再評価後の曲名が無いため、"
            "難易度逆引きと総ノーツ数制約は使えません")

    difficulty_trace = trace.get("difficulty") or {}
    label_difficulty = difficulty_trace.get("label_difficulty")
    is_multi = bool(
        difficulty_trace.get("is_multi") or screen_type == "multi")

    players = trace.get("players") or []
    if not players:
        # 結果なし・領域検出失敗などは、保存候補だけでは作り直せない。
        prediction = {"results": _core_results(final_results)}
        return prediction, {
            "changed": False,
            "warnings": warnings + [
                "プレイヤー候補が無いため元の最終結果を保持しました"],
            "title_source": title_source,
            "primary_arbitration": primary_arbitration,
            "jacket_reason": jacket_reason,
            "ocr_reason": ocr_reason,
            "path": screen_type or "unknown",
        }

    # OCR単独採用曲名の総ノーツ検証を本番と同じ条件で再現する。
    # カスタム譜面では不一致でも曲名を維持し、強い次候補が
    # 総ノーツ一致する場合だけ切り替える。
    ocr_validation = None
    aspect = (trace.get("image") or {}).get("aspect_ratio")
    if (not is_multi and len(players) == 1
            and screen_type in (None, "single")
            and not (aspect is not None and aspect < 1)
            and not jacket_title and ocr_title
            and title == ocr_title
            and not fallback_trace.get("executed")):
        values0, _selection0, corrected0 = _reconstruct_counts(
            players[0], title=title, chart=chart,
            label_difficulty=label_difficulty, th=th)
        if values0 is not None:
            total0 = sum(values0)
            pool = players[0].get("counts_candidates") or []
            pool_totals = [
                sum(_candidate_values(c)) for c in pool]
            counts_reliable = (
                pool_totals.count(total0) >= 2
                or any(
                    sum(_candidate_values(c)) == total0
                    and (c.get("confidence") or 0) >= 0.75
                    for c in pool))
            ocr_validation = validate_ocr_title_total_notes(
                selected_title=title,
                candidates=title_trace.get("candidates"),
                total_notes=total0,
                master_charts=charts,
                label_difficulty=label_difficulty,
                counts_reliable=counts_reliable,
                counts_corrected=corrected0,
            )
            if ocr_validation["decision"] == "mismatch_next_candidate":
                title = ocr_validation["selected"]
                title_source = "ocr"
                chart = charts.get(title, {})

    results = []
    for index, player in enumerate(players, start=1):
        player_number = player.get("player") or index
        values, selection, corrected = _reconstruct_counts(
            player, title=title, chart=chart,
            label_difficulty=label_difficulty, th=th)
        if values is None:
            if not final_results:
                # ラベル領域未検出時のぼけフォールバック等では、候補が
                # 棄却されると元の最終結果自体が空になる。error行を
                # 捏造せず空結果を再現し、閾値上書きで候補が採用
                # 可能になった場合だけ結果行を生成する。
                warnings.append(
                    "元の最終結果が空で判定数候補も棄却されたため、"
                    "空結果を保持しました")
                continue
            results.append({
                "player": player_number,
                "error": "スコア認識に失敗（すべての候補でNG）",
            })
            continue
        total = sum(values)
        if is_multi and not th["difficulty_use_label_in_multi"]:
            difficulty = None
            if th["difficulty_reverse_lookup_enabled"] and chart:
                matched = [
                    diff for diff, notes in chart.items()
                    if notes == total]
                difficulty = matched[0] if len(matched) == 1 else None
        elif label_difficulty:
            difficulty = label_difficulty
        elif th["difficulty_reverse_lookup_enabled"] and chart:
            matched = [
                diff for diff, notes in chart.items() if notes == total]
            difficulty = matched[0] if len(matched) == 1 else None
        else:
            difficulty = None

        row = {
            "player": player_number,
            "song_title": title,
            "song_difficulty": difficulty,
            "perfect": values[0],
            "great": values[1],
            "good": values[2],
            "bad": values[3],
            "miss": values[4],
            "score": math.floor(values[0] * 3 + values[1] * 2 + values[2]),
        }
        if selection == "disconnected_all_zero":
            row["disconnected"] = True
        if corrected:
            row["counts_corrected"] = True
        if title and total and chart:
            if difficulty:
                custom = chart.get(str(difficulty).upper()) != total
            else:
                custom = total not in chart.values()
            if custom:
                row["custom_chart_suspected"] = True
        results.append(row)

    prediction = {"results": results}
    changed = _core_results(results) != _core_results(final_results)
    if _truncation_may_affect(trace, overrides):
        warnings.append(
            "候補が上限で切り捨てられており、閾値を緩める上書きが"
            "影響し得るため、この再評価は下限評価です")
    return prediction, {
        "changed": changed,
        "warnings": warnings,
        "title_source": title_source,
        "primary_arbitration": primary_arbitration,
        "ocr_total_notes_validation": ocr_validation,
        "jacket_reason": jacket_reason,
        "ocr_reason": ocr_reason,
        "path": screen_type or "standard",
    }


def _aggregate_warnings(warning_entries):
    """警告を文面ごとに集約し、件数と対象image_idを失わない。"""
    aggregated = {}
    for entry in warning_entries:
        warning = entry["warning"]
        item = aggregated.setdefault(warning, {
            "warning": warning,
            "count": 0,
            "image_ids": [],
        })
        item["count"] += 1
        if entry.get("image_id") is not None:
            item["image_ids"].append(entry["image_id"])
    return list(aggregated.values())


def evaluate_trace_records(records, overrides=None, *,
                           expected_code_version=None,
                           expected_config_hash=None):
    """トレース群を再評価し、ラベルがあれば精度も計算する。"""
    overrides = validate_overrides(overrides)
    predictions = []
    changed = []
    warnings = []
    code_versions = set()
    config_hashes = set()
    master_fingerprints = set()
    pairs = []

    for record in records:
        trace = record["trace"]
        prediction, info = reconstruct_trace(trace, overrides)
        image_id = trace.get("image_id")
        predictions.append({
            "image_id": image_id,
            "prediction": prediction,
            "changed": info["changed"],
            "warnings": info["warnings"],
            "title_source": info["title_source"],
            "path": info["path"],
        })
        if info["changed"]:
            changed.append(image_id)
        for warning in info["warnings"]:
            warnings.append({"image_id": image_id, "warning": warning})
        if trace.get("code_version"):
            code_versions.add(trace["code_version"])
        if trace.get("config_hash"):
            config_hashes.add(trace["config_hash"])
        master = trace.get("master_data")
        if master:
            master_fingerprints.add(json.dumps(
                master, ensure_ascii=False, sort_keys=True))
        if record.get("label") is not None:
            pairs.append({
                "image": image_id or f"line:{record.get('line')}",
                "label": record["label"],
                "prediction": prediction,
            })

    if len(code_versions) > 1:
        warnings.append({
            "image_id": None,
            "warning": "コード版が混在しています: "
                       + ", ".join(sorted(code_versions)),
        })
    if len(config_hashes) > 1:
        warnings.append({
            "image_id": None,
            "warning": "設定ハッシュが混在しています",
        })
    if len(master_fingerprints) > 1:
        warnings.append({
            "image_id": None,
            "warning": "マスターデータ版が混在しています",
        })
    if expected_code_version and code_versions != {expected_code_version}:
        warnings.append({
            "image_id": None,
            "warning": "期待したコード版と一致しません: "
                       + ", ".join(sorted(code_versions)),
        })
    if expected_config_hash and config_hashes != {expected_config_hash}:
        warnings.append({
            "image_id": None,
            "warning": "期待した設定ハッシュと一致しません",
        })

    metrics = evaluation.evaluate_pairs(pairs) if pairs else None
    if metrics is not None:
        # details は容量が大きいのでCLI要約では落とす。必要な場合は
        # predictions と label から再計算できる。
        metrics = {k: v for k, v in metrics.items() if k != "details"}
    return {
        "records": len(records),
        "labeled_records": len(pairs),
        "overrides": overrides,
        "changed_count": len(changed),
        "changed_image_ids": changed,
        "warnings": _aggregate_warnings(warnings),
        "warning_count": len(warnings),
        "code_versions": sorted(code_versions),
        "config_hashes": sorted(config_hashes),
        "metrics": metrics,
        "predictions": predictions,
    }


def load_existing_trace_ids(path):
    """既存トレースJSONLの image_id 集合を返す。

    ファイルが無ければ空集合。壊れた行や image_id の無い行は、
    再開時に黙って再送・重複させないよう行番号付きでエラーにする。
    """
    path = Path(path)
    if not path.exists():
        return set()
    image_ids = set()
    for record in load_trace_records(path):
        image_id = record["trace"].get("image_id")
        if not isinstance(image_id, str) or not image_id:
            raise TraceCacheError(
                f"{path}:{record['line']}: trace.image_id がありません")
        image_ids.add(image_id)
    return image_ids


def write_trace_jsonl(path, envelopes):
    """{trace, label} envelope をJSONLへ原子的に書く。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for envelope in envelopes:
            f.write(json.dumps(envelope, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return path
