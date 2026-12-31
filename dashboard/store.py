"""ダッシュボードの状態保存（SQLite）。

共有データボリューム上の専用ディレクトリ（既定 /app/data/dashboard/）に置き、
labeling データ（教師データ画像・ラベル）とは混ぜない。

- sekai_tokens: ユーザーごとの SEKAI rec 連携トークン（暗号化して保存）
- entry_states: リザルトエントリ単位の確定・送信状態
- author_cache: 過去投稿の投稿者特定（Discord API）のキャッシュ
- channel_guild_cache: チャンネル→ギルド解決（Discord API）のキャッシュ
"""
import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

JST = timezone(timedelta(hours=9))


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TokenCipher:
    """連携トークンの暗号化。鍵は環境変数 DASHBOARD_TOKEN_ENCRYPTION_KEY。

    鍵が無い・不正な場合は available=False となり、トークン登録を
    受け付けない（平文で保存するくらいなら機能を止める）。
    鍵の作り方: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    """

    def __init__(self, key=None):
        raw = key if key is not None else os.environ.get(
            "DASHBOARD_TOKEN_ENCRYPTION_KEY", ""
        )
        self._fernet = None
        if raw:
            try:
                self._fernet = Fernet(raw.encode() if isinstance(raw, str) else raw)
            except Exception:
                self._fernet = None

    @property
    def available(self):
        return self._fernet is not None

    def encrypt(self, plaintext):
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext):
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, Exception):
            return None


