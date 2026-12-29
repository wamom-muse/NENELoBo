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
- 近重複は推移的な鎖状結合を避けるため、候補グループの既存メンバー
  全員と閾値以下（完全連結）で、アスペクト比・人数・ラベル署名も
  矛盾しない場合だけ結合する。リザルト画面は静的UIが大半を占める
  ため、既定閾値は512bit中6bitと保守的にする。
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

DATASET_VERSION = "phase0-2026-12-23.2"
REPORT_FORMAT_VERSION = 2
DEFAULT_RECENT_DAYS = 180
DEFAULT_NEAR_DUPLICATE_THRESHOLD = 6  # 512bit 知覚ハッシュのハミング距離
# 同一画像の再圧縮・リサイズ・軽いノイズは合成検証で距離0〜1程度に
# 収まった。一方、静的UIが大半のリザルト画面では別プレイでも距離が
# 小さくなりやすいため、24bitのような緩い閾値は使わない。
NEAR_DUPLICATE_ASPECT_TOLERANCE = 0.03
NEAR_DUPLICATE_MAX_UNIQUE_SHA = 25
SPLITS = ("dev", "validation", "test")
SLICE_DIMENSIONS = (
    "split", "era", "aspect", "resolution", "format", "screen_type",
    "source_kind", "master_title",
)
_DIMENSION_FIELDS = {
    "split": "split",
    "era": "era_bucket",
    "aspect": "aspect_bucket",
    "resolution": "resolution_bucket",
    "format": "format",
    "screen_type": "screen_type",
    "source_kind": "source_kind",
}
_DIMENSION_VALUE_ORDERS = {
    "split": SPLITS,
    "aspect": (
        "portrait", "squareish", "landscape", "wide_16_9",
        "ultrawide", "unknown"),
    "resolution": (
        "under_1mp", "1_to_2mp", "2_to_4mp", "4mp_or_more",
        "unknown"),
    "screen_type": ("single", "multi", "versus", "unknown"),
    "master_title": ("present", "absent", "unknown"),
    "label_quality": ("A", "B", "C", "unknown"),
    "recent_period": ("recent", "older_or_unknown"),
}
TITLE_STATUS_ORDER = ("match", "null", "wrong", "no_prediction")
DIFFICULTY_STATUS_ORDER = (
    "match", "null", "wrong", "unknown_truth", "no_prediction")
COUNTS_STATUS_ORDER = (
    "match", "counts_mismatch", "player_count_mismatch",
    "no_result", "error_row", "no_prediction")
CROSS_TAB_DEFINITIONS = {
    "cohorts": {
        "A_B": (
            "A/B hand-entered or corrected representatives; biased "
            "toward cases that needed correction"),
        "A_B_C": (
            "A/B/C human-confirmed representatives; C can anchor to "
            "the saved prediction and the labeling queue is "
            "failure-prioritized"),
        "population_accuracy": (
            "neither cohort is a population accuracy estimate"),
    },
    "title_status": {
        "match": "predicted title equals the label title",
        "null": "prediction exists but the predicted title is null",
        "wrong": "predicted title is present but differs from the label",
        "no_prediction": "no saved prediction object",
    },
    "difficulty_status": {
        "match": (
            "all players with known truth difficulty match; players "
            "with unknown truth difficulty are ignored"),
        "null": (
            "at least one known-truth player has null predicted "
            "difficulty and none has a wrong difficulty"),
        "wrong": (
            "at least one known-truth player has a non-null wrong "
            "difficulty (takes priority over null)"),
        "unknown_truth": "no player has known truth difficulty",
        "no_prediction": "no saved prediction object",
    },
    "counts_status": {
        "match": "player count and all judgement counts match",
        "counts_mismatch": (
            "player count matches but at least one judgement count "
            "differs"),
        "player_count_mismatch": (
            "predicted player-row count differs from the label"),
        "no_result": "prediction exists but has no result rows",
        "error_row": "at least one predicted result row is an error row",
        "no_prediction": "no saved prediction object",
    },
}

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


def _posting_format(metadata):
    """投稿形式（single-card / team-card / medley-card 等）を残す。

    medley は画面種別ではなく投稿形式なので、screen_type とは別に
    ここへ保持し、既存の format 情報（discord.format）を壊さない。
    """
    for item in metadata:
        discord = item.get("discord")
        fmt = str(discord.get("format") or "").strip().lower() \
            if isinstance(discord, dict) else ""
        if fmt and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", fmt):
            return fmt
    return None


def _screen_type(metadata, label, prediction):
    """画面種別 single/multi/versus/unknown。

    medley 投稿の各画像はソロ画面なので single。ランクマは投稿形式
    では single に埋もれるため、versus 判定の記録を先に見る。
    """
    containers = list(metadata)
    if isinstance(label, dict):
        containers.append(label)
    if any(label_format.has_versus_signal(c) for c in containers):
        return "versus"
    for item in containers:
        explicit = label_format.normalize_screen_type(
            item.get("screen_type"))
        if explicit != "unknown":
            return explicit
    posting_format = _posting_format(metadata)
    if posting_format:
        screen_type = label_format.normalize_screen_type(posting_format)
        if screen_type != "unknown":
            return screen_type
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
            "group_unique_sha_count": 1,
            "group_kind": "singleton",
            "duplicate_kind": "singleton",
            "group_label_conflict": False,
            "group_label_signature_count": 0,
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
            "posting_format": _posting_format(metadata),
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


def _label_signature(label):
    if not isinstance(label, dict):
        return None
    return json.dumps({
        "song_title": label.get("song_title"),
        "players": label.get("players"),
    }, ensure_ascii=False, sort_keys=True)


def _compatible_sets(left, right):
    """両方に値がある場合、 combined が1種類だけなら互換。"""
    return not left or not right or len(left | right) <= 1


class _LeaderBkTree:
    """近重複候補のグループリーダーを引くための決定的なBK-tree。

    全ペア比較を避けるための索引であり、最終判定は呼び出し側で
    既存メンバー全員との完全連結チェックを行う。
    """

    def __init__(self):
        self.root = None

    def add(self, cluster_id, hash_value):
        node = {
            "cluster_id": cluster_id,
            "hash": hash_value,
            "children": {},
        }
        if self.root is None:
            self.root = node
            return
        current = self.root
        while True:
            distance = (hash_value ^ current["hash"]).bit_count()
            child = current["children"].get(distance)
            if child is None:
                current["children"][distance] = node
                return
            current = child

    def query(self, hash_value, threshold):
        if self.root is None:
            return []
        found = []
        stack = [self.root]
        while stack:
            node = stack.pop()
            distance = (hash_value ^ node["hash"]).bit_count()
            if distance <= threshold:
                found.append((distance, node["cluster_id"]))
            low = distance - threshold
            high = distance + threshold
            for edge, child in node["children"].items():
                if low <= edge <= high:
                    stack.append(child)
        return found


