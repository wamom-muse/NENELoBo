"""PERFECT / MISS 中心点ヒートマップ検出の推論コア。

前処理（レターボックス）・ピーク抽出・逆変換は学習ノートブック
``colab/train_perfect_miss.ipynb`` の ``letterbox_image`` /
``extract_heatmap_peaks`` / ``from_letterbox_point`` を移植したもの。
学習時と推論時で座標規約がずれると検出位置が系統的にずれるため、
パラメータ（余白色・stride・NMS・サブピクセル補正）はノートブックと
一致させること。

モデル入出力（ノートブックの ONNX 書き出し仕様）:
  入力  images   float32 [1, 3, 640, 640] RGB 0..1 レターボックス済み
  出力  heatmaps float32 [1, 2, 160, 160] sigmoid 確率
        ch0=PERFECT, ch1=MISS, stride 4
"""
import hashlib
import json
import math
import re
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image

INPUT_SIZE = 640
HEATMAP_STRIDE = 4
HEATMAP_SIZE = INPUT_SIZE // HEATMAP_STRIDE  # 160
LETTERBOX_PAD_COLOR = (114, 114, 114)
CLASS_NAMES = ("PERFECT", "MISS")
CH_TO_CLASS = {0: "PERFECT", 1: "MISS"}
PEAK_SCORE_THRESH = 0.30
PEAK_NMS_KERNEL = 5
PEAK_TOPK_PER_CLASS = 10
SUBPIXEL_REFINE = True

BEST_ONNX_NAME = "perfect_miss_center_heatmap_mobilenetv3_640.onnx"
_EPOCH_FILE_RE = re.compile(r"^epoch-(\d+)\.onnx$")


def _clamp01(v):
    return min(1.0, max(0.0, float(v)))


# ---------------------------------------------------------------------------
# レターボックス（ノートブック cell-05-letterbox の移植）
# ---------------------------------------------------------------------------

def compute_letterbox_params(orig_w, orig_h, input_size=INPUT_SIZE):
    """元画像サイズから input_size×input_size への変換係数を返す。"""
    if orig_w <= 0 or orig_h <= 0:
        raise ValueError(f"無効な画像サイズです: orig_w={orig_w}, orig_h={orig_h}")
    scale = min(input_size / float(orig_w), input_size / float(orig_h))
    new_w = max(1, min(input_size, int(round(orig_w * scale))))
    new_h = max(1, min(input_size, int(round(orig_h * scale))))
    pad_left = (input_size - new_w) // 2
    pad_top = (input_size - new_h) // 2
    return {
        "orig_w": int(orig_w),
        "orig_h": int(orig_h),
        "input_size": int(input_size),
        "scale": float(scale),
        "new_w": int(new_w),
        "new_h": int(new_h),
        "pad_left": int(pad_left),
        "pad_top": int(pad_top),
        "pad_right": int(input_size - new_w - pad_left),
        "pad_bottom": int(input_size - new_h - pad_top),
    }


def letterbox_image(pil_image, input_size=INPUT_SIZE,
                    pad_color=LETTERBOX_PAD_COLOR):
    """PIL.Image をアスペクト比保持＋余白パディングで正方形へ変換する。"""
    resample_bilinear = getattr(Image, "Resampling", Image).BILINEAR
    img = pil_image.convert("RGB")
    orig_w, orig_h = img.size
    params = compute_letterbox_params(orig_w, orig_h, input_size=input_size)
    resized = img.resize((params["new_w"], params["new_h"]),
                         resample=resample_bilinear)
    canvas = Image.new("RGB", (input_size, input_size), color=pad_color)
    canvas.paste(resized, (params["pad_left"], params["pad_top"]))
    return canvas, params


