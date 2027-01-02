#!/usr/bin/env python3
"""教師データの棚卸し・split manifest書き出し・座標下書き自動生成・Colab書き出し CLI。

サブコマンド:
  inventory      教師データの集計（テキスト/JSON、muse-drop配置可）
  manifest       has_boxes / has_draft_boxes と holdout 注記付き split manifest 書き出し
  drafts         result-calc へ trace=1 で再送し、完全一致画像の座標下書きを生成
  import-traces  夜間検証trace JSONL から座標下書きと譜面種別を自動入力
  export         座標入力済み(.boxes.json)画像を Colab 学習データセットとして書き出し

プライバシー:
  inventory / drafts / import-traces / export の出力には、
  個人情報・曲名・プレイヤー名・ユーザーID・メッセージID・原ファイル名を
  一切含めない。
"""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import boxes as label_boxes  # noqa: E402
import evaluation  # noqa: E402
import label_format  # noqa: E402
import trace_cache  # noqa: E402
import tuning_dataset  # noqa: E402

DEFAULT_DATA_DIR = "/app/data/labeling"
DEFAULT_RESULT_CALC_URL = "http://python-result-calc:53744/ocr"
IMAGE_SHA256_INDEX_FILENAME = ".image-sha256-index.json"
_IMAGE_SHA256_INDEX_VERSION = 1
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CUSTOM_CONFIRM_REASONS = frozenset({"difficulty_logo", "bottom_indicator"})
_HEADER_READ_BYTES = 65536
# drop-cat の上限（nightly_publish.py と同一）
DROP_MAX_BYTES = 2_000_000
DROP_MAX_FILENAME_LEN = 180
_DROP_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
JST = timezone(timedelta(hours=9))
EXPORT_FORMAT_VERSION = 1
_DATASET_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SPLIT_ROLES = {
    "dev": "train",
    "validation": "val",
    "test": "holdout",
}
_EXPORT_ORDERS = {
    "split": ("dev", "validation", "test", "unknown"),
    "screen_type": ("single", "multi", "versus", "unknown"),
    "chart_type": ("official", "custom", "unknown"),
    "boxes_source": ("manual", "auto-confirmed", "unknown"),
}

to_center_crop_1800x1080_box = label_boxes.to_center_crop_1800x1080_box
from_center_crop_1800x1080_box = label_boxes.from_center_crop_1800x1080_box

SPLIT_NOTES = {
    "dev": "train相当（学習・モデル検討に使用）",
    "validation": "val相当（閾値調整・モデル比較に使用）",
    "test": "holdout（最終評価専用。学習・閾値調整には使わない）",
    "policy": (
        "dev=train相当、validation=val相当、"
        "test=holdoutで学習・閾値調整に使わない"
    ),
}

_INVENTORY_ORDERS = {
    "split": ("dev", "validation", "test", "unknown"),
    "label_source": (
        "manual", "community", "ocr-confirmed", "unknown", "unlabeled"),
    "screen_type": ("single", "multi", "versus", "unknown"),
    "aspect_bucket": (
        "portrait", "squareish", "landscape", "wide_16_9",
        "ultrawide", "unknown"),
    "label_quality": ("A", "B", "C", "X", "unlabeled"),
    "label_status": ("labeled", "unlabeled", "invalid"),
}


class DropWriteError(RuntimeError):
    """muse-drop への配置に失敗した場合（切り捨てず未配置）。"""


class TraceUnavailableError(RuntimeError):
    """result-calc から trace が返らなかった場合。"""


def _default_data_dir():
    return os.environ.get("LABELING_DATA_DIR", DEFAULT_DATA_DIR)


def _default_result_calc_url():
    return os.environ.get("RESULT_CALC_URL", DEFAULT_RESULT_CALC_URL)


def _now_jst():
    return datetime.now(JST)


