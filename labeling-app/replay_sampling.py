"""リプレイ対象の上限・層別サンプル選択。

Phase 0 manifest がある場合は evaluation_representative の画像だけを
候補にし、manifest の品質・split・時期・アスペクト比・画面種別を使う。
manifest のレコード自体には失敗タグが無いため、主要失敗タグは
labeling/images 側の保存済み予測とラベルを突き合わせて導出する。

manifest が無い場合は、ラベル source、保存済み予測、画像寸法、
投稿メタデータ／ファイル名／ファイル更新時刻から得られる範囲だけを使う。
得られない split 等は unknown とし、推測で埋めない。
"""

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import evaluation
import label_format

DEFAULT_SEED = 20261223

_FAILURE_PRIORITY = (
    "no_result",
    "title_null",
    "difficulty_null",
    "error_row",
    "title_wrong",
    "difficulty_wrong",
    "player_count_mismatch",
    "counts_mismatch",
    "no_prediction",
    "full_mismatch_other",
)

# 上限が小さいときに先に確保する重要層。順序そのものが優先順位。
_IMPORTANT_CATEGORIES = (
    ("no_result", lambda m: "no_result" in m["failure_tags"]),
    ("title_null", lambda m: "title_null" in m["failure_tags"]),
    ("portrait", lambda m: m["aspect"] == "portrait"),
    ("multi", lambda m: label_format.normalize_screen_type(
        m["screen_type"]) == "multi"),
    ("versus", lambda m: label_format.normalize_screen_type(
        m["screen_type"]) == "versus"),
    ("era_2023_or_earlier",
     lambda m: m["era"].isdigit() and int(m["era"]) <= 2023),
    ("quality_B", lambda m: m["label_quality"] == "B"),
    ("quality_A", lambda m: m["label_quality"] == "A"),
    ("difficulty_null", lambda m: "difficulty_null" in m["failure_tags"]),
    ("error_row", lambda m: "error_row" in m["failure_tags"]),
)

_DATE_PREFIX_RE = re.compile(r"^(\d{4})-\d{2}-\d{2}")


class ReplaySamplingError(ValueError):
    pass


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _label_quality(label):
    if not isinstance(label, dict):
        return "unknown"
    explicit = str(label.get("label_quality") or "").strip().upper()
    if explicit in ("A", "B", "C"):
        return explicit
    verified = (
        label.get("verified") is True
        or label.get("owner_verified") is True
        or label.get("double_checked") is True
        or label.get("reviewed_by_owner") is True
        or str(label.get("verification_status") or "").strip().lower()
        in ("verified", "owner-verified", "owner_verified",
            "double-checked", "double_checked")
    )
    if verified:
        return "A"
    source = str(label.get("source") or "").strip().lower()
    if source in ("ocr-confirmed", "ocr_confirmed",
                  "prediction-confirmed", "prediction_confirmed"):
        return "C"
    return "B"


def _failure_tags(pair, detail):
    prediction = pair.get("prediction")
    if not isinstance(prediction, dict):
        return {"no_prediction"}
    results = prediction.get("results")
    tags = set()
    if not isinstance(results, list) or not results:
        tags.add("no_result")
    elif any(isinstance(r, dict) and r.get("error") for r in results):
        tags.add("error_row")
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
    label = pair.get("label") or {}
    truth_rows = label.get("players") or []
    pred_rows = [r for r in results if isinstance(r, dict)] \
        if isinstance(results, list) else []
    if len(pred_rows) != len(truth_rows):
        tags.add("player_count_mismatch")
    if detail["player_diffs"] or detail["extra_pred_players"]:
        tags.add("counts_mismatch")
    if not detail["full_match"] and not tags:
        tags.add("full_mismatch_other")
    return tags


def _primary_failure(tags):
    for tag in _FAILURE_PRIORITY:
        if tag in tags:
            return tag
    return "success"


def _aspect_bucket(width, height):
    if not width or not height:
        return "unknown"
    ratio = width / height
    if ratio < 0.9:
        return "portrait"
    if ratio < 1.2:
        return "squareish"
    if ratio < 1.6:
        return "landscape"
    if ratio < 1.9:
        return "wide_16_9"
    return "ultrawide"


