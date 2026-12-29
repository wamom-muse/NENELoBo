#!/usr/bin/env python3
"""保存済みPhase 1トレースを集計分析するCLI。

300件トレースから最初のチューニング仮説を選ぶための集計だけを出す。
生トレース／ラベルにはファイル名やDiscord ID等が混ざり得るため、
image_id・ファイル名・曲名・候補曲名・labeled_by・author IDは出力しない。

例:
  python trace_analyze.py /app/data/labeling/tuning/traces-300.jsonl \
      --manifest /app/data/labeling/tuning/phase0/manifest.json
  python trace_analyze.py traces.jsonl --manifest manifest.json --json

split別の見方:
  devで仮説を作り、validationで確認する。testはholdoutであり、
  チューニング判断には使わない。
"""

import argparse
import json
import math
import re
import statistics
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import label_format  # noqa: E402
import trace_cache  # noqa: E402

COUNT_KEYS = trace_cache.COUNT_KEYS
SPLITS = ("dev", "validation", "test", "unknown")
_LABEL_RETRY_STAGE = "label_detection_preprocess_retry"
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_YEAR_RE = re.compile(r"^(20\d{2})")


class TraceAnalyzeError(ValueError):
    pass


def _safe_token(value, default="unknown"):
    if value is None:
        return default
    text = str(value).strip()
    return text if _SAFE_TOKEN_RE.fullmatch(text) else default


def _norm_title(value):
    if value is None:
        return None
    text = unicodedata.normalize("NFC", str(value)).strip()
    return text or None


def _norm_difficulty(value):
    return label_format.normalize_difficulty(value)


def _counter_dict(counter):
    return {key: counter[key] for key in sorted(counter)}


def _aspect_bucket(ratio):
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        return "unknown"
    if ratio <= 0:
        return "unknown"
    if ratio < 0.9:
        return "portrait"
    if ratio < 1.2:
        return "squareish"
    if ratio < 1.6:
        return "landscape"
    if ratio < 1.9:
        return "wide_16_9"
    return "ultrawide"


def _screen_dimension(value):
    # 画面種別は single/multi/versus/unknown。medley は投稿形式なので
    # single へ寄せる（旧 manifest の medley もここで吸収する）。
    return label_format.normalize_screen_type(value)


def _chart_type(trace, label, manifest_record, pred_rows):
    """譜面種別（official/custom/unknown）を集計用に取り出す。

    calc 側が chart_type を出す前は記録が無いため unknown になる。
    trace → label → manifest の順で、最初に読めた値を採用する。
    """
    candidates = [trace.get("chart_type")]
    final = trace.get("final")
    if isinstance(final, dict):
        candidates.append(final.get("chart_type"))
    candidates.extend(row.get("chart_type") for row in pred_rows)
    if isinstance(label, dict):
        candidates.append(label.get("chart_type"))
        prediction = label.get("prediction")
        if isinstance(prediction, dict):
            candidates.append(prediction.get("chart_type"))
    if manifest_record:
        candidates.append(manifest_record.get("chart_type"))
    for candidate in candidates:
        chart_type = label_format.normalize_chart_type(candidate)
        if chart_type != "unknown":
            return chart_type
    return "unknown"


def _label_quality(label, manifest_record):
    if manifest_record:
        quality = str(
            manifest_record.get("label_quality") or "").strip().upper()
        if quality in ("A", "B", "C", "X"):
            return quality
    if not isinstance(label, dict):
        return "unknown"
    explicit = str(label.get("label_quality") or "").strip().upper()
    if explicit in ("A", "B", "C", "X"):
        return explicit
    source = str(label.get("source") or "").strip().lower()
    if source in (
            "ocr-confirmed", "ocr_confirmed",
            "prediction-confirmed", "prediction_confirmed"):
        return "C"
    if source in ("manual", "community"):
        return "B"
    return "unknown"


def _era(label, manifest_record):
    if manifest_record:
        era = _safe_token(manifest_record.get("era_bucket"))
        if era != "unknown":
            return era
        posted_at = manifest_record.get("posted_at")
        if isinstance(posted_at, str):
            match = _YEAR_RE.match(posted_at)
            if match:
                return match.group(1)
    if isinstance(label, dict):
        prediction = label.get("prediction")
        containers = [label]
        if isinstance(prediction, dict):
            containers.append(prediction)
            for key in ("backfill", "discord"):
                nested = prediction.get(key)
                if isinstance(nested, dict):
                    containers.append(nested)
        for container in containers:
            for key in ("postedAt", "posted_at"):
                value = container.get(key)
                if isinstance(value, str):
                    match = _YEAR_RE.match(value)
                    if match:
                        return match.group(1)
    return "unknown"


def _source_kind(label, manifest_record):
    if manifest_record:
        source = _safe_token(manifest_record.get("source_kind"))
        if source != "unknown":
            return source
    if isinstance(label, dict):
        prediction = label.get("prediction")
        if isinstance(prediction, dict) and isinstance(
                prediction.get("backfill"), dict):
            return "backfill"
    return "unknown"


def _sha256_from_record(record):
    image_id = str(record.get("image_id") or "").strip().lower()
    if image_id.startswith("sha256:"):
        image_id = image_id.removeprefix("sha256:")
    if _SHA_RE.fullmatch(image_id):
        return image_id
    sha256 = str(record.get("sha256") or "").strip().lower()
    return sha256 if _SHA_RE.fullmatch(sha256) else None


def load_manifest(path):
    """manifestをsha256で引ける形にする。代表レコードを優先する。"""
    if path is None:
        return {
            "provided": False,
            "records": 0,
            "representative_records": 0,
            "by_sha256": {},
            "dataset_version": None,
        }
    path = Path(path)
    try:
        with open(path, encoding="utf-8") as f:
            manifest = json.load(f)
    except OSError as e:
        raise TraceAnalyzeError(f"manifestを読めません: {e}") from e
    except ValueError as e:
        raise TraceAnalyzeError(
            f"manifestがJSONとして読めません: {e}") from e
    records = manifest.get("records") if isinstance(manifest, dict) else None
    if not isinstance(records, list):
        raise TraceAnalyzeError("manifestにrecords配列がありません")

    def priority(record):
        quality = str(record.get("label_quality") or "").upper()
        return (
            0 if record.get("evaluation_representative") is True else 1,
            {"A": 0, "B": 1, "C": 2}.get(quality, 3),
            0 if record.get("label_status") == "labeled" else 1,
        )

    by_sha256 = {}
    representative_records = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("evaluation_representative") is True:
            representative_records += 1
        sha256 = _sha256_from_record(record)
        if not sha256:
            continue
        current = by_sha256.get(sha256)
        if current is None or priority(record) < priority(current):
            by_sha256[sha256] = record
    return {
        "provided": True,
        "records": len(records),
        "representative_records": representative_records,
        "unique_sha256": len(by_sha256),
        "by_sha256": by_sha256,
        "dataset_version": _safe_token(
            manifest.get("dataset_version"), default=None),
    }


def _pred_rows(trace):
    final = trace.get("final") or {}
    results = final.get("results") if isinstance(final, dict) else None
    if not isinstance(results, list):
        return []
    rows = [row for row in results if isinstance(row, dict)]
    if rows and all(isinstance(row.get("player"), int) for row in rows):
        rows = sorted(rows, key=lambda row: row["player"])
    return rows


def _truth_rows(label):
    if not isinstance(label, dict):
        return []
    normalized = label_format.normalize_label(label)
    rows = normalized.get("players") if isinstance(normalized, dict) else None
    if not isinstance(rows, list):
        return []
    return [row if isinstance(row, dict) else {} for row in rows]


def _counts_tuple(row):
    if not isinstance(row, dict):
        return None
    values = []
    for key in COUNT_KEYS:
        value = row.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        values.append(value)
    return tuple(values)


def _candidate_values(candidate):
    if not isinstance(candidate, dict):
        return None
    values = candidate.get("values")
    if not isinstance(values, list) or len(values) != len(COUNT_KEYS):
        return None
    if any(not isinstance(v, int) or isinstance(v, bool) for v in values):
        return None
    return tuple(values)


def _record_view(record, manifest_by_sha256):
    trace = record["trace"]
    label = record.get("label") if isinstance(record.get("label"), dict) else None
    image_id = str(trace.get("image_id") or "").strip().lower()
    sha256 = image_id.removeprefix("sha256:")
    manifest_record = (
        manifest_by_sha256.get(sha256)
        if _SHA_RE.fullmatch(sha256) else None)
    pred_rows = _pred_rows(trace)
    truth_rows = _truth_rows(label)
    truth_title = _norm_title(label.get("song_title")) if label else None
    pred_title = _norm_title(pred_rows[0].get("song_title")) if pred_rows else None
    if label is None:
        title_status = "unlabeled"
    elif pred_title is None:
        title_status = "null"
    elif pred_title == truth_title:
        title_status = "match"
    else:
        title_status = "wrong"

    difficulty_rows = []
    counts_rows = []
    full_match = label is not None and title_status == "match"
    if len(pred_rows) != len(truth_rows):
        full_match = False
    for index, truth in enumerate(truth_rows):
        pred = pred_rows[index] if index < len(pred_rows) else {}
        truth_difficulty = _norm_difficulty(truth.get("difficulty"))
        pred_difficulty = _norm_difficulty(pred.get("song_difficulty"))
        if truth_difficulty is None:
            difficulty_status = "unknown_truth"
        elif pred_difficulty is None:
            difficulty_status = "null"
            full_match = False
        elif pred_difficulty == truth_difficulty:
            difficulty_status = "match"
        else:
            difficulty_status = "wrong"
            full_match = False
        difficulty_rows.append({
            "index": index,
            "truth": truth_difficulty,
            "pred": pred_difficulty,
            "status": difficulty_status,
            "pred_row": pred,
            "truth_row": truth,
        })
        truth_counts = _counts_tuple(truth)
        pred_counts = _counts_tuple(pred)
        counts_match = (
            truth_counts is not None and pred_counts == truth_counts)
        if not counts_match:
            full_match = False
        counts_rows.append({
            "index": index,
            "truth": truth_counts,
            "pred": pred_counts,
            "match": counts_match,
        })

    failure_tags = set()
    if label is not None:
        if not pred_rows:
            failure_tags.add("no_result")
        if any(row.get("error") for row in pred_rows):
            failure_tags.add("error_row")
        if title_status == "null":
            failure_tags.add("title_null")
        elif title_status == "wrong":
            failure_tags.add("title_wrong")
        if any(row["status"] == "null" for row in difficulty_rows):
            failure_tags.add("difficulty_null")
        if any(row["status"] == "wrong" for row in difficulty_rows):
            failure_tags.add("difficulty_wrong")
        if len(pred_rows) != len(truth_rows):
            failure_tags.add("player_count_mismatch")
        if any(not row["match"] for row in counts_rows) or (
                len(pred_rows) > len(truth_rows)):
            failure_tags.add("counts_mismatch")
        if not full_match and not failure_tags:
            failure_tags.add("full_mismatch_other")

    primary_failure = "unlabeled" if label is None else "success"
    for tag in (
            "no_result", "title_null", "difficulty_null", "error_row",
            "title_wrong", "difficulty_wrong", "player_count_mismatch",
            "counts_mismatch", "full_mismatch_other"):
        if tag in failure_tags:
            primary_failure = tag
            break

    split = "unknown"
    if manifest_record:
        candidate = str(manifest_record.get("split") or "").strip().lower()
        if candidate in SPLITS:
            split = candidate
    image = trace.get("image") or {}
    aspect = "unknown"
    if manifest_record:
        aspect = _safe_token(manifest_record.get("aspect_bucket"))
    if aspect == "unknown":
        aspect = _aspect_bucket(image.get("aspect_ratio"))
    # ランクマは manifest では single に埋もれるため、trace 側の
    # screen_type / performance.layout / versus_check 陽性を優先する。
    if label_format.has_versus_signal(trace) or (
            label is not None
            and label_format.has_versus_signal(label)):
        screen_type = "versus"
    else:
        screen_type = "unknown"
        if manifest_record:
            screen_type = _screen_dimension(
                manifest_record.get("screen_type"))
        if screen_type == "unknown":
            screen_type = _screen_dimension(trace.get("screen_type"))

    return {
        "trace": trace,
        "label": label,
        "manifest_record": manifest_record,
        "manifest_matched": manifest_record is not None,
        "split": split,
        "era": _era(label, manifest_record),
        "aspect": aspect,
        "screen_type": screen_type,
        "chart_type": _chart_type(
            trace, label, manifest_record, pred_rows),
        "label_quality": _label_quality(label, manifest_record),
        "source_kind": _source_kind(label, manifest_record),
        "primary_failure": primary_failure,
        "failure_tags": failure_tags,
        "pred_rows": pred_rows,
        "truth_rows": truth_rows,
        "truth_title": truth_title,
        "pred_title": pred_title,
        "title_status": title_status,
        "difficulty_rows": difficulty_rows,
        "counts_rows": counts_rows,
        "full_match": bool(full_match),
    }


def _empty_summary():
    return {
        "records": 0,
        "labeled": 0,
        "unlabeled": 0,
        "title": Counter(),
        "difficulty": Counter(),
        "full_match": 0,
        "no_result": 0,
        "no_player_candidates": 0,
        "player_count_mismatch": 0,
        "error_row_images": 0,
        "counts_rows_match": 0,
        "counts_rows_total": 0,
    }


def _add_summary(summary, view):
    summary["records"] += 1
    if view["label"] is None:
        summary["unlabeled"] += 1
        return
    summary["labeled"] += 1
    summary["title"][view["title_status"]] += 1
    for row in view["difficulty_rows"]:
        summary["difficulty"][row["status"]] += 1
    if view["full_match"]:
        summary["full_match"] += 1
    if not view["pred_rows"]:
        summary["no_result"] += 1
    if not (view["trace"].get("players") or []):
        summary["no_player_candidates"] += 1
    if len(view["pred_rows"]) != len(view["truth_rows"]):
        summary["player_count_mismatch"] += 1
    if any(row.get("error") for row in view["pred_rows"]):
        summary["error_row_images"] += 1
    summary["counts_rows_total"] += len(view["counts_rows"])
    summary["counts_rows_match"] += sum(
        1 for row in view["counts_rows"] if row["match"])


