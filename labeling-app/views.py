"""ラベリング画面・API のルート関数。

エンドポイント名を従来通りに保つため、登録は app.py が
add_url_rule で行う（Blueprint の接頭辞を付けない）。
"""
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import jsonify, render_template_string, request, send_from_directory

from auth import actor
import boxes as label_boxes
from discord_edit import sync_card_state_edit, sync_message
from evaluation import evaluate_pairs, load_pairs, replay_pairs
import label_format
from state import (
    AUDIT_LOG_PATH, CLAIM_TTL_SECONDS, DISCARDED_DIR, EVALUATE_CACHE_TTL,
    IMAGE_EXTS, IMAGES_DIR, JST, MEDIUM_DIR, MUSICS_JSON,
    REPLAY_MAX, RESULT_CALC_URL,
    SKIP_TTL_SECONDS, THUMBS_DIR, _boxes_queue_cache, _claims,
    _evaluate_cache, _image_size_cache, _ranking_cache, _ranking_lock,
    _skipped,
    _state_lock, _thumb_inflight, _thumb_lock, _thumb_semaphore,
    _tier_cache, _titles_cache,
)
from store import (
    _cached_list_images, _purge_claims_locked, append_audit, boxes_draft_path,
    boxes_path, boxes_version, label_version, list_images, load_json_file,
    load_name_hashes, load_not_result, load_prediction, prediction_path,
    read_recent_audit_history, release_claim, safe_image_path, save_not_result,
    sidecar_path, total_notes_map,
)
from templates import INDEX_HTML

def favicon():
    return "", 204


def index():
    return render_template_string(INDEX_HTML)


def _boxes_progress(items):
    """座標進捗の (完了数, 対象数)。

    座標入力の対象は通常入力（ラベルサイドカー保存）が終わっている
    画像だけ。通常未入力のまま座標だけ入っている画像は、通常入力が
    終わるまで進捗の分子・分母どちらにも数えない（データは消さない）。
    """
    labeled_items = [i for i in items if i["labeled"]]
    done = sum(1 for i in labeled_items if i.get("has_boxes"))
    return done, len(labeled_items)


def api_images():
    items = _cached_list_images()
    labeled = sum(1 for i in items if i["labeled"])
    boxes_done, boxes_total = _boxes_progress(items)
    a = actor()
    uid = str(a.get("id") or "")
    now = time.monotonic()
    with _state_lock:
        _purge_claims_locked(now)
        claims = dict(_claims)
    # 表示に要る分だけ返す: 未入力はOCR古い順に200件、入力済みは新しい順に50件
    unlabeled = sorted(
        (i for i in items if not i["labeled"]),
        key=lambda i: (i["ocr_at"] if i.get("ocr_at") is not None
                       else float("inf"), i["name"]))[:200]
    done = sorted((i for i in items if i["labeled"]),
                  key=lambda i: i["name"], reverse=True)[:50]
    out = []
    for i in unlabeled + done:
        claim = claims.get(i["name"])
        if claim:
            i = {**i, "claimed_by": claim.get("username") or "",
                 "claimed_by_me": claim["user_id"] == uid}
        out.append(i)
    return jsonify({
        "total": len(items),
        "labeled": labeled,
        "boxes_done": boxes_done,
        "boxes_total": boxes_total,
        "images": out,
    })


_IMAGE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_QUERY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LABELED_SEARCH_MAX_DAYS = 7
LABELED_SEARCH_MAX_LIMIT = 200
HISTORY_MAX_LIMIT = 200


def _parse_image_date(name):
    m = _IMAGE_DATE_RE.match(name)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def api_labeled():
    """指定日を中心に前後N日の入力済み画像一覧を返す。

    _cached_list_images() を再利用し、HDD全走査を増やさない。
    ラベルサイドカーからの曲名読込は日付一致・上限内の件数だけに限定する。
    """
    raw_date = (request.args.get("date") or "").strip()
    if not raw_date:
        target_date = datetime.now(JST).date()
    else:
        if not _QUERY_DATE_RE.match(raw_date):
            return jsonify({"error": "date は YYYY-MM-DD 形式で指定してください"}), 400
        try:
            target_date = date.fromisoformat(raw_date)
        except ValueError:
            return jsonify({"error": "date が不正な日付です"}), 400
    try:
        days = int(request.args.get("days", 2))
    except ValueError:
        days = 2
    days = max(0, min(days, LABELED_SEARCH_MAX_DAYS))
    try:
        limit = int(request.args.get("limit", LABELED_SEARCH_MAX_LIMIT))
    except ValueError:
        limit = LABELED_SEARCH_MAX_LIMIT
    limit = max(1, min(limit, LABELED_SEARCH_MAX_LIMIT))

    start_date = target_date - timedelta(days=days)
    end_date = target_date + timedelta(days=days)

    matched = []
    for item in _cached_list_images():
        if not (item["labeled"] or item.get("has_boxes")):
            continue
        img_date = _parse_image_date(item["name"])
        if img_date is None or not (start_date <= img_date <= end_date):
            continue
        matched.append(item)
    matched.sort(key=lambda i: i["name"])
    total = len(matched)
    selected = matched[:limit]

    out = []
    for item in selected:
        song_title = ""
        if item["labeled"]:
            label = load_json_file(sidecar_path(item["name"]))
            if isinstance(label, dict):
                song_title = str(label.get("song_title") or "")
        entry = {
            "name": item["name"],
            "labeled": bool(item["labeled"]),
            "has_boxes": bool(item.get("has_boxes")),
            "has_draft": bool(item.get("has_draft")),
            "source": item.get("source"),
            "song_title": song_title,
        }
        out.append(entry)
    return jsonify({
        "date": target_date.isoformat(),
        "days": days,
        "from": start_date.isoformat(),
        "to": end_date.isoformat(),
        "total": total,
        "limit": limit,
        "images": out,
    })


