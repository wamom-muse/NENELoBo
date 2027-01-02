"""PERFECT / MISS ラベル矩形（教師データ座標）の形式・検証・変換。

保存形式（画像ごとのサイドカー ``<画像名>.boxes.json``）::

    {
      "image": "....png",
      "coordinate_space": "original_image_normalized",
      "boxes": [
        {"class": "PERFECT", "x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.25,
         "source": "manual"}
      ],
      "source": "manual" | "auto-confirmed",
      "updated_at": "2026-12-31T21:00:00+09:00",
      "updated_by": {"id": "...", "username": "..."}
    }

座標は常に「原画像」基準の正規化値（0〜1）。表示用の中サイズ画像
（medium、アスペクト比維持の縮小）にもそのまま重ねられる。

学習・推論の前処理は 5:3 中央切り抜き→1800×1080 なので、
自動生成の下書き（PR-A）が切り抜き基準
（``center_crop_5_3_normalized``）で来た場合は、原画像の縦横比から
原画像基準へ変換して表示する。逆変換（原画像基準→切り抜き基準）は
``to_center_crop_box`` が担い、学習データ書き出しで使う想定。

下書きの読み込み口（優先順）:
1. ``<画像名>.boxes-draft.json``（上記保存形式と同じ形。PR-A が書く）
2. 予測サイドカー ``<画像名>.ocr.json`` 内の
   ``label_boxes`` / ``boxes`` / ``perfect_label_boxes`` +
   ``miss_label_boxes`` / ``results[].label_boxes``
   （coordinate_space が無ければ原画像基準とみなす）
"""
import math

COORDINATE_SPACE = "original_image_normalized"
CROP_COORDINATE_SPACE = "center_crop_5_3_normalized"
NORMALIZED_CROP_WIDTH = 1800
NORMALIZED_CROP_HEIGHT = 1080
NORMALIZED_CROP_SIZE = (NORMALIZED_CROP_WIDTH, NORMALIZED_CROP_HEIGHT)
BOX_CLASSES = ("PERFECT", "MISS")
BOX_SOURCES = ("manual", "auto")
BOX_RECORD_SOURCES = ("manual", "auto-confirmed")
DRAFT_ORIGINS = ("exact", "mismatch")
MAX_BOXES = 20  # 5人 × PERFECT/MISS = 10 が上限想定。余裕を持たせる
MIN_BOX_SIZE = 0.001


def normalize_draft_origin(value):
    """下書き由来を exact / mismatch へ正規化する。該当しなければ None。"""
    if not isinstance(value, str):
        return None
    s = value.strip().lower()
    return s if s in DRAFT_ORIGINS else None


def get_draft_origin(container):
    """下書き dict から由来（exact / mismatch / None）を取り出す。

    旧形式の下書き（draft_origin 欄なし）は None を返し互換を保つ。
    """
    if not isinstance(container, dict):
        return None
    for key in ("draft_origin", "origin"):
        origin = normalize_draft_origin(container.get(key))
        if origin is not None:
            return origin
    return None


def _num(value):
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _clamp01(v):
    return min(1.0, max(0.0, v))


def normalize_box(raw):
    """矩形1件を検証・正規化する。不正なら ValueError。

    受け付ける形:
    - {"class"|"label"|"name": "PERFECT", "x0","y0","x1","y1"}
    - {"class": ..., "x","y","width"|"w","height"|"h"}
    - {"class": ..., "bbox": [x0, y0, x1, y1]}
    座標は 0〜1 に丸め、x0>x1 等は入れ替える。
    """
    if not isinstance(raw, dict):
        raise ValueError("矩形はオブジェクトで指定してください")
    cls = str(raw.get("class") or raw.get("label")
              or raw.get("name") or "").strip().upper()
    if cls not in BOX_CLASSES:
        raise ValueError("class は PERFECT / MISS のどちらかです")
    if isinstance(raw.get("bbox"), (list, tuple)) and len(raw["bbox"]) == 4:
        x0, y0, x1, y1 = (_num(v) for v in raw["bbox"])
    elif "x0" in raw or "x1" in raw:
        x0, y0 = _num(raw.get("x0")), _num(raw.get("y0"))
        x1, y1 = _num(raw.get("x1")), _num(raw.get("y1"))
    else:
        x, y = _num(raw.get("x")), _num(raw.get("y"))
        w = _num(raw.get("width", raw.get("w")))
        h = _num(raw.get("height", raw.get("h")))
        if None in (x, y, w, h):
            raise ValueError("座標が数値ではありません")
        x0, y0, x1, y1 = x, y, x + w, y + h
    if None in (x0, y0, x1, y1):
        raise ValueError("座標が数値ではありません")
    x0, x1 = sorted((_clamp01(x0), _clamp01(x1)))
    y0, y1 = sorted((_clamp01(y0), _clamp01(y1)))
    if x1 - x0 < MIN_BOX_SIZE or y1 - y0 < MIN_BOX_SIZE:
        raise ValueError("矩形が小さすぎます")
    box = {
        "class": cls,
        "x0": round(x0, 6), "y0": round(y0, 6),
        "x1": round(x1, 6), "y1": round(y1, 6),
    }
    source = str(raw.get("source") or "").strip().lower()
    if source in BOX_SOURCES:
        box["source"] = source
    return box