def _public_summary(summary):
    title = summary["title"]
    difficulty = summary["difficulty"]
    return {
        "records": summary["records"],
        "labeled": summary["labeled"],
        "unlabeled": summary["unlabeled"],
        "title": {
            "match": title["match"],
            "null": title["null"],
            "wrong": title["wrong"],
            "total": summary["labeled"],
        },
        "difficulty": {
            "match": difficulty["match"],
            "null": difficulty["null"],
            "wrong": difficulty["wrong"],
            "total": (
                difficulty["match"] + difficulty["null"]
                + difficulty["wrong"]),
            "unknown_truth": difficulty["unknown_truth"],
        },
        "full_match": {
            "match": summary["full_match"],
            "total": summary["labeled"],
        },
        "no_result": summary["no_result"],
        "no_player_candidates": summary["no_player_candidates"],
        "player_count_mismatch": summary["player_count_mismatch"],
        "error_row_images": summary["error_row_images"],
        "counts_rows": {
            "match": summary["counts_rows_match"],
            "total": summary["counts_rows_total"],
        },
    }


def _summarize_groups(views, key):
    groups = defaultdict(_empty_summary)
    for view in views:
        _add_summary(groups[view[key]], view)
    return {
        name: _public_summary(groups[name])
        for name in sorted(groups)
    }


def _rank_band(rank):
    if rank is None:
        return "absent"
    if rank <= 3:
        return str(rank)
    if rank <= 5:
        return "4-5"
    if rank <= 10:
        return "6-10"
    return "11+"


def _jacket_distance_band(distance):
    if not isinstance(distance, (int, float)) or isinstance(distance, bool):
        return "unknown"
    if distance <= 8:
        return "<=8"
    if distance <= 16:
        return "9-16"
    if distance <= 24:
        return "17-24"
    if distance <= 40:
        return "25-40"
    return "41+"


def _title_distance_band(distance):
    if not isinstance(distance, (int, float)) or isinstance(distance, bool):
        return "none"
    if distance <= 2:
        return str(int(distance)) if float(distance).is_integer() else "<=2"
    if distance == 3:
        return "3"
    if distance <= 5:
        return "4-5"
    return "6+"


def _phrase_length_band(length):
    if not isinstance(length, (int, float)) or isinstance(length, bool):
        return "none"
    if length <= 2:
        return "<=2"
    if length == 3:
        return "3"
    if length <= 5:
        return "4-5"
    return "6+"


def _selected_titles(trace):
    jacket = trace.get("jacket") or {}
    title = trace.get("title") or {}
    arbitration = trace.get("arbitration") or {}
    jacket_selected = _norm_title(
        jacket.get("selected") or arbitration.get("jacket_title"))
    ocr_selected = _norm_title(
        title.get("ocr_selected") or arbitration.get("ocr_title"))
    return jacket_selected, ocr_selected


def _title_failure_analysis(views):
    failures = [
        view for view in views
        if view["title_status"] in ("null", "wrong")
    ]
    result = {
        "total": len(failures),
        "null": sum(1 for v in failures if v["title_status"] == "null"),
        "wrong": sum(1 for v in failures if v["title_status"] == "wrong"),
        "presence": Counter(),
        "jacket_truth_rank_band": Counter(),
        "jacket_truth_distance_band": Counter(),
        "jacket_reason": Counter(),
        "ocr_truth_rank_band": Counter(),
        "ocr_truth_method": Counter(),
        "ocr_truth_distance_band": Counter(),
        "ocr_truth_phrase_length_band": Counter(),
        "ocr_reason": Counter(),
        "arbitration": Counter(),
        "primary_arbitration": Counter(),
        "truncated_among_neither": Counter(),
    }
    for view in failures:
        trace = view["trace"]
        truth = view["truth_title"]
        jacket = trace.get("jacket") or {}
        title = trace.get("title") or {}
        jacket_candidates = [
            c for c in jacket.get("candidates") or []
            if isinstance(c, dict) and _norm_title(c.get("title"))
        ]
        jacket_candidates.sort(key=lambda c: (
            c.get("distance", 10 ** 9), _norm_title(c.get("title")) or ""))
        jacket_truth = [
            (index + 1, candidate)
            for index, candidate in enumerate(jacket_candidates)
            if _norm_title(candidate.get("title")) == truth
        ]
        ocr_candidates = [
            c for c in title.get("candidates") or []
            if isinstance(c, dict) and _norm_title(c.get("title"))
        ]
        ocr_truth = [
            (index + 1, candidate)
            for index, candidate in enumerate(ocr_candidates)
            if _norm_title(candidate.get("title")) == truth
        ]

        if jacket_truth and ocr_truth:
            presence = "both"
        elif jacket_truth:
            presence = "jacket_only"
        elif ocr_truth:
            presence = "ocr_only"
        else:
            presence = "neither"
        result["presence"][presence] += 1
        if presence == "neither":
            if jacket.get("truncated"):
                result["truncated_among_neither"]["jacket"] += 1
            if title.get("truncated"):
                result["truncated_among_neither"]["ocr"] += 1
            if not jacket.get("truncated") and not title.get("truncated"):
                result["truncated_among_neither"]["none"] += 1

        if jacket_truth:
            rank, candidate = jacket_truth[0]
            result["jacket_truth_rank_band"][_rank_band(rank)] += 1
            result["jacket_truth_distance_band"][
                _jacket_distance_band(candidate.get("distance"))] += 1
        else:
            result["jacket_truth_rank_band"]["absent"] += 1
            result["jacket_truth_distance_band"]["absent"] += 1
        result["jacket_reason"][_safe_token(jacket.get("reason"))] += 1

        if ocr_truth:
            rank, candidate = ocr_truth[0]
            result["ocr_truth_rank_band"][_rank_band(rank)] += 1
            result["ocr_truth_method"][
                _safe_token(candidate.get("method"))] += 1
            result["ocr_truth_distance_band"][
                _title_distance_band(candidate.get("distance"))] += 1
            result["ocr_truth_phrase_length_band"][
                _phrase_length_band(candidate.get("phrase_length"))] += 1
        else:
            result["ocr_truth_rank_band"]["absent"] += 1
            result["ocr_truth_method"]["absent"] += 1
            result["ocr_truth_distance_band"]["absent"] += 1
            result["ocr_truth_phrase_length_band"]["absent"] += 1
        result["ocr_reason"][_safe_token(title.get("ocr_reason"))] += 1

        primary = (trace.get("arbitration") or {}).get(
            "primary_arbitration") or {}
        if primary.get("conflict"):
            result["primary_arbitration"][
                _safe_token(primary.get("reason"))] += 1
        jacket_selected, ocr_selected = _selected_titles(trace)
        jacket_wrong = (
            jacket_selected is not None and jacket_selected != truth)
        ocr_wrong = ocr_selected is not None and ocr_selected != truth
        if jacket_wrong and ocr_truth:
            result["arbitration"][
                "jacket_selected_wrong_ocr_has_truth"] += 1
        if jacket_wrong and ocr_selected == truth:
            result["arbitration"][
                "jacket_selected_wrong_ocr_selected_truth"] += 1
        if ocr_wrong and jacket_truth:
            result["arbitration"][
                "ocr_selected_wrong_jacket_has_truth"] += 1
        if ocr_wrong and jacket_selected == truth:
            result["arbitration"][
                "ocr_selected_wrong_jacket_selected_truth"] += 1
        if jacket_wrong and ocr_wrong:
            result["arbitration"]["both_selected_wrong"] += 1
        if jacket_selected is None and ocr_selected is None:
            result["arbitration"]["neither_selected"] += 1
        if jacket_selected == truth and view["title_status"] != "match":
            result["arbitration"][
                "jacket_selected_truth_but_final_not_match"] += 1
        if ocr_selected == truth and view["title_status"] != "match":
            result["arbitration"][
                "ocr_selected_truth_but_final_not_match"] += 1

    return {
        key: _counter_dict(value) if isinstance(value, Counter) else value
        for key, value in result.items()
    }


def _reverse_lookup_count(view, row):
    trace = view["trace"]
    difficulty = trace.get("difficulty") or {}
    players = difficulty.get("players") or []
    if row["index"] < len(players) and isinstance(
            players[row["index"]], dict):
        candidates = players[row["index"]].get(
            "reverse_lookup_candidates")
        if isinstance(candidates, list):
            return len(candidates)
    pred_title = view["pred_title"]
    pred_counts = _counts_tuple(row["pred_row"])
    if not pred_title or pred_counts is None:
        return None
    chart = (trace.get("master_charts") or {}).get(pred_title)
    if not isinstance(chart, dict):
        return None
    total = sum(pred_counts)
    return sum(1 for notes in chart.values() if notes == total)


def _difficulty_null_analysis(views):
    result = {
        "total": 0,
        "primary_reason": Counter(),
        "flags": Counter(),
        "trace_reason": Counter(),
    }
    for view in views:
        trace = view["trace"]
        difficulty = trace.get("difficulty") or {}
        is_multi = bool(
            difficulty.get("is_multi")
            or view["screen_type"] == "multi"
            or _safe_token(trace.get("screen_type")) == "multi")
        label_difficulty = _norm_difficulty(
            difficulty.get("label_difficulty"))
        trace_players = difficulty.get("players") or []
        for row in view["difficulty_rows"]:
            if row["status"] != "null":
                continue
            result["total"] += 1
            pred_counts = _counts_tuple(row["pred_row"])
            counts_missing = (
                pred_counts is None or sum(pred_counts) == 0)
            reverse_count = _reverse_lookup_count(view, row)
            chart_missing = bool(
                view["pred_title"]
                and view["pred_title"] not in (
                    trace.get("master_charts") or {}))
            flags = []
            if not view["pred_rows"] or row["index"] >= len(view["pred_rows"]):
                flags.append("no_result_or_missing_row")
            if view["title_status"] == "null":
                flags.append("title_null")
            if view["title_status"] == "wrong":
                flags.append("title_wrong")
            if is_multi:
                flags.append("multi")
            flags.append(
                "screen_label_present" if label_difficulty
                else "screen_label_absent")
            if counts_missing:
                flags.append("counts_missing_or_zero")
            if chart_missing:
                flags.append("master_chart_missing")
            if reverse_count == 0:
                flags.append("reverse_lookup_none")
            elif reverse_count == 1:
                flags.append("reverse_lookup_unique")
            elif isinstance(reverse_count, int) and reverse_count > 1:
                flags.append("reverse_lookup_ambiguous")
            else:
                flags.append("reverse_lookup_unknown")
            for flag in flags:
                result["flags"][flag] += 1

            if "no_result_or_missing_row" in flags:
                primary = "no_result_or_missing_row"
            elif "title_null" in flags:
                primary = "title_null"
            elif counts_missing:
                primary = "counts_missing_or_zero"
            elif reverse_count is not None and reverse_count > 1:
                primary = "reverse_lookup_ambiguous"
            elif reverse_count == 1 and is_multi and label_difficulty:
                primary = "multi_screen_label_unused_reverse_unique"
            elif reverse_count == 1:
                primary = "reverse_lookup_unique_available"
            elif chart_missing:
                primary = "master_chart_missing"
            elif reverse_count == 0:
                primary = "reverse_lookup_none"
            elif is_multi and label_difficulty:
                primary = "multi_screen_label_unused"
            elif not label_difficulty:
                primary = "screen_label_absent"
            else:
                primary = "unknown"
            result["primary_reason"][primary] += 1

            trace_reason = None
            if row["index"] < len(trace_players) and isinstance(
                    trace_players[row["index"]], dict):
                trace_reason = trace_players[row["index"]].get("reason")
            result["trace_reason"][_safe_token(trace_reason)] += 1
    return {
        key: _counter_dict(value) if isinstance(value, Counter) else value
        for key, value in result.items()
    }



def _diff_band(value):
    if value is None:
        return "absent"
    value = abs(value)
    if value == 0:
        return "0"
    if value <= 2:
        return "1-2"
    if value <= 10:
        return "3-10"
    if value <= 50:
        return "11-50"
    return "51+"


def _difficulty_reverse_diagnosis(views):
    """曲名はあるのに難易度nullな行の逆引き失敗理由を分類する。"""
    result = {
        "total": 0,
        "classification": Counter(),
        "screen_type": Counter(),
        "title_status": Counter(),
        "counts_status": Counter(),
        "label_state": Counter(),
        "counts_candidate_state": Counter(),
        "nearest_chart_diff_band": Counter(),
        "truth_chart_state": Counter(),
    }
    for view in views:
        trace = view["trace"]
        difficulty = trace.get("difficulty") or {}
        is_multi = bool(
            difficulty.get("is_multi")
            or view["screen_type"] == "multi"
            or _safe_token(trace.get("screen_type")) == "multi")
        label_difficulty = _norm_difficulty(
            difficulty.get("label_difficulty"))
        label_candidates = [
            _norm_difficulty(candidate.get("difficulty"))
            for candidate in difficulty.get("label_candidates") or []
            if isinstance(candidate, dict)
        ]
        label_candidates = [item for item in label_candidates if item]
        trace_players = trace.get("players") or []
        chart = (trace.get("master_charts") or {}).get(
            view["pred_title"]) if view["pred_title"] else None
        if not isinstance(chart, dict):
            chart = {}
        chart_totals = {
            notes for notes in chart.values()
            if isinstance(notes, int) and not isinstance(notes, bool)
        }
        for row in view["difficulty_rows"]:
            if row["status"] != "null" or view["title_status"] == "null":
                continue
            if not view["pred_rows"] or row["index"] >= len(view["pred_rows"]):
                continue
            pred_counts = _counts_tuple(row["pred_row"])
            if pred_counts is None or sum(pred_counts) == 0:
                continue
            reverse_count = _reverse_lookup_count(view, row)
            if reverse_count is None:
                continue
            result["total"] += 1
            counts_row = view["counts_rows"][row["index"]]
            truth_counts = counts_row["truth"]
            counts_match = counts_row["match"]
            counts_status = (
                "match" if counts_match else
                "unknown" if truth_counts is None else "mismatch")
            candidates = []
            if row["index"] < len(trace_players) and isinstance(
                    trace_players[row["index"]], dict):
                candidates = [
                    candidate for candidate in (
                        trace_players[row["index"]].get(
                            "counts_candidates") or [])
                    if isinstance(candidate, dict)
                ]
            candidate_values = [
                _candidate_values(candidate) for candidate in candidates]
            candidate_values = [
                values for values in candidate_values if values is not None]
            candidate_truth = (
                truth_counts is not None
                and truth_counts in candidate_values)
            candidate_chart_total = any(
                sum(values) in chart_totals for values in candidate_values)
            if candidate_truth and not counts_match:
                candidate_state = "truth_not_selected"
            elif candidate_chart_total and reverse_count == 0:
                candidate_state = "chart_total_not_selected"
            elif candidate_values:
                candidate_state = "present_no_match"
            else:
                candidate_state = "absent"
            if label_difficulty:
                label_state = "selected_present"
            elif row["truth"] in label_candidates:
                label_state = "truth_candidate_unused"
            elif label_candidates:
                label_state = "candidate_present"
            else:
                label_state = "absent"
            pred_total = sum(pred_counts)
            nearest_diff = (
                min(abs(pred_total - notes) for notes in chart_totals)
                if chart_totals else None)
            truth_chart_total = chart.get(row["truth"])
            if truth_counts is None or row["truth"] is None:
                truth_chart_state = "unknown"
            elif truth_chart_total is None:
                truth_chart_state = "difficulty_absent_in_chart"
            elif truth_chart_total == sum(truth_counts):
                truth_chart_state = "official_total_match"
            else:
                truth_chart_state = "official_total_mismatch"

            if reverse_count > 1:
                classification = "reverse_lookup_ambiguous"
            elif reverse_count == 1:
                classification = "reverse_lookup_unique_available"
            elif not is_multi and label_state == "truth_candidate_unused":
                classification = "label_candidate_truth_unused"
            elif candidate_state == "truth_not_selected":
                classification = "counts_candidate_truth_not_selected"
            elif candidate_state == "chart_total_not_selected":
                classification = "counts_candidate_chart_total_not_selected"
            elif view["title_status"] == "wrong":
                classification = "title_wrong"
            elif not chart:
                classification = "master_chart_missing"
            elif (
                    view["title_status"] == "match" and counts_match
                    and truth_chart_state in (
                        "difficulty_absent_in_chart",
                        "official_total_mismatch")):
                classification = "custom_chart_likely"
            elif counts_status == "mismatch":
                classification = "counts_mismatch_no_truth_candidate"
            elif label_state == "candidate_present":
                classification = "label_candidate_not_truth"
            else:
                classification = "total_not_in_chart_unknown"
            result["classification"][classification] += 1
            result["screen_type"][
                "multi" if is_multi else _safe_token(view["screen_type"])
            ] += 1
            result["title_status"][view["title_status"]] += 1
            result["counts_status"][counts_status] += 1
            result["label_state"][label_state] += 1
            result["counts_candidate_state"][candidate_state] += 1
            result["nearest_chart_diff_band"][_diff_band(nearest_diff)] += 1
            result["truth_chart_state"][truth_chart_state] += 1
    return {
        key: _counter_dict(value) if isinstance(value, Counter) else value
        for key, value in result.items()
    }


