"""監査ログ・対象外リスト・クレーム・画像一覧などのデータアクセス。"""
import hashlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import current_app

import label_format
from auth import actor
from state import (
    AUDIT_LOG_PATH, DATA_DIR, DIFFICULTIES_JSON, IMAGE_EXTS, IMAGES_DIR,
    JST, LIST_CACHE_TTL, MEDIUM_DIR, MUSICS_JSON, NOT_RESULT_PATH, _claims,
    _evaluate_cache, _hash_cache_file, _list_cache, _list_lock,
    _list_refreshing, _ranking_cache, _skipped, _source_cache, _state_lock,
    _titles_cache,
)

# 監査アクション -> 一覧キャッシュへ即時反映するパッチ。
# 保存直後の再取得で古い状態が見えないよう、該当項目だけ書き換える。
_AUDIT_PATCHES = {
    "label_save": lambda new: {
        "labeled": True,
        "source": (new or {}).get("source", "manual"),
    },
    "label_delete": lambda new: {"labeled": False},
    "boxes_save": lambda new: {"has_boxes": True},
    "discard": lambda new: None,  # None は項目削除
}

def append_audit(action, image, old=None, new=None, discord_edit=None):
    if action in _AUDIT_PATCHES:
        _patch_list_cache(image, _AUDIT_PATCHES[action](new))
    else:
        _mark_list_dirty()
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