def from_letterbox_point(lb_pt, orig_w, orig_h, input_size=INPUT_SIZE):
    """レターボックス空間の中心点 -> 元画像正規化座標（＋元画像ピクセル）。

    余白（パディング）内の点は None を返す。
    """
    p = compute_letterbox_params(orig_w, orig_h, input_size=input_size)
    pixels = lb_pt.get("pixels")
    if isinstance(pixels, (list, tuple)) and len(pixels) == 2:
        x_px, y_px = float(pixels[0]), float(pixels[1])
    else:
        x_px = float(lb_pt["x"]) * input_size
        y_px = float(lb_pt["y"]) * input_size
    ox = (x_px - p["pad_left"]) / p["new_w"]
    oy = (y_px - p["pad_top"]) / p["new_h"]
    if ox < 0.0 or ox > 1.0 or oy < 0.0 or oy > 1.0:
        return None
    out = dict(lb_pt)
    out.pop("pixels", None)
    out["x"] = round(ox, 6)
    out["y"] = round(oy, 6)
    out["orig_pixels"] = [round(ox * orig_w, 4), round(oy * orig_h, 4)]
    return out


# ---------------------------------------------------------------------------
# ピーク抽出（ノートブック cell-08-dataset の移植）
# ---------------------------------------------------------------------------

def _maxpool2d_numpy(arr2d, kernel_size=PEAK_NMS_KERNEL):
    """純 NumPy の 2D max pooling（stride=1, same padding）。"""
    k = int(kernel_size)
    if k <= 1:
        return arr2d.copy()
    pad = k // 2
    padded = np.pad(arr2d, ((pad, pad), (pad, pad)),
                    mode="constant", constant_values=-np.inf)
    h, w = arr2d.shape
    out = np.full((h, w), -np.inf, dtype=arr2d.dtype)
    for dy in range(k):
        for dx in range(k):
            out = np.maximum(out, padded[dy:dy + h, dx:dx + w])
    return out


def extract_heatmap_peaks(heatmaps, stride=HEATMAP_STRIDE,
                          input_size=INPUT_SIZE,
                          score_thresh=PEAK_SCORE_THRESH,
                          nms_kernel=PEAK_NMS_KERNEL,
                          topk_per_class=PEAK_TOPK_PER_CLASS,
                          subpixel_refine=SUBPIXEL_REFINE):
    """2ch ヒートマップ [2, H, W] から局所最大 NMS＋閾値で中心点を抽出する。

    戻り値の座標はレターボックス空間（正規化 x, y と pixels）。
    """
    hm = np.asarray(heatmaps, dtype=np.float32)
    if hm.ndim == 4 and hm.shape[0] == 1:
        hm = hm[0]
    if hm.ndim != 3 or hm.shape[0] != len(CLASS_NAMES):
        raise ValueError(f"heatmaps の形状が不正です: {hm.shape}")
    _, h_hm, w_hm = hm.shape
    peaks = []
    eps = 1e-6
    for ch in range(len(CLASS_NAMES)):
        plane = hm[ch]
        pooled = _maxpool2d_numpy(plane, kernel_size=nms_kernel)
        is_peak = (plane >= score_thresh) & (plane == pooled)
        ys, xs = np.where(is_peak)
        if len(xs) == 0:
            continue
        scores = plane[ys, xs]
        order = np.argsort(-scores)[: int(topk_per_class)]
        cname = CH_TO_CLASS[ch]
        for idx in order:
            iy = int(ys[idx])
            ix = int(xs[idx])
            sc = float(scores[idx])
            rx, ry = float(ix), float(iy)
            if subpixel_refine and 1 <= ix < w_hm - 1 and 1 <= iy < h_hm - 1:
                lc = math.log(max(float(plane[iy, ix]), eps))
                lx_m = math.log(max(float(plane[iy, ix - 1]), eps))
                lx_p = math.log(max(float(plane[iy, ix + 1]), eps))
                denom_x = lx_m - 2.0 * lc + lx_p
                if denom_x < -1e-6:
                    dx = max(-0.5, min(0.5, 0.5 * (lx_m - lx_p) / denom_x))
                    rx += dx
                ly_m = math.log(max(float(plane[iy - 1, ix]), eps))
                ly_p = math.log(max(float(plane[iy + 1, ix]), eps))
                denom_y = ly_m - 2.0 * lc + ly_p
                if denom_y < -1e-6:
                    dy = max(-0.5, min(0.5, 0.5 * (ly_m - ly_p) / denom_y))
                    ry += dy
            x_px = (rx + 0.5) * float(stride)
            y_px = (ry + 0.5) * float(stride)
            peaks.append({
                "class": cname,
                "score": round(sc, 6),
                "x": round(_clamp01(x_px / float(input_size)), 6),
                "y": round(_clamp01(y_px / float(input_size)), 6),
                "pixels": [round(x_px, 4), round(y_px, 4)],
            })
    peaks.sort(key=lambda item: -item["score"])
    return peaks