def _counts_analysis(views):
    labeled = [view for view in views if view["label"] is not None]
    result = {
        "images": {
            "total": len(labeled),
            "no_result": sum(1 for v in labeled if not v["pred_rows"]),
            "no_player_candidates": sum(
                1 for v in labeled
                if not (v["trace"].get("players") or [])),
            "player_count_mismatch": sum(
                1 for v in labeled
                if len(v["pred_rows"]) != len(v["truth_rows"])),
            "trace_player_count_mismatch": sum(
                1 for v in labeled
                if len(v["trace"].get("players") or [])
                != len(v["truth_rows"])),
            "error_row_images": sum(
                1 for v in labeled
                if any(row.get("error") for row in v["pred_rows"])),
        },
        "rows": Counter(),
        "truth_candidate_rank_band": Counter(),
        "truth_candidate_phase": Counter(),
        "no_result_screen_type": Counter(),
        "no_result_label_detection_failure_reason": Counter(),
        "player_failure_reason": Counter(),
        "trace_error_type": Counter(),
    }
    for view in labeled:
        trace = view["trace"]
        trace_players = trace.get("players") or []
        if not view["pred_rows"]:
            result["no_result_screen_type"][view["screen_type"]] += 1
            regions = trace.get("regions") or {}
            result["no_result_label_detection_failure_reason"][
                _safe_token(
                    regions.get("label_detection_failure_reason"))] += 1
        for player in trace_players:
            if isinstance(player, dict) and player.get("failure_reason"):
                result["player_failure_reason"][
                    _safe_token(player.get("failure_reason"))] += 1
        for error in trace.get("errors") or []:
            if isinstance(error, dict):
                result["trace_error_type"][
                    _safe_token(error.get("type") or error.get("code"))] += 1
            elif error:
                result["trace_error_type"]["unknown"] += 1

        for row in view["counts_rows"]:
            result["rows"]["total"] += 1
            if row["truth"] is None:
                result["rows"]["truth_unknown"] += 1
                continue
            if row["match"]:
                result["rows"]["selected_correct"] += 1
            elif row["pred"] is None:
                result["rows"]["selected_missing"] += 1
            else:
                result["rows"]["selected_wrong"] += 1

            candidates = []
            if row["index"] < len(trace_players) and isinstance(
                    trace_players[row["index"]], dict):
                candidates = trace_players[row["index"]].get(
                    "counts_candidates") or []
            candidates = [
                candidate for candidate in candidates
                if isinstance(candidate, dict)
            ]
            if not candidates:
                result["rows"]["no_candidates"] += 1
                result["truth_candidate_rank_band"]["absent"] += 1
                result["truth_candidate_phase"]["absent"] += 1
                continue
            truth_candidates = [
                (index + 1, candidate)
                for index, candidate in enumerate(candidates)
                if _candidate_values(candidate) == row["truth"]
            ]
            if truth_candidates:
                result["rows"]["candidate_contains_truth"] += 1
                if not row["match"]:
                    result["rows"][
                        "candidate_contains_truth_but_not_selected"] += 1
                rank, candidate = truth_candidates[0]
                result["truth_candidate_rank_band"][_rank_band(rank)] += 1
                result["truth_candidate_phase"][
                    _safe_token(candidate.get("generation_phase"))] += 1
            else:
                result["rows"]["candidate_missing_truth"] += 1
                result["truth_candidate_rank_band"]["absent"] += 1
                result["truth_candidate_phase"]["absent"] += 1
    return {
        key: _counter_dict(value) if isinstance(value, Counter) else value
        for key, value in result.items()
    }


def _is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value)))


def _distribution(values, total):
    """数値分布。欠測はabsentとして明示し、推測で埋めない。"""
    numbers = sorted(float(value) for value in values if _is_number(value))
    if not numbers:
        return {
            "count": 0,
            "absent": total,
            "min": None,
            "median": None,
            "max": None,
        }
    def clean(value):
        rounded = round(float(value), 6)
        return int(rounded) if float(rounded).is_integer() else rounded
    return {
        "count": len(numbers),
        "absent": max(0, total - len(numbers)),
        "min": clean(numbers[0]),
        "median": clean(statistics.median(numbers)),
        "max": clean(numbers[-1]),
    }


def _box_values(box):
    """正規化box dict/listを(x0,y0,x1,y1)へ。読めなければNone。"""
    if isinstance(box, dict):
        values = [box.get(key) for key in ("x0", "y0", "x1", "y1")]
    elif isinstance(box, (list, tuple)) and len(box) >= 4:
        values = list(box[:4])
    else:
        return None
    if not all(_is_number(value) for value in values):
        return None
    values = [float(value) for value in values]
    # pixel座標らしき値は正規化座標として扱わない。
    if any(value < -0.5 or value > 1.5 for value in values):
        return None
    return values


def _box_distribution(boxes, total):
    parsed = [values for values in (_box_values(box) for box in boxes)
              if values is not None]
    result = {
        "present": len(parsed),
        "absent": max(0, total - len(parsed)),
    }
    for index, key in enumerate(("x0", "y0", "x1", "y1")):
        result[key] = _distribution(
            [values[index] for values in parsed], len(parsed))
    result["width"] = _distribution(
        [values[2] - values[0] for values in parsed], len(parsed))
    result["height"] = _distribution(
        [values[3] - values[1] for values in parsed], len(parsed))
    return result


def _jacket_outcome(view):
    jacket = view["trace"].get("jacket") or {}
    crop = jacket.get("crop") or {}
    outcome = crop.get("failure_reason") or jacket.get("reason")
    return _safe_token(outcome)


def _jacket_method(view):
    jacket = view["trace"].get("jacket") or {}
    crop = jacket.get("crop") or {}
    return _safe_token(crop.get("method"), default="absent")


def _title_ocr_reason(view):
    trace = view["trace"]
    title = trace.get("title") or {}
    arbitration = trace.get("arbitration") or {}
    return _safe_token(
        title.get("ocr_reason") or arbitration.get("ocr_reason"))


def _is_portrait(view):
    return view["aspect"] == "portrait"


def _is_multi(view):
    difficulty = view["trace"].get("difficulty") or {}
    return view["screen_type"] == "multi" or bool(difficulty.get("is_multi"))


def _cross_counter(views, row_key, column_fn):
    rows = defaultdict(Counter)
    for view in views:
        rows[view[row_key]][column_fn(view)] += 1
    return {
        row: _counter_dict(rows[row])
        for row in sorted(rows)
    }


def _aspect_screen_cross(views):
    groups = defaultdict(list)
    for view in views:
        groups[(view["aspect"], view["screen_type"])].append(view)
    result = {}
    for (aspect, screen), group in sorted(groups.items()):
        summary = _public_summary(_summarize_views(group))
        result.setdefault(aspect, {})[screen] = {
            "records": summary["records"],
            "labeled": summary["labeled"],
            "title": summary["title"],
            "full_match": summary["full_match"],
            "no_result": summary["no_result"],
            "player_count_mismatch": summary["player_count_mismatch"],
        }
    return result


def _layout_group(views):
    total = len(views)
    summary = _public_summary(_summarize_views(views))
    jacket_outcomes = Counter(_jacket_outcome(view) for view in views)
    jacket_methods = Counter(_jacket_method(view) for view in views)
    title_reasons = Counter(_title_ocr_reason(view) for view in views)

    widths = []
    heights = []
    aspects = []
    mask_pixels = []
    candidate_counts = []
    best_distances = []
    margins = []
    token_totals = []
    difficulty_label_counts = []
    label_pair_counts = []
    perfect_counts = []
    miss_counts = []
    final_rows = []
    truth_rows = []
    row_deltas = []
    boxes = {
        "jacket_search_box": [],
        "jacket_frame_bbox": [],
        "jacket_bbox": [],
        "song_block_initial": [],
        "song_block": [],
        "center_crop": [],
    }
    perfect_boxes = []
    miss_boxes = []

    for view in views:
        trace = view["trace"]
        image = trace.get("image") or {}
        widths.append(image.get("width"))
        heights.append(image.get("height"))
        aspects.append(image.get("aspect_ratio"))

        jacket = trace.get("jacket") or {}
        crop = jacket.get("crop") or {}
        mask_pixels.append(crop.get("mask_pixels"))
        candidates = [
            candidate for candidate in jacket.get("candidates") or []
            if isinstance(candidate, dict)
        ]
        candidate_counts.append(len(candidates))
        distances = sorted(
            float(candidate["distance"])
            for candidate in candidates
            if _is_number(candidate.get("distance")))
        best_distances.append(distances[0] if distances else None)
        margin = None
        if candidates and _is_number(
                candidates[0].get("margin_to_second")):
            margin = candidates[0]["margin_to_second"]
        elif len(distances) >= 2:
            margin = distances[1] - distances[0]
        margins.append(margin)
        boxes["jacket_search_box"].append(crop.get("search_box"))
        boxes["jacket_frame_bbox"].append(crop.get("frame_bbox"))
        boxes["jacket_bbox"].append(crop.get("bbox"))

        regions = trace.get("regions") or {}
        boxes["song_block_initial"].append(
            regions.get("song_block_initial"))
        boxes["song_block"].append(regions.get("song_block"))
        boxes["center_crop"].append(regions.get("center_crop"))

        title = trace.get("title") or {}
        token_total = title.get("ocr_token_total")
        if not _is_number(token_total) and isinstance(
                title.get("ocr_tokens"), list):
            token_total = len(title["ocr_tokens"])
        token_totals.append(token_total)

        difficulty = trace.get("difficulty") or {}
        label_candidates = difficulty.get("label_candidates")
        difficulty_label_counts.append(
            len(label_candidates)
            if isinstance(label_candidates, list) else None)

        label_pair_counts.append(regions.get("label_pair_count"))
        perfect = regions.get("perfect_labels")
        miss = regions.get("miss_labels")
        perfect_counts.append(
            len(perfect) if isinstance(perfect, list) else None)
        miss_counts.append(len(miss) if isinstance(miss, list) else None)
        if isinstance(perfect, list):
            perfect_boxes.extend(perfect)
        if isinstance(miss, list):
            miss_boxes.extend(miss)

        final_rows.append(len(view["pred_rows"]))
        truth_rows.append(len(view["truth_rows"]))
        row_deltas.append(len(view["pred_rows"]) - len(view["truth_rows"]))

    return {
        "records": total,
        "labeled": summary["labeled"],
        "title": summary["title"],
        "difficulty": summary["difficulty"],
        "full_match": summary["full_match"],
        "no_result": summary["no_result"],
        "no_player_candidates": summary["no_player_candidates"],
        "player_count_mismatch": summary["player_count_mismatch"],
        "image": {
            "width": _distribution(widths, total),
            "height": _distribution(heights, total),
            "aspect_ratio": _distribution(aspects, total),
        },
        "jacket": {
            "outcome": _counter_dict(jacket_outcomes),
            "method": _counter_dict(jacket_methods),
            "mask_pixels": _distribution(mask_pixels, total),
            "candidate_count": _distribution(candidate_counts, total),
            "best_distance": _distribution(best_distances, total),
            "margin": _distribution(margins, total),
        },
        "title_ocr_reason": _counter_dict(title_reasons),
        "boxes": {
            name: _box_distribution(values, total)
            for name, values in boxes.items()
        },
        "song_block": {
            "ocr_token_total": _distribution(token_totals, total),
            "difficulty_label_candidate_count": _distribution(
                difficulty_label_counts, total),
        },
        "labels": {
            "label_pair_count": _distribution(label_pair_counts, total),
            "perfect_label_count": _distribution(perfect_counts, total),
            "miss_label_count": _distribution(miss_counts, total),
            "perfect_label_boxes": _box_distribution(
                perfect_boxes, len(perfect_boxes)),
            "miss_label_boxes": _box_distribution(
                miss_boxes, len(miss_boxes)),
        },
        "rows": {
            "final_row_count": _distribution(final_rows, total),
            "truth_row_count": _distribution(truth_rows, total),
            "final_minus_truth": _distribution(row_deltas, total),
        },
    }