def api_history():
    """監査ログ末尾から最近の保存履歴（label_save / boxes_save）を返す。

    owner は全体、member は自分の分のみ（申告一覧の権限方針と揃える）。
    """
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    limit = max(1, min(limit, HISTORY_MAX_LIMIT))
    a = actor()
    user_id = None if a.get("role") == "owner" else str(a.get("id") or "")
    items = read_recent_audit_history(limit=limit, user_id=user_id)
    return jsonify({"items": items})


def api_me():
    a = actor()
    return jsonify({
        "user_id": a.get("id"), "username": a.get("username") or "",
        "role": a.get("role"),
    })


def _queue_tier(prediction):
    """優先キューの階層と理由。(tier, reason) を返す。

    0: 曲名null / 難易度null / 結果なし・エラー行（要人間入力）
    1: 判定数補正あり（要確認）
    2: 整合性OK（サンプル検証用）
    """
    if not isinstance(prediction, dict):
        return 0, "予測なし"
    results = prediction.get("results")
    if not isinstance(results, list) or not results:
        return 0, "結果なし"
    rows = [r for r in results if isinstance(r, dict)]
    if len(rows) != len(results) or any(r.get("error") for r in rows):
        return 0, "エラー行"
    if any(not r.get("song_title") for r in rows):
        return 0, "曲名null"
    for r in rows:
        total = sum(int(r.get(k) or 0)
                    for k in ("perfect", "great", "good", "bad", "miss"))
        # 判定合計0は切断者で難易度nullが正常
        if total > 0 and not r.get("song_difficulty"):
            return 0, "難易度null"
    if any(r.get("counts_corrected") for r in rows):
        return 1, "判定数補正あり"
    return 2, "整合性OK"


def _queue_tier_cached(name, ocr_at_hint=None):
    cached = _tier_cache.get(name)
    # 一覧走査で得た予測mtimeと一致すれば stat し直さない
    # （未入力全件分のstatがキュー取得のたびにHDDを叩いていた）
    if cached and ocr_at_hint is not None and cached[0] is not None \
            and cached[0][0] == ocr_at_hint:
        return cached[1], cached[2], cached[3]
    p = prediction_path(name)
    try:
        stat = p.stat()
        key = (stat.st_mtime, stat.st_size)
    except OSError:
        key = None
    if cached and cached[0] == key:
        return cached[1], cached[2], cached[3]
    tier, reason = _queue_tier(load_prediction(name))
    # 予測サイドカーの更新時刻 ≒ OCRした日時。キューの並びに使う
    ocr_at = key[0] if key else None
    _tier_cache[name] = (key, tier, reason, ocr_at)
    return tier, reason, ocr_at


def api_queue():
    """未ラベルの優先キュー。申告済み・他人の担当中・スキップ済みは除く。"""
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    limit = max(1, min(limit, 500))
    a = actor()
    uid = str(a.get("id") or "")
    not_result = load_not_result()
    now = time.monotonic()
    with _state_lock:
        _purge_claims_locked(now)
        claims = dict(_claims)
        skipped = set(_skipped.get(uid, {}))
    # 入力済み画像と同一ハッシュの重複（別チャンネル投稿等）は
    # 未入力として出さない
    name_hash = load_name_hashes()
    tiers = {0: [], 1: [], 2: []}
    total_unlabeled = 0
    total_images = 0
    total_labeled = 0
    total_boxes_done = 0
    labeled_hashes = set()
    items_all = _cached_list_images()
    for item in items_all:
        if item["labeled"] and name_hash.get(item["name"]):
            labeled_hashes.add(name_hash[item["name"]])
    for item in items_all:
        total_images += 1
        if item["labeled"] and item.get("has_boxes"):
            total_boxes_done += 1
        if item["labeled"]:
            total_labeled += 1
            continue
        if name_hash.get(item["name"]) in labeled_hashes:
            continue
        total_unlabeled += 1
        name = item["name"]
        if name in not_result:
            continue
        claim = claims.get(name)
        if claim and claim["user_id"] != uid:
            continue
        tier, reason, ocr_at = _queue_tier_cached(name, item.get("ocr_at"))
        tiers[tier].append({
            "name": name, "tier": tier, "reason": reason,
            "ocr_at": ocr_at,
            "has_prediction": item["has_prediction"],
            "cached": item.get("cached", False),
            "claimed_by_me": bool(claim and claim["user_id"] == uid),
            "skipped": name in skipped,
        })
    for tier in tiers.values():
        # OCRしたのが古い順（新規追加分ばかり見られて
        # キャッシュ生成が散らかるのを防ぐ）。スキップ済みは後回し
        tier.sort(key=lambda i: (i["skipped"],
                                 i["ocr_at"] if i["ocr_at"] is not None
                                 else float("inf"),
                                 i["name"]))
    # 役割で割り当てを分ける:
    #  鯖民: 曲名・難易度が特定できてコンボ数も合うもの（tier2）と、
    #        何も取得できていないもの（結果なし・予測なし）を優先
    #  オーナー: 曲名・難易度が特定できていないものと、
    #            コンボ数が合わないもの（補正あり）を優先
    def role_rank(item):
        no_result = item["reason"] in ("結果なし", "予測なし")
        if a.get("role") == "owner":
            return 1 if (item["tier"] == 2 or no_result) else 0
        return 0 if (item["tier"] == 2 or no_result) else 1

    queue = tiers[0] + tiers[1] + tiers[2]
    if request.args.get("order") == "newest":
        # 投稿日時の新しい順（ファイル名先頭がISO日時）。
        # 役割割り当てとスキップ後回しは現行のまま
        queue.sort(key=lambda i: i["name"], reverse=True)
        queue.sort(key=lambda i: (role_rank(i), i["skipped"]))
    else:
        queue.sort(key=lambda i: (role_rank(i), i["skipped"],
                                  i["ocr_at"] if i["ocr_at"] is not None
                                  else float("inf"),
                                  i["name"]))
    return jsonify({
        "total": total_images,
        "labeled": total_labeled,
        "boxes_done": total_boxes_done,
        "boxes_total": total_labeled,
        "total_unlabeled": total_unlabeled,
        "not_result_count": len(not_result),
        "tier_counts": {str(k): len(v) for k, v in tiers.items()},
        "queue": queue[:limit],
        "queue_total": len(queue),
    })