def _image_aspect(path):
    try:
        from PIL import Image, ImageOps

        with Image.open(path) as image:
            image = ImageOps.exif_transpose(image)
            width, height = image.size
        return _aspect_bucket(width, height)
    except Exception:
        return "unknown"


def _posted_year(pair, path):
    """投稿メタデータ、ファイル名日付、更新時刻の順で年を返す。"""
    for container in (pair.get("prediction"), pair.get("label")):
        if not isinstance(container, dict):
            continue
        candidates = [container]
        for key in ("backfill", "discord"):
            nested = container.get(key)
            if isinstance(nested, dict):
                candidates.append(nested)
        for item in candidates:
            for key in ("postedAt", "posted_at"):
                value = item.get(key)
                if isinstance(value, str) and len(value) >= 4 \
                        and value[:4].isdigit():
                    return value[:4]
                if isinstance(value, (int, float)) \
                        and not isinstance(value, bool):
                    seconds = value / 1000 if value > 10_000_000_000 else value
                    try:
                        return str(datetime.fromtimestamp(
                            seconds, tz=timezone.utc).year)
                    except (OverflowError, OSError, ValueError):
                        pass
    match = _DATE_PREFIX_RE.match(path.name)
    if match:
        return match.group(1)
    try:
        return str(datetime.fromtimestamp(
            path.stat().st_mtime, tz=timezone.utc).year)
    except OSError:
        return "unknown"


def _screen_type(pair):
    """画面種別 single/multi/versus/unknown。

    medley は投稿形式なので single。ランクマは投稿形式では single に
    埋もれるため、保存予測・ラベル側の versus 判定を先に見る。
    """
    containers = [
        container for container in (pair.get("prediction"),
                                    pair.get("label"))
        if isinstance(container, dict)
    ]
    if any(label_format.has_versus_signal(c) for c in containers):
        return "versus"
    for container in containers:
        explicit = label_format.normalize_screen_type(
            container.get("screen_type"))
        if explicit != "unknown":
            return explicit
    for container in containers:
        discord = container.get("discord")
        fmt = str(discord.get("format") or "") \
            if isinstance(discord, dict) else ""
        screen_type = label_format.normalize_screen_type(fmt)
        if screen_type != "unknown":
            return screen_type
    players = (pair.get("label") or {}).get("players")
    if isinstance(players, list) and players:
        return "multi" if len(players) > 1 else "single"
    return "unknown"


def _dimension_value(pair, dimension):
    value = pair["_sampling"][dimension]
    if dimension == "screen_type":
        return label_format.normalize_screen_type(value)
    return value


def load_manifest_representatives(path):
    """manifest を読み、代表レコードを sha256 で引ける形にする。"""
    path = Path(path)
    if not path.is_file():
        raise ReplaySamplingError(f"manifest が見つかりません: {path}")
    try:
        with open(path, encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError) as e:
        raise ReplaySamplingError(
            f"manifest を読めません: {path}: {e}") from e
    records = manifest.get("records") if isinstance(manifest, dict) else None
    if not isinstance(records, list):
        raise ReplaySamplingError(
            f"manifest に records 配列がありません: {path}")
    representatives = {}
    representative_count = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("evaluation_representative") is not True:
            continue
        representative_count += 1
        sha256 = str(record.get("sha256") or "").strip().lower()
        if not sha256:
            image_id = str(record.get("image_id") or "")
            if image_id.startswith("sha256:"):
                sha256 = image_id.removeprefix("sha256:").lower()
        if sha256 and sha256 not in representatives:
            representatives[sha256] = record
    return {
        "records": len(records),
        # 同じSHAの代表レコードが複数あっても候補は1件に一意化する。
        # 件数照合は一意な代表SHAを基準にする。
        "representative_count": len(representatives),
        "representative_record_count": representative_count,
        "by_sha256": representatives,
        "dataset_version": manifest.get("dataset_version"),
    }


def _normalized_label_source(label):
    if not isinstance(label, dict):
        return None
    source = str(label.get("source") or "").strip().lower()
    if source in ("manual", "community"):
        return source
    if source in ("ocr-confirmed", "ocr_confirmed",
                  "prediction-confirmed", "prediction_confirmed"):
        return "ocr-confirmed"
    return "unknown"


