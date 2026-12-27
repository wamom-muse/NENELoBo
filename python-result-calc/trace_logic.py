"""認識チューニング Phase 1 の運用者専用トレース共通部品。

EasyOCR / OpenCV などの重い依存を持たず、候補選別とトレース整形だけを
扱う。result_calc.py が実画像から候補を作り、ここで上限・秘匿・最終仲裁の
記録を揃える。labeling-app 側のオフライン再評価は、ここで定義した
trace_version / thresholds の意味を前提に同じ選別を再現する。
"""

import contextvars
import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

TRACE_VERSION = 1

# 候補を残す上限。閾値変更の再現に必要な上位候補は残しつつ、
# 1画像のJSONLが際限なく膨らまないようにする。
MAX_JACKET_CANDIDATES = 10
MAX_TITLE_CANDIDATES = 20
MAX_OCR_TOKENS = 100
MAX_COUNTS_CANDIDATES_PER_PLAYER = 20
MAX_TOKEN_TEXT_LENGTH = 120

DEFAULT_THRESHOLDS = {
    # ジャケット pHash（64bit）の採用条件。
    "jacket_max_distance": 16,
    "jacket_min_margin": 6,
    # 曲名OCR候補の採用条件。
    # title_levenshtein_max_distance=None は従来の動的閾値
    # max(2, len(title)//3) を意味する。数値を指定すると絶対値で上書きする。
    "title_levenshtein_close_distance": 1,
    "title_levenshtein_max_distance": None,
    "title_phrase_min_length": 3,
    "title_two_char_phrase_enabled": True,
    # 難易度。従来はソロ=画面ラベル優先、マルチ=総ノーツ数逆引きのみ。
    "difficulty_reverse_lookup_enabled": True,
    "difficulty_use_label_in_multi": False,
    # 判定数候補。counts_min_confidence は lenient 候補選別で使う。
    "counts_min_confidence": 0.75,
    "counts_residual_correction_enabled": True,
    "counts_fallback_first_candidate_enabled": True,
}

# オフライン再評価で上書きできる閾値。ここに無いものは黙って無視せず、
# labeling-app 側で unsupported としてエラーにする。
SUPPORTED_THRESHOLD_OVERRIDES = tuple(DEFAULT_THRESHOLDS)

_PRIVATE_RESULT_KEYS = {
    "name",
    "name_image_base64",
    "crop_image_base64",
    "preprocessed_image_base64",
    "debug_image_base64",
    "debug_summary",
}


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    # numpy scalar などは item() で素の値へ落とす。
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _jsonable(item())
        except Exception:
            pass
    return str(value)


def _round_float(value, digits=6):
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def normalized_box(box, width, height):
    """(x0, y0, x1, y1) を画像寸法で正規化した dict にする。"""
    if not box or not width or not height:
        return None
    try:
        x0, y0, x1, y1 = [float(v) for v in box[:4]]
    except (TypeError, ValueError):
        return None
    return {
        "x0": _round_float(x0 / width),
        "y0": _round_float(y0 / height),
        "x1": _round_float(x1 / width),
        "y1": _round_float(y1 / height),
        "pixels": [int(round(x0)), int(round(y0)),
                   int(round(x1)), int(round(y1))],
    }


def normalized_xywh(box, width, height):
    """(x, y, w, h) を正規化座標 dict にする。"""
    if not box or len(box) < 4:
        return None
    x, y, w, h = box[:4]
    return normalized_box((x, y, x + w, y + h), width, height)


def cap_list(items, limit):
    """(上限で切った list, 切り捨てたか, 元の件数) を返す。"""
    items = list(items or [])
    return items[:limit], len(items) > limit, len(items)


def sanitize_final_results(results):
    """最終結果からプレイヤー名・名前切り抜き・debug画像を除く。"""
    clean = []
    for row in results or []:
        if not isinstance(row, dict):
            continue
        clean.append({
            key: _jsonable(value)
            for key, value in row.items()
            if key not in _PRIVATE_RESULT_KEYS
        })
    return clean


def select_jacket_candidate(candidates, thresholds=None):
    """ジャケット候補から採用曲名と理由を返す。

    candidates は距離昇順でなくてもよい。各候補は
    {"title": str, "distance": int} を最低限持つ。
    """
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    ordered = sorted(
        [c for c in candidates or [] if c.get("title")],
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""),
    )
    if not ordered:
        return None, "no_candidates"
    best = ordered[0]
    second = ordered[1] if len(ordered) > 1 else None
    if best.get("distance", 10 ** 9) > th["jacket_max_distance"]:
        return None, "distance_over_threshold"
    if second is not None:
        margin = second.get("distance", 0) - best.get("distance", 0)
        if margin < th["jacket_min_margin"]:
            return None, "margin_too_small"
    return best.get("title"), "accepted"