def _distance_band(value):
    if not _is_number(value):
        return "absent"
    if value <= 10:
        return "<=10"
    if value <= 14:
        return "11-14"
    if value <= 17:
        return "15-17"
    if value <= 20:
        return "18-20"
    return "21+"


def _margin_band(value):
    if not _is_number(value):
        return "absent"
    if value < 3:
        return "<3"
    if value <= 5:
        return "3-5"
    if value <= 9:
        return "6-9"
    return "10+"


def _rank_band(value):
    if not _is_number(value):
        return "absent"
    if value <= 1:
        return "1"
    if value == 2:
        return "2"
    if value == 3:
        return "3"
    return "4+"


def _portrait_fallback_route(view, fallback, portrait):
    if not isinstance(fallback, dict) or not fallback:
        return "absent"
    source = fallback.get("title_source")
    routes = {
        "ocr_portrait": "ocr_standalone",
        "jacket_portrait_ocr_agreement": "jacket_ocr_joint",
        "jacket_wide": "wide_fallback_jacket",
        "ocr_wide": "wide_fallback_ocr",
    }
    if source in routes:
        return routes[source]
    if source:
        return _safe_token(source)
    if view["pred_title"]:
        # フォールバック未実行で曲名がある場合は通常経路。
        return "normal" if not fallback.get("executed") else "unknown"
    return "none"


def _portrait_fallback_diagnostics(views):
    """portrait追加フォールバックの経路を曲名結果別に集計する。

    曲名・候補曲名・OCR token本文・識別子は出さず、経路、理由、
    距離/margin/順位の帯と件数だけを返す。記録が無い項目は
    absentとして数え、推測で埋めない。
    """
    dimensions = (
        "executed", "route", "portrait_reason",
        "arbitration_decision", "arbitration_reason",
        "agreement_source", "wide_guard_reason",
        "jacket_distance_band", "jacket_margin_band",
        "jacket_rank_band", "band_count", "band_variant",
        "band_reason",
    )
    by_status = {
        status: {name: Counter() for name in dimensions}
        for status in ("match", "null", "wrong", "unlabeled")
    }
    records = Counter()
    for view in views:
        status = view["title_status"]
        records[status] += 1
        counters = by_status[status]
        fallback = view["trace"].get("title_fallback")
        if not isinstance(fallback, dict):
            fallback = {}
        portrait = fallback.get("portrait")
        if not isinstance(portrait, dict):
            portrait = {}
        arbitration = portrait.get("arbitration")
        if not isinstance(arbitration, dict):
            arbitration = {}
        wide_arbitration = fallback.get("arbitration")
        if not isinstance(wide_arbitration, dict):
            wide_arbitration = {}

        executed = portrait.get("executed")
        counters["executed"][
            "true" if executed is True
            else "false" if executed is False else "absent"] += 1
        counters["route"][
            _portrait_fallback_route(view, fallback, portrait)] += 1
        counters["portrait_reason"][
            _safe_token(portrait.get("reason"), default="absent")] += 1
        counters["arbitration_decision"][
            _safe_token(arbitration.get("decision"),
                        default="absent")] += 1
        counters["arbitration_reason"][
            _safe_token(arbitration.get("reason"),
                        default="absent")] += 1
        counters["agreement_source"][
            _safe_token(arbitration.get("agreement_source"),
                        default="absent")] += 1
        counters["wide_guard_reason"][
            _safe_token(wide_arbitration.get("reason"),
                        default="absent")] += 1
        counters["jacket_distance_band"][
            _distance_band(arbitration.get("jacket_distance"))] += 1
        counters["jacket_margin_band"][
            _margin_band(arbitration.get("jacket_margin"))] += 1
        counters["jacket_rank_band"][
            _rank_band(arbitration.get("jacket_rank"))] += 1
        bands = portrait.get("bands")
        if isinstance(bands, list):
            counters["band_count"][str(len(bands))] += 1
            for band in bands:
                if not isinstance(band, dict):
                    continue
                counters["band_variant"][
                    _safe_token(band.get("variant"),
                                default="absent")] += 1
                counters["band_reason"][
                    _safe_token(band.get("reason"),
                                default="absent")] += 1
        else:
            counters["band_count"]["absent"] += 1
            counters["band_variant"]["absent"] += 1
            counters["band_reason"]["absent"] += 1
    return {
        "records": len(views),
        "by_title_status": {
            status: {
                "records": records[status],
                **{
                    name: _counter_dict(by_status[status][name])
                    for name in dimensions
                },
            }
            for status in ("match", "null", "wrong", "unlabeled")
        },
    }



def _primary_arbitration_diagnostics(views):
    """通常neitherの仲裁発火・不発火理由を曲名結果別に集計する。

    v6以前のトレースでも、primary_arbitration記録とarbitrationの
    選択曲名から理由を導ける範囲だけを数える。曲名・token本文・
    識別子は出さず、記録が無い項目はabsentとして数える。
    """
    dimensions = (
        "record", "conflict", "firing", "reason", "decision",
        "source", "jacket_strength", "ocr_strength", "ocr_reason",
        "jacket_distance_band", "jacket_margin_band",
        "jacket_rank_band", "fallback_executed",
        "jacket_selected_status", "ocr_selected_status",
        "validation_decision", "validation_reason",
    )
    by_status = {
        status: {name: Counter() for name in dimensions}
        for status in ("match", "null", "wrong", "unlabeled")
    }
    records = Counter()
    for view in views:
        status = view["title_status"]
        records[status] += 1
        counters = by_status[status]
        trace = view["trace"]
        arbitration = trace.get("arbitration") or {}
        primary = arbitration.get("primary_arbitration")
        if not isinstance(primary, dict):
            primary = {}
        counters["record"]["present" if primary else "absent"] += 1
        conflict = primary.get("conflict")
        counters["conflict"][
            "true" if conflict is True
            else "false" if conflict is False else "absent"] += 1
        jacket_selected, ocr_selected = _selected_titles(trace)
        if not primary:
            firing = "record_absent"
        elif conflict:
            firing = "fired_conflict"
        elif jacket_selected and ocr_selected:
            firing = "no_conflict_agreement"
        elif jacket_selected:
            firing = "jacket_only"
        elif ocr_selected:
            firing = "ocr_only"
        else:
            firing = "neither_selected"
        counters["firing"][firing] += 1
        counters["reason"][
            _safe_token(primary.get("reason"), default="absent")] += 1
        counters["decision"][
            _safe_token(primary.get("decision"), default="absent")] += 1
        counters["source"][
            _safe_token(primary.get("source"), default="absent")] += 1
        distance = primary.get("jacket_distance")
        margin = primary.get("jacket_margin")
        jacket_strength = primary.get("jacket_strength")
        if jacket_strength not in ("strong", "weak", "middle"):
            if not primary:
                jacket_strength = "absent"
            elif (_is_number(distance) and distance <= 8
                    and _is_number(margin) and margin >= 10):
                jacket_strength = "strong"
            elif (not _is_number(distance) or distance >= 12
                    or not _is_number(margin) or margin <= 8):
                jacket_strength = "weak"
            else:
                jacket_strength = "middle"
        counters["jacket_strength"][jacket_strength] += 1
        ocr_reason = primary.get("ocr_reason") or arbitration.get(
            "ocr_reason")
        ocr_strength = primary.get("ocr_strength")
        if ocr_strength not in ("strong", "weak", "none"):
            if not primary:
                ocr_strength = "absent"
            elif ocr_reason in (
                    "levenshtein_close", "unique_phrase",
                    "reading_full"):
                ocr_strength = "strong"
            elif ocr_reason in (
                    "two_char_phrase", "levenshtein_threshold"):
                ocr_strength = "weak"
            else:
                ocr_strength = "none"
        counters["ocr_strength"][ocr_strength] += 1
        counters["ocr_reason"][
            _safe_token(ocr_reason, default="absent")] += 1
        counters["jacket_distance_band"][_distance_band(distance)] += 1
        counters["jacket_margin_band"][_margin_band(margin)] += 1
        counters["jacket_rank_band"][
            _rank_band(primary.get("jacket_rank"))] += 1
        fallback = trace.get("title_fallback") or {}
        executed = arbitration.get("title_fallback_executed")
        if not isinstance(executed, bool):
            executed = fallback.get("executed")
        counters["fallback_executed"][
            "true" if executed is True
            else "false" if executed is False else "absent"] += 1
        validation = arbitration.get("ocr_total_notes_validation")
        if not isinstance(validation, dict):
            validation = {}
        counters["validation_decision"][
            _safe_token(validation.get("decision"),
                        default="absent")] += 1
        counters["validation_reason"][
            _safe_token(validation.get("reason"),
                        default="absent")] += 1
        truth = view["truth_title"]
        for name, selected in (
                ("jacket_selected_status", jacket_selected),
                ("ocr_selected_status", ocr_selected)):
            counters[name][
                "none" if selected is None
                else "match" if selected == truth else "wrong"] += 1
    return {
        "records": len(views),
        "by_title_status": {
            status: {
                "records": records[status],
                **{
                    name: _counter_dict(by_status[status][name])
                    for name in dimensions
                },
            }
            for status in ("match", "null", "wrong", "unlabeled")
        },
    }


def _layout_scope(views):
    portrait = [view for view in views if _is_portrait(view)]
    multi = [view for view in views if _is_multi(view)]
    both = [view for view in views if _is_portrait(view) and _is_multi(view)]
    neither = [
        view for view in views
        if not _is_portrait(view) and not _is_multi(view)
    ]
    return {
        "records": len(views),
        "cross_tabs": {
            "aspect_x_screen": _aspect_screen_cross(views),
            "aspect_x_jacket_outcome": _cross_counter(
                views, "aspect", _jacket_outcome),
            "aspect_x_jacket_method": _cross_counter(
                views, "aspect", _jacket_method),
            "screen_x_jacket_outcome": _cross_counter(
                views, "screen_type", _jacket_outcome),
            "screen_x_jacket_method": _cross_counter(
                views, "screen_type", _jacket_method),
            "aspect_x_title_ocr_reason": _cross_counter(
                views, "aspect", _title_ocr_reason),
            "screen_x_title_ocr_reason": _cross_counter(
                views, "screen_type", _title_ocr_reason),
        },
        "portrait_fallback": _portrait_fallback_diagnostics(portrait),
        "primary_arbitration": _primary_arbitration_diagnostics(neither),
        "groups": {
            "portrait": _layout_group(portrait),
            "multi": _layout_group(multi),
            "portrait_multi": _layout_group(both),
            "neither": _layout_group(neither),
        },
    }


def _layout_diagnostics(by_split_views):
    dev = by_split_views["dev"]
    validation = by_split_views["validation"]
    return {
        "policy": {
            "scopes": ["dev", "validation", "dev_validation"],
            "test": "holdout_excluded_from_layout_diagnostics",
            "unknown": "excluded_without_manifest_split",
        },
        "test_records_excluded": len(by_split_views["test"]),
        "unknown_records_excluded": len(by_split_views["unknown"]),
        "by_scope": {
            "dev": _layout_scope(dev),
            "validation": _layout_scope(validation),
            "dev_validation": _layout_scope(dev + validation),
        },
    }


# --- 段階別処理時間（速度・省略段階） ---

_PERFORMANCE_META_STAGES = {
    "total", "execution", "accounted",
    "queue_wait_ms", "image_decode_ms",
}


def _percentile(sorted_values, ratio):
    """線形補間のパーセンタイル。空なら None。"""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * ratio
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[int(position)]
    weight = position - lower
    return (
        sorted_values[lower] * (1 - weight)
        + sorted_values[upper] * weight)


def _round_ms(value):
    if value is None:
        return None
    return round(float(value), 3)


def _timing_distribution(values, total_records):
    """処理時間分布。欠測は absent として明示し、0で埋めない。"""
    numbers = sorted(
        float(value) for value in values if _is_number(value))
    if not numbers:
        return {
            "count": 0,
            "absent": total_records,
            "median": None,
            "p90": None,
            "p95": None,
            "max": None,
            "total": 0.0,
            "mean": None,
        }
    total = sum(numbers)
    return {
        "count": len(numbers),
        "absent": max(0, total_records - len(numbers)),
        "median": _round_ms(statistics.median(numbers)),
        "p90": _round_ms(_percentile(numbers, 0.90)),
        "p95": _round_ms(_percentile(numbers, 0.95)),
        "max": _round_ms(numbers[-1]),
        "total": _round_ms(total),
        "mean": _round_ms(total / len(numbers)),
    }


def _performance_view(view):
    """1件分の計測値を取り出す。旧トレースは performance_absent。"""
    trace = view["trace"]
    performance = trace.get("performance")
    if not isinstance(performance, dict):
        performance = {}
    timings = trace.get("timings_ms")
    if not isinstance(timings, dict):
        timings = {}
    execution = performance.get("execution_ms")
    if not _is_number(execution):
        execution = timings.get("execution", timings.get("total"))
    layout = _safe_token(performance.get("layout"), default="unknown")
    if layout == "unknown":
        if view["screen_type"] == "versus":
            layout = "versus"
        elif _is_multi(view):
            layout = "multi"
        elif not view["pred_rows"]:
            layout = "no_result"
        elif _is_portrait(view):
            layout = "portrait"
        else:
            layout = "normal"
    player_count = performance.get("player_count")
    if not isinstance(player_count, int) or isinstance(
            player_count, bool):
        player_count = len(view["pred_rows"])
    stages = {}
    for name, value in timings.items():
        if name in _PERFORMANCE_META_STAGES:
            continue
        if _is_number(value):
            stages[_safe_token(name)] = float(value)
    # キュー待ち・デコード・残差も段階として同じ表で見る。
    for name, value in (
            ("queue_wait", performance.get("queue_wait_ms")),
            ("image_decode", performance.get("image_decode_ms")),
            ("residual", performance.get("residual_ms"))):
        if _is_number(value):
            stages[name] = float(value)
    return {
        "present": bool(performance),
        "layout": layout,
        "player_count": player_count,
        "execution_ms": (
            float(execution) if _is_number(execution) else None),
        "queue_wait_ms": (
            float(performance["queue_wait_ms"])
            if _is_number(performance.get("queue_wait_ms")) else None),
        "image_decode_ms": (
            float(performance["image_decode_ms"])
            if _is_number(performance.get("image_decode_ms")) else None),
        "residual_ms": (
            float(performance["residual_ms"])
            if _is_number(performance.get("residual_ms")) else None),
        "stages": stages,
        "stage_calls": (
            performance.get("stage_calls")
            if isinstance(performance.get("stage_calls"), dict)
            else {}),
        "ocr_calls": (
            performance.get("ocr_calls")
            if isinstance(performance.get("ocr_calls"), dict)
            else {}),
        "fallbacks": (
            performance.get("fallbacks")
            if isinstance(performance.get("fallbacks"), dict)
            else {}),
        "label_retry_attempts": _label_retry_attempts_view(performance),
    }


