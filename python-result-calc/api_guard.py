"""公開API（/ocr・/render-card）の認証・制限まわりの判定。

result_calc.py は EasyOCR 等の重い依存を import するため、判定ロジックだけ
ここに切り出して単体テストできるようにしている。仕様は docs/api.md 参照。

認証は2種類:
- 運用者キー: 環境変数 OCR_API_KEY。内部利用（bot / bot-mini /
  labeling-app）と単体 bot-mini が使う。レート制限なし。
- ユーザーキー: ダッシュボードで発行する "nlo_" プレフィックス付きキー。
  共有データボリューム上の api-keys.json（ハッシュのみ保存）を
  mtime チェックで読み直す。キー別レート制限（同時1・最小間隔・
  1日上限）と低優先が付く。

認証が必須になる条件: OCR_API_KEY が設定されている、または
ユーザーキーが1つでも発行されている場合。どちらも無ければ従来通り
認証なし（後方互換）。注意: ユーザーキーを発行した時点で認証必須に
なるため、内部利用が止まらないよう OCR_API_KEY の設定と一括反映が
前提（docs/api.md）。

- debug 出力: 運用者キーのときだけ許可する。OCR_ALLOW_DEBUG=1 の
  明示許可は認証なし運用・匿名リクエスト向けで、ユーザーキーでは
  常に不可。
- tuning trace 出力: 運用者キー認証に加え、サーバー側で
  OCR_ALLOW_TRACE=1 を明示した場合だけ許可する。debug と違い、
  認証なし運用でも匿名・ユーザーキーへは出さない。
- サイズ制限: アップロードのバイト数と、デコード後のピクセル数。
  content_length は欠けることがあるので、実バイト数で判定する。
"""
import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# レスポンスに付ける識別子。破壊的変更を入れたら上げる。
API_VERSION = "1"

DEFAULT_MAX_UPLOAD_MB = 10
# 2388x1668（iPad）や 3840x2160 のスクショは通し、展開爆弾は止める値
DEFAULT_MAX_PIXELS = 40_000_000

DEFAULT_USER_KEYS_PATH = "/app/data/api-keys.json"
DEFAULT_USER_KEY_MIN_INTERVAL_SECONDS = 15
DEFAULT_USER_KEY_DAILY_LIMIT = 200
JST = timezone(timedelta(hours=9))


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def configured_api_key():
    """設定済み運用者APIキー。未設定・空なら None。"""
    key = os.environ.get("OCR_API_KEY", "").strip()
    return key or None


def presented_api_key(headers):
    """リクエストが提示した APIキー。無ければ None。"""
    key = headers.get("X-API-Key", "").strip()
    if key:
        return key
    auth = headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def hash_key(plaintext):
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


@dataclass
class AuthResult:
    """認証結果。kind: operator / user / anonymous / invalid。"""
    kind: str
    key_id: str = None
    user_id: str = None

    @property
    def authorized(self):
        return self.kind != "invalid"

    @property
    def is_operator(self):
        return self.kind == "operator"

    @property
    def is_user(self):
        return self.kind == "user"


class RateLimitExceeded(Exception):
    """ユーザーキーのレート制限超過。retry_after 秒後に再試行可能。"""

    def __init__(self, code, retry_after):
        super().__init__(code)
        self.code = code
        self.retry_after = max(1, int(retry_after + 0.999))