def _title_candidate_key(candidate):
    return (
        candidate.get("method") or "",
        candidate.get("title") or "",
    )


def select_title_candidate(candidates, thresholds=None):
    """曲名OCR候補から従来優先順位で採用曲名と理由を返す。

    候補の method:
    - levenshtein: distance を持つ
    - unique_phrase: phrase_length を持つ（3文字以上）
    - reading: phrase_length（読み全文の長さ）を持つ
    - two_char_phrase: phrase_length=2
    同じ method で最良値が複数曲に割れた場合は確定しない。
    """
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    candidates = [c for c in candidates or [] if c.get("title")]

    lev = [c for c in candidates if c.get("method") == "levenshtein"]
    close = [
        c for c in lev
        if c.get("distance", 10 ** 9)
        <= th["title_levenshtein_close_distance"]
    ]
    close_titles = {c["title"] for c in close}
    if len(close_titles) == 1:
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
        group = [
            c for c in candidates
            if c.get("method") == "two_char_phrase"
            and (c.get("phrase_length") or 0) == 2
        ]
        winners = {c["title"] for c in group}
        if len(winners) == 1:
            return next(iter(winners)), "two_char_phrase"

    if lev:
        best = min(
            lev,
            key=lambda c: (
                c.get("distance", 10 ** 9), c.get("title") or ""))
        limit = th["title_levenshtein_max_distance"]
        if limit is None:
            limit = max(2, len(best["title"]) // 3)
        if best.get("distance", 10 ** 9) <= limit:
            return best["title"], "levenshtein_threshold"
        return None, "levenshtein_over_threshold"
    return None, "no_candidates"

OCR_STRONG_REASONS = frozenset({
    "levenshtein_close", "unique_phrase", "reading_full",
})
OCR_WEAK_REASONS = frozenset({
    "two_char_phrase", "levenshtein_threshold",
})

# ジャケットが曲名OCRの強弱によらず仲裁で勝つ帯（very strong）。
# arbitrate_title_candidates の jacket_very_strong 判定と、
# 曲ブロック全文OCR省略の判定で同じ定義を共有する。
JACKET_VERY_STRONG_MAX_DISTANCE = 6
JACKET_VERY_STRONG_MIN_MARGIN = 12


def jacket_distance_and_margin(jacket_title, jacket_candidates):
    """採用ジャケット曲名の (distance, margin, rank) を返す。

    margin は同名候補を除いた最小 distance との差で、仲裁と同じ
    定義。候補に採用曲名が無い場合は (None, None, None)、
    他候補が無い場合は margin が None になる。
    """
    ordered = sorted(
        [c for c in jacket_candidates or [] if c.get("title")],
        key=lambda c: (c.get("distance", 10 ** 9), c.get("title") or ""))
    for index, candidate in enumerate(ordered, start=1):
        if candidate.get("title") == jacket_title:
            distance = candidate.get("distance")
            others = [c.get("distance", 10 ** 9) for c in ordered
                      if c.get("title") != jacket_title]
            margin = (
                min(others) - distance
                if others and distance is not None else None)
            return distance, margin, index
    return None, None, None


def is_jacket_very_strong(jacket_title, jacket_candidates):
    """ジャケットが very strong 帯（distance<=6 かつ margin>=12）か。

    この帯では仲裁で OCR が strong でも weak/none でもジャケットが
    勝つため、曲名OCR結果は最終曲名を変えない。
    """
    if not jacket_title:
        return False
    distance, margin, _rank = jacket_distance_and_margin(
        jacket_title, jacket_candidates)
    return (
        distance is not None
        and distance <= JACKET_VERY_STRONG_MAX_DISTANCE
        and margin is not None
        and margin >= JACKET_VERY_STRONG_MIN_MARGIN)


def should_skip_song_block_ocr(*, jacket_title, jacket_candidates,
                               is_portrait, label_difficulty):
    """曲ブロック全文OCRを省略してよいかを返す純粋判定。

    条件は次の全て:
    - 非portrait（仲裁が定義されている範囲。portraitは既存挙動維持）
    - ジャケットが very strong 帯で、曲名OCRが最終曲名を変えない
    - 下半分ラベル候補から難易度が一意に決まっている
      （label_difficulty は select_label_difficulty の結果。
      候補なし・拮抗で None の場合は全文OCRの難易度情報が要る）
    """
    if is_portrait or not label_difficulty:
        return False
    return is_jacket_very_strong(jacket_title, jacket_candidates)


# ジャケット枠右端から曲ブロック切り抜き開始位置までの余白（画面幅比）。
# 曲名・難易度ラベルは枠の右に左揃えで置かれるため、枠右端より
# 少し左から切っても文字は欠けず、ジャケット絵柄の混入もほぼ無い。
JACKET_FRAME_CROP_PAD_RATIO = 0.015

# 枠として信頼できる検出方式。形状棄却（failure_reason 付き）の
# frame_bbox は他のピンク要素の外接矩形の可能性があるため使わない。
_JACKET_FRAME_METHODS = ("pink_frame_mask", "dim_frame_projection")


def jacket_frame_song_block_crop_start(
        *, jacket_title, jacket_candidates, jacket_crop_info,
        image_width, image_height, is_portrait):
    """下半分ラベルOCRを省略してよい場合の曲ブロック切り抜き開始x。

    下半分ラベルOCR（song_block_label_ocr）の役割は、曲ブロック
    全文OCRの切り抜き位置（難易度ラベル左端-50px）と、ジャケット
    very strong 時の全文OCR省略判定に使う難易度候補の2つ。
    very strong でない場合は全文OCRが必ず走り難易度もそこで読める
    ため、切り抜き位置だけジャケット枠右端で代替できればラベルOCR
    自体を省略できる（全文OCRでラベルを落とした場合は呼び出し側が
    ラベルOCRへフォールバックする）。

    省略できるのは次の全てを満たす場合だけ。満たさなければ None
    （従来通りラベルOCRを実行する）:
    - 非portrait（portraitは曲情報の配置が違い、既存挙動維持）
    - ジャケットが very strong 帯でない（very strong では省略判定に
      ラベル候補が要る）
    - ジャケット枠が信頼できる方式で検出できている（照合の成否は
      問わない。枠位置だけ使う）
    - 枠が画面左上の想定範囲にあり、切り抜き後に曲ブロック幅が
      十分残る
    """
    if is_portrait or not image_width or not image_height:
        return None
    if is_jacket_very_strong(jacket_title, jacket_candidates):
        return None
    info = jacket_crop_info if isinstance(jacket_crop_info, dict) else {}
    if info.get("failure_reason"):
        return None
    if info.get("method") not in _JACKET_FRAME_METHODS:
        return None
    frame = info.get("frame_bbox")
    if not frame or len(frame) != 4:
        return None
    try:
        fx0, fy0, fx1, fy1 = [float(value) for value in frame]
    except (TypeError, ValueError):
        return None
    width = float(image_width)
    height = float(image_height)
    if not (0 <= fx0 < fx1):
        return None
    if not (0.05 * width <= fx1 <= 0.30 * width):
        return None
    if fy0 > 0.10 * height or not (0.05 * height <= fy1 <= 0.35 * height):
        return None
    crop_start = max(0, int(fx1 - JACKET_FRAME_CROP_PAD_RATIO * width))
    if int(image_width) // 2 - crop_start < 0.15 * width:
        return None
    return crop_start


def arbitrate_title_candidates(*, jacket_title, jacket_candidates,
                               ocr_title, ocr_reason, ocr_candidates):
    """通常singleのジャケット/OCR競合を共同仲裁する。

    競合が無い場合（一致・片方だけ）は従来通り。競合時は
    ジャケット距離/marginとOCR採用理由から強弱を見て、明確な
    場合だけ勝者を決め、拮抗・両弱は誤判定よりnullを優先する。
    medleyはcalc側でsingleと区別できないため同じ扱いになる。
    """
    jacket_distance, jacket_margin, jacket_rank = (
        jacket_distance_and_margin(jacket_title, jacket_candidates))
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
        if jacket_distance <= JACKET_VERY_STRONG_MAX_DISTANCE \
                and (jacket_margin or 0) >= JACKET_VERY_STRONG_MIN_MARGIN:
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



def config_hash(thresholds=None, extra=None):
    payload = {
        "trace_version": TRACE_VERSION,
        "thresholds": {**DEFAULT_THRESHOLDS, **(thresholds or {})},
        "extra": extra or {},
    }
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_MASTER_HASH_CACHE = {}


def master_data_fingerprint(assets_dir="/app/assets"):
    """マスターデータの版として主要ファイルのハッシュを返す。

    トレース有効時だけ呼ばれる想定。mtime/size が同じなら再計算しない。
    読めないファイルは missing として明示し、例外で認識を落とさない。
    """
    names = ("musics.json", "musicDifficulties.json",
             "song_pronunciation.json")
    fingerprint = {}
    for name in names:
        path = Path(assets_dir) / name
        try:
            stat = path.stat()
            cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
            if cache_key not in _MASTER_HASH_CACHE:
                # 古い mtime の項目だけ落とし、3ファイル分は保持する。
                for old_key in list(_MASTER_HASH_CACHE):
                    if old_key[0] == str(path):
                        del _MASTER_HASH_CACHE[old_key]
                _MASTER_HASH_CACHE[cache_key] = _file_sha256(path)
            fingerprint[name] = {
                "sha256": _MASTER_HASH_CACHE[cache_key],
                "bytes": stat.st_size,
            }
        except OSError:
            fingerprint[name] = {"missing": True}
    return fingerprint


def code_fingerprint(base_dir=None):
    """認識コードの版。環境変数があれば優先し、無ければ主要ファイルのhash。"""
    explicit = (
        os.environ.get("RESULT_CALC_CODE_VERSION", "").strip()
        or os.environ.get("GIT_SHA", "").strip()
    )
    if explicit:
        return explicit
    base = Path(base_dir or Path(__file__).parent)
    digest = hashlib.sha256()
    found = False
    for name in (
            "result_calc.py", "trace_logic.py", "api_guard.py",
            "difficulty_resolve.py", "count_correction.py",
            "jacket_crop.py", "name_extract.py", "title_fallback.py"):
        path = base / name
        try:
            digest.update(name.encode("utf-8"))
            digest.update(path.read_bytes())
            found = True
        except OSError:
            continue
    return f"sha256:{digest.hexdigest()}" if found else "unknown"


# 計測対象の下位関数（title_fallback / name_extract 等）へ collector を
# 引数で引き回さずに済むよう、trace 有効時だけ contextvar へ置く。
# trace 無効時は None のままなので、公開経路では計測も直列化もしない。
_ACTIVE_TIMING_COLLECTOR = contextvars.ContextVar(
    "nenelobo_active_timing_collector", default=None)


def active_timing_collector():
    """現在のリクエストで有効な TraceCollector（無ければ None）。"""
    return _ACTIVE_TIMING_COLLECTOR.get()


@contextmanager
def timing_collector_context(collector):
    """collector を現在の実行コンテキストへ紐付ける。"""
    token = _ACTIVE_TIMING_COLLECTOR.set(collector)
    try:
        yield collector
    finally:
        _ACTIVE_TIMING_COLLECTOR.reset(token)


@contextmanager
def timing_stage(name):
    """trace 有効時だけ段階時間を測る。無効時は素通し。"""
    collector = active_timing_collector()
    if collector is None:
        yield
    else:
        with collector.stage(name):
            yield


def record_label_retry_attempt(index, elapsed_ms, perfect_count,
                               miss_count, *, error=False, call_id=None,
                               scope=None):
    """ラベル検出再試行の試行1回分を trace 有効時だけ記録する。

    記録するのは試行index・所要ms・位置件数・呼び出し連番・帯/全画面
    の別だけ。OCR本文・曲名・名前・識別子は含めない。trace 無効時
    （公開経路）は何もしない。
    """
    collector = active_timing_collector()
    if collector is not None:
        collector.label_retry_attempt(
            index, elapsed_ms, perfect_count, miss_count, error=error,
            call_id=call_id, scope=scope)


def record_counts_tesseract(reason, *, min_confidence=None,
                            sum_match=None, adopt_path=None,
                            attempts=None, retry_adopted=None,
                            context="counts"):
    """判定数tesseract先行の結果を trace 有効時だけ記録する。

    記録するのは理由（adopted / fewer_than_5 / invalid_values /
    low_confidence / sum_mismatch / error）と採用経路
    （all_high_confidence / relaxed）、最小confidence、合計が
    総ノーツ数に一致したか、試行回数（閾値バリアント再試行込み）、
    再試行で採用されたかだけ。OCR本文・数値は含めない。
    """
    collector = active_timing_collector()
    if collector is not None:
        collector.counts_tesseract(
            reason, min_confidence=min_confidence, sum_match=sum_match,
            adopt_path=adopt_path, attempts=attempts,
            retry_adopted=retry_adopted, context=context)


def record_counts_lenient_early_stop(
        *, recipes_run, recipes_total, purpose=None):
    """lenient 候補読み取りの早期打ち切りを trace 有効時だけ記録する。

    記録するのは実行レシピ数・全レシピ数・用途だけ。OCR本文・数値・
    曲名・名前は含めない。
    """
    collector = active_timing_collector()
    if collector is not None:
        collector.counts_lenient_early_stop(
            recipes_run=recipes_run, recipes_total=recipes_total,
            purpose=purpose)


def record_blur_label_search(*, searches, early_exit):
    """blurラベル探索の回数と早期終了を trace 有効時だけ記録する。"""
    collector = active_timing_collector()
    if collector is not None:
        collector.blur_label_search(
            searches=searches, early_exit=early_exit)


def record_versus_check(path, *, fallback_reason=None, input_size=None,
                        scaled_size=None, hit_confidence=None,
                        scaled_hit_confidence=None):
    """対戦画面判定の経路を trace 有効時だけ記録する。

    記録するのは経路・フォールバック理由・帯サイズ・ヒット
    confidence だけ。OCR本文・曲名・名前・識別子は含めない。
    trace 無効時（公開経路）は何もしない。
    """
    collector = active_timing_collector()
    if collector is not None:
        collector.versus_check(
            path,
            fallback_reason=fallback_reason,
            input_size=input_size,
            scaled_size=scaled_size,
            hit_confidence=hit_confidence,
            scaled_hit_confidence=scaled_hit_confidence,
        )


@contextmanager
def timing_ocr_call(reader, purpose, shape=None):
    """trace 有効時だけ OCR 呼び出し回数・時間・入力ピクセル数を測る。"""
    collector = active_timing_collector()
    if collector is None:
        yield
    else:
        with collector.ocr_call(reader, purpose, shape=shape):
            yield


def _shape_pixels(shape):
    """numpy shape 等から高さ×幅のピクセル数を返す。読めなければ 0。"""
    try:
        height, width = list(shape)[:2]
        pixels = int(height) * int(width)
    except (TypeError, ValueError):
        return 0
    return max(0, pixels)


class TraceCollector:
    """1画像分のトレースを組み立てる小さな collector。

    enabled=False のときは呼び出し側がそもそも作らない想定だが、
    念のため各メソッドは軽く済むようにしてある。

    段階時間は同名段階を蓄積する。入れ子段階は内訳として記録するが、
    残差計算では最上位段階だけを合計し、二重計上しない。
    """

    def __init__(self, *, image_sha256=None, width=None, height=None,
                 thresholds=None, config_extra=None, assets_dir="/app/assets"):
        self._started = time.perf_counter()
        self.record = {
            "trace_version": TRACE_VERSION,
            "image_id": f"sha256:{image_sha256}" if image_sha256 else None,
            "image": {
                "width": width,
                "height": height,
                "aspect_ratio": (
                    _round_float(width / height)
                    if width and height else None),
            },
            "screen_type": None,
            "code_version": code_fingerprint(),
            "master_data": master_data_fingerprint(assets_dir),
            "thresholds": {**DEFAULT_THRESHOLDS, **(thresholds or {})},
            "config_hash": config_hash(thresholds, config_extra),
            "timings_ms": {},
            "regions": {},
            "jacket": {},
            "title": {},
            "difficulty": {},
            "players": [],
            "arbitration": {},
            "final": {"results": []},
            "errors": [],
            "truncation": {},
            "performance": {},
        }
        self._stage_stack = []
        self._top_level_stages = []
        self._stage_calls = {}
        self._ocr_call_stats = {}
        self._flags = {}
        self._label_retry_attempts = []
        self._counts_tesseract = []
        self._counts_lenient_early_stops = []
        self._blur_label_search = None
        self._versus_check = None
        self._request_timing = {}
        self._layout = None
        self._player_count = None
        self._init_ms = (time.perf_counter() - self._started) * 1000
        self.record["timings_ms"]["trace_init"] = _round_float(
            self._init_ms, 3)
        self._top_level_stages.append("trace_init")
        self._stage_calls["trace_init"] = 1

    def begin_stage(self, name):
        """段階計測を開始し、end_stage へ渡す開始時刻を返す。

        大きな既存ループを with でインデントし直さずに親段階として
        測るための入口。通常は stage() を使う。
        """
        if not self._stage_stack and name not in self._top_level_stages:
            self._top_level_stages.append(name)
        self._stage_calls[name] = self._stage_calls.get(name, 0) + 1
        self._stage_stack.append(name)
        return time.perf_counter()

    def end_stage(self, name, started):
        """begin_stage で始めた段階を閉じて時間を蓄積する。"""
        try:
            elapsed = (time.perf_counter() - started) * 1000
            current = self.record["timings_ms"].get(name) or 0.0
            self.record["timings_ms"][name] = _round_float(
                current + elapsed, 3)
        except Exception:
            # 計測側の失敗で元の例外や認識結果を変えない。
            pass
        finally:
            if self._stage_stack and self._stage_stack[-1] == name:
                self._stage_stack.pop()
            elif name in self._stage_stack:
                self._stage_stack.remove(name)

    @contextmanager
    def stage(self, name):
        """段階時間を蓄積する。例外は握り潰さず、そのまま伝播させる。"""
        started = self.begin_stage(name)
        try:
            yield
        finally:
            self.end_stage(name, started)

    @contextmanager
    def ocr_call(self, reader, purpose, shape=None):
        """OCR 1回分の reader／用途／入力ピクセル数／時間を記録する。

        OCR テキスト本文や曲名・プレイヤー名は記録しない。例外時は
        errors 件数だけ増やし、例外自体はそのまま伝播させる。
        """
        started = time.perf_counter()
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            try:
                elapsed = (time.perf_counter() - started) * 1000
                key = (str(reader), str(purpose))
                stats = self._ocr_call_stats.setdefault(key, {
                    "count": 0,
                    "total_ms": 0.0,
                    "pixels_total": 0,
                    "pixels_max": 0,
                    "errors": 0,
                })
                pixels = _shape_pixels(shape)
                stats["count"] += 1
                stats["total_ms"] += elapsed
                stats["pixels_total"] += pixels
                stats["pixels_max"] = max(stats["pixels_max"], pixels)
                if failed:
                    stats["errors"] += 1
            except Exception:
                pass

    def label_retry_attempt(self, index, elapsed_ms, perfect_count,
                            miss_count, *, error=False, call_id=None,
                            scope=None):
        """再試行の試行index・所要ms・位置件数・呼び出し連番・範囲を蓄積する。"""
        try:
            self._label_retry_attempts.append({
                "index": int(index),
                "elapsed_ms": _round_float(elapsed_ms, 3),
                "perfect_count": int(perfect_count),
                "miss_count": int(miss_count),
                "error": bool(error),
                "call_id": (
                    int(call_id)
                    if isinstance(call_id, int)
                    and not isinstance(call_id, bool) else None),
                "scope": scope if scope in ("band", "full") else None,
            })
        except Exception:
            # 計測側の失敗で認識結果を変えない。
            pass

    def counts_tesseract(self, reason, *, min_confidence=None,
                         sum_match=None, adopt_path=None,
                         attempts=None, retry_adopted=None,
                         context="counts"):
        """判定数tesseract先行の理由・採用経路・最小confidence・合計一致だけを蓄積する。"""
        try:
            if reason not in (
                    "adopted", "fewer_than_5", "invalid_values",
                    "low_confidence", "sum_mismatch", "error"):
                return
            self._counts_tesseract.append({
                "reason": reason,
                "adopt_path": (
                    adopt_path
                    if adopt_path in ("all_high_confidence", "relaxed")
                    else None),
                "min_confidence": (
                    _round_float(min_confidence, 3)
                    if isinstance(min_confidence, (int, float))
                    and not isinstance(min_confidence, bool)
                    else None),
                "sum_match": (
                    sum_match if isinstance(sum_match, bool) else None),
                "attempts": (
                    attempts
                    if isinstance(attempts, int)
                    and not isinstance(attempts, bool)
                    and 1 <= attempts <= 4
                    else None),
                "retry_adopted": (
                    retry_adopted
                    if isinstance(retry_adopted, bool) else None),
                "context": (
                    context if context in ("counts", "versus")
                    else "counts"),
            })
        except Exception:
            pass

    def counts_lenient_early_stop(
            self, *, recipes_run, recipes_total, purpose=None):
        """lenient 早期打ち切りのレシピ数と用途だけを蓄積する。"""
        try:
            self._counts_lenient_early_stops.append({
                "recipes_run": int(recipes_run),
                "recipes_total": int(recipes_total),
                "purpose": (
                    purpose if purpose in (
                        "counts_lenient_candidate",
                        "counts_lenient_selection",
                        "counts_lenient_fallback",
                        "counts_blur_fallback",
                    ) else None),
            })
        except Exception:
            pass

    def blur_label_search(self, *, searches, early_exit):
        """blurラベル探索の回数と早期終了だけを残す。"""
        try:
            self._blur_label_search = {
                "searches": int(searches),
                "early_exit": bool(early_exit),
            }
        except Exception:
            pass

    def versus_check(self, path, *, fallback_reason=None, input_size=None,
                     scaled_size=None, hit_confidence=None,
                     scaled_hit_confidence=None):
        """対戦画面判定の経路・理由・帯サイズ・confidence だけを残す。

        経路と理由は既知の値だけを受け付け、OCR本文等は記録しない。
        """
        try:
            if path not in (
                    "scaled_positive", "scaled_negative",
                    "fallback_positive", "fallback_negative"):
                return
            if fallback_reason not in (
                    None, "partial_pair", "single_draw", "near_token",
                    "scaled_error"):
                fallback_reason = None

            def clean_size(size):
                if not isinstance(size, (list, tuple)) or len(size) < 2:
                    return None
                try:
                    return [int(size[0]), int(size[1])]
                except (TypeError, ValueError):
                    return None

            def clean_confidence(values):
                if not isinstance(values, dict):
                    return None
                cleaned = {}
                for key in ("win", "lose", "draw"):
                    value = values.get(key)
                    cleaned[key] = (
                        _round_float(value, 6)
                        if isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        else None)
                return cleaned

            self._versus_check = {
                "path": path,
                "fallback_reason": fallback_reason,
                "input_size": clean_size(input_size),
                "scaled_size": clean_size(scaled_size),
                "hit_confidence": clean_confidence(hit_confidence),
                "scaled_hit_confidence": clean_confidence(
                    scaled_hit_confidence),
            }
        except Exception:
            # 計測側の失敗で認識結果を変えない。
            pass

    def set_request_timing(self, *, queue_wait_ms=None,
                           image_decode_ms=None):
        """キュー待ちと画像デコードなど、実行枠外の時間を記録する。"""
        for key, value in (
                ("queue_wait_ms", queue_wait_ms),
                ("image_decode_ms", image_decode_ms)):
            if value is not None:
                self._request_timing[key] = _round_float(value, 3)
                self.record["timings_ms"][key] = self._request_timing[key]

    def set_layout(self, layout, player_count=None):
        """レイアウト種別と人数を記録する（計測集計の層別用）。"""
        if layout:
            self._layout = str(layout)
        if player_count is not None:
            try:
                self._player_count = max(0, int(player_count))
            except (TypeError, ValueError):
                pass

    def flag(self, name, *, executed, adopted=None):
        """フォールバック等の発火・採用を記録する（複数回は OR で蓄積）。"""
        current = self._flags.setdefault(
            str(name), {"executed": False, "adopted": None})
        current["executed"] = bool(current["executed"] or executed)
        if adopted is not None:
            current["adopted"] = bool(current["adopted"] or adopted)

    def set(self, key, value):
        self.record[key] = _jsonable(value)

    def update(self, key, value):
        current = self.record.setdefault(key, {})
        if isinstance(current, dict) and isinstance(value, dict):
            current.update(_jsonable(value))
        else:
            self.record[key] = _jsonable(value)

    def error(self, stage, exc):
        self.record["errors"].append({
            "stage": stage,
            "type": type(exc).__name__,
            # 例外文にはパス等が混ざりうるため、型だけ残す。
            "message": str(exc)[:200],
        })

    def cap(self, name, items, limit):
        capped, truncated, total = cap_list(items, limit)
        if truncated:
            self.record["truncation"][name] = {
                "kept": len(capped),
                "total": total,
                "limit": limit,
            }
        return capped

    def _derived_fallback_flags(self, results):
        """既存トレース項目からフォールバック発火・採用を補う。"""
        flags = {
            name: dict(value) for name, value in self._flags.items()}
        fallback = self.record.get("title_fallback") or {}
        portrait = fallback.get("portrait") or {}
        title_source = fallback.get("title_source")
        arbitration = self.record.get("arbitration") or {}
        if not title_source:
            title_source = arbitration.get("title_fallback_source")
        screen_type = self.record.get("screen_type")
        players = self.record.get("players") or []
        phases = {
            candidate.get("generation_phase")
            for player in players if isinstance(player, dict)
            for candidate in player.get("counts_candidates") or []
            if isinstance(candidate, dict)
        }
        selections = {
            player.get("selection")
            for player in players if isinstance(player, dict)
        }
        derived = {
            "title_wide_fallback": {
                "executed": bool(fallback.get("executed")),
                "adopted": title_source in ("jacket_wide", "ocr_wide"),
            },
            "title_portrait_fallback": {
                "executed": bool(portrait.get("executed")),
                "adopted": title_source in (
                    "ocr_portrait", "jacket_portrait_ocr_agreement"),
            },
            "label_easyocr_supplement": {
                "executed": False, "adopted": False},
            "counts_lenient_selection": {
                "executed": "lenient_selection" in phases,
                "adopted": None,
            },
            "counts_lenient_fallback": {
                "executed": "fallback_lenient" in phases,
                "adopted": "fallback_lenient" in selections,
            },
            "blur_fallback": {
                "executed": screen_type == "single_blur_fallback",
                "adopted": bool(
                    screen_type == "single_blur_fallback" and results),
            },
            "versus_screen": {
                "executed": screen_type == "versus",
                "adopted": bool(screen_type == "versus" and results),
            },
        }
        for name, value in derived.items():
            current = flags.setdefault(
                name, {"executed": False, "adopted": None})
            current["executed"] = bool(
                current["executed"] or value["executed"])
            if value["adopted"] is not None:
                current["adopted"] = bool(
                    current["adopted"] or value["adopted"])
        return flags

    def _performance_summary(self, results, execution_ms):
        timings = self.record["timings_ms"]
        accounted_ms = sum(
            float(timings.get(name) or 0.0)
            for name in self._top_level_stages)
        residual_ms = execution_ms - accounted_ms
        timings["execution"] = _round_float(execution_ms, 3)
        timings["accounted"] = _round_float(accounted_ms, 3)
        timings["residual"] = _round_float(residual_ms, 3)

        def aggregate(items):
            total = {
                "count": 0, "total_ms": 0.0, "pixels_total": 0,
                "pixels_max": 0, "errors": 0,
            }
            for stats in items:
                total["count"] += stats["count"]
                total["total_ms"] += stats["total_ms"]
                total["pixels_total"] += stats["pixels_total"]
                total["pixels_max"] = max(
                    total["pixels_max"], stats["pixels_max"])
                total["errors"] += stats["errors"]
            total["total_ms"] = _round_float(total["total_ms"], 3)
            return total

        by_reader = {}
        by_purpose = {}
        for (reader, purpose), stats in sorted(
                self._ocr_call_stats.items()):
            by_reader.setdefault(reader, []).append(stats)
            by_purpose.setdefault(purpose, []).append(stats)
        ocr_calls = aggregate(self._ocr_call_stats.values())
        ocr_calls["by_reader"] = {
            key: aggregate(value)
            for key, value in sorted(by_reader.items())}
        ocr_calls["by_purpose"] = {
            key: aggregate(value)
            for key, value in sorted(by_purpose.items())}

        layout = self._layout
        if not layout:
            screen_type = self.record.get("screen_type")
            aspect = (self.record.get("image") or {}).get("aspect_ratio")
            if screen_type == "versus":
                layout = "versus"
            elif screen_type == "multi":
                layout = "multi"
            elif screen_type == "unknown_no_label_regions":
                layout = "no_result"
            elif isinstance(aspect, (int, float)) and aspect < 1:
                layout = "portrait"
            elif screen_type:
                layout = "normal"
            else:
                layout = "unknown"
        player_count = self._player_count
        if player_count is None:
            player_count = len(results or [])
        queue_wait_ms = self._request_timing.get("queue_wait_ms")
        image_decode_ms = self._request_timing.get("image_decode_ms")
        measured_parts = [
            value for value in (
                queue_wait_ms, image_decode_ms, execution_ms)
            if value is not None]
        return {
            "queue_wait_ms": queue_wait_ms,
            "image_decode_ms": image_decode_ms,
            "execution_ms": _round_float(execution_ms, 3),
            "request_measured_ms": _round_float(
                sum(measured_parts), 3),
            "accounted_ms": _round_float(accounted_ms, 3),
            "residual_ms": _round_float(residual_ms, 3),
            "layout": layout,
            "player_count": player_count,
            "top_level_stages": list(self._top_level_stages),
            "stage_calls": dict(sorted(self._stage_calls.items())),
            "ocr_calls": ocr_calls,
            "fallbacks": self._derived_fallback_flags(results),
            "label_retry_attempts": [
                dict(attempt) for attempt in self._label_retry_attempts],
            "counts_tesseract": [
                dict(entry) for entry in self._counts_tesseract],
            "counts_lenient_early_stops": [
                dict(entry)
                for entry in self._counts_lenient_early_stops],
            "blur_label_search": (
                dict(self._blur_label_search)
                if self._blur_label_search is not None else None),
            "versus_check": (
                dict(self._versus_check)
                if self._versus_check is not None else None),
        }

    def finalize(self, results, *, screen_type=None, arbitration=None,
                 layout=None, player_count=None):
        if screen_type:
            self.record["screen_type"] = screen_type
        if layout or player_count is not None:
            self.set_layout(layout, player_count)
        if arbitration:
            self.update("arbitration", arbitration)
        self.record["final"] = {
            "results": sanitize_final_results(results),
        }
        execution_ms = (time.perf_counter() - self._started) * 1000
        self.record["timings_ms"]["total"] = _round_float(
            execution_ms, 3)
        self.record["performance"] = self._performance_summary(
            results, execution_ms)
        # JSONLへそのまま書けることをここで保証する。
        return json.loads(json.dumps(
            self.record, ensure_ascii=False, default=str))