def api_claim(name):
    """担当ロックを取得する（約15分）。他人の担当中なら 409。"""
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    a = actor()
    uid = str(a.get("id") or "")
    now = time.monotonic()
    with _state_lock:
        _purge_claims_locked(now)
        claim = _claims.get(name)
        if claim and claim["user_id"] != uid:
            return jsonify({
                "error": "他の人が作業中です",
                "claimed_by": claim.get("username") or "",
            }), 409
        _claims[name] = {
            "user_id": uid, "username": a.get("username") or "",
            "expires_at": now + CLAIM_TTL_SECONDS,
        }
    return jsonify({"ok": True, "ttl_seconds": CLAIM_TTL_SECONDS})


def api_release_claim(name):
    a = actor()
    release_claim(name, None if a.get("role") == "owner" else a.get("id"))
    return jsonify({"ok": True})


def api_queue_skip():
    """この画像をしばらく自分のキューから外す（担当も解放）。"""
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "")
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    a = actor()
    uid = str(a.get("id") or "")
    with _state_lock:
        _skipped.setdefault(uid, {})[name] = (
            time.monotonic() + SKIP_TTL_SECONDS)
    release_claim(name, a.get("id"))
    return jsonify({"ok": True})


def api_not_result_list():
    """「リザルトでない」申告の一覧。member は自分の申告のみ。"""
    a = actor()
    data = load_not_result()
    items = []
    for name, info in sorted(data.items()):
        if a.get("role") != "owner" and str(
                (info.get("reported_by") or {}).get("id") or "") != str(
                a.get("id") or ""):
            continue
        items.append({"name": name, **info})
    return jsonify({"count": len(items), "items": items})


def api_not_result_report(name):
    """「リザルトでない」申告（フラグ付けのみ。破棄はオーナーのみ）。"""
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    a = actor()
    with _state_lock:
        data = load_not_result()
        if name not in data:
            data[name] = {
                "reported_by": {
                    "id": a.get("id"),
                    "username": a.get("username") or "",
                },
                "reported_at": datetime.now(JST).isoformat(
                    timespec="seconds"),
            }
            save_not_result(data)
            append_audit("not_result_report", name, new=data[name])
    release_claim(name, a.get("id"))
    return jsonify({"ok": True, "not_result": data[name]})


def api_not_result_clear(name):
    """申告の取り消し。member は自分の申告のみ、オーナーは全て可。"""
    a = actor()
    with _state_lock:
        data = load_not_result()
        info = data.get(name)
        if info is None:
            return jsonify({"ok": True})
        if a.get("role") != "owner" and str(
                (info.get("reported_by") or {}).get("id") or "") != str(
                a.get("id") or ""):
            return jsonify({"error": "他の人の申告は取り消せません"}), 403
        del data[name]
        save_not_result(data)
    append_audit("not_result_clear", name, old=info)
    return jsonify({"ok": True})


def _apply_ranking_record(per_user, record):
    if not isinstance(record, dict):
        return
    action = record.get("action")
    if action not in ("label_save", "boxes_save") or not record.get("user_id"):
        return
    uid = str(record["user_id"])
    entry = per_user.setdefault(uid, {
        "user_id": uid,
        "username": record.get("username") or "",
        "label_saves": 0,
        "boxes_saves": 0,
        "label_images": set(),
        "boxes_images": set(),
    })
    if action == "label_save":
        entry["label_saves"] += 1
        if record.get("image"):
            entry["label_images"].add(record["image"])
    else:
        # boxes_save は auto-confirmed / manual どちらも確認した貢献として数える
        entry["boxes_saves"] += 1
        if record.get("image"):
            entry["boxes_images"].add(record["image"])
    if record.get("username"):
        entry["username"] = record["username"]