def _label_retry_attempts_view(performance):
    """再試行の試行記録を取り出す。旧トレースは空リスト（absent）。"""
    attempts = performance.get("label_retry_attempts")
    if not isinstance(attempts, list):
        return []
    view = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        index = attempt.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        view.append({
            "index": index,
            "elapsed_ms": (
                float(attempt["elapsed_ms"])
                if _is_number(attempt.get("elapsed_ms")) else None),
            "perfect_count": (
                attempt["perfect_count"]
                if isinstance(attempt.get("perfect_count"), int)
                and not isinstance(attempt.get("perfect_count"), bool)
                else 0),
            "miss_count": (
                attempt["miss_count"]
                if isinstance(attempt.get("miss_count"), int)
                and not isinstance(attempt.get("miss_count"), bool)
                else 0),
            "error": bool(attempt.get("error")),
            "call_id": (
                attempt["call_id"]
                if isinstance(attempt.get("call_id"), int)
                and not isinstance(attempt.get("call_id"), bool)
                else None),
            "scope": (
                attempt["scope"]
                if attempt.get("scope") in ("band", "full") else None),
        })
    return view


def _ocr_call_summary(perf_views, group_key):
    """reader別／用途別のOCR呼び出し集計。"""
    groups = {}
    for perf in perf_views:
        grouped = perf["ocr_calls"].get(group_key)
        if not isinstance(grouped, dict):
            continue
        for name, stats in grouped.items():
            if not isinstance(stats, dict):
                continue
            entry = groups.setdefault(_safe_token(name), {
                "calls_per_record": [],
                "calls_total": 0,
                "total_ms": 0.0,
                "pixels_total": 0,
                "pixels_max": 0,
                "errors": 0,
            })
            count = stats.get("count")
            if _is_number(count):
                entry["calls_per_record"].append(float(count))
                entry["calls_total"] += int(count)
            if _is_number(stats.get("total_ms")):
                entry["total_ms"] += float(stats["total_ms"])
            if _is_number(stats.get("pixels_total")):
                entry["pixels_total"] += int(stats["pixels_total"])
            if _is_number(stats.get("pixels_max")):
                entry["pixels_max"] = max(
                    entry["pixels_max"], int(stats["pixels_max"]))
            if _is_number(stats.get("errors")):
                entry["errors"] += int(stats["errors"])
    result = {}
    for name, entry in groups.items():
        result[name] = {
            "calls_total": entry["calls_total"],
            "calls_per_record": _timing_distribution(
                entry["calls_per_record"], len(perf_views)),
            "total_ms": _round_ms(entry["total_ms"]),
            "pixels_total": entry["pixels_total"],
            "pixels_max": entry["pixels_max"],
            "errors": entry["errors"],
        }
    return dict(sorted(
        result.items(), key=lambda item: -item[1]["total_ms"]))


def _performance_scope(views, *, include_groups=True):
    perf_views = [_performance_view(view) for view in views]
    records = len(perf_views)
    execution_values = [p["execution_ms"] for p in perf_views]
    execution_total = sum(
        value for value in execution_values if value is not None)
    request_total = sum(
        sum(
            value for value in (
                perf["queue_wait_ms"], perf["image_decode_ms"],
                perf["execution_ms"])
            if value is not None)
        for perf in perf_views)
    stage_names = sorted({
        name for perf in perf_views for name in perf["stages"]})
    stages = []
    for name in stage_names:
        values = [
            perf["stages"][name] for perf in perf_views
            if name in perf["stages"]]
        dist = _timing_distribution(values, records)
        firing_rate = dist["count"] / records if records else 0.0
        median = dist["median"] or 0.0
        stages.append({
            "stage": name,
            **dist,
            "firing_rate": round(firing_rate, 6),
            # キュー待ち・デコードは実行枠外なのでリクエスト総時間比、
            # それ以外は実行時間比で出す。
            "share_of_execution": (
                round(dist["total"] / (
                    request_total
                    if name in ("queue_wait", "image_decode")
                    else execution_total), 6)
                if (request_total
                    if name in ("queue_wait", "image_decode")
                    else execution_total) else None),
            "share_basis": (
                "request_measured"
                if name in ("queue_wait", "image_decode")
                else "execution"),
            # 省略候補の優先順位用: 発火率×中央値（1件あたり寄与の目安）
            "contribution_ms_per_record": _round_ms(
                firing_rate * median),
            "mean_contribution_ms_per_record": _round_ms(
                dist["total"] / records if records else 0.0),
            "calls_total": sum(
                int(perf["stage_calls"].get(name) or 0)
                for perf in perf_views
                if _is_number(perf["stage_calls"].get(name))),
        })
    stages.sort(
        key=lambda item: -item["contribution_ms_per_record"])

    fallback_names = sorted({
        name for perf in perf_views for name in perf["fallbacks"]})
    fallbacks = {}
    for name in fallback_names:
        executed = sum(
            1 for perf in perf_views
            if isinstance(perf["fallbacks"].get(name), dict)
            and perf["fallbacks"][name].get("executed"))
        adopted = sum(
            1 for perf in perf_views
            if isinstance(perf["fallbacks"].get(name), dict)
            and perf["fallbacks"][name].get("adopted"))
        fallbacks[name] = {
            "executed": executed,
            "adopted": adopted,
            "executed_rate": (
                round(executed / records, 6) if records else None),
            "adopted_rate_of_executed": (
                round(adopted / executed, 6) if executed else None),
        }

    result = {
        "records": records,
        "performance_present": sum(
            1 for perf in perf_views if perf["present"]),
        "performance_absent": sum(
            1 for perf in perf_views if not perf["present"]),
        "execution_ms": _timing_distribution(
            execution_values, records),
        "queue_wait_ms": _timing_distribution(
            [p["queue_wait_ms"] for p in perf_views], records),
        "image_decode_ms": _timing_distribution(
            [p["image_decode_ms"] for p in perf_views], records),
        "residual_ms": _timing_distribution(
            [p["residual_ms"] for p in perf_views], records),
        "stages": stages,
        "ocr_calls": {
            "total": sum(
                int(p["ocr_calls"].get("count") or 0)
                for p in perf_views
                if _is_number(p["ocr_calls"].get("count"))),
            "by_reader": _ocr_call_summary(perf_views, "by_reader"),
            "by_purpose": _ocr_call_summary(perf_views, "by_purpose"),
        },
        "fallbacks": fallbacks,
    }
    if include_groups:
        by_layout = {}
        layouts = sorted({p["layout"] for p in perf_views})
        for layout in layouts:
            group = [
                view for view, perf in zip(views, perf_views)
                if perf["layout"] == layout]
            by_layout[layout] = _performance_scope(
                group, include_groups=False)
        by_player_count = {}
        counts = sorted({p["player_count"] for p in perf_views})
        for count in counts:
            group = [
                view for view, perf in zip(views, perf_views)
                if perf["player_count"] == count]
            by_player_count[str(count)] = _performance_scope(
                group, include_groups=False)
        result["by_layout"] = by_layout
        result["by_player_count"] = by_player_count
    return result


def _label_retry_outcome(view):
    """再試行発火1件の結果区分。救済は結果行が得られたこと。"""
    if not view["pred_rows"]:
        return "unrescued_no_result"
    if view["full_match"]:
        return "rescued_full_match"
    return "rescued_partial_match"


def _counts_complete(view):
    """真値の全プレイヤー分の判定数が揃って一致したか。"""
    return bool(
        view["truth_rows"]
        and len(view["pred_rows"]) == len(view["truth_rows"])
        and all(row["match"] for row in view["counts_rows"]))


def _label_retry_attempts_summary(fired):
    """再試行の試行記録から成功index・試行回数の分布を作る。

    fired は (view, perf, retry_ms) のリスト。試行記録の無い旧トレース
    は attempts_absent として数え、分布には入れない。試行は
    extract 呼び出し（call_id）単位で区切り、成功indexは呼び出し
    ごとに位置が初めて取れた試行のindex。帯/全画面の別も分ける。
    call_id の無い旧記録は1レコードを1呼び出しとして扱う。
    """
    with_attempts = [
        perf["label_retry_attempts"] for _view, perf, _ms in fired
        if perf["label_retry_attempts"]]
    attempt_count_distribution = {}
    success_index_distribution = {}
    success_by_scope = {"band": {}, "full": {}, "unknown": {}}
    by_index = {}
    call_count = 0
    for attempts in with_attempts:
        calls = {}
        for attempt in attempts:
            calls.setdefault(attempt.get("call_id"), []).append(attempt)
        for call_attempts in calls.values():
            call_count += 1
            key = str(len(call_attempts))
            attempt_count_distribution[key] = (
                attempt_count_distribution.get(key, 0) + 1)
            success_index = None
            for attempt in call_attempts:
                scope = attempt.get("scope") or "unknown"
                entry = by_index.setdefault(
                    f"{scope}:{attempt['index']}", {
                        "executed": 0, "success": 0, "errors": 0,
                        "total_ms": 0.0})
                entry["executed"] += 1
                if attempt["error"]:
                    entry["errors"] += 1
                if attempt["elapsed_ms"] is not None:
                    entry["total_ms"] += attempt["elapsed_ms"]
                if (success_index is None
                        and attempt["perfect_count"]
                        + attempt["miss_count"] > 0):
                    success_index = attempt["index"]
                    entry["success"] += 1
                    scope_dist = success_by_scope[scope]
                    scope_key = str(success_index)
                    scope_dist[scope_key] = (
                        scope_dist.get(scope_key, 0) + 1)
            if success_index is not None:
                key = str(success_index)
                success_index_distribution[key] = (
                    success_index_distribution.get(key, 0) + 1)
    for entry in by_index.values():
        entry["total_ms"] = _round_ms(entry["total_ms"])
    return {
        "records_with_attempts": len(with_attempts),
        "attempts_absent": len(fired) - len(with_attempts),
        "call_count": call_count,
        "attempt_count_distribution": dict(sorted(
            attempt_count_distribution.items(),
            key=lambda item: int(item[0]))),
        "success_index_distribution": dict(sorted(
            success_index_distribution.items(),
            key=lambda item: int(item[0]))),
        "success_by_scope": {
            scope: dict(sorted(
                dist.items(), key=lambda item: int(item[0])))
            for scope, dist in success_by_scope.items()},
        "by_index": dict(sorted(by_index.items())),
    }


def _label_retry_rescue_scope(views, *, include_layout=True):
    """ラベル検出前処理再試行の救済率集計（1スコープ分）。

    発火は performance 記録があり、再試行段階の時間が記録された件。
    performance の無い旧トレースは absent として数え、発火には入れない。
    救済率の分母は再試行発火件数、救済は結果行が得られた件数。
    """
    perf_views = [_performance_view(view) for view in views]
    fired = [
        (view, perf, perf["stages"][_LABEL_RETRY_STAGE])
        for view, perf in zip(views, perf_views)
        if perf["present"] and _LABEL_RETRY_STAGE in perf["stages"]
    ]
    fired_count = len(fired)
    outcomes = {}
    for name in ("rescued_full_match", "rescued_partial_match",
                 "unrescued_no_result"):
        values = [
            retry_ms for view, _perf, retry_ms in fired
            if _label_retry_outcome(view) == name]
        outcomes[name] = {
            "count": len(values),
            "share_of_fired": (
                round(len(values) / fired_count, 6)
                if fired_count else None),
            "retry_ms": _timing_distribution(values, len(values)),
        }
    rescued = (
        outcomes["rescued_full_match"]["count"]
        + outcomes["rescued_partial_match"]["count"])
    counts_complete = sum(
        1 for view, _perf, _ms in fired if _counts_complete(view))
    retry_total = sum(retry_ms for _view, _perf, retry_ms in fired)
    unrescued_total = outcomes["unrescued_no_result"]["retry_ms"]["total"]
    result = {
        "records": len(views),
        "performance_present": sum(
            1 for perf in perf_views if perf["present"]),
        "performance_absent": sum(
            1 for perf in perf_views if not perf["present"]),
        "fired": fired_count,
        "firing_rate": (
            round(fired_count / len(views), 6) if views else None),
        "rescued": rescued,
        "rescue_rate": (
            round(rescued / fired_count, 6) if fired_count else None),
        "full_match_rate_of_fired": (
            round(outcomes["rescued_full_match"]["count"] / fired_count, 6)
            if fired_count else None),
        "counts_complete": {
            "count": counts_complete,
            "share_of_fired": (
                round(counts_complete / fired_count, 6)
                if fired_count else None),
            "share_of_rescued": (
                round(counts_complete / rescued, 6) if rescued else None),
        },
        "outcomes": outcomes,
        "retry_ms": _timing_distribution(
            [retry_ms for _view, _perf, retry_ms in fired], fired_count),
        # 再試行を打ち切った場合に節約できる時間の上限の目安。
        # 救済分も失われるため、未救済分の割合だけを上限として出す。
        "unrescued_retry_time_share": (
            round(unrescued_total / retry_total, 6)
            if retry_total else None),
        "attempts": _label_retry_attempts_summary(fired),
    }
    if include_layout:
        by_layout = {}
        for layout in sorted({perf["layout"] for _v, perf, _m in fired}):
            group = [
                view for view, perf in zip(views, perf_views)
                if perf["layout"] == layout]
            by_layout[layout] = _label_retry_rescue_scope(
                group, include_layout=False)
        result["by_layout"] = by_layout
    return result


def _label_retry_rescue_diagnostics(by_split_views):
    dev = by_split_views["dev"]
    validation = by_split_views["validation"]
    return {
        "definition": {
            "stage": _LABEL_RETRY_STAGE,
            "fired": "performance記録があり再試行段階の時間が記録された件",
            "rescued": "結果行が得られた件（完全一致＋部分一致）",
            "rescue_rate": "rescued / fired",
            "counts_complete": "真値の全プレイヤー分の判定数が一致した件",
            "unrescued_retry_time_share": (
                "未救済分の再試行時間 / 再試行総時間"
                "（打ち切りで節約できる上限の目安）"),
            "performance_absent": "旧トレースはabsentとして数え発火に入れない",
            "attempts": (
                "試行記録のある発火件について、試行回数と成功index"
                "（位置が初めて取れたパラメータ順）の分布。"
                "記録の無い旧トレースはattempts_absent"),
            "test": "holdoutのため集計に入れない",
        },
        "by_scope": {
            "dev": _label_retry_rescue_scope(dev),
            "validation": _label_retry_rescue_scope(validation),
            "dev_validation": _label_retry_rescue_scope(dev + validation),
        },
    }


