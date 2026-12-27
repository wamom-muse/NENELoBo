"""速度改善の純粋ロジック（判定数tesseract先行・ラベル帯・blur早期終了）。

result_calc は import 時に EasyOCR を初期化するため、判定だけを
切り出して単体テストできるようにする。OCR 本体は result_calc 側。
"""

import re

# ラベル帯（1800x1080 正規化後の PERFECT は y 約0.47〜0.59、
# MISS は約0.73〜0.84 にある。上下に余裕を持たせた範囲）
LABEL_BAND_TOP_RATIO = 0.38
LABEL_BAND_BOTTOM_RATIO = 0.92

# tesseract 先行の confidence 閾値と、閾値以上が必要なトークン数。
# v6計測では最小confidenceが0〜9に138件と二極化し、そのうち合計が
# 総ノーツ数に一致していたのが35件あった。「1トークンだけほぼ0でも
# 合計は合っている」形が多いため、合計一致＋5トークン中4つ以上が
# 70以上で採用する（残り1つは不問）。誤読の相殺で合計が偶然一致する
# 事故は、300件リプレイのchanged 0件を採用ゲートにして押さえる。
COUNTS_TESSERACT_MIN_CONFIDENCE = 70.0
COUNTS_TESSERACT_MIN_CONFIDENT_TOKENS = 4
# 旧条件（全トークン80以上）でも採用できたかを trace で区別するための
# 閾値。緩和で新たに採用された件数を数える判断材料。
COUNTS_TESSERACT_ALL_HIGH_CONFIDENCE = 80.0

# 曲ブロック下半分の難易度ラベル tesseract 先行の confidence 閾値。
# 判定数のような合計一致の裏取りが無い代わり、英大文字 whitelist で
# 読んだトークンが難易度ラベル6種のいずれかへ完全一致すること自体を
# 条件にし、confidence は判定数の高信頼ラインと同じ70以上を要求する。
# 採用できなければ従来の EasyOCR en へ落ちる。誤ったラベル・位置の
# 採用は300件リプレイの changed 0件ゲートで検出する。
SONG_LABEL_TESSERACT_MIN_CONFIDENCE = 70.0

# ラベル再試行で帯を試す前処理パラメータ数。v5計測では帯10種を
# 空振りして全画面へ落ちる二度手間で再試行が悪化し、帯で成功した
# 記録は1・2番目だけだったため、帯は最初の3種に限る。
LABEL_RETRY_BAND_PARAM_LIMIT = 3


def label_band_bounds(height):
    """ラベル帯の (y0, y1) を返す。高さが小さくても空にならない。"""
    height = int(height)
    if height <= 0:
        return 0, 0
    y0 = min(height - 1, max(0, int(height * LABEL_BAND_TOP_RATIO)))
    y1 = min(height, max(y0 + 1, int(height * LABEL_BAND_BOTTOM_RATIO)))
    return y0, y1


def offset_positions(positions, dy):
    """(x, y, w, h) リストの y に帯の開始位置を足して元座標へ戻す。"""
    return [(x, y + dy, w, h) for x, y, w, h in positions]


def _parse_confidence(value):
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return None
    if confidence < 0:
        return None
    return confidence


