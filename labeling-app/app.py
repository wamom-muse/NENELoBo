import hashlib
import hmac
import json
import os
import threading
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path

from flask import (
    Flask, g, jsonify, render_template_string, request, send_from_directory,
)

from evaluation import evaluate_pairs, load_pairs, replay_pairs
import promote_backfill
from discord_edit import sync_card_state_edit, sync_message
import label_format

app = Flask(__name__)

DATA_DIR = Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
IMAGES_DIR = DATA_DIR / "images"
DISCARDED_DIR = DATA_DIR / "discarded"
DIFFICULTIES_JSON = Path(
    os.environ.get("MUSIC_DIFFICULTIES_JSON", "/app/assets/musicDifficulties.json")
)
MUSICS_JSON = Path(os.environ.get("MUSICS_JSON", "/app/assets/musics.json"))
PORT = int(os.environ.get("LABELING_PORT", "53750"))
RESULT_CALC_URL = os.environ.get("RESULT_CALC_URL", "http://python-result-calc:53744/ocr")
REPLAY_MAX = 50

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
DIFFICULTIES = list(label_format.DIFFICULTIES)
JST = timezone(timedelta(hours=9))

IMAGES_DIR.mkdir(parents=True, exist_ok=True)
DISCARDED_DIR.mkdir(parents=True, exist_ok=True)
THUMBS_DIR = DATA_DIR / "thumbs"
MEDIUM_DIR = DATA_DIR / "medium"
THUMBS_DIR.mkdir(parents=True, exist_ok=True)
MEDIUM_DIR.mkdir(parents=True, exist_ok=True)

AUDIT_LOG_PATH = DATA_DIR / "audit.jsonl"
NOT_RESULT_PATH = DATA_DIR / "not-result.json"
CLAIM_TTL_SECONDS = 15 * 60
SKIP_TTL_SECONDS = 60 * 60
# dashboard/app.py の INTERNAL_SECRET_LABEL と共通
INTERNAL_SECRET_LABEL = b"nenelobo-dashboard-internal-v1"

_state_lock = threading.RLock()
_claims = {}   # image name -> {user_id, username, expires_at(monotonic)}
_skipped = {}  # user_id -> {image name: expires_at(monotonic)}


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def require_auth():
    """LABELING_REQUIRE_AUTH=1 のとき署名付きヘッダー必須にする。

    本番 compose では常に 1。ローカル開発・既存テストでは未設定で
    従来通り認証なし（オーナー扱い）になる。
    """
    return _env_bool("LABELING_REQUIRE_AUTH")


def internal_secret():
    """dashboard と共有する内部シークレット（dashboard 側と同導出）。"""
    explicit = (os.environ.get("DASHBOARD_INTERNAL_SECRET") or "").strip()
    if explicit:
        return explicit
    session_secret = (os.environ.get("DASHBOARD_SESSION_SECRET") or "").strip()
    if not session_secret:
        return None
    return hmac.new(
        session_secret.encode("utf-8"), INTERNAL_SECRET_LABEL,
        hashlib.sha256).hexdigest()


def signing_payload(method, path, timestamp, user_id, username, role):
    return "\n".join([
        str(timestamp), method.upper(), path,
        str(user_id or ""), urllib.parse.quote(username or "", safe=""),
        role or "",
    ])


def sign_headers(secret, method, path, user_id, username, role,
                 timestamp=None):
    """dashboard 側と共通の署名ヘッダーを作る（テストでも使う）。"""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_payload(method, path, ts, user_id, username, role)
        .encode("utf-8"),
        hashlib.sha256).hexdigest()
    return {
        "X-Labeling-User-Id": str(user_id or ""),
        "X-Labeling-Username": urllib.parse.quote(username or "", safe=""),
        "X-Labeling-Role": role or "",
        "X-Labeling-Timestamp": str(ts),
        "X-Labeling-Signature": signature,
    }