def assign_groups(records, near_duplicate_threshold=
                  DEFAULT_NEAR_DUPLICATE_THRESHOLD):
    """完全重複と知覚ハッシュ近重複をグループ化する。

    完全一致SHA-256は常に対象にする。近重複は、SHA単位へ潰した
    ユニットをSHA順に処理し、既存グループのリーダー候補の中から、
    次をすべて満たすグループへだけ入れる。

    - 既存メンバー全員との知覚ハッシュ距離が閾値以下（完全連結）
    - アスペクト比の相対差が3%以下
    - ラベル署名、真値人数、ラベル由来の画面種別が矛盾しない
    - グループ内のユニークSHA数が上限未満

    これにより A-B、B-C は近いが A-C は遠い鎖状結合を防ぐ。
    処理順はSHA順で決定的だが、リーダークラスタリングであるため
    新規画像の追加で既存グループの境界が変わることはある。その場合は
    dataset_version の変更と合わせて扱う。閾値 -1 では近重複を
    無効化し、完全一致だけをグループ化する。
    """
    by_sha = defaultdict(list)
    for index, record in enumerate(records):
        by_sha[record["sha256"]].append(index)

    units = []
    for sha256 in sorted(by_sha):
        indexes = by_sha[sha256]
        unit_records = [records[i] for i in indexes]
        hash_text = next(
            (r.get("perceptual_hash") for r in unit_records
             if r.get("perceptual_hash")), None)
        try:
            hash_value = int(hash_text, 16) if hash_text else None
        except ValueError:
            hash_value = None
        aspect_ratios = [
            r["aspect_ratio"] for r in unit_records
            if isinstance(r.get("aspect_ratio"), (int, float))
            and r["aspect_ratio"] > 0
        ]
        label_signatures = {
            _label_signature(r.get("_label"))
            for r in unit_records
            if r.get("label_status") == "labeled"
        }
        label_signatures.discard(None)
        player_counts = {
            r["player_count_truth"] for r in unit_records
            if r.get("label_status") == "labeled"
            and isinstance(r.get("player_count_truth"), int)
        }
        screen_types = {
            label_format.normalize_screen_type(r["screen_type"])
            for r in unit_records
            if r.get("label_status") == "labeled"
            and label_format.normalize_screen_type(
                r.get("screen_type")) != "unknown"
        }
        units.append({
            "sha256": sha256,
            "indexes": indexes,
            "hash": hash_value,
            "aspect_ratio": aspect_ratios[0] if aspect_ratios else None,
            "label_signatures": label_signatures,
            "player_counts": player_counts,
            "screen_types": screen_types,
        })

    clusters = []
    leader_index = _LeaderBkTree()

    def new_cluster(unit):
        cluster = {
            "units": [unit],
            "leader_sha256": unit["sha256"],
            "leader_hash": unit["hash"],
            "label_signatures": set(unit["label_signatures"]),
            "player_counts": set(unit["player_counts"]),
            "screen_types": set(unit["screen_types"]),
        }
        clusters.append(cluster)
        if (near_duplicate_threshold >= 0
                and unit["hash"] is not None
                and unit["aspect_ratio"] is not None):
            leader_index.add(len(clusters) - 1, unit["hash"])
        return cluster

    def can_join(cluster, unit):
        if len(cluster["units"]) >= NEAR_DUPLICATE_MAX_UNIQUE_SHA:
            return False
        if not _compatible_sets(
                cluster["label_signatures"], unit["label_signatures"]):
            return False
        if not _compatible_sets(
                cluster["player_counts"], unit["player_counts"]):
            return False
        if not _compatible_sets(
                cluster["screen_types"], unit["screen_types"]):
            return False
        for member in cluster["units"]:
            if member["hash"] is None or unit["hash"] is None:
                return False
            if (member["hash"] ^ unit["hash"]).bit_count() \
                    > near_duplicate_threshold:
                return False
            member_aspect = member["aspect_ratio"]
            unit_aspect = unit["aspect_ratio"]
            if member_aspect is None or unit_aspect is None:
                return False
            relative = abs(member_aspect - unit_aspect) / max(
                member_aspect, unit_aspect)
            if relative > NEAR_DUPLICATE_ASPECT_TOLERANCE:
                return False
        return True

    for unit in units:
        joined = None
        if (near_duplicate_threshold >= 0
                and unit["hash"] is not None
                and unit["aspect_ratio"] is not None):
            candidates = leader_index.query(
                unit["hash"], near_duplicate_threshold)
            candidates.sort(key=lambda item: (
                item[0], clusters[item[1]]["leader_sha256"]))
            for _distance, cluster_id in candidates:
                cluster = clusters[cluster_id]
                if can_join(cluster, unit):
                    joined = cluster
                    break
        if joined is None:
            new_cluster(unit)
        else:
            joined["units"].append(unit)
            joined["label_signatures"].update(unit["label_signatures"])
            joined["player_counts"].update(unit["player_counts"])
            joined["screen_types"].update(unit["screen_types"])

    for cluster in clusters:
        indexes = [
            index for unit in cluster["units"] for index in unit["indexes"]]
        unique_sha_count = len(cluster["units"])
        exact_duplicate = any(
            len(unit["indexes"]) > 1 for unit in cluster["units"])
        near_duplicate = unique_sha_count > 1
        if exact_duplicate and near_duplicate:
            group_kind = "exact_and_near_duplicate"
        elif exact_duplicate:
            group_kind = "exact_duplicate"
        elif near_duplicate:
            group_kind = "near_duplicate"
        else:
            group_kind = "singleton"
        representative = min(records[i]["sha256"] for i in indexes)
        group_id = f"group:{representative}"
        for unit in cluster["units"]:
            exact = len(unit["indexes"]) > 1
            if exact and near_duplicate:
                duplicate_kind = "exact_and_near_duplicate"
            elif exact:
                duplicate_kind = "exact_duplicate"
            elif near_duplicate:
                duplicate_kind = "near_duplicate"
            else:
                duplicate_kind = "singleton"
            for index in unit["indexes"]:
                records[index]["group_id"] = group_id
                records[index]["group_size"] = len(indexes)
                records[index]["group_unique_sha_count"] = unique_sha_count
                records[index]["group_kind"] = group_kind
                records[index]["duplicate_kind"] = duplicate_kind
    _mark_label_conflicts(records)
    return records