def heatmap_png_data_uri(plane, rgb):
    """160x160 ヒートマップ1chを色付きRGBA PNGのdata URIにする。

    フロント側でレターボックス矩形へ引き伸ばして重ねる前提。
    値は sqrt で持ち上げて弱い反応も見えるようにする（表示専用）。
    """
    import base64
    import io

    arr = np.clip(np.asarray(plane, dtype=np.float32), 0.0, 1.0)
    alpha = (np.sqrt(arr) * 255.0).astype(np.uint8)
    rgba = np.zeros((*arr.shape, 4), dtype=np.uint8)
    rgba[..., 0] = rgb[0]
    rgba[..., 1] = rgb[1]
    rgba[..., 2] = rgb[2]
    rgba[..., 3] = alpha
    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


HEATMAP_COLORS = {"PERFECT": (255, 176, 32), "MISS": (56, 189, 248)}


# ---------------------------------------------------------------------------
# モデル探索・セッション管理
# ---------------------------------------------------------------------------

class ModelInfo:
    __slots__ = ("id", "label", "epoch", "path", "val_metrics", "sha256",
                 "source")

    def __init__(self, model_id, label, epoch, path, val_metrics=None,
                 sha256=None, source="scan"):
        self.id = model_id
        self.label = label
        self.epoch = epoch
        self.path = Path(path)
        self.val_metrics = val_metrics
        self.sha256 = sha256
        self.source = source

    def public(self):
        out = {"id": self.id, "label": self.label, "epoch": self.epoch}
        if self.val_metrics:
            out["val_metrics"] = self.val_metrics
        return out


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _manifest_entries(data):
    """manifest.json の形の揺れを吸収してエントリ一覧を返す。

    想定形: {"models": [ {...}, ... ]} / {"entries": [...]} /
    {"epochs": [...]} / [ {...}, ... ]。各エントリは epoch と
    file（または filename / path / onnx_file）を持つ。
    """
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        entries = None
        for key in ("models", "entries", "epochs", "files"):
            if isinstance(data.get(key), list):
                entries = data[key]
                break
        if entries is None:
            entries = []
    else:
        entries = []
    return [e for e in entries if isinstance(e, dict)]


def _resolve_inside(base, candidate):
    """candidate が base 配下に収まる場合だけ解決済み Path を返す。"""
    try:
        resolved = Path(candidate).resolve()
        base_resolved = Path(base).resolve()
    except OSError:
        return None
    if resolved == base_resolved or base_resolved in resolved.parents:
        return resolved
    return None


