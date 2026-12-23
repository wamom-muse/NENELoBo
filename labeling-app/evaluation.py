"""予測 vs 正解ラベルの突き合わせによる精度計測。

labeling-app の /api/evaluate と、CLI の evaluate.py の両方から使う。
ペアの形: {"image": str, "label": dict, "prediction": dict | None}
prediction は bot が保存した OCR 結果（{"results": [...]} 形式）。

難易度はプレイヤー単位で正誤を数える。定義:
- 真値（ラベル）difficulty が null のプレイヤーは分母から外し、
  unknown_truth として別に数える。真値が判明している割合を
  coverage（カバー率）として併記する。
- 予測 difficulty が null（行自体が無い場合含む）は、真値が判明して
  いれば不正解として数え、null_predictions にも数える。
- 画像単位の完全一致は、曲名一致・判定数一致に加え、真値が判明して
  いる全プレイヤーの難易度が一致していることを条件とする
  （真値不明のプレイヤーは完全一致を妨げない）。

旧形式ラベル・旧予測も読める。load_pairs に総ノーツ数表を渡すと
旧形式を新形式へ正規化してから評価する（複数人ラベルの難易度逆引き、
旧予測の難易度コピーの個別逆引き）。渡さない場合、旧形式複数人
ラベルの真値難易度は不明として扱う。
"""
import hashlib
import json
import os
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import label_format
import trace_cache

COUNT_KEYS = ("perfect", "great", "good", "bad", "miss")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _norm_title(v):
    if v is None:
        return None
    s = unicodedata.normalize("NFC", str(v)).strip()
    return s or None


def _norm_diff(v):
    if v is None:
        return None
    s = str(v).strip().upper()
    return s or None


def _pred_players(prediction):
    if not isinstance(prediction, dict):
        return []
    results = prediction.get("results")
    if not isinstance(results, list):
        return []
    rows = [r for r in results if isinstance(r, dict)]
    if rows and all(isinstance(r.get("player"), int) for r in rows):
        rows.sort(key=lambda r: r["player"])
    return rows


def _rate(match, total):
    return round(match / total, 4) if total else None


def evaluate_pairs(pairs):
    """予測と正解のペアから、項目別の正解率を集計する。"""
    evaluated = [p for p in pairs if p.get("prediction") is not None]

    title_match = title_total = title_null = 0
    # 難易度はプレイヤー単位。真値不明は分母から外しカバー率を別表示
    diff_match = diff_total = diff_null = diff_unknown_truth = 0
    diff_truth_rows = 0
    count_stat = {k: {"match": 0, "total": 0} for k in COUNT_KEYS}
    rows_match = rows_total = 0
    images_full = 0
    details = []

    for pair in evaluated:
        # 旧形式ラベルでも読めるよう新形式へ寄せる（マスター無しの
        # 正規化では旧形式複数人の真値難易度は不明になる）
        label = label_format.normalize_label(pair["label"])
        pred_rows = _pred_players(pair["prediction"])
        first = pred_rows[0] if pred_rows else {}

        # 曲名は共通なので先頭プレイヤーの予測と比較する
        t_pred, t_truth = _norm_title(first.get("song_title")), _norm_title(label.get("song_title"))
        title_total += 1
        if t_pred is None:
            title_null += 1
        title_ok = t_pred is not None and t_pred == t_truth
        if title_ok:
            title_match += 1

        # 判定数と難易度（プレイヤー行ごと）
        truth_rows = label.get("players") or []
        player_diffs = []
        difficulty_players = []
        diff_ok = True
        rows_ok = len(pred_rows) == len(truth_rows)
        for i, trow in enumerate(truth_rows):
            prow = pred_rows[i] if i < len(pred_rows) else {}
            diffs = {}
            for k in COUNT_KEYS:
                count_stat[k]["total"] += 1
                pv, tv = prow.get(k), trow.get(k)
                if isinstance(pv, int) and pv == tv:
                    count_stat[k]["match"] += 1
                else:
                    diffs[k] = [pv, tv]
            rows_total += 1
            if diffs:
                rows_ok = False
                player_diffs.append({"player": i + 1, "diffs": diffs})
            else:
                rows_match += 1

            d_pred = _norm_diff(prow.get("song_difficulty"))
            d_truth = _norm_diff(trow.get("difficulty"))
            diff_truth_rows += 1
            if d_truth is None:
                diff_unknown_truth += 1
                difficulty_players.append(
                    {"player": i + 1, "pred": d_pred, "truth": None,
                     "ok": None})
                continue
            diff_total += 1
            if d_pred is None:
                diff_null += 1
            ok = d_pred is not None and d_pred == d_truth
            if ok:
                diff_match += 1
            else:
                diff_ok = False
            difficulty_players.append(
                {"player": i + 1, "pred": d_pred, "truth": d_truth,
                 "ok": ok})

        full = bool(title_ok and diff_ok and rows_ok)
        if full:
            images_full += 1
        details.append(
            {
                "image": pair["image"],
                "full_match": full,
                "title": {"pred": t_pred, "truth": t_truth, "ok": title_ok},
                "difficulty": {"ok": diff_ok, "players": difficulty_players},
                "player_diffs": player_diffs,
                "extra_pred_players": max(0, len(pred_rows) - len(truth_rows)),
            }
        )

    n = len(evaluated)
    return {
        "total_labels": len(pairs),
        "evaluated": n,
        "without_prediction": len(pairs) - n,
        "title": {
            "match": title_match,
            "total": title_total,
            "rate": _rate(title_match, title_total),
            "null_predictions": title_null,
        },
        "difficulty": {
            "match": diff_match,
            "total": diff_total,
            "rate": _rate(diff_match, diff_total),
            "null_predictions": diff_null,
            "unknown_truth": diff_unknown_truth,
            # 真値難易度が判明しているプレイヤーの割合
            "coverage": {
                "match": diff_total,
                "total": diff_truth_rows,
                "rate": _rate(diff_total, diff_truth_rows),
            },
        },
        "counts": {
            k: {"match": v["match"], "total": v["total"], "rate": _rate(v["match"], v["total"])}
            for k, v in count_stat.items()
        },
        "player_rows": {"match": rows_match, "total": rows_total, "rate": _rate(rows_match, rows_total)},
        "images_full_match": {"match": images_full, "total": n, "rate": _rate(images_full, n)},
        "details": details,
    }