def _mark_label_conflicts(records):
    by_group = defaultdict(list)
    for record in records:
        by_group[record["group_id"]].append(record)
    for group_records in by_group.values():
        signatures = {
            _label_signature(r.get("_label"))
            for r in group_records
            if r.get("label_status") == "labeled"
        }
        signatures.discard(None)
        conflict = len(signatures) > 1
        for record in group_records:
            record["_label_conflict"] = conflict
            record["group_label_conflict"] = conflict
            record["group_label_signature_count"] = len(signatures)


def _majority(values):
    counts = Counter(values)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def assign_splits(records, dataset_version=DATASET_VERSION):
    """グループ単位で決定的に dev / validation / test へ割り当てる。"""
    groups = defaultdict(list)
    for record in records:
        groups[record["group_id"]].append(record)

    def legacy_screen_type(record):
        # taxonomy 変更（medley→single、versus 新設）で既存グループの
        # split が動かないよう、割当ハッシュの層キーだけ旧区分で固定
        # する。集計・表示の screen_type は新区分を使う。
        posting_format = str(record.get("posting_format") or "")
        if posting_format.startswith("medley") or str(
                record.get("screen_type") or "").startswith("medley"):
            return "medley"
        screen_type = label_format.normalize_screen_type(
            record.get("screen_type"))
        return "single" if screen_type == "versus" else screen_type

    for group_id, group_records in groups.items():
        stratum = "|".join([
            _majority([r["era_bucket"] for r in group_records]),
            _majority([r["aspect_bucket"] for r in group_records]),
            _majority([legacy_screen_type(r) for r in group_records]),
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


def _record_outcome(record, detail):
    """交差表用に1画像の曲名・難易度・判定数状態を分類する。"""
    prediction = record.get("_prediction")
    if not isinstance(prediction, dict) or detail is None:
        return {
            "evaluated": False,
            "full_match": False,
            "title_status": "no_prediction",
            "difficulty_status": "no_prediction",
            "counts_status": "no_prediction",
        }

    title = detail["title"]
    if title["ok"]:
        title_status = "match"
    elif title["pred"] is None:
        title_status = "null"
    else:
        title_status = "wrong"

    known_difficulty = [
        player for player in detail["difficulty"]["players"]
        if player["ok"] is not None]
    if not known_difficulty:
        difficulty_status = "unknown_truth"
    elif any(player["ok"] is False and player["pred"] is not None
             for player in known_difficulty):
        difficulty_status = "wrong"
    elif any(player["ok"] is False for player in known_difficulty):
        difficulty_status = "null"
    else:
        difficulty_status = "match"

    results = prediction.get("results")
    pred_rows = [
        row for row in results if isinstance(row, dict)
    ] if isinstance(results, list) else []
    label = record.get("_label")
    truth_rows = label.get("players") if isinstance(label, dict) else None
    truth_count = (
        len(truth_rows) if isinstance(truth_rows, list)
        else record.get("player_count_truth") or 0)
    if not pred_rows:
        counts_status = "no_result"
    elif any(row.get("error") for row in pred_rows):
        counts_status = "error_row"
    elif len(pred_rows) != truth_count:
        counts_status = "player_count_mismatch"
    elif detail["player_diffs"]:
        counts_status = "counts_mismatch"
    else:
        counts_status = "match"

    return {
        "evaluated": True,
        "full_match": bool(detail["full_match"]),
        "title_status": title_status,
        "difficulty_status": difficulty_status,
        "counts_status": counts_status,
    }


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
    record_outcomes = []
    for record in records:
        detail = details.get(record["image_id"])
        record_outcomes.append(_record_outcome(record, detail))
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
        "_record_outcomes": record_outcomes,
    }


def _public_summary(summary):
    return {k: v for k, v in summary.items() if not k.startswith("_")}


def _dimension_value(record, dimension):
    if dimension == "master_title":
        if record.get("master_title_present") is True:
            return "present"
        if record.get("master_title_present") is False:
            return "absent"
        return "unknown"
    if dimension == "label_quality":
        return str(record.get("label_quality") or "unknown")
    if dimension == "recent_period":
        return str(record.get("_recent_period") or "older_or_unknown")
    field = _DIMENSION_FIELDS.get(dimension, dimension)
    value = str(record.get(field) or "unknown")
    if dimension == "screen_type":
        # 旧 manifest レコードの medley も single として集計する。
        return label_format.normalize_screen_type(value)
    return value


def _dimension_sort_key(dimension, value):
    order = _DIMENSION_VALUE_ORDERS.get(dimension, ())
    if value in order:
        return (0, order.index(value), value)
    if dimension == "era" and value.isdigit():
        return (0, int(value), value)
    if value == "unknown":
        return (2, 0, value)
    return (1, 0, value)


def _sorted_dimension_values(dimension, values):
    return sorted(
        values, key=lambda value: _dimension_sort_key(dimension, value))


def _grouped_summaries(records, dimension):
    groups = defaultdict(list)
    for record in records:
        groups[_dimension_value(record, dimension)].append(record)
    return {
        key: _public_summary(summarize_records(groups[key]))
        for key in _sorted_dimension_values(dimension, groups)
    }


def _slices_by_cohort(cohort_records):
    return {
        cohort: {
            dimension: _grouped_summaries(records, dimension)
            for dimension in SLICE_DIMENSIONS
        }
        for cohort, records in cohort_records.items()
    }


def _status_cross_tab(records, summary, row_status, column_status,
                      row_order, column_order, cohort):
    """画像単位状態の交差表。予測なしも含め対象件数と一致させる。"""
    cells = {
        row: {column: 0 for column in column_order}
        for row in row_order
    }
    for outcome in summary["_record_outcomes"]:
        cells[outcome[row_status]][outcome[column_status]] += 1
    row_totals = {
        row: sum(cells[row].values()) for row in row_order}
    column_totals = {
        column: sum(cells[row][column] for row in row_order)
        for column in column_order
    }
    return {
        "cohort": cohort,
        "row_status": row_status,
        "column_status": column_status,
        "rows": list(row_order),
        "columns": list(column_order),
        "cells": cells,
        "row_totals": row_totals,
        "column_totals": column_totals,
        "total": len(records),
        "evaluated": summary["evaluated"],
        "without_prediction": summary["without_prediction"],
    }


def _cross_summaries(records, row_dimension, column_dimension, cohort):
    """2次元の交差セル・行合計・列合計を通常summaryで返す。"""
    groups = defaultdict(list)
    row_groups = defaultdict(list)
    column_groups = defaultdict(list)
    for record in records:
        row = _dimension_value(record, row_dimension)
        column = _dimension_value(record, column_dimension)
        groups[(row, column)].append(record)
        row_groups[row].append(record)
        column_groups[column].append(record)

    rows = _sorted_dimension_values(row_dimension, row_groups)
    columns = _sorted_dimension_values(
        column_dimension, column_groups)
    row_totals = {
        row: _public_summary(summarize_records(row_groups[row]))
        for row in rows
    }
    column_totals = {
        column: _public_summary(
            summarize_records(column_groups[column]))
        for column in columns
    }
    total = _public_summary(summarize_records(records))

    def add_shares(summary, row=None, column=None):
        images = summary["images"]
        summary["share_of_total"] = (
            round(images / total["images"], 4) if total["images"]
            else None)
        if row is not None:
            denominator = row_totals[row]["images"]
            summary["share_of_row_total"] = (
                round(images / denominator, 4) if denominator else None)
        if column is not None:
            denominator = column_totals[column]["images"]
            summary["share_of_column_total"] = (
                round(images / denominator, 4) if denominator else None)
        return summary

    for summary in row_totals.values():
        add_shares(summary)
    for summary in column_totals.values():
        add_shares(summary)
    add_shares(total)

    cells = {}
    for row in rows:
        cells[row] = {}
        for column in columns:
            summary = _public_summary(
                summarize_records(groups.get((row, column), [])))
            cells[row][column] = add_shares(
                summary, row=row, column=column)

    return {
        "cohort": cohort,
        "row_dimension": row_dimension,
        "column_dimension": column_dimension,
        "rows": rows,
        "columns": columns,
        "cells": cells,
        "row_totals": row_totals,
        "column_totals": column_totals,
        "total": total,
    }


def _failure_tags_by_dimension(slices_by_cohort):
    return {
        cohort: {
            dimension: {
                key: summary["failure_tags"]
                for key, summary in slices[dimension].items()
            }
            for dimension in ("era", "screen_type", "aspect")
        }
        for cohort, slices in slices_by_cohort.items()
    }


def _group_size_bucket(size):
    if size <= 1:
        return "1"
    if size == 2:
        return "2"
    if size <= 5:
        return "3-5"
    if size <= 10:
        return "6-10"
    if size <= 50:
        return "11-50"
    return "51+"


def grouping_diagnostics(records):
    """グループ化と代表選択で何件落ちたかを見えるようにする診断。"""
    groups = defaultdict(list)
    for record in records:
        groups[record["group_id"]].append(record)
    sha_counts = Counter(r["sha256"] for r in records)

    classification_groups = Counter()
    classification_images = Counter()
    size_distribution_groups = Counter()
    size_distribution_images = Counter()
    exact_groups = near_groups = mixed_groups = 0
    exact_images = near_images = mixed_images = 0
    for group_records in groups.values():
        unique_sha = len({r["sha256"] for r in group_records})
        exact = any(sha_counts[r["sha256"]] > 1 for r in group_records)
        near = unique_sha > 1
        if exact and near:
            kind = "exact_and_near_duplicate"
            exact_groups += 1
            near_groups += 1
            mixed_groups += 1
            exact_images += len(group_records)
            near_images += len(group_records)
            mixed_images += len(group_records)
        elif exact:
            kind = "exact_duplicate"
            exact_groups += 1
            exact_images += len(group_records)
        elif near:
            kind = "near_duplicate"
            near_groups += 1
            near_images += len(group_records)
        else:
            kind = "singleton"
        classification_groups[kind] += 1
        classification_images[kind] += len(group_records)
        bucket = _group_size_bucket(len(group_records))
        size_distribution_groups[bucket] += 1
        size_distribution_images[bucket] += len(group_records)

    def quality_diagnostics(qualities):
        quality_records = [
            r for r in records
            if (r["label_quality"] or "unlabeled") in qualities]
        eligible = [
            r for r in quality_records
            if r["label_status"] == "labeled"
            and r["label_quality"] in ("A", "B", "C")
            and not r["exclusion_reason"]]
        representatives = [
            r for r in eligible if r["evaluation_representative"]]
        return {
            "records": len(quality_records),
            "unique_sha": len({r["sha256"] for r in quality_records}),
            "groups": len({r["group_id"] for r in quality_records}),
            "eligible_records": len(eligible),
            "representatives": len(representatives),
            "representative_dropped": len(eligible) - len(representatives),
            "primary_representatives": sum(
                1 for r in representatives if r["primary_evaluation"]),
        }

    quality = {
        key: quality_diagnostics({key})
        for key in ("A", "B", "C", "X", "unlabeled")
    }
    quality["A_B"] = quality_diagnostics({"A", "B"})
    quality["A_B_C"] = quality_diagnostics({"A", "B", "C"})

    conflict_groups = [
        group_records for group_records in groups.values()
        if group_records[0].get("group_label_conflict")]
    return {
        "unique_sha": len(sha_counts),
        "groups": len(groups),
        "singleton_groups": classification_groups["singleton"],
        "singleton_images": classification_images["singleton"],
        "exact_duplicate_groups": exact_groups,
        "exact_duplicate_images": exact_images,
        "exact_duplicate_unique_sha": sum(
            1 for count in sha_counts.values() if count > 1),
        "near_duplicate_groups": near_groups,
        "near_duplicate_images": near_images,
        "near_duplicate_unique_sha": len({
            r["sha256"] for r in records
            if r.get("group_unique_sha_count", 1) > 1}),
        "mixed_duplicate_groups": mixed_groups,
        "mixed_duplicate_images": mixed_images,
        "group_classification_groups": dict(sorted(
            classification_groups.items())),
        "group_classification_images": dict(sorted(
            classification_images.items())),
        "max_group_size": max(
            (len(group_records) for group_records in groups.values()),
            default=0),
        "max_group_unique_sha": max(
            (len({r["sha256"] for r in group_records})
             for group_records in groups.values()), default=0),
        "group_size_distribution_groups": dict(sorted(
            size_distribution_groups.items())),
        "group_size_distribution_images": dict(sorted(
            size_distribution_images.items())),
        "label_quality_diagnostics": quality,
        "label_conflict_groups": len(conflict_groups),
        "label_conflict_images": sum(
            len(group_records) for group_records in conflict_groups),
        "label_conflict_eligible_ab_records": sum(
            1 for group_records in conflict_groups
            for r in group_records
            if r["label_status"] == "labeled"
            and r["label_quality"] in ("A", "B")
            and not r["exclusion_reason"]),
        "max_group_label_signatures": max(
            (r.get("group_label_signature_count", 0) for r in records),
            default=0),
    }

def build_manifest(records, dataset_version=DATASET_VERSION,
                   generated_at=None,
                   near_duplicate_threshold=
                   DEFAULT_NEAR_DUPLICATE_THRESHOLD):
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
        "unique_sha_count": len({r["sha256"] for r in records}),
        "near_duplicate_threshold": near_duplicate_threshold,
        "grouping_method": (
            "exact_sha_only" if near_duplicate_threshold < 0 else
            "complete_linkage_leader_clustering"),
        "grouping_diagnostics": grouping_diagnostics(records),
        "split_counts": dict(sorted(Counter(
            r["split"] for r in records).items())),
        "label_quality_counts": dict(sorted(Counter(
            r["label_quality"] or "unlabeled" for r in records).items())),
        "records": public_records,
    }


