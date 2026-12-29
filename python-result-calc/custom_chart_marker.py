"""創作譜面（クリエイト譜面）マーカーの画像検知。

主判定は画面上部の難易度ピル（APPEND 等の彩色バッジ）内左端の
白い創作譜面ロゴ、副判定は画面下部のクリエイト譜面バー
（彩色グラデーション区間＋白い区間の横長バー）。どちらも
OCR を使わず色成分と形状だけで見るため、曲名・難易度・判定数の
既存経路には影響しない。作成者名などの文字は読まない・記録しない。

判定の優先順位:
- ピルが見つかりロゴがあれば custom（確定）。
- ピルが見つかりロゴが無ければ official。下部バーが同時に
  見えても主判定を優先する（本物の創作譜面にはロゴが付くため、
  ロゴ無し＋下部バーは下部側の誤検知かロゴの読み落としであり、
  公式を創作と誤確定しない側に倒す）。
- ピルが見つからない／ピル内文字が読めない場合だけ下部バーで
  custom（確定）を判定する（上部が切り取られた画像向け）。
- どちらも判定できなければ unknown。

入力は result_calc が扱う BGR uint8 画像を想定するが、使う色成分
（max-min の彩度差と min の白さ）はチャンネル順に依存しないため
RGB でも同じ結果になる。重い依存（cv2 / easyocr）を持たず
numpy だけで動くので単体テストできる
（test_custom_chart_marker.py）。

実測根拠（2026-12-30、本人提供の見本2枚）:
- 公式 2532x1170: ピル bbox (637,103,208,61)、ピル内白成分は
  文字のみ（幅19-24、左端成分の面積比 約0.96）。
- 創作 2360x1640: ピル bbox (467,117,235,69)、左端にロゴ
  （幅39・高さ28・fill 0.75、文字中央値に対する幅比 約1.77・
  面積比 約2.19）。
- 下部バー（創作のみ）: 下部14%帯で「白い横長ラン >= 0.15幅」と
  「彩色画素率 >= 0.08」が同行に揃う行が連続する。公式見本では
  白ラン最大 0.028幅で分離できる。
"""

import logging

import numpy as np

# 彩色（難易度ピル・下部バー左区間・次へボタン等）の判定。
# APPEND ピルの薄紫 (187,145,255) は max-min=110、ピンク
# (249,175,248) は 74。白文字は max-min がほぼ 0。
_SATURATED_DIFF = 70
_SATURATED_MAX = 140
# 白文字・白区間。ピルの薄い側でも min は 145-175 なので 200 で分離。
_WHITE_MIN = 200

# ピル候補の形状条件（幅に対する比で持つ。UI は横幅基準で
# スケールするため、縦横比の違うスクショでも効く）。
_PILL_MIN_WIDTH_RATIO = 0.045
_PILL_MAX_WIDTH_RATIO = 0.30
_PILL_MIN_HEIGHT_RATIO = 0.012  # 画像幅に対する高さ比
_PILL_MAX_HEIGHT_RATIO = 0.065
_PILL_MIN_ASPECT = 2.2
_PILL_MAX_ASPECT = 6.5
_PILL_MIN_FILL = 0.58
# ピル探索範囲: 画面上部・左寄り（曲情報ブロック内）。
_PILL_SEARCH_HEIGHT_RATIO = 0.28
_PILL_SEARCH_WIDTH_RATIO = 0.60
_MAX_PILL_CANDIDATES = 8

# ピル内白成分（文字とロゴ）。文字高はピル高の約0.41-0.43。
_GLYPH_MIN_HEIGHT_RATIO = 0.25
_GLYPH_MAX_HEIGHT_RATIO = 0.78
_GLYPH_MIN_AREA_RATIO = 0.004  # ピル面積に対する比
# ロゴ判定: 左端成分が文字中央値より十分に広く・大きいこと。
# 公式の左端文字（APPEND の A 等）は幅比 約1.26・面積比 約0.96、
# 創作ロゴは幅比 約1.77・面積比 約2.19。MASTER の M のような
# 広い文字でも面積比はここまで伸びない想定で両方を要求する。
_LOGO_MIN_WIDTH_RATIO = 1.42
_LOGO_MIN_AREA_RATIO = 1.60
_LOGO_MAX_LEFT_OFFSET_RATIO = 0.16  # ピル幅に対する左端位置
_LOGO_MIN_FILL = 0.58

