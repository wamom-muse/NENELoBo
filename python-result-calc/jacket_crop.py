"""リザルト画面のジャケット枠検出。

標準リザルト画面では左上のピンク枠を色マスクで検出する。マルチの
結果モーダルでは背景がぼかし＋暗転していて枠のピンクが沈み
（実測 2388x1668: 枠色 BGR≈(132,71,96)、通常マスクは0ピクセル）、
ジャケット照合が不成立になって曲名特定が OCR 頼みになっていた。
通常マスクで取れないときは、暗転した紫枠のマスク＋投影（枠の縦横線は
列・行方向に長く伸びる）で枠位置を特定するフォールバックを使う。
実例2件（ペンタトニック / Calc.、どちらも2388x1668）で枠は
x270-443, y22-195 と正確に取れることを確認済み。

easyocr 等の重い依存を持たないので単体テストできる
（test_jacket_crop.py）。
"""

import numpy as np


def _crop_inside_frame(img, x0, y0, x1, y1):
    bw, bh = x1 - x0 + 1, y1 - y0 + 1
    if bw < 40 or bh < 40 or not (0.75 <= bw / bh <= 1.33):
        return None
    pad_x = int(bw * 0.06)
    pad_y = int(bh * 0.06)
    crop = img[y0 + pad_y : y1 + 1 - pad_y, x0 + pad_x : x1 + 1 - pad_x]
    return crop if crop.size else None


def _dim_frame_bbox(region):
    """暗転した紫枠の bbox を投影で返す。取れなければ None。

    枠の縦線・横線は列/行方向のマスク数が枠の辺長近くまで伸びる。
    難易度バッジや FULL COMBO 表示など他の紫要素は辺長ほど伸びない
    ので、最大値の45%を閾値にすると枠だけが残る。
    """
    b = region[:, :, 0].astype(int)
    g = region[:, :, 1].astype(int)
    r = region[:, :, 2].astype(int)
    mask = (b > 90) & (b > r + 15) & (r > g + 10)
    if mask.sum() < 100:
        return None
    col_counts = mask.sum(axis=0)
    row_counts = mask.sum(axis=1)
    threshold = max(30, int(0.45 * max(col_counts.max(), row_counts.max())))
    xs = np.nonzero(col_counts >= threshold)[0]
    ys = np.nonzero(row_counts >= threshold)[0]
    if len(xs) < 2 or len(ys) < 2:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


def detect_jacket_crop(img, x_range=(0.0, 0.19), y_range=(0.0, 0.20),
                       mask_fn=None):
    """ジャケットの枠を検出し、内側の画像を返す。

    既定は標準リザルト画面の左上ピンク枠。対戦画面では上部中央の
    マゼンタ枠を x_range / mask_fn で指定して使う。標準画面で通常
    マスクが取れないとき（マルチ結果モーダルの暗転背景など）は
    暗転紫枠のフォールバックで検出する。
    """
    h, w = img.shape[:2]
    x_off, y_off = int(w * x_range[0]), int(h * y_range[0])
    region = img[y_off : int(h * y_range[1]), x_off : int(w * x_range[1])]
    b = region[:, :, 0].astype(int)
    g = region[:, :, 1].astype(int)
    r = region[:, :, 2].astype(int)
    if mask_fn is None:
        mask = (r > 200) & (g > 70) & (g < 180) & (b > 170)
    else:
        mask = mask_fn(r, g, b)
    ys, xs = np.nonzero(mask)
    if len(xs) >= 100:
        crop = _crop_inside_frame(
            img,
            int(xs.min()) + x_off, int(ys.min()) + y_off,
            int(xs.max()) + x_off, int(ys.max()) + y_off,
        )
        if crop is not None:
            return crop
    if mask_fn is None:
        bbox = _dim_frame_bbox(region)
        if bbox is not None:
            x0, y0, x1, y1 = bbox
            return _crop_inside_frame(
                img, x0 + x_off, y0 + y_off, x1 + x_off, y1 + y_off)
    return None
