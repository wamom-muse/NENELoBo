"""認識チューニング Phase 1 の運用者専用トレース共通部品。

EasyOCR / OpenCV などの重い依存を持たず、候補選別とトレース整形だけを
扱う。result_calc.py が実画像から候補を作り、ここで上限・秘匿・最終仲裁の
記録を揃える。labeling-app 側のオフライン再評価は、ここで定義した
trace_version / thresholds の意味を前提に同じ選別を再現する。
"""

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


class TraceCollector:
    """1画像分のトレースを組み立てる小さな collector。

    enabled=False のときは呼び出し側がそもそも作らない想定だが、
    念のため各メソッドは軽く済むようにしてある。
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
        }

    @contextmanager
    def stage(self, name):
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            self.record["timings_ms"][name] = _round_float(elapsed, 3)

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

    def finalize(self, results, *, screen_type=None, arbitration=None):
        if screen_type:
            self.record["screen_type"] = screen_type
        if arbitration:
            self.update("arbitration", arbitration)
        self.record["final"] = {
            "results": sanitize_final_results(results),
        }
        self.record["timings_ms"]["total"] = _round_float(
            (time.perf_counter() - self._started) * 1000, 3)
        # JSONLへそのまま書けることをここで保証する。
        return json.loads(json.dumps(
            self.record, ensure_ascii=False, default=str))