# 下部クリエイト譜面バー: 下部帯で白い横長ランと彩色区間が
# 同じ行に揃う行が、一定の高さぶん続くこと。
_BOTTOM_BAND_RATIO = 0.16
_BOTTOM_MIN_LIGHT_RUN_RATIO = 0.15
_BOTTOM_MIN_SATURATED_RATIO = 0.08
_BOTTOM_MIN_ROWS_RATIO = 0.012  # 画像高に対する必要行数比
_BOTTOM_MIN_ROWS = 4

UNKNOWN_MARKER = {
    "chart_type": "unknown",
    "chart_type_reasons": [],
    "custom_chart_confirmed": False,
    "pill_found": False,
    "logo_detected": False,
    "bottom_indicator": False,
    "pill_box": None,
    "logo_width_ratio": None,
    "logo_area_ratio": None,
}


def _components(mask):
    """二値マスクの連結成分（8近傍）を bbox・面積・fill で返す。

    cv2 / scipy に依存しないラン長 union-find。対象はピル探索帯と
    ピル内部だけなので、画素数に対して十分速い。
    """
    height, width = mask.shape
    parent = []

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    runs = []  # (y, x0, x1) x1 は排他
    prev = []  # 前行の (x0, x1, run_index)
    for y in range(height):
        row = mask[y]
        if not row.any():
            prev = []
            continue
        edges = np.flatnonzero(np.diff(row.astype(np.int8)))
        starts = [0] if row[0] else []
        ends = []
        for e in edges:
            if row[e]:
                ends.append(int(e) + 1)
            else:
                starts.append(int(e) + 1)
        if row[-1]:
            ends.append(width)
        current = []
        pi = 0
        for x0, x1 in zip(starts, ends):
            idx = len(runs)
            runs.append((y, x0, x1))
            parent.append(idx)
            # 8近傍: 前行ランと [x0-1, x1] が重なれば連結
            while pi < len(prev) and prev[pi][1] < x0:
                pi += 1
            pj = pi
            while pj < len(prev) and prev[pj][0] <= x1:
                if prev[pj][1] >= x0:
                    union(idx, prev[pj][2])
                pj += 1
            current.append((x0, x1, idx))
        prev = current

    boxes = {}
    for idx, (y, x0, x1) in enumerate(runs):
        root = find(idx)
        area = x1 - x0
        box = boxes.get(root)
        if box is None:
            boxes[root] = [x0, y, x1, y + 1, area]
        else:
            box[0] = min(box[0], x0)
            box[1] = min(box[1], y)
            box[2] = max(box[2], x1)
            box[3] = max(box[3], y + 1)
            box[4] += area
    components = []
    for x0, y0, x1, y1, area in boxes.values():
        w, h = x1 - x0, y1 - y0
        components.append({
            "x": x0, "y": y0, "w": w, "h": h, "area": area,
            "fill": area / (w * h) if w and h else 0.0,
        })
    return components


def _median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _pill_candidates(saturated, width, height):
    search_h = max(1, int(height * _PILL_SEARCH_HEIGHT_RATIO))
    search_w = max(1, int(width * _PILL_SEARCH_WIDTH_RATIO))
    candidates = []
    for comp in _components(saturated[:search_h, :search_w]):
        w_ratio = comp["w"] / width
        h_ratio = comp["h"] / width
        aspect = comp["w"] / comp["h"] if comp["h"] else 0.0
        if not (_PILL_MIN_WIDTH_RATIO <= w_ratio
                <= _PILL_MAX_WIDTH_RATIO):
            continue
        if not (_PILL_MIN_HEIGHT_RATIO <= h_ratio
                <= _PILL_MAX_HEIGHT_RATIO):
            continue
        if not (_PILL_MIN_ASPECT <= aspect <= _PILL_MAX_ASPECT):
            continue
        if comp["fill"] < _PILL_MIN_FILL:
            continue
        candidates.append(comp)
    candidates.sort(key=lambda c: -c["area"])
    return candidates[:_MAX_PILL_CANDIDATES]


