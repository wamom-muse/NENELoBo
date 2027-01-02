"""直撮りアンカー検出 Web アプリ（anchor-playground）。

PERFECT / MISS 中心点ヒートマップ検出モデル（ONNX）をエポック別に
切り替えて試せる公開試作。HTML 配信・画像受け取り・推論をこの
コンテナが担い、公開経路は dashboard 配下の /playground/ 中継
（直接ポートは localhost バインドのみ）。

プライバシー前提:
  - /api/infer の画像はメモリ上でのみ処理し、保存しない。
  - 画像が保存されるのは /api/submit で本人が同意した場合のみ。
"""
import io
import ipaddress
import json
import logging
import os
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.exceptions import RequestEntityTooLarge

from inference import (
    PEAK_SCORE_THRESH, ModelRegistry, default_model_id, run_inference,
)

BASE_DIR = Path(__file__).parent
ALLOWED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
SUBMIT_SOURCES = {"upload", "camera", "simulator", "unknown"}


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def build_config(config=None):
    cfg = {
        "model_dir": Path(os.environ.get("MODEL_DIR", "/app/models")),
        "submit_dir": Path(os.environ.get("SUBMIT_DIR", "/app/submissions")),
        "max_upload_bytes": _env_int("MAX_UPLOAD_BYTES", 12 * 1024 * 1024),
        # スマホ写真（48MP級）はフロント側で縮小してから送る前提。
        # 直接 API へ来た巨大画像のデコード爆弾対策として上限を置く。
        "max_pixels": _env_int("MAX_PIXELS", 40_000_000),
        "max_concurrent_infer": _env_int("MAX_CONCURRENT_INFER", 2),
        "infer_queue_timeout_seconds": _env_int(
            "INFER_QUEUE_TIMEOUT_SECONDS", 20),
        "infer_rate_limit": _env_int("INFER_RATE_LIMIT", 60),
        "infer_rate_window_seconds": _env_int(
            "INFER_RATE_WINDOW_SECONDS", 60),
        "submit_rate_limit": _env_int("SUBMIT_RATE_LIMIT", 5),
        "submit_rate_window_seconds": _env_int(
            "SUBMIT_RATE_WINDOW_SECONDS", 600),
        "submit_max_total_bytes": _env_int(
            "SUBMIT_MAX_TOTAL_BYTES", 512 * 1024 * 1024),
        "intra_op_threads": _env_int("ORT_INTRA_OP_THREADS", 2),
        # dashboard 中継が付ける X-Playground-Client-IP を信じるか。
        # このコンテナへ到達できるのは dashboard と localhost だけ
        # （127.0.0.1 バインド＋botnet 内）という前提の compose でのみ
        # 有効化する。直接公開する構成では有効化しないこと。
        "trust_client_ip_header": _env_bool("TRUST_CLIENT_IP_HEADER"),
        "session_factory": None,  # テスト用注入
    }
    if config:
        cfg.update(config)
    cfg["model_dir"] = Path(cfg["model_dir"])
    cfg["submit_dir"] = Path(cfg["submit_dir"])
    return cfg


class RateLimiter:
    """IP 単位のスライディングウィンドウ制限（プロセス内）。"""

    def __init__(self, limit, window_seconds):
        self.limit = max(1, int(limit))
        self.window = max(1, int(window_seconds))
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            # 空になったキーの掃除（キー数自体の膨張対策）
            if len(self._hits) > 10000:
                for k in [k for k, v in self._hits.items() if not v]:
                    del self._hits[k]
            return True


def _client_ip(cfg):
    if cfg["trust_client_ip_header"]:
        raw = request.headers.get("X-Playground-Client-IP", "").strip()
        if raw:
            try:
                return str(ipaddress.ip_address(raw))
            except ValueError:
                pass
    return request.remote_addr or "unknown"


def _error(message, status):
    return jsonify({"error": message}), status