class UserKeyRegistry:
    """ユーザーキーの検証・レート制限・利用記録。

    キー一覧はダッシュボードが書く api-keys.json を mtime チェックで
    読み直す（失効の即時反映）。利用記録はメモリ上で集計し、受理の
    たびに api-key-usage.json へ原子的に書き出す（ファイルは小さい
    ので毎回で十分。再起動しても1日上限と表示用カウントが残る）。
    gunicorn workers=1 前提（プロセス内状態のため）。
    """

    def __init__(self, keys_path=None, usage_path=None, clock=time.time):
        self.keys_path = Path(
            keys_path or os.environ.get(
                "OCR_USER_KEYS_PATH", DEFAULT_USER_KEYS_PATH))
        self.usage_path = Path(
            usage_path or os.environ.get("OCR_USER_KEY_USAGE_PATH")
            or self.keys_path.with_name("api-key-usage.json"))
        self._clock = clock
        self._lock = threading.Lock()
        self._keys_mtime = None
        self._keys_by_hash = {}
        self._usage = self._load_usage()
        self._in_flight = set()  # 実行中（予約済み）の key_id

    # ---- キー一覧の読み直し ----
    def _reload_keys_if_changed(self):
        try:
            mtime = self.keys_path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self._keys_mtime:
            return
        self._keys_mtime = mtime
        by_hash = {}
        if mtime is not None:
            try:
                data = json.loads(
                    self.keys_path.read_text(encoding="utf-8"))
                for key in data.get("keys") or []:
                    if key.get("hash") and key.get("id"):
                        by_hash[key["hash"]] = key
            except (OSError, ValueError, AttributeError):
                by_hash = {}
        self._keys_by_hash = by_hash

    def has_user_keys(self):
        with self._lock:
            self._reload_keys_if_changed()
            return bool(self._keys_by_hash)

    def lookup(self, plaintext):
        """平文キーに対応するレコード。無ければ None。"""
        if not plaintext:
            return None
        with self._lock:
            self._reload_keys_if_changed()
            return self._keys_by_hash.get(hash_key(plaintext))

    # ---- 利用記録 ----
    def _load_usage(self):
        try:
            data = json.loads(self.usage_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _flush_usage_locked(self):
        try:
            self.usage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.usage_path.with_name(
                f".{self.usage_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self._usage, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self.usage_path)
        except OSError:
            pass  # 記録失敗でOCR自体は止めない

    def min_interval_seconds(self):
        return max(0, _int_env(
            "OCR_USER_KEY_MIN_INTERVAL_SECONDS",
            DEFAULT_USER_KEY_MIN_INTERVAL_SECONDS))

    def daily_limit(self):
        return max(0, _int_env(
            "OCR_USER_KEY_DAILY_LIMIT", DEFAULT_USER_KEY_DAILY_LIMIT))

    def reserve(self, key_id):
        """OCR実行枠を予約する。制限超過なら RateLimitExceeded。

        受理時点で利用回数・最終利用を記録する。キュー満杯などで
        実行されなかった場合は rollback() で戻すこと。実行が終わったら
        release() を呼ぶこと（同時実行1の解除）。
        """
        now = self._clock()
        today = datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")
        with self._lock:
            if key_id in self._in_flight:
                raise RateLimitExceeded("rate_limited_concurrent", 5)
            stat = self._usage.setdefault(
                key_id, {"count": 0, "last_used_at": None, "daily": {}})
            daily = stat.setdefault("daily", {})
            # 古い日付の集計は捨てる（ファイル肥大防止）
            for day in [d for d in daily if d != today]:
                del daily[day]
            limit = self.daily_limit()
            if limit and daily.get(today, 0) >= limit:
                tomorrow = (datetime.fromtimestamp(now, JST)
                            .replace(hour=0, minute=0, second=0,
                                     microsecond=0)
                            + timedelta(days=1))
                raise RateLimitExceeded(
                    "rate_limited_daily",
                    tomorrow.timestamp() - now)
            interval = self.min_interval_seconds()
            last = stat.get("last_accepted_at")
            if interval and last is not None and now - last < interval:
                raise RateLimitExceeded(
                    "rate_limited_interval", interval - (now - last))
            self._in_flight.add(key_id)
            stat["count"] = int(stat.get("count") or 0) + 1
            daily[today] = daily.get(today, 0) + 1
            stat["last_accepted_at"] = now
            stat["last_used_at"] = datetime.fromtimestamp(
                now, timezone.utc).isoformat(timespec="seconds")
            self._flush_usage_locked()
            return _Reservation(self, key_id, today)

    def _release(self, key_id):
        with self._lock:
            self._in_flight.discard(key_id)

    def _rollback(self, key_id, today):
        with self._lock:
            self._in_flight.discard(key_id)
            stat = self._usage.get(key_id)
            if stat:
                stat["count"] = max(0, int(stat.get("count") or 0) - 1)
                daily = stat.get("daily") or {}
                if daily.get(today):
                    daily[today] -= 1
                stat["last_accepted_at"] = None
                self._flush_usage_locked()


class _Reservation:
    """reserve() の戻り値。with 文で release まで面倒を見る。"""

    def __init__(self, registry, key_id, today):
        self._registry = registry
        self._key_id = key_id
        self._today = today
        self._done = False

    def rollback(self):
        if not self._done:
            self._done = True
            self._registry._rollback(self._key_id, self._today)

    def release(self):
        if not self._done:
            self._done = True
            self._registry._release(self._key_id)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


_registry = None
_registry_lock = threading.Lock()


def default_registry():
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = UserKeyRegistry()
        return _registry


def authenticate(headers, registry=None):
    """リクエストを認証して AuthResult を返す。

    運用者キー一致 → operator、ユーザーキー一致 → user。
    どちらも無く認証必須条件（運用者キー設定済み、またはユーザーキー
    発行済み）を満たす場合 → invalid。認証不要な運用では anonymous。
    """
    registry = registry if registry is not None else default_registry()
    presented = presented_api_key(headers)
    operator_key = configured_api_key()
    if presented and operator_key and hmac.compare_digest(
            presented, operator_key):
        return AuthResult("operator")
    if presented:
        record = registry.lookup(presented)
        if record is not None:
            return AuthResult("user", key_id=record.get("id"),
                              user_id=str(record.get("user_id")))
        if presented.startswith("nlo_"):
            # 自分の名前空間のキーが見つからない＝失効済み・誤り。
            # 認証なし運用でも通さない（失効を確実に効かせる）。
            return AuthResult("invalid")
    if operator_key is not None or registry.has_user_keys():
        return AuthResult("invalid")
    return AuthResult("anonymous")


def is_authorized(headers, registry=None):
    """認証を通してよいか（従来互換の真偽値版）。"""
    return authenticate(headers, registry=registry).authorized


def priority_for(auth, headers):
    """OCR優先キュー用の優先度（'high' / 'low'）。

    高優先は運用者キーで認証され、かつ X-Nenelobo-Source: bot の
    ときだけ。ユーザーキーと匿名はヘッダーを詐称しても低優先。
    """
    if auth is not None and auth.is_operator:
        source = headers.get("X-Nenelobo-Source", "").strip().lower()
        if source == "bot":
            return "high"
    return "low"


def debug_allowed(headers, auth=None, registry=None):
    """debug 出力（注釈画像・要約）を返してよいか。

    運用者キーのときだけ許可する。OCR_ALLOW_DEBUG=1 の明示許可は
    認証なし運用（匿名）向けで、ユーザーキーでは常に不可。
    """
    if auth is None:
        auth = authenticate(headers, registry=registry)
    if auth.is_operator:
        return True
    if auth.is_user or not auth.authorized:
        return False
    return os.environ.get("OCR_ALLOW_DEBUG", "").strip() == "1"


def trace_allowed(headers, auth=None, registry=None):
    """認識チューニング用トレースを返してよいか。

    公開API・ユーザーキー・bot-mini の通常経路へ候補や切り抜き座標を
    出さないため、条件は運用者キー認証 AND サーバー側の明示有効化
    （OCR_ALLOW_TRACE=1）の両方とする。クライアントが trace=1 や
    X-Nenelobo-Source を付けるだけでは取得できない。
    """
    if os.environ.get("OCR_ALLOW_TRACE", "").strip() != "1":
        return False
    if auth is None:
        auth = authenticate(headers, registry=registry)
    return bool(auth is not None and auth.is_operator)


def max_upload_bytes():
    mb = _int_env("OCR_MAX_UPLOAD_MB", DEFAULT_MAX_UPLOAD_MB)
    return max(1, mb) * 1024 * 1024


def max_pixels():
    return max(1, _int_env("OCR_MAX_PIXELS", DEFAULT_MAX_PIXELS))


def image_too_large(shape):
    """デコード済み画像の shape（h, w, ...）がピクセル上限を超えるか。"""
    if not shape or len(shape) < 2:
        return True
    height, width = int(shape[0]), int(shape[1])
    if height <= 0 or width <= 0:
        return True
    return height * width > max_pixels()
