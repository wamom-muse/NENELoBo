"""anchor-playground の単体/APIテスト。ONNX セッションはスタブ注入。"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))

from app import RateLimiter, create_app
from inference import (
    ModelRegistry, compute_letterbox_params, discover_models,
    extract_heatmap_peaks, from_letterbox_point, letterbox_image,
)


def make_heatmaps(points):
    """(class_index, x_px, y_px, score) のガウス風ヒートマップを作る。"""
    hm = np.zeros((2, 160, 160), dtype=np.float32)
    for ch, x_px, y_px, score in points:
        cx = x_px / 4 - 0.5
        cy = y_px / 4 - 0.5
        for iy in range(160):
            for ix in range(160):
                d2 = (ix - cx) ** 2 + (iy - cy) ** 2
                if d2 < 36:
                    hm[ch, iy, ix] = max(
                        hm[ch, iy, ix],
                        score * float(np.exp(-d2 / (2 * 2.0 ** 2))))
    return hm[None, ...]


class StubSession:
    def __init__(self, heatmaps=None, block_event=None):
        self.heatmaps = heatmaps if heatmaps is not None else make_heatmaps([
            (0, 320.0, 300.0, 0.95),   # PERFECT
            (1, 320.0, 420.0, 0.90),   # MISS
        ])
        self.block_event = block_event
        self.calls = 0

    def run(self, _outputs, inputs):
        self.calls += 1
        assert inputs["images"].shape == (1, 3, 640, 640)
        if self.block_event is not None:
            self.block_event.wait(timeout=5)
        return [self.heatmaps]


def image_bytes(size=(1280, 720), fmt="PNG", color=(40, 60, 90)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


class LetterboxTest(unittest.TestCase):
    def test_roundtrip(self):
        for w, h in ((2532, 1170), (1170, 2532), (1920, 1080), (1000, 1000)):
            p = compute_letterbox_params(w, h)
            self.assertEqual(p["new_w"] + p["pad_left"] + p["pad_right"], 640)
            self.assertEqual(p["new_h"] + p["pad_top"] + p["pad_bottom"], 640)
            lb = {"class": "PERFECT",
                  "pixels": [0.3 * p["new_w"] + p["pad_left"],
                             0.6 * p["new_h"] + p["pad_top"]]}
            back = from_letterbox_point(lb, w, h)
            self.assertAlmostEqual(back["x"], 0.3, places=4)
            self.assertAlmostEqual(back["y"], 0.6, places=4)

    def test_padding_peak_is_none(self):
        self.assertIsNone(from_letterbox_point(
            {"class": "MISS", "pixels": [320.0, 5.0]}, 1920, 1080))

    def test_letterbox_image_shape_and_pad(self):
        canvas, params = letterbox_image(Image.new("RGB", (1920, 1080)))
        self.assertEqual(canvas.size, (640, 640))
        self.assertEqual(canvas.getpixel((0, 0)), (114, 114, 114))
        self.assertGreater(params["pad_top"], 0)


class PeakExtractionTest(unittest.TestCase):
    def test_known_positions(self):
        hm = make_heatmaps([(0, 173.2, 291.6, 0.95), (1, 173.8, 449.2, 0.9)])[0]
        peaks = extract_heatmap_peaks(hm, score_thresh=0.5)
        self.assertEqual(len(peaks), 2)
        by_class = {p["class"]: p for p in peaks}
        self.assertAlmostEqual(by_class["PERFECT"]["pixels"][0], 173.2, delta=1.0)
        self.assertAlmostEqual(by_class["PERFECT"]["pixels"][1], 291.6, delta=1.0)
        self.assertAlmostEqual(by_class["MISS"]["pixels"][1], 449.2, delta=1.0)

    def test_threshold_and_nms(self):
        hm = make_heatmaps([(0, 321.0, 319.0, 0.4)])[0]
        self.assertEqual(extract_heatmap_peaks(hm, score_thresh=0.5), [])
        peaks = extract_heatmap_peaks(hm, score_thresh=0.3)
        self.assertEqual(len(peaks), 1)  # NMS で近傍の重複が出ない


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, rel, data=b"onnx"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_no_models(self):
        self.assertEqual(discover_models(self.root), [])
        self.assertEqual(discover_models(self.root / "missing"), [])

    def test_manifest_epochs(self):
        self.touch("epochs/onnx/epoch-01.onnx")
        self.touch("epochs/onnx/epoch-10.onnx")
        (self.root / "epochs/onnx/manifest.json").write_text(json.dumps({
            "models": [
                {"epoch": 1, "file": "epoch-01.onnx", "sha256": "a",
                 "val_metrics": {"f1": 0.9}},
                {"epoch": 10, "file": "epoch-10.onnx", "sha256": "b",
                 "val_metrics": {"f1": 0.98}},
            ]}), encoding="utf-8")
        models = discover_models(self.root)
        self.assertEqual([m.id for m in models], ["epoch-01", "epoch-10"])
        self.assertEqual(models[1].val_metrics["f1"], 0.98)

    def test_scan_without_manifest(self):
        self.touch("epochs/onnx/epoch-03.onnx")
        self.touch("epoch-05.onnx")
        models = discover_models(self.root)
        self.assertEqual([m.id for m in models], ["epoch-03", "epoch-05"])

    def test_best_single_with_meta(self):
        self.touch("perfect_miss_center_heatmap_mobilenetv3_640.onnx")
        (self.root / "model_meta.json").write_text(json.dumps({
            "best_epoch": 7, "val_metrics": {"f1": 0.985},
            "onnx_sha256": "abc"}), encoding="utf-8")
        models = discover_models(self.root)
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0].id, "best")
        self.assertEqual(models[0].epoch, 7)
        self.assertIn("epoch 7", models[0].label)

    def test_manifest_path_traversal_rejected(self):
        outside = self.root.parent / "outside-secret.onnx"
        outside.write_bytes(b"x")
        try:
            (self.root / "manifest.json").write_text(json.dumps({
                "models": [{"epoch": 1, "file": "../outside-secret.onnx"}]}),
                encoding="utf-8")
            self.assertEqual(discover_models(self.root), [])
        finally:
            outside.unlink(missing_ok=True)

    def test_reload_and_session_invalidation(self):
        path = self.touch("epoch-01.onnx", b"v1")
        created = []

        def factory(p):
            created.append(Path(p).name)
            return StubSession()

        registry = ModelRegistry(self.root, session_factory=factory)
        self.assertEqual([m.id for m in registry.models()], ["epoch-01"])
        registry.session_for(registry.get("epoch-01"))
        registry.session_for(registry.get("epoch-01"))
        self.assertEqual(len(created), 1)  # キャッシュされる

        # 新エポック追加が再起動なしで見える
        self.touch("epoch-02.onnx", b"v2")
        self.assertEqual([m.id for m in registry.models()],
                         ["epoch-01", "epoch-02"])

        # 差し替え（mtime/size 変化）でセッションを読み直す
        path.write_bytes(b"v1-replaced-longer")
        os.utime(path, (time.time() + 10, time.time() + 10))
        registry.models()
        registry.session_for(registry.get("epoch-01"))
        self.assertEqual(len(created), 2)


class RateLimiterTest(unittest.TestCase):
    def test_window(self):
        limiter = RateLimiter(limit=2, window_seconds=60)
        self.assertTrue(limiter.allow("a", now=100.0))
        self.assertTrue(limiter.allow("a", now=101.0))
        self.assertFalse(limiter.allow("a", now=102.0))
        self.assertTrue(limiter.allow("b", now=102.0))
        self.assertTrue(limiter.allow("a", now=200.0))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.model_dir = root / "models"
        self.submit_dir = root / "submissions"
        self.model_dir.mkdir()
        self.stub = StubSession()
        self.app = self.make_app()
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def make_app(self, **overrides):
        cfg = {
            "model_dir": self.model_dir,
            "submit_dir": self.submit_dir,
            "session_factory": lambda _p: self.stub,
        }
        cfg.update(overrides)
        app = create_app(cfg)
        app.config["TESTING"] = True
        return app

    def add_model(self, name="epoch-01.onnx"):
        (self.model_dir / name).write_bytes(b"onnx")

    def infer(self, client=None, data=None, **form):
        payload = {"image": (io.BytesIO(data or image_bytes()), "r.png")}
        payload.update(form)
        return (client or self.client).post(
            "/api/infer", data=payload, content_type="multipart/form-data")

    def test_index_and_static(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("直撮りアンカー検出", resp.get_data(as_text=True))
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)
        self.assertEqual(self.client.get("/static/style.css").status_code, 200)

    def test_health_and_models_without_models(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "degraded")
        data = self.client.get("/api/models").get_json()
        self.assertEqual(data["models"], [])
        self.assertIsNone(data["default_model_id"])
        self.assertEqual(self.infer().status_code, 503)

    def test_infer_peaks_and_heatmap(self):
        self.add_model()
        resp = self.infer(heatmap="1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["image"], {"width": 1280, "height": 720})
        result = data["results"][0]
        self.assertEqual(result["model_id"], "epoch-01")
        classes = {p["class"] for p in result["peaks"]}
        self.assertEqual(classes, {"PERFECT", "MISS"})
        for peak in result["peaks"]:
            self.assertTrue(0 <= peak["x"] <= 1)
            self.assertTrue(0 <= peak["y"] <= 1)
            self.assertAlmostEqual(peak["x_px"], peak["x"] * 1280, delta=1)
        self.assertTrue(
            result["heatmaps"]["PERFECT"].startswith("data:image/png;base64,"))

    def test_infer_compare_two_models(self):
        self.add_model("epoch-01.onnx")
        self.add_model("epoch-10.onnx")
        resp = self.client.post("/api/infer", data={
            "image": (io.BytesIO(image_bytes()), "r.png"),
            "model_id": ["epoch-01", "epoch-10"],
        }, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [r["model_id"] for r in resp.get_json()["results"]],
            ["epoch-01", "epoch-10"])

    def test_infer_unknown_model_and_bad_threshold(self):
        self.add_model()
        self.assertEqual(self.infer(model_id="epoch-99").status_code, 404)
        self.assertEqual(self.infer(threshold="abc").status_code, 400)
        self.assertEqual(self.infer(threshold="2").status_code, 400)

    def test_plateau_peaks_deduped(self):
        self.add_model()
        # 山頂が格子境目で同点になるケース（中心ちょうど）
        self.stub.heatmaps = make_heatmaps([(0, 320.0, 300.0, 0.95)])
        resp = self.infer()
        peaks = resp.get_json()["results"][0]["peaks"]
        self.assertEqual(len(peaks), 1)
        self.assertEqual(peaks[0]["class"], "PERFECT")

    def test_padding_peak_dropped(self):
        self.add_model()
        self.stub.heatmaps = make_heatmaps([(0, 320.0, 10.0, 0.95)])
        resp = self.infer()  # 1280x720 は上下に余白が入る
        self.assertEqual(resp.get_json()["results"][0]["peaks"], [])

    def test_upload_validation(self):
        self.add_model()
        # 壊れた画像
        self.assertEqual(self.infer(data=b"not an image").status_code, 400)
        # 非対応形式（GIF）
        gif = image_bytes(fmt="GIF")
        resp = self.infer(data=gif)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("JPEG", resp.get_json()["error"])
        # 画像なし
        resp = self.client.post("/api/infer", data={},
                                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)

    def test_upload_size_and_pixel_limits(self):
        self.add_model()
        small = self.make_app(max_upload_bytes=100).test_client()
        self.assertEqual(self.infer(client=small).status_code, 413)
        pixels = self.make_app(max_pixels=10_000).test_client()
        resp = self.infer(client=pixels)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("大きすぎます", resp.get_json()["error"])

    def test_rate_limit(self):
        self.add_model()
        client = self.make_app(infer_rate_limit=2).test_client()
        self.assertEqual(self.infer(client=client).status_code, 200)
        self.assertEqual(self.infer(client=client).status_code, 200)
        self.assertEqual(self.infer(client=client).status_code, 429)

    def test_client_ip_header_trust(self):
        self.add_model()
        # 信頼しない設定ではヘッダーを変えても回避できない
        client = self.make_app(infer_rate_limit=1).test_client()
        headers = {"X-Playground-Client-IP": "203.0.113.1"}
        payload = {"image": (io.BytesIO(image_bytes()), "r.png")}
        resp = client.post("/api/infer", data=payload,
                           content_type="multipart/form-data",
                           headers=headers)
        self.assertEqual(resp.status_code, 200)
        payload = {"image": (io.BytesIO(image_bytes()), "r.png")}
        resp = client.post("/api/infer", data=payload,
                           content_type="multipart/form-data",
                           headers={"X-Playground-Client-IP": "203.0.113.2"})
        self.assertEqual(resp.status_code, 429)
        # 信頼する設定では IP ごとに数える
        client = self.make_app(
            infer_rate_limit=1, trust_client_ip_header=True).test_client()
        for ip in ("203.0.113.1", "203.0.113.2"):
            payload = {"image": (io.BytesIO(image_bytes()), "r.png")}
            resp = client.post("/api/infer", data=payload,
                               content_type="multipart/form-data",
                               headers={"X-Playground-Client-IP": ip})
            self.assertEqual(resp.status_code, 200)

    def test_concurrency_limit(self):
        self.add_model()
        block = threading.Event()
        self.stub.block_event = block
        app = self.make_app(max_concurrent_infer=1,
                            infer_queue_timeout_seconds=0)
        results = {}

        def call(name):
            client = app.test_client()
            results[name] = self.infer(client=client).status_code

        first = threading.Thread(target=call, args=("first",))
        first.start()
        # 1件目が推論に入るまで待つ
        deadline = time.time() + 5
        while self.stub.calls == 0 and time.time() < deadline:
            time.sleep(0.01)
        second = threading.Thread(target=call, args=("second",))
        second.start()
        second.join(timeout=5)
        self.assertEqual(results.get("second"), 503)
        block.set()
        first.join(timeout=5)
        self.assertEqual(results.get("first"), 200)

    def submit(self, client=None, **form):
        payload = {"image": (io.BytesIO(image_bytes()), "r.png")}
        payload.update(form)
        return (client or self.client).post(
            "/api/submit", data=payload, content_type="multipart/form-data")

    def test_submit_requires_consent(self):
        resp = self.submit()
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(self.submit_dir.exists()
                         and any(self.submit_dir.rglob("*")))

    def test_submit_saves_image_and_meta(self):
        resp = self.submit(consent="1", model_id="epoch-01",
                           source="camera", comment="反射が強い",
                           peaks=json.dumps([{"model_id": "epoch-01"}]))
        self.assertEqual(resp.status_code, 200)
        submission_id = resp.get_json()["id"]
        files = list(self.submit_dir.rglob(submission_id + "*"))
        self.assertEqual(len(files), 2)  # 画像 + メタJSON
        meta = json.loads(
            next(p for p in files if p.suffix == ".json").read_text(
                encoding="utf-8"))
        self.assertEqual(meta["model_id"], "epoch-01")
        self.assertEqual(meta["source"], "camera")
        self.assertEqual(meta["comment"], "反射が強い")

    def test_submit_quota_and_rate_limit(self):
        client = self.make_app(submit_max_total_bytes=10).test_client()
        self.assertEqual(
            self.submit(client=client, consent="1").status_code, 507)
        client = self.make_app(submit_rate_limit=1).test_client()
        self.assertEqual(
            self.submit(client=client, consent="1").status_code, 200)
        self.assertEqual(
            self.submit(client=client, consent="1").status_code, 429)


if __name__ == "__main__":
    unittest.main()