def _prediction_status(prediction):
    if not isinstance(prediction, dict):
        return "missing"
    results = prediction.get("results")
    if not isinstance(results, list) or not results:
        return "empty_results"
    if any(isinstance(r, dict) and r.get("error") for r in results):
        return "error_rows"
    return "present"


def _representative_pair_key(entry):
    """同一SHAのpairから代表に最も近いものを決定的に選ぶキー。

    manifestのrelative_pathは長いIDがredacted化されるため完全一致
    しないことがある。その場合は品質・ラベルsource・予測状態の
    一致、予測あり、ファイル名順で決める。選択したpairのラベルは
    そのまま使い、別pairのラベルと混ぜない。
    """
    pair = entry["pair"]
    record = entry.get("record") or {}
    relative_path = str(record.get("relative_path") or "")
    relative_name = relative_path.rsplit("/", 1)[-1]
    quality_rank = {"A": 0, "B": 1, "C": 2}.get(
        _label_quality(pair.get("label")), 3)
    return (
        0 if relative_name and relative_name == pair["image"] else 1,
        0 if relative_path.startswith("images/") else 1,
        0 if record.get("label_quality") == _label_quality(
            pair.get("label")) else 1,
        0 if record.get("label_source") == _normalized_label_source(
            pair.get("label")) else 1,
        0 if record.get("prediction_status") == _prediction_status(
            pair.get("prediction")) else 1,
        quality_rank,
        0 if isinstance(pair.get("prediction"), dict) else 1,
        pair["image"],
    )


def annotate_pairs(images_dir, pairs, manifest_path=None,
                   dedupe_candidates=None):
    """各 pair に _sha256 / _sampling を付け、候補と診断情報を返す。

    manifest 指定時は代表画像に対応する pair だけを候補にし、同一SHAの
    pairファイルが複数あっても代表pairを1件だけ残す。manifestなしでも
    dedupe_candidates=True（層別選択）なら同一SHAを一意化する。
    単純上限・全件リプレイの既定挙動を変えないため、manifestなしの
    既定では一意化しない。
    backfill 原本など labeling/images に対応 pair が無い代表は
    unavailable として数え、黙って落とさない。
    """
    images_dir = Path(images_dir)
    metrics = evaluation.evaluate_pairs(pairs)
    details = {d["image"]: d for d in metrics["details"]}
    manifest = (
        load_manifest_representatives(manifest_path)
        if manifest_path else None)
    if dedupe_candidates is None:
        dedupe_candidates = manifest is not None

    entries = []
    matched_representatives = set()
    for pair in pairs:
        path = images_dir / pair["image"]
        try:
            sha256 = _sha256_file(path)
        except OSError as e:
            raise ReplaySamplingError(
                f"画像を読めません: {path}: {e}") from e
        pair["_sha256"] = sha256
        tags = _failure_tags(pair, details.get(pair["image"]))
        record = None
        if manifest is not None:
            record = manifest["by_sha256"].get(sha256)
            if record is None:
                continue
            matched_representatives.add(sha256)
        if record is not None:
            metadata = {
                "label_quality": str(
                    record.get("label_quality") or "unknown"),
                "split": str(record.get("split") or "unknown"),
                "era": str(record.get("era_bucket") or "unknown"),
                "aspect": str(record.get("aspect_bucket") or "unknown"),
                # 旧 manifest の medley は single へ寄せ、pair 側の
                # versus 判定があれば manifest の single より優先する。
                "screen_type": (
                    "versus" if _screen_type(pair) == "versus"
                    else label_format.normalize_screen_type(
                        record.get("screen_type"))),
                "source_kind": str(
                    record.get("source_kind") or "unknown"),
                "group_id": record.get("group_id"),
            }
        else:
            metadata = {
                "label_quality": _label_quality(pair.get("label")),
                "split": "unknown",
                "era": _posted_year(pair, path),
                "aspect": _image_aspect(path),
                "screen_type": _screen_type(pair),
                "source_kind": "labeling-images",
                "group_id": None,
            }
        metadata["failure_tags"] = sorted(tags)
        metadata["primary_failure"] = _primary_failure(tags)
        pair["_sampling"] = metadata
        entries.append({
            "pair": pair,
            "record": record,
            "sha256": sha256,
        })

    duplicate_pair_excluded = 0
    if dedupe_candidates:
        by_sha256 = defaultdict(list)
        for entry in entries:
            by_sha256[entry["sha256"]].append(entry)
        candidates = [
            sorted(group, key=_representative_pair_key)[0]["pair"]
            for group in by_sha256.values()
        ]
        duplicate_pair_excluded = len(entries) - len(candidates)
    else:
        candidates = [entry["pair"] for entry in entries]

    candidates.sort(key=lambda p: p["image"])
    info = {
        "pair_total": len(pairs),
        "matched_pair_total": len(entries),
        "candidate_total": len(candidates),
        "duplicate_pair_excluded": duplicate_pair_excluded,
        "manifest": None,
        "manifest_unavailable": 0,
    }
    if manifest is not None:
        unavailable = (
            manifest["representative_count"]
            - len(matched_representatives))
        info["manifest"] = {
            "records": manifest["records"],
            "representatives": manifest["representative_count"],
            "representative_records": manifest[
                "representative_record_count"],
            "dataset_version": manifest["dataset_version"],
        }
        info["manifest_unavailable"] = unavailable
    return candidates, info