def discover_models(model_dir):
    """MODEL_DIR 配下から利用可能モデルを列挙する。

    優先順位（同じファイルは先に見つかった情報を採用）:
      (a) epochs/onnx/manifest.json
      (b) manifest.json
      (c) epochs/onnx/epoch-XX.onnx と epoch-XX.onnx の走査
      (d) 単体 best ONNX（+ model_meta.json の val 指標 / best_epoch）
    """
    model_dir = Path(model_dir)
    found = {}  # resolved path -> ModelInfo

    def add(info):
        key = str(info.path)
        if key not in found:
            found[key] = info

    if not model_dir.is_dir():
        return []

    for manifest_rel in ("epochs/onnx/manifest.json", "manifest.json"):
        manifest_path = model_dir / manifest_rel
        if not manifest_path.is_file():
            continue
        data = _read_json(manifest_path)
        for entry in _manifest_entries(data):
            name = (entry.get("file") or entry.get("filename")
                    or entry.get("path") or entry.get("onnx_file"))
            if not name:
                continue
            # manifest からの相対 -> MODEL_DIR からの相対 の順で探す
            resolved = None
            for base in (manifest_path.parent, model_dir,
                         model_dir / "epochs" / "onnx"):
                cand = _resolve_inside(model_dir, base / str(name))
                if cand is not None and cand.is_file():
                    resolved = cand
                    break
            if resolved is None:
                continue
            epoch = entry.get("epoch")
            try:
                epoch = int(epoch) if epoch is not None else None
            except (TypeError, ValueError):
                epoch = None
            if epoch is None:
                m = _EPOCH_FILE_RE.match(resolved.name)
                epoch = int(m.group(1)) if m else None
            model_id = f"epoch-{epoch:02d}" if epoch is not None else resolved.stem
            label = f"epoch {epoch}" if epoch is not None else resolved.stem
            add(ModelInfo(
                model_id, label, epoch, resolved,
                val_metrics=entry.get("val_metrics") or entry.get("val"),
                sha256=entry.get("sha256"),
                source="manifest",
            ))

    for sub in ("epochs/onnx", ""):
        scan_dir = model_dir / sub if sub else model_dir
        if not scan_dir.is_dir():
            continue
        for path in sorted(scan_dir.glob("epoch-*.onnx")):
            m = _EPOCH_FILE_RE.match(path.name)
            if not m or not path.is_file():
                continue
            epoch = int(m.group(1))
            resolved = _resolve_inside(model_dir, path)
            if resolved is None:
                continue
            add(ModelInfo(f"epoch-{epoch:02d}", f"epoch {epoch}", epoch,
                          resolved, source="scan"))

    best_path = model_dir / BEST_ONNX_NAME
    if best_path.is_file():
        resolved = _resolve_inside(model_dir, best_path)
        if resolved is not None:
            meta = _read_json(model_dir / "model_meta.json") or {}
            epoch = meta.get("best_epoch")
            try:
                epoch = int(epoch) if epoch is not None else None
            except (TypeError, ValueError):
                epoch = None
            label = "best" + (f" (epoch {epoch})" if epoch is not None else "")
            add(ModelInfo(
                "best", label, epoch, resolved,
                val_metrics=meta.get("val_metrics"),
                sha256=meta.get("onnx_sha256"),
                source="best",
            ))

    models = list(found.values())
    # epoch 昇順、epoch 不明（best 単体等）は末尾
    models.sort(key=lambda m: (m.epoch is None, m.epoch or 0, m.id))
    return models


def default_model_id(models):
    """既定モデル: best があれば best、無ければ最大 epoch。"""
    if not models:
        return None
    for m in models:
        if m.id == "best":
            return m.id
    return models[-1].id


def _file_fingerprint(path):
    try:
        st = Path(path).stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), None, None)


def create_session(path, intra_op_threads=2):
    """CPU 推論セッションを作る。

    intra_op_threads が 0 / None の場合は ONNX Runtime 既定
    （コア数に応じた自動設定）に任せる。ベンチマーク
    （bench_onnx.py）と本体でセッション生成条件を揃えるための共通口。
    """
    import onnxruntime as ort

    options = ort.SessionOptions()
    if intra_op_threads:
        options.intra_op_num_threads = max(1, int(intra_op_threads))
    options.inter_op_num_threads = 1
    return ort.InferenceSession(
        str(path), sess_options=options, providers=["CPUExecutionProvider"])


def _default_session_factory(path, intra_op_threads=2):
    return create_session(path, intra_op_threads=intra_op_threads)


