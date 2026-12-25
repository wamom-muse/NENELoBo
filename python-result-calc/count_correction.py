"""判定カウント OCR 候補の総ノーツ数制約による選別・補正。

判定数字は 4 桁ゼロ埋めで、ゼロが薄く実数字が明るい表示のため、
前処理次第で「0021」→「911」、「0018」→「1」のような誤読が起きる。
曲名が特定できていれば、その曲の全難易度の総ノーツ数集合が既知
なので、判定合計が総ノーツ数に一致する候補を正として選べる。

候補は (values, confidence, source, raw_texts) のタプル:
- values: [perfect, great, good, bad, miss]
- confidence: 候補の信頼度（前処理順の疑似信頼度でもよい）
- source: 由来を示す文字列（ログ用）
- raw_texts: OCR 生文字列のリスト（無ければ None）

easyocr 等の重い依存を持たないので単体テストできる
（test_count_correction.py）。
"""

COUNT_KEYS = ("perfect", "great", "good", "bad", "miss")


def _values(candidate):
    return list(candidate[0])


def _confidence(candidate):
    return candidate[1] if len(candidate) > 1 else 0.0


def _source(candidate):
    return candidate[2] if len(candidate) > 2 else "?"


def _raw_texts(candidate):
    return candidate[3] if len(candidate) > 3 else None


def exact_match_candidate(candidates, totals):
    """合計が総ノーツ数集合に一致する候補のうち最良のものを返す。

    一致する候補が無ければ None。totals が空なら常に None。
    """
    if not candidates or not totals:
        return None
    matched = [c for c in candidates if sum(_values(c)) in totals]
    if not matched:
        return None
    return max(matched, key=_confidence)


def _digit_hamming(raw_text, corrected_value):
    """OCR 生文字列と補正後値の 4 桁ゼロ埋め同士の桁違い数を返す。"""
    raw = str(raw_text).zfill(4)[-4:]
    corrected = str(corrected_value).zfill(4)[-4:]
    return sum(1 for a, b in zip(raw, corrected) if a != b)


def residual_correction(candidates, totals):
    """残差補正: 1 項目だけを総ノーツ数との差分で置き換えた候補を返す。

    誤補正を避けるため条件は厳しくする:
    - 候補が 2 件以上あり、候補間で値が割れている項目がちょうど 1 つ
      （他の項目は全候補で一致＝確からしい、割れた項目が誤読箇所）
    - 割れた項目が PERFECT でない（最大項目の置き換えは危険すぎる）
    - 補正後の値が非負で、総ノーツ数の半分以下
    - 補正後の 4 桁表記が OCR 生文字列と 2 桁以内の違い
      （「911」→「0021」、「1」→「0018」はどちらも 2 桁違い）
    - 条件を満たす補正が一意に決まる

    戻り値: (補正後 values, 説明文字列) か None。
    """
    if not candidates or not totals:
        return None
    distinct = {tuple(_values(c)) for c in candidates}
    if len(distinct) < 2:
        return None
    varying = [
        i for i in range(5)
        if len({values[i] for values in distinct}) > 1
    ]
    if len(varying) != 1:
        return None
    index = varying[0]
    if index == 0:
        return None
    base_candidate = max(candidates, key=_confidence)
    base = _values(base_candidate)
    raw_texts = _raw_texts(base_candidate)
    raw = raw_texts[index] if raw_texts and index < len(raw_texts) \
        else str(base[index])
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
        corrections[tuple(corrected)] = (total, new_value)
    if len(corrections) != 1:
        return None
    corrected, (total, new_value) = next(iter(corrections.items()))
    description = (
        f"{COUNT_KEYS[index]} {base[index]}->{new_value} "
        f"(total={total}, source={_source(base_candidate)}, raw={raw!r})"
    )
    return list(corrected), description


def choose_counts(candidates, totals):
    """候補から判定カウントを選ぶ。(values, 選別方法の説明) か None。

    優先順位: 総ノーツ数一致候補 > 残差補正 > None。
    一致も補正もできなければ None を返し、呼び出し側が従来通り
    最初の候補を採用するか決める（無理に直さない）。
    """
    exact = exact_match_candidate(candidates, totals)
    if exact is not None:
        return _values(exact), f"総ノーツ数一致 ({_source(exact)})"
    residual = residual_correction(candidates, totals)
    if residual is not None:
        values, description = residual
        return values, f"残差補正: {description}"
    return None


def find_all_perfect_banners(details):
    """tesseract の image_to_data 結果から ALL PERFECT バナーを探す。

    戻り値は [(x, y, w, h, perfect_index)]。perfect_index はバナーの
    PERFECT 側トークンの添字で、ラベル収集から除外するために使う。
    判定は従来通り「ALL を含む語の次が PERFECT を含む語」（部分一致）。
    """
    texts = details["text"]
    banners = []
    for i, word in enumerate(texts):
        if "ALL" in word.upper():
            if i + 1 < len(texts) and "PERFECT" in texts[i + 1].upper():
                x = details["left"][i]
                y = details["top"][i]
                w = details["width"][i] + details["width"][i + 1]
                h = max(details["height"][i], details["height"][i + 1])
                banners.append((x, y, w, h, i + 1))
    return banners


def collect_label_positions(details, exclude_indices=()):
    """image_to_data 結果から PERFECT / MISS ラベル位置を収集する。

    収集条件と座標は従来の2回目OCR収集そのまま（"PERFECT" / "MISS"
    の部分一致、両方含む語は両方へ入る）。exclude_indices のトークン
    だけ PERFECT 側の収集から外す（ALL PERFECT バナーの PERFECT 側）。
    MISS 側は従来通り除外しない。
    """
    excluded = set(exclude_indices)
    perfect_positions = []
    miss_positions = []
    for i, word in enumerate(details["text"]):
        pos = (
            details["left"][i],
            details["top"][i],
            details["width"][i],
            details["height"][i],
        )
        if "PERFECT" in word.upper() and i not in excluded:
            perfect_positions.append(pos)
        if "MISS" in word.upper():
            miss_positions.append(pos)
    return perfect_positions, miss_positions


def merge_label_positions(existing, supplement, x_tolerance=40):
    """ラベル位置リストへ、x が重ならない補完位置だけを追加して返す。

    existing / supplement は (x, y, w, h) のリスト。切断プレイヤーの
    薄い PERFECT/MISS ラベルを tesseract が落とした場合に、EasyOCR の
    検出結果で補うために使う。x 順に並べて返す。
    """
    merged = list(existing)
    for pos in supplement:
        if all(abs(pos[0] - kept[0]) > x_tolerance for kept in merged):
            merged.append(pos)
    return sorted(merged, key=lambda p: p[0])


def pair_label_positions(perfect_positions, miss_positions):
    """PERFECT / MISS 位置を x の近さで対にして [(perfect, miss)] を返す。

    単純な zip だと片方だけ欠けたときに以降の対がずれるため、
    PERFECT ごとに最も x が近い未使用の MISS を割り当てる。
    """
    remaining = sorted(miss_positions, key=lambda p: p[0])
    pairs = []
    for perfect in sorted(perfect_positions, key=lambda p: p[0]):
        if not remaining:
            break
        miss = min(remaining, key=lambda p: abs(p[0] - perfect[0]))
        remaining.remove(miss)
        pairs.append((perfect, miss))
    return sorted(pairs, key=lambda pair: pair[0][0])