def _seed_rank(seed, pair):
    key = pair.get("_sha256") or pair["image"]
    digest = hashlib.sha256(f"{seed}:{key}".encode()).hexdigest()
    return int(digest[:16], 16) / float(1 << 64)


def _stratum(pair):
    metadata = pair["_sampling"]
    return (metadata["label_quality"], metadata["primary_failure"])


def _stratum_priority(stratum):
    quality, failure = stratum
    quality_rank = {"A": 0, "B": 1, "C": 2}.get(quality, 3)
    failure_rank = (
        _FAILURE_PRIORITY.index(failure)
        if failure in _FAILURE_PRIORITY else len(_FAILURE_PRIORITY))
    return (failure_rank, quality_rank, stratum)


def _allocate_strata(strata, limit):
    """品質×主要失敗タグへ比例配分する。

    上限が層数以上なら非空層へ最低1件。残りは層サイズ比例の
    最大剰余法で配り、層サイズを超えない。
    上限が層数未満なら、失敗の重さと品質の優先順に1件ずつ配る。
    """
    allocation = {stratum: 0 for stratum in strata}
    if limit <= 0 or not strata:
        return allocation
    if limit < len(strata):
        ordered = sorted(
            strata,
            key=lambda s: (_stratum_priority(s), -len(strata[s])))
        for stratum in ordered[:limit]:
            allocation[stratum] = 1
        return allocation

    for stratum in strata:
        allocation[stratum] = 1
    remaining = limit - len(strata)
    total = sum(len(items) for items in strata.values())
    while remaining > 0:
        eligible = [
            s for s in strata if allocation[s] < len(strata[s])]
        if not eligible:
            break
        # 比例目標との不足が大きい層から1件ずつ。決定的な同点処理。
        def deficit(stratum):
            target = limit * len(strata[stratum]) / total
            return target - allocation[stratum]

        chosen = sorted(
            eligible,
            key=lambda s: (-deficit(s), _stratum_priority(s)))[0]
        allocation[chosen] += 1
        remaining -= 1
    return allocation


def _unique_stratified_candidates(candidates):
    """層別選択用に同一SHA・同一groupを1件へ一意化する。

    annotate_pairsで既に代表pairが選ばれている場合はそれを尊重し、
    直接候補を渡された場合もファイル名順で決定的に選ぶ。
    """
    unique = []
    seen_sha256 = set()
    seen_groups = set()

    def representative_key(pair):
        metadata = pair.get("_sampling") or {}
        quality_rank = {"A": 0, "B": 1, "C": 2}.get(
            metadata.get("label_quality"), 3)
        failure = metadata.get("primary_failure")
        failure_rank = (
            _FAILURE_PRIORITY.index(failure)
            if failure in _FAILURE_PRIORITY
            else len(_FAILURE_PRIORITY))
        return (quality_rank, failure_rank, pair["image"])

    for pair in sorted(candidates, key=representative_key):
        sha256 = pair.get("_sha256")
        group_id = (pair.get("_sampling") or {}).get("group_id")
        if sha256 and sha256 in seen_sha256:
            continue
        if group_id and group_id in seen_groups:
            continue
        if sha256:
            seen_sha256.add(sha256)
        if group_id:
            seen_groups.add(group_id)
        unique.append(pair)
    return sorted(unique, key=lambda p: p["image"])