def _actor_from_request():
    """署名付きヘッダーを検証して actor を返す。不正なら None。"""
    secret = internal_secret()
    if not secret:
        return None
    user_id = request.headers.get("X-Labeling-User-Id", "")
    username_quoted = request.headers.get("X-Labeling-Username", "")
    role = request.headers.get("X-Labeling-Role", "")
    timestamp = request.headers.get("X-Labeling-Timestamp", "")
    signature = request.headers.get("X-Labeling-Signature", "")
    if role not in ("owner", "member", "internal") or not signature:
        return None
    try:
        ts = int(timestamp)
    except ValueError:
        return None
    if abs(time.time() - ts) > 300:
        return None
    path = request.path
    if request.query_string:
        path += "?" + request.query_string.decode("utf-8", "replace")
    expected = hmac.new(
        secret.encode("utf-8"),
        signing_payload(request.method, path, ts, user_id,
                        urllib.parse.unquote(username_quoted), role)
        .encode("utf-8"),
        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    return {
        "id": user_id or None,
        "username": urllib.parse.unquote(username_quoted),
        "role": role,
    }


# 権限マトリクス。member はキュー作業のみ、internal は dashboard の
# サーバー側呼び出し（ラベル保存・対象外移動・カード同期）だけ。
OWNER_ONLY_ENDPOINTS = {
    "api_images", "delete_label", "api_export", "api_discarded",
    "serve_discarded_image", "api_discard", "api_restore",
    "api_evaluate", "api_evaluate_replay",
}
INTERNAL_ENDPOINTS = {"save_label", "api_discard", "sync_card_state"}


@app.before_request
def _check_auth():
    if not require_auth():
        g.actor = {"id": None, "username": "", "role": "owner"}
        return None
    actor = _actor_from_request()
    if actor is None:
        return jsonify({"error": "認証が必要です"}), 401
    g.actor = actor
    endpoint = request.endpoint or ""
    if actor["role"] == "owner":
        return None
    if actor["role"] == "internal":
        if endpoint in INTERNAL_ENDPOINTS:
            return None
        return jsonify({"error": "権限がありません"}), 403
    # member
    if endpoint in OWNER_ONLY_ENDPOINTS or endpoint == "sync_card_state":
        return jsonify({"error": "権限がありません"}), 403
    return None


def actor():
    return getattr(g, "actor", {"id": None, "username": "", "role": "owner"})


def append_audit(action, image, old=None, new=None, discord_edit=None):
    _invalidate_list_cache()
    """監査ログへ追記のみで記録する（失敗しても本処理は止めない）。"""
    a = actor()
    record = {
        "at": datetime.now(JST).isoformat(timespec="seconds"),
        "user_id": a.get("id"),
        "username": a.get("username") or "",
        "role": a.get("role"),
        "action": action,
        "image": image,
        "old": old,
        "new": new,
        "discord_edit": discord_edit,
    }
    try:
        with _state_lock:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        app.logger.warning("監査ログの書き込みに失敗: %s", e)
    return record


def load_not_result():
    try:
        with open(NOT_RESULT_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_not_result(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = NOT_RESULT_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.rename(NOT_RESULT_PATH)


def label_version(name):
    """ラベルサイドカーの版（楽観的競合チェック用）。無ければ None。"""
    sc = sidecar_path(name)
    if not sc.exists():
        return None
    return hashlib.sha256(sc.read_bytes()).hexdigest()


def _purge_claims_locked(now):
    for name in [n for n, c in _claims.items() if c["expires_at"] <= now]:
        del _claims[name]
    for uid in list(_skipped):
        _skipped[uid] = {
            n: exp for n, exp in _skipped[uid].items() if exp > now}
        if not _skipped[uid]:
            del _skipped[uid]


def release_claim(name, user_id=None):
    with _state_lock:
        claim = _claims.get(name)
        if claim and (user_id is None
                      or claim["user_id"] == str(user_id or "")):
            del _claims[name]



_source_cache = {}  # name -> (mtime, source)
_tier_cache = {}    # name -> (mtime, size, tier, reason)


def list_images():
    items = []
    for p in sorted(IMAGES_DIR.iterdir()):
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            sidecar = p.with_suffix(p.suffix + ".json")
            item = {
                "name": p.name,
                "labeled": sidecar.exists(),
                "has_prediction": prediction_path(p.name).exists(),
                "size": p.stat().st_size,
                "cached": (MEDIUM_DIR / (p.name + ".jpg")).is_file(),
            }
            try:
                item["ocr_at"] = prediction_path(p.name).stat().st_mtime
            except OSError:
                item["ocr_at"] = None
            if item["labeled"]:
                # 保存のたびに全ラベル JSON を読み直さないよう mtime でキャッシュ
                try:
                    mtime = sidecar.stat().st_mtime
                except OSError:
                    mtime = None
                cached = _source_cache.get(p.name)
                if cached and cached[0] == mtime:
                    item["source"] = cached[1]
                else:
                    try:
                        with open(sidecar, encoding="utf-8") as f:
                            item["source"] = json.load(f).get(
                                "source", "manual")
                    except Exception:
                        item["source"] = "manual"
                    _source_cache[p.name] = (mtime, item["source"])
            items.append(item)
    return items


def sidecar_path(name: str) -> Path:
    return IMAGES_DIR / (name + ".json")


def prediction_path(name: str) -> Path:
    # bot が OCR 結果を保存するサイドカー（<画像名>.ocr.json）
    return IMAGES_DIR / (name + ".ocr.json")


def load_prediction(name: str):
    p = prediction_path(name)
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def total_notes_map():
    # 旧形式ラベル・旧予測の難易度逆引き用（曲名 -> {難易度: 総ノーツ数}）
    return label_format.load_total_notes_map_cached(
        MUSICS_JSON, DIFFICULTIES_JSON)


def safe_image_path(name: str) -> Path | None:
    # パストラバーサル防止: ファイル名のみ許可
    if name != Path(name).name:
        return None
    p = IMAGES_DIR / name
    if p.suffix.lower() not in IMAGE_EXTS or not p.is_file():
        return None
    return p


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


_list_cache = {"at": 0.0, "items": None}


def _cached_list_images():
    # データはHDD上にあり全件走査が重いため、短時間だけ結果を再利用する。
    # 書き込み系エンドポイントで無効化する。
    now = time.time()
    if _list_cache["items"] is not None and now - _list_cache["at"] < 30:
        return _list_cache["items"]
    items = list_images()
    _list_cache.update(at=now, items=items)
    return items


def _invalidate_list_cache():
    _list_cache.update(at=0.0, items=None)


@app.route("/api/images")
def api_images():
    items = _cached_list_images()
    labeled = sum(1 for i in items if i["labeled"])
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
    return jsonify({"total": len(items), "labeled": labeled, "images": out})


@app.route("/api/me")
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


def _queue_tier_cached(name):
    p = prediction_path(name)
    try:
        stat = p.stat()
        key = (stat.st_mtime, stat.st_size)
    except OSError:
        key = None
    cached = _tier_cache.get(name)
    if cached and cached[0] == key:
        return cached[1], cached[2], cached[3]
    tier, reason = _queue_tier(load_prediction(name))
    # 予測サイドカーの更新時刻 ≒ OCRした日時。キューの並びに使う
    ocr_at = key[0] if key else None
    _tier_cache[name] = (key, tier, reason, ocr_at)
    return tier, reason, ocr_at


@app.route("/api/queue")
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
    hash_cache = {}
    try:
        with open(IMAGES_DIR / ".hash-cache.json", encoding="utf-8") as f:
            hash_cache = json.load(f)
    except Exception:
        hash_cache = {}
    name_hash = {n: e.get("hash") for n, e in hash_cache.items()
                 if isinstance(e, dict)}
    tiers = {0: [], 1: [], 2: []}
    total_unlabeled = 0
    total_images = 0
    total_labeled = 0
    labeled_hashes = set()
    items_all = _cached_list_images()
    for item in items_all:
        if item["labeled"] and name_hash.get(item["name"]):
            labeled_hashes.add(name_hash[item["name"]])
    for item in items_all:
        total_images += 1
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
        tier, reason, ocr_at = _queue_tier_cached(name)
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
        "total_unlabeled": total_unlabeled,
        "not_result_count": len(not_result),
        "tier_counts": {str(k): len(v) for k, v in tiers.items()},
        "queue": queue[:limit],
        "queue_total": len(queue),
    })


@app.route("/api/claims/<name>", methods=["POST"])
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


@app.route("/api/claims/<name>", methods=["DELETE"])
def api_release_claim(name):
    a = actor()
    release_claim(name, None if a.get("role") == "owner" else a.get("id"))
    return jsonify({"ok": True})


@app.route("/api/queue/skip", methods=["POST"])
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


@app.route("/api/not-result", methods=["GET"])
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


@app.route("/api/not-result/<name>", methods=["POST"])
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


@app.route("/api/not-result/<name>", methods=["DELETE"])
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


@app.route("/api/ranking")
def api_ranking():
    """貢献ランキング（監査ログのラベル保存件数から集計）。"""
    per_user = {}
    try:
        lines = AUDIT_LOG_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("action") != "label_save" or not record.get("user_id"):
            continue
        uid = str(record["user_id"])
        entry = per_user.setdefault(uid, {
            "user_id": uid, "username": record.get("username") or "",
            "saves": 0, "images": set(),
        })
        entry["saves"] += 1
        if record.get("image"):
            entry["images"].add(record["image"])
        if record.get("username"):
            entry["username"] = record["username"]
    ranking = sorted(
        ({**e, "images": len(e["images"])} for e in per_user.values()),
        key=lambda e: (-e["images"], -e["saves"], e["username"]))
    return jsonify({"ranking": ranking})


@app.route("/images/<name>")
def serve_image(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    resp = send_from_directory(IMAGES_DIR, name)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


_thumb_lock = threading.Lock()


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
    with _thumb_lock:
        try:
            if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
                return out
            from PIL import Image
            with Image.open(src) as im:
                im = im.convert("RGB")
                im.thumbnail((max_dim, max_dim))
                tmp = out.with_name(out.name + f".tmp-{os.getpid()}")
                im.save(tmp, "JPEG", quality=quality)
                os.replace(tmp, out)
            return out
        except Exception:
            return src


@app.route("/thumbs/<name>")
def serve_thumb(name):
    thumb = _resized_path(name, THUMBS_DIR, 320, 70)
    if thumb is None:
        return jsonify({"error": "not found"}), 404
    resp = send_from_directory(thumb.parent, thumb.name)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.route("/medium/<name>")
def serve_medium(name):
    # 編集画面用の中サイズ。フルサイズ（ロスレスWebP等）は
    # クリック拡大時だけ読み込む。
    medium = _resized_path(name, MEDIUM_DIR, 1440, 82)
    if medium is None:
        return jsonify({"error": "not found"}), 404
    resp = send_from_directory(medium.parent, medium.name)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.route("/api/titles")
def api_titles():
    # 曲名と読み（ひらがな）を返す。読みは song-pronu 生成データから。
    titles = []
    try:
        with open(MUSICS_JSON, encoding="utf-8") as f:
            musics = json.load(f)
        titles = [s["title"] for s in musics if s.get("title")]
    except Exception:
        titles = []
    readings = {}
    try:
        pron_path = MUSICS_JSON.parent / "song_pronunciation.json"
        with open(pron_path, encoding="utf-8") as f:
            for song in json.load(f):
                if song.get("title") and song.get("songPronunciation"):
                    readings[song["title"]] = song["songPronunciation"]
    except Exception:
        readings = {}
    notes = total_notes_map()
    resp = jsonify({"titles": [
        {"title": title, "reading": readings.get(title, ""),
         "notes": notes.get(title, {})}
        for title in titles
    ]})
    # 曲マスターは日単位でしか変わらない。初回読み込みを軽くするため
    # ブラウザに1時間キャッシュさせる（新曲は最大1時間遅れて候補に出る）
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.route("/api/predictions/<name>")
def get_prediction(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    pred = load_prediction(name)
    if pred is None:
        return jsonify({"has_prediction": False})
    # 旧予測（song_level 入り・難易度コピー）も新形式で返す
    pred = label_format.normalize_prediction(pred, total_notes_map())
    return jsonify({"has_prediction": True, "prediction": pred})


@app.route("/api/labels/<name>", methods=["GET"])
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


@app.route("/api/labels/<name>", methods=["POST"])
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


@app.route("/api/labels/<name>", methods=["DELETE"])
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


@app.route("/api/sync-card-state/<message_id>", methods=["POST"])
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


@app.route("/api/export")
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
    for fname in (name, name + ".json", name + ".ocr.json"):
        s = src / fname
        if s.exists():
            s.rename(dst / fname)


@app.route("/api/discarded")
def api_discarded():
    items = []
    if DISCARDED_DIR.exists():
        for p in sorted(DISCARDED_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                items.append({"name": p.name})
    return jsonify({"count": len(items), "images": items})


@app.route("/discarded-images/<name>")
def serve_discarded_image(name):
    if _safe_path_in(DISCARDED_DIR, name) is None:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(DISCARDED_DIR, name)


@app.route("/api/discard/<name>", methods=["POST"])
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


@app.route("/api/restore/<name>", methods=["POST"])
def api_restore(name):
    if _safe_path_in(DISCARDED_DIR, name) is None:
        return jsonify({"error": "not found"}), 404
    if (IMAGES_DIR / name).exists():
        return jsonify({"error": "同名の画像が既にあります"}), 409
    _move_image_files(name, DISCARDED_DIR, IMAGES_DIR)
    append_audit("restore", name)
    return jsonify({"ok": True})


_evaluate_cache = {"key": None, "result": None}


@app.route("/api/evaluate")
def api_evaluate():
    # 保存済みの予測（投稿時点の OCR 結果）とラベルの突き合わせ。
    # 初回表示のたびに全ラベル・予測を読み直さないよう、
    # ファイル数と最新更新時刻が変わらない間は結果を再利用する。
    try:
        stats = [
            (p.name, p.stat().st_mtime)
            for p in IMAGES_DIR.iterdir()
            if p.name.endswith((".json",))
        ]
        key = (len(stats), max((m for _, m in stats), default=0))
    except OSError:
        key = None
    if key is not None and _evaluate_cache["key"] == key:
        return jsonify(_evaluate_cache["result"])
    result = evaluate_pairs(load_pairs(IMAGES_DIR, total_notes_map()))
    _evaluate_cache.update(key=key, result=result)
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


@app.route("/api/evaluate/replay", methods=["POST"])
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


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>教師データ入力 - NENELoBo</title>
<style>
  /* 色味はダッシュボード（nenelobo.wamom.f5.si）と共通 */
  :root {
    --bg: #f2f3f7; --surface: #ffffff; --surface-2: #eef0f5;
    --text: #1c1e26; --muted: #5b6070; --border: #d8dbe4;
    --accent: #5865f2; --accent-hover: #4752c4;
    --ok-bg: #e6f4ea; --ok-text: #1e6b34;
    --warn-bg: #fff4e0; --warn-text: #8a5a00;
    color-scheme: light;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --bg: #16171d; --surface: #21232d; --surface-2: #2a2d3a;
      --text: #eceef4; --muted: #a6abbd; --border: #383c4d;
      --accent: #6b78ff; --accent-hover: #7d89ff;
      --ok-bg: #1d3325; --ok-text: #8fd6a4;
      --warn-bg: #3a2f1a; --warn-text: #f2c979;
      color-scheme: dark;
    }
  }
  :root[data-theme="dark"] {
    --bg: #16171d; --surface: #21232d; --surface-2: #2a2d3a;
    --text: #eceef4; --muted: #a6abbd; --border: #383c4d;
    --accent: #6b78ff; --accent-hover: #7d89ff;
    --ok-bg: #1d3325; --ok-text: #8fd6a4;
    --warn-bg: #3a2f1a; --warn-text: #f2c979;
    color-scheme: dark;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    font-family: sans-serif; margin: 0; background: var(--bg); color: var(--text);
    display: flex; flex-direction: column; height: 100dvh; overflow: hidden;
  }
  header {
    display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
    padding: 8px 14px; background: var(--surface); border-bottom: 1px solid var(--border);
  }
  header h1 { font-size: 16px; margin: 0; white-space: nowrap; }
  #progress { font-weight: bold; font-size: 13px; white-space: nowrap; }
  #stats {
    display: none; flex-basis: 100%; font-size: 12px; color: var(--muted);
    background: var(--surface-2); border-radius: 6px; padding: 6px 10px;
  }
  #stats.open { display: block; }
  .replay-controls { display: flex; gap: 6px; align-items: center; }
  .replay-controls select { padding: 5px; font-size: 13px; }
  .layout { flex: 1; min-height: 0; display: flex; gap: 10px; padding: 10px; }
  #list {
    width: 252px; flex-shrink: 0; background: var(--surface);
    border-radius: 8px; padding: 6px 8px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  /* 画像一覧は上に寄せて高さを抑え、余った下をランキング枠にする */
  #listScroll { flex: 0 1 auto; max-height: 58%; overflow-y: auto; }
  #rankingBox {
    flex: 1 1 auto; min-height: 96px; overflow-y: auto;
    border-top: 1px solid var(--border); margin-top: 6px;
  }
  #list h2 { font-size: 13px; margin: 8px 4px 4px; color: var(--muted); }
  .thumb { display: flex; gap: 8px; align-items: center; padding: 4px; border-radius: 6px; cursor: pointer; }
  .thumb:hover { background: var(--surface-2); }
  .thumb.selected { background: color-mix(in srgb, var(--accent) 22%, var(--surface)); }
  .thumb img { width: 56px; height: 34px; object-fit: cover; border-radius: 4px; flex-shrink: 0; }
  .thumb .nm {
    font-size: 11px; color: var(--muted); white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; max-width: 168px;
  }
  .thumb .meta { min-width: 0; }
  #main {
    flex: 1; min-width: 0; background: var(--surface); border-radius: 8px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  #empty { padding: 24px; color: var(--muted); }
  #editor { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  #imageWrap {
    flex: 1; min-height: 0; background: #23232e; display: flex;
    align-items: center; justify-content: center; position: relative;
  }
  #view { max-width: 100%; max-height: 100%; object-fit: contain; cursor: zoom-in; }
  #fname {
    position: absolute; left: 8px; bottom: 6px; font-size: 11px; color: #fff;
    background: rgba(0,0,0,.55); padding: 2px 8px; border-radius: 4px;
  }
  #zoomHint {
    position: absolute; right: 8px; bottom: 6px; font-size: 11px; color: #ddd;
    background: rgba(0,0,0,.45); padding: 2px 8px; border-radius: 4px;
  }
  #rotateBtn {
    position: absolute; right: 8px; top: 6px; font-size: 12px;
    background: rgba(0,0,0,.55); color: #fff; padding: 6px 10px;
    border-radius: 6px; z-index: 2;
  }
  #view { transition: transform .2s; }
  #overlayImg { transition: transform .2s; max-width: 96vw; max-height: 96dvh; }
  #form { padding: 10px 14px 12px; border-top: 1px solid var(--border); }
  .row { display: flex; gap: 10px; align-items: flex-end; flex-wrap: wrap; }
  .field { display: flex; flex-direction: column; gap: 3px; }
  .field.grow { flex: 2; min-width: 180px; }
  .field label { font-size: 12px; font-weight: bold; color: var(--muted); }
  input[type=text], select {
    padding: 7px 8px; font-size: 15px; border: 1px solid var(--border); border-radius: 5px;
    background: var(--surface); color: var(--text);
  }
  .field input, .field select { width: 100%; }
  .field { position: relative; }
  #titleSuggest {
    position: absolute; bottom: 100%; left: 0; right: 0; z-index: 30;
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 6px; max-height: 220px; overflow-y: auto; display: none;
    box-shadow: 0 8px 24px rgba(0,0,0,.3);
  }
  #titleSuggest.open { display: block; }
  #titleSuggest div {
    padding: 8px 10px; cursor: pointer; font-size: 14px;
    display: flex; justify-content: space-between; gap: 10px;
  }
  #titleSuggest div:hover, #titleSuggest div.active { background: var(--surface-2); }
  #titleSuggest .reading { color: var(--muted); font-size: 12px; }
  .tableWrap { overflow-x: auto; max-width: 100%; }
  table { border-collapse: collapse; }
  th, td { border: 1px solid var(--border); padding: 2px 3px; font-size: 12px; text-align: center; }
  th { background: var(--surface-2); font-weight: bold; white-space: nowrap; }
  td select { min-width: 98px; padding: 5px 2px; font-size: 13px; border: none; background: transparent; color: var(--text); }
  td input { width: 62px; padding: 5px 4px; font-size: 15px; text-align: right; border: none; background: transparent; color: var(--text); }
  button { padding: 9px 16px; font-size: 14px; border: none; border-radius: 6px; cursor: pointer; }
  #save { background: var(--accent); color: #fff; }
  #confirm { background: #0a7d2c; color: #fff; }
  #confirm:disabled { background: #9db8a4; cursor: default; }
  .badge { display: inline-block; font-size: 10px; font-weight: bold; padding: 1px 6px; border-radius: 8px; margin-top: 2px; }
  .badge.pred { background: var(--warn-bg); color: var(--warn-text); }
  .badge.conf { background: var(--ok-bg); color: var(--ok-text); }
  #hint { font-size: 12px; color: var(--warn-text); }
  #progressBarWrap {
    flex: 1 1 220px; min-width: 160px; height: 14px; border-radius: 7px;
    background: var(--surface-2); overflow: hidden;
  }
  #progressBar {
    height: 100%; width: 0%; border-radius: 7px;
    background: linear-gradient(90deg, var(--accent), #0a7d2c);
    transition: width .4s ease;
  }
  .sub { background: var(--surface-2); color: var(--text); font-size: 12px; padding: 6px 10px; }
  #msg { font-size: 13px; color: var(--ok-text); font-weight: bold; }
  #overlay {
    position: fixed; inset: 0; background: rgba(10,10,16,.94); z-index: 50;
    display: none; align-items: center; justify-content: center; cursor: zoom-out;
  }
  #busy {
    position: fixed; inset: 0; background: rgba(10,10,16,.45); z-index: 60;
    display: none; align-items: center; justify-content: center;
  }
  #busy.open { display: flex; }
  #busyBox {
    background: var(--surface); color: var(--text); border-radius: 10px;
    padding: 18px 28px; font-size: 15px; font-weight: bold;
    display: flex; align-items: center; gap: 12px;
    box-shadow: 0 8px 30px rgba(0,0,0,.35);
  }
  .spinner {
    width: 20px; height: 20px; border-radius: 50%;
    border: 3px solid var(--surface-2); border-top-color: var(--accent);
    animation: spin .8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  #bulkPanel {
    position: fixed; inset: 0; z-index: 55; background: var(--bg);
    display: none; flex-direction: column; padding: 12px;
  }
  #bulkPanel.open { display: flex; }
  #bulkHead {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    padding-bottom: 10px;
  }
  #bulkSubmit { background: var(--accent); color: #fff; }
  #bulkGrid {
    flex: 1; overflow-y: auto; display: grid; gap: 8px;
    grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
    align-content: start;
  }
  .bulkItem {
    border: 3px solid transparent; border-radius: 8px; cursor: pointer;
    background: var(--surface); padding: 4px; position: relative;
  }
  .bulkItem img { width: 100%; height: 84px; object-fit: cover; border-radius: 4px; }
  .bulkItem .nm { font-size: 11px; color: var(--muted); }
  .bulkItem.selected { border-color: var(--accent); }
  .bulkItem.selected::after {
    content: "✓"; position: absolute; top: 6px; right: 8px;
    background: var(--accent); color: #fff; border-radius: 50%;
    width: 22px; height: 22px; text-align: center; line-height: 22px;
    font-weight: bold;
  }
  #overlay img { max-width: 100%; max-height: 100%; object-fit: contain; }
  @media (max-width: 760px) {
    .layout { flex-direction: column; padding: 6px; gap: 6px; }
    /* 作業画面を先に出し、キュー・ランキングは下へ回す */
    #main { order: -1; }
    #list { width: auto; flex-shrink: 0; }
    #listScroll { max-height: 176px; }
    #rankingBox { max-height: 168px; min-height: 0; }
    #pending { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 4px; }
    #pending .thumb {
      flex-direction: column; align-items: stretch; width: 112px;
      flex-shrink: 0; padding: 4px;
    }
    #pending .thumb img { width: 100%; height: 56px; }
    #pending .thumb .nm { max-width: 104px; }
    #imageWrap { min-height: 26dvh; }
    #form { padding: 8px 10px 10px; }
    .field.grow { min-width: 0; flex-basis: 100%; }
    /* 判定数テーブルを画面幅に収める（列幅を割合で固定） */
    #players { width: 100%; table-layout: fixed; }
    #players th {
      font-size: 10px; padding: 2px 0; overflow: hidden;
      text-overflow: ellipsis;
    }
    #players th:nth-child(1) { width: 8%; font-size: 9px; }
    #players th:nth-child(2) { width: 20%; }
    #players th:nth-child(3) { width: 16%; }
    #players th:nth-child(n+4):nth-child(-n+7) { width: 12.5%; }
    #players th:nth-child(8) { width: 6%; }
    #players td { padding: 1px; overflow: hidden; }
    #players td button { padding: 4px 2px; width: 100%; font-size: 12px; }
    #fname {
      max-width: 64%; white-space: nowrap; overflow: hidden;
      text-overflow: ellipsis;
    }
    #zoomHint { font-size: 10px; padding: 2px 6px; }
    #progress { white-space: normal; font-size: 13px; }
    #players td select { min-width: 0; width: 100%; font-size: 12px; padding: 5px 0; }
    #players td input {
      width: 100%; min-width: 0; padding: 5px 1px; font-size: 13px;
      box-sizing: border-box;
    }
    /* 数値スピナーが4桁表示を圧迫するためスマホでは消す */
    #players td input::-webkit-outer-spin-button,
    #players td input::-webkit-inner-spin-button {
      -webkit-appearance: none; margin: 0;
    }
    #players td input[type=number] { -moz-appearance: textfield; }
    button { padding: 10px 14px; }
  }
  /* スマホ横画面: 高さが足りず画像が潰れるため、全体をスクロール可能に */
  @media (orientation: landscape) and (max-height: 560px) {
    body { height: auto; min-height: 100dvh; overflow: auto; }
    .layout { flex: none; }
    #main { overflow: visible; }
    #imageWrap { min-height: 52dvh; flex: none; }
    #list { max-height: 92dvh; }
    header { padding: 4px 10px; }
    #form { padding: 6px 10px 8px; }
  }