def read_recent_audit_history(limit=50, user_id=None, chunk_size=65536):
    """監査ログ末尾から保存履歴（label_save / boxes_save）をチャンク読みで取得。

    ファイル全体を読まず末尾から逆順にチャンク読みし、必要件数に達したら止める。
    user_id が指定された場合は該当ユーザーの記録のみ返す。
    """
    if limit <= 0 or not AUDIT_LOG_PATH.is_file():
        return []
    target_uid = None if user_id is None else str(user_id)
    results = []
    try:
        with open(AUDIT_LOG_PATH, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            carry = b""
            while pos > 0 and len(results) < limit:
                read_size = min(chunk_size, pos)
                pos -= read_size
                f.seek(pos)
                buf = f.read(read_size) + carry
                lines = buf.split(b"\n")
                if pos > 0:
                    carry = lines[0]
                    complete = lines[1:]
                else:
                    carry = b""
                    complete = lines
                for raw in reversed(complete):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        record = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    action = record.get("action")
                    if action not in ("label_save", "boxes_save"):
                        continue
                    image = record.get("image")
                    if not image:
                        continue
                    if target_uid is not None and str(record.get("user_id") or "") != target_uid:
                        continue
                    results.append({
                        "at": record.get("at") or "",
                        "image": image,
                        "action": action,
                        "kind": "通常" if action == "label_save" else "座標",
                        "username": record.get("username") or "",
                    })
                    if len(results) >= limit:
                        break
    except OSError:
        return []
    return results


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


def _entry_mtime(entry):
    try:
        return entry.stat().st_mtime
    except OSError:
        return None


def list_images():
    # データはHDD上にある。画像ごとに exists/stat を繰り返すと
    # 2000件で約1.8万回のstatになり、コールドHDDでは100秒を超える。
    # scandir 1回でファイル名集合を作り、存在確認は集合引きにする。
    # stat は予測mtime（キュー順）とラベルmtime（source判定）に絞る。
    try:
        entries = {e.name: e for e in os.scandir(IMAGES_DIR)}
    except OSError:
        return []
    try:
        medium_names = {e.name for e in os.scandir(MEDIUM_DIR)}
    except OSError:
        medium_names = set()
    items = []
    for name in sorted(entries):
        if Path(name).suffix.lower() not in IMAGE_EXTS:
            continue
        try:
            if not entries[name].is_file():
                continue
        except OSError:
            continue
        labeled = (name + ".json") in entries
        has_prediction = (name + ".ocr.json") in entries
        has_draft = (name + ".boxes-draft.json") in entries
        item = {
            "name": name,
            "labeled": labeled,
            "has_boxes": (name + ".boxes.json") in entries,
            "has_prediction": has_prediction,
            "has_draft": has_draft,
            "cached": (name + ".jpg") in medium_names,
            "ocr_at": (_entry_mtime(entries[name + ".ocr.json"])
                       if has_prediction else None),
            "label_mtime": (_entry_mtime(entries[name + ".json"])
                            if labeled else None),
            "draft_mtime": (_entry_mtime(entries[name + ".boxes-draft.json"])
                            if has_draft else None),
        }
        if labeled:
            # 保存のたびに全ラベル JSON を読み直さないよう mtime でキャッシュ
            mtime = item["label_mtime"]
            cached = _source_cache.get(name)
            if cached and cached[0] == mtime:
                item["source"] = cached[1]
            else:
                try:
                    with open(IMAGES_DIR / (name + ".json"),
                              encoding="utf-8") as f:
                        item["source"] = json.load(f).get("source", "manual")
                except Exception:
                    item["source"] = "manual"
                _source_cache[name] = (mtime, item["source"])
        items.append(item)
    return items


def load_name_hashes():
    """.hash-cache.json の name->hash。mtime+size が変わるまで再読込しない。"""
    path = IMAGES_DIR / ".hash-cache.json"
    try:
        st = path.stat()
        key = (st.st_mtime, st.st_size)
    except OSError:
        key = None
    if _hash_cache_file["key"] == key:
        return _hash_cache_file["name_hash"]
    name_hash = {}
    if key is not None:
        try:
            with open(path, encoding="utf-8") as f:
                hash_cache = json.load(f)
            name_hash = {n: e.get("hash") for n, e in hash_cache.items()
                         if isinstance(e, dict)}
        except Exception:
            name_hash = {}
    _hash_cache_file.update(key=key, name_hash=name_hash)
    return name_hash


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


def _apply_patches(items, patches):
    if not patches:
        return items
    by_name = {i["name"]: i for i in items}
    for name, fields in patches.items():
        if fields is None:
            by_name.pop(name, None)
        elif name in by_name:
            by_name[name] = {**by_name[name], **fields}
    return [by_name[i["name"]] for i in items if i["name"] in by_name]


def _refresh_list_cache(only_if_empty=False):
    """一覧を走査してキャッシュへ入れる。走査中の書き込みパッチは再適用。"""
    with _list_lock:
        if only_if_empty and _list_cache["items"] is not None:
            return _list_cache["items"]
        items = list_images()
        with _state_lock:
            patches = dict(_list_cache["patches"])
            _list_cache["patches"] = {}
            _list_cache["dirty"] = False
            _list_cache.update(at=time.time(),
                               items=_apply_patches(items, patches))
        return _list_cache["items"]


def _refresh_list_cache_bg():
    if not _list_refreshing.acquire(blocking=False):
        return
    def run():
        try:
            _refresh_list_cache()
        except Exception:
            pass
        finally:
            _list_refreshing.release()
    threading.Thread(target=run, daemon=True,
                     name="labeling-list-refresh").start()


def _cached_list_images():
    # stale-while-revalidate: キャッシュがあれば古くても即返し、
    # 裏で更新する。リクエストがHDD全走査を待つのは初回だけ。
    items = _list_cache["items"]
    if items is not None:
        if _list_cache["dirty"] or \
                time.time() - _list_cache["at"] >= LIST_CACHE_TTL:
            _refresh_list_cache_bg()
        return items
    return _refresh_list_cache(only_if_empty=True)


def _mark_list_dirty():
    with _state_lock:
        _list_cache["dirty"] = True
    if _list_cache["items"] is not None:
        _refresh_list_cache_bg()


def _patch_list_cache(name, fields):
    """書き込みを一覧キャッシュへ即時反映し、裏更新も仕掛ける。"""
    with _state_lock:
        _list_cache["patches"][name] = fields
        if _list_cache["items"] is not None:
            _list_cache["items"] = _apply_patches(
                _list_cache["items"], {name: fields})
        _list_cache["dirty"] = True
    if _list_cache["items"] is not None:
        _refresh_list_cache_bg()


def _invalidate_list_cache():
    # 完全破棄（テスト・明示リセット用）。通常の書き込みは
    # _patch_list_cache / _mark_list_dirty を使う。
    with _state_lock:
        _list_cache.update(at=0.0, items=None, dirty=False, patches={})
    _hash_cache_file.update(key=None, name_hash={})
    _ranking_cache.update(
        key=None, result=None, checked_at=0.0,
        offset=0, per_user={}, file_id=None)
    _titles_cache.update(key=None, result=None)
    _evaluate_cache.update(key=None, result=None, checked_at=0.0)