def evaluate_tesseract_counts(
        tokens, totals,
        min_confidence=COUNTS_TESSERACT_MIN_CONFIDENCE,
        min_confident_tokens=COUNTS_TESSERACT_MIN_CONFIDENT_TOKENS):
    """tesseract の数字トークンを判定数として採用できるか判定する。

    tokens は (text, confidence) の列。採用条件は、数字トークン5つ
    以上・既存受理条件（perfect!=0、great<perfect*1.5）・5トークン中
    min_confident_tokens 個以上の confidence が閾値以上・合計が
    totals に一致、の全て。confidence が取得できない/負のトークンは
    閾値以上に数えない（残り1つの枠としてだけ許容される）。
    戻り値は {"values": list|None, "reason": str,
    "adopt_path": str|None, "min_confidence": float|None,
    "sum_match": bool|None}。reason は adopted / fewer_than_5 /
    invalid_values / low_confidence / sum_mismatch。adopt_path は
    採用時のみで、全トークン80以上（旧条件でも採用できた）の
    all_high_confidence と、緩和で新たに採用された relaxed の区別。
    sum_match は5トークン読めた場合に合計が totals へ一致したか
    （数値自体は trace に残さない）。
    """
    parsed = []
    for text, confidence in tokens:
        digits = re.sub(r"\D", "", str(text))
        if digits:
            parsed.append((int(digits), _parse_confidence(confidence)))
    if len(parsed) < 5:
        return {"values": None, "reason": "fewer_than_5",
                "adopt_path": None,
                "min_confidence": None, "sum_match": None}
    first = parsed[:5]
    values = [value for value, _conf in first]
    confidences = [conf for _value, conf in first]
    known = [conf for conf in confidences if conf is not None]
    min_conf = min(known) if known else None
    sum_match = sum(values) in totals
    if values[0] == 0 or values[1] >= values[0] * 1.5:
        return {"values": None, "reason": "invalid_values",
                "adopt_path": None,
                "min_confidence": min_conf, "sum_match": sum_match}
    confident = sum(
        1 for conf in confidences
        if conf is not None and conf >= min_confidence)
    if confident < min_confident_tokens:
        return {"values": None, "reason": "low_confidence",
                "adopt_path": None,
                "min_confidence": min_conf, "sum_match": sum_match}
    if not sum_match:
        return {"values": None, "reason": "sum_mismatch",
                "adopt_path": None,
                "min_confidence": min_conf, "sum_match": sum_match}
    adopt_path = (
        "all_high_confidence"
        if len(known) == 5
        and min_conf >= COUNTS_TESSERACT_ALL_HIGH_CONFIDENCE
        else "relaxed")
    return {"values": values, "reason": "adopted",
            "adopt_path": adopt_path,
            "min_confidence": min_conf, "sum_match": sum_match}


def select_tesseract_difficulty_labels(
        tokens, labels,
        min_confidence=SONG_LABEL_TESSERACT_MIN_CONFIDENCE):
    """tesseract トークンから採用できる難易度ラベルだけを選ぶ。

    tokens は text / confidence / left / top / width / height を持つ
    dict の列（image_to_data の並びを呼び出し側で束ねたもの）。
    大文字化後に labels へ完全一致し、confidence が閾値以上で、
    位置・サイズが正しく取れたトークンだけを採用する。confidence は
    EasyOCR と同じ 0-1 へ正規化して返す。戻り値は入力順の
    {"difficulty", "confidence", "left", "top", "width", "height"}
    リストで、複数採用時の選択（confidence 最大）は呼び出し側の
    既存ロジックに任せる。1つも無ければ空リスト。
    """
    label_set = {str(label).upper() for label in labels}
    adopted = []
    for token in tokens or []:
        if not isinstance(token, dict):
            continue
        text_up = str(token.get("text") or "").strip().upper()
        if text_up not in label_set:
            continue
        confidence = _parse_confidence(token.get("confidence"))
        if confidence is None or confidence < min_confidence:
            continue
        try:
            left = int(token["left"])
            top = int(token["top"])
            width = int(token["width"])
            height = int(token["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if width <= 0 or height <= 0:
            continue
        adopted.append({
            "difficulty": text_up,
            "confidence": min(confidence, 100.0) / 100.0,
            "left": left,
            "top": top,
            "width": width,
            "height": height,
        })
    return adopted


def select_fuzzy_label_pair(
        perfect_candidates, miss_candidates, width, height):
    """blur 用ラベル候補から妥当な (perfect, miss) の組を選ぶ。

    候補は (編集距離, -confidence, box) で、既存通り距離→confidence
    の順に最小を取る。位置関係（MISS が PERFECT より十分下、左端が
    揃っている）を満たさなければ None。戻り値は
    (perfect_box, miss_box, perfect_distance, miss_distance)。
    """
    if not perfect_candidates or not miss_candidates:
        return None
    perfect_distance, _neg_conf, perfect_box = min(perfect_candidates)
    miss_distance, _neg_conf, miss_box = min(miss_candidates)
    if miss_box[1] < perfect_box[1] + height * 0.1:
        return None
    if abs(miss_box[0] - perfect_box[0]) > width * 0.05:
        return None
    return perfect_box, miss_box, perfect_distance, miss_distance


def should_skip_unsharp(pair):
    """素の画像の結果でアンシャープ側 OCR を省略できるか。

    両ラベルとも編集距離0（完全一致）なら、アンシャープ側は距離を
    これ以上良くできない。box の微差より OCR 1回分の削減を取る。
    """
    return bool(pair) and pair[2] == 0 and pair[3] == 0
