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

# tesseract 先行の二値化閾値。1回目は従来の180、合計不一致
# （sum_mismatch）で落ちた場合だけ140で1回再試行する。採用ゲート
# （合計一致＋5トークン中4つconfidence70以上）は変えないため、
# 採用が増えれば counts_fixed_attempts を丸ごと省略できる。
# v13時点で不採用は sum_mismatch 96/190人が大半で、再試行1回は
# 約0.28秒、省略できる fixed ループは1人あたり約1.7秒のため、
# 損益分岐は再試行対象の約16%救済。全滅でも追加は約27秒。
COUNTS_TESSERACT_THRESHOLDS = (180, 140)


def should_retry_tesseract_counts(reason):
    """閾値バリアントで再試行してよい不採用理由か。

    5トークン読めて合計だけ合わない sum_mismatch に限る。
    fewer_than_5 / low_confidence / invalid_values は二値化閾値を
    下げても改善見込みが薄く、overhead だけ増えるため再試行しない。
    """
    return reason == "sum_mismatch"


# ラベル再試行で帯を試す前処理パラメータ数。v5計測では帯10種を
# 空振りして全画面へ落ちる二度手間で再試行が悪化し、帯で成功した
# 記録は1・2番目だけだったため、帯は最初の3種に限る。
LABEL_RETRY_BAND_PARAM_LIMIT = 3

# ラベル再試行で全画面を試す前処理パラメータ数。300件計測
# （dev+validation、再試行発火18件）で成功した試行は帯の1・2番目と
# 全画面の3番目だけで、4番目以降は一度も成功していない。全画面
# 10種を空振りすると1件あたり約14秒かかり、未救済7件の裾を
# 押し上げている。観測された最大成功indexに1種の余裕を持たせて
# 全画面は最初の5種に限る。救済が落ちれば300件リプレイの
# changed・救済11件ゲートで検出して戻す。
LABEL_RETRY_FULL_PARAM_LIMIT = 5

# 判定数 fixed 前処理の拡大率上限。固定パラメータは resize_ratio
# 1.0〜1.5 だが、EasyOCR 検出側でも既定で拡大されるため二重拡大に
# なっており、ピクセル数が面積比で最大2.25倍に膨らむ。判定数字は
# ラベル文字より大きく、ラベル再試行でも拡大率1.0頭打ちで救済を
# 維持できた（#168）ため、counts 側も1.0で頭打ちにする。
# 精度影響は300件リプレイの changed 0件ゲートで検出する。
COUNTS_FIXED_MAX_RESIZE_RATIO = 1.0


# blur ラベル探索の検出キャンバス上限。探索画像は 1800x1080
# 正規化後の左60%×ラベル帯で常に 1080x583。EasyOCR 既定
# （canvas 2560・mag_ratio 1.5）では検出側が 1620x875 まで
# 拡大される。v18（dev+validation）では blur_fallback 発火13件・
# 中央値4.18秒・最大7.10秒で、結果なし7件（実行中央値25.3秒）
# でも中央値約4.9秒を占める裾の主因の1つ。ラベル文字は帯の中で
# 大きく、曖昧一致（編集距離2以内＋位置関係）で受けるため、
# 検出側だけ1280（面積比約0.62）へ落としても文字高は十分残る
# 想定。素の画像・アンシャープ側の2回とも同じ上限にし、追加の
# 再確認OCRは入れない（結果なしケースの裾を悪化させないため）。
# 採用が落ちれば300件リプレイの changed 0件・blur採用6件
# ゲートで検出して戻す。
BLUR_LABEL_OCR_CANVAS_SIZE = 1280

