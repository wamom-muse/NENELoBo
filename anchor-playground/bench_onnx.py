#!/usr/bin/env python3
"""アンカー検出 ONNX モデルの CPU 推論ベンチマーク。

python-result-calc へ ONNX 推論を組み込む判断材料として、
スレッド数（intra-op）× 同時実行数ごとにレイテンシとスループットを測る。
前処理（レターボックス）・ピーク抽出・逆変換は inference.py の実装を
そのまま再利用し、本体と計測で座標規約がずれないようにする。

使い方の例:
  python bench_onnx.py --model /app/models/perfect_miss_center_heatmap_mobilenetv3_640.onnx
  python bench_onnx.py --model epoch-30.onnx --threads 1,2,4,0 \
      --concurrency 1,2 --iterations 50 --output-json bench.json
  python bench_onnx.py --model epoch-30.onnx --image result1.png --image result2.jpg

--threads の 0 は ONNX Runtime 既定（コア数に応じた自動設定）。
--image を省略すると決定的な合成入力で測る（推論時間は入力内容に
ほぼ依存しないため、実画像が無くてもレイテンシ計測は成立する）。
end-to-end はレターボックス＋テンソル化＋推論＋ピーク抽出＋逆変換の
合計で、画像ファイルのデコードは含まない。
"""
import argparse
import concurrent.futures
import gc
import hashlib
import json
import os
import platform
import resource
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))

from inference import (  # noqa: E402
    INPUT_SIZE, create_session, extract_heatmap_peaks,
    from_letterbox_point, letterbox_image,
)

SCHEMA_VERSION = 1
_SYNTHETIC_SEED = 20270102


class BenchError(Exception):
    """利用者にそのまま見せるエラー。"""


# ---------------------------------------------------------------------------
# 環境・メモリ
# ---------------------------------------------------------------------------

def cpu_model_name():
    try:
        for line in Path("/proc/cpuinfo").read_text(
                encoding="utf-8", errors="ignore").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine() or "unknown"


def physical_core_count():
    """Linux の /proc/cpuinfo から物理コア数を数える。取れなければ None。"""
    try:
        text = Path("/proc/cpuinfo").read_text(
            encoding="utf-8", errors="ignore")
    except OSError:
        return None
    cores = set()
    physical_id = core_id = None
    for line in text.splitlines() + [""]:
        if not line.strip():
            if physical_id is not None and core_id is not None:
                cores.add((physical_id, core_id))
            physical_id = core_id = None
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key == "physical id":
            physical_id = value.strip()
        elif key == "core id":
            core_id = value.strip()
    return len(cores) or None