def normalize_boxes(raw):
    """矩形リストを検証する。空リストは可（ラベル無し確認として保存）。"""
    if not isinstance(raw, list):
        raise ValueError("boxes はリストで指定してください")
    if len(raw) > MAX_BOXES:
        raise ValueError(f"boxes は{MAX_BOXES}件までです")
    return [normalize_box(b) for b in raw]


def _crop_rect(width, height):
    """5:3 中央切り抜き領域を原画像正規化座標 (x0, y0, x1, y1) で返す。"""
    if not width or not height:
        return 0.0, 0.0, 1.0, 1.0
    aspect = width / height
    target = 5 / 3
    if aspect > target:  # 横長: 左右を切る
        w = target / aspect
        return (1 - w) / 2, 0.0, (1 + w) / 2, 1.0
    h = aspect / target  # 縦長: 上下を切る
    return 0.0, (1 - h) / 2, 1.0, (1 + h) / 2


def from_center_crop_box(box, width, height):
    """切り抜き基準の矩形を原画像基準へ変換する。"""
    cx0, cy0, cx1, cy1 = _crop_rect(width, height)
    out = dict(box)
    out["x0"] = round(cx0 + box["x0"] * (cx1 - cx0), 6)
    out["x1"] = round(cx0 + box["x1"] * (cx1 - cx0), 6)
    out["y0"] = round(cy0 + box["y0"] * (cy1 - cy0), 6)
    out["y1"] = round(cy0 + box["y1"] * (cy1 - cy0), 6)
    return out


def to_center_crop_box(box, width, height):
    """原画像基準の矩形を 5:3 中央切り抜き基準へ変換する。

    切り抜き範囲に一部でも掛かれば範囲内へ丸める。
    完全に範囲外なら None（そのラベルは前処理で見えない）。
    """
    cx0, cy0, cx1, cy1 = _crop_rect(width, height)
    x0 = (box["x0"] - cx0) / (cx1 - cx0)
    x1 = (box["x1"] - cx0) / (cx1 - cx0)
    y0 = (box["y0"] - cy0) / (cy1 - cy0)
    y1 = (box["y1"] - cy0) / (cy1 - cy0)
    if x1 <= 0 or x0 >= 1 or y1 <= 0 or y0 >= 1:
        return None
    out = dict(box)
    out["x0"] = round(_clamp01(x0), 6)
    out["x1"] = round(_clamp01(x1), 6)
    out["y0"] = round(_clamp01(y0), 6)
    out["y1"] = round(_clamp01(y1), 6)
    if out["x1"] - out["x0"] < MIN_BOX_SIZE or \
            out["y1"] - out["y0"] < MIN_BOX_SIZE:
        return None
    return out


def to_center_crop_1800x1080_box(box, width, height,
                                 crop_size=NORMALIZED_CROP_SIZE):
    """原画像基準の矩形を 5:3 中央切り抜き→1800×1080 正規化空間へ変換する。

    戻り値は 5:3 切り抜き正規化座標 (x0, y0, x1, y1) に加え、
    1800×1080 ピクセル座標 pixels=[px0, py0, px1, py1] を持つ。
    切り抜き範囲外なら None。
    """
    cropped = to_center_crop_box(box, width, height)
    if cropped is None:
        return None
    cw, ch = crop_size
    if not cw or not ch or cw <= 0 or ch <= 0:
        raise ValueError("crop_size は正の幅・高さで指定してください")
    out = dict(cropped)
    out["pixels"] = [
        round(cropped["x0"] * cw, 4),
        round(cropped["y0"] * ch, 4),
        round(cropped["x1"] * cw, 4),
        round(cropped["y1"] * ch, 4),
    ]
    return out