_VERSUS_CHECK_PATHS = (
    "scaled_positive", "scaled_negative",
    "fallback_positive", "fallback_negative",
)
_VERSUS_FALLBACK_REASONS = (
    "partial_pair", "single_draw", "near_token", "scaled_error",
)
_STRUCTURAL_GATE_THRESHOLDS = (0.15, 0.20, 0.25)


def _versus_check_view(view):
    """1件分の対戦判定記録を取り出す。旧トレースは None（absent）。"""
    performance = view["trace"].get("performance")
    if not isinstance(performance, dict):
        return None
    versus = performance.get("versus_check")
    if not isinstance(versus, dict):
        return None
    path = versus.get("path")
    if path not in _VERSUS_CHECK_PATHS:
        return None
    reason = versus.get("fallback_reason")
    if reason not in _VERSUS_FALLBACK_REASONS:
        reason = None
    hit = versus.get("hit_confidence")
    if not isinstance(hit, dict):
        hit = {}
    return {
        "path": path,
        "fallback_reason": reason,
        "positive": path in ("scaled_positive", "fallback_positive"),
        "hit_confidence": {
            key: (float(hit[key]) if _is_number(hit.get(key)) else None)
            for key in ("win", "lose", "draw")
        },
    }


def _versus_check_scope(views):
    """対戦判定の経路別件数・フォールバック発火率・confidence分布。"""
    checks = [_versus_check_view(view) for view in views]
    recorded = [check for check in checks if check is not None]
    paths = {
        path: sum(1 for check in recorded if check["path"] == path)
        for path in _VERSUS_CHECK_PATHS
    }
    fallback = paths["fallback_positive"] + paths["fallback_negative"]
    reasons = {
        reason: sum(
            1 for check in recorded
            if check["fallback_reason"] == reason)
        for reason in _VERSUS_FALLBACK_REASONS
    }
    positives = [check for check in recorded if check["positive"]]
    confidence = {}
    for key in ("win", "lose", "draw"):
        values = [
            check["hit_confidence"][key] for check in positives
            if check["hit_confidence"][key] is not None]
        confidence[key] = _distribution(values, len(positives))
    return {
        "records": len(views),
        "recorded": len(recorded),
        "absent": len(views) - len(recorded),
        "paths": paths,
        "fallback_fired": fallback,
        "fallback_rate": (
            round(fallback / len(recorded), 6) if recorded else None),
        "fallback_reasons": reasons,
        "positive": len(positives),
        "positive_hit_confidence": confidence,
    }


def _gate_passable(view, threshold):
    """構造ゲート通過可能か。記録が無ければ None（absent）。

    標準経路の regions.perfect_labels / miss_labels がどちらも
    1組だけで、PERFECT の x0 が閾値以下なら通過可能とする。
    """
    regions = view["trace"].get("regions")
    if not isinstance(regions, dict):
        return None
    perfect = regions.get("perfect_labels")
    miss = regions.get("miss_labels")
    if not isinstance(perfect, list) or not isinstance(miss, list):
        return None
    if len(perfect) != 1 or len(miss) != 1:
        return False
    box = _box_values(perfect[0])
    if box is None:
        return None
    return box[0] <= threshold


def _structural_gate_scope(views):
    """構造ゲート（ラベル位置で対戦判定を省略）の判断材料。

    標準経路レコードは閾値別の通過可能件数をレイアウト別に、
    対戦レコードは中央PERFECTラベルの x0 分布を出す。対戦側の
    x0 が閾値より十分右にあれば、ゲートで見逃さない根拠になる。
    """
    # manifest の screen_type は対戦画像でも single 等になるため、
    # view 構築時に trace 側の versus 判定を優先済み。
    def is_versus(view):
        return (
            view["screen_type"] == "versus"
            or _performance_view(view)["layout"] == "versus")

    standard = [view for view in views if not is_versus(view)]
    versus = [view for view in views if is_versus(view)]

    def gate_summary(group):
        summary = {"records": len(group), "absent": 0, "thresholds": {}}
        passable = {t: 0 for t in _STRUCTURAL_GATE_THRESHOLDS}
        for view in group:
            results = {
                t: _gate_passable(view, t)
                for t in _STRUCTURAL_GATE_THRESHOLDS}
            if any(value is None for value in results.values()):
                summary["absent"] += 1
                continue
            for threshold, value in results.items():
                if value:
                    passable[threshold] += 1
        recorded = len(group) - summary["absent"]
        for threshold in _STRUCTURAL_GATE_THRESHOLDS:
            summary["thresholds"][str(threshold)] = {
                "passable": passable[threshold],
                "rate_of_recorded": (
                    round(passable[threshold] / recorded, 6)
                    if recorded else None),
                "rate_of_records": (
                    round(passable[threshold] / len(group), 6)
                    if group else None),
            }
        return summary

    by_layout = {}
    layouts = sorted({
        _performance_view(view)["layout"] for view in standard})
    for layout in layouts:
        group = [
            view for view in standard
            if _performance_view(view)["layout"] == layout]
        by_layout[layout] = gate_summary(group)

    versus_x0 = []
    versus_absent = 0
    for view in versus:
        regions = view["trace"].get("regions")
        box = None
        if isinstance(regions, dict):
            box = _box_values(regions.get("versus_perfect_label"))
        if box is None:
            versus_absent += 1
        else:
            versus_x0.append(box[0])
    return {
        "records": len(views),
        "standard": gate_summary(standard),
        "by_layout": by_layout,
        "versus": {
            "records": len(versus),
            "absent": versus_absent,
            "perfect_label_x0": _distribution(
                versus_x0, len(versus)),
        },
    }


def _versus_check_diagnostics(by_split_views):
    dev = by_split_views["dev"]
    validation = by_split_views["validation"]
    return {
        "definition": {
            "paths": (
                "scaled_positive/scaled_negative=縮小帯OCRで確定、"
                "fallback_positive/fallback_negative=部分検出等の"
                "安全弁で原寸判定へ回した件"),
            "fallback_rate": "fallback件数 / 記録のある件数",
            "positive_hit_confidence": (
                "陽性件のWIN/LOSE/DRAWヒットconfidence分布"
                "（縮小幅の余裕を見る材料）"),
            "absent": "記録の無い旧トレースはabsentとして数える",
            "structural_gate": (
                "標準経路でPERFECT/MISS各1組かつperfect x0が閾値以下"
                "なら通過可能。対戦件は中央ラベルx0分布を出す"),
            "test": "holdoutのため集計に入れない",
        },
        "by_scope": {
            "dev": _versus_check_scope(dev),
            "validation": _versus_check_scope(validation),
            "dev_validation": _versus_check_scope(dev + validation),
        },
        "structural_gate": {
            "by_scope": {
                "dev": _structural_gate_scope(dev),
                "validation": _structural_gate_scope(validation),
                "dev_validation": _structural_gate_scope(
                    dev + validation),
            },
        },
    }


_COUNTS_TESSERACT_REASONS = (
    "adopted", "fewer_than_5", "invalid_values",
    "low_confidence", "sum_mismatch", "error",
)