class ModelRegistry:
    """モデル一覧の再走査と ONNX セッションの遅延生成・キャッシュ。

    manifest や ONNX ファイルの追加・差し替えは mtime/size の変化で
    検知し、再起動なしで反映する。セッションはファイル指紋単位で
    キャッシュするため、差し替えられたモデルは自動で読み直される。
    """

    def __init__(self, model_dir, session_factory=None, intra_op_threads=2):
        self.model_dir = Path(model_dir)
        self._session_factory = session_factory or (
            lambda p: _default_session_factory(p, intra_op_threads))
        self._lock = threading.Lock()
        self._models = []
        self._fingerprint = None
        self._sessions = {}  # fingerprint -> session

    def _scan_fingerprint(self, models):
        parts = [_file_fingerprint(m.path) for m in models]
        for rel in ("epochs/onnx/manifest.json", "manifest.json",
                    "model_meta.json"):
            p = self.model_dir / rel
            if p.is_file():
                parts.append(_file_fingerprint(p))
        digest = hashlib.sha256(repr(parts).encode()).hexdigest()
        return digest

    def models(self):
        """最新モデル一覧。変化があればセッションキャッシュを掃除する。"""
        models = discover_models(self.model_dir)
        fingerprint = self._scan_fingerprint(models)
        with self._lock:
            if fingerprint != self._fingerprint:
                self._fingerprint = fingerprint
                live = {_file_fingerprint(m.path) for m in models}
                self._sessions = {
                    k: v for k, v in self._sessions.items() if k in live}
            self._models = models
        return models

    def get(self, model_id):
        for m in self.models():
            if m.id == model_id:
                return m
        return None

    def session_for(self, model):
        key = _file_fingerprint(model.path)
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                session = self._session_factory(model.path)
                self._sessions[key] = session
            return session


def run_inference(registry, model, pil_image, score_thresh=PEAK_SCORE_THRESH,
                  include_heatmap=False):
    """1モデルで推論し、元画像座標のピーク一覧を返す。"""
    orig_w, orig_h = pil_image.size
    lb_img, params = letterbox_image(pil_image)
    arr = np.asarray(lb_img, dtype=np.float32) / 255.0
    tensor = np.ascontiguousarray(arr.transpose(2, 0, 1)[None, ...])
    session = registry.session_for(model)
    started = time.perf_counter()
    outputs = session.run(None, {"images": tensor})
    inference_ms = (time.perf_counter() - started) * 1000.0
    heatmaps = np.asarray(outputs[0], dtype=np.float32)
    if heatmaps.ndim == 4:
        heatmaps = heatmaps[0]
    if heatmaps.shape != (len(CLASS_NAMES), HEATMAP_SIZE, HEATMAP_SIZE):
        raise ValueError(f"モデルの出力形状が想定と違います: {heatmaps.shape}")
    # 山頂が格子の境目で同点になると隣接セルが複数ピークになるため、
    # 表示用に同クラス近接（2セル以内）の重複を畳む。抽出自体は
    # ノートブックと同一で、ここは表示側の後処理。
    deduped = []
    for peak in extract_heatmap_peaks(heatmaps, score_thresh=score_thresh):
        px, py = peak["pixels"]
        if any(kept["class"] == peak["class"]
               and abs(kept["pixels"][0] - px) <= 2 * HEATMAP_STRIDE
               and abs(kept["pixels"][1] - py) <= 2 * HEATMAP_STRIDE
               for kept in deduped):
            continue
        deduped.append(peak)
    peaks = []
    for peak in deduped:
        mapped = from_letterbox_point(peak, orig_w, orig_h)
        if mapped is None:
            continue  # 余白内の偽ピーク
        peaks.append({
            "class": mapped["class"],
            "score": mapped["score"],
            "x": mapped["x"],
            "y": mapped["y"],
            "x_px": mapped["orig_pixels"][0],
            "y_px": mapped["orig_pixels"][1],
        })
    result = {
        "model_id": model.id,
        "label": model.label,
        "epoch": model.epoch,
        "inference_ms": round(inference_ms, 1),
        "peaks": peaks,
        "letterbox": {
            "input_size": params["input_size"],
            "new_w": params["new_w"],
            "new_h": params["new_h"],
            "pad_left": params["pad_left"],
            "pad_top": params["pad_top"],
        },
    }
    if include_heatmap:
        result["heatmaps"] = {
            name: heatmap_png_data_uri(heatmaps[ch], HEATMAP_COLORS[name])
            for ch, name in CH_TO_CLASS.items()
        }
    return result