class Store:
    def __init__(self, db_path, cipher=None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.cipher = cipher or TokenCipher()
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sekai_tokens (
                    user_id TEXT PRIMARY KEY,
                    token_encrypted TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS entry_states (
                    entry_key TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    selected_player INTEGER,
                    corrected_json TEXT,
                    content_hash TEXT,
                    sent_saved INTEGER,
                    sent_parsed_json TEXT,
                    sent_at TEXT,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS author_cache (
                    channel_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    author_id TEXT,
                    posted_at TEXT,
                    guild_id TEXT,
                    found INTEGER NOT NULL,
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS channel_guild_cache (
                    channel_id TEXT PRIMARY KEY,
                    guild_id TEXT,
                    found INTEGER NOT NULL,
                    definitive INTEGER NOT NULL DEFAULT 0,
                    fetched_at TEXT NOT NULL
                );
                """
            )
            # definitive（削除済み等で再試行不要か）は後付け列。
            # 既存DBには無いので、無ければ足す
            columns = {
                row["name"] for row in conn.execute(
                    "PRAGMA table_info(author_cache)")}
            if "definitive" not in columns:
                conn.execute(
                    "ALTER TABLE author_cache ADD COLUMN "
                    "definitive INTEGER NOT NULL DEFAULT 0")

    # ---- 連携トークン ----
    def set_token(self, user_id, token):
        if not self.cipher.available:
            raise RuntimeError("トークン暗号化鍵が設定されていません")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO sekai_tokens(user_id, token_encrypted, updated_at) "
                "VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                "token_encrypted=excluded.token_encrypted, updated_at=excluded.updated_at",
                (str(user_id), self.cipher.encrypt(token), _now_iso()),
            )

    def get_token(self, user_id):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_encrypted FROM sekai_tokens WHERE user_id=?",
                (str(user_id),),
            ).fetchone()
        if not row or not self.cipher.available:
            return None
        return self.cipher.decrypt(row["token_encrypted"])

    def has_token(self, user_id):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM sekai_tokens WHERE user_id=?", (str(user_id),)
            ).fetchone()
        return row is not None

    def delete_token(self, user_id):
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM sekai_tokens WHERE user_id=?", (str(user_id),)
            )

    # ---- エントリ状態 ----
    def get_entry_state(self, entry_key):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM entry_states WHERE entry_key=?", (entry_key,)
            ).fetchone()
        return _entry_state_dict(row) if row else None

    def get_entry_states(self, entry_keys):
        if not entry_keys:
            return {}
        placeholders = ",".join("?" for _ in entry_keys)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM entry_states WHERE entry_key IN ({placeholders})",
                list(entry_keys),
            ).fetchall()
        return {row["entry_key"]: _entry_state_dict(row) for row in rows}

    def upsert_entry_state(self, entry_key, user_id, **fields):
        allowed = {
            "status", "selected_player", "corrected_json", "content_hash",
            "sent_saved", "sent_parsed_json", "sent_at", "last_error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO entry_states(entry_key, user_id, updated_at) "
                "VALUES(?,?,?)",
                (entry_key, str(user_id), _now_iso()),
            )
            if updates:
                sets = ", ".join(f"{k}=?" for k in updates)
                conn.execute(
                    f"UPDATE entry_states SET {sets}, updated_at=? WHERE entry_key=?",
                    [*updates.values(), _now_iso(), entry_key],
                )
        return self.get_entry_state(entry_key)

    def find_sent_by_content_hash(self, user_id, content_hash, exclude_entry_key=None):
        """同じ内容を既に送信済み（saved=true）のエントリを探す（二重送信防止）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entry_states WHERE user_id=? AND content_hash=? "
                "AND status='sent' AND sent_saved=1",
                (str(user_id), content_hash),
            ).fetchall()
        for row in rows:
            if row["entry_key"] != exclude_entry_key:
                return _entry_state_dict(row)
        return None

    # ---- 投稿者キャッシュ ----
    def get_author_cache(self, channel_id, message_id):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM author_cache WHERE channel_id=? AND message_id=?",
                (str(channel_id), str(message_id)),
            ).fetchone()
        return dict(row) if row else None

    def get_author_cache_map(self):
        """author_cache 全件を {(channel_id, message_id): row} で返す。

        台帳再構築のように数千件を一括で引く経路用。1件ごとの
        接続（4900件で約0.5秒）を避ける。
        """
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM author_cache").fetchall()
        return {(row["channel_id"], row["message_id"]): dict(row)
                for row in rows}

    def set_author_cache(self, channel_id, message_id, author_id, posted_at,
                         guild_id, found, definitive=False):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO author_cache(channel_id, message_id, author_id, "
                "posted_at, guild_id, found, definitive, fetched_at) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(channel_id, message_id) DO UPDATE SET "
                "author_id=excluded.author_id, posted_at=excluded.posted_at, "
                "guild_id=excluded.guild_id, found=excluded.found, "
                "definitive=excluded.definitive, "
                "fetched_at=excluded.fetched_at",
                (str(channel_id), str(message_id), author_id, posted_at,
                 guild_id, 1 if found else 0,
                 1 if definitive else 0, _now_iso()),
            )

    # ---- チャンネル→ギルドキャッシュ ----
    def get_channel_guild_cache_map(self):
        """channel_guild_cache 全件を {channel_id: row} で返す。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channel_guild_cache").fetchall()
        return {row["channel_id"]: dict(row) for row in rows}

    def set_channel_guild_cache(self, channel_id, guild_id, found,
                                definitive=False):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO channel_guild_cache(channel_id, guild_id, "
                "found, definitive, fetched_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(channel_id) DO UPDATE SET "
                "guild_id=excluded.guild_id, found=excluded.found, "
                "definitive=excluded.definitive, "
                "fetched_at=excluded.fetched_at",
                (str(channel_id), guild_id, 1 if found else 0,
                 1 if definitive else 0, _now_iso()),
            )


def _entry_state_dict(row):
    d = dict(row)
    for key in ("corrected_json", "sent_parsed_json"):
        raw = d.pop(key, None)
        d[key[:-5]] = json.loads(raw) if raw else None
    if d.get("sent_saved") is not None:
        d["sent_saved"] = bool(d["sent_saved"])
    return d


def content_hash(song_title, difficulty, counts, taken_at_iso):
    """二重送信検知用の内容ハッシュ（曲・難易度・判定・投稿時刻）。"""
    payload = json.dumps(
        {
            "song_title": song_title,
            "difficulty": str(difficulty).upper(),
            "counts": {k: counts.get(k) for k in
                       ("perfect", "great", "good", "bad", "miss")},
            "taken_at": taken_at_iso,
        },
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
