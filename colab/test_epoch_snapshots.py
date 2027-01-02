"""train_perfect_miss.ipynb のエポックスナップショット保存まわりのテスト。

torch / Colab / Drive なしで回せるよう、ノートブックのセルから対象関数だけを
AST で抽出し、torch をスタブに差し替えて実経路（保存・失敗時継続・一括書き出し
走査・manifest 生成）を確認する。

実行: cd colab && python3 -m unittest test_epoch_snapshots -v
"""

import ast
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

NOTEBOOK_PATH = Path(__file__).with_name("train_perfect_miss.ipynb")


def load_cells() -> dict:
    nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    return {c.get("id"): "".join(c["source"]) for c in nb["cells"]}


def extract_functions(cell_source: str, names: list, namespace: dict) -> dict:
    """セル内の指定関数定義だけを namespace で実行して取り出す。"""
    tree = ast.parse(cell_source)
    defs = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    assert {d.name for d in defs} == set(names), [d.name for d in defs]
    module = ast.Module(body=defs, type_ignores=[])
    exec(compile(module, "<notebook-cell>", "exec"), namespace)
    return {name: namespace[name] for name in names}


class FakeOnnx:
    @staticmethod
    def export(wrapper, dummy_input, path, **kwargs):
        assert kwargs["opset_version"] == 17
        assert kwargs["input_names"] == ["images"]
        assert kwargs["output_names"] == ["heatmaps"]
        epoch = wrapper.model.state_dict["epoch"]
        Path(path).write_bytes(f"fake-onnx-epoch-{epoch}".encode())


class FakeTorch:
    """torch.save/load/rand/onnx.export/no_grad の最小スタブ（JSON で代用）。"""

    float32 = "float32"
    onnx = FakeOnnx()

    def __init__(self, fail_save: bool = False):
        self.fail_save = fail_save

    def save(self, payload, path):
        if self.fail_save:
            raise OSError("drive unavailable (stub)")
        Path(path).write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def load(path, map_location=None):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    @staticmethod
    def rand(*shape, dtype=None):
        return ("dummy", shape)

    @staticmethod
    def no_grad():
        class _NoGrad:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __call__(self, fn):
                return fn

        return _NoGrad()


class FakeOptimizer:
    def __init__(self, params, lr, weight_decay):
        self.param_groups = [{"lr": lr}]

    def zero_grad(self):
        pass

    def step(self):
        pass


class FakeScheduler:
    """step のたびに学習率を半減させる（cosine の代用）。"""

    def __init__(self, optimizer, T_max):
        self.optimizer = optimizer

    def step(self):
        self.optimizer.param_groups[0]["lr"] *= 0.5


class FakeModel:
    def __init__(self, num_channels, fpn_channels, pretrained_backbone):
        assert pretrained_backbone is False
        self.state_dict = None

    def load_state_dict(self, state_dict):
        self.state_dict = state_dict

    def eval(self):
        return self


class FakeWrapper:
    def __init__(self, model):
        self.model = model

    def eval(self):
        return self


def train_helpers(torch_stub) -> dict:
    cells = load_cells()
    namespace = {"torch": torch_stub, "json": json, "Path": Path}
    return extract_functions(
        cells["cell-10-train"],
        ["should_save_epoch_snapshot", "save_epoch_snapshot", "write_history_json"],
        namespace,
    )


def bulk_exporter(torch_stub):
    cells = load_cells()
    namespace = {
        "torch": torch_stub,
        "json": json,
        "hashlib": hashlib,
        "datetime": datetime,
        "JST": timezone(timedelta(hours=9)),
        "Path": Path,
        "PerfectMissCenterHeatmapNet": FakeModel,
        "CenterHeatmapOnnxWrapper": FakeWrapper,
        "NUM_CHANNELS": 2,
        "FPN_CHANNELS": 96,
        "INPUT_SIZE": 640,
    }
    funcs = extract_functions(
        cells["cell-13-epoch-onnx"], ["export_epoch_snapshots_to_onnx"], namespace
    )
    return funcs["export_epoch_snapshots_to_onnx"]


def write_snapshot(epochs_dir: Path, epoch: int, **extra) -> Path:
    epochs_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "model_state_dict": {"epoch": epoch},
        "epoch": epoch,
        "val_metrics": {"f1": 0.9},
        "train_loss": 0.1,
        "learning_rate": 0.001,
        "is_best_so_far": epoch == 3,
    }
    payload.update(extra)
    path = epochs_dir / f"epoch-{epoch:02d}.pt"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class NotebookStructureTest(unittest.TestCase):
    def test_all_code_cells_compile(self):
        nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
        code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
        self.assertGreater(len(code_cells), 0)
        for cell in code_cells:
            compile("".join(cell["source"]), cell.get("id") or "cell", "exec")

    def test_config_defaults(self):
        cells = load_cells()
        namespace = {}
        with redirect_stdout(io.StringIO()):
            exec(compile(cells["cell-01-config"], "cell-01-config", "exec"), namespace)
        self.assertTrue(namespace["SAVE_EPOCH_SNAPSHOTS"])
        self.assertEqual(
            namespace["EPOCH_SNAPSHOT_EPOCHS"],
            (1, 2, 3, 4, 5, 7, 10, 15, 20, 25, 30),
        )
        self.assertTrue(namespace["EPOCH_ONNX_OVERWRITE"])