def from_center_crop_1800x1080_box(crop_box, width, height,
                                   crop_size=NORMALIZED_CROP_SIZE):
    """5:3 中央切り抜き→1800×1080 正規化空間の矩形を原画像基準へ戻す。

    pixels=[px0, py0, px1, py1] が含まれていれば 1800×1080 ピクセル座標から
    正規化して変換し、無ければ x0, y0, x1, y1 を切り抜き正規化座標として変換する。
    """
    if not isinstance(crop_box, dict):
        raise ValueError("crop_box は辞書で指定してください")
    cw, ch = crop_size
    if not cw or not ch or cw <= 0 or ch <= 0:
        raise ValueError("crop_size は正の幅・高さで指定してください")
    norm = dict(crop_box)
    pixels = norm.pop("pixels", None)
    if isinstance(pixels, (list, tuple)) and len(pixels) == 4:
        px0, py0, px1, py1 = (_num(v) for v in pixels)
        if None in (px0, py0, px1, py1):
            raise ValueError("pixels が数値ではありません")
        norm["x0"] = _clamp01(px0 / cw)
        norm["y0"] = _clamp01(py0 / ch)
        norm["x1"] = _clamp01(px1 / cw)
        norm["y1"] = _clamp01(py1 / ch)
    return from_center_crop_box(norm, width, height)


def _boxes_from_container(container, width, height):
    """dict から矩形リストを取り出す。無ければ None。

    coordinate_space が切り抜き基準なら原画像基準へ変換する。
    不正な矩形が混ざっていたら下書き全体を捨てる（表示を壊さない）。
    """
    if not isinstance(container, dict):
        return None
    raw = None
    for key in ("label_boxes", "boxes"):
        if isinstance(container.get(key), list):
            raw = container[key]
            break
    if raw is None:
        perfect = container.get("perfect_label_boxes")
        miss = container.get("miss_label_boxes")
        if isinstance(perfect, list) or isinstance(miss, list):
            raw = ([{**b, "class": "PERFECT"} if isinstance(b, dict) else b
                    for b in (perfect or [])]
                   + [{**b, "class": "MISS"} if isinstance(b, dict) else b
                      for b in (miss or [])])
    if raw is None and isinstance(container.get("results"), list):
        collected = []
        for row in container["results"]:
            if isinstance(row, dict) and isinstance(
                    row.get("label_boxes"), list):
                collected.extend(row["label_boxes"])
        if collected:
            raw = collected
    if raw is None:
        return None
    try:
        boxes = normalize_boxes(raw)
    except ValueError:
        return None
    if container.get("coordinate_space") == CROP_COORDINATE_SPACE:
        boxes = [from_center_crop_box(b, width, height) for b in boxes]
    for b in boxes:
        b.setdefault("source", "auto")
    return boxes


def extract_draft(draft_sidecar, prediction, width=None, height=None):
    """下書き矩形を取り出す。{boxes, source, draft_origin} か None。

    draft_sidecar: <画像名>.boxes-draft.json の中身（無ければ None）
    prediction:    <画像名>.ocr.json の中身（無ければ None）
    """
    for container, source in ((draft_sidecar, "draft-sidecar"),
                              (prediction, "prediction")):
        boxes = _boxes_from_container(container, width, height)
        if boxes:
            return {
                "boxes": boxes,
                "source": source,
                "draft_origin": get_draft_origin(container),
            }
    return None


def boxes_equal(a, b):
    """矩形リストが（順序を除き）一致するか。source は見ない。"""
    def key(box):
        return (box["class"], box["x0"], box["y0"], box["x1"], box["y1"])
    return sorted(map(key, a or [])) == sorted(map(key, b or []))


def prediction_mismatch(label, prediction):
    """ラベルと予測が完全一致しないか。比較できなければ None。

    曲名・プレイヤー人数・難易度・判定数のどれかが違えば True。
    難易度真値不明（null）は不一致に数えない（evaluation と同じ扱い）。
    """
    if not isinstance(label, dict) or not isinstance(prediction, dict):
        return None
    results = prediction.get("results")
    if not isinstance(results, list):
        return None
    rows = [r for r in results if isinstance(r, dict)]
    truth = label.get("players")
    if not isinstance(truth, list):
        return None
    if len(rows) != len(truth):
        return True
    first = rows[0] if rows else {}
    if (str(first.get("song_title") or "").strip()
            != str(label.get("song_title") or "").strip()):
        return True
    for prow, trow in zip(rows, truth):
        if not isinstance(trow, dict):
            return True
        for k in ("perfect", "great", "good", "bad", "miss"):
            if prow.get(k) != trow.get(k):
                return True
        tdiff = trow.get("difficulty")
        if tdiff and str(prow.get("song_difficulty") or "").upper() \
                != str(tdiff).upper():
            return True
    return False
