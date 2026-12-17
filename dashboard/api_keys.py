"""公開API（nenelobo-calc）用ユーザーAPIキーの発行・失効・一覧。

ダッシュボードで発行し、python-result-calc が検証する。両サービスが
共有するデータボリューム上の JSON ファイル（既定 /app/data/api-keys.json）
を正とし、result-calc 側は mtime を見て読み直す（api_guard.py 参照）。

- キー形式: "nlo_" + URL-safe 乱数。平文は発行時に一度だけ返し、
  ファイルには SHA-256 ハッシュと表示用プレフィックスだけを保存する。
- 書き込みは一時ファイル＋ os.replace の原子的な置換。同時書き込みで
  ファイルが壊れないようにする（ダッシュボードは単一プロセス前提で、
  プロセス内ロックも併用する）。
- 利用回数・最終利用は result-calc が別ファイル
  （api-key-usage.json）に書く。ここでは読んで一覧に合流させるだけ。
"""
import hashlib
import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
KEY_PREFIX = "nlo_"
MAX_KEYS_PER_USER = 3
# 一覧表示用に残すプレフィックス長（"nlo_" + 乱数4文字）
DISPLAY_PREFIX_LEN = 8


class ApiKeyLimitExceeded(Exception):
    """1ユーザーあたりの有効キー上限に達している。"""


def hash_key(plaintext):
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class ApiKeyStore:
    def __init__(self, keys_path, usage_path=None):
        self.keys_path = Path(keys_path)
        self.usage_path = Path(usage_path) if usage_path else (
            self.keys_path.with_name("api-key-usage.json"))
        self._lock = threading.Lock()

    def _load_keys(self):
        data = _read_json(self.keys_path, {})
        keys = data.get("keys") if isinstance(data, dict) else None
        return keys if isinstance(keys, list) else []

    def _save_keys(self, keys):
        _atomic_write_json(self.keys_path, {"version": 1, "keys": keys})

    def issue(self, user_id, label=""):
        """新しいキーを発行し (レコード, 平文キー) を返す。

        平文はこの戻り値でしか得られない（保存はハッシュのみ）。
        上限到達時は ApiKeyLimitExceeded。
        """
        user_id = str(user_id)
        label = (label or "").strip()[:40]
        with self._lock:
            keys = self._load_keys()
            mine = [k for k in keys if str(k.get("user_id")) == user_id]
            if len(mine) >= MAX_KEYS_PER_USER:
                raise ApiKeyLimitExceeded(
                    f"APIキーは1ユーザーあたり{MAX_KEYS_PER_USER}つまでです")
            plaintext = KEY_PREFIX + secrets.token_urlsafe(32)
            record = {
                "id": secrets.token_hex(8),
                "user_id": user_id,
                "label": label,
                "prefix": plaintext[:DISPLAY_PREFIX_LEN],
                "hash": hash_key(plaintext),
                "created_at": _now_iso(),
            }
            keys.append(record)
            self._save_keys(keys)
            return dict(record), plaintext

    def revoke(self, user_id, key_id):
        """本人のキーを失効させる。消えたら True（即時反映）。"""
        user_id = str(user_id)
        with self._lock:
            keys = self._load_keys()
            kept = [k for k in keys
                    if not (k.get("id") == key_id
                            and str(k.get("user_id")) == user_id)]
            if len(kept) == len(keys):
                return False
            self._save_keys(kept)
            return True

    def list_for_user(self, user_id):
        """本人のキー一覧（利用状況付き、平文・ハッシュは含めない）。"""
        user_id = str(user_id)
        usage = _read_json(self.usage_path, {})
        if not isinstance(usage, dict):
            usage = {}
        result = []
        for key in self._load_keys():
            if str(key.get("user_id")) != user_id:
                continue
            stat = usage.get(key.get("id")) or {}
            result.append({
                "id": key.get("id"),
                "label": key.get("label") or "",
                "prefix": key.get("prefix") or "",
                "created_at": key.get("created_at"),
                "created_at_text": _format_jst(key.get("created_at")),
                "last_used_at": stat.get("last_used_at"),
                "last_used_at_text": _format_jst(stat.get("last_used_at")),
                "use_count": int(stat.get("count") or 0),
            })
        result.sort(key=lambda k: k["created_at"] or "")
        return result


def _format_jst(iso_text):
    if not iso_text:
        return "未使用"
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        return iso_text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST).strftime("%Y/%m/%d %H:%M")
