"""認識チューニング Phase 0 のデータセット固定とベースライン集計。

labeling-app の教師データ（images / discarded と各サイドカー）を読み取り
専用で走査し、再生成可能なマニフェストと保存済み予測のベースライン
レポートを作る。認識ロジックや教師データ自体は変更しない。

プライバシー:
- Discord のユーザーID・メッセージID・チャンネルID、プレイヤー名、
  名前切り抜きは出力しない。
- バックフィル画像のファイル名にはメッセージIDと添付IDが含まれるため、
  relative_path の長い数字列は "redacted" に置き換える。実ファイルは
  sha256 / image_id で照合する。

分割:
- 完全重複（SHA-256）と知覚ハッシュの近重複を同じグループにし、
  グループ単位で dev / validation / test のどれか1つに割り当てる。
- 割当はグループIDと層（時期・アスペクト比・画面種別・取得元）の
  ハッシュ値による決定的な分位点方式（60% / 20% / 20%）。
  新規画像が増えても既存グループの割当は原則として変わらず、
  各層でも期待値として同じ比率になる。ただし小さい層では
  実際の比率がずれる近似方式である。
"""
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import label_format
from evaluation import COUNT_KEYS, IMAGE_EXTS, evaluate_pairs

DATASET_VERSION = "phase0-2026-12-23.1"
DEFAULT_RECENT_DAYS = 180
DEFAULT_NEAR_DUPLICATE_THRESHOLD = 24  # 512bit 知覚ハッシュのハミング距離
SPLITS = ("dev", "validation", "test")

_LONG_DIGITS_RE = re.compile(r"\d{8,}")
_BACKFILL_NAME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{3})Z-")
_SAFE_SOURCE_RE = re.compile(r"[^a-z0-9_-]+")