def load_pairs(images_dir, total_notes_map=None):
    """データディレクトリから (label, prediction) のペアを読み込む。

    ラベルは <画像名>.json、予測はラベル内の prediction か、
    無ければ <画像名>.ocr.json を使う。total_notes_map（曲名 ->
    {難易度: 総ノーツ数}）を渡すと、旧形式ラベル・旧予測を新形式へ
    正規化してから返す。
    """
    images_dir = Path(images_dir)
    pairs = []
    for img in sorted(images_dir.iterdir()):
        if not (img.is_file() and img.suffix.lower() in IMAGE_EXTS):
            continue
        label_file = images_dir / (img.name + ".json")
        if not label_file.exists():
            continue
        try:
            with open(label_file, encoding="utf-8") as f:
                label = json.load(f)
        except Exception:
            continue
        prediction = label.get("prediction") if isinstance(label, dict) else None
        if prediction is None:
            ocr_file = images_dir / (img.name + ".ocr.json")
            if ocr_file.exists():
                try:
                    with open(ocr_file, encoding="utf-8") as f:
                        prediction = json.load(f)
                except Exception:
                    prediction = None
        if total_notes_map is not None:
            label = label_format.normalize_label(label, total_notes_map)
            if prediction is not None:
                prediction = label_format.normalize_prediction(
                    prediction, total_notes_map)
        pairs.append({"image": img.name, "label": label, "prediction": prediction})
    return pairs


def _image_content_type(filename):
    # result-calc はパートの Content-Type が image/png / jpeg / webp の
    # ときだけ受け付ける（それ以外は 400）ため、拡張子から正しく付ける
    suffix = Path(filename).suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    return "image/png"