def _evaluate_pill(white, pill):
    """ピル内の白成分からロゴ有無を判定する。

    戻り値: (verdict, diagnostics)
    verdict は "logo" / "no_logo" / "inconclusive"。
    文字成分が3つ未満（ぼけで融合・欠落）なら公式とは断定しない。
    """
    x, y, w, h = pill["x"], pill["y"], pill["w"], pill["h"]
    glyphs = []
    for comp in _components(white[y:y + h, x:x + w]):
        height_ratio = comp["h"] / h if h else 0.0
        if not (_GLYPH_MIN_HEIGHT_RATIO <= height_ratio
                <= _GLYPH_MAX_HEIGHT_RATIO):
            continue
        if comp["area"] < _GLYPH_MIN_AREA_RATIO * w * h:
            continue
        glyphs.append(comp)
    if len(glyphs) < 3:
        return "inconclusive", {"glyph_count": len(glyphs)}
    # 文字行の中心から大きく外れた成分（装飾・ノイズ）を除く
    centers = [g["y"] + g["h"] / 2.0 for g in glyphs]
    median_center = _median(centers)
    glyphs = [
        g for g, c in zip(glyphs, centers)
        if abs(c - median_center) <= 0.30 * h
    ]
    if len(glyphs) < 3:
        return "inconclusive", {"glyph_count": len(glyphs)}
    glyphs.sort(key=lambda g: g["x"])
    leftmost, rest = glyphs[0], glyphs[1:]
    width_ratio = leftmost["w"] / _median([g["w"] for g in rest])
    area_ratio = leftmost["area"] / _median([g["area"] for g in rest])
    diagnostics = {
        "glyph_count": len(glyphs),
        "logo_width_ratio": round(float(width_ratio), 3),
        "logo_area_ratio": round(float(area_ratio), 3),
        "logo_left_offset_ratio": round(leftmost["x"] / w, 3) if w else None,
    }
    if (width_ratio >= _LOGO_MIN_WIDTH_RATIO
            and area_ratio >= _LOGO_MIN_AREA_RATIO
            and leftmost["x"] <= _LOGO_MAX_LEFT_OFFSET_RATIO * w
            and leftmost["fill"] >= _LOGO_MIN_FILL):
        return "logo", diagnostics
    return "no_logo", diagnostics


def _bottom_indicator(saturated, white, width, height):
    """下部クリエイト譜面バーの有無（作成者名等は読まない）。"""
    band_h = max(1, int(height * _BOTTOM_BAND_RATIO))
    band_white = white[height - band_h:]
    band_saturated = saturated[height - band_h:]
    saturated_ratio = band_saturated.mean(axis=1)
    # 各行の最長白ラン（行ごとに diff でラン長を数える）
    padded = np.zeros((band_h, width + 2), dtype=bool)
    padded[:, 1:-1] = band_white
    diff = np.diff(padded.astype(np.int8), axis=1)
    starts = np.argwhere(diff == 1)
    ends = np.argwhere(diff == -1)
    longest = np.zeros(band_h, dtype=int)
    if len(starts) and len(starts) == len(ends):
        lengths = ends[:, 1] - starts[:, 1]
        np.maximum.at(longest, starts[:, 0], lengths)
    hit_rows = (
        (longest >= _BOTTOM_MIN_LIGHT_RUN_RATIO * width)
        & (saturated_ratio >= _BOTTOM_MIN_SATURATED_RATIO)
    )
    needed = max(_BOTTOM_MIN_ROWS,
                 int(round(height * _BOTTOM_MIN_ROWS_RATIO)))
    return bool(hit_rows.sum() >= needed), int(hit_rows.sum())