def parse_datetime(value):
    """ISO文字列・epoch秒/ミリ秒を aware datetime (UTC) にする。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 10_000_000_000 else value
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_datetime(value):
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _load_json(path):
    """(data, status) を返す。status は ok / missing / invalid。"""
    if not path.is_file():
        return None, "missing"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), "ok"
    except (OSError, ValueError):
        return None, "invalid"


def _image_info(data, suffix):
    """寸法・形式・256bit dHash を返す。読めない画像は寸法 None。"""
    info = {
        "width": None,
        "height": None,
        "aspect_ratio": None,
        "format": suffix.lstrip(".").lower().replace("jpeg", "jpg"),
        "perceptual_hash": None,
        "image_readable": False,
    }
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            width, height = image.size
            info["width"] = width
            info["height"] = height
            info["aspect_ratio"] = round(width / height, 6) if height else None
            if image.format:
                info["format"] = image.format.lower().replace("jpeg", "jpg")
            # 横方向の明暗勾配（dHash 256bit）と平均との大小
            # （aHash 256bit）を連結する。片方だけでは縦方向だけが
            # 違う画面や、全体の明暗配置が違う画面を分けにくいため。
            gray = image.convert("L")
            gradient = gray.resize((17, 16), Image.BILINEAR)
            pixels = list(gradient.tobytes())
            bits = 0
            for y in range(16):
                row = pixels[y * 17:(y + 1) * 17]
                for x in range(16):
                    bits = (bits << 1) | int(row[x] > row[x + 1])
            average_pixels = list(
                gray.resize((16, 16), Image.BILINEAR).tobytes())
            average = sum(average_pixels) / len(average_pixels)
            for value in average_pixels:
                bits = (bits << 1) | int(value > average)
            info["perceptual_hash"] = f"{bits:0128x}"
            info["image_readable"] = True
    except Exception:
        pass
    return info


def aspect_bucket(aspect_ratio):
    if aspect_ratio is None:
        return "unknown"
    if aspect_ratio < 0.9:
        return "portrait"
    if aspect_ratio < 1.2:
        return "squareish"
    if aspect_ratio < 1.6:
        return "landscape"
    if aspect_ratio < 1.9:
        return "wide_16_9"
    return "ultrawide"


def resolution_bucket(width, height):
    if not width or not height:
        return "unknown"
    megapixels = width * height / 1_000_000
    if megapixels < 1:
        return "under_1mp"
    if megapixels < 2:
        return "1_to_2mp"
    if megapixels < 4:
        return "2_to_4mp"
    return "4mp_or_more"


def era_bucket(posted_at):
    return str(posted_at.year) if posted_at else "unknown"


def _redacted_relative_path(prefix, name):
    return f"{prefix}/{_LONG_DIGITS_RE.sub('redacted', name)}"


def _metadata_dicts(prediction, embedded_prediction):
    """付帯情報（backfill / discord）の候補を優先順に返す。"""
    out = []
    for candidate in (prediction, embedded_prediction):
        if isinstance(candidate, dict):
            out.append(candidate)
    return out


def _posted_at(name, source_kind, metadata):
    for item in metadata:
        backfill = item.get("backfill")
        if isinstance(backfill, dict):
            parsed = parse_datetime(
                backfill.get("postedAt") or backfill.get("posted_at"))
            if parsed:
                return parsed
        discord = item.get("discord")
        if isinstance(discord, dict):
            parsed = parse_datetime(discord.get("posted_at"))
            if parsed:
                return parsed
        parsed = parse_datetime(item.get("posted_at"))
        if parsed:
            return parsed
    # バックフィルのファイル名先頭は投稿日時。ID部分は使わない。
    if source_kind.startswith("backfill"):
        match = _BACKFILL_NAME_RE.match(name)
        if match:
            date, hour, minute, second, millis = match.groups()
            return parse_datetime(
                f"{date}T{hour}:{minute}:{second}.{millis}Z")
    return None


def _source_kind(supplied, metadata):
    if supplied:
        return supplied
    for item in metadata:
        if isinstance(item.get("backfill"), dict):
            return "backfill"
    for item in metadata:
        if isinstance(item.get("discord"), dict):
            return "live"
    return "unknown"


def _screen_type(metadata, label, prediction):
    for item in metadata:
        discord = item.get("discord")
        fmt = str(discord.get("format") or "") if isinstance(
            discord, dict) else ""
        if fmt.startswith("medley"):
            return "medley"
        if fmt.startswith("team"):
            return "multi"
        if fmt.startswith("single"):
            return "single"
    players = label.get("players") if isinstance(label, dict) else None
    if isinstance(players, list) and players:
        return "multi" if len(players) > 1 else "single"
    results = prediction.get("results") if isinstance(
        prediction, dict) else None
    if isinstance(results, list) and results:
        rows = [r for r in results if isinstance(r, dict)]
        if len(rows) > 1:
            return "multi"
        if len(rows) == 1 and not rows[0].get("error"):
            return "single"
    return "unknown"


def _valid_label(label):
    """評価に使えるラベル形か。曲名なし・人数不正・判定数不正は不可。"""
    if not isinstance(label, dict):
        return False
    title = label.get("song_title")
    if not isinstance(title, str) or not title.strip():
        return False
    players = label.get("players")
    if not isinstance(players, list) or not (1 <= len(players) <= 5):
        return False
    for row in players:
        if not isinstance(row, dict):
            return False
        for key in COUNT_KEYS:
            value = row.get(key)
            if isinstance(value, bool) or not isinstance(value, int):
                return False
            if value < 0:
                return False
    return True


def _explicit_exclusion(raw_label, prediction):
    """明示フィールドから対象外理由を返す。推測では対象外にしない。"""
    for item in (raw_label, prediction):
        if not isinstance(item, dict):
            continue
        if item.get("not_result") is True:
            return "not_result"
        if item.get("overseas") is True:
            return "overseas"
        if item.get("ap_screen") is True:
            return "ap_screen"
        if item.get("excluded") is True:
            return "excluded"
        screen = str(item.get("screen_type") or "").strip().lower()
        if screen in ("overseas", "ap", "ap_screen", "not_result"):
            return screen
        reason = item.get("exclusion_reason")
        if isinstance(reason, str) and reason.strip():
            normalized = _SAFE_SOURCE_RE.sub(
                "_", reason.strip().lower()).strip("_")
            return normalized[:64] or "excluded"
    return None


def _label_quality(raw_label, label_status, exclusion_reason):
    """A/B/C/X 区分。A は明示的な確認済み情報がある場合だけ。"""
    if exclusion_reason or label_status == "invalid":
        return "X"
    if label_status != "labeled":
        return None
    if not isinstance(raw_label, dict):
        return "X"
    explicit = str(raw_label.get("label_quality") or "").strip().upper()
    if explicit == "X":
        return "X"
    verified = (
        raw_label.get("verified") is True
        or raw_label.get("owner_verified") is True
        or raw_label.get("double_checked") is True
        or raw_label.get("reviewed_by_owner") is True
        or str(raw_label.get("verification_status") or "").strip().lower()
        in ("verified", "owner-verified", "owner_verified",
            "double-checked", "double_checked")
        or explicit == "A"
    )
    if verified:
        return "A"
    source = str(raw_label.get("source") or "").strip().lower()
    if explicit == "C" or source in (
            "ocr-confirmed", "ocr_confirmed", "prediction-confirmed",
            "prediction_confirmed"):
        return "C"
    # manual / community / 旧形式で source 無しは通常入力として B。
    # labeled_by がオーナーかどうかでは A にしない。
    return "B"


def _label_source(raw_label, label_status):
    if label_status != "labeled" or not isinstance(raw_label, dict):
        return None
    source = str(raw_label.get("source") or "").strip().lower()
    if source in ("manual", "community"):
        return source
    if source in ("ocr-confirmed", "ocr_confirmed",
                  "prediction-confirmed", "prediction_confirmed"):
        return "ocr-confirmed"
    return "unknown"


def _prediction_status(prediction, sidecar_status):
    if sidecar_status == "invalid" and prediction is None:
        return "invalid"
    if not isinstance(prediction, dict):
        return "missing"
    results = prediction.get("results")
    if not isinstance(results, list) or not results:
        return "empty_results"
    if any(isinstance(r, dict) and r.get("error") for r in results):
        return "error_rows"
    return "present"


def _scan_directory(images_dir, prefix, supplied_source, total_notes_map,
                    master_titles, not_result_names, source_priority):
    records = []
    if not images_dir.is_dir():
        return records
    for path in sorted(images_dir.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
            continue
        data = path.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()
        info = _image_info(data, path.suffix)
        raw_label, label_file_status = _load_json(
            images_dir / (path.name + ".json"))
        sidecar_prediction, prediction_file_status = _load_json(
            images_dir / (path.name + ".ocr.json"))

        embedded_prediction = (
            raw_label.get("prediction")
            if isinstance(raw_label, dict) else None)
        # 予測の選択は既存 evaluation.load_pairs と揃える:
        # ラベル内 prediction を優先し、無ければ .ocr.json を使う。
        raw_prediction = (
            embedded_prediction if embedded_prediction is not None
            else sidecar_prediction)
        label = (
            label_format.normalize_label(raw_label, total_notes_map)
            if isinstance(raw_label, dict) else None)
        prediction = (
            label_format.normalize_prediction(
                raw_prediction, total_notes_map)
            if isinstance(raw_prediction, dict) else None)

        if label_file_status == "missing":
            label_status = "unlabeled"
        elif label_file_status == "invalid" or not _valid_label(label):
            label_status = "invalid"
        else:
            label_status = "labeled"

        exclusion_reason = None
        if prefix == "discarded":
            exclusion_reason = "discarded"
        elif path.name in not_result_names:
            exclusion_reason = "not_result_reported"
        elif label_status == "invalid":
            exclusion_reason = "invalid_label"
        else:
            exclusion_reason = _explicit_exclusion(
                raw_label, raw_prediction)

        metadata = _metadata_dicts(sidecar_prediction, embedded_prediction)
        source_kind = _source_kind(supplied_source, metadata)
        posted_at = _posted_at(path.name, source_kind, metadata)
        title = label.get("song_title") if isinstance(label, dict) else None
        players = label.get("players") if isinstance(label, dict) else None
        record = {
            "dataset_version": DATASET_VERSION,
            "image_id": f"sha256:{sha256}",
            "relative_path": _redacted_relative_path(prefix, path.name),
            "sha256": sha256,
            "perceptual_hash": info["perceptual_hash"],
            "group_id": None,
            "group_size": 1,
            "source_kind": source_kind,
            "posted_at": format_datetime(posted_at),
            "width": info["width"],
            "height": info["height"],
            "aspect_ratio": info["aspect_ratio"],
            "aspect_bucket": aspect_bucket(info["aspect_ratio"]),
            "resolution_bucket": resolution_bucket(
                info["width"], info["height"]),
            "era_bucket": era_bucket(posted_at),
            "format": info["format"],
            "bytes": len(data),
            "image_readable": info["image_readable"],
            "screen_type": _screen_type(metadata, label, prediction),
            "player_count_truth": (
                len(players) if isinstance(players, list) else None),
            "label_status": label_status,
            "label_source": _label_source(raw_label, label_status),
            "label_quality": _label_quality(
                raw_label, label_status, exclusion_reason),
            "split": None,
            "exclusion_reason": exclusion_reason,
            "master_title_present": (
                title in master_titles
                if master_titles is not None and isinstance(title, str)
                and title.strip() else None),
            "prediction_status": _prediction_status(
                prediction, prediction_file_status),
            "evaluation_representative": False,
            "primary_evaluation": False,
            "_posted_at_dt": posted_at,
            "_label": label if label_status == "labeled" else None,
            "_prediction": prediction,
            "_source_priority": source_priority,
            "_label_conflict": False,
            "_label_or_master_mismatch": False,
        }
        records.append(record)
    return records


def scan_records(data_dir, extra_image_dirs=(), total_notes_map=None,
                 master_titles=None):
    """教師データを走査する。extra_image_dirs は (source_kind, path)。"""
    data_dir = Path(data_dir)
    not_result, _status = _load_json(data_dir / "not-result.json")
    not_result_names = set(not_result) if isinstance(not_result, dict) else set()
    records = []
    records.extend(_scan_directory(
        data_dir / "images", "images", None, total_notes_map,
        master_titles, not_result_names, 0))
    records.extend(_scan_directory(
        data_dir / "discarded", "discarded", None, total_notes_map,
        master_titles, set(), 2))
    for index, (source_kind, path) in enumerate(extra_image_dirs):
        safe_source = _SAFE_SOURCE_RE.sub(
            "-", str(source_kind).strip().lower()).strip("-") or "extra"
        records.extend(_scan_directory(
            Path(path), safe_source, safe_source, total_notes_map,
            master_titles, set(), 1 + index))
    return records


class _UnionFind:
    def __init__(self, size):
        self.parent = list(range(size))

    def find(self, item):
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left, right):
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            self.parent[max(left_root, right_root)] = min(
                left_root, right_root)


def assign_groups(records, near_duplicate_threshold=
                  DEFAULT_NEAR_DUPLICATE_THRESHOLD):
    """完全重複と知覚ハッシュ近重複をグループ化する。"""
    union_find = _UnionFind(len(records))
    by_sha = defaultdict(list)
    for index, record in enumerate(records):
        by_sha[record["sha256"]].append(index)
    for indexes in by_sha.values():
        for index in indexes[1:]:
            union_find.union(indexes[0], index)

    # 512bit を 16bit x 32 ブロックに分ける。距離が閾値以下なら
    # 少なくとも (32 - threshold) ブロックは完全一致するので、
    # 全ペア比較を避けて候補だけを比べられる。
    if near_duplicate_threshold >= 0:
        buckets = defaultdict(list)
        hashes = []
        for index, record in enumerate(records):
            value = record.get("perceptual_hash")
            if not value:
                hashes.append(None)
                continue
            number = int(value, 16)
            hashes.append(number)
            for block in range(32):
                block_value = (number >> (block * 16)) & 0xFFFF
                buckets[(block, block_value)].append(index)
        compared = set()
        candidate_pairs = []
        if near_duplicate_threshold >= 32:
            # ブロック一致による候補抽出が保証できない範囲では全ペアを見る。
            hashed = [i for i, value in enumerate(hashes)
                      if value is not None]
            candidate_pairs = [
                (hashed[pos], hashed[right])
                for pos in range(len(hashed))
                for right in range(pos + 1, len(hashed))
            ]
        else:
            for indexes in buckets.values():
                if len(indexes) < 2:
                    continue
                for pos, left in enumerate(indexes):
                    for right in indexes[pos + 1:]:
                        candidate_pairs.append((left, right))
        for left, right in candidate_pairs:
            pair = (min(left, right), max(left, right))
            if pair in compared:
                continue
            compared.add(pair)
            distance = (hashes[left] ^ hashes[right]).bit_count()
            if distance <= near_duplicate_threshold:
                union_find.union(left, right)

    groups = defaultdict(list)
    for index in range(len(records)):
        groups[union_find.find(index)].append(index)
    for indexes in groups.values():
        # 最小 sha256 を代表にする。新規メンバーが増えても、
        # それより小さいハッシュが来ない限り group_id は変わらない。
        representative = min(records[i]["sha256"] for i in indexes)
        group_id = f"group:{representative}"
        for index in indexes:
            records[index]["group_id"] = group_id
            records[index]["group_size"] = len(indexes)
    _mark_label_conflicts(records)
    return records


def _label_signature(label):
    if not isinstance(label, dict):
        return None
    return json.dumps({
        "song_title": label.get("song_title"),
        "players": label.get("players"),
    }, ensure_ascii=False, sort_keys=True)


def _mark_label_conflicts(records):
    by_group = defaultdict(list)
    for record in records:
        if record["label_status"] == "labeled":
            by_group[record["group_id"]].append(record)
    for group_records in by_group.values():
        signatures = {
            _label_signature(r["_label"]) for r in group_records}
        if len(signatures) > 1:
            for record in group_records:
                record["_label_conflict"] = True


def _majority(values):
    counts = Counter(values)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def assign_splits(records, dataset_version=DATASET_VERSION):
    """グループ単位で決定的に dev / validation / test へ割り当てる。"""
    groups = defaultdict(list)
    for record in records:
        groups[record["group_id"]].append(record)
    for group_id, group_records in groups.items():
        stratum = "|".join([
            _majority([r["era_bucket"] for r in group_records]),
            _majority([r["aspect_bucket"] for r in group_records]),
            _majority([r["screen_type"] for r in group_records]),
            _majority([r["source_kind"] for r in group_records]),
        ])
        digest = hashlib.sha256(
            f"{dataset_version}|{stratum}|{group_id}".encode()).digest()
        quantile = int.from_bytes(digest[:8], "big") / 2**64
        split = "dev" if quantile < 0.6 else (
            "validation" if quantile < 0.8 else "test")
        for record in group_records:
            record["dataset_version"] = dataset_version
            record["split"] = split
    return records


def _mark_master_mismatch(records, total_notes_map):
    if not total_notes_map:
        return
    for record in records:
        label = record.get("_label")
        if not isinstance(label, dict):
            continue
        title = label.get("song_title")
        difficulties = total_notes_map.get(title)
        if not difficulties:
            continue
        for row in label.get("players") or []:
            total = sum(row.get(key) or 0 for key in COUNT_KEYS)
            if total <= 0:
                continue
            difficulty = row.get("difficulty")
            if difficulty:
                if difficulties.get(difficulty) != total:
                    record["_label_or_master_mismatch"] = True
            elif total not in difficulties.values():
                record["_label_or_master_mismatch"] = True


def select_evaluation_representatives(records):
    """重複グループから評価代表を1件だけ選ぶ。

    優先順位は品質 A > B > C、予測あり、labeling/images 側、
    投稿日時が古い順、相対パス順。C は代表にはなれるが
    primary には入れない。
    """
    quality_rank = {"A": 0, "B": 1, "C": 2}
    by_group = defaultdict(list)
    for record in records:
        record["evaluation_representative"] = False
        record["primary_evaluation"] = False
        if (record["label_status"] == "labeled"
                and record["label_quality"] in quality_rank
                and not record["exclusion_reason"]):
            by_group[record["group_id"]].append(record)
    representatives = []
    for group_records in by_group.values():
        selected = sorted(group_records, key=lambda r: (
            quality_rank[r["label_quality"]],
            0 if isinstance(r.get("_prediction"), dict) else 1,
            r["_source_priority"],
            r["_posted_at_dt"] is None,
            r["_posted_at_dt"],
            r["relative_path"],
            r["image_id"],
        ))[0]
        selected["evaluation_representative"] = True
        selected["primary_evaluation"] = selected["label_quality"] in (
            "A", "B")
        representatives.append(selected)
    return sorted(representatives, key=lambda r: r["image_id"])


def _failure_tags(record, detail):
    tags = set()
    if record["group_size"] > 1:
        tags.add("duplicate_group_member")
    if record.get("_label_conflict"):
        tags.add("label_conflict_suspected")
    if record.get("_label_or_master_mismatch"):
        tags.add("label_or_master_mismatch")
    if record.get("master_title_present") is False:
        tags.add("master_title_absent")
    if not record.get("image_readable"):
        tags.add("image_unreadable")

    prediction = record.get("_prediction")
    if not isinstance(prediction, dict):
        tags.add("no_prediction")
        return tags
    results = prediction.get("results")
    if not isinstance(results, list) or not results:
        tags.add("no_result")
    elif any(isinstance(r, dict) and r.get("error") for r in results):
        tags.add("prediction_error_row")

    if detail is None:
        return tags
    if not detail["title"]["ok"]:
        tags.add(
            "title_null" if detail["title"]["pred"] is None
            else "title_wrong")
    for player in detail["difficulty"]["players"]:
        if player["ok"] is False:
            tags.add(
                "difficulty_null" if player["pred"] is None
                else "difficulty_wrong")
    truth_count = record.get("player_count_truth") or 0
    pred_rows = [
        r for r in results if isinstance(r, dict)
    ] if isinstance(results, list) else []
    if len(pred_rows) != truth_count:
        tags.add("player_count_mismatch")
    if detail["player_diffs"] or detail["extra_pred_players"]:
        tags.add("counts_mismatch")
    if not detail["full_match"] and not tags:
        tags.add("full_mismatch_other")
    return tags


def summarize_records(records):
    """代表レコード群を既存 evaluation.evaluate_pairs で集計する。"""
    pairs = [{
        "image": record["image_id"],
        "label": record["_label"],
        "prediction": record.get("_prediction"),
    } for record in records]
    metrics = evaluate_pairs(pairs)
    details = {d["image"]: d for d in metrics["details"]}
    failure_tags = Counter()
    failures = []
    for record in records:
        detail = details.get(record["image_id"])
        tags = _failure_tags(record, detail)
        failure_tags.update(tags)
        if tags or (detail is not None and not detail["full_match"]):
            failures.append({
                "image_id": record["image_id"],
                "split": record["split"],
                "label_quality": record["label_quality"],
                "full_match": bool(detail and detail["full_match"]),
                "tags": sorted(tags),
            })

    title = metrics["title"]
    difficulty = metrics["difficulty"]
    return {
        "images": len(records),
        "evaluated": metrics["evaluated"],
        "without_prediction": metrics["without_prediction"],
        "full_match": metrics["images_full_match"],
        "title": {
            "match": title["match"],
            "null": title["null_predictions"],
            "wrong": title["total"] - title["match"]
            - title["null_predictions"],
            "total": title["total"],
            "rate": title["rate"],
        },
        "difficulty": {
            "match": difficulty["match"],
            "null": difficulty["null_predictions"],
            "wrong": difficulty["total"] - difficulty["match"]
            - difficulty["null_predictions"],
            "total": difficulty["total"],
            "rate": difficulty["rate"],
            "unknown_truth": difficulty["unknown_truth"],
            "coverage": difficulty["coverage"],
        },
        "counts": metrics["counts"],
        "player_rows": metrics["player_rows"],
        "failure_tags": dict(sorted(failure_tags.items())),
        "_failures": failures,
    }


def _public_summary(summary):
    return {k: v for k, v in summary.items() if not k.startswith("_")}


def _grouped_summaries(records, key_name):
    groups = defaultdict(list)
    for record in records:
        groups[str(record.get(key_name) or "unknown")].append(record)
    return {
        key: _public_summary(summarize_records(groups[key]))
        for key in sorted(groups)
    }


def build_manifest(records, dataset_version=DATASET_VERSION,
                   generated_at=None):
    public_records = []
    for record in sorted(records, key=lambda r: (
            r["image_id"], r["relative_path"])):
        public_records.append({
            key: value for key, value in record.items()
            if not key.startswith("_")
        })
    return {
        "dataset_version": dataset_version,
        "generated_at": generated_at,
        "record_count": len(public_records),
        "group_count": len({r["group_id"] for r in records}),
        "split_counts": dict(sorted(Counter(
            r["split"] for r in records).items())),
        "label_quality_counts": dict(sorted(Counter(
            r["label_quality"] or "unlabeled" for r in records).items())),
        "records": public_records,
    }


def build_report(records, manifest, recent_days=DEFAULT_RECENT_DAYS,
                 reference_date=None, generated_at=None):
    representatives = [
        r for r in records if r["evaluation_representative"]]
    primary = [r for r in representatives if r["primary_evaluation"]]
    confirmed = [r for r in representatives
                 if r["label_quality"] == "C"]

    if reference_date is None:
        posted = [r["_posted_at_dt"] for r in primary
                  if r["_posted_at_dt"] is not None]
        reference = max(posted) if posted else None
    else:
        reference = parse_datetime(reference_date)
    if reference is not None:
        recent_start = reference - timedelta(days=recent_days)
        recent = [
            r for r in primary
            if r["_posted_at_dt"] is not None
            and recent_start <= r["_posted_at_dt"] <= reference
        ]
    else:
        recent = []
    recent_ids = {id(r) for r in recent}
    older_or_unknown = [r for r in primary if id(r) not in recent_ids]

    overall_summary = summarize_records(primary)
    dimensions = {
        "split": _grouped_summaries(primary, "split"),
        "era": _grouped_summaries(primary, "era_bucket"),
        "aspect": _grouped_summaries(primary, "aspect_bucket"),
        "resolution": _grouped_summaries(primary, "resolution_bucket"),
        "format": _grouped_summaries(primary, "format"),
        "screen_type": _grouped_summaries(primary, "screen_type"),
        "source_kind": _grouped_summaries(primary, "source_kind"),
        "master_title": _grouped_summaries(
            [{**r, "_master_key": (
                "present" if r["master_title_present"] is True else
                "absent" if r["master_title_present"] is False else
                "unknown")} for r in primary], "_master_key"),
    }
    quality_summaries = {}
    for quality in ("A", "B", "C"):
        quality_records = [
            r for r in representatives if r["label_quality"] == quality]
        quality_summaries[quality] = _public_summary(
            summarize_records(quality_records))

    inventory = {
        "scanned_images": len(records),
        "groups": manifest["group_count"],
        "duplicate_groups": len({
            r["group_id"] for r in records if r["group_size"] > 1}),
        "duplicate_group_images": sum(
            1 for r in records if r["group_size"] > 1),
        "label_status": dict(sorted(Counter(
            r["label_status"] for r in records).items())),
        "label_quality_records": manifest["label_quality_counts"],
        "exclusion_reason": dict(sorted(Counter(
            r["exclusion_reason"] or "none" for r in records).items())),
        "split_all_records": manifest["split_counts"],
        "evaluation_representatives": len(representatives),
        "primary_evaluation_images": len(primary),
        "prediction_confirmed_representatives": len(confirmed),
        "duplicate_eligible_records_excluded": sum(
            1 for r in records
            if r["label_status"] == "labeled"
            and r["label_quality"] in ("A", "B", "C")
            and not r["exclusion_reason"]
            and not r["evaluation_representative"]),
    }

    checks = []

    def check(name, expected, actual):
        checks.append({
            "name": name,
            "expected": expected,
            "actual": actual,
            "ok": expected == actual,
        })

    check("manifest_record_count", len(records), manifest["record_count"])
    check("label_status_total", len(records),
          sum(inventory["label_status"].values()))
    check("label_quality_total", len(records),
          sum(inventory["label_quality_records"].values()))
    check("split_all_records_total", len(records),
          sum(inventory["split_all_records"].values()))
    check("representative_quality_total", len(representatives),
          sum(quality_summaries[q]["images"] for q in ("A", "B", "C")))
    check("primary_plus_confirmed", len(representatives),
          len(primary) + len(confirmed))
    check("recent_plus_older_or_unknown", len(primary),
          len(recent) + len(older_or_unknown))
    check("overall_evaluated_plus_without_prediction", len(primary),
          overall_summary["evaluated"]
          + overall_summary["without_prediction"])
    for dimension, summaries in dimensions.items():
        check(f"{dimension}_slice_total", len(primary),
              sum(s["images"] for s in summaries.values()))

    return {
        "dataset_version": manifest["dataset_version"],
        "generated_at": generated_at,
        "parameters": {
            "recent_days": recent_days,
            "reference_date": format_datetime(reference),
            "primary_label_qualities": ["A", "B"],
            "prediction_confirmed_quality": "C (separate)",
        },
        "inventory": inventory,
        "headline": {
            "overall_archive": _public_summary(overall_summary),
            "recent": _public_summary(summarize_records(recent)),
            "older_or_unknown": _public_summary(
                summarize_records(older_or_unknown)),
        },
        "label_quality": quality_summaries,
        "slices": dimensions,
        "failure_tags": overall_summary["failure_tags"],
        "failures": overall_summary["_failures"],
        "reconciliation": checks,
    }


def _pct(rate):
    return "n/a" if rate is None else f"{rate * 100:.1f}%"


def _summary_row(name, summary):
    full = summary["full_match"]
    title = summary["title"]
    difficulty = summary["difficulty"]
    rows = summary["player_rows"]
    safe_name = str(name).replace("|", "\\|")
    return (
        f"| {safe_name} | {summary['images']} | {summary['evaluated']} | "
        f"{full['match']}/{full['total']} ({_pct(full['rate'])}) | "
        f"{title['match']}/{title['null']}/{title['wrong']} | "
        f"{difficulty['match']}/{difficulty['null']}/"
        f"{difficulty['wrong']} | "
        f"{rows['match']}/{rows['total']} ({_pct(rows['rate'])}) | "
        f"{summary['without_prediction']} |"
    )


_SUMMARY_HEADER = (
    "| 区分 | 対象 | 評価 | 完全一致 | 曲名 正解/null/誤 | "
    "難易度 正解/null/誤 | 判定行完全一致 | 予測なし |\n"
    "|---|---:|---:|---:|---:|---:|---:|---:|"
)


def render_markdown(report):
    params = report["parameters"]
    inventory = report["inventory"]
    lines = [
        "# NENELoBo 認識チューニング Phase 0 ベースライン",
        "",
        f"- データセット版: `{report['dataset_version']}`",
        f"- 生成日時: {report['generated_at'] or '（決定的出力のため省略）'}",
        f"- 直近期間: {params['recent_days']}日"
        f"（基準日時: {params['reference_date'] or '不明'}）",
        "- 主評価: ラベル品質 A/B の重複グループ代表。"
        "C（予測確定）は別集計、X（対象外）は評価しない。",
        "",
        "## 件数",
        "",
        f"- 走査画像: {inventory['scanned_images']}件 / "
        f"グループ: {inventory['groups']}件",
        f"- 重複グループ: {inventory['duplicate_groups']}件"
        f"（画像 {inventory['duplicate_group_images']}件）",
        f"- 主評価対象: {inventory['primary_evaluation_images']}件",
        "- 予測確定（C）の代表: "
        f"{inventory['prediction_confirmed_representatives']}件",
        "- 重複のため評価代表から外した適格レコード: "
        f"{inventory['duplicate_eligible_records_excluded']}件",
        f"- ラベル状態: {json.dumps(inventory['label_status'], ensure_ascii=False, sort_keys=True)}",
        f"- ラベル品質（全レコード）: {json.dumps(inventory['label_quality_records'], ensure_ascii=False, sort_keys=True)}",
        f"- 対象外理由: {json.dumps(inventory['exclusion_reason'], ensure_ascii=False, sort_keys=True)}",
        f"- 分割（全レコード）: {json.dumps(inventory['split_all_records'], ensure_ascii=False, sort_keys=True)}",
        "",
        "## 全体・アーカイブ／直近",
        "",
        _SUMMARY_HEADER,
        _summary_row("全体・アーカイブ", report["headline"]["overall_archive"]),
        _summary_row("直近", report["headline"]["recent"]),
        _summary_row("それ以前・日時不明",
                     report["headline"]["older_or_unknown"]),
        "",
        "## ラベル品質別（重複グループ代表）",
        "",
        _SUMMARY_HEADER,
    ]
    for quality in ("A", "B", "C"):
        lines.append(_summary_row(
            quality, report["label_quality"][quality]))

    dimension_titles = {
        "split": "分割別",
        "era": "時期別",
        "aspect": "アスペクト比別",
        "resolution": "解像度帯別",
        "format": "形式別",
        "screen_type": "画面種別",
        "source_kind": "取得元別",
        "master_title": "マスターデータ有無別",
    }
    for dimension, title in dimension_titles.items():
        lines.extend(["", f"## {title}（主評価）", "", _SUMMARY_HEADER])
        summaries = report["slices"][dimension]
        if summaries:
            for key in sorted(summaries):
                lines.append(_summary_row(key, summaries[key]))
        else:
            lines.append("| （対象なし） | 0 | 0 | 0/0 (n/a) | 0/0/0 | "
                         "0/0/0 | 0/0 (n/a) | 0 |")

    lines.extend(["", "## 失敗分類（主評価、複数タグ可）", ""])
    if report["failure_tags"]:
        lines.extend(["| タグ | 件数 |", "|---|---:|"])
        for tag, count in sorted(report["failure_tags"].items()):
            lines.append(f"| `{tag}` | {count} |")
    else:
        lines.append("失敗タグはありません。")

    lines.extend([
        "",
        "## 件数照合",
        "",
        "| チェック | 期待値 | 実測値 | 結果 |",
        "|---|---:|---:|---|",
    ])
    for check in report["reconciliation"]:
        lines.append(
            f"| `{check['name']}` | {check['expected']} | "
            f"{check['actual']} | {'OK' if check['ok'] else 'NG'} |")

    lines.extend([
        "",
        "## 注意",
        "",
        "- 保存済み予測との突き合わせであり、現在の認識コードでの"
        "リプレイ結果ではない。",
        "- 段階別トレースが必要な失敗分類（ジャケット誤判定、"
        "切り抜きずれ等）は Phase 1 以降で扱う。",
        "- 分割はグループ単位の決定的な近似層別であり、小さい層では"
        "60% / 20% / 20% からずれることがある。",
        "- Discord ID、プレイヤー名、名前切り抜きは含めていない。"
        "画像は image_id（SHA-256）で照合する。",
        "",
    ])
    return "\n".join(lines)


def build_outputs(data_dir, extra_image_dirs=(), total_notes_map=None,
                  master_titles=None, dataset_version=DATASET_VERSION,
                  recent_days=DEFAULT_RECENT_DAYS, reference_date=None,
                  generated_at=None,
                  near_duplicate_threshold=
                  DEFAULT_NEAR_DUPLICATE_THRESHOLD):
    records = scan_records(
        data_dir, extra_image_dirs=extra_image_dirs,
        total_notes_map=total_notes_map, master_titles=master_titles)
    assign_groups(records, near_duplicate_threshold)
    assign_splits(records, dataset_version)
    _mark_master_mismatch(records, total_notes_map)
    select_evaluation_representatives(records)
    manifest = build_manifest(records, dataset_version, generated_at)
    report = build_report(
        records, manifest, recent_days=recent_days,
        reference_date=reference_date, generated_at=generated_at)
    return manifest, report


def write_outputs(output_dir, manifest, report):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "manifest": output_dir / "manifest.json",
        "report_json": output_dir / "baseline-report.json",
        "report_markdown": output_dir / "baseline-report.md",
    }
    paths["manifest"].write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n", encoding="utf-8")
    paths["report_json"].write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n", encoding="utf-8")
    paths["report_markdown"].write_text(
        render_markdown(report), encoding="utf-8")
    return paths