def _confidence_bucket(value):
    """最小confidenceの10刻みバケット名。取れない場合は unknown。"""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "unknown"
    if value >= 100:
        return "100+"
    low = max(0, int(value // 10) * 10)
    return f"{low}-{low + 9}"


def _counts_tesseract_scope(views):
    """判定数tesseract先行の発火・採用・理由別件数（1スコープ分）。

    記録はプレイヤー単位。totals が空で先行読み自体をしなかった
    プレイヤーは記録が無く、分母は記録のあるプレイヤー数。
    あわせて採用経路別件数（all_high_confidence=旧条件でも採用、
    relaxed=緩和で新たに採用、absent=経路記録の無い旧trace）、
    最小confidenceの分布と、合計一致×confidence帯のクロス集計を
    出す（閾値調整の判断材料。分布記録の無い旧traceは
    unknown / sum_match_absent として数え、落ちない）。
    """
    reasons = {reason: 0 for reason in _COUNTS_TESSERACT_REASONS}
    adopt_paths = {
        "all_high_confidence": 0, "relaxed": 0, "absent": 0}
    confidence_buckets = {}
    sum_match_by_bucket = {}
    low_confidence_sum_match = 0
    retry_attempted = 0
    retry_adopted = 0
    versus_executed = 0
    versus_adopted = 0
    records_with = 0
    for view in views:
        performance = view["trace"].get("performance")
        entries = (
            performance.get("counts_tesseract")
            if isinstance(performance, dict) else None)
        if not isinstance(entries, list) or not entries:
            continue
        counted = False
        for entry in entries:
            if isinstance(entry, dict) \
                    and entry.get("context") == "versus" \
                    and entry.get("reason") in reasons:
                # 対戦画面の先行読みは通常経路の分母に混ぜず別集計
                versus_executed += 1
                if entry["reason"] == "adopted":
                    versus_adopted += 1
                continue
            if isinstance(entry, dict) \
                    and entry.get("reason") in reasons:
                reasons[entry["reason"]] += 1
                counted = True
                attempts = entry.get("attempts")
                if isinstance(attempts, int) \
                        and not isinstance(attempts, bool) \
                        and attempts > 1:
                    retry_attempted += 1
                    if entry.get("retry_adopted") is True:
                        retry_adopted += 1
                if entry["reason"] == "adopted":
                    adopt_path = entry.get("adopt_path")
                    adopt_paths[
                        adopt_path if adopt_path in adopt_paths
                        else "absent"] += 1
                bucket = _confidence_bucket(entry.get("min_confidence"))
                confidence_buckets[bucket] = (
                    confidence_buckets.get(bucket, 0) + 1)
                sum_match = entry.get("sum_match")
                cross = sum_match_by_bucket.setdefault(bucket, {
                    "sum_match": 0, "sum_mismatch": 0,
                    "sum_match_absent": 0})
                if sum_match is True:
                    cross["sum_match"] += 1
                    if entry["reason"] == "low_confidence":
                        low_confidence_sum_match += 1
                elif sum_match is False:
                    cross["sum_mismatch"] += 1
                else:
                    cross["sum_match_absent"] += 1
        if counted:
            records_with += 1
    executed = sum(reasons.values())

    def _bucket_key(bucket):
        if bucket == "unknown":
            return (2, 0)
        if bucket == "100+":
            return (1, 100)
        return (0, int(bucket.split("-")[0]))

    return {
        "records": len(views),
        "records_with_attempts": records_with,
        "executed_players": executed,
        "adopted": reasons["adopted"],
        "adoption_rate": (
            round(reasons["adopted"] / executed, 6) if executed else None),
        "reasons": reasons,
        "adopt_paths": adopt_paths,
        "min_confidence_buckets": dict(sorted(
            confidence_buckets.items(),
            key=lambda item: _bucket_key(item[0]))),
        "sum_match_by_confidence_bucket": dict(sorted(
            sum_match_by_bucket.items(),
            key=lambda item: _bucket_key(item[0]))),
        "low_confidence_sum_match": low_confidence_sum_match,
        "retry_attempted": retry_attempted,
        "retry_adopted": retry_adopted,
        "versus_executed": versus_executed,
        "versus_adopted": versus_adopted,
    }


def _blur_label_search_scope(views):
    """blurラベル探索の回数・早期終了件数（1スコープ分）。"""
    fired = 0
    early_exit = 0
    searches = {}
    for view in views:
        performance = view["trace"].get("performance")
        entry = (
            performance.get("blur_label_search")
            if isinstance(performance, dict) else None)
        if not isinstance(entry, dict):
            continue
        fired += 1
        if entry.get("early_exit"):
            early_exit += 1
        count = entry.get("searches")
        if isinstance(count, int) and not isinstance(count, bool):
            key = str(count)
            searches[key] = searches.get(key, 0) + 1
    return {
        "records": len(views),
        "fired": fired,
        "early_exit": early_exit,
        "searches_distribution": dict(sorted(
            searches.items(), key=lambda item: int(item[0]))),
    }


def _speedup_diagnostics(by_split_views):
    dev = by_split_views["dev"]
    validation = by_split_views["validation"]
    return {
        "definition": {
            "counts_tesseract": (
                "totalsがあるプレイヤーだけ先行読みし、合計一致＋"
                "5トークン中4つ以上が高信頼の場合だけ採用して"
                "EasyOCRを省略"),
            "blur_label_search": (
                "素の画像で両ラベル完全一致ならアンシャープ側を省略"),
            "test": "holdoutのため集計に入れない",
        },
        "counts_tesseract": {
            "dev": _counts_tesseract_scope(dev),
            "validation": _counts_tesseract_scope(validation),
            "dev_validation": _counts_tesseract_scope(dev + validation),
        },
        "blur_label_search": {
            "dev": _blur_label_search_scope(dev),
            "validation": _blur_label_search_scope(validation),
            "dev_validation": _blur_label_search_scope(dev + validation),
        },
    }


def _performance_diagnostics(by_split_views):
    dev = by_split_views["dev"]
    validation = by_split_views["validation"]
    test_views = by_split_views["test"]
    test_execution = [
        _performance_view(view)["execution_ms"] for view in test_views]
    test_total = sum(
        value for value in test_execution if value is not None)
    return {
        "policy": {
            "scopes": ["dev", "validation", "dev_validation"],
            "test": "holdout_records_and_total_time_only",
            "unknown": "excluded_without_manifest_split",
            "contribution": "firing_rate_x_median_ms",
        },
        "test_records_excluded": len(test_views),
        "test_execution_total_ms": _round_ms(test_total),
        "unknown_records_excluded": len(by_split_views["unknown"]),
        "by_scope": {
            "dev": _performance_scope(dev),
            "validation": _performance_scope(validation),
            "dev_validation": _performance_scope(dev + validation),
        },
        "label_retry_rescue": _label_retry_rescue_diagnostics(
            by_split_views),
        "versus_check": _versus_check_diagnostics(by_split_views),
        "speedup": _speedup_diagnostics(by_split_views),
    }


def analyze_records(records, manifest=None):
    manifest = manifest or load_manifest(None)
    views = [
        _record_view(record, manifest["by_sha256"])
        for record in records
    ]
    overall = _empty_summary()
    for view in views:
        _add_summary(overall, view)
    by_split_views = {
        split: [view for view in views if view["split"] == split]
        for split in SPLITS
    }
    failure_tags = Counter()
    for view in views:
        failure_tags.update(view["failure_tags"])
    return {
        "records": len(views),
        "labeled_records": sum(
            1 for view in views if view["label"] is not None),
        "manifest": {
            "provided": manifest["provided"],
            "records": manifest["records"],
            "representative_records": manifest["representative_records"],
            "unique_sha256": manifest.get("unique_sha256", 0),
            "matched_records": sum(
                1 for view in views if view["manifest_matched"]),
            "unmatched_records": sum(
                1 for view in views if not view["manifest_matched"]),
            "dataset_version": manifest.get("dataset_version"),
        },
        "split_policy": {
            "dev": "hypothesis",
            "validation": "confirmation",
            "test": "holdout_do_not_tune",
            "unknown": "no_manifest_split",
        },
        "overall": _public_summary(overall),
        "by_split": {
            split: _public_summary(_summarize_views(by_split_views[split]))
            for split in SPLITS
        },
        "dimensions": {
            dimension: _summarize_groups(views, dimension)
            for dimension in (
                "era", "aspect", "screen_type", "chart_type",
                "label_quality", "source_kind", "primary_failure")
        },
        "failure_tags": _counter_dict(failure_tags),
        "title_failures": {
            "overall": _title_failure_analysis(views),
            "by_split": {
                split: _title_failure_analysis(by_split_views[split])
                for split in SPLITS
            },
        },
        "difficulty_null": {
            "overall": _difficulty_null_analysis(views),
            "by_split": {
                split: _difficulty_null_analysis(by_split_views[split])
                for split in SPLITS
            },
        },
        "difficulty_reverse_diagnosis": {
            "by_scope": {
                "dev": _difficulty_reverse_diagnosis(by_split_views["dev"]),
                "validation": _difficulty_reverse_diagnosis(
                    by_split_views["validation"]),
                "dev_validation": _difficulty_reverse_diagnosis(
                    by_split_views["dev"] + by_split_views["validation"]),
            },
            "test_records_excluded": len(by_split_views["test"]),
            "unknown_records_excluded": len(by_split_views["unknown"]),
        },
        "counts": {
            "overall": _counts_analysis(views),
            "by_split": {
                split: _counts_analysis(by_split_views[split])
                for split in SPLITS
            },
        },
        "layout_diagnostics": _layout_diagnostics(by_split_views),
        "performance": _performance_diagnostics(by_split_views),
    }


def _summarize_views(views):
    summary = _empty_summary()
    for view in views:
        _add_summary(summary, view)
    return summary


def _format_counter(counter):
    if not counter:
        return "なし"
    return ", ".join(
        f"{key}={counter[key]}" for key in sorted(counter))


def _summary_line(name, summary):
    title = summary["title"]
    difficulty = summary["difficulty"]
    full = summary["full_match"]
    return (
        f"{name}: records={summary['records']} labeled={summary['labeled']} "
        f"曲名 match/null/wrong={title['match']}/{title['null']}/"
        f"{title['wrong']} 難易度 match/null/wrong="
        f"{difficulty['match']}/{difficulty['null']}/{difficulty['wrong']}"
        f" (真値不明{difficulty['unknown_truth']}) "
        f"完全一致={full['match']}/{full['total']} "
        f"結果なし={summary['no_result']} "
        f"候補なし={summary['no_player_candidates']} "
        f"人数不一致={summary['player_count_mismatch']}"
    )


def _format_distribution(distribution):
    if not distribution or distribution["count"] == 0:
        absent = distribution["absent"] if distribution else 0
        return f"absent={absent}"
    return (
        f"median={distribution['median']} "
        f"[{distribution['min']}..{distribution['max']}] "
        f"n={distribution['count']} absent={distribution['absent']}")


def _format_box_distribution(box):
    if not box or box["present"] == 0:
        absent = box["absent"] if box else 0
        return f"absent={absent}"
    coords = ",".join(
        str(box[key]["median"]) for key in ("x0", "y0", "x1", "y1"))
    return (
        f"median=[{coords}] "
        f"w={box['width']['median']} h={box['height']['median']} "
        f"present={box['present']} absent={box['absent']}")


def _format_cross_counter(rows):
    if not rows:
        return "なし"
    return "; ".join(
        f"{row}: {_format_counter(rows[row])}" for row in sorted(rows))


def _layout_group_lines(scope, name, group):
    title = group["title"]
    full = group["full_match"]
    image = group["image"]
    jacket = group["jacket"]
    boxes = group["boxes"]
    song = group["song_block"]
    labels = group["labels"]
    rows = group["rows"]
    return [
        (
            f"{scope}/{name}: records={group['records']} "
            f"曲名 match/null/wrong={title['match']}/{title['null']}/"
            f"{title['wrong']} 完全一致={full['match']}/{full['total']} "
            f"結果なし={group['no_result']} "
            f"人数不一致={group['player_count_mismatch']}"
        ),
        (
            "  image "
            f"w={_format_distribution(image['width'])}; "
            f"h={_format_distribution(image['height'])}; "
            f"aspect={_format_distribution(image['aspect_ratio'])}"
        ),
        (
            "  jacket "
            f"outcome={_format_counter(jacket['outcome'])} "
            f"method={_format_counter(jacket['method'])} "
            f"mask={_format_distribution(jacket['mask_pixels'])}; "
            f"candidates={_format_distribution(jacket['candidate_count'])}; "
            f"best={_format_distribution(jacket['best_distance'])}; "
            f"margin={_format_distribution(jacket['margin'])}"
        ),
        (
            "  boxes "
            f"jacket_search={_format_box_distribution(boxes['jacket_search_box'])}; "
            f"jacket_frame={_format_box_distribution(boxes['jacket_frame_bbox'])}; "
            f"jacket_bbox={_format_box_distribution(boxes['jacket_bbox'])}"
        ),
        (
            "  song "
            f"initial={_format_box_distribution(boxes['song_block_initial'])}; "
            f"block={_format_box_distribution(boxes['song_block'])}; "
            f"tokens={_format_distribution(song['ocr_token_total'])}; "
            "difficulty_labels="
            f"{_format_distribution(song['difficulty_label_candidate_count'])} "
            f"ocr_reason={_format_counter(group['title_ocr_reason'])}"
        ),
        (
            "  labels "
            f"center_crop={_format_box_distribution(boxes['center_crop'])}; "
            f"pairs={_format_distribution(labels['label_pair_count'])}; "
            f"perfect_count={_format_distribution(labels['perfect_label_count'])}; "
            f"miss_count={_format_distribution(labels['miss_label_count'])}"
        ),
        (
            "  label_boxes "
            f"perfect={_format_box_distribution(labels['perfect_label_boxes'])}; "
            f"miss={_format_box_distribution(labels['miss_label_boxes'])}; "
            f"final_rows={_format_distribution(rows['final_row_count'])}; "
            f"row_delta={_format_distribution(rows['final_minus_truth'])}"
        ),
    ]



def render_text(result):
    lines = []
    manifest = result["manifest"]
    lines.append(
        f"トレース分析: {result['records']}件 / "
        f"ラベル付き{result['labeled_records']}件")
    if manifest["provided"]:
        lines.append(
            f"manifest: records={manifest['records']} "
            f"代表={manifest['representative_records']} "
            f"照合={manifest['matched_records']} "
            f"未照合={manifest['unmatched_records']}")
    else:
        lines.append("manifest: なし（splitはunknown）")
    lines.append(
        "split方針: devで仮説、validationで確認、"
        "testはholdout（チューニングに使わない）")
    lines.append("")
    lines.append("[全体・split別]")
    lines.append(_summary_line("overall", result["overall"]))
    for split in SPLITS:
        suffix = " (holdout)" if split == "test" else ""
        lines.append(_summary_line(
            f"{split}{suffix}", result["by_split"][split]))
    lines.append(f"失敗タグ: {_format_counter(result['failure_tags'])}")

    lines.append("")
    lines.append("[層別]")
    dimension_labels = {
        "era": "時期",
        "aspect": "アスペクト比",
        "screen_type": "画面種別",
        "chart_type": "譜面種別",
        "label_quality": "ラベル品質",
        "source_kind": "取得元",
        "primary_failure": "主要失敗",
    }
    for dimension, label in dimension_labels.items():
        lines.append(f"{label}:")
        for name, summary in result["dimensions"].get(
                dimension, {}).items():
            lines.append("  " + _summary_line(name, summary))

    lines.append("")
    lines.append("[曲名null/誤の候補内訳]")
    for split in ("overall",) + SPLITS:
        data = (
            result["title_failures"]["overall"] if split == "overall"
            else result["title_failures"]["by_split"][split])
        lines.append(
            f"{split}: total={data['total']} null={data['null']} "
            f"wrong={data['wrong']} "
            f"候補所在={_format_counter(data['presence'])}")
        lines.append(
            "  ジャケット正解 rank="
            f"{_format_counter(data['jacket_truth_rank_band'])} "
            f"距離={_format_counter(data['jacket_truth_distance_band'])} "
            f"reason={_format_counter(data['jacket_reason'])}")
        lines.append(
            "  OCR正解 rank="
            f"{_format_counter(data['ocr_truth_rank_band'])} "
            f"method={_format_counter(data['ocr_truth_method'])} "
            f"距離={_format_counter(data['ocr_truth_distance_band'])} "
            "phrase長="
            f"{_format_counter(data['ocr_truth_phrase_length_band'])} "
            f"reason={_format_counter(data['ocr_reason'])}")
        lines.append(
            f"  仲裁={_format_counter(data['arbitration'])} "
            f"通常仲裁={_format_counter(data.get('primary_arbitration'))} "
            "候補なし側の切り捨て="
            f"{_format_counter(data['truncated_among_neither'])}")

    lines.append("")
    lines.append("[難易度null理由]")
    for split in ("overall",) + SPLITS:
        data = (
            result["difficulty_null"]["overall"] if split == "overall"
            else result["difficulty_null"]["by_split"][split])
        lines.append(
            f"{split}: total={data['total']} "
            f"主理由={_format_counter(data['primary_reason'])}")
        lines.append(
            f"  flags={_format_counter(data['flags'])} "
            f"trace理由={_format_counter(data['trace_reason'])}")

    reverse = result["difficulty_reverse_diagnosis"]
    lines.append("")
    lines.append("[難易度逆引き失敗診断（dev+validation）]")
    lines.append(
        "testはholdoutのため詳細診断から除外: "
        f"test={reverse['test_records_excluded']}件 "
        f"unknown={reverse['unknown_records_excluded']}件")
    for scope in ("dev", "validation", "dev_validation"):
        data = reverse["by_scope"][scope]
        lines.append(
            f"{scope}: total={data['total']} "
            f"分類={_format_counter(data['classification'])}")
        lines.append(
            f"  screen={_format_counter(data['screen_type'])} "
            f"title={_format_counter(data['title_status'])} "
            f"counts={_format_counter(data['counts_status'])} "
            f"label={_format_counter(data['label_state'])}")
        lines.append(
            "  counts候補="
            f"{_format_counter(data['counts_candidate_state'])} "
            "最近接chart差="
            f"{_format_counter(data['nearest_chart_diff_band'])} "
            f"真値chart={_format_counter(data['truth_chart_state'])}")

    lines.append("")
    lines.append("[判定数候補・結果なし経路]")
    for split in ("overall",) + SPLITS:
        data = (
            result["counts"]["overall"] if split == "overall"
            else result["counts"]["by_split"][split])
        images = data["images"]
        lines.append(
            f"{split}: images={images['total']} "
            f"結果なし={images['no_result']} "
            f"候補なし={images['no_player_candidates']} "
            f"人数不一致={images['player_count_mismatch']} "
            f"trace人数不一致={images['trace_player_count_mismatch']} "
            f"error行画像={images['error_row_images']}")
        lines.append(
            f"  rows={_format_counter(data['rows'])} "
            "正解候補rank="
            f"{_format_counter(data['truth_candidate_rank_band'])} "
            "phase="
            f"{_format_counter(data['truth_candidate_phase'])}")
        lines.append(
            "  結果なしscreen="
            f"{_format_counter(data['no_result_screen_type'])} "
            "領域失敗="
            f"{_format_counter(data['no_result_label_detection_failure_reason'])} "
            "player失敗="
            f"{_format_counter(data['player_failure_reason'])} "
            f"trace error={_format_counter(data['trace_error_type'])}")

    layout = result["layout_diagnostics"]
    lines.append("")
    lines.append("[portrait/multi交差表・領域診断（dev+validation）]")
    lines.append(
        "testはholdoutのため詳細診断から除外: "
        f"test={layout['test_records_excluded']}件 "
        f"unknown={layout['unknown_records_excluded']}件")
    combined = layout["by_scope"]["dev_validation"]
    cross = combined["cross_tabs"]
    lines.append("aspect×screen:")
    for aspect, screens in cross["aspect_x_screen"].items():
        for screen, summary in screens.items():
            title = summary["title"]
            full = summary["full_match"]
            lines.append(
                f"  {aspect}/{screen}: records={summary['records']} "
                f"曲名 match/null/wrong={title['match']}/{title['null']}/"
                f"{title['wrong']} 完全一致={full['match']}/{full['total']} "
                f"結果なし={summary['no_result']} "
                f"人数不一致={summary['player_count_mismatch']}")
    lines.append(
        "aspect×jacket outcome: "
        + _format_cross_counter(cross["aspect_x_jacket_outcome"]))
    lines.append(
        "aspect×jacket method: "
        + _format_cross_counter(cross["aspect_x_jacket_method"]))
    lines.append(
        "screen×jacket outcome: "
        + _format_cross_counter(cross["screen_x_jacket_outcome"]))
    lines.append(
        "screen×jacket method: "
        + _format_cross_counter(cross["screen_x_jacket_method"]))
    lines.append(
        "aspect×title ocr_reason: "
        + _format_cross_counter(cross["aspect_x_title_ocr_reason"]))
    lines.append(
        "screen×title ocr_reason: "
        + _format_cross_counter(cross["screen_x_title_ocr_reason"]))
    lines.append("領域診断（portrait/multiは重複を含む）:")
    for scope in ("dev", "validation", "dev_validation"):
        groups = layout["by_scope"][scope]["groups"]
        for name in ("portrait", "multi", "portrait_multi", "neither"):
            lines.extend(_layout_group_lines(scope, name, groups[name]))
    lines.append("portrait追加フォールバック経路診断:")
    for scope in ("dev", "validation", "dev_validation"):
        diag = layout["by_scope"][scope]["portrait_fallback"]
        for status in ("match", "null", "wrong"):
            data = diag["by_title_status"][status]
            if not data["records"]:
                continue
            lines.append(
                f"  {scope}/portrait/{status}: records={data['records']} "
                f"executed={_format_counter(data['executed'])} "
                f"route={_format_counter(data['route'])} "
                f"reason={_format_counter(data['arbitration_reason'])} "
                f"agreement={_format_counter(data['agreement_source'])} "
                f"distance={_format_counter(data['jacket_distance_band'])} "
                f"margin={_format_counter(data['jacket_margin_band'])} "
                f"rank={_format_counter(data['jacket_rank_band'])} "
                f"bands={_format_counter(data['band_count'])} "
                f"band_reason={_format_counter(data['band_reason'])}")
    lines.append("通常neither仲裁診断:")
    for scope in ("dev", "validation", "dev_validation"):
        diag = layout["by_scope"][scope]["primary_arbitration"]
        for status in ("match", "null", "wrong"):
            data = diag["by_title_status"][status]
            if not data["records"]:
                continue
            lines.append(
                f"  {scope}/neither/{status}: records={data['records']} "
                f"record={_format_counter(data['record'])} "
                f"firing={_format_counter(data['firing'])} "
                f"reason={_format_counter(data['reason'])} "
                f"source={_format_counter(data['source'])} "
                f"jacket_strength={_format_counter(data['jacket_strength'])} "
                f"ocr_strength={_format_counter(data['ocr_strength'])} "
                f"ocr_reason={_format_counter(data['ocr_reason'])} "
                f"distance={_format_counter(data['jacket_distance_band'])} "
                f"margin={_format_counter(data['jacket_margin_band'])} "
                f"fallback={_format_counter(data['fallback_executed'])} "
                f"jacket_selected={_format_counter(data['jacket_selected_status'])} "
                f"ocr_selected={_format_counter(data['ocr_selected_status'])} "
                f"validation={_format_counter(data['validation_decision'])} "
                f"validation_reason={_format_counter(data['validation_reason'])}")
    performance = result.get("performance") or {}
    if performance:
        lines.append("")
        lines.append("[段階別処理時間（dev+validation）]")
        lines.append(
            "testはholdoutのため件数と総時間のみ: "
            f"test={performance['test_records_excluded']}件 "
            f"execution_total={performance['test_execution_total_ms']}ms "
            f"unknown={performance['unknown_records_excluded']}件")
        combined = performance["by_scope"]["dev_validation"]
        execution = combined["execution_ms"]
        queue = combined["queue_wait_ms"]
        decode = combined["image_decode_ms"]
        residual = combined["residual_ms"]
        lines.append(
            f"records={combined['records']} "
            f"performance present/absent="
            f"{combined['performance_present']}/"
            f"{combined['performance_absent']} "
            f"execution median/p90/p95/max/total="
            f"{execution['median']}/{execution['p90']}/"
            f"{execution['p95']}/{execution['max']}/"
            f"{execution['total']}ms "
            f"queue median/p90={queue['median']}/{queue['p90']}ms "
            f"decode median/p90={decode['median']}/{decode['p90']}ms "
            f"residual median/p90={residual['median']}/"
            f"{residual['p90']}ms")
        lines.append(
            "段階（寄与=発火率×中央値の降順）:")
        for stage in combined["stages"]:
            share = stage["share_of_execution"]
            share_text = (
                f"{share * 100:.1f}%" if share is not None else "n/a")
            lines.append(
                f"  {stage['stage']}: fired={stage['count']}/"
                f"{combined['records']} "
                f"({stage['firing_rate'] * 100:.1f}%) "
                f"median/p90/p95/max={stage['median']}/"
                f"{stage['p90']}/{stage['p95']}/{stage['max']}ms "
                f"total={stage['total']}ms share={share_text} "
                f"contribution={stage['contribution_ms_per_record']}ms "
                f"absent={stage['absent']}")
        lines.append(
            f"OCR呼び出し total={combined['ocr_calls']['total']}")
        for purpose, stats in combined["ocr_calls"]["by_purpose"].items():
            per_record = stats["calls_per_record"]
            lines.append(
                f"  ocr/{purpose}: calls={stats['calls_total']} "
                f"per_record median/p90={per_record['median']}/"
                f"{per_record['p90']} total={stats['total_ms']}ms "
                f"pixels_total={stats['pixels_total']} "
                f"pixels_max={stats['pixels_max']} "
                f"errors={stats['errors']}")
        for name, stats in combined["fallbacks"].items():
            lines.append(
                f"  fallback/{name}: executed={stats['executed']} "
                f"adopted={stats['adopted']}")
        rescue = performance.get("label_retry_rescue") or {}
        if rescue:
            def _pct(value):
                return f"{value * 100:.1f}%" if value is not None else "n/a"

            def _rescue_line(label, data):
                outcomes = data["outcomes"]
                return (
                    f"  {label}: fired={data['fired']}/{data['records']} "
                    f"({_pct(data['firing_rate'])}) "
                    f"rescued={data['rescued']} "
                    f"rescue_rate={_pct(data['rescue_rate'])} "
                    f"full={outcomes['rescued_full_match']['count']} "
                    f"partial={outcomes['rescued_partial_match']['count']} "
                    f"unrescued={outcomes['unrescued_no_result']['count']} "
                    f"counts_complete={data['counts_complete']['count']} "
                    f"retry median/p90/max/total="
                    f"{data['retry_ms']['median']}/"
                    f"{data['retry_ms']['p90']}/"
                    f"{data['retry_ms']['max']}/"
                    f"{data['retry_ms']['total']}ms "
                    f"unrescued_time_share="
                    f"{_pct(data['unrescued_retry_time_share'])} "
                    f"absent={data['performance_absent']}")

            lines.append(
                "ラベル検出前処理再試行の救済率"
                "（救済=結果行が得られた件、分母=再試行発火件数、"
                "testはholdoutで除外）:")
            combined_rescue = rescue["by_scope"]["dev_validation"]
            lines.append(_rescue_line("dev+validation", combined_rescue))
            for name in ("rescued_full_match", "rescued_partial_match",
                         "unrescued_no_result"):
                outcome = combined_rescue["outcomes"][name]
                dist = outcome["retry_ms"]
                lines.append(
                    f"    {name}: count={outcome['count']} "
                    f"({_pct(outcome['share_of_fired'])}) "
                    f"retry median/p90/max/total="
                    f"{dist['median']}/{dist['p90']}/{dist['max']}/"
                    f"{dist['total']}ms")
            attempts = combined_rescue.get("attempts") or {}
            if attempts:
                def _dist_text(dist):
                    return ",".join(
                        f"{key}:{count}"
                        for key, count in dist.items()) or "none"

                success_by_scope = attempts.get(
                    "success_by_scope") or {}
                lines.append(
                    f"    attempts: records_with_attempts="
                    f"{attempts['records_with_attempts']} "
                    f"attempts_absent={attempts['attempts_absent']} "
                    f"calls={attempts.get('call_count')} "
                    f"attempt_count="
                    f"{_dist_text(attempts['attempt_count_distribution'])} "
                    f"success_index="
                    f"{_dist_text(attempts['success_index_distribution'])} "
                    f"success_band="
                    f"{_dist_text(success_by_scope.get('band') or {})} "
                    f"success_full="
                    f"{_dist_text(success_by_scope.get('full') or {})}")
            for scope in ("dev", "validation"):
                lines.append(_rescue_line(
                    scope, rescue["by_scope"][scope]))
            for layout, data in combined_rescue["by_layout"].items():
                lines.append(_rescue_line(f"layout/{layout}", data))
        versus_diag = performance.get("versus_check") or {}
        if versus_diag:
            def _pct(value):
                return f"{value * 100:.1f}%" if value is not None else "n/a"

            combined_versus = versus_diag["by_scope"]["dev_validation"]
            paths = combined_versus["paths"]
            reasons = combined_versus["fallback_reasons"]
            lines.append(
                "対戦画面判定（縮小帯OCR＋部分検出フォールバック、"
                "testはholdoutで除外）:")
            lines.append(
                f"  dev+validation: recorded={combined_versus['recorded']}"
                f"/{combined_versus['records']} "
                f"absent={combined_versus['absent']} "
                f"scaled_positive={paths['scaled_positive']} "
                f"scaled_negative={paths['scaled_negative']} "
                f"fallback_positive={paths['fallback_positive']} "
                f"fallback_negative={paths['fallback_negative']} "
                f"fallback_rate={_pct(combined_versus['fallback_rate'])} "
                f"reasons=partial_pair:{reasons['partial_pair']},"
                f"single_draw:{reasons['single_draw']},"
                f"near_token:{reasons['near_token']},"
                f"scaled_error:{reasons['scaled_error']}")
            confidence = combined_versus["positive_hit_confidence"]
            lines.append(
                f"  positive={combined_versus['positive']} "
                "hit_confidence min/median/max: " + " ".join(
                    f"{key}={confidence[key]['min']}/"
                    f"{confidence[key]['median']}/"
                    f"{confidence[key]['max']}"
                    f"(n={confidence[key]['count']})"
                    for key in ("win", "lose", "draw")))
            gate = versus_diag["structural_gate"]["by_scope"][
                "dev_validation"]
            standard = gate["standard"]
            thresholds = standard["thresholds"]
            lines.append(
                "構造ゲート判断材料（標準経路でPERFECT/MISS各1組・"
                "perfect x0が閾値以下なら通過可能）:")
            lines.append(
                f"  standard: records={standard['records']} "
                f"absent={standard['absent']} " + " ".join(
                    f"x0<={name}: {data['passable']}"
                    f"({_pct(data['rate_of_records'])})"
                    for name, data in thresholds.items()))
            for layout, data in gate["by_layout"].items():
                lines.append(
                    f"  layout/{layout}: records={data['records']} "
                    f"absent={data['absent']} " + " ".join(
                        f"x0<={name}: {entry['passable']}"
                        f"({_pct(entry['rate_of_records'])})"
                        for name, entry in data["thresholds"].items()))
            versus_x0 = gate["versus"]["perfect_label_x0"]
            lines.append(
                f"  versus: records={gate['versus']['records']} "
                f"absent={gate['versus']['absent']} "
                f"perfect_label_x0 min/median/max="
                f"{versus_x0['min']}/{versus_x0['median']}/"
                f"{versus_x0['max']}(n={versus_x0['count']})")
        speedup = performance.get("speedup") or {}
        if speedup:
            def _pct(value):
                return f"{value * 100:.1f}%" if value is not None else "n/a"

            counts_tess = speedup["counts_tesseract"]["dev_validation"]
            reasons = counts_tess["reasons"]
            lines.append(
                "判定数tesseract先行（testはholdoutで除外）:")
            adopt_paths = counts_tess.get("adopt_paths") or {}
            lines.append(
                f"  dev+validation: executed_players="
                f"{counts_tess['executed_players']} "
                f"adopted={counts_tess['adopted']} "
                f"(all_high_confidence="
                f"{adopt_paths.get('all_high_confidence', 0)},"
                f"relaxed={adopt_paths.get('relaxed', 0)},"
                f"absent={adopt_paths.get('absent', 0)}) "
                f"adoption_rate={_pct(counts_tess['adoption_rate'])} "
                f"reasons=fewer_than_5:{reasons['fewer_than_5']},"
                f"invalid_values:{reasons['invalid_values']},"
                f"low_confidence:{reasons['low_confidence']},"
                f"sum_mismatch:{reasons['sum_mismatch']},"
                f"error:{reasons['error']} "
                f"retry_attempted={counts_tess.get('retry_attempted', 0)} "
                f"retry_adopted={counts_tess.get('retry_adopted', 0)} "
                f"versus_executed={counts_tess.get('versus_executed', 0)} "
                f"versus_adopted={counts_tess.get('versus_adopted', 0)}")
            buckets = counts_tess.get("min_confidence_buckets") or {}
            lines.append(
                "  min_confidence分布: " + (",".join(
                    f"{bucket}:{count}"
                    for bucket, count in buckets.items()) or "none"))
            cross = (
                counts_tess.get("sum_match_by_confidence_bucket") or {})
            lines.append(
                "  合計一致×confidence帯: " + (",".join(
                    f"{bucket}=一致{data['sum_match']}"
                    f"/不一致{data['sum_mismatch']}"
                    f"/記録なし{data['sum_match_absent']}"
                    for bucket, data in cross.items()) or "none")
                + f" low_confidenceかつ合計一致="
                f"{counts_tess.get('low_confidence_sum_match', 0)}")
            blur = speedup["blur_label_search"]["dev_validation"]
            searches = ",".join(
                f"{key}:{count}"
                for key, count in blur["searches_distribution"].items()
            ) or "none"
            lines.append(
                f"  blur_label_search: fired={blur['fired']} "
                f"early_exit={blur['early_exit']} searches={searches}")
        for scope in ("dev", "validation"):
            data = performance["by_scope"][scope]
            top = ", ".join(
                f"{stage['stage']}="
                f"{stage['contribution_ms_per_record']}ms"
                for stage in data["stages"][:5])
            lines.append(
                f"{scope}: records={data['records']} "
                f"execution median/p90="
                f"{data['execution_ms']['median']}/"
                f"{data['execution_ms']['p90']}ms top={top}")
        lines.append("レイアウト別:")
        for layout, data in combined["by_layout"].items():
            top = ", ".join(
                f"{stage['stage']}="
                f"{stage['contribution_ms_per_record']}ms"
                for stage in data["stages"][:3])
            lines.append(
                f"  {layout}: records={data['records']} "
                f"execution median/p90="
                f"{data['execution_ms']['median']}/"
                f"{data['execution_ms']['p90']}ms top={top}")
        lines.append("人数別:")
        for count, data in combined["by_player_count"].items():
            top = ", ".join(
                f"{stage['stage']}="
                f"{stage['contribution_ms_per_record']}ms"
                for stage in data["stages"][:3])
            lines.append(
                f"  players={count}: records={data['records']} "
                f"execution median/p90="
                f"{data['execution_ms']['median']}/"
                f"{data['execution_ms']['p90']}ms top={top}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Phase 1トレースJSONLを集計分析する（識別子は出さない）")
    parser.add_argument("input", help="トレースJSONL")
    parser.add_argument(
        "--manifest", default=None,
        help="Phase 0 manifest JSON（split等の層別に使う）")
    parser.add_argument("--json", action="store_true", help="JSONで出す")
    args = parser.parse_args(argv)
    try:
        records = trace_cache.load_trace_records(args.input)
        manifest = load_manifest(args.manifest)
        result = analyze_records(records, manifest)
    except (OSError, trace_cache.TraceCacheError,
            TraceAnalyzeError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_text(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