def fetch_prediction(url, filename, data: bytes, timeout=180, trace=False):
    """result-calc の /ocr に画像を送り、予測 JSON を返す。"""
    boundary = "----eval-" + uuid.uuid4().hex
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{filename}"\r\n'
        f"Content-Type: {_image_content_type(filename)}\r\n\r\n"
    ).encode()
    trace_value = "1" if trace else "0"
    tail = (
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="debug"\r\n\r\n0\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="trace"\r\n\r\n'
        f"{trace_value}\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    req = urllib.request.Request(
        url,
        data=head + data + tail,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            # 優先キュー用。リプレイは bot / bot-mini より後回しでよい
            "X-Nenelobo-Source": "labeling-app",
            # OCR APIキー（設定時のみ。docs/api.md）
            **({"X-API-Key": os.environ["OCR_API_KEY"]}
               if os.environ.get("OCR_API_KEY") else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {body}") from e


def _pair_sha256(images_dir, pair, data=None):
    sha256 = pair.get("_sha256")
    if isinstance(sha256, str) and sha256:
        return sha256.lower()
    if data is None:
        data = (Path(images_dir) / pair["image"]).read_bytes()
    sha256 = hashlib.sha256(data).hexdigest()
    pair["_sha256"] = sha256
    return sha256


def replay_pairs(images_dir, pairs, url, trace_path=None,
                 overwrite_trace=False, progress=False, concurrency=1):
    """各ラベル画像を現在の result-calc に送り直し、予測を差し替えたペアを返す。

    trace_path を明示した場合だけ、運用者専用トレースを要求して
    {trace, label} envelope をJSONLへ1件ごとに追記・flushする。
    既存JSONLに収録済みの image_id は再送せず、保存済みトレースの
    最終結果を予測として使うため、同じコマンドで途中から再開できる。
    overwrite_trace=True の場合も、最初のトレース取得に成功するまでは
    既存ファイルを消さない（設定ミスで収集済み分を失わないため）。

    concurrency は1〜3。並行時もJSONL追記はメインスレッドで直列化し、
    結果は選択順に戻す。トレース収集では最初の成功を確認するまで
    逐次実行し、OCR_ALLOW_TRACE／運用者キーの設定ミスで大量送信
    しない。個別画像のOCR失敗は記録して次へ進み、収集済み分は残す。
    返却する prediction からは trace を剥がし、通常の保存済み予測へ
    混ぜない。
    """
    if (not isinstance(concurrency, int)
            or isinstance(concurrency, bool)
            or not 1 <= concurrency <= 3):
        raise ValueError("concurrency は1〜3の整数で指定してください")
    images_dir = Path(images_dir)
    trace_path = Path(trace_path) if trace_path is not None else None
    existing_records = {}
    if trace_path is not None and not overwrite_trace:
        # 壊れた既存JSONLは行番号付きエラー。黙って上書き・無視しない。
        for record in trace_cache.load_trace_records(trace_path) \
                if trace_path.exists() else []:
            image_id = record["trace"].get("image_id")
            if not isinstance(image_id, str) or not image_id:
                raise trace_cache.TraceCacheError(
                    f"{trace_path}:{record['line']}: "
                    "trace.image_id がありません")
            existing_records[image_id] = record["trace"]

    results = [None] * len(pairs)
    attempted = succeeded = skipped = failed = done = 0
    failures = []
    started = time.monotonic()
    trace_file = None

    def emit_progress():
        if not progress:
            return
        if done % 10 != 0 and done != len(pairs):
            return
        elapsed = time.monotonic() - started
        completed_attempts = succeeded + failed
        eta = ""
        if completed_attempts and done < len(pairs):
            # 実測した1件あたり時間からの概算。保証値ではない。
            eta_seconds = (
                elapsed / completed_attempts * (len(pairs) - done))
            eta = f" ETA約{eta_seconds:.0f}秒（実測からの概算）"
        print(
            f"リプレイ進捗: {done}/{len(pairs)} "
            f"成功{succeeded} スキップ{skipped} 失敗{failed} "
            f"経過{elapsed:.0f}秒{eta}",
            flush=True)

    def mark_done():
        nonlocal done
        done += 1
        emit_progress()

    def resolve_skip(entry, trace):
        nonlocal skipped
        skipped += 1
        final = (trace or {}).get("final") or {}
        results[entry["index"]] = {
            "image": entry["pair"]["image"],
            "label": entry["pair"]["label"],
            "prediction": {"results": final.get("results") or []},
        }
        mark_done()

    def record_failure(entry, message):
        nonlocal failed
        failed += 1
        failures.append((entry["index"], entry["pair"]["image"], message))
        results[entry["index"]] = {
            "image": entry["pair"]["image"],
            "label": entry["pair"]["label"],
            "prediction": None,
            "_replay_error": message,
        }
        mark_done()
        return "failed", None

    def record_prediction(entry, pred):
        """成功を記録する。トレース欠落だけは呼び出し側で扱う。"""
        nonlocal succeeded, trace_file
        trace = None
        if trace_path is not None:
            trace = pred.pop("trace", None)
            trace_error = pred.pop("trace_error", None)
            if not isinstance(trace, dict):
                message = (
                    "トレースが返りませんでした。result-calc の "
                    "OCR_ALLOW_TRACE=1 と運用者キー（OCR_API_KEY）を"
                    f"確認してください: {trace_error or 'trace missing'}")
                return "trace_missing", message
            trace_id = trace.get("image_id")
            if not (isinstance(trace_id, str)
                    and trace_id in existing_records):
                if trace_file is None:
                    trace_path.parent.mkdir(parents=True, exist_ok=True)
                    # overwrite は最初の成功後にだけ既存を切り捨てる。
                    mode = "w" if overwrite_trace else "a"
                    trace_file = open(trace_path, mode, encoding="utf-8")
                envelope = {"trace": trace, "label": entry["pair"]["label"]}
                trace_file.write(
                    json.dumps(envelope, ensure_ascii=False) + "\n")
                trace_file.flush()
                os.fsync(trace_file.fileno())
            if isinstance(trace_id, str) and trace_id:
                existing_records[trace_id] = trace
        succeeded += 1
        results[entry["index"]] = {
            "image": entry["pair"]["image"],
            "label": entry["pair"]["label"],
            "prediction": pred,
        }
        mark_done()
        return "success", trace

    def fetch_entry(entry):
        data = (images_dir / entry["pair"]["image"]).read_bytes()
        return fetch_prediction(
            url, entry["pair"]["image"], data,
            trace=trace_path is not None)

    def process_entry(entry):
        nonlocal attempted
        attempted += 1
        try:
            pred = fetch_entry(entry)
        except Exception as e:
            return record_failure(entry, str(e))
        return record_prediction(entry, pred)

    pending = []
    for index, pair in enumerate(pairs):
        entry = {"index": index, "pair": pair, "image_id": None}
        if trace_path is not None:
            try:
                entry["image_id"] = "sha256:" + _pair_sha256(
                    images_dir, pair)
            except Exception as e:
                record_failure(entry, str(e))
                continue
            existing_trace = existing_records.get(entry["image_id"])
            if existing_trace is not None:
                resolve_skip(entry, existing_trace)
                continue
        pending.append(entry)

    # 並行トレース収集では、最初の成功で設定が正しいことを確認する
    # まで逐次実行する。個別失敗が続く間も大量送信しない。
    trace_verified = trace_path is None
    try:
        while pending:
            if concurrency == 1 or not trace_verified:
                entry = pending.pop(0)
                if trace_path is not None:
                    existing_trace = existing_records.get(
                        entry["image_id"])
                    if existing_trace is not None:
                        resolve_skip(entry, existing_trace)
                        continue
                status, detail = process_entry(entry)
                if status == "success":
                    trace_verified = True
                elif status == "trace_missing":
                    if concurrency > 1 or (
                            attempted == 1 and succeeded == 0):
                        raise RuntimeError(detail)
                    record_failure(entry, detail)
                continue

            primaries = []
            duplicates = []
            seen_image_ids = set()
            for entry in pending:
                if trace_path is not None:
                    existing_trace = existing_records.get(
                        entry["image_id"])
                    if existing_trace is not None:
                        resolve_skip(entry, existing_trace)
                        continue
                    if entry["image_id"] in seen_image_ids:
                        duplicates.append(entry)
                        continue
                    seen_image_ids.add(entry["image_id"])
                primaries.append(entry)
            pending = []
            outcomes = {}
            attempted += len(primaries)
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                future_to_entry = {
                    executor.submit(fetch_entry, entry): entry
                    for entry in primaries
                }
                for future in as_completed(future_to_entry):
                    entry = future_to_entry[future]
                    try:
                        pred = future.result()
                    except Exception as e:
                        record_failure(entry, str(e))
                        outcomes[entry["image_id"]] = ("failed", None)
                        continue
                    status, detail = record_prediction(entry, pred)
                    if status == "trace_missing":
                        record_failure(entry, detail)
                        outcomes[entry["image_id"]] = ("failed", None)
                    else:
                        outcomes[entry["image_id"]] = (status, detail)
            for entry in duplicates:
                status, trace = outcomes.get(
                    entry["image_id"], ("failed", None))
                if status == "success":
                    resolve_skip(
                        entry,
                        trace or existing_records.get(entry["image_id"]))
                else:
                    # 先行pairが失敗した同一SHAは、逐次実行時と同じく
                    # 次の周回で改めて試行する。
                    pending.append(entry)
    finally:
        if trace_file is not None:
            trace_file.close()

    if failures and succeeded == 0 and skipped == 0:
        first = sorted(failures)[0][2]
        raise RuntimeError(
            f"リプレイが全件失敗しました（{len(failures)}件）: {first}")
    if failures and progress:
        print(f"リプレイ失敗: {len(failures)}件", flush=True)
        for _index, image, message in sorted(failures)[:20]:
            print(f"  {image}: {message}", flush=True)
        if len(failures) > 20:
            print(f"  ...ほか{len(failures) - 20}件", flush=True)
    return results
