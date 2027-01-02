"""bench_onnx.py のテスト。実モデルは使わず、小さいダミー ONNX で回す。

ダミー生成には onnx パッケージが要る（本体 requirements には無い）。
無い環境では該当テストをスキップする。実モデルでの数値は
サーバー上の自動実行タスク（muse-work）で測る前提。
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

import bench_onnx
from bench_onnx import BenchError, latency_stats, main, parse_args, run_bench

try:
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    HAS_ONNX = True
except ImportError:
    HAS_ONNX = False

try:
    import onnxruntime  # noqa: F401
    HAS_ORT = True
except ImportError:
    HAS_ORT = False


def make_dummy_onnx(path):
    """入力 [1,3,640,640] -> 出力 [1,2,160,160] の最小モデル。"""
    rng = np.random.default_rng(0)
    weight = rng.normal(0, 0.1, size=(2, 3, 3, 3)).astype(np.float32)
    bias = np.zeros(2, dtype=np.float32)
    graph = helper.make_graph(
        [
            helper.make_node(
                "Conv", ["images", "W", "B"], ["conv"],
                kernel_shape=[3, 3], strides=[4, 4], pads=[1, 1, 1, 1]),
            helper.make_node("Sigmoid", ["conv"], ["heatmaps"]),
        ],
        "dummy-anchor",
        [helper.make_tensor_value_info(
            "images", TensorProto.FLOAT, [1, 3, 640, 640])],
        [helper.make_tensor_value_info(
            "heatmaps", TensorProto.FLOAT, [1, 2, 160, 160])],
        [numpy_helper.from_array(weight, "W"),
         numpy_helper.from_array(bias, "B")],
    )
    model = helper.make_model(
        graph, producer_name="dummy",
        opset_imports=[helper.make_opsetid("", 17)])
    onnx.save(model, str(path))
    return path


class StatsAndArgsTest(unittest.TestCase):
    def test_latency_stats(self):
        stats = latency_stats([10.0, 20.0, 30.0, 40.0, 100.0])
        self.assertEqual(stats["count"], 5)
        self.assertEqual(stats["min_ms"], 10.0)
        self.assertEqual(stats["max_ms"], 100.0)
        self.assertEqual(stats["p50_ms"], 30.0)
        self.assertGreater(stats["p95_ms"], stats["p50_ms"])

    def test_parse_args_defaults(self):
        args = parse_args(["--model", "m.onnx"])
        self.assertEqual(args.threads, [1, 2, 4, 0])
        self.assertEqual(args.concurrency, [1, 2])
        self.assertEqual(args.iterations, 50)
        self.assertEqual(args.warmup, 5)

    def test_parse_args_dedupes_and_rejects_bad(self):
        args = parse_args(["--model", "m.onnx", "--threads", "2,2,0"])
        self.assertEqual(args.threads, [2, 0])
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parse_args(["--model", "m.onnx", "--threads", "a,b"])
            with self.assertRaises(SystemExit):
                parse_args(["--model", "m.onnx", "--concurrency", "0"])
            with self.assertRaises(SystemExit):
                parse_args(["--model", "m.onnx", "--iterations", "0"])

    def test_missing_model_is_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "nope.onnx")
            args = parse_args(["--model", missing])
            with self.assertRaises(BenchError):
                run_bench(args)
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(["--model", missing])
            self.assertEqual(code, 2)
            self.assertIn("モデルファイルがありません", err.getvalue())


@unittest.skipUnless(HAS_ONNX and HAS_ORT, "onnx / onnxruntime が無い")
class DummyModelBenchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.model = make_dummy_onnx(self.root / "dummy.onnx")

    def tearDown(self):
        self.tmp.cleanup()

    def test_cli_and_json_output(self):
        out_json = self.root / "bench.json"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main([
                "--model", str(self.model),
                "--threads", "1,0",
                "--concurrency", "1,2",
                "--iterations", "6",
                "--warmup", "2",
                "--output-json", str(out_json),
            ])
        self.assertEqual(code, 0)
        table = stdout.getvalue()
        self.assertIn("threads", table)
        self.assertIn("default", table)

        report = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["model"]["name"], "dummy.onnx")
        self.assertEqual(len(report["model"]["sha256"]), 64)
        self.assertEqual(report["config"]["input"], "synthetic")
        self.assertEqual(
            [r["threads"] for r in report["results"]], [1, 0])
        for result in report["results"]:
            self.assertGreaterEqual(result["session_create_ms"], 0)
            self.assertEqual(
                [run["concurrency"] for run in result["runs"]], [1, 2])
            for run in result["runs"]:
                self.assertEqual(run["inference"]["count"], 6)
                self.assertEqual(run["end_to_end"]["count"], 6)
                self.assertGreater(run["throughput_per_sec"], 0)
                # 前処理込みは推論単体より遅い（少なくとも同等）
                self.assertGreaterEqual(
                    run["end_to_end"]["p50_ms"],
                    run["inference"]["p50_ms"] * 0.5)
        env = report["environment"]
        self.assertTrue(env["cpu_model"])
        self.assertIsNotNone(env["onnxruntime_version"])
        self.assertEqual(env["used_providers"], ["CPUExecutionProvider"])

    def test_image_input(self):
        from PIL import Image
        image_path = self.root / "result.png"
        Image.new("RGB", (1920, 1080), (40, 60, 90)).save(image_path)
        args = parse_args([
            "--model", str(self.model), "--threads", "2",
            "--concurrency", "1", "--iterations", "3", "--warmup", "1",
            "--image", str(image_path),
        ])
        report = run_bench(args)
        self.assertEqual(report["config"]["input"], "image")
        self.assertEqual(report["config"]["image_sizes"], [[1920, 1080]])

    def test_broken_model_is_clear_error(self):
        broken = self.root / "broken.onnx"
        broken.write_bytes(b"not an onnx model")
        err = io.StringIO()
        with redirect_stderr(err):
            code = main([
                "--model", str(broken), "--iterations", "1",
                "--warmup", "0",
            ])
        self.assertEqual(code, 2)
        self.assertIn("モデルを読み込めません", err.getvalue())

    def test_create_session_threads_zero_is_default(self):
        from inference import create_session
        session = create_session(self.model, intra_op_threads=0)
        outputs = session.run(
            None, {"images": np.zeros((1, 3, 640, 640), dtype=np.float32)})
        self.assertEqual(outputs[0].shape, (1, 2, 160, 160))


if __name__ == "__main__":
    unittest.main()