def _atomic_write_bytes(target_path, content, mode=None):
    """出力先ディレクトリ内で一時ファイルを作り原子的に置換する（/tmp不使用）。"""
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target_path.parent,
                prefix=f".{target_path.name}.",
                suffix=".tmp",
                delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        if mode is not None:
            tmp_path.chmod(mode)
        os.replace(tmp_path, target_path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def _validate_drop_filename(filename):
    if (not isinstance(filename, str)
            or not filename
            or len(filename) > DROP_MAX_FILENAME_LEN
            or ".." in filename
            or "/" in filename
            or "\\" in filename
            or not _DROP_FILENAME_RE.match(filename)):
        raise DropWriteError(
            f"muse-drop ファイル名制約に違反しています: {filename!r}"
            "（英数字と . _ - のみ、180文字以内）")
    return filename


def drop_filename(prefix, timestamp=None):
    """muse-drop 用ファイル名（<prefix>-<YYYYMMDD-HHMMSS>.txt）を作る。"""
    ts = timestamp or _now_jst()
    stamp = ts.strftime("%Y%m%d-%H%M%S")
    name = f"{prefix}-{stamp}.txt"
    return _validate_drop_filename(name)


def write_drop_text(drop_dir, filename, text):
    """集計テキストを muse-drop 形式でアトミック配置する。

    2MB上限を超過した場合や配置先がディレクトリでない場合は、
    切り捨てず DropWriteError を送出する。
    """
    filename = _validate_drop_filename(filename)
    drop_path = Path(drop_dir)
    if not drop_path.is_dir():
        raise DropWriteError(
            f"muse-drop配置先がディレクトリではない: {drop_path}"
            "（mount設定を確認してください）")
    body = text if text.endswith("\n") else text + "\n"
    content = body.encode("utf-8")
    if len(content) > DROP_MAX_BYTES:
        raise DropWriteError(
            f"出力がmuse-drop上限を超える: {len(content)} bytes"
            f" > {DROP_MAX_BYTES} bytes（切り捨てず未配置）")
    drop_file = drop_path / filename
    try:
        _atomic_write_bytes(drop_file, content, mode=0o644)
    except OSError as e:
        raise DropWriteError(
            f"muse-dropへ書き込めない: {drop_file}: {e}") from e
    return drop_file


def _read_draft_origin(path):
    """下書き JSON から由来（exact / mismatch / None）を読む。読めなければ None。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return label_boxes.get_draft_origin(data)


def _draft_origin_counts(records):
    counts = {"exact": 0, "mismatch": 0, "unknown": 0}
    for r in records:
        if not r.get("has_draft_boxes"):
            continue
        origin = r.get("draft_boxes_origin")
        if origin in ("exact", "mismatch"):
            counts[origin] += 1
        else:
            counts["unknown"] += 1
    return counts


def _scan_box_flags_for_dir(images_dir, prefix):
    """tuning_dataset._scan_directory と同じ順序で座標サイドカー有無を走査する。"""
    images_dir = Path(images_dir)
    if not images_dir.is_dir():
        return []
    entries = {e.name: e for e in os.scandir(images_dir)}
    flags = []
    for name in sorted(entries):
        entry = entries[name]
        if Path(name).suffix.lower() not in evaluation.IMAGE_EXTS:
            continue
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        boxes_entry = entries.get(name + ".boxes.json")
        draft_entry = entries.get(name + ".boxes-draft.json")
        has_boxes = False
        has_draft = False
        if boxes_entry is not None:
            try:
                has_boxes = boxes_entry.is_file()
            except OSError:
                has_boxes = False
        if draft_entry is not None:
            try:
                has_draft = draft_entry.is_file()
            except OSError:
                has_draft = False
        draft_origin = None
        if has_draft:
            draft_origin = _read_draft_origin(draft_entry.path) or "unknown"
        flags.append({
            "relative_path": tuning_dataset._redacted_relative_path(
                prefix, name),
            "has_boxes": has_boxes,
            "has_draft_boxes": has_draft,
            "draft_boxes_origin": draft_origin,
        })
    return flags


def _load_master_titles(assets_dir):
    musics_path, _diffs_path = label_format.master_paths(assets_dir)
    try:
        with open(musics_path, encoding="utf-8") as f:
            musics = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(musics, list):
        return None
    titles = {
        item["title"] for item in musics
        if isinstance(item, dict) and isinstance(item.get("title"), str)
        and item["title"].strip()
    }
    return titles or None


def load_annotated_records(data_dir, assets_dir=None,
                           dataset_version=tuning_dataset.DATASET_VERSION,
                           near_duplicate_threshold=(
                               tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD
                           )):
    """scan_records + グループ化 + split割当 + 代表選択 + 座標有無を付与する。"""
    data_dir = Path(data_dir)
    total_notes_map = label_format.default_total_notes_map(assets_dir)
    master_titles = _load_master_titles(assets_dir)

    records = tuning_dataset.scan_records(
        data_dir,
        total_notes_map=total_notes_map,
        master_titles=master_titles,
    )
    box_flags = (
        _scan_box_flags_for_dir(data_dir / "images", "images")
        + _scan_box_flags_for_dir(data_dir / "discarded", "discarded")
    )
    if len(box_flags) == len(records) and all(
            f["relative_path"] == r["relative_path"]
            for f, r in zip(box_flags, records)):
        for record, flag in zip(records, box_flags):
            record["has_boxes"] = flag["has_boxes"]
            record["has_draft_boxes"] = flag["has_draft_boxes"]
            record["draft_boxes_origin"] = flag["draft_boxes_origin"]
    else:
        # 走査中にファイル増減があった場合のフォールバック
        by_rel = {}
        for flag in box_flags:
            by_rel.setdefault(flag["relative_path"], []).append(flag)
        for record in records:
            queue = by_rel.get(record["relative_path"])
            flag = queue.pop(0) if queue else None
            record["has_boxes"] = bool(flag and flag["has_boxes"])
            record["has_draft_boxes"] = bool(flag and flag["has_draft_boxes"])
            record["draft_boxes_origin"] = (
                flag["draft_boxes_origin"] if flag else None)

    tuning_dataset.assign_groups(records, near_duplicate_threshold)
    tuning_dataset.assign_splits(records, dataset_version)
    tuning_dataset.select_evaluation_representatives(records)
    return records


def _ordered_counts(counter, order=()):
    keys = list(counter.keys())

    def sort_key(k):
        if k in order:
            return (0, order.index(k), k)
        if k in ("unknown", "unlabeled"):
            return (2, 0, k)
        return (1, 0, k)

    return {k: counter[k] for k in sorted(keys, key=sort_key)}


def build_inventory(records, dataset_version=tuning_dataset.DATASET_VERSION):
    """レコード一覧から集計値のみの棚卸し辞書を構築する（個人情報ゼロ）。"""
    split_counts = Counter(r.get("split") or "unknown" for r in records)
    source_counts = Counter(
        r.get("label_source") or "unlabeled" for r in records)
    screen_counts = Counter(
        r.get("screen_type") or "unknown" for r in records)
    aspect_counts = Counter(
        r.get("aspect_bucket") or "unknown" for r in records)
    quality_counts = Counter(
        r.get("label_quality") or "unlabeled" for r in records)
    status_counts = Counter(
        r.get("label_status") or "unknown" for r in records)

    has_boxes_count = sum(1 for r in records if r.get("has_boxes"))
    has_draft_count = sum(1 for r in records if r.get("has_draft_boxes"))
    boxes_only = sum(
        1 for r in records
        if r.get("has_boxes") and not r.get("has_draft_boxes"))
    draft_only = sum(
        1 for r in records
        if not r.get("has_boxes") and r.get("has_draft_boxes"))
    both_boxes = sum(
        1 for r in records
        if r.get("has_boxes") and r.get("has_draft_boxes"))
    neither_boxes = len(records) - boxes_only - draft_only - both_boxes

    draft_by_origin = _draft_origin_counts(records)
    draft_only_by_origin = _draft_origin_counts(
        [r for r in records if not r.get("has_boxes")])

    by_split_boxes = {}
    for sp in ("dev", "validation", "test"):
        sp_records = [r for r in records if r.get("split") == sp]
        by_split_boxes[sp] = {
            "total": len(sp_records),
            "has_boxes": sum(1 for r in sp_records if r.get("has_boxes")),
            "has_draft_boxes": sum(
                1 for r in sp_records if r.get("has_draft_boxes")),
            "draft_by_origin": _draft_origin_counts(sp_records),
        }

    all_groups = {r.get("group_id") for r in records if r.get("group_id")}
    dup_groups = {
        r.get("group_id") for r in records
        if r.get("group_id") and (r.get("group_size") or 1) > 1
    }
    dup_images = sum(1 for r in records if (r.get("group_size") or 1) > 1)
    representatives = sum(
        1 for r in records if r.get("evaluation_representative"))
    primary_reps = sum(
        1 for r in records if r.get("primary_evaluation"))

    return {
        "dataset_version": dataset_version,
        "total": len(records),
        "unique_sha": len({r["sha256"] for r in records}),
        "groups": len(all_groups),
        "duplicate_groups": len(dup_groups),
        "duplicate_group_images": dup_images,
        "evaluation_representatives": representatives,
        "primary_evaluation_representatives": primary_reps,
        "label_status": _ordered_counts(
            status_counts, _INVENTORY_ORDERS["label_status"]),
        "split": _ordered_counts(split_counts, _INVENTORY_ORDERS["split"]),
        "label_source": _ordered_counts(
            source_counts, _INVENTORY_ORDERS["label_source"]),
        "screen_type": _ordered_counts(
            screen_counts, _INVENTORY_ORDERS["screen_type"]),
        "aspect_bucket": _ordered_counts(
            aspect_counts, _INVENTORY_ORDERS["aspect_bucket"]),
        "label_quality": _ordered_counts(
            quality_counts, _INVENTORY_ORDERS["label_quality"]),
        "boxes": {
            "has_boxes": has_boxes_count,
            "has_draft_boxes": has_draft_count,
            "draft_by_origin": draft_by_origin,
            "draft_only_by_origin": draft_only_by_origin,
            "boxes_only": boxes_only,
            "draft_only": draft_only,
            "both": both_boxes,
            "neither": neither_boxes,
            "by_split": by_split_boxes,
        },
    }


def _pct(part, total):
    if not total:
        return "0.0%"
    return f"{part / total * 100:.1f}%"


def _render_breakdown(title, counts, total):
    lines = [f"[{title}]"]
    if not counts:
        lines.append("  (なし)")
        return lines
    for key, value in counts.items():
        lines.append(f"  {key}: {value} ({_pct(value, total)})")
    return lines


def render_inventory_text(inv):
    total = inv["total"]
    boxes = inv["boxes"]
    lines = [
        "== 教師データ棚卸し (dataset_export inventory) ==",
        f"データセット版: {inv['dataset_version']}",
        f"総数: {total}",
        f"ユニークSHA: {inv['unique_sha']}",
        f"グループ総数: {inv['groups']}",
        f"重複グループ数: {inv['duplicate_groups']} "
        f"(重複グループ内画像: {inv['duplicate_group_images']})",
        f"評価代表件数: {inv['evaluation_representatives']} "
        f"(主評価A/B代表: {inv['primary_evaluation_representatives']})",
        "",
        "[座標入力状況]",
        f"  座標入力済み (.boxes.json): {boxes['has_boxes']} "
        f"({_pct(boxes['has_boxes'], total)})",
        f"  下書きあり (.boxes-draft.json): {boxes['has_draft_boxes']} "
        f"({_pct(boxes['has_draft_boxes'], total)})",
        f"  下書き由来内訳: "
        f"完全一致={boxes['draft_by_origin']['exact']} / "
        f"要確認(不一致)={boxes['draft_by_origin']['mismatch']} / "
        f"由来不明={boxes['draft_by_origin']['unknown']}",
        f"  確定のみ: {boxes['boxes_only']} / "
        f"下書きのみ: {boxes['draft_only']} / "
        f"両方: {boxes['both']} / なし: {boxes['neither']}",
    ]
    for sp, detail in boxes["by_split"].items():
        lines.append(
            f"  split={sp}: total={detail['total']}, "
            f"has_boxes={detail['has_boxes']}, "
            f"has_draft_boxes={detail['has_draft_boxes']}")
    lines.append("")
    lines.extend(_render_breakdown("split別", inv["split"], total))
    lines.append("")
    lines.extend(_render_breakdown(
        "source別 (label_source)", inv["label_source"], total))
    lines.append("")
    lines.extend(_render_breakdown(
        "画面種別別 (screen_type)", inv["screen_type"], total))
    lines.append("")
    lines.extend(_render_breakdown(
        "アスペクト比区分別 (aspect_bucket)", inv["aspect_bucket"], total))
    lines.append("")
    lines.extend(_render_breakdown(
        "ラベル品質別 (label_quality)", inv["label_quality"], total))
    lines.append("")
    lines.extend(_render_breakdown(
        "ラベル状態別 (label_status)", inv["label_status"], total))
    return "\n".join(lines)


def build_export_manifest(records,
                          dataset_version=tuning_dataset.DATASET_VERSION,
                          generated_at=None,
                          near_duplicate_threshold=(
                              tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD
                          )):
    """build_manifest の結果に座標有無と split/holdout 注記を付与する。"""
    manifest = tuning_dataset.build_manifest(
        records,
        dataset_version=dataset_version,
        generated_at=generated_at,
        near_duplicate_threshold=near_duplicate_threshold,
    )
    manifest["split_notes"] = dict(SPLIT_NOTES)
    manifest["boxes_counts"] = {
        "has_boxes": sum(1 for r in records if r.get("has_boxes")),
        "has_draft_boxes": sum(
            1 for r in records if r.get("has_draft_boxes")),
        "draft_by_origin": _draft_origin_counts(records),
    }
    return manifest


def render_manifest_summary(manifest, output_path):
    records = manifest.get("records") or []
    total = len(records)
    split_counts = _ordered_counts(
        Counter(r.get("split") or "unknown" for r in records),
        _INVENTORY_ORDERS["split"])
    screen_counts = _ordered_counts(
        Counter(r.get("screen_type") or "unknown" for r in records),
        _INVENTORY_ORDERS["screen_type"])
    aspect_counts = _ordered_counts(
        Counter(r.get("aspect_bucket") or "unknown" for r in records),
        _INVENTORY_ORDERS["aspect_bucket"])
    quality_counts = _ordered_counts(
        Counter(r.get("label_quality") or "unlabeled" for r in records),
        _INVENTORY_ORDERS["label_quality"])

    lines = [
        "== Split Manifest 書き出しサマリ ==",
        f"出力先: {output_path}",
        f"データセット版: {manifest.get('dataset_version')}",
        f"レコード総数: {total} / グループ数: {manifest.get('group_count')}",
        f"座標入力済み: {manifest['boxes_counts']['has_boxes']} / "
        f"下書きあり: {manifest['boxes_counts']['has_draft_boxes']} "
        f"(完全一致={manifest['boxes_counts']['draft_by_origin']['exact']}, "
        f"要確認={manifest['boxes_counts']['draft_by_origin']['mismatch']}, "
        f"不明={manifest['boxes_counts']['draft_by_origin']['unknown']})",
        f"注記: {manifest['split_notes']['policy']}",
        "",
        "[split別件数・比率]",
    ]
    for sp, count in split_counts.items():
        sp_recs = [r for r in records if (r.get("split") or "unknown") == sp]
        hb = sum(1 for r in sp_recs if r.get("has_boxes"))
        hd = sum(1 for r in sp_recs if r.get("has_draft_boxes"))
        lines.append(
            f"  {sp}: {count} ({_pct(count, total)}) "
            f"[has_boxes={hb}, has_draft_boxes={hd}]")
    lines.append("")
    lines.extend(_render_breakdown("層別内訳: 画面種別", screen_counts, total))
    lines.append("")
    lines.extend(_render_breakdown("層別内訳: アスペクト比", aspect_counts, total))
    lines.append("")
    lines.extend(_render_breakdown("層別内訳: ラベル品質", quality_counts, total))
    return "\n".join(lines)


def _image_dimensions_from_bytes(data):
    """原画像の (width, height) を返す。PIL優先、無ければヘッダを簡易解析。"""
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w > 0 and h > 0:
                return int(w), int(h)
    except Exception:
        pass

    # PNG: 8byte signature + 4byte length + b"IHDR" + 4byte W + 4byte H
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" \
            and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return w, h

    # JPEG: SOF0..SOF3 / SOF5..SOF7 / SOF9..SOF11 / SOF13..SOF15
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 3 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 1 >= n:
                break
            seg_len = struct.unpack(">H", data[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[i + 3:i + 7])
                    if w > 0 and h > 0:
                        return w, h
                break
            i += seg_len

    # WebP (VP8X / VP8 / VP8L)
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            if w > 0 and h > 0:
                return w, h
        elif chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            if w > 0 and h > 0:
                return w, h
        elif chunk == b"VP8L" and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            if w > 0 and h > 0:
                return w, h

    return None, None


def _resolve_image_dimensions(data, trace):
    w, h = _image_dimensions_from_bytes(data)
    if w and h:
        return w, h
    image_meta = trace.get("image") if isinstance(trace, dict) else None
    if isinstance(image_meta, dict):
        tw, th = image_meta.get("width"), image_meta.get("height")
        if (isinstance(tw, int) and not isinstance(tw, bool) and tw > 0
                and isinstance(th, int) and not isinstance(th, bool)
                and th > 0):
            return tw, th
    return None, None


def extract_draft_boxes_from_trace(trace, width, height):
    """trace.regions.perfect_labels / miss_labels を原画像基準矩形リストへ変換する。

    trace.regions の矩形は 5:3 中央切り抜き→1800x1080 正規化空間
    (center_crop_5_3_normalized) で記録されているため、
    boxes.from_center_crop_box で原画像基準へ変換し、
    boxes.normalize_boxes で検証する。
    """
    if not isinstance(trace, dict):
        raise ValueError("trace が辞書ではありません")
    if not width or not height:
        raise ValueError("原画像の幅・高さを取得できません")
    regions = trace.get("regions")
    if not isinstance(regions, dict):
        return []
    raw_crop = []
    for key, cls in (("perfect_labels", "PERFECT"), ("miss_labels", "MISS")):
        items = regions.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            entry["class"] = cls
            entry["source"] = "auto"
            raw_crop.append(entry)
    if not raw_crop:
        return []
    # まず切り抜き基準空間として妥当性を検証
    crop_boxes = label_boxes.normalize_boxes(raw_crop)
    # 原画像基準へ変換し、再度 normalize_boxes で最終検証
    original_boxes = [
        label_boxes.from_center_crop_box(b, width, height)
        for b in crop_boxes
    ]
    validated = label_boxes.normalize_boxes(original_boxes)
    for b in validated:
        b["source"] = "auto"
    return validated


def is_full_match(pair, prediction, total_notes_map=None):
    """evaluation.evaluate_pairs を使い1件の完全一致を判定する。"""
    if not isinstance(prediction, dict):
        return False
    pred = prediction
    if total_notes_map is not None:
        pred = label_format.normalize_prediction(pred, total_notes_map)
    label = pair["label"]
    truth_rows = (
        label_format.normalize_label(label, total_notes_map).get("players")
        or []
    )
    if not truth_rows:
        return False
    metrics = evaluation.evaluate_pairs([{
        "image": pair["image"],
        "label": label,
        "prediction": pred,
    }])
    details = metrics.get("details") or []
    return bool(details and details[0].get("full_match"))


def build_draft_payload(image_name, box_list, generated_at=None,
                        draft_origin=None):
    """<画像名>.boxes-draft.json へ保存するペイロードを組み立てる。"""
    validated = label_boxes.normalize_boxes(box_list)
    for b in validated:
        b["source"] = "auto"
    ts = generated_at or _now_jst().isoformat(timespec="seconds")
    payload = {
        "image": image_name,
        "coordinate_space": label_boxes.COORDINATE_SPACE,
        "boxes": validated,
        "source": "auto",
        "generated_at": ts,
    }
    if draft_origin is not None:
        normalized_origin = label_boxes.normalize_draft_origin(draft_origin)
        if normalized_origin is None:
            raise ValueError(
                f"draft_origin は {label_boxes.DRAFT_ORIGINS} のいずれかです: "
                f"{draft_origin!r}")
        payload["draft_origin"] = normalized_origin
    return payload


def plan_draft_targets(images_dir, pairs, overwrite_drafts=False, limit=None):
    """下書き生成の対象とスキップ内訳を決める。"""
    images_dir = Path(images_dir)
    try:
        entries = {e.name for e in os.scandir(images_dir) if e.is_file()}
    except OSError:
        entries = set()
    skipped_has_boxes = 0
    skipped_has_draft = 0
    candidates = []
    for pair in sorted(pairs, key=lambda p: p["image"]):
        name = pair["image"]
        if (name + ".boxes.json") in entries:
            skipped_has_boxes += 1
            continue
        if not overwrite_drafts and (name + ".boxes-draft.json") in entries:
            skipped_has_draft += 1
            continue
        candidates.append(pair)
    selected = candidates[:limit] if limit is not None else candidates
    return {
        "labeled_total": len(pairs),
        "skipped_has_boxes": skipped_has_boxes,
        "skipped_has_draft": skipped_has_draft,
        "candidate_total": len(candidates),
        "targets": selected,
    }


def generate_drafts(data_dir, url, overwrite_drafts=False, limit=None,
                    concurrency=1, dry_run=False, assets_dir=None,
                    progress=True, generated_at=None,
                    progress_stream=None):
    """ラベル済み画像から完全一致分だけ座標下書きを生成する。"""
    if (not isinstance(concurrency, int)
            or isinstance(concurrency, bool)
            or not 1 <= concurrency <= 3):
        raise ValueError("concurrency は1〜3の整数で指定してください")
    images_dir = Path(data_dir) / "images"
    if not images_dir.is_dir():
        raise FileNotFoundError(
            f"images ディレクトリがありません: {images_dir}")
    total_notes_map = label_format.default_total_notes_map(assets_dir)
    pairs = evaluation.load_pairs(images_dir, total_notes_map)
    plan = plan_draft_targets(
        images_dir, pairs, overwrite_drafts=overwrite_drafts, limit=limit)
    targets = plan["targets"]

    summary = {
        "dry_run": bool(dry_run),
        "labeled_total": plan["labeled_total"],
        "candidate_total": plan["candidate_total"],
        "target_count": len(targets),
        "processed": 0,
        "full_match": 0,
        "written": 0,
        "mismatch": 0,
        "failed": 0,
        "skipped_has_boxes": plan["skipped_has_boxes"],
        "skipped_has_draft": plan["skipped_has_draft"],
        "skipped_no_boxes": 0,
        "skipped_total": (
            plan["skipped_has_boxes"] + plan["skipped_has_draft"]),
        "concurrency": concurrency,
        "overwrite_drafts": bool(overwrite_drafts),
        "limit": limit,
        "failure_reasons": {},
    }
    if dry_run or not targets:
        return summary

    stream = progress_stream or sys.stdout
    started = time.monotonic()
    failure_reasons = Counter()

    def emit_progress():
        if not progress:
            return
        done = summary["processed"]
        total = summary["target_count"]
        if done % 10 != 0 and done != total:
            return
        elapsed = time.monotonic() - started
        eta = ""
        if done and done < total:
            eta_sec = elapsed / done * (total - done)
            eta = f" ETA約{eta_sec:.0f}秒"
        print(
            f"下書き進捗: {done}/{total} "
            f"成功(一致){summary['full_match']} "
            f"書出{summary['written']} "
            f"不一致{summary['mismatch']} "
            f"失敗{summary['failed']} "
            f"スキップ{summary['skipped_total']} "
            f"経過{elapsed:.0f}秒{eta}",
            file=stream,
            flush=True,
        )

    def fetch_one(pair):
        img_path = images_dir / pair["image"]
        data = img_path.read_bytes()
        pred = evaluation.fetch_prediction(
            url, pair["image"], data, trace=True)
        return data, pred

    def handle_result(pair, data, pred, trace_verified):
        summary["processed"] += 1
        if not isinstance(pred, dict):
            summary["failed"] += 1
            failure_reasons["invalid_response"] += 1
            emit_progress()
            return False

        trace = pred.get("trace")
        trace_error = pred.get("trace_error")
        if not isinstance(trace, dict):
            message = (
                "traceが返りませんでした。result-calc の "
                "OCR_ALLOW_TRACE=1 と運用者キー（OCR_API_KEY）を"
                f"確認してください: {trace_error or 'trace missing'}"
            )
            if not trace_verified:
                raise TraceUnavailableError(message)
            summary["failed"] += 1
            failure_reasons["trace_missing"] += 1
            emit_progress()
            return True

        # 予測評価用コピー（trace を除いて評価）
        pred_clean = {
            k: v for k, v in pred.items()
            if k not in ("trace", "trace_error")
        }
        if not is_full_match(pair, pred_clean, total_notes_map):
            summary["mismatch"] += 1
            emit_progress()
            return True

        summary["full_match"] += 1
        width, height = _resolve_image_dimensions(data, trace)
        try:
            draft_boxes = extract_draft_boxes_from_trace(trace, width, height)
        except ValueError:
            summary["failed"] += 1
            failure_reasons["invalid_boxes"] += 1
            emit_progress()
            return True

        if not draft_boxes:
            summary["skipped_no_boxes"] += 1
            summary["skipped_total"] += 1
            emit_progress()
            return True

        payload = build_draft_payload(
            pair["image"], draft_boxes, generated_at=generated_at,
            draft_origin="exact")
        draft_path = images_dir / (pair["image"] + ".boxes-draft.json")
        try:
            content = (
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            _atomic_write_bytes(draft_path, content)
        except OSError:
            summary["failed"] += 1
            failure_reasons["write_error"] += 1
            emit_progress()
            return True

        summary["written"] += 1
        emit_progress()
        return True

    def record_fetch_error(exc):
        summary["processed"] += 1
        summary["failed"] += 1
        failure_reasons[type(exc).__name__] += 1
        emit_progress()

    pending = list(targets)
    trace_verified = False
    while pending:
        # 最初の1件で trace が返ることを確認するまで逐次実行（設定ミスで大量送信しない）
        if concurrency == 1 or not trace_verified:
            pair = pending.pop(0)
            try:
                data, pred = fetch_one(pair)
            except Exception as e:
                record_fetch_error(e)
                continue
            verified = handle_result(pair, data, pred, trace_verified)
            if verified:
                trace_verified = True
            continue

        batch = pending
        pending = []
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_pair = {
                executor.submit(fetch_one, pair): pair for pair in batch
            }
            for future in as_completed(future_to_pair):
                pair = future_to_pair[future]
                try:
                    data, pred = future.result()
                except Exception as e:
                    record_fetch_error(e)
                    continue
                handle_result(pair, data, pred, trace_verified=True)

    summary["failure_reasons"] = dict(sorted(failure_reasons.items()))
    return summary


def render_drafts_summary(summary):
    header = (
        "== 座標下書き生成ドライラン =="
        if summary.get("dry_run")
        else "== 座標下書き生成サマリ =="
    )
    lines = [
        header,
        f"ラベル済み総数: {summary['labeled_total']}",
        f"スキップ合計: {summary['skipped_total']} "
        f"(人間入力済み: {summary['skipped_has_boxes']}, "
        f"下書き既存: {summary['skipped_has_draft']}, "
        f"矩形なし: {summary['skipped_no_boxes']})",
        f"未処理候補数: {summary['candidate_total']}",
        f"今回の対象件数: {summary['target_count']}",
    ]
    if summary.get("dry_run"):
        lines.append("dry-run: OCR送信もファイル書き込みも行いません")
        return "\n".join(lines)
    lines.extend([
        f"処理数: {summary['processed']}",
        f"完全一致: {summary['full_match']}",
        f"下書き書き出し: {summary['written']}",
        f"不一致: {summary['mismatch']}",
        f"失敗: {summary['failed']}",
    ])
    if summary.get("failure_reasons"):
        reasons = ", ".join(
            f"{k}={v}" for k, v in summary["failure_reasons"].items())
        lines.append(f"失敗内訳: {reasons}")
    return "\n".join(lines)


def _sha256_file(path):
    """ファイルの SHA-256（小文字64桁hex）をストリーミング計算する。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_image_sha256_cache(cache_path):
    cache_path = Path(cache_path)
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (not isinstance(data, dict)
            or data.get("version") != _IMAGE_SHA256_INDEX_VERSION):
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def build_image_sha256_index(data_dir, *, cache_path=None, write_cache=True):
    """images/ 内の sha256 -> [画像ファイル名...] 逆引きインデックスを構築する。

    <data_dir>/.image-sha256-index.json に (size, mtime_ns, sha256) を保持し、
    サイズと mtime_ns が一致するファイルは再ハッシュしない。
    新規・変更・削除があった場合のみキャッシュを原子的に更新する。

    戻り値: (sha256_to_names, image_entries, stats)
      sha256_to_names: dict[str, list[str]]（ファイル名昇順）
      image_entries: set[str]（images/ 内の通常ファイル名集合）
      stats: {"total_images", "cache_hits", "hashed", "cache_updated"}
    """
    data_dir = Path(data_dir)
    images_dir = data_dir / "images"
    if not images_dir.is_dir():
        raise FileNotFoundError(
            f"images ディレクトリがありません: {images_dir}")
    resolved_cache_path = (
        Path(cache_path) if cache_path is not None
        else data_dir / IMAGE_SHA256_INDEX_FILENAME
    )
    cached_entries = _load_image_sha256_cache(resolved_cache_path)

    dir_entries = {}
    image_entries = set()
    for entry in os.scandir(images_dir):
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        image_entries.add(entry.name)
        if Path(entry.name).suffix.lower() in evaluation.IMAGE_EXTS:
            dir_entries[entry.name] = entry

    new_entries = {}
    sha256_to_names = {}
    cache_hits = 0
    hashed = 0
    dirty = False

    for name in sorted(dir_entries):
        entry = dir_entries[name]
        try:
            st = entry.stat()
        except OSError:
            continue
        size = st.st_size
        mtime_ns = st.st_mtime_ns
        cached = cached_entries.get(name)
        sha256 = None
        if (isinstance(cached, dict)
                and not isinstance(cached.get("size"), bool)
                and not isinstance(cached.get("mtime_ns"), bool)
                and cached.get("size") == size
                and cached.get("mtime_ns") == mtime_ns
                and isinstance(cached.get("sha256"), str)):
            candidate = cached["sha256"].strip().lower()
            if _SHA256_RE.fullmatch(candidate):
                sha256 = candidate
        if sha256 is not None:
            cache_hits += 1
        else:
            try:
                sha256 = _sha256_file(entry.path)
            except OSError:
                continue
            hashed += 1
            dirty = True
        new_entries[name] = {
            "size": size,
            "mtime_ns": mtime_ns,
            "sha256": sha256,
        }
        sha256_to_names.setdefault(sha256, []).append(name)

    if len(new_entries) != len(cached_entries) or set(new_entries) != set(
            cached_entries):
        dirty = True

    cache_updated = False
    if dirty and write_cache:
        payload = {
            "version": _IMAGE_SHA256_INDEX_VERSION,
            "entries": new_entries,
        }
        content = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        _atomic_write_bytes(resolved_cache_path, content)
        cache_updated = True

    stats = {
        "total_images": len(new_entries),
        "cache_hits": cache_hits,
        "hashed": hashed,
        "cache_updated": cache_updated,
    }
    return sha256_to_names, image_entries, stats


def _extract_trace_sha256(trace):
    """trace.image_id（"sha256:<hex>"）または trace.sha256 から64桁hexを取り出す。"""
    if not isinstance(trace, dict):
        return None
    image_id = str(trace.get("image_id") or "").strip().lower()
    if image_id.startswith("sha256:"):
        image_id = image_id[len("sha256:"):]
    if _SHA256_RE.fullmatch(image_id):
        return image_id
    sha256 = str(trace.get("sha256") or "").strip().lower()
    return sha256 if _SHA256_RE.fullmatch(sha256) else None


def _trace_image_dimensions(trace):
    image_meta = trace.get("image") if isinstance(trace, dict) else None
    if isinstance(image_meta, dict):
        tw, th = image_meta.get("width"), image_meta.get("height")
        if (isinstance(tw, int) and not isinstance(tw, bool) and tw > 0
                and isinstance(th, int) and not isinstance(th, bool)
                and th > 0):
            return tw, th
    return None, None


def _resolve_image_dimensions_from_file(image_path, trace):
    """trace.image を優先し、無ければ画像ヘッダから寸法 (width, height) を取る。"""
    w, h = _trace_image_dimensions(trace)
    if w and h:
        return w, h
    image_path = Path(image_path)
    try:
        from PIL import Image

        with Image.open(image_path) as im:
            iw, ih = im.size
            try:
                orientation = im.getexif().get(274)
            except Exception:
                orientation = None
            if orientation in (5, 6, 7, 8):
                iw, ih = ih, iw
            if iw > 0 and ih > 0:
                return int(iw), int(ih)
    except Exception:
        pass

    try:
        with open(image_path, "rb") as f:
            header = f.read(_HEADER_READ_BYTES)
    except OSError:
        return None, None
    w, h = _resolve_image_dimensions(header, trace)
    if w and h:
        return w, h
    try:
        if image_path.stat().st_size > _HEADER_READ_BYTES:
            return _resolve_image_dimensions(image_path.read_bytes(), trace)
    except OSError:
        pass
    return None, None


def _container_confirms_custom(container):
    if not isinstance(container, dict):
        return False
    if container.get("custom_chart_confirmed") is True:
        return True
    chart_type = container.get("chart_type")
    if isinstance(chart_type, str) and label_format.normalize_chart_type(
            chart_type) == "custom":
        reasons = container.get("chart_type_reasons")
        if isinstance(reasons, (list, tuple, set)):
            if any(r in _CUSTOM_CONFIRM_REASONS for r in reasons):
                return True
    return False


def _trace_chart_containers(trace):
    if not isinstance(trace, dict):
        return []
    containers = [trace]
    chart_meta = trace.get("chart_type")
    if isinstance(chart_meta, dict):
        containers.append(chart_meta)
    final = trace.get("final")
    if isinstance(final, dict):
        containers.append(final)
        results = final.get("results")
        if isinstance(results, list):
            for row in results:
                if isinstance(row, dict):
                    containers.append(row)
    return containers


def is_custom_chart_confirmed(trace):
    """trace から創作譜面が確定しているか判定する。

    custom_chart_confirmed=True、または chart_type="custom" かつ根拠に
    difficulty_logo / bottom_indicator を含む場合のみ True。
    total_notes_mismatch のみや official 判定は False。
    """
    return any(_container_confirms_custom(c)
               for c in _trace_chart_containers(trace))


def detect_trace_chart_type(trace):
    """trace から calc の譜面種別判定（custom / official / unknown）を返す。

    custom は確定根拠（custom_chart_confirmed=True または
    difficulty_logo / bottom_indicator）がある場合のみ custom とする。
    total_notes_mismatch のみ（疑いのみ）は unknown とする。
    """
    if not isinstance(trace, dict):
        return "unknown"
    if is_custom_chart_confirmed(trace):
        return "custom"
    for container in _trace_chart_containers(trace):
        chart_type = container.get("chart_type")
        if isinstance(chart_type, str) and label_format.normalize_chart_type(
                chart_type) == "official":
            return "official"
    return "unknown"


def _select_image_name(names, image_entries):
    for name in names:
        if (name + ".json") in image_entries:
            return name
    return names[0]


def import_trace_records(records, data_dir, *, enable_boxes=True,
                         enable_chart_type=True, dry_run=False,
                         assets_dir=None, generated_at=None,
                         cache_path=None):
    """読み込み済み trace レコード群から座標下書きと譜面種別を自動入力する。

    個人情報・曲名・ファイル名は集計サマリへ一切含めない。
    - 座標下書き: 完全一致かどうかによらず trace.regions から 1 件以上矩形が
      取れた画像へ書き出し、由来（exact / mismatch）を記録する。
      人間入力済み .boxes.json は上書きしない。既存下書きは、不一致由来を
      完全一致由来で置き換える場合のみ更新する。
    - 譜面種別: calc 判定の official / custom を chart_type_source="auto" で
      自動入力する（unknown は書かない）。人間設定済みと custom は上書き
      しない。自動入力された official は後から custom 確定したら更新する。
    """
    data_dir = Path(data_dir)
    images_dir = data_dir / "images"
    sha256_to_names, image_entries, index_stats = build_image_sha256_index(
        data_dir, cache_path=cache_path, write_cache=not dry_run)
    total_notes_map = (
        label_format.default_total_notes_map(assets_dir)
        if enable_boxes else None
    )

    box_failure_reasons = Counter()
    chart_failure_reasons = Counter()
    summary = {
        "dry_run": bool(dry_run),
        "boxes_enabled": bool(enable_boxes),
        "chart_type_enabled": bool(enable_chart_type),
        "total_records": 0,
        "processed": 0,
        "skipped_records": {
            "no_image_id": 0,
            "duplicate_image": 0,
            "image_not_found": 0,
            "no_label": 0,
            "invalid_label": 0,
        },
        "boxes": {
            "written": 0,
            "written_exact": 0,
            "written_mismatch": 0,
            "replaced_mismatch_with_exact": 0,
            "planned": 0,
            "planned_exact": 0,
            "planned_mismatch": 0,
            "planned_replace": 0,
            "failed": 0,
            "failure_reasons": {},
            "skipped": {
                "has_boxes": 0,
                "has_draft": 0,
                "no_dimensions": 0,
                "no_boxes": 0,
                "invalid_boxes": 0,
            },
        },
        "chart_type": {
            "updated": 0,
            "updated_official": 0,
            "updated_custom": 0,
            "upgraded_official_to_custom": 0,
            "planned": 0,
            "planned_official": 0,
            "planned_custom": 0,
            "planned_upgrade": 0,
            "failed": 0,
            "failure_reasons": {},
            "skipped": {
                "unknown": 0,
                "already_manual": 0,
                "already_custom": 0,
                "already_auto_official": 0,
            },
        },
        "index": index_stats,
    }

    seen_sha256 = set()
    for record in records:
        summary["total_records"] += 1
        if isinstance(record, dict) and isinstance(record.get("trace"), dict):
            trace = record["trace"]
        elif isinstance(record, dict):
            trace = record
        else:
            summary["skipped_records"]["no_image_id"] += 1
            continue

        sha256 = _extract_trace_sha256(trace)
        if not sha256:
            summary["skipped_records"]["no_image_id"] += 1
            continue
        if sha256 in seen_sha256:
            summary["skipped_records"]["duplicate_image"] += 1
            continue
        seen_sha256.add(sha256)

        names = sha256_to_names.get(sha256)
        if not names:
            summary["skipped_records"]["image_not_found"] += 1
            continue
        image_name = _select_image_name(names, image_entries)
        label_name = image_name + ".json"
        if label_name not in image_entries:
            summary["skipped_records"]["no_label"] += 1
            continue

        label_path = images_dir / label_name
        try:
            raw_label = json.loads(label_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            summary["skipped_records"]["invalid_label"] += 1
            continue
        if not isinstance(raw_label, dict):
            summary["skipped_records"]["invalid_label"] += 1
            continue

        summary["processed"] += 1

        # (a) 座標下書き生成（完全一致・不一致とも矩形1件以上なら生成）
        if enable_boxes:
            boxes_name = image_name + ".boxes.json"
            draft_name = image_name + ".boxes-draft.json"
            if boxes_name in image_entries:
                summary["boxes"]["skipped"]["has_boxes"] += 1
            else:
                final = trace.get("final")
                results = (
                    final.get("results") if isinstance(final, dict) else None)
                prediction = (
                    {"results": results} if isinstance(results, list)
                    else None)
                eval_label = label_format.normalize_label(
                    raw_label, total_notes_map)
                pair = {"image": image_name, "label": eval_label}
                new_origin = (
                    "exact"
                    if is_full_match(pair, prediction, total_notes_map)
                    else "mismatch"
                )
                replacing_mismatch = False
                skip_existing_draft = False
                if draft_name in image_entries:
                    existing_origin = _read_draft_origin(
                        images_dir / draft_name)
                    if existing_origin == "mismatch" and new_origin == "exact":
                        replacing_mismatch = True
                    else:
                        skip_existing_draft = True

                if skip_existing_draft:
                    summary["boxes"]["skipped"]["has_draft"] += 1
                else:
                    width, height = _resolve_image_dimensions_from_file(
                        images_dir / image_name, trace)
                    if not width or not height:
                        summary["boxes"]["skipped"]["no_dimensions"] += 1
                    else:
                        try:
                            draft_boxes = extract_draft_boxes_from_trace(
                                trace, width, height)
                        except ValueError:
                            summary["boxes"]["skipped"]["invalid_boxes"] += 1
                            draft_boxes = None
                        if draft_boxes is not None:
                            if not draft_boxes:
                                summary["boxes"]["skipped"]["no_boxes"] += 1
                            else:
                                summary["boxes"]["planned"] += 1
                                if new_origin == "exact":
                                    summary["boxes"]["planned_exact"] += 1
                                else:
                                    summary["boxes"]["planned_mismatch"] += 1
                                if replacing_mismatch:
                                    summary["boxes"]["planned_replace"] += 1
                                if not dry_run:
                                    payload = build_draft_payload(
                                        image_name, draft_boxes,
                                        generated_at=generated_at,
                                        draft_origin=new_origin)
                                    draft_path = images_dir / draft_name
                                    try:
                                        content = (
                                            json.dumps(
                                                payload, ensure_ascii=False,
                                                indent=2)
                                            + "\n"
                                        ).encode("utf-8")
                                        _atomic_write_bytes(
                                            draft_path, content)
                                    except OSError:
                                        summary["boxes"]["failed"] += 1
                                        box_failure_reasons["write_error"] += 1
                                    else:
                                        image_entries.add(draft_name)
                                        summary["boxes"]["written"] += 1
                                        if new_origin == "exact":
                                            summary["boxes"]["written_exact"] += 1
                                        else:
                                            summary["boxes"]["written_mismatch"] += 1
                                        if replacing_mismatch:
                                            summary["boxes"][
                                                "replaced_mismatch_with_exact"
                                            ] += 1

        # (b) 譜面種別自動入力（official / custom。unknown は書かない）
        if enable_chart_type:
            detected = detect_trace_chart_type(trace)
            if detected == "unknown":
                summary["chart_type"]["skipped"]["unknown"] += 1
            else:
                current_chart_type = label_format.normalize_chart_type(
                    raw_label.get("chart_type"))
                current_source = label_format.normalize_chart_type_source(
                    raw_label.get("chart_type_source"))
                upgrading = False
                should_write = False
                if current_chart_type == "custom":
                    summary["chart_type"]["skipped"]["already_custom"] += 1
                elif current_chart_type == "official":
                    if current_source != "auto":
                        summary["chart_type"]["skipped"]["already_manual"] += 1
                    elif detected == "custom":
                        upgrading = True
                        should_write = True
                    else:
                        summary["chart_type"]["skipped"][
                            "already_auto_official"] += 1
                else:
                    should_write = True

                if should_write:
                    summary["chart_type"]["planned"] += 1
                    if detected == "official":
                        summary["chart_type"]["planned_official"] += 1
                    else:
                        summary["chart_type"]["planned_custom"] += 1
                    if upgrading:
                        summary["chart_type"]["planned_upgrade"] += 1
                    if not dry_run:
                        updated_label = dict(raw_label)
                        updated_label["chart_type"] = detected
                        updated_label["chart_type_source"] = "auto"
                        try:
                            content = json.dumps(
                                updated_label, ensure_ascii=False, indent=2
                            ).encode("utf-8")
                            _atomic_write_bytes(label_path, content)
                        except OSError:
                            summary["chart_type"]["failed"] += 1
                            chart_failure_reasons["write_error"] += 1
                        else:
                            summary["chart_type"]["updated"] += 1
                            if detected == "official":
                                summary["chart_type"]["updated_official"] += 1
                            else:
                                summary["chart_type"]["updated_custom"] += 1
                            if upgrading:
                                summary["chart_type"][
                                    "upgraded_official_to_custom"] += 1

    summary["boxes"]["failure_reasons"] = dict(
        sorted(box_failure_reasons.items()))
    summary["chart_type"]["failure_reasons"] = dict(
        sorted(chart_failure_reasons.items()))
    return summary


def import_traces(trace_paths, data_dir, *, enable_boxes=True,
                  enable_chart_type=True, dry_run=False, assets_dir=None,
                  generated_at=None, cache_path=None):
    """1つ以上の trace JSONL ファイルから座標下書きと譜面種別を自動入力する。"""
    if isinstance(trace_paths, (str, Path)):
        paths = [trace_paths]
    else:
        paths = list(trace_paths)
    records = []
    for path in paths:
        records.extend(trace_cache.load_trace_records(path))
    return import_trace_records(
        records,
        data_dir,
        enable_boxes=enable_boxes,
        enable_chart_type=enable_chart_type,
        dry_run=dry_run,
        assets_dir=assets_dir,
        generated_at=generated_at,
        cache_path=cache_path,
    )


def render_import_traces_summary(summary):
    header = (
        "== trace 自動取り込みドライラン =="
        if summary.get("dry_run")
        else "== trace 自動取り込みサマリ =="
    )
    sr = summary["skipped_records"]
    bx = summary["boxes"]
    bx_sk = bx["skipped"]
    ct = summary["chart_type"]
    ct_sk = ct["skipped"]
    idx = summary["index"]

    lines = [
        header,
        f"trace総レコード数: {summary['total_records']} / "
        f"処理件数: {summary['processed']}",
        "レコードスキップ: "
        f"画像ファイル不明={sr['image_not_found']}, "
        f"ラベルなし={sr['no_label']}, "
        f"重複レコード={sr['duplicate_image']}, "
        f"image_idなし={sr['no_image_id']}, "
        f"ラベル不正={sr['invalid_label']}",
        f"画像インデックス: 総数={idx['total_images']}, "
        f"キャッシュ一致={idx['cache_hits']}, "
        f"新規ハッシュ={idx['hashed']}",
    ]
    if summary.get("boxes_enabled"):
        if summary.get("dry_run"):
            lines.append(
                f"座標下書き: 生成予定={bx['planned']} "
                f"(完全一致由来={bx['planned_exact']}, "
                f"不一致由来={bx['planned_mismatch']}, "
                f"うち不一致置換={bx['planned_replace']}) "
                "(dry-run: 書き込みなし)")
        else:
            lines.append(
                f"座標下書き: 生成={bx['written']} "
                f"(完全一致由来={bx['written_exact']}, "
                f"不一致由来={bx['written_mismatch']}, "
                f"うち不一致置換={bx['replaced_mismatch_with_exact']}), "
                f"失敗={bx['failed']}")
        lines.append(
            "  スキップ内訳: "
            f"人間入力済み={bx_sk['has_boxes']}, "
            f"下書き既存={bx_sk['has_draft']}, "
            f"矩形なし={bx_sk['no_boxes']}, "
            f"寸法不明={bx_sk['no_dimensions']}, "
            f"矩形不正={bx_sk['invalid_boxes']}")
        if bx.get("failure_reasons"):
            reasons = ", ".join(
                f"{k}={v}" for k, v in bx["failure_reasons"].items())
            lines.append(f"  失敗理由: {reasons}")
    else:
        lines.append("座標下書き: 無効 (--no-boxes)")

    if summary.get("chart_type_enabled"):
        if summary.get("dry_run"):
            lines.append(
                f"譜面種別: 自動入力予定={ct['planned']} "
                f"(official={ct['planned_official']}, "
                f"custom={ct['planned_custom']}, "
                f"うち自動official→custom更新={ct['planned_upgrade']}) "
                "(dry-run: 書き込みなし)")
        else:
            lines.append(
                f"譜面種別: 自動入力={ct['updated']} "
                f"(official={ct['updated_official']}, "
                f"custom={ct['updated_custom']}, "
                f"うち自動official→custom更新={ct['upgraded_official_to_custom']}), "
                f"失敗={ct['failed']}")
        lines.append(
            "  スキップ内訳: "
            f"判定unknown={ct_sk['unknown']}, "
            f"人間設定済み={ct_sk['already_manual']}, "
            f"既にcustom={ct_sk['already_custom']}, "
            f"既に自動official={ct_sk['already_auto_official']}")
        if ct.get("failure_reasons"):
            reasons = ", ".join(
                f"{k}={v}" for k, v in ct["failure_reasons"].items())
            lines.append(f"  失敗理由: {reasons}")
    else:
        lines.append("譜面種別: 無効 (--no-chart-type)")

    return "\n".join(lines)


def _positive_int(value):
    try:
        n = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            f"正の整数で指定してください: {value!r}") from e
    if n <= 0:
        raise argparse.ArgumentTypeError(
            f"正の整数で指定してください: {value!r}")
    return n


def _validate_dataset_version(dataset_version):
    if (not isinstance(dataset_version, str)
            or not dataset_version
            or ".." in dataset_version
            or "/" in dataset_version
            or "\\" in dataset_version
            or not _DATASET_VERSION_RE.fullmatch(dataset_version)):
        raise ValueError(
            f"dataset_version の形式が不正です: {dataset_version!r}"
            "（英数字始まり、英数字と . _ - のみ、128文字以内）")
    return dataset_version


def _scan_image_entries_for_dir(images_dir, prefix):
    """tuning_dataset._scan_directory と同じ順序で実ファイルパス一覧を返す。"""
    images_dir = Path(images_dir)
    if not images_dir.is_dir():
        return []
    entries = {e.name: e for e in os.scandir(images_dir)}
    items = []
    for name in sorted(entries):
        entry = entries[name]
        if Path(name).suffix.lower() not in evaluation.IMAGE_EXTS:
            continue
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        items.append((
            prefix,
            Path(entry.path),
            tuning_dataset._redacted_relative_path(prefix, name),
        ))
    return items


def _pair_records_with_disk_paths(records, data_dir):
    """load_annotated_records の各レコードへディスク上の実ファイルパスを対応付ける。"""
    data_dir = Path(data_dir)
    scanned = (
        _scan_image_entries_for_dir(data_dir / "images", "images")
        + _scan_image_entries_for_dir(data_dir / "discarded", "discarded")
    )
    if len(scanned) == len(records) and all(
            rel == rec["relative_path"]
            for (_prefix, _path, rel), rec in zip(scanned, records)):
        return [
            (rec, path, prefix)
            for rec, (prefix, path, _rel) in zip(records, scanned)
        ]

    # 走査中に増減があった場合は (prefix, sha256) で安全に突き合わせる
    by_key = {}
    for prefix, path, _rel in scanned:
        try:
            sha = _sha256_file(path)
        except OSError:
            continue
        by_key.setdefault((prefix, sha), []).append(path)
    paired = []
    for rec in records:
        prefix = rec["relative_path"].split("/", 1)[0]
        queue = by_key.get((prefix, rec["sha256"]))
        path = queue.pop(0) if queue else None
        paired.append((rec, path, prefix))
    return paired


def _export_players(record):
    """ラベルからプライバシー安全な難易度・判定数だけをホワイトリスト抽出する。"""
    label = record.get("_label")
    if not isinstance(label, dict):
        return []
    raw_players = label.get("players")
    if not isinstance(raw_players, list):
        return []
    exported = []
    for row in raw_players:
        if not isinstance(row, dict):
            continue
        counts = {}
        valid = True
        for key in label_format.COUNT_KEYS:
            value = row.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                valid = False
                break
            counts[key] = value
        if not valid:
            continue
        entry = {
            "difficulty": label_format.normalize_difficulty(
                row.get("difficulty")),
        }
        entry.update(counts)
        exported.append(entry)
    return exported


def _load_export_boxes(image_path, width, height):
    """確定済み <画像名>.boxes.json を読み込み原画像基準正規化矩形と由来を返す。"""
    boxes_path = image_path.parent / (image_path.name + ".boxes.json")
    try:
        data = json.loads(boxes_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"boxes.json を読めません: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("boxes"), list):
        raise ValueError("boxes.json の形式が不正です")
    validated = label_boxes.normalize_boxes(data["boxes"])
    if data.get("coordinate_space") == label_boxes.CROP_COORDINATE_SPACE:
        if not width or not height:
            raise ValueError("切り抜き座標変換に必要な画像寸法が不明です")
        validated = label_boxes.normalize_boxes([
            label_boxes.from_center_crop_box(b, width, height)
            for b in validated
        ])
    raw_source = str(data.get("source") or "").strip().lower()
    boxes_source = (
        raw_source if raw_source in label_boxes.BOX_RECORD_SOURCES
        else "unknown"
    )
    return validated, boxes_source


def render_export_readme(manifest):
    """書き出しデータセット直下の README.md を生成する（Drive配置・座標系・前処理）。"""
    counts = manifest["counts"]
    by_split = counts["by_split"]
    ds_ver = manifest["dataset_version"]
    split_ver = manifest["split_version"]
    lines = [
        f"# NENELoBo PERFECT/MISS 検出データセット (`{ds_ver}`)",
        "",
        "プロセカのリザルト画像から `PERFECT` / `MISS` ラベル矩形位置を検出する",
        "小型モデル（フォールバック専用）学習用のエクスポートデータセットです。",
        "",
        "## 概要",
        "",
        f"- **データセット版 (`dataset_version`)**: `{ds_ver}`",
        f"- **split 基準版 (`split_version`)**: `{split_ver}`",
        f"- **生成日時**: `{manifest['generated_at']}`",
        f"- **書き出し画像数**: {counts['exported_total']} 件（矩形総数: {counts['exported_boxes_total']} 件）",
        "- **教師データ条件**: 人間が確認した `.boxes.json`（`manual` / `auto-confirmed`）のみ対象。",
        "  自動下書き（`.boxes-draft.json`）や対象外画像は除外済み。",
        "- **画像データ**: 原画像をそのままコピー（シンボリックリンク不使用・劣化拡張は学習側で実施）。",
        "- **プライバシー**: 原画像ファイル名（メッセージID等）・曲名・プレイヤー名・ユーザーIDは除外し、",
        "  画像は `sha256` ベースのファイル名で保存しています。",
        "",
        "## Split 方針と Holdout ルール",
        "",
        f"- `dev` (**train**): {by_split['dev']['count']} 件 ({by_split['dev']['ratio'] * 100:.1f}%) — 学習に使用",
        f"- `validation` (**val**): {by_split['validation']['count']} 件 ({by_split['validation']['ratio'] * 100:.1f}%) — モデル比較・閾値調整に使用",
        f"- `test` (**holdout**): {by_split['test']['count']} 件 ({by_split['test']['ratio'] * 100:.1f}%) — **最終評価専用**",
        "",
        "> **重要 (Holdout ルール)**: `test` split は学習・ハイパーパラメータ調整・閾値調整に一切使わないこと。",
        "> 既存 `tuning_dataset` の決定的 split（画像ハッシュ＋近重複グループ単位）を再利用しており、",
        "> 近重複画像が異なる split を跨がないように固定されています。",
        "> モデルの採用ゲートは **holdout（`test` split）完全一致 +3ポイント以上**（フォールバック専用）です。",
        "",
        "## ファイル構成",
        "",
        "```text",
        f"{ds_ver}/",
        "├── images/            # 原画像コピー (<sha256>.<ext>)",
        "├── annotations.jsonl  # 1行1画像のアノテーション",
        "├── manifest.json      # 版数・集計サマリ・split比率・座標系定義",
        "└── README.md          # 本ファイル",
        "```",
        "",
        "## Google Drive 配置手順（Colab 学習用）",
        "",
        f"1. このフォルダ `{ds_ver}/` をそのまま（または zip 圧縮して展開し）、Google Drive の任意フォルダへ配置します。",
        f"   - 推奨パス例: `MyDrive/nenelobo-datasets/{ds_ver}/`",
        "2. `colab/train_perfect_miss.ipynb` を Google Colab で開きます。",
        "3. ランタイムを GPU（T4 等）に変更します。",
        "4. Drive マウントセルを実行し、設定セルの `DATASET_DIR` を配置したパス",
        f"   （例: `/content/drive/MyDrive/nenelobo-datasets/{ds_ver}`）に合わせて上から順に実行します。",
        "",
        "## 座標系と前処理（5:3 中央切り抜き → 1800×1080）",
        "",
        "### 保存座標系 (`original_image_normalized`)",
        "",
        "- `annotations.jsonl` の `boxes[]` は **原画像基準の正規化座標 `[0.0, 1.0]`** です。",
        "- 左上原点で `{\"class\": \"PERFECT\" | \"MISS\", \"x0\", \"y0\", \"x1\", \"y1\", \"source\"}` を持ちます。",
        "",
        "### 前処理空間 (`center_crop_5_3_normalized` → `1800×1080`)",
        "",
        "推論（`python-result-calc`）の前処理では、原画像 `(W, H)` をアスペクト比 `5:3` で中央切り抜きし、`1800×1080` に正規化します。",
        "",
        "- 横長 (`W / H > 5 / 3`): 左右を切り抜き",
        "  - `w = (5 / 3) / (W / H)`, `cx0 = (1 - w) / 2`, `cx1 = (1 + w) / 2`, `cy0 = 0`, `cy1 = 1`",
        "- 縦長・正方形寄り (`W / H <= 5 / 3`): 上下を切り抜き",
        "  - `h = (W / H) / (5 / 3)`, `cx0 = 0`, `cx1 = 1`, `cy0 = (1 - h) / 2`, `cy1 = (1 + h) / 2`",
        "",
        "原画像正規化座標 `(x, y)` から 5:3 中央切り抜き正規化座標 `(x', y')` への変換:",
        "",
        "```text",
        "x' = (x - cx0) / (cx1 - cx0)",
        "y' = (y - cy0) / (cy1 - cy0)",
        "1800x1080 ピクセル座標 = [x' * 1800, y' * 1080]",
        "```",
        "",
        "- 切り抜き範囲に掛かる矩形は `[0.0, 1.0]` にクリップし、完全に範囲外の矩形は除外します。",
        "- 変換および逆変換は `labeling-app/boxes.py` の `to_center_crop_box` / `from_center_crop_box` /",
        "  `to_center_crop_1800x1080_box` / `from_center_crop_1800x1080_box` を参照してください。",
        "",
    ]
    return "\n".join(lines)


def export_colab_dataset(data_dir, output_dir, *,
                         dataset_version=tuning_dataset.DATASET_VERSION,
                         split_version=None,
                         near_duplicate_threshold=(
                             tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD
                         ),
                         assets_dir=None,
                         generated_at=None,
                         dry_run=False):
    """座標入力済み(.boxes.json)画像を Colab 学習用データセットとして書き出す。

    - 教師は人間確認済み .boxes.json のみ（.boxes-draft.json は除外）。
    - split は既存 manifest の決定的 split（画像ハッシュ・近重複グループ単位）を再利用。
    - 出力先 <output_dir>/<dataset_version>/ が既存なら上書きせず FileExistsError。
    - 原画像をそのままコピー（シンボリックリンク不使用・/tmp不使用）。
    - 個人情報・曲名・ユーザーID・メッセージID・原ファイル名は一切出力しない。
    """
    dataset_version = _validate_dataset_version(dataset_version)
    resolved_split_version = (
        split_version if split_version is not None
        else tuning_dataset.DATASET_VERSION
    )
    data_dir = Path(data_dir)
    if not (data_dir / "images").is_dir():
        raise FileNotFoundError(
            f"images ディレクトリがありません: {data_dir / 'images'}")

    target_dir = Path(output_dir) / dataset_version
    if not dry_run and (target_dir.exists() or target_dir.is_symlink()):
        raise FileExistsError(
            "出力先が既に存在するため上書きしません。"
            f"別の --dataset-version を指定してください: {target_dir}")

    records = load_annotated_records(
        data_dir,
        assets_dir=assets_dir,
        dataset_version=resolved_split_version,
        near_duplicate_threshold=near_duplicate_threshold,
    )
    paired = _pair_records_with_disk_paths(records, data_dir)

    # 同一SHAの決定的な優先順（images/優先・評価代表優先・品質A>B>C・ラベルあり優先・パス名昇順）
    quality_rank = {"A": 0, "B": 1, "C": 2}
    paired_sorted = sorted(
        paired,
        key=lambda item: (
            item[0]["sha256"],
            0 if item[2] == "images" else 1,
            0 if item[0].get("evaluation_representative") else 1,
            quality_rank.get(item[0].get("label_quality"), 3),
            0 if item[0].get("label_status") == "labeled" else 1,
            item[1].name if item[1] is not None else "",
        ),
    )

    excluded_by_reason = Counter()
    exported_entries = []
    seen_exported_sha = set()

    for rec, src_path, prefix in paired_sorted:
        exclusion = rec.get("exclusion_reason")
        if prefix == "discarded" or exclusion == "discarded":
            excluded_by_reason["discarded"] += 1
            continue
        if exclusion:
            excluded_by_reason[exclusion] += 1
            continue
        if not rec.get("has_boxes"):
            if rec.get("has_draft_boxes"):
                excluded_by_reason["draft_only"] += 1
            else:
                excluded_by_reason["no_boxes"] += 1
            continue
        if src_path is None or not src_path.is_file():
            excluded_by_reason["image_missing"] += 1
            continue
        if rec["sha256"] in seen_exported_sha:
            excluded_by_reason["duplicate_sha256"] += 1
            continue

        width = rec.get("width")
        height = rec.get("height")
        if not width or not height:
            width, height = _resolve_image_dimensions_from_file(
                src_path, None)

        try:
            validated_boxes, boxes_source = _load_export_boxes(
                src_path, width, height)
        except ValueError:
            excluded_by_reason["invalid_boxes"] += 1
            continue

        seen_exported_sha.add(rec["sha256"])
        ext = src_path.suffix.lower()
        export_image_rel = f"images/{rec['sha256']}{ext}"
        split = rec.get("split") or "unknown"
        screen_type = label_format.normalize_screen_type(
            rec.get("screen_type"))
        label = rec.get("_label")
        chart_type = label_format.normalize_chart_type(
            label.get("chart_type") if isinstance(label, dict) else None)
        players = _export_players(rec)

        annotation = {
            "image": export_image_rel,
            "sha256": rec["sha256"],
            "group_id": rec.get("group_id"),
            "split": split,
            "split_role": SPLIT_ROLES.get(split, "unknown"),
            "width": width,
            "height": height,
            "screen_type": screen_type,
            "chart_type": chart_type,
            "players": players,
            "coordinate_space": label_boxes.COORDINATE_SPACE,
            "boxes_source": boxes_source,
            "boxes": validated_boxes,
        }
        exported_entries.append((src_path, export_image_rel, annotation))

    # annotations.jsonl を sha256 昇順で決定的に並べる
    exported_entries.sort(key=lambda item: item[2]["sha256"])
    annotations = [item[2] for item in exported_entries]

    annotations_text = "".join(
        json.dumps(ann, ensure_ascii=False, separators=(",", ":")) + "\n"
        for ann in annotations
    )
    annotations_bytes = annotations_text.encode("utf-8")
    annotations_sha256 = hashlib.sha256(annotations_bytes).hexdigest()

    exported_total = len(annotations)
    split_counter = Counter(a["split"] for a in annotations)
    by_split = {}
    for sp in ("dev", "validation", "test"):
        cnt = split_counter.get(sp, 0)
        by_split[sp] = {
            "count": cnt,
            "ratio": round(cnt / exported_total, 6) if exported_total else 0.0,
            "role": SPLIT_ROLES[sp],
        }
    screen_counts = _ordered_counts(
        Counter(a["screen_type"] for a in annotations),
        _EXPORT_ORDERS["screen_type"])
    chart_counts = _ordered_counts(
        Counter(a["chart_type"] for a in annotations),
        _EXPORT_ORDERS["chart_type"])
    boxes_source_counts = _ordered_counts(
        Counter(a["boxes_source"] for a in annotations),
        _EXPORT_ORDERS["boxes_source"])
    class_counts = Counter(
        b["class"] for a in annotations for b in a["boxes"])
    exported_classes = {
        cls: class_counts.get(cls, 0) for cls in label_boxes.BOX_CLASSES
    }
    empty_boxes_images = sum(1 for a in annotations if not a["boxes"])
    exported_groups = len({
        a["group_id"] for a in annotations if a.get("group_id")
    })

    ts = generated_at or _now_jst().isoformat(timespec="seconds")
    counts = {
        "scanned_total": len(records),
        "exported_total": exported_total,
        "excluded_total": len(records) - exported_total,
        "exported_groups": exported_groups,
        "exported_boxes_total": sum(exported_classes.values()),
        "exported_empty_boxes_images": empty_boxes_images,
        "exported_classes": exported_classes,
        "excluded_by_reason": dict(sorted(excluded_by_reason.items())),
        "by_split": by_split,
        "by_screen_type": screen_counts,
        "by_chart_type": chart_counts,
        "by_boxes_source": boxes_source_counts,
    }

    manifest = {
        "format_version": EXPORT_FORMAT_VERSION,
        "dataset_version": dataset_version,
        "split_version": resolved_split_version,
        "generated_at": ts,
        "near_duplicate_threshold": near_duplicate_threshold,
        "split_mapping": dict(SPLIT_ROLES),
        "split_notes": dict(SPLIT_NOTES),
        "holdout_policy": {
            "holdout_split": "test",
            "forbidden_uses": [
                "training", "threshold_tuning", "model_selection",
            ],
            "adoption_gate": (
                "holdout (test split) 完全一致 +3ポイント以上（フォールバック専用）"
            ),
        },
        "coordinate_space": {
            "name": label_boxes.COORDINATE_SPACE,
            "origin": "top-left",
            "range": [0.0, 1.0],
            "classes": list(label_boxes.BOX_CLASSES),
            "format": {
                "class": "PERFECT | MISS",
                "x0": "left",
                "y0": "top",
                "x1": "right",
                "y1": "bottom",
            },
            "preprocessing": {
                "target_aspect_ratio": "5:3",
                "normalized_size": list(label_boxes.NORMALIZED_CROP_SIZE),
                "crop_mode": "center_crop",
                "crop_coordinate_space": label_boxes.CROP_COORDINATE_SPACE,
                "note": (
                    "原画像を5:3で中央切り抜きし1800x1080へ正規化する。"
                    "boxes.to_center_crop_box / to_center_crop_1800x1080_box "
                    "で変換可能。"
                ),
            },
        },
        "privacy_notes": (
            "原画像ファイル名（メッセージID等）・曲名・プレイヤー名・"
            "ユーザーIDは除外済み。画像はsha256ベースのファイル名でコピー。"
        ),
        "counts": counts,
        "files": {
            "images_dir": "images",
            "annotations": "annotations.jsonl",
            "annotations_sha256": annotations_sha256,
            "readme": "README.md",
        },
    }

    summary = {
        "dry_run": bool(dry_run),
        "output_dir": str(target_dir),
        "target_exists": target_dir.exists() or target_dir.is_symlink(),
        "dataset_version": dataset_version,
        "split_version": resolved_split_version,
        "generated_at": ts,
        "annotations_sha256": annotations_sha256,
        "counts": counts,
        "split_notes": dict(SPLIT_NOTES),
    }

    if dry_run:
        return summary

    # 出力先を新規作成（上書き禁止を原子的にも担保）
    target_dir.mkdir(parents=True, exist_ok=False)
    images_out = target_dir / "images"
    images_out.mkdir(exist_ok=False)

    for src_path, export_image_rel, _ann in exported_entries:
        dst_path = target_dir / export_image_rel
        # 原画像をそのまま通常ファイルとしてコピー（シンボリックリンク不使用）
        shutil.copyfile(src_path, dst_path)

    _atomic_write_bytes(target_dir / "annotations.jsonl", annotations_bytes)
    manifest_bytes = (
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(target_dir / "manifest.json", manifest_bytes)
    readme_bytes = render_export_readme(manifest).encode("utf-8")
    _atomic_write_bytes(target_dir / "README.md", readme_bytes)

    summary["target_exists"] = True
    summary["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
    return summary


def render_export_summary(summary):
    header = (
        "== Colab学習データ書き出しドライラン =="
        if summary.get("dry_run")
        else "== Colab学習データ書き出しサマリ =="
    )
    counts = summary["counts"]
    exported = counts["exported_total"]
    scanned = counts["scanned_total"]
    lines = [
        header,
        f"出力先: {summary['output_dir']}",
        f"データセット版: {summary['dataset_version']} "
        f"(split基準版: {summary['split_version']})",
        f"生成日時: {summary['generated_at']}",
        f"走査総数: {scanned} / 書き出し対象: {exported} / "
        f"除外: {counts['excluded_total']}",
        f"書き出しグループ数: {counts['exported_groups']} / "
        f"矩形総数: {counts['exported_boxes_total']} "
        f"(PERFECT={counts['exported_classes']['PERFECT']}, "
        f"MISS={counts['exported_classes']['MISS']}, "
        f"ラベル無し確認={counts['exported_empty_boxes_images']})",
        f"注記: {summary['split_notes']['policy']}",
    ]
    if summary.get("dry_run"):
        lines.append("dry-run: ディレクトリ作成・画像コピー・ファイル書き込みを行いません")
        if summary.get("target_exists"):
            lines.append("注意: 出力先ディレクトリが既に存在します（本実行時は上書きエラーになります）")

    lines.append("")
    lines.append("[split別件数・比率]")
    for sp in ("dev", "validation", "test"):
        detail = counts["by_split"][sp]
        lines.append(
            f"  {sp} ({detail['role']}): {detail['count']} "
            f"({_pct(detail['count'], exported)})")

    lines.append("")
    lines.extend(_render_breakdown(
        "画面種別別 (screen_type)", counts["by_screen_type"], exported))
    lines.append("")
    lines.extend(_render_breakdown(
        "譜面種別別 (chart_type)", counts["by_chart_type"], exported))
    lines.append("")
    lines.extend(_render_breakdown(
        "座標由来別 (boxes_source)", counts["by_boxes_source"], exported))
    lines.append("")
    lines.extend(_render_breakdown(
        "除外理由別 (excluded_by_reason)",
        counts["excluded_by_reason"],
        counts["excluded_total"],
    ))
    return "\n".join(lines)


def _cmd_inventory(args):
    data_dir = Path(args.data_dir)
    if not (data_dir / "images").is_dir():
        print(
            f"エラー: images ディレクトリがありません: {data_dir / 'images'}",
            file=sys.stderr)
        return 2
    records = load_annotated_records(
        data_dir,
        assets_dir=args.assets_dir,
        dataset_version=args.dataset_version,
        near_duplicate_threshold=args.near_duplicate_threshold,
    )
    inv = build_inventory(records, dataset_version=args.dataset_version)
    text_output = render_inventory_text(inv)
    json_output = json.dumps(inv, ensure_ascii=False, indent=2)

    main_content = json_output if args.json else text_output
    notice_stream = (
        sys.stderr if (args.json and not args.output) else sys.stdout)
    if args.output:
        _atomic_write_bytes(
            args.output, (main_content + "\n").encode("utf-8"))
        print(f"出力しました: {args.output}", file=notice_stream)
    else:
        print(main_content)

    if args.json_output:
        _atomic_write_bytes(
            args.json_output, (json_output + "\n").encode("utf-8"))
        print(f"JSON出力しました: {args.json_output}", file=notice_stream)

    if args.drop_dir:
        try:
            fname = drop_filename("dataset-inventory")
            drop_file = write_drop_text(args.drop_dir, fname, text_output)
        except DropWriteError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 2
        print(f"muse-drop配置: {drop_file}", file=notice_stream)
    return 0


def _cmd_manifest(args):
    data_dir = Path(args.data_dir)
    if not (data_dir / "images").is_dir():
        print(
            f"エラー: images ディレクトリがありません: {data_dir / 'images'}",
            file=sys.stderr)
        return 2
    records = load_annotated_records(
        data_dir,
        assets_dir=args.assets_dir,
        dataset_version=args.dataset_version,
        near_duplicate_threshold=args.near_duplicate_threshold,
    )
    manifest = build_export_manifest(
        records,
        dataset_version=args.dataset_version,
        generated_at=args.generated_at,
        near_duplicate_threshold=args.near_duplicate_threshold,
    )
    out_path = Path(args.output)
    payload = (
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(out_path, payload)
    print(render_manifest_summary(manifest, out_path))
    return 0


def _cmd_drafts(args):
    try:
        summary = generate_drafts(
            args.data_dir,
            args.url,
            overwrite_drafts=args.overwrite_drafts,
            limit=args.limit,
            concurrency=args.concurrency,
            dry_run=args.dry_run,
            assets_dir=args.assets_dir,
            progress=not args.dry_run,
        )
    except (FileNotFoundError, TraceUnavailableError, ValueError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    summary_text = render_drafts_summary(summary)
    print(summary_text)
    if args.drop_dir and not args.dry_run:
        try:
            fname = drop_filename("dataset-drafts")
            drop_file = write_drop_text(args.drop_dir, fname, summary_text)
        except DropWriteError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 2
        print(f"muse-drop配置: {drop_file}")
    return 0


def _cmd_import_traces(args):
    try:
        summary = import_traces(
            args.traces,
            args.data_dir,
            enable_boxes=not args.no_boxes,
            enable_chart_type=not args.no_chart_type,
            dry_run=args.dry_run,
            assets_dir=args.assets_dir,
        )
    except (FileNotFoundError, OSError, trace_cache.TraceCacheError,
            ValueError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(render_import_traces_summary(summary))
    return 0


def _cmd_export(args):
    try:
        summary = export_colab_dataset(
            args.data_dir,
            args.output_dir,
            dataset_version=args.dataset_version,
            split_version=args.split_version,
            near_duplicate_threshold=args.near_duplicate_threshold,
            assets_dir=args.assets_dir,
            generated_at=args.generated_at,
            dry_run=args.dry_run,
        )
    except (FileExistsError, FileNotFoundError, OSError, ValueError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(render_export_summary(summary))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="教師データの棚卸し・split manifest書き出し・座標下書き生成ツール"
    )
    sub = parser.add_subparsers(dest="command")

    # inventory
    p_inv = sub.add_parser(
        "inventory",
        help="教師データの棚卸し集計を出力する（個人情報なし）")
    p_inv.add_argument(
        "--data-dir", default=_default_data_dir(),
        help="labeling データディレクトリ（既定: LABELING_DATA_DIR）")
    p_inv.add_argument(
        "--assets-dir", default=None,
        help="マスターデータディレクトリ")
    p_inv.add_argument(
        "--dataset-version", default=tuning_dataset.DATASET_VERSION,
        help="データセット版")
    p_inv.add_argument(
        "--near-duplicate-threshold", type=int,
        default=tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        help="近重複しきい値（既定: 6、-1で無効化）")
    p_inv.add_argument(
        "--json", action="store_true",
        help="標準出力／--output を JSON 形式で出す")
    p_inv.add_argument(
        "--output", default=None,
        help="出力先ファイルパス（未指定時は標準出力）")
    p_inv.add_argument(
        "--json-output", default=None,
        help="集計JSONを別ファイルにも保存する場合の出力先")
    p_inv.add_argument(
        "--drop-dir", default=None,
        help="集計テキストを muse-drop 形式で配置するディレクトリ")
    p_inv.set_defaults(func=_cmd_inventory)

    # manifest
    p_man = sub.add_parser(
        "manifest",
        help="座標有無とholdout注記付き split manifest を書き出す")
    p_man.add_argument(
        "--data-dir", default=_default_data_dir(),
        help="labeling データディレクトリ（既定: LABELING_DATA_DIR）")
    p_man.add_argument(
        "--assets-dir", default=None,
        help="マスターデータディレクトリ")
    p_man.add_argument(
        "--output", required=True,
        help="manifest JSON の出力先パス（必須）")
    p_man.add_argument(
        "--dataset-version", default=tuning_dataset.DATASET_VERSION,
        help="データセット版")
    p_man.add_argument(
        "--near-duplicate-threshold", type=int,
        default=tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        help="近重複しきい値（既定: 6、-1で無効化）")
    p_man.add_argument(
        "--generated-at", default=None,
        help="生成日時（ISO文字列。未指定なら決定的出力のため省略）")
    p_man.set_defaults(func=_cmd_manifest)

    # drafts
    p_dr = sub.add_parser(
        "drafts",
        help="完全一致画像の trace.regions から座標下書きを自動生成する")
    p_dr.add_argument(
        "--data-dir", default=_default_data_dir(),
        help="labeling データディレクトリ（既定: LABELING_DATA_DIR）")
    p_dr.add_argument(
        "--assets-dir", default=None,
        help="マスターデータディレクトリ")
    p_dr.add_argument(
        "--url", default=_default_result_calc_url(),
        help="result-calc /ocr のURL（既定: RESULT_CALC_URL）")
    p_dr.add_argument(
        "--limit", type=_positive_int, default=None,
        help="処理する未処理対象の上限件数")
    p_dr.add_argument(
        "--concurrency", type=int, choices=(1, 2, 3), default=1,
        help="並行送信数（1〜3、既定: 1）")
    p_dr.add_argument(
        "--overwrite-drafts", action="store_true",
        help="既存の .boxes-draft.json を上書きする（.boxes.json は常にスキップ）")
    p_dr.add_argument(
        "--dry-run", action="store_true",
        help="OCR送信・ファイル書き込みをせず対象件数だけ表示する")
    p_dr.add_argument(
        "--drop-dir", default=None,
        help="実行結果サマリを muse-drop 形式で配置するディレクトリ")
    p_dr.set_defaults(func=_cmd_drafts)

    # import-traces
    p_imp = sub.add_parser(
        "import-traces",
        help="夜間検証trace JSONL から座標下書きと譜面種別を自動入力する")
    p_imp.add_argument(
        "traces", nargs="+",
        help="検証trace JSONL パス（複数指定可）")
    p_imp.add_argument(
        "--data-dir", default=_default_data_dir(),
        help="labeling データディレクトリ（既定: LABELING_DATA_DIR）")
    p_imp.add_argument(
        "--assets-dir", default=None,
        help="マスターデータディレクトリ")
    p_imp.add_argument(
        "--dry-run", action="store_true",
        help="ファイル書き込みを行わず集計結果だけ表示する")
    p_imp.add_argument(
        "--no-boxes", action="store_true",
        help="座標下書きの自動生成を行わない")
    p_imp.add_argument(
        "--no-chart-type", action="store_true",
        help="譜面種別の自動入力を行わない")
    p_imp.add_argument(
        "--json", action="store_true",
        help="集計サマリを JSON 形式で出力する")
    p_imp.set_defaults(func=_cmd_import_traces)

    # export
    p_exp = sub.add_parser(
        "export",
        help="座標入力済み(.boxes.json)画像を Colab 学習データセットとして書き出す")
    p_exp.add_argument(
        "--data-dir", default=_default_data_dir(),
        help="labeling データディレクトリ（既定: LABELING_DATA_DIR）")
    p_exp.add_argument(
        "--assets-dir", default=None,
        help="マスターデータディレクトリ")
    p_exp.add_argument(
        "--output-dir", required=True,
        help="書き出し先親ディレクトリ（配下に <dataset-version>/ を新規作成）")
    p_exp.add_argument(
        "--dataset-version", default=tuning_dataset.DATASET_VERSION,
        help="書き出すデータセットの版数（出力サブディレクトリ名に使用）")
    p_exp.add_argument(
        "--split-version", default=None,
        help="split割当ハッシュの基準版数（既定: 既存manifestと同じ版数を維持）")
    p_exp.add_argument(
        "--near-duplicate-threshold", type=int,
        default=tuning_dataset.DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        help="近重複しきい値（既定: 6、-1で無効化）")
    p_exp.add_argument(
        "--generated-at", default=None,
        help="生成日時（ISO文字列。未指定時は現在時刻 JST）")
    p_exp.add_argument(
        "--dry-run", action="store_true",
        help="ディレクトリ作成・画像コピーをせず件数内訳だけ表示する")
    p_exp.add_argument(
        "--json", action="store_true",
        help="集計サマリを JSON 形式で出力する")
    p_exp.set_defaults(func=_cmd_export)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    if hasattr(args, "near_duplicate_threshold") and not (
            -1 <= args.near_duplicate_threshold <= 512):
        parser.error(
            "--near-duplicate-threshold は-1〜512で指定してください")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