def detect_chart_marker(img):
    """画像から創作譜面マーカーを判定する。例外は投げない。

    戻り値 dict:
      chart_type: "official" / "custom" / "unknown"
      chart_type_reasons: 根拠コードのリスト
        （difficulty_logo / bottom_indicator / difficulty_pill_no_logo）
      custom_chart_confirmed: マーカーで創作と確定したときだけ True
      pill_found / logo_detected / bottom_indicator: 各検知の有無
      pill_box: [x, y, w, h] 正規化座標（見つからなければ None）
      logo_width_ratio / logo_area_ratio: 左端白成分の比（診断用）
    """
    try:
        if img is None:
            return dict(UNKNOWN_MARKER)
        array = np.asarray(img)
        if array.ndim != 3 or array.shape[2] < 3:
            return dict(UNKNOWN_MARKER)
        height, width = array.shape[:2]
        if height < 40 or width < 40:
            return dict(UNKNOWN_MARKER)
        # 大きい画像は間引いてから見る（判定は全て幅・高さ比で
        # 持つため結果は変わらず、見本2枚で間引き後も同判定を
        # 確認済み）。全解像度だと 200-400ms かかる。
        stride = max(1, -(-width // 1600))
        if stride > 1:
            array = array[::stride, ::stride]
            height, width = array.shape[:2]
        channels = array[:, :, :3].astype(np.int16)
        channel_max = channels.max(axis=2)
        channel_min = channels.min(axis=2)
        saturated = (
            (channel_max - channel_min > _SATURATED_DIFF)
            & (channel_max > _SATURATED_MAX)
        )
        white = channel_min > _WHITE_MIN

        bottom, _bottom_rows = _bottom_indicator(
            saturated, white, width, height)

        verdict = None
        chosen_pill = None
        diagnostics = {}
        for pill in _pill_candidates(saturated, width, height):
            pill_verdict, pill_diag = _evaluate_pill(white, pill)
            if pill_verdict == "logo":
                verdict, chosen_pill, diagnostics = (
                    pill_verdict, pill, pill_diag)
                break
            if pill_verdict == "no_logo" and verdict is None:
                verdict, chosen_pill, diagnostics = (
                    pill_verdict, pill, pill_diag)
            elif verdict is None and chosen_pill is None:
                chosen_pill, diagnostics = pill, pill_diag

        marker = dict(UNKNOWN_MARKER)
        marker["bottom_indicator"] = bottom
        if chosen_pill is not None:
            marker["pill_found"] = True
            marker["pill_box"] = [
                round(chosen_pill["x"] / width, 4),
                round(chosen_pill["y"] / height, 4),
                round(chosen_pill["w"] / width, 4),
                round(chosen_pill["h"] / height, 4),
            ]
            marker["logo_width_ratio"] = diagnostics.get(
                "logo_width_ratio")
            marker["logo_area_ratio"] = diagnostics.get("logo_area_ratio")
        if verdict == "logo":
            marker.update({
                "chart_type": "custom",
                "chart_type_reasons": ["difficulty_logo"],
                "custom_chart_confirmed": True,
                "logo_detected": True,
            })
            if bottom:
                marker["chart_type_reasons"].append("bottom_indicator")
        elif verdict == "no_logo":
            marker.update({
                "chart_type": "official",
                "chart_type_reasons": ["difficulty_pill_no_logo"],
            })
        elif bottom:
            marker.update({
                "chart_type": "custom",
                "chart_type_reasons": ["bottom_indicator"],
                "custom_chart_confirmed": True,
            })
        return marker
    except Exception as e:  # 検知失敗で通常認識を落とさない
        logging.warning(f"創作譜面マーカー検知に失敗: {e}")
        return dict(UNKNOWN_MARKER)


def apply_chart_type(response, marker):
    """応答 dict と各 player 行へ chart_type 系フィールドを付ける。

    既存の custom_chart_suspected（総ノーツ数不一致等の疑い）は
    そのまま残し、根拠として total_notes_mismatch を足すだけにする。
    確定（custom_chart_confirmed）はマーカー検知時のみ True。
    """
    if not isinstance(response, dict):
        return response
    marker = marker if isinstance(marker, dict) else UNKNOWN_MARKER
    chart_type = marker.get("chart_type") or "unknown"
    base_reasons = list(marker.get("chart_type_reasons") or [])
    confirmed = bool(marker.get("custom_chart_confirmed"))
    top_reasons = list(base_reasons)
    for row in response.get("results") or []:
        if not isinstance(row, dict):
            continue
        reasons = list(base_reasons)
        if row.get("custom_chart_suspected"):
            if "total_notes_mismatch" not in reasons:
                reasons.append("total_notes_mismatch")
            if "total_notes_mismatch" not in top_reasons:
                top_reasons.append("total_notes_mismatch")
        row["chart_type"] = chart_type
        row["chart_type_reasons"] = reasons
        row["custom_chart_confirmed"] = confirmed
    response["chart_type"] = chart_type
    response["chart_type_reasons"] = top_reasons
    response["custom_chart_confirmed"] = confirmed
    return response


def marker_trace(marker):
    """trace 記録用 dict（個人情報・作成者名は含めない）。"""
    marker = marker if isinstance(marker, dict) else UNKNOWN_MARKER
    return {
        "chart_type": marker.get("chart_type") or "unknown",
        "chart_type_reasons": list(marker.get("chart_type_reasons") or []),
        "custom_chart_confirmed": bool(
            marker.get("custom_chart_confirmed")),
        "pill_found": bool(marker.get("pill_found")),
        "logo_detected": bool(marker.get("logo_detected")),
        "bottom_indicator": bool(marker.get("bottom_indicator")),
        "pill_box": marker.get("pill_box"),
        "logo_width_ratio": marker.get("logo_width_ratio"),
        "logo_area_ratio": marker.get("logo_area_ratio"),
    }