def api_ranking():
    """貢献ランキング（監査ログの通常ラベル・座標保存件数から集計）。

    初回だけ監査ログを全読みし、以降は前回読んだ位置から追記分だけを
    集計する。保存直後や残量表示の更新に合わせて再取得しても、
    監査ログ全体を読み直さずに最新順位を返せる。
    """
    with _ranking_lock:
        try:
            st = AUDIT_LOG_PATH.stat()
            file_id = (st.st_dev, st.st_ino)
            size = st.st_size
        except OSError:
            file_id = None
            size = 0

        offset = _ranking_cache.get("offset", 0)
        per_user = _ranking_cache.get("per_user")
        if not isinstance(per_user, dict):
            per_user = {}
        # ログの差し替え・切り詰め時は、古い集計を持ち越さず最初から読む。
        if file_id != _ranking_cache.get("file_id") or size < offset:
            offset = 0
            per_user = {}

        if file_id is not None and size > offset:
            try:
                with open(AUDIT_LOG_PATH, "rb") as f:
                    f.seek(offset)
                    chunk = f.read()
            except OSError:
                chunk = b""
            # 追記途中の末尾行は次回に回し、完全な行だけを集計する。
            complete, sep, _partial = chunk.rpartition(b"\n")
            if sep:
                for raw_line in complete.splitlines():
                    try:
                        record = json.loads(
                            raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    _apply_ranking_record(per_user, record)
                offset += len(complete) + len(sep)

        ranking = []
        for e in per_user.values():
            label_images = len(e["label_images"])
            boxes_images = len(e["boxes_images"])
            label_saves = e["label_saves"]
            boxes_saves = e["boxes_saves"]
            ranking.append({
                "user_id": e["user_id"],
                "username": e["username"],
                "images": label_images + boxes_images,
                "saves": label_saves + boxes_saves,
                "label_images": label_images,
                "boxes_images": boxes_images,
                "label_saves": label_saves,
                "boxes_saves": boxes_saves,
            })
        ranking.sort(key=lambda e: (-e["images"], -e["saves"], e["username"]))
        result = {"ranking": ranking}
        _ranking_cache.update(
            key=(file_id, offset),
            result=result,
            checked_at=time.monotonic(),
            offset=offset,
            per_user=per_user,
            file_id=file_id,
        )
        return jsonify(result)


def serve_image(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    resp = send_from_directory(IMAGES_DIR, name)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp




def _resized_path(name, out_dir, max_dim, quality):
    src = safe_image_path(name)
    if src is None:
        discarded = _safe_path_in(DISCARDED_DIR, name)
        if discarded is None or not discarded.is_file():
            return None
        src = discarded
    out = out_dir / (name + ".jpg")
    try:
        if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
            return out
    except OSError:
        pass
    # 生成は名前別ロックで1件に寄せ、同時生成は2件までに制限する。
    # 全体ロックだと未生成サムネイル1件が一覧全体を塞いでいた。
    import threading
    with _thumb_lock:
        name_lock = _thumb_inflight.setdefault(
            (str(out_dir), name), threading.Lock())
    with name_lock:
        try:
            if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
                return out
            with _thumb_semaphore:
                from PIL import Image
                with Image.open(src) as im:
                    im = im.convert("RGB")
                    im.thumbnail((max_dim, max_dim))
                    tmp = out.with_name(
                        out.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
                    im.save(tmp, "JPEG", quality=quality)
                    os.replace(tmp, out)
            return out
        except Exception:
            return src


def serve_thumb(name):
    thumb = _resized_path(name, THUMBS_DIR, 320, 70)
    if thumb is None:
        return jsonify({"error": "not found"}), 404
    resp = send_from_directory(thumb.parent, thumb.name)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


def serve_medium(name):
    # 編集画面用の中サイズ。フルサイズ（ロスレスWebP等）は
    # クリック拡大時だけ読み込む。
    medium = _resized_path(name, MEDIUM_DIR, 1440, 82)
    if medium is None:
        return jsonify({"error": "not found"}), 404
    resp = send_from_directory(medium.parent, medium.name)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


def _file_key(path):
    try:
        st = path.stat()
        return (st.st_mtime, st.st_size)
    except OSError:
        return None


def api_titles():
    # 曲名と読み（ひらがな）を返す。読みは song-pronu 生成データから。
    # マスターJSONの再読込はmtime+sizeが変わるまでしない。
    pron_path = MUSICS_JSON.parent / "song_pronunciation.json"
    key = (_file_key(MUSICS_JSON), _file_key(pron_path))
    if _titles_cache["key"] == key and _titles_cache["result"] is not None:
        resp = jsonify(_titles_cache["result"])
        resp.headers["Cache-Control"] = "private, max-age=3600"
        return resp
    titles = []
    try:
        with open(MUSICS_JSON, encoding="utf-8") as f:
            musics = json.load(f)
        titles = [s["title"] for s in musics if s.get("title")]
    except Exception:
        titles = []
    readings = {}
    try:
        with open(pron_path, encoding="utf-8") as f:
            for song in json.load(f):
                if song.get("title") and song.get("songPronunciation"):
                    readings[song["title"]] = song["songPronunciation"]
    except Exception:
        readings = {}
    notes = total_notes_map()
    result = {"titles": [
        {"title": title, "reading": readings.get(title, ""),
         "notes": notes.get(title, {})}
        for title in titles
    ]}
    _titles_cache.update(key=key, result=result)
    resp = jsonify(result)
    # 曲マスターは日単位でしか変わらない。初回読み込みを軽くするため
    # ブラウザに1時間キャッシュさせる（新曲は最大1時間遅れて候補に出る）
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


def get_prediction(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    pred = load_prediction(name)
    if pred is None:
        return jsonify({"has_prediction": False})
    # 旧予測（song_level 入り・難易度コピー）も新形式で返す
    pred = label_format.normalize_prediction(pred, total_notes_map())
    return jsonify({"has_prediction": True, "prediction": pred})


def _image_size(name):
    """原画像の (width, height)。読めなければ (None, None)。

    下書きが切り抜き基準座標のときの変換にだけ使う。
    """
    cached = _image_size_cache.get(name)
    if cached is not None:
        return cached
    p = safe_image_path(name)
    if p is None:
        return None, None
    try:
        from PIL import Image
        with Image.open(p) as im:
            size = im.size
    except Exception:
        return None, None
    _image_size_cache[name] = size
    return size


def get_boxes(name):
    """保存済み矩形と自動生成下書きを返す。座標は原画像正規化値。"""
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    saved = load_json_file(boxes_path(name))
    width, height = _image_size(name)
    draft = label_boxes.extract_draft(
        load_json_file(boxes_draft_path(name)), load_prediction(name),
        width, height)
    return jsonify({
        "coordinate_space": label_boxes.COORDINATE_SPACE,
        "saved": saved,
        "draft": draft,
        "version": boxes_version(name),
    })


def save_boxes(name):
    """矩形を保存する。下書きと完全一致なら auto-confirmed として記録。"""
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    body = request.get_json(force=True, silent=True) or {}
    if "base_version" in body and body.get("base_version") != boxes_version(name):
        return jsonify({
            "error": "他の人が先に保存しました。再読み込みしてください",
            "current_version": boxes_version(name),
        }), 409
    try:
        boxes = label_boxes.normalize_boxes(body.get("boxes"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    width, height = _image_size(name)
    draft = label_boxes.extract_draft(
        load_json_file(boxes_draft_path(name)), load_prediction(name),
        width, height)
    confirmed_draft = bool(draft) and label_boxes.boxes_equal(
        boxes, draft["boxes"])
    for b in boxes:
        # 下書きそのまま確定した分は auto、手で触った分は manual。
        # クライアントが付けた source は下書き一致の場合だけ尊重する
        b["source"] = "auto" if confirmed_draft else "manual"
    old = load_json_file(boxes_path(name))
    a = actor()
    record = {
        "image": name,
        "coordinate_space": label_boxes.COORDINATE_SPACE,
        "boxes": boxes,
        "source": "auto-confirmed" if confirmed_draft else "manual",
        "updated_at": datetime.now(JST).isoformat(timespec="seconds"),
    }
    if draft and draft.get("draft_origin"):
        record["draft_origin"] = draft["draft_origin"]
    if a.get("id"):
        record["updated_by"] = {
            "id": str(a["id"]), "username": a.get("username") or ""}
    path = boxes_path(name)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    tmp.rename(path)
    append_audit("boxes_save", name, old=old, new=record)
    return jsonify({"ok": True, "saved": record,
                    "version": boxes_version(name)})


def _boxes_queue_item(item):
    """座標キューの優先度判定（キャッシュ付き）。

    優先理由: 予測とラベルの不一致 / 例外レイアウト
    （portrait・multi・versus）。下書きがあるものは確認だけで済む。
    """
    name = item["name"]

    # 指紋は一覧走査で得た値から作る。項目ごとに4ファイルstatすると
    # 2000件で8000回のstatになり、キャッシュ命中でも重かった。
    key = (item.get("labeled"), item.get("label_mtime"),
           item.get("ocr_at"), item.get("has_draft"),
           item.get("draft_mtime"), item.get("has_prediction"))
    cached = _boxes_queue_cache.get(name)
    if cached and cached[0] == key:
        return cached[1]
    label = load_json_file(sidecar_path(name)) if item["labeled"] else None
    prediction = load_prediction(name)
    width, height = _image_size(name)
    draft = label_boxes.extract_draft(
        load_json_file(boxes_draft_path(name)), prediction, width, height)
    reasons = []
    mismatch = label_boxes.prediction_mismatch(label, prediction)
    if mismatch:
        reasons.append("不一致")
    results = (prediction or {}).get("results")
    rows = [r for r in results if isinstance(r, dict)] \
        if isinstance(results, list) else []
    players = label.get("players") if isinstance(label, dict) else None
    if len(rows) > 1 or (isinstance(players, list) and len(players) > 1):
        reasons.append("multi")
    if label_format.has_versus_signal(prediction or {}) or \
            label_format.has_versus_signal(label or {}):
        reasons.append("versus")
    if width and height and height > width:
        reasons.append("portrait")
    result = {
        "name": name,
        "labeled": item["labeled"],
        "has_prediction": item["has_prediction"],
        "cached": item.get("cached", False),
        "has_draft": bool(draft),
        "draft_origin": draft.get("draft_origin") if draft else None,
        "mismatch": bool(mismatch),
        "exception": any(r in reasons
                         for r in ("multi", "versus", "portrait")),
        "reasons": reasons,
        "ocr_at": item.get("ocr_at"),
    }
    _boxes_queue_cache[name] = (key, result)
    return result


def api_boxes_queue():
    """座標未入力の優先キュー。対象は通常入力済みの画像だけ。

    通常未入力の画像は下書きがあっても出さない（通常＋座標の両方が
    終わった画像をデータセットとして先に増やすため）。
    オーナー: 不一致・例外レイアウト（難しいもの）を先に。
    鯖民: 下書き確認だけで済むもの・整合性OK（特定しやすいもの）を先に。
    既存ラベリングキューの役割割り当てと同じ考え方。
    """
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    limit = max(1, min(limit, 500))
    a = actor()
    uid = str(a.get("id") or "")
    not_result = load_not_result()
    now = time.monotonic()
    with _state_lock:
        _purge_claims_locked(now)
        claims = dict(_claims)
        skipped = set(_skipped.get(uid, {}))
    items_all = _cached_list_images()
    total = len(items_all)
    labeled = sum(1 for i in items_all if i["labeled"])
    done, boxes_total = _boxes_progress(items_all)
    queue = []
    for item in items_all:
        name = item["name"]
        if not item["labeled"]:
            continue
        if item.get("has_boxes") or name in not_result:
            continue
        claim = claims.get(name)
        if claim and claim["user_id"] != uid:
            continue
        entry = dict(_boxes_queue_item(item))
        entry["claimed_by_me"] = bool(claim and claim["user_id"] == uid)
        entry["skipped"] = name in skipped
        queue.append(entry)

    def hard_rank(e):
        # 不一致・例外レイアウトが最優先
        return 0 if (e["mismatch"] or e["exception"]) else 1

    def easy_rank(e):
        # 完全一致・旧形式の下書きあり（確認だけ）→ 整合性OK → 不一致・例外
        if e["has_draft"] and e.get("draft_origin") != "mismatch":
            return 0
        return 2 if (e["mismatch"] or e["exception"]) else 1

    rank = hard_rank if a.get("role") == "owner" else easy_rank
    queue.sort(key=lambda e: (
        rank(e), e["skipped"],
        e["ocr_at"] if e["ocr_at"] is not None else float("inf"),
        e["name"]))
    boxes_draft = sum(1 for e in queue if e["has_draft"])
    boxes_draft_exact = sum(
        1 for e in queue
        if e["has_draft"] and e.get("draft_origin") == "exact")
    boxes_draft_mismatch = sum(
        1 for e in queue
        if e["has_draft"] and e.get("draft_origin") == "mismatch")
    boxes_draft_unknown = (
        boxes_draft - boxes_draft_exact - boxes_draft_mismatch)
    return jsonify({
        "total": total,
        "labeled": labeled,
        "boxes_done": done,
        "boxes_total": boxes_total,
        "boxes_draft": boxes_draft,
        "boxes_draft_by_origin": {
            "exact": boxes_draft_exact,
            "mismatch": boxes_draft_mismatch,
            "unknown": boxes_draft_unknown,
        },
        "queue": queue[:limit],
        "queue_total": len(queue),
    })


def get_label(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    sc = sidecar_path(name)
    not_result = load_not_result().get(name)
    if not sc.exists():
        return jsonify({
            "labeled": False, "version": None, "not_result": not_result})
    with open(sc, encoding="utf-8") as f:
        label = json.load(f)
    # 旧形式ラベルは正規化して返す（複数人は判定合計から逆引き、
    # できなければ difficulty=null。level は捨てる）
    label = label_format.normalize_label(label, total_notes_map())
    return jsonify({
        "labeled": True, "label": label,
        "version": label_version(name), "not_result": not_result})


def save_label(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    body = request.get_json(force=True)

    # 楽観的競合チェック（UI 経由のみ。dashboard 内部呼び出しは
    # base_version を送らないため従来通り上書きする）
    if "base_version" in body and body.get("base_version") != label_version(name):
        return jsonify({
            "error": "他の人が先に保存しました。再読み込みしてください",
            "current_version": label_version(name),
        }), 409
    old_label = None
    if sidecar_path(name).exists():
        try:
            old_label = json.loads(
                sidecar_path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old_label = None

    players_in = body.get("players")
    if not isinstance(players_in, list) or not (1 <= len(players_in) <= 5):
        return jsonify({"error": "players は1〜5件で指定してください"}), 400

    players = []
    for p in players_in:
        if not isinstance(p, dict):
            return jsonify({"error": "players の各行はオブジェクトで指定してください"}), 400
        # 難易度はプレイヤーごと。有効値か null/空（不明）のみ受け付ける
        raw_difficulty = p.get("difficulty")
        if raw_difficulty is None or str(raw_difficulty).strip() == "":
            difficulty = None
        else:
            difficulty = label_format.normalize_difficulty(raw_difficulty)
            if difficulty is None:
                return jsonify({"error": "difficulty が不正です"}), 400
        row = {"difficulty": difficulty}
        for key in ("perfect", "great", "good", "bad", "miss"):
            try:
                v = int(p.get(key))
            except (TypeError, ValueError):
                return jsonify({"error": f"{key} が数値ではありません"}), 400
            if v < 0:
                return jsonify({"error": f"{key} が負数です"}), 400
            row[key] = v
        players.append(row)

    # トップレベルの difficulty / level は受け取っても書かない
    # （難易度はプレイヤーごと、レベルは保存しない）
    chart_type = label_format.normalize_chart_type(body.get("chart_type"))
    if body.get("chart_type") not in (None, "") and \
            str(body.get("chart_type")).strip().lower() not in \
            label_format.CHART_TYPES:
        return jsonify({"error": "chart_type が不正です"}), 400
    label = {
        "image": name,
        "song_title": str(body.get("song_title", "")).strip(),
        "chart_type": chart_type,
        "players": players,
        "labeled_at": datetime.now(JST).isoformat(timespec="seconds"),
        # ocr-confirmed = OCR 予測をそのまま確定 / manual = 人間が入力・修正
        "source": body.get("source") if body.get("source") in ("ocr-confirmed", "manual") else "manual",
    }
    if chart_type != "unknown":
        label["chart_type_source"] = "manual"
    a = actor()
    if a.get("id"):
        label["labeled_by"] = {
            "id": str(a["id"]), "username": a.get("username") or ""}
    # 機械の予測をラベルと一緒に保存し、予測 vs 正解で精度を測れるようにする
    # （旧形式の予測は新形式に揃えて保存する）
    pred = load_prediction(name)
    if pred is not None:
        label["prediction"] = label_format.normalize_prediction(
            pred, total_notes_map())
    with open(sidecar_path(name), "w", encoding="utf-8") as f:
        json.dump(label, f, ensure_ascii=False, indent=2)
    # Discord 同期は既存メッセージの編集のみ。新規投稿はしない
    # （discord 情報が無いバックフィル分は sync_message が skipped を返す）
    discord_status = sync_message(pred, label, image_name=name)
    append_audit("label_save", name, old=old_label, new=label,
                 discord_edit=discord_status)
    release_claim(name, a.get("id"))
    return jsonify({
        "ok": True, "label": label, "discord_edit": discord_status,
        "version": label_version(name)})


def delete_label(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    sc = sidecar_path(name)
    old_label = None
    if sc.exists():
        try:
            old_label = json.loads(sc.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old_label = None
        sc.unlink()
    # ラベルが消えたら Discord のメッセージも元の予測表示に戻す
    # （既存メッセージの編集のみ。新規投稿はしない）
    discord_status = sync_message(load_prediction(name), None,
                                  image_name=name)
    append_audit("label_delete", name, old=old_label,
                 discord_edit=discord_status)
    return jsonify({"ok": True, "discord_edit": discord_status})


def sync_card_state(message_id):
    """card-state だけがあるエントリ（dashboard）の編集を Discord へ反映する。

    画像・予測が無いエントリでも、card-state の channel_id / players を
    使ってカードを再生成できる。LABELING_REQUIRE_AUTH=1 のときは
    dashboard からの internal / owner 署名が必須。
    body: {song_title, players: [{difficulty, 判定...}],
           image_name?, medley_index?}
    """
    if not message_id.isdigit():
        return jsonify({"ok": False,
                        "discord_edit": "failed: message_id が不正です"}), 400
    body = request.get_json(force=True, silent=True) or {}
    players_in = body.get("players")
    if not isinstance(players_in, list) or not (1 <= len(players_in) <= 5):
        return jsonify({"ok": False,
                        "discord_edit": "failed: players は1〜5件で"
                                        "指定してください"}), 400
    players = []
    for row in players_in:
        if not isinstance(row, dict):
            return jsonify({"ok": False,
                            "discord_edit": "failed: players の各行は"
                                            "オブジェクトで指定してください"}), 400
        raw_difficulty = row.get("difficulty")
        if raw_difficulty is None or str(raw_difficulty).strip() == "":
            difficulty = None
        else:
            difficulty = label_format.normalize_difficulty(raw_difficulty)
            if difficulty is None:
                return jsonify({"ok": False,
                                "discord_edit": "failed: difficulty が"
                                                "不正です"}), 400
        player = {"difficulty": difficulty}
        for key in ("perfect", "great", "good", "bad", "miss"):
            try:
                value = int(row.get(key))
            except (TypeError, ValueError):
                return jsonify({"ok": False,
                                "discord_edit": f"failed: {key} が数値では"
                                                "ありません"}), 400
            if value < 0:
                return jsonify({"ok": False,
                                "discord_edit": f"failed: {key} が負数です"}), 400
            player[key] = value
        players.append(player)
    medley_index = body.get("medley_index")
    if medley_index is not None and not isinstance(medley_index, int):
        return jsonify({"ok": False,
                        "discord_edit": "failed: medley_index が不正です"}), 400
    status = sync_card_state_edit(
        message_id,
        str(body.get("song_title", "")).strip(),
        players,
        image_name=body.get("image_name"),
        medley_index=medley_index,
        chart_type=body.get("chart_type"),
    )
    http_status = 404 if "card-state が見つかりません" in status else 200
    return jsonify({"ok": status == "ok", "discord_edit": status}), http_status


def api_export():
    out = []
    for item in list_images():
        if item["labeled"]:
            with open(sidecar_path(item["name"]), encoding="utf-8") as f:
                out.append(label_format.normalize_label(
                    json.load(f), total_notes_map()))
    return jsonify({"count": len(out), "labels": out})


def _safe_path_in(directory, name):
    if name != Path(name).name:
        return None
    p = directory / name
    if p.suffix.lower() not in IMAGE_EXTS or not p.is_file():
        return None
    return p


def _move_image_files(name, src, dst):
    # 画像本体とサイドカー（ラベル・予測）を一緒に移動する
    dst.mkdir(parents=True, exist_ok=True)
    for fname in (name, name + ".json", name + ".ocr.json",
                  name + ".boxes.json", name + ".boxes-draft.json"):
        s = src / fname
        if s.exists():
            s.rename(dst / fname)


def api_discarded():
    items = []
    if DISCARDED_DIR.exists():
        for p in sorted(DISCARDED_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                items.append({"name": p.name})
    return jsonify({"count": len(items), "images": items})


def serve_discarded_image(name):
    if _safe_path_in(DISCARDED_DIR, name) is None:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(DISCARDED_DIR, name)


def api_discard(name):
    # リザルト画面ではない画像を対象外へ（ファイルは discarded/ に残り、戻せる）
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    _move_image_files(name, IMAGES_DIR, DISCARDED_DIR)
    with _state_lock:
        data = load_not_result()
        if name in data:
            del data[name]
            save_not_result(data)
    release_claim(name)
    append_audit("discard", name)
    return jsonify({"ok": True})


def api_restore(name):
    if _safe_path_in(DISCARDED_DIR, name) is None:
        return jsonify({"error": "not found"}), 404
    if (IMAGES_DIR / name).exists():
        return jsonify({"error": "同名の画像が既にあります"}), 409
    _move_image_files(name, DISCARDED_DIR, IMAGES_DIR)
    append_audit("restore", name)
    return jsonify({"ok": True})




def api_evaluate():
    # 保存済みの予測（投稿時点の OCR 結果）とラベルの突き合わせ。
    # 初回表示のたびに全ラベル・予測を読み直さないよう、
    # ファイル数と最新更新時刻が変わらない間は結果を再利用する。
    # キー確認自体も走査になるため、確認は1時間に1回まで。
    # 精度表示は最大1時間古くなるが、初期表示を塞がない方を優先する。
    # 最新が要るときはリプレイ再計測ボタンを使う。
    now = time.monotonic()
    if _evaluate_cache["result"] is not None and \
            now - _evaluate_cache["checked_at"] < EVALUATE_CACHE_TTL:
        return jsonify(_evaluate_cache["result"])
    # キーは一覧キャッシュの指紋から作る（全JSONのstat走査をしない）
    items = _cached_list_images()
    key = (
        len(items),
        sum(1 for i in items if i["labeled"]),
        max((i.get("label_mtime") or 0 for i in items), default=0),
        max((i.get("ocr_at") or 0 for i in items), default=0),
    )
    if key is not None and _evaluate_cache["key"] == key:
        _evaluate_cache["checked_at"] = now
        return jsonify(_evaluate_cache["result"])
    result = evaluate_pairs(load_pairs(IMAGES_DIR, total_notes_map()))
    _evaluate_cache.update(key=key, result=result, checked_at=now)
    return jsonify(result)


def select_replay_pairs(pairs, limit):
    """リプレイ対象を選ぶ。手入力ラベル（人間の正解）を優先し、
    余った枠を「予測で確定」の新しい順で埋める。

    予測で確定したラベルは旧コードの予測そのものなので、回帰確認には
    なるが情報量は手入力より低い。ラベルが増えても上限で止まらないよう、
    エラーではなく選別で対応する。
    """
    def labeled_at(pair):
        return str(pair["label"].get("labeled_at") or pair["image"])

    manual = [p for p in pairs if p["label"].get("source") != "ocr-confirmed"]
    confirmed = [p for p in pairs if p["label"].get("source") == "ocr-confirmed"]
    manual.sort(key=labeled_at, reverse=True)
    confirmed.sort(key=labeled_at, reverse=True)
    selected = manual[:limit]
    if len(selected) < limit:
        selected += confirmed[: limit - len(selected)]
    return selected


def api_evaluate_replay():
    # ラベル画像を現在の result-calc に送り直して計測（改修の前後比較用）
    pairs = load_pairs(IMAGES_DIR, total_notes_map())
    if not pairs:
        return jsonify({"error": "ラベルがまだありません"}), 400
    body = request.get_json(silent=True) or {}
    try:
        limit = int(body.get("limit", REPLAY_MAX))
    except (TypeError, ValueError):
        limit = REPLAY_MAX
    limit = max(1, min(limit, 500))
    selected = select_replay_pairs(pairs, limit)
    try:
        replayed = replay_pairs(IMAGES_DIR, selected, RESULT_CALC_URL)
    except Exception as e:
        return jsonify({"error": f"result-calc への接続に失敗しました: {e}"}), 502
    result = evaluate_pairs(replayed)
    result["mode"] = "replay"
    result["replay"] = {
        "total_labels": len(pairs),
        "selected": len(selected),
        "manual_selected": sum(
            1 for p in selected if p["label"].get("source") != "ocr-confirmed"
        ),
        "confirmed_selected": sum(
            1 for p in selected if p["label"].get("source") == "ocr-confirmed"
        ),
        "skipped": len(pairs) - len(selected),
    }
    return jsonify(result)


# (パス, エンドポイント名, 関数, メソッド) 。登録は app.py 側
ROUTES = [
    ("/favicon.ico", 'favicon', favicon, None),
    ("/", 'index', index, None),
    ("/api/images", 'api_images', api_images, None),
    ("/api/labeled", 'api_labeled', api_labeled, ["GET"]),
    ("/api/history", 'api_history', api_history, ["GET"]),
    ("/api/me", 'api_me', api_me, None),
    ("/api/queue", 'api_queue', api_queue, None),
    ("/api/claims/<name>", 'api_claim', api_claim, ["POST"]),
    ("/api/claims/<name>", 'api_release_claim', api_release_claim, ["DELETE"]),
    ("/api/queue/skip", 'api_queue_skip', api_queue_skip, ["POST"]),
    ("/api/not-result", 'api_not_result_list', api_not_result_list, ["GET"]),
    ("/api/not-result/<name>", 'api_not_result_report', api_not_result_report, ["POST"]),
    ("/api/not-result/<name>", 'api_not_result_clear', api_not_result_clear, ["DELETE"]),
    ("/api/ranking", 'api_ranking', api_ranking, None),
    ("/images/<name>", 'serve_image', serve_image, None),
    ("/thumbs/<name>", 'serve_thumb', serve_thumb, None),
    ("/medium/<name>", 'serve_medium', serve_medium, None),
    ("/api/titles", 'api_titles', api_titles, None),
    ("/api/predictions/<name>", 'get_prediction', get_prediction, None),
    ("/api/boxes-queue", 'api_boxes_queue', api_boxes_queue, None),
    ("/api/boxes/<name>", 'get_boxes', get_boxes, ["GET"]),
    ("/api/boxes/<name>", 'save_boxes', save_boxes, ["POST"]),
    ("/api/labels/<name>", 'get_label', get_label, ["GET"]),
    ("/api/labels/<name>", 'save_label', save_label, ["POST"]),
    ("/api/labels/<name>", 'delete_label', delete_label, ["DELETE"]),
    ("/api/sync-card-state/<message_id>", 'sync_card_state', sync_card_state, ["POST"]),
    ("/api/export", 'api_export', api_export, None),
    ("/api/discarded", 'api_discarded', api_discarded, None),
    ("/discarded-images/<name>", 'serve_discarded_image', serve_discarded_image, None),
    ("/api/discard/<name>", 'api_discard', api_discard, ["POST"]),
    ("/api/restore/<name>", 'api_restore', api_restore, ["POST"]),
    ("/api/evaluate", 'api_evaluate', api_evaluate, None),
    ("/api/evaluate/replay", 'api_evaluate_replay', api_evaluate_replay, ["POST"]),
]