def _decode_image(raw, max_pixels):
    """画像バイト列を検証して PIL.Image（EXIF 向き補正済み）を返す。

    戻り値: (image, format, error_message)
    """
    if not raw:
        return None, None, "画像が空です"
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            fmt = probe.format
            if fmt not in ALLOWED_FORMATS:
                return None, None, (
                    "対応していない画像形式です（JPEG / PNG / WebP のみ。"
                    "HEIC は非対応なので JPEG に変換してね）")
            width, height = probe.size
            if width <= 0 or height <= 0 or width * height > max_pixels:
                return None, None, (
                    f"画像が大きすぎます（{width}x{height}）。"
                    "長辺 2560px 程度まで縮小してね")
            probe.verify()
        with Image.open(io.BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            img.load()
            return img.convert("RGB"), fmt, None
    except Image.DecompressionBombError:
        return None, None, (
            "画像が大きすぎます。長辺 2560px 程度まで縮小してね")
    except (UnidentifiedImageError, OSError, ValueError):
        return None, None, "画像を読み取れませんでした（壊れているか非対応形式です）"


def _submit_total_bytes(submit_dir):
    total = 0
    if submit_dir.is_dir():
        for path in submit_dir.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    return total


def create_app(config=None):
    cfg = build_config(config)
    app = Flask(__name__, static_folder=str(BASE_DIR / "static"),
                static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = cfg["max_upload_bytes"] + 64 * 1024
    app.config["PLAYGROUND"] = cfg
    app.logger.setLevel(logging.INFO)
    if not app.logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(
            "[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
        app.logger.addHandler(handler)

    registry = ModelRegistry(
        cfg["model_dir"], session_factory=cfg["session_factory"],
        intra_op_threads=cfg["intra_op_threads"])
    app.config["REGISTRY"] = registry
    infer_semaphore = threading.BoundedSemaphore(
        max(1, cfg["max_concurrent_infer"]))
    infer_limiter = RateLimiter(
        cfg["infer_rate_limit"], cfg["infer_rate_window_seconds"])
    submit_limiter = RateLimiter(
        cfg["submit_rate_limit"], cfg["submit_rate_window_seconds"])

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(RequestEntityTooLarge)
    def _too_large(_e):
        limit_mb = cfg["max_upload_bytes"] // (1024 * 1024)
        return _error(f"アップロード上限（{limit_mb}MB）を超えています", 413)

    @app.errorhandler(404)
    def _not_found(_e):
        return _error("見つかりません", 404)

    @app.route("/")
    def index():
        response = send_from_directory(BASE_DIR / "static", "index.html")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.route("/healthz")
    def healthz():
        models = registry.models()
        return jsonify({
            "status": "ok" if models else "degraded",
            "models": len(models),
            "model_dir_exists": cfg["model_dir"].is_dir(),
        })

    @app.route("/api/models")
    def api_models():
        models = registry.models()
        return jsonify({
            "models": [m.public() for m in models],
            "default_model_id": default_model_id(models),
            "default_threshold": PEAK_SCORE_THRESH,
        })

    def _read_upload():
        """multipart の image を読み、(raw, image, format, error) を返す。"""
        upload = request.files.get("image")
        if upload is None:
            return None, None, None, _error("画像ファイル（image）がありません", 400)
        raw = upload.read(cfg["max_upload_bytes"] + 1)
        if len(raw) > cfg["max_upload_bytes"]:
            limit_mb = cfg["max_upload_bytes"] // (1024 * 1024)
            return None, None, None, _error(
                f"アップロード上限（{limit_mb}MB）を超えています", 413)
        image, fmt, err = _decode_image(raw, cfg["max_pixels"])
        if err:
            return None, None, None, _error(err, 400)
        return raw, image, fmt, None

    @app.route("/api/infer", methods=["POST"])
    def api_infer():
        if not infer_limiter.allow(_client_ip(cfg)):
            return _error("リクエストが多すぎます。少し待ってね", 429)
        models = registry.models()
        if not models:
            return _error(
                "モデルがまだ配置されていません（管理者の配置待ち）", 503)
        model_ids = []
        for value in request.form.getlist("model_id"):
            model_ids.extend(
                v.strip() for v in value.split(",") if v.strip())
        if not model_ids:
            model_ids = [default_model_id(models)]
        # 重複除去しつつ最大2モデル（比較用）
        model_ids = list(dict.fromkeys(model_ids))[:2]
        selected = []
        for model_id in model_ids:
            model = registry.get(model_id)
            if model is None:
                return _error(f"モデルが見つかりません: {model_id}", 404)
            selected.append(model)
        try:
            threshold = float(request.form.get(
                "threshold", PEAK_SCORE_THRESH))
        except ValueError:
            return _error("threshold が不正です", 400)
        if not 0.01 <= threshold <= 0.99:
            return _error("threshold は 0.01〜0.99 で指定してね", 400)
        include_heatmap = request.form.get("heatmap", "") in ("1", "true")

        _raw, image, _fmt, err = _read_upload()
        if err:
            return err

        acquired = infer_semaphore.acquire(
            timeout=cfg["infer_queue_timeout_seconds"])
        if not acquired:
            return _error("混み合っています。少し待ってから試してね", 503)
        try:
            results = [
                run_inference(registry, model, image,
                              score_thresh=threshold,
                              include_heatmap=include_heatmap)
                for model in selected
            ]
        except Exception:
            app.logger.exception("推論に失敗")
            return _error("推論に失敗しました（モデルの読み込み不良の可能性）", 500)
        finally:
            infer_semaphore.release()
        app.logger.info(
            "infer models=%s size=%dx%d peaks=%s ms=%s",
            ",".join(m.id for m in selected), image.size[0], image.size[1],
            [len(r["peaks"]) for r in results],
            [r["inference_ms"] for r in results])
        return jsonify({
            "image": {"width": image.size[0], "height": image.size[1]},
            "threshold": threshold,
            "results": results,
        })

    @app.route("/api/submit", methods=["POST"])
    def api_submit():
        if request.form.get("consent", "") not in ("1", "true", "yes"):
            return _error(
                "提出には同意チェックが必要です（画像が改善用に保存されます）",
                400)
        if not submit_limiter.allow(_client_ip(cfg)):
            return _error("提出が多すぎます。少し待ってね", 429)
        raw, image, fmt, err = _read_upload()
        if err:
            return err
        if _submit_total_bytes(cfg["submit_dir"]) + len(raw) \
                > cfg["submit_max_total_bytes"]:
            return _error("提出の受け付け容量が上限に達しています", 507)
        model_id = request.form.get("model_id", "")[:64]
        source = request.form.get("source", "unknown")
        if source not in SUBMIT_SOURCES:
            source = "unknown"
        comment = request.form.get("comment", "")[:500]
        peaks = None
        peaks_raw = request.form.get("peaks", "")
        if peaks_raw:
            try:
                peaks = json.loads(peaks_raw[:20000])
            except ValueError:
                peaks = None
        submission_id = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            + "-" + secrets.token_hex(6))
        day_dir = cfg["submit_dir"] / datetime.now(
            timezone.utc).strftime("%Y-%m-%d")
        try:
            day_dir.mkdir(parents=True, exist_ok=True)
            image_path = day_dir / (submission_id + ALLOWED_FORMATS[fmt])
            image_path.write_bytes(raw)
            meta = {
                "id": submission_id,
                "submitted_at": datetime.now(timezone.utc).isoformat(),
                "model_id": model_id or None,
                "source": source,
                "comment": comment,
                "image": {
                    "file": image_path.name,
                    "format": fmt,
                    "width": image.size[0],
                    "height": image.size[1],
                    "bytes": len(raw),
                },
                "peaks": peaks,
            }
            (day_dir / (submission_id + ".json")).write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            app.logger.exception("提出画像の保存に失敗")
            return _error("保存に失敗しました", 500)
        app.logger.info("submit id=%s model=%s source=%s bytes=%d",
                        submission_id, model_id, source, len(raw))
        return jsonify({"ok": True, "id": submission_id})

    return app


try:
    app = create_app()
except Exception:  # テスト等でモデルディレクトリが無い環境向け
    app = None

if __name__ == "__main__":
    port = int(os.environ.get("ANCHOR_PLAYGROUND_PORT", "53753"))
    (app or create_app()).run(host="0.0.0.0", port=port)