class SnapshotDecisionTest(unittest.TestCase):
    def setUp(self):
        self.should = train_helpers(FakeTorch())["should_save_epoch_snapshot"]

    def test_target_epochs_and_final_epoch(self):
        targets = (1, 2, 3, 4, 5, 7, 10, 15, 20, 25, 30)
        for epoch in targets:
            self.assertTrue(self.should(epoch, 30, targets, True), epoch)
        for epoch in (6, 8, 9, 11, 29):
            self.assertFalse(self.should(epoch, 30, targets, True), epoch)
        # 最終エポックは集合外でも必ず保存（短縮学習・合成実行でも効く）
        self.assertTrue(self.should(12, 12, targets, True))
        self.assertTrue(self.should(2, 2, targets, True))

    def test_disabled(self):
        self.assertFalse(self.should(1, 30, (1,), False))
        self.assertFalse(self.should(30, 30, (30,), False))


class SnapshotSaveTest(unittest.TestCase):
    def test_save_success_no_tmp_left(self):
        helpers = train_helpers(FakeTorch())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "epochs" / "epoch-03.pt"
            with redirect_stdout(io.StringIO()):
                ok = helpers["save_epoch_snapshot"]({"epoch": 3}, path)
            self.assertTrue(ok)
            self.assertEqual(json.loads(path.read_text()), {"epoch": 3})
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_save_failure_warns_and_continues(self):
        helpers = train_helpers(FakeTorch(fail_save=True))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "epochs" / "epoch-03.pt"
            out = io.StringIO()
            with redirect_stdout(out):
                ok = helpers["save_epoch_snapshot"]({"epoch": 3}, path)
            self.assertFalse(ok)
            self.assertIn("[警告]", out.getvalue())
            self.assertFalse(path.exists())
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_history_json_write_and_overwrite(self):
        helpers = train_helpers(FakeTorch())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.json"
            history = [{"epoch": 1, "learning_rate": 0.001}]
            self.assertTrue(helpers["write_history_json"](history, path))
            history.append({"epoch": 2, "learning_rate": 0.0009})
            self.assertTrue(helpers["write_history_json"](history, path))
            self.assertEqual(json.loads(path.read_text()), history)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())