def rss_bytes():
    """現在の RSS（Linux は /proc/self/status の VmRSS）。"""
    try:
        for line in Path("/proc/self/status").read_text(
                encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux は KB、macOS はバイト
    return int(peak if sys.platform == "darwin" else peak * 1024)


def environment_info():
    try:
        import onnxruntime as ort
        ort_version = ort.__version__
        providers = ort.get_available_providers()
    except ImportError:
        ort_version = None
        providers = []
    return {
        "cpu_model": cpu_model_name(),
        "logical_cores": os.cpu_count(),
        "physical_cores": physical_core_count(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "onnxruntime_version": ort_version,
        "numpy_version": np.__version__,
        "pillow_version": Image.__version__ if hasattr(Image, "__version__")
        else None,
        "available_providers": providers,
        "used_providers": ["CPUExecutionProvider"],
    }


# ---------------------------------------------------------------------------
# 入力の用意
# ---------------------------------------------------------------------------

def synthetic_image():
    """決定的な合成スクリーンショット風画像（2532x1170）。"""
    rng = np.random.default_rng(_SYNTHETIC_SEED)
    h, w = 1170, 2532
    yy, xx = np.mgrid[0:h, 0:w]
    arr = np.stack([
        (xx * 255 // w),
        (yy * 255 // h),
        ((xx + yy) * 255 // (w + h)),
    ], axis=-1).astype(np.int16)
    arr += rng.integers(-12, 13, size=arr.shape, dtype=np.int16)
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")


def load_images(paths):
    images = []
    for path in paths:
        try:
            with Image.open(path) as img:
                images.append(img.convert("RGB").copy())
        except (OSError, ValueError) as exc:
            raise BenchError(f"画像を読み込めません: {path} ({exc})")
    return images


def to_tensor(pil_image):
    lb_img, _params = letterbox_image(pil_image)
    arr = np.asarray(lb_img, dtype=np.float32) / 255.0
    return np.ascontiguousarray(arr.transpose(2, 0, 1)[None, ...])


# ---------------------------------------------------------------------------
# 計測
# ---------------------------------------------------------------------------

def latency_stats(values_ms):
    arr = np.asarray(values_ms, dtype=np.float64)
    return {
        "count": int(arr.size),
        "min_ms": round(float(arr.min()), 3),
        "max_ms": round(float(arr.max()), 3),
        "mean_ms": round(float(arr.mean()), 3),
        "p50_ms": round(float(np.percentile(arr, 50)), 3),
        "p95_ms": round(float(np.percentile(arr, 95)), 3),
    }


def _run_batch(fn, iterations, concurrency):
    """fn(i) を iterations 回、concurrency 並列で実行し (各回ms, 壁時計秒)。"""
    durations = [0.0] * iterations

    def task(i):
        started = time.perf_counter()
        fn(i)
        durations[i] = (time.perf_counter() - started) * 1000.0

    wall_started = time.perf_counter()
    if concurrency <= 1:
        for i in range(iterations):
            task(i)
    else:
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=concurrency) as pool:
            list(pool.map(task, range(iterations)))
    wall = time.perf_counter() - wall_started
    return durations, wall


def bench_one_config(model_path, threads, concurrency_list, iterations,
                     warmup, images, tensors):
    """1つのスレッド設定についてセッション生成〜各同時実行数を測る。"""
    rss_before = rss_bytes()
    started = time.perf_counter()
    try:
        session = create_session(model_path, intra_op_threads=threads)
    except Exception as exc:  # onnxruntime の例外型は版で揺れるため広く拾う
        raise BenchError(
            f"モデルを読み込めません: {model_path} ({exc})")
    session_create_ms = (time.perf_counter() - started) * 1000.0
    rss_after_session = rss_bytes()

    def infer_only(i):
        return session.run(None, {"images": tensors[i % len(tensors)]})

    # 出力形状の検証を兼ねた初回実行（ウォームアップ前）
    try:
        outputs = infer_only(0)
    except Exception as exc:
        raise BenchError(f"推論に失敗しました: {exc}")
    shape = tuple(np.asarray(outputs[0]).shape)
    expected = (1, 2, INPUT_SIZE // 4, INPUT_SIZE // 4)
    if shape != expected:
        raise BenchError(
            f"モデルの出力形状が想定と違います: {shape} (期待値 {expected})")

    for i in range(warmup):
        infer_only(i)

    def end_to_end(i):
        image = images[i % len(images)]
        orig_w, orig_h = image.size
        tensor = to_tensor(image)
        outputs = session.run(None, {"images": tensor})
        heatmaps = np.asarray(outputs[0], dtype=np.float32)[0]
        peaks = []
        for peak in extract_heatmap_peaks(heatmaps):
            mapped = from_letterbox_point(peak, orig_w, orig_h)
            if mapped is not None:
                peaks.append(mapped)
        return peaks

    runs = []
    for concurrency in concurrency_list:
        durations, wall = _run_batch(infer_only, iterations, concurrency)
        e2e_durations, e2e_wall = _run_batch(
            end_to_end, iterations, concurrency)
        runs.append({
            "concurrency": concurrency,
            "inference": latency_stats(durations),
            "throughput_per_sec": round(iterations / wall, 3),
            "wall_seconds": round(wall, 3),
            "end_to_end": latency_stats(e2e_durations),
            "end_to_end_throughput_per_sec": round(
                iterations / e2e_wall, 3),
            "end_to_end_wall_seconds": round(e2e_wall, 3),
        })

    result = {
        "threads": threads,
        "threads_label": "default" if threads == 0 else str(threads),
        "session_create_ms": round(session_create_ms, 3),
        "rss_before_bytes": rss_before,
        "rss_after_session_bytes": rss_after_session,
        "rss_session_delta_bytes": rss_after_session - rss_before,
        "runs": runs,
    }
    del session
    gc.collect()
    result["rss_end_bytes"] = rss_bytes()
    return result


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_bench(args):
    model_path = Path(args.model)
    if not model_path.is_file():
        raise BenchError(f"モデルファイルがありません: {model_path}")
    # セッション生成時間に onnxruntime の import 時間を混ぜないよう先に読む
    try:
        import onnxruntime  # noqa: F401
    except ImportError as exc:
        raise BenchError(f"onnxruntime が入っていません: {exc}")

    if args.image:
        images = load_images(args.image)
        input_kind = "image"
    else:
        images = [synthetic_image()]
        input_kind = "synthetic"
    tensors = [to_tensor(img) for img in images]

    results = []
    for threads in args.threads:
        results.append(bench_one_config(
            model_path, threads, args.concurrency, args.iterations,
            args.warmup, images, tensors))

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": {
            "path": str(model_path),
            "name": model_path.name,
            "size_bytes": model_path.stat().st_size,
            "sha256": sha256_of(model_path),
        },
        "environment": environment_info(),
        "config": {
            "threads": args.threads,
            "concurrency": args.concurrency,
            "iterations": args.iterations,
            "warmup": args.warmup,
            "input": input_kind,
            "images": [str(p) for p in args.image],
            "image_sizes": [list(img.size) for img in images],
        },
        "results": results,
    }


# ---------------------------------------------------------------------------
# 表示
# ---------------------------------------------------------------------------

def format_table(report):
    env = report["environment"]
    model = report["model"]
    cfg = report["config"]
    lines = [
        f"model: {model['name']} ({model['size_bytes'] / 1e6:.1f} MB, "
        f"sha256={model['sha256'][:16]}...)",
        f"cpu: {env['cpu_model']} "
        f"(logical={env['logical_cores']}, physical={env['physical_cores']})",
        f"onnxruntime={env['onnxruntime_version']} "
        f"numpy={env['numpy_version']} python={env['python_version']}",
        f"input={cfg['input']} iterations={cfg['iterations']} "
        f"warmup={cfg['warmup']}",
        "",
        f"{'threads':>8} {'conc':>5} {'session':>9} {'infer p50':>10} "
        f"{'infer p95':>10} {'infer/s':>8} {'e2e p50':>9} {'e2e p95':>9}",
        f"{'':>8} {'':>5} {'ms':>9} {'ms':>10} {'ms':>10} {'':>8} "
        f"{'ms':>9} {'ms':>9}",
    ]
    for result in report["results"]:
        for run in result["runs"]:
            inf = run["inference"]
            e2e = run["end_to_end"]
            lines.append(
                f"{result['threads_label']:>8} {run['concurrency']:>5} "
                f"{result['session_create_ms']:>9.1f} "
                f"{inf['p50_ms']:>10.1f} {inf['p95_ms']:>10.1f} "
                f"{run['throughput_per_sec']:>8.2f} "
                f"{e2e['p50_ms']:>9.1f} {e2e['p95_ms']:>9.1f}")
    lines.append("")
    for result in report["results"]:
        delta_mb = result["rss_session_delta_bytes"] / 1e6
        lines.append(
            f"threads={result['threads_label']}: "
            f"session {result['session_create_ms']:.1f} ms, "
            f"RSS delta at session create {delta_mb:+.1f} MB "
            f"(同一プロセスで設定を切り替えるため、2つ目以降の増分は"
            f"アロケータ再利用で小さく出る)")
        by_conc = {r["concurrency"]: r for r in result["runs"]}
        if 1 in by_conc:
            base = by_conc[1]["inference"]["p50_ms"]
            for conc, run in sorted(by_conc.items()):
                if conc > 1 and base > 0:
                    ratio = run["inference"]["p50_ms"] / base
                    lines.append(
                        f"  concurrency {conc}: p50 は単独実行の "
                        f"{ratio:.2f} 倍、スループット "
                        f"{run['throughput_per_sec']:.2f}/s "
                        f"(単独 {by_conc[1]['throughput_per_sec']:.2f}/s)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_int_list(text, name, minimum):
    try:
        values = [int(v.strip()) for v in text.split(",") if v.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{name} はカンマ区切りの整数で指定してください: {text}")
    if not values or any(v < minimum for v in values):
        raise argparse.ArgumentTypeError(
            f"{name} は {minimum} 以上の整数を1つ以上指定してください: {text}")
    # 順序を保って重複を除く
    return list(dict.fromkeys(values))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="アンカー検出 ONNX モデルの CPU 推論ベンチマーク")
    parser.add_argument("--model", required=True, help="ONNX モデルのパス")
    parser.add_argument(
        "--threads", default="1,2,4,0",
        type=lambda t: _parse_int_list(t, "--threads", 0),
        help="intra-op スレッド数（カンマ区切り、0=既定。既定値 1,2,4,0）")
    parser.add_argument(
        "--concurrency", default="1,2",
        type=lambda t: _parse_int_list(t, "--concurrency", 1),
        help="同時実行数（カンマ区切り。既定値 1,2）")
    parser.add_argument("--iterations", type=int, default=50,
                        help="設定ごとの計測回数（既定 50）")
    parser.add_argument("--warmup", type=int, default=5,
                        help="ウォームアップ回数（既定 5）")
    parser.add_argument("--image", action="append", default=[],
                        help="実画像パス（複数可。省略時は合成入力）")
    parser.add_argument("--output-json", default=None,
                        help="機械可読 JSON の出力先パス")
    args = parser.parse_args(argv)
    if args.iterations < 1:
        parser.error("--iterations は 1 以上にしてください")
    if args.warmup < 0:
        parser.error("--warmup は 0 以上にしてください")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        report = run_bench(args)
    except BenchError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2
    print(format_table(report))
    if args.output_json:
        out = Path(args.output_json)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print(f"エラー: JSON を書き込めません: {out} ({exc})",
                  file=sys.stderr)
            return 2
        print(f"\nJSON: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
