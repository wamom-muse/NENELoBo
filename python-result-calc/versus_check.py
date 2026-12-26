"""対戦リザルト画面判定の純粋ロジック（縮小サイズ計算とトークン分類）。

判定条件は従来通り「上部帯に WIN+LOSE 両方、または DRAW×2」。
速度対策として帯を幅上限まで縮小してから OCR するが、縮小で
片方だけ読めた／類似トークンだけ残った場合は原寸判定へ
フォールバックする。その要否判定をここに切り出す。

easyocr / OpenCV 等の重い依存を持たないので単体テストできる
（test_versus_check.py）。
"""

import re

# 縮小後の帯の幅上限。WIN/LOSE は帯の中で大きい文字なので、
# 元幅2400px級を1280まで落としても文字高は十分残る想定。
# 余裕は trace のヒット confidence 分布で確認してから下げる。
VERSUS_STRIP_MAX_WIDTH = 1280

_TARGETS = ("WIN", "LOSE", "DRAW")

def scaled_strip_size(width, height, max_width=VERSUS_STRIP_MAX_WIDTH):
    """帯の縮小後サイズ (幅, 高さ) を返す。

    元幅が上限以下ならそのまま（拡大しない）。高さは比例させ、
    最低1pxを保証する。
    """
    width = int(width)
    height = int(height)
    if width <= max_width:
        return width, max(1, height)
    scaled_height = max(1, round(height * max_width / width))
    return max_width, scaled_height


def _levenshtein(a, b):
    """編集距離（小さい文字列用）。"""
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (ca != cb),
            ))
        previous = current
    return previous[-1]


def _normalize_token(text):
    """類似判定用に大文字化して英字のみ抽出する（W1N→WN、L0SE→LSE）。"""
    return re.sub(r"[^A-Z]", "", str(text).upper())


def _is_near_token(normalized):
    """WIN/LOSE/DRAW のどれかと編集距離1の類似トークンか。

    通常トークンへの過剰発火を避けるため、長さは対象語の
    -1〜+1文字、先頭文字は対象語と一致、という制約を付ける
    （例: WN / WIM / LSE / LOSF / DRW は該当、IN / ON / WONDER
    のような無関係語は該当しない。WON は距離1で該当するが、
    フォールバックが1回走るだけの安全側の誤発火として許容する）。
    """
    for target in _TARGETS:
        if target in normalized:
            continue
        if not (len(target) - 1 <= len(normalized) <= len(target) + 1):
            continue
        if not normalized or normalized[0] != target[0]:
            continue
        if _levenshtein(normalized, target) == 1:
            return True
    return False


def classify_versus_tokens(tokens):
    """OCR トークン列から対戦画面判定とフォールバック要否を返す。

    tokens は (テキスト, confidence) の列（テキストだけの列でも可）。
    戻り値 dict:
      positive: WIN+LOSE 両方、または DRAW×2（従来条件）
      has_win / has_lose / draw_count: 部分文字列一致の内訳
      near_token: 編集距離1の類似トークンがあったか
      fallback_reason: 陽性でないが原寸判定へ回すべき理由
        （partial_pair / single_draw / near_token）。不要なら None
      hit_confidence: WIN/LOSE/DRAW ごとにヒットしたトークンの
        confidence 最大値（無ければ None）
    """
    has_win = has_lose = False
    draw_count = 0
    near_token = False
    hit_confidence = {target.lower(): None for target in _TARGETS}

    for token in tokens or []:
        if isinstance(token, (list, tuple)):
            text = token[0] if token else ""
            confidence = token[1] if len(token) > 1 else None
        else:
            text, confidence = token, None
        upper = str(text).upper()
        for target in _TARGETS:
            if target in upper:
                key = target.lower()
                if target == "WIN":
                    has_win = True
                elif target == "LOSE":
                    has_lose = True
                else:
                    draw_count += 1
                if isinstance(confidence, (int, float)) and not isinstance(
                        confidence, bool):
                    current = hit_confidence[key]
                    if current is None or confidence > current:
                        hit_confidence[key] = float(confidence)
        if _is_near_token(_normalize_token(text)):
            near_token = True

    positive = (has_win and has_lose) or draw_count >= 2
    fallback_reason = None
    if not positive:
        if has_win or has_lose:
            fallback_reason = "partial_pair"
        elif draw_count == 1:
            fallback_reason = "single_draw"
        elif near_token:
            fallback_reason = "near_token"
    return {
        "positive": positive,
        "has_win": has_win,
        "has_lose": has_lose,
        "draw_count": draw_count,
        "near_token": near_token,
        "fallback_reason": fallback_reason,
        "hit_confidence": hit_confidence,
    }