</style>
</head>
<body>
<header>
  <h1>教師データ入力</h1>
  <div id="headerRanking" style="display:none;font-size:12px;color:var(--muted)"></div>
  <div id="progress">読み込み中…</div>
  <div id="progressBarWrap"><div id="progressBar"></div></div>
  <div id="whoami" style="font-size:12px;color:var(--muted)"></div>
  <button class="sub" id="themeToggle" type="button">テーマ</button>
  <button class="sub" id="bulkReportBtn" type="button">一括申告</button>
  <button class="sub" id="orderToggle" type="button">新しい順で進める</button>
  <button class="sub" id="statsToggle" type="button">精度</button>
  <button class="sub" id="statsCopy" type="button">精度をコピー</button>
  <div id="stats"></div>
  <div class="replay-controls" id="replayControls">
    <select id="replayLimit" title="リプレイ件数（手入力ラベル優先）">
      <option value="50" selected>50件・手入力優先</option>
      <option value="100">100件・手入力優先</option>
      <option value="500">全件</option>
    </select>
    <button class="sub" id="replay" type="button">現在のコードで再計測（リプレイ）</button>
  </div>
</header>
<div class="layout">
  <div id="list">
    <div id="listScroll">
      <h2 id="pendingTitle">未入力</h2>
      <div id="pending"></div>
      <h2 id="doneTitle">入力済み</h2>
      <div id="done"></div>
      <h2>リザルトでない申告</h2>
      <div id="notResult"></div>
      <h2 id="discardedTitle" style="cursor:pointer">対象外（クリックで表示）</h2>
      <div id="discarded" style="display:none"></div>
    </div>
    <div id="rankingBox">
      <h2>貢献ランキング</h2>
      <div id="ranking" style="font-size:12px;color:var(--muted);padding:0 4px"></div>
    </div>
  </div>
  <div id="main">
    <div id="empty">左のリストから画像を選んでね</div>
    <div id="editor" style="display:none">
      <div id="imageWrap">
        <img id="view" alt="">
        <div id="fname"></div>
        <div id="zoomHint">クリックで拡大</div>
        <button id="rotateBtn" type="button" title="画像を90度回転">⟳ 回転</button>
      </div>
      <div id="form">
        <div class="row">
          <div class="field grow">
            <label>曲名</label>
            <input type="text" id="song_title" placeholder="曲名（ひらがな読みでも検索可）" autocomplete="off">
            <div id="titleSuggest"></div>
            <div id="comboRef" style="font-size:12px;color:var(--muted);min-height:16px"></div>
            <label>譜面種別</label>
            <select id="chart_type">
              <option value="unknown">不明</option>
              <option value="official">公式譜面</option>
              <option value="custom">創作譜面</option>
            </select>
            <div id="chartTypeHint" style="font-size:12px;color:var(--muted)"></div>
          </div>
          <div class="field">
            <label>判定数（難易度はプレイヤーごと）</label>
            <div class="tableWrap">
            <table id="players">
              <thead><tr><th>Player</th><th>難易度</th><th>PERFECT</th><th>GREAT</th><th>GOOD</th><th>BAD</th><th>MISS</th><th></th></tr></thead>
              <tbody></tbody>
            </table>
            </div>
          </div>
          <button class="sub" id="addPlayer" type="button">＋ プレイヤー追加</button>
        </div>
        <div class="row" style="margin-top:10px; align-items:center;">
          <button id="confirm" type="button" style="display:none">✓ 予測のまま確定</button>
          <button id="save" type="button">保存して次へ</button>
          <button class="sub" id="skip" type="button">スキップ</button>
          <button class="sub" id="notResultBtn" type="button">リザルトでないと申告</button>
          <button class="sub" id="unlabel" type="button">ラベルを消す</button>
          <button class="sub" id="discard" type="button">リザルトじゃない（対象外）</button>
          <span id="hint" style="display:none"></span>
          <span id="msg"></span>
        </div>
      </div>
    </div>
  </div>