class BulkOnnxExportTest(unittest.TestCase):
    def test_no_snapshots_returns_empty(self):
        export = bulk_exporter(FakeTorch())
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with redirect_stdout(out):
                entries = export(Path(tmp) / "epochs")
            self.assertEqual(entries, [])
            self.assertIn("見つかりません", out.getvalue())

    def test_export_scan_manifest_and_stray_files(self):
        export = bulk_exporter(FakeTorch())
        with tempfile.TemporaryDirectory() as tmp:
            epochs_dir = Path(tmp) / "epochs"
            write_snapshot(epochs_dir, 1)
            write_snapshot(epochs_dir, 3)
            # 走査対象外のファイルは無視される
            (epochs_dir / "best_center_heatmap_model.pt").write_text("{}")
            (epochs_dir / "epoch-xx.pt").write_text("{}")
            with redirect_stdout(io.StringIO()):
                entries = export(epochs_dir)
            self.assertEqual([e["epoch"] for e in entries], [1, 3])
            for entry in entries:
                onnx_path = epochs_dir / "onnx" / entry["file"]
                self.assertTrue(onnx_path.is_file())
                self.assertEqual(
                    entry["sha256"],
                    hashlib.sha256(onnx_path.read_bytes()).hexdigest(),
                )
                self.assertEqual(entry["val_metrics"], {"f1": 0.9})
            manifest = json.loads(
                (epochs_dir / "onnx" / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["entries"], entries)
            self.assertEqual(manifest["input_size"], [640, 640])

    def test_overwrite_and_skip(self):
        export = bulk_exporter(FakeTorch())
        with tempfile.TemporaryDirectory() as tmp:
            epochs_dir = Path(tmp) / "epochs"
            write_snapshot(epochs_dir, 1)
            onnx_path = epochs_dir / "onnx" / "epoch-01.onnx"
            onnx_path.parent.mkdir(parents=True)
            onnx_path.write_bytes(b"stale")
            with redirect_stdout(io.StringIO()):
                export(epochs_dir, overwrite=False)
            self.assertEqual(onnx_path.read_bytes(), b"stale")
            with redirect_stdout(io.StringIO()):
                entries = export(epochs_dir, overwrite=True)
            self.assertEqual(onnx_path.read_bytes(), b"fake-onnx-epoch-1")
            self.assertEqual(
                entries[0]["sha256"],
                hashlib.sha256(b"fake-onnx-epoch-1").hexdigest(),
            )

    def test_corrupt_snapshot_skipped_others_continue(self):
        export = bulk_exporter(FakeTorch())
        with tempfile.TemporaryDirectory() as tmp:
            epochs_dir = Path(tmp) / "epochs"
            write_snapshot(epochs_dir, 1)
            (epochs_dir / "epoch-02.pt").write_text("not json", encoding="utf-8")
            write_snapshot(epochs_dir, 3)
            out = io.StringIO()
            with redirect_stdout(out):
                entries = export(epochs_dir)
            self.assertEqual([e["epoch"] for e in entries], [1, 3])
            self.assertIn("[警告]", out.getvalue())


class TrainLoopIntegrationTest(unittest.TestCase):
    """学習セル全体をスタブで実行し、スナップショット／履歴／best の配線を確認する。"""

    def test_loop_saves_snapshots_history_and_best(self):
        import math
        from types import SimpleNamespace

        torch_stub = FakeTorch()
        torch_stub.optim = SimpleNamespace(
            AdamW=FakeOptimizer,
            lr_scheduler=SimpleNamespace(CosineAnnealingLR=FakeScheduler),
        )

        class FakeTrainModel:
            def train(self):
                return self

            def eval(self):
                return self

            def parameters(self):
                return []

            def state_dict(self):
                return {"w": 1}

        class FakeTrainDataset:
            def __init__(self):
                self.epochs = []

            def set_epoch(self, epoch):
                self.epochs.append(epoch)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "outputs"
            namespace = {
                "torch": torch_stub,
                "json": json,
                "math": math,
                "Path": Path,
                "model": FakeTrainModel(),
                "criterion": None,
                "train_loader": [],
                "val_loader": [],
                "train_dataset": FakeTrainDataset(),
                "val_dataset": [],  # len 0 で val は既定指標（f1=0、同点で best 更新）
                "DEVICE": "cpu",
                "EPOCHS": 4,
                "IS_SYNTHETIC_RUN": False,
                "LEARNING_RATE": 0.001,
                "WEIGHT_DECAY": 0.0001,
                "SAVE_EPOCH_SNAPSHOTS": True,
                "EPOCH_SNAPSHOT_EPOCHS": (1, 3),  # 最終 epoch 4 は集合外でも保存されるはず
                "SEED": 42,
                "loaded": {"dataset_version": "stub-v1", "manifest_sha256": "abc"},
                "ACTIVE_OUTPUT_DIR": out_dir,
                "TRAIN_PROGRESS_LOG_EVERY": 0,
                "PEAK_SCORE_THRESH": 0.3,
                "EVAL_TOL_DIAG_RATIO": 0.03,
                "EVAL_PAIR_RATIO_REF": 0.15,
                "PEAK_NMS_KERNEL": 5,
                "PEAK_TOPK_PER_CLASS": 10,
                "SUBPIXEL_REFINE": True,
                "HEATMAP_STRIDE": 4,
                "INPUT_SIZE": 640,
            }
            cells = load_cells()
            with redirect_stdout(io.StringIO()):
                exec(
                    compile(cells["cell-10-train"], "cell-10-train", "exec"), namespace
                )

            saved = sorted(p.name for p in (out_dir / "epochs").glob("epoch-*.pt"))
            self.assertEqual(saved, ["epoch-01.pt", "epoch-03.pt", "epoch-04.pt"])
            snap4 = json.loads((out_dir / "epochs" / "epoch-04.pt").read_text())
            self.assertEqual(snap4["epoch"], 4)
            self.assertEqual(snap4["seed"], 42)
            self.assertEqual(snap4["dataset_version"], "stub-v1")
            self.assertIn("train_loss", snap4)
            self.assertIn("val_metrics", snap4)
            # 学習率はスケジュール更新前の値（epoch 4 時点で 0.001 * 0.5^3）
            self.assertAlmostEqual(snap4["learning_rate"], 0.001 * 0.5**3)
            self.assertTrue(snap4["is_best_so_far"])
            self.assertTrue((out_dir / "best_center_heatmap_model.pt").is_file())
            history = json.loads((out_dir / "history.json").read_text())
            self.assertEqual([h["epoch"] for h in history], [1, 2, 3, 4])
            self.assertAlmostEqual(history[0]["learning_rate"], 0.001)


if __name__ == "__main__":
    unittest.main()