# 対戦画面ラベル探索の検出キャンバス上限。探索範囲は中央
# （幅50%×高さ55%）で、1800x1080正規化後なら900x594。
# EasyOCR既定（canvas 2560・mag_ratio 1.5）では検出側が
# 1350x891まで拡大される。v21集計では versus_screen 発火
# 11件・中央値約7.2秒で、うち versus_labels OCR が合計
# 約39秒（1件あたり約3.5秒）を占める裾だった。PERFECT/MISS
# ラベルは探索範囲の中で大きく、上限1280でも文字高は十分
# 残る想定。ただしラベルを見逃すと標準経路へ落ちて相手側の
# 数値を返しかねないため、上限側で両ラベルが揃わなければ
# 従来解像度で再確認する（空振り時のみ従来通りで、追加は
# 上限側OCR1回分だけ）。採用経路の弱化は300件リプレイの
# changed 0件ゲートで検出して戻す。
VERSUS_LABEL_OCR_CANVAS_SIZE = 1280


# 判定数OCR（fixed前処理ループ＋lenient候補読み取り）の検出
# キャンバス上限。入力は判定数列の右半分で、1800x1080正規化後の
# 典型サイズは長辺約400px。EasyOCR既定（canvas 2560・
# mag_ratio 1.5）では検出側が長辺約600pxまで拡大される。
# v23集計（dev+validation）では counts_fixed 541回・合計160.3秒、
# lenient系（fallback/selection/versus/blur）334回・合計112.0秒で、
# portraitレイアウトでは counts_fixed_attempts 寄与が7.31秒/件、
# multiでも4.31秒/件と裾の最大要因になっている。判定数字は
# 入力の中で大きく（5行で長辺を占める）、検出側だけ512
# （典型ケースで検出面積比約0.72）へ落としても文字高は十分
# 残る想定。発火条件・受理条件・選別は変えない。採用が落ちれば
# 300件リプレイの changed 0件・救済11件・blur採用6件ゲートで
# 検出して戻す。
COUNTS_OCR_CANVAS_SIZE = 512


def extract_versus_label_boxes(results, x_offset, y_offset):
    """対戦画面OCR結果から PERFECT / MISS の最初の box を返す。

    results は EasyOCR detail=1 形式（bbox, text, conf）の列。
    box は元画像座標へ戻した (x0, y0, x1, y1)。見つからなければ
    その側は None。テキスト本文は戻り値に含めない。
    """
    perfect_box = miss_box = None
    for bbox, text, _conf in results or []:
        up = str(text or "").upper()
        if "PERFECT" in up and perfect_box is None:
            xs = [p[0] + x_offset for p in bbox]
            ys = [p[1] + y_offset for p in bbox]
            perfect_box = (min(xs), min(ys), max(xs), max(ys))
        elif "MISS" in up and miss_box is None:
            xs = [p[0] + x_offset for p in bbox]
            ys = [p[1] + y_offset for p in bbox]
            miss_box = (min(xs), min(ys), max(xs), max(ys))
    return perfect_box, miss_box


def should_fallback_versus_labels(perfect_box, miss_box):
    """上限キャンバス側の結果を捨てて従来解像度で再確認するか。

    両ラベルが揃った場合だけ上限側を採用する。片方でも欠ければ
    見逃しの可能性があるため従来通り全解像度で読み直す。
    """
    return perfect_box is None or miss_box is None


def cap_counts_resize_ratio(resize_ratio):
    """判定数 fixed 前処理の拡大率を上限で頭打ちにして返す。"""
    return min(float(resize_ratio), COUNTS_FIXED_MAX_RESIZE_RATIO)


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


def should_stop_lenient_recipes(values, totals):
    """lenient 候補読み取りを打ち切ってよいか。

    候補の合計が総ノーツ数集合に一致したら、選別（choose_counts /
    select_counts）は一致候補を最優先で採るため、残りレシピは
    「別の一致候補を confidence で上書きする」可能性しか残らない。
    fixed 前処理ループが一致で即 break するのと同じ方針で打ち切る。
    totals が空（曲名不明・カスタム譜面疑い）なら打ち切らない。
    """
    if not values or not totals:
        return False
    return sum(values) in totals


def should_skip_unsharp(pair):
    """素の画像の結果でアンシャープ側 OCR を省略できるか。

    両ラベルとも編集距離0（完全一致）なら、アンシャープ側は距離を
    これ以上良くできない。box の微差より OCR 1回分の削減を取る。
    """
    return bool(pair) and pair[2] == 0 and pair[3] == 0