</div>
<div id="overlay"><img id="overlayImg" alt=""></div>
<div id="busy"><div id="busyBox"><div class="spinner"></div>通信中…</div></div>
<div id="bulkPanel">
  <div id="bulkHead">
    <b id="bulkTitle">リザルトでないものを一括選択</b>
    <span id="bulkCount"></span>
    <button class="sub" id="bulkClose" type="button">閉じる</button>
    <button id="bulkSubmit" type="button">選択したものを申告</button>
  </div>
  <div id="bulkGrid"></div>
</div>
<script>
// テーマ: 既定はOS設定、ボタンで切替えて保存する
try {
  const savedTheme = localStorage.getItem('labeling-theme');
  if (savedTheme) document.documentElement.dataset.theme = savedTheme;
} catch (e) {}
document.getElementById('themeToggle').onclick = () => {
  const root = document.documentElement;
  const dark = root.dataset.theme === 'dark'
    || (!root.dataset.theme
        && matchMedia('(prefers-color-scheme: dark)').matches);
  root.dataset.theme = dark ? 'light' : 'dark';
  try { localStorage.setItem('labeling-theme', root.dataset.theme); } catch (e) {}
};
let rotation = 0;
function applyRotation() {
  const view = document.getElementById('view');
  const wrap = document.getElementById('imageWrap');
  let scale = 1;
  if (rotation % 180 !== 0 && view.naturalWidth && view.naturalHeight) {
    const ratio = view.naturalWidth / view.naturalHeight;
    const wrapRatio = wrap.clientWidth / Math.max(1, wrap.clientHeight);
    scale = Math.min(1, wrapRatio / ratio, ratio / wrapRatio) ** 0.5;
    scale = Math.min(1, scale * 1.4);
  }
  view.style.transform = `rotate(${rotation}deg) scale(${scale})`;
  document.getElementById('overlayImg').style.transform =
    `rotate(${rotation}deg)`;
}
document.getElementById('rotateBtn').onclick = (ev) => {
  ev.stopPropagation();
  rotation = (rotation + 90) % 360;
  applyRotation();
};
let current = null;
let baseVersion = null;
let myRole = 'owner';
let queueItems = [];
let queueOrder = localStorage.getItem('labelingQueueOrder') || 'default';
function queueUrl() {
  return '/api/queue?limit=100' +
    (queueOrder === 'newest' ? '&order=newest' : '');
}
function syncOrderToggle() {
  document.getElementById('orderToggle').textContent =
    queueOrder === 'newest' ? '現行の順番に戻す' : '新しい順で進める';
}
// dashboard 配下（/labeling/）でも直接アクセスでも動くよう相対化する
const BASE = location.pathname.startsWith('/labeling/') ? '/labeling/' : '/';
let csrfToken = '';
async function loadCsrf() {
  if (BASE === '/') return;
  try {
    const r = await fetch(BASE + 'csrf-token');
    if (r.ok) csrfToken = (await r.json()).csrf_token || '';
  } catch (e) { /* CSRF 取得失敗時は書き込みでエラーになる */ }
}
async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (opts.method && opts.method !== 'GET' && csrfToken) {
    headers['X-CSRF-Token'] = csrfToken;
  }
  return fetch(BASE + path.replace(/^\//, ''), Object.assign({}, opts, { headers }));
}
const KEYS = ['perfect','great','good','bad','miss'];
const DIFFS = ['EASY','NORMAL','HARD','EXPERT','MASTER','APPEND'];
let prefilled = false;

// ファイル名先頭の投稿日時（YYYY-MM-DDTHH-MM-...）を短く表示する
function displayDate(name) {
  const m = String(name).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2})-(\d{2})/);
  return m ? `${m[1]}/${m[2]}/${m[3]} ${m[4]}:${m[5]}` : name;
}
function badge(i) {
  if (i.labeled && i.source === 'ocr-confirmed') return '<span class="badge conf">予測で確定</span>';
  if (!i.labeled && i.has_prediction) return '<span class="badge pred">予測あり</span>';
  return '';
}

