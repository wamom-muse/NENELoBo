"""監査ログ・対象外リスト・クレーム・画像一覧などのデータアクセス。"""
import hashlib
import json
import time
from datetime import datetime
from pathlib import Path

from flask import current_app

import label_format
from auth import actor
from state import (
    AUDIT_LOG_PATH, DATA_DIR, DIFFICULTIES_JSON, IMAGE_EXTS, IMAGES_DIR,
    JST, MEDIUM_DIR, MUSICS_JSON, NOT_RESULT_PATH, _claims, _list_cache,
    _skipped, _source_cache, _state_lock,
)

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
        current_app.logger.warning("監査ログの書き込みに失敗: %s", e)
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


def list_images():
    items = []
    for p in sorted(IMAGES_DIR.iterdir()):
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            sidecar = p.with_suffix(p.suffix + ".json")
            item = {
                "name": p.name,
                "labeled": sidecar.exists(),
                "has_boxes": boxes_path(p.name).exists(),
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


def boxes_path(name: str) -> Path:
    # PERFECT/MISS 矩形のサイドカー（<画像名>.boxes.json）。
    # ラベル JSON と分けることで、ラベル保存（上書き）で座標が消えず、
    # ラベル入力前後どちらでも座標だけ先に入力できる。
    return IMAGES_DIR / (name + ".boxes.json")


def boxes_draft_path(name: str) -> Path:
    # 自動生成座標の下書き（<画像名>.boxes-draft.json）。書き手は PR-A。
    return IMAGES_DIR / (name + ".boxes-draft.json")


def boxes_version(name):
    """座標サイドカーの版（楽観的競合チェック用）。無ければ None。"""
    p = boxes_path(name)
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_json_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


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