def build_report(records, manifest, recent_days=DEFAULT_RECENT_DAYS,
                 reference_date=None, generated_at=None,
                 near_duplicate_threshold=
                 DEFAULT_NEAR_DUPLICATE_THRESHOLD):
    representatives = [
        r for r in records if r["evaluation_representative"]]
    primary = [r for r in representatives if r["primary_evaluation"]]
    confirmed = [r for r in representatives
                 if r["label_quality"] == "C"]
    human_confirmed = representatives

    if reference_date is None:
        posted = [r["_posted_at_dt"] for r in human_confirmed
                  if r["_posted_at_dt"] is not None]
        reference = max(posted) if posted else None
    else:
        reference = parse_datetime(reference_date)

    def split_recent(target_records):
        if reference is None:
            return [], list(target_records)
        recent_start = reference - timedelta(days=recent_days)
        recent = [
            r for r in target_records
            if r["_posted_at_dt"] is not None
            and recent_start <= r["_posted_at_dt"] <= reference
        ]
        recent_ids = {id(r) for r in recent}
        older = [r for r in target_records if id(r) not in recent_ids]
        return recent, older

    recent, older_or_unknown = split_recent(primary)
    human_recent, human_older_or_unknown = split_recent(human_confirmed)
    human_recent_ids = {id(r) for r in human_recent}
    for record in human_confirmed:
        record["_recent_period"] = (
            "recent" if id(record) in human_recent_ids
            else "older_or_unknown")

    overall_summary = summarize_records(primary)
    human_overall_summary = summarize_records(human_confirmed)
    cohort_records = {
        "A_B": primary,
        "A_B_C": human_confirmed,
    }
    cohort_summaries = {
        "A_B": overall_summary,
        "A_B_C": human_overall_summary,
    }
    slices_by_cohort = _slices_by_cohort(cohort_records)
    # 後方互換: 既存 slices は主評価A/Bの層別のままにする。
    dimensions = slices_by_cohort["A_B"]
    cross_tabs_by_cohort = {
        cohort: {
            "title_by_difficulty": _status_cross_tab(
                cohort_records[cohort], cohort_summaries[cohort],
                "title_status", "difficulty_status",
                TITLE_STATUS_ORDER, DIFFICULTY_STATUS_ORDER, cohort),
            "title_by_counts": _status_cross_tab(
                cohort_records[cohort], cohort_summaries[cohort],
                "title_status", "counts_status",
                TITLE_STATUS_ORDER, COUNTS_STATUS_ORDER, cohort),
        }
        for cohort in cohort_records
    }
    cross_tabs_by_cohort["A_B_C"].update({
        "era_by_aspect": _cross_summaries(
            human_confirmed, "era", "aspect", "A_B_C"),
        "era_by_screen_type": _cross_summaries(
            human_confirmed, "era", "screen_type", "A_B_C"),
        "aspect_by_screen_type": _cross_summaries(
            human_confirmed, "aspect", "screen_type", "A_B_C"),
        "quality_by_era": _cross_summaries(
            human_confirmed, "label_quality", "era", "A_B_C"),
        "quality_by_recent_period": _cross_summaries(
            human_confirmed, "label_quality", "recent_period",
            "A_B_C"),
    })
    failure_tags_by_cohort = {
        cohort: summary["failure_tags"]
        for cohort, summary in cohort_summaries.items()
    }
    failure_tags_by_dimension = _failure_tags_by_dimension(
        slices_by_cohort)
    quality_summaries = {}
    for quality in ("A", "B", "C"):
        quality_records = [
            r for r in representatives if r["label_quality"] == quality]
        quality_summaries[quality] = _public_summary(
            summarize_records(quality_records))
    quality_summaries["A_B"] = _public_summary(overall_summary)
    quality_summaries["A_B_C"] = _public_summary(human_overall_summary)

    diagnostics = grouping_diagnostics(records)
    inventory = {
        "scanned_images": len(records),
        "unique_sha": diagnostics["unique_sha"],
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
        "human_confirmed_representatives": len(human_confirmed),
        "prediction_confirmed_representatives": len(confirmed),
        "duplicate_eligible_records_excluded": sum(
            1 for r in records
            if r["label_status"] == "labeled"
            and r["label_quality"] in ("A", "B", "C")
            and not r["exclusion_reason"]
            and not r["evaluation_representative"]),
    }
    inventory.update(diagnostics)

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
    check("group_classification_groups_total", inventory["groups"],
          sum(inventory["group_classification_groups"].values()))
    check("group_classification_images_total", len(records),
          sum(inventory["group_classification_images"].values()))
    check("group_size_distribution_groups_total", inventory["groups"],
          sum(inventory["group_size_distribution_groups"].values()))
    check("group_size_distribution_images_total", len(records),
          sum(inventory["group_size_distribution_images"].values()))
    check("representative_quality_total", len(representatives),
          sum(quality_summaries[q]["images"] for q in ("A", "B", "C")))
    check("primary_plus_confirmed", len(representatives),
          len(primary) + len(confirmed))
    check("human_confirmed_total", len(human_confirmed),
          quality_summaries["A_B_C"]["images"])
    for quality in ("A", "B", "C", "A_B", "A_B_C"):
        diag = inventory["label_quality_diagnostics"][quality]
        check(f"{quality}_eligible_representative_total",
              diag["eligible_records"],
              diag["representatives"] + diag["representative_dropped"])
    check("recent_plus_older_or_unknown", len(primary),
          len(recent) + len(older_or_unknown))
    check("human_confirmed_recent_plus_older_or_unknown",
          len(human_confirmed),
          len(human_recent) + len(human_older_or_unknown))
    check("overall_evaluated_plus_without_prediction", len(primary),
          overall_summary["evaluated"]
          + overall_summary["without_prediction"])
    check("human_confirmed_evaluated_plus_without_prediction",
          len(human_confirmed),
          human_overall_summary["evaluated"]
          + human_overall_summary["without_prediction"])
    for dimension, summaries in dimensions.items():
        check(f"{dimension}_slice_total", len(primary),
              sum(s["images"] for s in summaries.values()))
    for cohort, cohort_total in (
            ("A_B", len(primary)), ("A_B_C", len(human_confirmed))):
        for dimension, summaries in slices_by_cohort[cohort].items():
            check(
                f"slices_by_cohort_{cohort}_{dimension}_total",
                cohort_total,
                sum(s["images"] for s in summaries.values()))
        for table_name in ("title_by_difficulty", "title_by_counts"):
            table = cross_tabs_by_cohort[cohort][table_name]
            cell_total = sum(
                sum(row.values()) for row in table["cells"].values())
            check(
                f"cross_tab_{cohort}_{table_name}_cell_total",
                cohort_total, cell_total)
            check(
                f"cross_tab_{cohort}_{table_name}_row_total",
                cohort_total, sum(table["row_totals"].values()))
            check(
                f"cross_tab_{cohort}_{table_name}_column_total",
                cohort_total, sum(table["column_totals"].values()))
            check(
                f"cross_tab_{cohort}_{table_name}_evaluated_total",
                cohort_summaries[cohort]["evaluated"],
                table["evaluated"])
            check(
                f"cross_tab_{cohort}_{table_name}_without_prediction",
                cohort_summaries[cohort]["without_prediction"],
                table["without_prediction"])
        for dimension, by_key in (
                failure_tags_by_dimension[cohort].items()):
            check(
                f"failure_tags_by_dimension_{cohort}_{dimension}_total",
                sum(failure_tags_by_cohort[cohort].values()),
                sum(sum(tags.values()) for tags in by_key.values()))
    for table_name in (
            "era_by_aspect", "era_by_screen_type",
            "aspect_by_screen_type", "quality_by_era",
            "quality_by_recent_period"):
        table = cross_tabs_by_cohort["A_B_C"][table_name]
        cell_total = sum(
            cell["images"]
            for row in table["cells"].values()
            for cell in row.values())
        check(
            f"cross_tab_A_B_C_{table_name}_cell_total",
            len(human_confirmed), cell_total)
        check(
            f"cross_tab_A_B_C_{table_name}_row_total",
            len(human_confirmed),
            sum(s["images"] for s in table["row_totals"].values()))
        check(
            f"cross_tab_A_B_C_{table_name}_column_total",
            len(human_confirmed),
            sum(s["images"] for s in table["column_totals"].values()))
        check(
            f"cross_tab_A_B_C_{table_name}_total",
            len(human_confirmed), table["total"]["images"])

    return {
        "dataset_version": manifest["dataset_version"],
        "report_format_version": REPORT_FORMAT_VERSION,
        "generated_at": generated_at,
        "parameters": {
            "recent_days": recent_days,
            "reference_date": format_datetime(reference),
            "near_duplicate_threshold": near_duplicate_threshold,
            "grouping_method": (
                "exact_sha_only" if near_duplicate_threshold < 0 else
                "complete_linkage_leader_clustering"),
            "primary_label_qualities": ["A", "B"],
            "primary_definition": (
                "A/B hand-entered or corrected labels; biased toward "
                "cases that needed correction and not a population "
                "accuracy estimate"),
            "prediction_confirmed_quality": "C (separate)",
            "human_confirmed_label_qualities": ["A", "B", "C"],
            "human_confirmed_definition": (
                "A/B/C human-confirmed labels; C can anchor to the "
                "saved prediction and the labeling queue is "
                "failure-prioritized, so this is not a population "
                "accuracy estimate"),
        },
        "inventory": inventory,
        "headline": {
            "primary_ab": {
                "overall_archive": _public_summary(overall_summary),
                "recent": _public_summary(summarize_records(recent)),
                "older_or_unknown": _public_summary(
                    summarize_records(older_or_unknown)),
            },
            "human_confirmed_abc": {
                "overall_archive": _public_summary(
                    human_overall_summary),
                "recent": _public_summary(
                    summarize_records(human_recent)),
                "older_or_unknown": _public_summary(
                    summarize_records(human_older_or_unknown)),
            },
        },
        "label_quality": quality_summaries,
        "slices": dimensions,
        "slices_by_cohort": slices_by_cohort,
        "cross_tab_definitions": CROSS_TAB_DEFINITIONS,
        "cross_tabs_by_cohort": cross_tabs_by_cohort,
        "failure_tags": overall_summary["failure_tags"],
        "human_confirmed_failure_tags": (
            human_overall_summary["failure_tags"]),
        "failure_tags_by_cohort": failure_tags_by_cohort,
        "failure_tags_by_dimension": failure_tags_by_dimension,
        "failures": overall_summary["_failures"],
        "reconciliation": checks,
    }