let titleList = [];
function normalizeSearch(s) {
  return (s || '').toLowerCase()
    .replace(/[ァ-ヶ]/g, c => String.fromCharCode(c.charCodeAt(0) - 0x60))
    .replace(/[\s・!！?？.,、。'’"“”\-ー〜~]/g, '');
}
async function loadTitles() {
  const data = await (await api('/api/titles')).json();
  const titles = Array.isArray(data) ? data : (data.titles || []);
  titleList = titles.map(t => typeof t === 'string'
    ? { title: t, reading: '' } : t);
}
function setupTitleSuggest() {
  const input = document.getElementById('song_title');
  const box = document.getElementById('titleSuggest');
  let active = -1;
  function render() {
    const q = normalizeSearch(input.value);
    if (!q) { box.classList.remove('open'); return; }
    const hits = titleList.filter(t =>
      normalizeSearch(t.title).includes(q)
      || normalizeSearch(t.reading).includes(q)).slice(0, 30);
    if (!hits.length) { box.classList.remove('open'); return; }
    box.innerHTML = hits.map((t, i) =>
      `<div data-i="${i}" class="${i === active ? 'active' : ''}">`
      + `<span>${t.title}</span>`
      + (t.reading ? `<span class="reading">${t.reading}</span>` : '')
      + `</div>`).join('');
    box.classList.add('open');
    box.querySelectorAll('div[data-i]').forEach(el => {
      el.onmousedown = (ev) => {
        ev.preventDefault();
        input.value = hits[Number(el.dataset.i)].title;
        box.classList.remove('open');
        input.dispatchEvent(new Event('input'));
      };
    });
    box._hits = hits;
  }
  input.addEventListener('input', () => { active = -1; render(); });
  input.addEventListener('focus', render);
  input.addEventListener('blur', () => setTimeout(
    () => box.classList.remove('open'), 150));
  input.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') { box.classList.remove('open'); return; }
    const hits = box._hits || [];
    if (!box.classList.contains('open') || !hits.length) return;
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      active = (active + (ev.key === 'ArrowDown' ? 1 : -1) + hits.length)
        % hits.length;
      render();
    } else if (ev.key === 'Enter' && active >= 0) {
      ev.preventDefault();
      input.value = hits[active].title;
      box.classList.remove('open');
    }
  });
}
setupTitleSuggest();
function updateComboRef() {
  const el = document.getElementById('comboRef');
  const title = document.getElementById('song_title').value.trim();
  const song = titleList.find(t => t.title === title);
  if (!song || !song.notes || !Object.keys(song.notes).length) {
    el.textContent = '';
    return;
  }
  const parts = [];
  document.querySelectorAll('#players tbody tr').forEach((tr, i) => {
    const diff = tr.querySelector('[data-k="difficulty"]').value;
    if (!diff || !(diff in song.notes)) return;
    const official = song.notes[diff];
    let sum = 0, filled = false;
    KEYS.forEach(k => {
      const v = tr.querySelector(`[data-k="${k}"]`).value;
      if (v !== '') { filled = true; sum += Number(v) || 0; }
    });
    let s = `P${i + 1} ${diff} 公式コンボ数 ${official}`;
    if (filled) s += sum === official ? '（合計一致）' : `（合計 ${sum}・差 ${sum - official}）`;
    parts.push(s);
  });
  el.textContent = parts.join('　');
}
document.getElementById('song_title').addEventListener('input', updateComboRef);
document.querySelector('#players tbody').addEventListener('input', updateComboRef);
document.querySelector('#players tbody').addEventListener('change', updateComboRef);
async function loadRanking() {
  try {
    const data = await (await api('/api/ranking')).json();
    const rows = (data.ranking || []).slice(0, 20).map((r, i) =>
      `<div>${i + 1}. ${r.username || r.user_id} — ${r.images}件</div>`).join('');
    document.getElementById('ranking').innerHTML = rows || '（まだなし）';
    const top = (data.ranking || []).slice(0, 3)
      .map((r, i) => `${i + 1}. ${r.username || r.user_id} ${r.images}件`)
      .join(' / ');
    document.getElementById('headerRanking').textContent =
      top ? '🏆 ' + top : '';
  } catch (e) { /* ランキングは補助表示 */ }
}
async function loadNotResult() {
  try {
    const data = await (await api('/api/not-result')).json();
    document.getElementById('notResult').innerHTML = (data.items || []).slice(0, 20).map(i => `
      <div class="thumb">
        <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy">
        <div class="meta"><div class="nm" title="${i.name}">${displayDate(i.name)}</div>
        <div class="nm">申告: ${(i.reported_by || {}).username || ''}</div>
        <button class="sub" data-unreport="${i.name}" type="button">申告を取り消す</button>
        ${myRole === 'owner' ? `<button class="sub" data-discard-reported="${i.name}" type="button">対象外へ</button>` : ''}
        </div>
      </div>`).join('') || '<div class="nm">（なし）</div>';
    document.querySelectorAll('[data-unreport]').forEach(b => b.onclick = async () => {
      await api('/api/not-result/' + encodeURIComponent(b.dataset.unreport), { method: 'DELETE' });
      refresh();
    });
    document.querySelectorAll('[data-discard-reported]').forEach(b => b.onclick = async () => {
      await api('/api/discard/' + encodeURIComponent(b.dataset.discardReported), { method: 'POST' });
      refresh();
    });
  } catch (e) { /* 申告一覧は補助表示 */ }
}
function setProgress(labeled, total, extra = '') {
  const pct = total > 0 ? (labeled / total * 100) : 0;
  document.getElementById('progressBar').style.width = pct.toFixed(1) + '%';
  document.getElementById('progress').textContent =
    `進捗: ${labeled} / ${total} 件 入力済み（${pct.toFixed(1)}%）${extra}`;
}
async function refresh(opts = {}) {
  // light: 保存直後の切り替え用。ランキング・申告・対象外・精度評価は
  // 重いので通常更新（初期表示と60秒ごとの自動更新）だけに回す
  if (!opts.light) {
    loadRanking();
    loadNotResult();
  }
  if (myRole === 'owner') {
    document.getElementById('bulkReportBtn').textContent = '申告確認';
  }
  if (myRole !== 'owner') {
    // member は優先キュー中心。オーナー専用一覧・評価は出さない
    const data = await (await api(queueUrl())).json();
    queueItems = data.queue || [];
    setProgress(data.labeled || 0, data.total || 0,
      ` / 未入力 ${data.total_unlabeled} 件`);
    // リストは非表示（開いたら先頭画像を即表示）なので描画しない。
    // サムネイル100件分の取得を初回から省ける
    return data;
  }
  const [data, queueData] = await Promise.all([
    (await api('/api/images')).json(),
    (await api(queueUrl())).json(),
  ]);
  setProgress(data.labeled, data.total);
  queueItems = queueData.queue || [];
  const mk = (items) => items.map(i => `
    <div class="thumb ${i.name===current?'selected':''}" data-name="${i.name}" title="${i.name}">
      <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy">
      <div><div class="nm">${displayDate(i.name)}</div>${badge(i)}</div>
    </div>`).join('') || '<div class="nm">（なし）</div>';
  // 全件を並べるとスクロール地獄になるため、未入力は優先キュー先頭100件、
  // 入力済みは直近30件だけ表示する
  const byName = Object.fromEntries(data.images.map(i => [i.name, i]));
  const pendingItems = (queueData.queue || [])
    .map(q => ({ ...(byName[q.name] || {}), ...q, labeled: false }));
  document.getElementById('pendingTitle').textContent =
    `未入力（優先キュー ${pendingItems.length} / ${queueData.queue_total} 件）`;
  document.getElementById('pending').innerHTML = mk(pendingItems);
  const doneItems = data.images.filter(i => i.labeled)
    .sort((a, b) => b.name.localeCompare(a.name)).slice(0, 30);
  document.getElementById('doneTitle').textContent =
    `入力済み（直近 ${doneItems.length} / ${data.labeled} 件）`;
  document.getElementById('done').innerHTML = mk(doneItems);
  document.querySelectorAll('#pending .thumb, #done .thumb').forEach(
    el => el.onclick = () => withBusy(() => select(el.dataset.name)));
  if (opts.light) return data;
  // 対象外は開いたときだけ取得・描画する（通信量削減）
  if (document.getElementById('discarded').style.display !== 'none') {
    await loadDiscarded();
  }
  loadStats();
  return data;
}
async function loadDiscarded() {
  const disc = await (await api('/api/discarded')).json();
  document.getElementById('discardedTitle').textContent =
    `対象外（${disc.count} 件・クリックで隠す）`;
  document.getElementById('discarded').innerHTML = disc.images.slice(-20).reverse().map(i => `
    <div class="thumb">
      <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy">
      <div class="meta"><div class="nm" title="${i.name}">${displayDate(i.name)}</div>
      <button class="sub" data-restore="${i.name}" type="button">戻す</button></div>
    </div>`).join('') || '<div class="nm">（なし）</div>';
  document.querySelectorAll('[data-restore]').forEach(b => b.onclick = async () => {
    await api('/api/restore/' + encodeURIComponent(b.dataset.restore), { method: 'POST' });
    refresh();
  });
}
document.getElementById('discardedTitle').onclick = async () => {
  const el = document.getElementById('discarded');
  if (el.style.display === 'none') {
    el.style.display = '';
    await loadDiscarded();
  } else {
    el.style.display = 'none';
    el.innerHTML = '';
    document.getElementById('discardedTitle').textContent =
      '対象外（クリックで表示）';
  }
};
function addPlayerRow(values = {}) {
  const tbody = document.querySelector('#players tbody');
  if (tbody.rows.length >= 5) return;
  const tr = document.createElement('tr');
  // 難易度はプレイヤーごと。不明（切断・逆引き不能）は空欄で保存され null になる
  const current = String(values.difficulty ?? values.song_difficulty ?? '').toUpperCase();
  const options = ['<option value="">不明</option>']
    .concat(DIFFS.map(d => `<option value="${d}"${d === current ? ' selected' : ''}>${d}</option>`))
    .join('');
  tr.innerHTML = `<td>P${tbody.rows.length+1}</td>` +
    `<td><select data-k="difficulty">${options}</select></td>` +
    KEYS.map(k => `<td><input type="number" min="0" data-k="${k}" value="${values[k] ?? ''}"></td>`).join('') +
    `<td><button class="sub" type="button">✕</button></td>`;
  tr.querySelector('button').onclick = () => { tr.remove(); renumber(); updateComboRef(); };
  tbody.appendChild(tr);
  if (typeof updateComboRef === 'function') updateComboRef();
}
function renumber() {
  document.querySelectorAll('#players tbody tr').forEach((tr, i) => tr.cells[0].textContent = 'P' + (i+1));
}
async function select(name, opts = {}) {
  current = name;
  // 担当ロック（他の人が作業中なら知らせる。表示自体は止めない）
  try {
    const cr = await api('/api/claims/' + encodeURIComponent(name), { method: 'POST' });
    if (cr.status === 409) {
      const cj = await cr.json();
      document.getElementById('msg').textContent =
        '注意: ' + (cj.claimed_by || '他の人') + ' が作業中だよ';
      if (opts.failOnClaim) return false;
    }
  } catch (e) { /* ロック失敗は保存時の版チェックで守る */ }
  prefilled = false;
  document.getElementById('empty').style.display = 'none';
  document.getElementById('editor').style.display = 'flex';
  rotation = 0;
  document.getElementById('view').style.transform = '';
  document.getElementById('view').src = BASE + 'medium/' + encodeURIComponent(name);
  document.getElementById('fname').textContent = name;
  document.getElementById('msg').textContent = '';
  const confirmBtn = document.getElementById('confirm');
  const hint = document.getElementById('hint');
  confirmBtn.style.display = 'none';
  hint.style.display = 'none';
  const res = await (await api('/api/labels/' + encodeURIComponent(name))).json();
  baseVersion = res.version ?? null;
  const tbody = document.querySelector('#players tbody');
  tbody.innerHTML = '';
  if (res.labeled) {
    document.getElementById('song_title').value = res.label.song_title || '';
    document.getElementById('chart_type').value =
      res.label.chart_type || 'unknown';
    document.getElementById('chartTypeHint').textContent = '';
    (res.label.players || [{}]).forEach(p => addPlayerRow(p));
  } else {
    document.getElementById('song_title').value = '';
    const pr = await (await api('/api/predictions/' + encodeURIComponent(name))).json();
    const results = (pr.has_prediction && pr.prediction && Array.isArray(pr.prediction.results)) ? pr.prediction.results : [];
    if (results.length > 0) {
      const first = results[0];
      document.getElementById('chart_type').value =
        first.chart_type || pr.prediction.chart_type || 'unknown';
      document.getElementById('chartTypeHint').textContent =
        first.custom_chart_confirmed
          ? '自動検知で創作譜面確定（公式に変えてもランキング対象外）'
          : '';
      if (first.song_title) document.getElementById('song_title').value = first.song_title;
      // 難易度は各行の song_difficulty をそのままプリフィルする
      results.slice(0, 5).forEach(p => addPlayerRow(p));
      prefilled = true;
      confirmBtn.style.display = 'inline-block';
      confirmBtn.disabled = false;
      hint.style.display = 'inline';
      hint.textContent = '予測を入力済み。合っていたら「予測のまま確定」、違ったら直して「保存して次へ」。';
    } else {
      document.getElementById('chart_type').value = 'unknown';
      document.getElementById('chartTypeHint').textContent = '';
      addPlayerRow();
    }
  }
  // 一覧の再取得はしない（サムネイル再読み込みの原因になる）
}
let autoRefreshCount = 0;
setInterval(() => {
  autoRefreshCount += 1;
  refresh({ light: autoRefreshCount % 5 !== 0 }).catch(() => {});
}, 60000);
// 担当ロックは編集中に定期更新する（15分で切れて他人に回らないように）
setInterval(() => {
  if (current) api('/api/claims/' + encodeURIComponent(current),
    { method: 'POST' }).catch(() => {});
}, 5 * 60 * 1000);
document.getElementById('editor').addEventListener('input', () => {
  if (prefilled) document.getElementById('confirm').disabled = true;
});
document.getElementById('addPlayer').onclick = () => addPlayerRow();
// 画像クリックで全画面拡大（細部確認用）、もう一度クリックで戻る
const overlay = document.getElementById('overlay');
document.getElementById('view').onclick = () => {
  document.getElementById('overlayImg').src = BASE + 'images/' + encodeURIComponent(current);
  overlay.style.display = 'flex';
};
overlay.onclick = () => { overlay.style.display = 'none'; };
async function submit(source) {
  const players = [...document.querySelectorAll('#players tbody tr')].map(tr => {
    const o = {};
    tr.querySelectorAll('input').forEach(inp => o[inp.dataset.k] = inp.value === '' ? 0 : Number(inp.value));
    const diff = tr.querySelector('select[data-k="difficulty"]').value;
    o.difficulty = diff === '' ? null : diff;
    return o;
  });
  const body = {
    song_title: document.getElementById('song_title').value,
    chart_type: document.getElementById('chart_type').value,
    players,
    source,
    base_version: baseVersion
  };
  const r = await api('/api/labels/' + encodeURIComponent(current), {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const j = await r.json();
  if (!r.ok) {
    document.getElementById('msg').textContent = 'エラー: ' + (j.error || r.status);
    if (r.status === 409) select(current);
    return;
  }
  baseVersion = j.version ?? baseVersion;
  let msg = '保存したよ';
  if (j.discord_edit === 'ok') msg += '（Discord のメッセージも更新したよ）';
  else if (j.discord_edit && j.discord_edit.startsWith('ok')) msg += '（Discord のメッセージは更新したけど注意あり: ' + j.discord_edit + '）';
  else if (j.discord_edit) msg += '（Discord のメッセージは更新できてないよ: ' + j.discord_edit + '）';
  document.getElementById('msg').textContent = msg;
  await goNext();
}
let busyDepth = 0;
async function withBusy(fn) {
  busyDepth += 1;
  document.getElementById('busy').classList.add('open');
  try {
    return await fn();
  } finally {
    busyDepth -= 1;
    if (busyDepth <= 0) {
      busyDepth = 0;
      document.getElementById('busy').classList.remove('open');
    }
  }
}
async function goNext() {
  const data = await refresh({ light: true });
  // 左一覧の一番上（優先キューの先頭）を選ぶ。
  // 同時に同じ先頭を取った人がいたら（担当ロック409）次点へ進む
  for (const item of queueItems) {
    if (item.name === current) continue;
    const ok = await select(item.name,
      { skipRefresh: true, failOnClaim: true });
    if (ok !== false) break;
  }
}
// 一括画面:
//  鯖民: 未確認画像から「リザルトでない」ものを選んで申告
//  オーナー: 申告済み画像から「リザルトである」ものを選ぶと、
//            選択分は申告取り下げ、残りは対象外へ移る
const bulkSelected = new Set();
let bulkItems = [];
function bulkUpdateCount() {
  document.getElementById('bulkCount').textContent =
    bulkSelected.size ? `${bulkSelected.size} 件選択中` : '';
  document.getElementById('bulkSubmit').disabled =
    myRole === 'owner' ? !bulkItems.length : !bulkSelected.size;
}
async function openBulk() {
  const panel = document.getElementById('bulkPanel');
  const grid = document.getElementById('bulkGrid');
  const owner = myRole === 'owner';
  document.getElementById('bulkTitle').textContent = owner
    ? '申告済みから「リザルトである」ものを選択（残りは対象外へ）'
    : 'リザルトでないものを選択して申告';
  document.getElementById('bulkSubmit').textContent = owner
    ? '選択分を取り下げ、残りを対象外へ' : '選択したものを申告';
  bulkSelected.clear();
  bulkItems = [];
  bulkUpdateCount();
  grid.innerHTML = '読み込み中…';
  panel.classList.add('open');
  if (owner) {
    const data = await (await api('/api/not-result')).json();
    bulkItems = data.items || [];
  } else {
    const data = await (await api(queueUrl())).json();
    bulkItems = data.queue || [];
  }
  grid.innerHTML = bulkItems.map(i => `
    <div class="bulkItem" data-name="${i.name}">
      <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy" draggable="false">
      <div class="nm">${displayDate(i.name)}</div>
    </div>`).join('') || '（対象なし）';
  bulkUpdateCount();
  grid.querySelectorAll('.bulkItem').forEach(el => {
    let timer = null;
    let longPressed = false;
    el.addEventListener('pointerdown', () => {
      longPressed = false;
      timer = setTimeout(() => {
        longPressed = true;
        document.getElementById('overlayImg').src =
          BASE + 'images/' + encodeURIComponent(el.dataset.name);
        document.getElementById('overlay').style.display = 'flex';
      }, 500);
    });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(ev =>
      el.addEventListener(ev, () => clearTimeout(timer)));
    el.addEventListener('contextmenu', ev => ev.preventDefault());
    el.onclick = () => {
      if (longPressed) { longPressed = false; return; }
      const name = el.dataset.name;
      if (bulkSelected.has(name)) bulkSelected.delete(name);
      else bulkSelected.add(name);
      el.classList.toggle('selected', bulkSelected.has(name));
      bulkUpdateCount();
    };
  });
}
document.getElementById('bulkReportBtn').onclick = openBulk;
document.getElementById('orderToggle').onclick = () => withBusy(async () => {
  queueOrder = queueOrder === 'newest' ? 'default' : 'newest';
  localStorage.setItem('labelingQueueOrder', queueOrder);
  syncOrderToggle();
  await refresh({ light: true });
  if (queueItems.length > 0) await select(queueItems[0].name);
});
document.getElementById('bulkClose').onclick = () =>
  document.getElementById('bulkPanel').classList.remove('open');
document.getElementById('bulkSubmit').onclick = () => withBusy(async () => {
  let ok = 0;
  if (myRole === 'owner') {
    const keep = bulkItems.filter(i => bulkSelected.has(i.name));
    const drop = bulkItems.filter(i => !bulkSelected.has(i.name));
    if (!confirm(`選択した ${keep.length} 件の申告を取り下げ、`
        + `残り ${drop.length} 件を対象外へ移すよ。いい？`)) return;
    for (const i of keep) {
      const r = await api('/api/not-result/' + encodeURIComponent(i.name),
        { method: 'DELETE' });
      if (r.ok) ok += 1;
    }
    for (const i of drop) {
      const r = await api('/api/discard/' + encodeURIComponent(i.name),
        { method: 'POST' });
      if (r.ok) ok += 1;
    }
    document.getElementById('msg').textContent =
      `${keep.length} 件を取り下げ、${drop.length} 件を対象外へ移したよ`;
  } else {
    for (const name of bulkSelected) {
      const r = await api('/api/not-result/' + encodeURIComponent(name),
        { method: 'POST' });
      if (r.ok) ok += 1;
    }
    document.getElementById('msg').textContent = `${ok} 件を申告したよ`;
  }
  document.getElementById('bulkPanel').classList.remove('open');
  await refresh();
});
document.getElementById('skip').onclick = () => {
  if (!current) return;
  withBusy(async () => {
    await api('/api/queue/skip', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ name: current }) });
    await goNext();
  });
};
document.getElementById('notResultBtn').onclick = () => {
  if (!current) return;
  withBusy(async () => {
    const r = await api('/api/not-result/' + encodeURIComponent(current), { method: 'POST' });
    if (r.ok) {
      document.getElementById('msg').textContent =
        '申告したよ（左の「リザルトでない申告」から取り消せる）';
      await goNext();
    }
  });
};
document.getElementById('save').onclick = () => withBusy(() => submit('manual'));
document.getElementById('confirm').onclick = () => withBusy(() => submit('ocr-confirmed'));
document.getElementById('unlabel').onclick = () => withBusy(async () => {
  const r = await api('/api/labels/' + encodeURIComponent(current), { method: 'DELETE' });
  const j = await r.json();
  await select(current);
  if (j.discord_edit === 'ok') document.getElementById('msg').textContent = 'ラベルを消して、Discord のメッセージも元の表示に戻したよ';
  else if (j.discord_edit) document.getElementById('msg').textContent = 'ラベルは消したけど、Discord のメッセージは戻せてないよ: ' + j.discord_edit;
});
document.getElementById('discard').onclick = () => {
  if (!current) return;
  withBusy(async () => {
    await api('/api/discard/' + encodeURIComponent(current), { method: 'POST' });
    await goNext();
  });
};
function fmtRate(x) { return x.rate === null ? 'n/a' : (x.rate * 100).toFixed(1) + '%'; }
function renderStats(m, label) {
  const c = m.counts;
  const counts = ['perfect','great','good','bad','miss'].map(k => `${k.toUpperCase()} ${fmtRate(c[k])}`).join(' / ');
  let text =
    `<b>精度（${label}・評価 ${m.evaluated} 件）</b>: 完全一致 ${fmtRate(m.images_full_match)}` +
    ` / 曲名 ${fmtRate(m.title)}（null ${m.title.null_predictions}件）` +
    ` / 難易度 ${fmtRate(m.difficulty)}（プレイヤー単位・予測null ${m.difficulty.null_predictions}人` +
    `・真値不明 ${m.difficulty.unknown_truth}人・カバー率 ${fmtRate(m.difficulty.coverage)}）` +
    ` / 判定数 ${counts}` +
    (m.without_prediction ? ` / 予測なしのラベル ${m.without_prediction} 件` : '');
  if (m.replay && m.replay.skipped > 0) {
    text += `（全${m.replay.total_labels}件中 手入力${m.replay.manual_selected}件＋予測確定${m.replay.confirmed_selected}件を選別）`;
  }
  document.getElementById('stats').innerHTML = text;
  statsPlainText = document.getElementById('stats').textContent;
}
let statsPlainText = '';
document.getElementById('statsToggle').onclick = () => {
  document.getElementById('stats').classList.toggle('open');
};
document.getElementById('statsCopy').onclick = async (ev) => {
  const btn = ev.currentTarget;
  try {
    await navigator.clipboard.writeText(statsPlainText || '精度データなし');
    btn.textContent = 'コピーしたよ';
  } catch (e) {
    btn.textContent = 'コピー失敗';
  }
  setTimeout(() => { btn.textContent = '精度をコピー'; }, 1500);
};
async function loadStats() {
  try {
    const m = await (await api('/api/evaluate')).json();
    renderStats(m, '保存済み予測');
  } catch (e) { /* 精度表示は補助機能なので失敗しても無視 */ }
}
document.getElementById('replay').onclick = async () => {
  const btn = document.getElementById('replay');
  btn.disabled = true;
  btn.textContent = '計測中…（画像1件ごとに数秒かかります）';
  try {
    const limit = Number(document.getElementById('replayLimit').value);
    const r = await api('/api/evaluate/replay', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ limit })
    });
    const m = await r.json();
    if (!r.ok) { alert('エラー: ' + (m.error || r.status)); return; }
    renderStats(m, 'リプレイ・現在のコード');
  } finally {
    btn.disabled = false;
    btn.textContent = '現在のコードで再計測（リプレイ）';
  }
};
async function init() {
  syncOrderToggle();
  const mePromise = api('/api/me').then(r => r.json()).catch(() => null);
  await loadCsrf();
  try {
    const me = await mePromise;
    if (!me) throw new Error('me failed');
    myRole = me.role || 'owner';
    const roleLabel = myRole === 'owner' ? 'オーナー' : '鯖民';
    document.getElementById('whoami').textContent =
      (me.username ? me.username + '（' + roleLabel + '）' : roleLabel);
  } catch (e) { /* me 取得失敗時は owner 表示のまま */ }
  if (myRole === 'owner') {
    document.getElementById('bulkReportBtn').textContent = '申告確認';
  }
  if (myRole !== 'owner') {
    document.getElementById('replayControls').style.display = 'none';
    document.getElementById('stats').style.display = 'none';
    document.getElementById('statsToggle').style.display = 'none';
    document.getElementById('statsCopy').style.display = 'none';
    document.getElementById('doneTitle').style.display = 'none';
    document.getElementById('done').style.display = 'none';
    document.getElementById('discardedTitle').style.display = 'none';
    document.getElementById('discarded').style.display = 'none';
    document.getElementById('unlabel').style.display = 'none';
    document.getElementById('discard').style.display = 'none';
    document.getElementById('pendingTitle').textContent = '優先キュー';
    // 鯖民はリストから選ばせず、開いたらすぐ先頭の画像と入力欄を出す
    document.getElementById('list').style.display = 'none';
    document.getElementById('headerRanking').style.display = '';
  }
  const data = await refresh({ light: true });
  // 曲名候補・ランキング・申告・精度は初回描画の後で読み込む。
  // 以前はここでフルrefreshしてキュー・一覧を二重取得していた
  setTimeout(() => {
    loadTitles();
    loadRanking();
    if (myRole === 'owner') { loadNotResult(); loadStats(); }
  }, 0);
  if (myRole !== 'owner' && queueItems.length > 0) select(queueItems[0].name);
}
init();
</script>
</body>
</html>
"""


# --- バックフィル自動昇格 -------------------------------------------------
# OCR が進むにつれて完了分を教師データへ自動で取り込む。
# LABELING_AUTO_PROMOTE_SECONDS=0 で無効化できる。
def _auto_promote_once(sources=None, dest=None, limit=None):
    sources = sources or promote_backfill.DEFAULT_SOURCES
    dest = dest or str(IMAGES_DIR)
    if limit is None:
        limit = int(os.environ.get("LABELING_AUTO_PROMOTE_LIMIT", "200"))
    # 取得元に変化が無ければ全件走査をしない（毎分のHDD走査が
    # 画面の読み込みを詰まらせていた）
    fingerprint = _sources_fingerprint(sources)
    # 上限で残り候補がある間は fingerprint を記録せず次回も再走査する
    # （promote_backfill.auto_promote_once 側で判定する）
    selected, _remaining = promote_backfill.auto_promote_once(
        sources, dest, DISCARDED_DIR, limit, _promote_state, fingerprint)
    if selected:
        _invalidate_list_cache()
    # キュー先頭（tier順・OCRした古い順）の中サイズとサムネイルを
    # 先に作っておく。昇格した分ではなく、次に表示される順に合わせる
    for name in _queue_head_names(20):
        _resized_path(name, MEDIUM_DIR, 1440, 82)
        _resized_path(name, THUMBS_DIR, 320, 70)
    if selected:
        _invalidate_list_cache()
    return len(selected)


_promote_state = {}


def _sources_fingerprint(sources):
    parts = []
    for s in sources:
        try:
            st = os.stat(s)
            parts.append((s, st.st_mtime_ns))
        except OSError:
            parts.append((s, None))
    return tuple(parts)


def _queue_head_names(limit=20):
    not_result = load_not_result()
    rows = []
    for item in _cached_list_images():
        if item["labeled"] or item["name"] in not_result:
            continue
        tier, _reason, ocr_at = _queue_tier_cached(item["name"])
        rows.append((tier, ocr_at if ocr_at is not None else float("inf"),
                     item["name"]))
    rows.sort()
    return [name for _tier, _at, name in rows[:limit]]


def _auto_promote_loop(interval):
    while True:
        time.sleep(interval)
        try:
            promoted = _auto_promote_once()
            if promoted:
                app.logger.info("auto-promoted %d backfill images", promoted)
        except Exception:
            app.logger.exception("auto-promote failed")


def _start_auto_promote():
    try:
        interval = int(os.environ.get("LABELING_AUTO_PROMOTE_SECONDS", "60"))
    except ValueError:
        interval = 60
    if interval <= 0:
        return None
    if not any(Path(s).is_dir() for s in promote_backfill.DEFAULT_SOURCES):
        return None
    thread = threading.Thread(
        target=_auto_promote_loop, args=(interval,), daemon=True,
        name="labeling-auto-promote")
    thread.start()
    return thread


_auto_promote_thread = _start_auto_promote()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