def _shuffle_order(pairs, seed):
    """seed由来の決定的シャッフル順。打ち切り時も完了分が代表になる。"""
    return sorted(
        pairs, key=lambda p: (_seed_rank(seed, p), p["image"]))


def select_pairs(candidates, limit=None, stratified=False,
                 seed=DEFAULT_SEED):
    """上限・層別条件で候補を選ぶ。

    層別選択の戻り値はseed由来のシャッフル順（実行順）。選択集合は
    従来の層別選択と同じで、順序だけがファイル名順と異なる。
    """
    ordered = sorted(candidates, key=lambda p: p["image"])
    if limit is not None and (not isinstance(limit, int)
                              or isinstance(limit, bool) or limit <= 0):
        raise ReplaySamplingError("limit は正の整数で指定してください")
    if not stratified:
        return ordered[:limit] if limit is not None else ordered
    if limit is None:
        raise ReplaySamplingError(
            "--stratified には --limit の指定が必要です")
    ordered = _unique_stratified_candidates(ordered)
    if limit >= len(ordered):
        return _shuffle_order(ordered, seed)

    strata = defaultdict(list)
    for pair in ordered:
        strata[_stratum(pair)].append(pair)
    allocation = _allocate_strata(strata, limit)
    remaining_allocation = dict(allocation)
    selected = {}
    selected_counts = {
        dimension: Counter()
        for dimension in ("era", "aspect", "screen_type", "split")
    }
    dimension_totals = {
        dimension: Counter(
            _dimension_value(pair, dimension) for pair in ordered)
        for dimension in selected_counts
    }

    def add(pair):
        selected[pair["image"]] = pair
        for dimension, counter in selected_counts.items():
            counter[_dimension_value(pair, dimension)] += 1

    def rarity_score(pair):
        score = 0.0
        for dimension in selected_counts:
            value = _dimension_value(pair, dimension)
            total = dimension_totals[dimension][value]
            score += -math.log(total / len(ordered)) if total else 0.0
        return score

    # 希少・重要層を先に1件ずつ確保する。1枚で複数カテゴリを
    # 満たせる候補を優先し、同点は希少な副次属性と seed で決める。
    for _name, predicate in _IMPORTANT_CATEGORIES:
        if len(selected) >= limit:
            break
        if any(predicate(pair["_sampling"])
               for pair in selected.values()):
            continue
        pool = [
            pair for pair in ordered
            if pair["image"] not in selected
            and predicate(pair["_sampling"])
        ]
        if not pool:
            continue
        uncovered = [
            pred for _cat, pred in _IMPORTANT_CATEGORIES
            if not any(pred(pair["_sampling"])
                       for pair in selected.values())
        ]

        def mandatory_key(pair):
            coverage = sum(
                1 for pred in uncovered if pred(pair["_sampling"]))
            return (-coverage, -rarity_score(pair),
                    _seed_rank(seed, pair), pair["image"])

        chosen = sorted(pool, key=mandatory_key)[0]
        add(chosen)
        stratum = _stratum(chosen)
        if remaining_allocation.get(stratum, 0) > 0:
            remaining_allocation[stratum] -= 1
        else:
            # 比例配分外から確保した分は、残枠が最も多い層から引く。
            donors = [
                s for s, count in remaining_allocation.items()
                if count > 0 and s != stratum
            ]
            if donors:
                donor = sorted(
                    donors,
                    key=lambda s: (-remaining_allocation[s],
                                   _stratum_priority(s)))[0]
                remaining_allocation[donor] -= 1

    # 残りは主層の配分内で、時期・アスペクト比・画面種別・split の
    # 未充足値を優先して埋める。seed は同程度の候補間の選択を変える。
    while len(selected) < limit:
        pool = [
            pair for pair in ordered
            if pair["image"] not in selected
            and remaining_allocation.get(_stratum(pair), 0) > 0
        ]
        if not pool:
            # 配分計算と重要層確保の端数で枠が残った場合の保険。
            pool = [
                pair for pair in ordered
                if pair["image"] not in selected
            ]
            if not pool:
                break

        def fill_key(pair):
            novelty = 0.0
            for dimension, counter in selected_counts.items():
                value = _dimension_value(pair, dimension)
                novelty += 1.0 / (1 + counter[value])
            stratum = _stratum(pair)
            deficit_ratio = (
                remaining_allocation.get(stratum, 0)
                / max(1, allocation.get(stratum, 0)))
            score = novelty + deficit_ratio
            # seed の影響は小さい揺らぎに留め、希少層の優先を壊さない。
            score += (1.0 - _seed_rank(seed, pair)) * 0.01
            return (-score, pair["image"])

        chosen = sorted(pool, key=fill_key)[0]
        add(chosen)
        stratum = _stratum(chosen)
        if remaining_allocation.get(stratum, 0) > 0:
            remaining_allocation[stratum] -= 1

    return _shuffle_order(list(selected.values()), seed)