def _pct(rate):
    return "n/a" if rate is None else f"{rate * 100:.1f}%"


def _zero_summary():
    return _public_summary(summarize_records([]))


def _summary_row(name, summary, cohort=None):
    full = summary["full_match"]
    title = summary["title"]
    difficulty = summary["difficulty"]
    rows = summary["player_rows"]
    safe_name = str(name).replace("|", "\\|")
    cohort_cell = f" {cohort} |" if cohort else ""
    return (
        f"| {safe_name} |{cohort_cell} {summary['images']} | "
        f"{summary['evaluated']} | "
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
_COHORT_SUMMARY_HEADER = (
    "| 区分 | コホート | 対象 | 評価 | 完全一致 | "
    "曲名 正解/null/誤 | 難易度 正解/null/誤 | "
    "判定行完全一致 | 予測なし |\n"
    "|---|---|---:|---:|---:|---:|---:|---:|---:|"
)
_STATUS_LABELS = {
    "match": "正解",
    "null": "null",
    "wrong": "誤",
    "unknown_truth": "真値不明",
    "no_prediction": "予測なし",
    "counts_mismatch": "判定数不一致",
    "player_count_mismatch": "人数不一致",
    "no_result": "結果なし",
    "error_row": "エラー行",
}
_DIMENSION_LABELS = {
    "split": "分割",
    "era": "時期",
    "aspect": "アスペクト比",
    "resolution": "解像度帯",
    "format": "形式",
    "screen_type": "画面種別",
    "source_kind": "取得元",
    "master_title": "マスターデータ有無",
    "label_quality": "ラベル品質",
    "recent_period": "直近区分",
}


def _status_cross_tab_lines(title, table):
    columns = table["columns"]
    header = "| 曲名状態 | " + " | ".join(
        _STATUS_LABELS.get(column, column) for column in columns)
    header += " | 合計 |"
    separator = "|---|" + "---:|" * (len(columns) + 1)
    lines = [f"### {title}", "", header, separator]
    for row in table["rows"]:
        cells = " | ".join(
            str(table["cells"][row][column]) for column in columns)
        lines.append(
            f"| {_STATUS_LABELS.get(row, row)} | {cells} | "
            f"{table['row_totals'][row]} |")
    totals = " | ".join(
        str(table["column_totals"][column]) for column in columns)
    lines.append(f"| 合計 | {totals} | {table['total']} |")
    return lines


def _cross_summary_lines(title, table):
    row_label = _DIMENSION_LABELS.get(
        table["row_dimension"], table["row_dimension"])
    column_label = _DIMENSION_LABELS.get(
        table["column_dimension"], table["column_dimension"])
    lines = [
        f"### {title}",
        "",
        f"| {row_label} | {column_label} | 対象 | 完全一致 | "
        "曲名null | 難易度null行 | 列内構成比 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    emitted = False
    for row in table["rows"]:
        for column in table["columns"]:
            summary = table["cells"][row][column]
            if not summary["images"]:
                continue
            emitted = True
            full = summary["full_match"]
            lines.append(
                f"| {row} | {column} | {summary['images']} | "
                f"{full['match']}/{full['total']} "
                f"({_pct(full['rate'])}) | "
                f"{summary['title']['null']} | "
                f"{summary['difficulty']['null']} | "
                f"{_pct(summary.get('share_of_column_total'))} |")
    if not emitted:
        lines.append("| （対象なし） | - | 0 | 0/0 (n/a) | 0 | 0 | n/a |")
    return lines


def _top_failure_tags(tags, limit=4):
    ranked = sorted(
        ((tag, count) for tag, count in tags.items()
         if tag != "duplicate_group_member"),
        key=lambda item: (-item[1], item[0]))
    if not ranked:
        return "なし"
    return ", ".join(
        f"`{tag}` {count}" for tag, count in ranked[:limit])



def render_markdown(report):
    params = report["parameters"]
    inventory = report["inventory"]
    quality_diag = inventory["label_quality_diagnostics"]
    lines = [
        "# NENELoBo 認識チューニング Phase 0 ベースライン",
        "",
        f"- データセット版: `{report['dataset_version']}`",
        f"- レポート形式版: `{report.get('report_format_version', 1)}`",
        f"- 生成日時: {report['generated_at'] or '（決定的出力のため省略）'}",
        f"- 直近期間: {params['recent_days']}日"
        f"（基準日時: {params['reference_date'] or '不明'}）",
        f"- 近重複閾値: {params['near_duplicate_threshold']}"
        f"（方式: `{params['grouping_method']}`）",
        "- 主評価（A/B）: 手入力・修正ラベルの重複グループ代表。"
        "修正が必要だった難ケースへ偏るため、全画像に対する"
        "母集団精度ではない。",
        "- 人間確認済み全体（A/B/C）: A/BにC（予測確定）を加えた代表。"
        "Cは保存済み予測へのアンカリングがあり、キューも失敗優先"
        "のため、こちらも母集団精度ではない。",
        "- X（対象外）は評価しない。",
        "",
        "## 件数・グループ化診断",
        "",
        f"- 走査画像: {inventory['scanned_images']}件 / "
        f"ユニークSHA: {inventory['unique_sha']}件 / "
        f"グループ: {inventory['groups']}件",
        f"- 最大グループ: {inventory['max_group_size']}件"
        f"（ユニークSHA最大 {inventory['max_group_unique_sha']}件）",
        "- グループサイズ分布（グループ数）: "
        f"{json.dumps(inventory['group_size_distribution_groups'], ensure_ascii=False, sort_keys=True)}",
        "- グループサイズ分布（画像数）: "
        f"{json.dumps(inventory['group_size_distribution_images'], ensure_ascii=False, sort_keys=True)}",
        f"- 完全重複: {inventory['exact_duplicate_groups']}グループ / "
        f"{inventory['exact_duplicate_images']}画像"
        f"（重複SHA {inventory['exact_duplicate_unique_sha']}件）",
        f"- 近重複: {inventory['near_duplicate_groups']}グループ / "
        f"{inventory['near_duplicate_images']}画像"
        f"（ユニークSHA {inventory['near_duplicate_unique_sha']}件）",
        f"- 完全＋近重複の混合: {inventory['mixed_duplicate_groups']}グループ / "
        f"{inventory['mixed_duplicate_images']}画像",
        f"- ラベル署名が競合するグループ: "
        f"{inventory['label_conflict_groups']}件"
        f"（画像 {inventory['label_conflict_images']}件、"
        f"適格A/Bレコード {inventory['label_conflict_eligible_ab_records']}件）",
        f"- 評価代表: {inventory['evaluation_representatives']}件 / "
        f"主評価（A/B）: {inventory['primary_evaluation_images']}件 / "
        f"予測確定（C）代表: "
        f"{inventory['prediction_confirmed_representatives']}件 / "
        f"人間確認済み全体（A/B/C）: "
        f"{inventory['human_confirmed_representatives']}件",
        "- 代表化で落ちた適格レコード: "
        f"A/B {quality_diag['A_B']['representative_dropped']}件 / "
        f"C {quality_diag['C']['representative_dropped']}件 / "
        f"A/B/C {quality_diag['A_B_C']['representative_dropped']}件",
        "",
        "| 品質 | レコード | ユニークSHA | グループ | 適格 | 代表 | 代表化で除外 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for quality in ("A", "B", "C", "X", "unlabeled", "A_B", "A_B_C"):
        diag = quality_diag[quality]
        label = {
            "A_B": "A/B（手入力・修正）",
            "A_B_C": "A/B/C（人間確認済み全体）",
        }.get(quality, quality)
        lines.append(
            f"| {label} | {diag['records']} | {diag['unique_sha']} | "
            f"{diag['groups']} | {diag['eligible_records']} | "
            f"{diag['representatives']} | "
            f"{diag['representative_dropped']} |")
    lines.extend([
        "",
        f"- ラベル状態: {json.dumps(inventory['label_status'], ensure_ascii=False, sort_keys=True)}",
        f"- 対象外理由: {json.dumps(inventory['exclusion_reason'], ensure_ascii=False, sort_keys=True)}",
        f"- 分割（全レコード）: {json.dumps(inventory['split_all_records'], ensure_ascii=False, sort_keys=True)}",
        "",
        "## 主評価（A/B、手入力・修正）",
        "",
        _SUMMARY_HEADER,
        _summary_row(
            "全体・アーカイブ",
            report["headline"]["primary_ab"]["overall_archive"]),
        _summary_row(
            "直近", report["headline"]["primary_ab"]["recent"]),
        _summary_row(
            "それ以前・日時不明",
            report["headline"]["primary_ab"]["older_or_unknown"]),
        "",
        "## 人間確認済み全体（A/B/C）",
        "",
        _SUMMARY_HEADER,
        _summary_row(
            "全体・アーカイブ",
            report["headline"]["human_confirmed_abc"]["overall_archive"]),
        _summary_row(
            "直近", report["headline"]["human_confirmed_abc"]["recent"]),
        _summary_row(
            "それ以前・日時不明",
            report["headline"]["human_confirmed_abc"]
            ["older_or_unknown"]),
        "",
        "## ラベル品質別（重複グループ代表）",
        "",
        _SUMMARY_HEADER,
    ])
    for quality, label in (
            ("A", "A"), ("B", "B（手入力・修正）"),
            ("C", "C（予測確定）"),
            ("A_B", "A/B（手入力・修正）"),
            ("A_B_C", "A/B/C（人間確認済み全体）")):
        lines.append(_summary_row(
            label, report["label_quality"][quality]))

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
    slices_by_cohort = report.get("slices_by_cohort") or {
        "A_B": report["slices"],
        "A_B_C": {},
    }
    for dimension, title in dimension_titles.items():
        lines.extend([
            "",
            f"## {title}（A/B・A/B/C比較）",
            "",
            _COHORT_SUMMARY_HEADER,
        ])
        cohort_summaries = {
            cohort: slices_by_cohort.get(cohort, {}).get(dimension, {})
            for cohort in ("A_B", "A_B_C")
        }
        keys = _sorted_dimension_values(dimension, {
            key
            for summaries in cohort_summaries.values()
            for key in summaries
        })
        if keys:
            for key in keys:
                for cohort, label in (
                        ("A_B", "A/B"), ("A_B_C", "A/B/C")):
                    summary = cohort_summaries[cohort].get(
                        key, _zero_summary())
                    lines.append(_summary_row(key, summary, label))
        else:
            lines.append(
                "| （対象なし） | A/B | 0 | 0 | 0/0 (n/a) | "
                "0/0/0 | 0/0/0 | 0/0 (n/a) | 0 |")
            lines.append(
                "| （対象なし） | A/B/C | 0 | 0 | 0/0 (n/a) | "
                "0/0/0 | 0/0/0 | 0/0 (n/a) | 0 |")

    cross_tabs = report.get("cross_tabs_by_cohort", {})
    if cross_tabs:
        lines.extend([
            "",
            "## 交差表",
            "",
            "曲名・難易度・判定数状態は画像単位で分類する。"
            "難易度は真値不明のプレイヤーを除き、誤ありをnullありより"
            "優先する。判定数はエラー行、人数不一致、判定数不一致の"
            "順に優先する。予測なしも含めるため、交差表の合計は"
            "対象件数と一致する。A/B/C交差表も母集団精度ではない。",
            "",
        ])
        for cohort, label in (("A_B", "A/B"), ("A_B_C", "A/B/C")):
            tables = cross_tabs.get(cohort, {})
            if "title_by_difficulty" in tables:
                lines.extend(_status_cross_tab_lines(
                    f"曲名状態 × 難易度状態（{label}）",
                    tables["title_by_difficulty"]))
                lines.append("")
            if "title_by_counts" in tables:
                lines.extend(_status_cross_tab_lines(
                    f"曲名状態 × 判定数状態（{label}）",
                    tables["title_by_counts"]))
                lines.append("")
        human_tables = cross_tabs.get("A_B_C", {})
        for table_name, title in (
                ("era_by_aspect", "時期 × アスペクト比（A/B/C）"),
                ("era_by_screen_type", "時期 × 画面種別（A/B/C）"),
                ("aspect_by_screen_type",
                 "アスペクト比 × 画面種別（A/B/C）"),
                ("quality_by_era", "ラベル品質 × 時期（A/B/C）"),
                ("quality_by_recent_period",
                 "ラベル品質 × 直近区分（A/B/C）")):
            if table_name in human_tables:
                lines.extend(_cross_summary_lines(
                    title, human_tables[table_name]))
                lines.append("")
        if lines and lines[-1] == "":
            lines.pop()

    failure_by_cohort = report.get("failure_tags_by_cohort") or {
        "A_B": report["failure_tags"],
        "A_B_C": report.get("human_confirmed_failure_tags", {}),
    }
    lines.extend([
        "",
        "## 失敗分類（A/B・A/B/C、複数タグ可）",
        "",
    ])
    all_tags = {
        tag
        for tags in failure_by_cohort.values()
        for tag in tags
    }
    if all_tags:
        lines.extend([
            "| タグ | A/B | A/B/C |",
            "|---|---:|---:|",
        ])
        for tag in sorted(
                all_tags,
                key=lambda item: (
                    -failure_by_cohort.get("A_B_C", {}).get(item, 0),
                    item)):
            lines.append(
                f"| `{tag}` | "
                f"{failure_by_cohort.get('A_B', {}).get(tag, 0)} | "
                f"{failure_by_cohort.get('A_B_C', {}).get(tag, 0)} |")
    else:
        lines.append("失敗タグはありません。")

    failure_by_dimension = report.get(
        "failure_tags_by_dimension", {}).get("A_B_C", {})
    if failure_by_dimension:
        lines.extend([
            "",
            "### 主要失敗タグ（A/B/C、次元別）",
            "",
            "`duplicate_group_member` は除き、上位4タグだけを示す。"
            "全タグはJSONの `failure_tags_by_dimension` にある。",
            "",
        ])
        for dimension in ("era", "screen_type", "aspect"):
            by_key = failure_by_dimension.get(dimension, {})
            lines.extend([
                f"#### {_DIMENSION_LABELS[dimension]}別",
                "",
                f"| {_DIMENSION_LABELS[dimension]} | 主要失敗タグ |",
                "|---|---|",
            ])
            if by_key:
                for key in _sorted_dimension_values(dimension, by_key):
                    lines.append(
                        f"| {key} | {_top_failure_tags(by_key[key])} |")
            else:
                lines.append("| （対象なし） | なし |")
            lines.append("")
        if lines and lines[-1] == "":
            lines.pop()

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
        "- A/Bは修正が必要だったケースへ偏り、Cは保存済み予測への"
        "アンカリングがあり得る。A/B、C、A/B/Cのどれも全画像に"
        "対する母集団精度ではない。A/B/C層別・交差表も、"
        "失敗優先キューで確認された範囲の集計である。",
        "- 近重複は完全連結のリーダークラスタリングで、処理順は"
        "SHA順に固定している。新規画像追加で境界が変わる場合は"
        "dataset_versionを上げて比較する。",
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
    manifest = build_manifest(
        records, dataset_version, generated_at,
        near_duplicate_threshold=near_duplicate_threshold)
    report = build_report(
        records, manifest, recent_days=recent_days,
        reference_date=reference_date, generated_at=generated_at,
        near_duplicate_threshold=near_duplicate_threshold)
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