def _hard_priority_key(seed, pair):
    """例外・難ケース優先の並び替えキー。小さいほど優先。"""
    metadata = pair["_sampling"]
    aspect = metadata["aspect"]
    screen_type = label_format.normalize_screen_type(
        metadata["screen_type"])
    failure = metadata["primary_failure"]
    failure_rank = (
        _FAILURE_PRIORITY.index(failure)
        if failure in _FAILURE_PRIORITY else len(_FAILURE_PRIORITY))
    # 難ケースとしては未検証のBを検証済みAより先に見る。
    quality_rank = {"B": 0, "A": 1, "C": 2}.get(
        metadata["label_quality"], 3)
    era = metadata["era"]
    era_rank = int(era) if era.isdigit() else 9999
    # medley は投稿形式なので例外扱いしない（single と同じ）。
    if aspect == "portrait" or screen_type in ("multi", "versus"):
        tier = 0
    elif failure != "success":
        tier = 1
    elif (metadata["label_quality"] in ("A", "B")
          or era_rank <= 2023 or aspect == "squareish"):
        tier = 2
    else:
        tier = 3
    return (tier, failure_rank, quality_rank, era_rank,
            _seed_rank(seed, pair), pair["image"])


def select_complement_hard(candidates, limit, base_seed,
                           seed=DEFAULT_SEED):
    """1回目の補集合＋例外・難ケースでlimit件を選ぶ。

    候補全体から base_seed の層別limit件（=1回目）を再現し、その
    補集合を全件入れる。補集合がlimit未満なら不足分を1回目の選択内
    から例外・難ケース優先で埋める。補集合がlimit以上なら補集合から
    層別limit件。候補がlimit未満なら全件。戻り値は
    (seedシャッフル順の選択, 内訳dict)。
    """
    if not isinstance(limit, int) or isinstance(limit, bool) \
            or limit <= 0:
        raise ReplaySamplingError("limit は正の整数で指定してください")
    ordered = _unique_stratified_candidates(
        sorted(candidates, key=lambda p: p["image"]))
    base = select_pairs(
        ordered, limit=limit, stratified=True, seed=base_seed)
    base_names = {p["image"] for p in base}
    complement = [p for p in ordered if p["image"] not in base_names]
    stats = {
        "candidate_total": len(ordered),
        "base_selected": len(base),
        "complement_total": len(complement),
        "complement_selected": 0,
        "hard_fill": 0,
    }
    if len(ordered) <= limit:
        stats["complement_selected"] = len(complement)
        return _shuffle_order(ordered, seed), stats
    if len(complement) >= limit:
        selected = select_pairs(
            complement, limit=limit, stratified=True, seed=seed)
        stats["complement_selected"] = len(selected)
        return selected, stats
    fill_count = limit - len(complement)
    fill = sorted(
        base, key=lambda p: _hard_priority_key(seed, p))[:fill_count]
    stats["complement_selected"] = len(complement)
    stats["hard_fill"] = len(fill)
    return _shuffle_order(complement + fill, seed), stats


def breakdown(pairs):
    """選択結果の層別内訳を返す。"""
    result = {}
    for dimension in (
            "label_quality", "split", "primary_failure", "era",
            "aspect", "screen_type", "source_kind"):
        result[dimension] = dict(sorted(Counter(
            _dimension_value(pair, dimension) for pair in pairs).items()))
    tags = Counter()
    for pair in pairs:
        tags.update(pair["_sampling"]["failure_tags"])
    result["failure_tags"] = dict(sorted(tags.items()))
    return result
