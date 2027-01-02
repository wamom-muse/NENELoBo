"""labeling-app の設定・パス・共有状態。

環境変数の読み取りとデータディレクトリ作成は従来通り import 時に行う。
共有状態はすべて dict / lock で、各モジュールは同じオブジェクトを
参照して in-place で更新する（再代入はしない）。
"""
import os
import threading
from datetime import timezone, timedelta
from pathlib import Path

import label_format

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

_source_cache = {}  # name -> (mtime, source)
_tier_cache = {}    # name -> ((mtime, size), tier, reason, ocr_at)
_boxes_queue_cache = {}  # name -> (fingerprint, item) 座標キューの優先度判定
_image_size_cache = {}  # name -> (width, height) 原画像は不変

# 画像一覧キャッシュ。データはHDD上にあり全件走査が重いため、
# stale-while-revalidate で返す（古い結果を即返し、裏で更新する）。
# patches は走査中に起きた書き込みを完了時に再適用するための記録。
_list_cache = {"at": 0.0, "items": None, "dirty": False, "patches": {}}
_list_lock = threading.Lock()       # 走査の single-flight 用
_list_refreshing = threading.Lock()  # 裏更新が走っている間だけ掴む
LIST_CACHE_TTL = float(os.environ.get("LABELING_LIST_CACHE_TTL", "30"))

# ファイル内容キャッシュ（mtime+size が変わるまで再読込しない）
_hash_cache_file = {"key": None, "name_hash": {}}
# 貢献ランキングは監査ログの増分集計。初回だけ全読みし、以降は
# 前回読んだ位置から追記分だけを読むので、保存直後や残量表示の
# 更新タイミングで再取得しても全件集計にはならない。
_ranking_cache = {
    "key": None,
    "result": None,
    "checked_at": 0.0,
    "offset": 0,
    "per_user": {},
    "file_id": None,
}
_ranking_lock = threading.Lock()
_titles_cache = {"key": None, "result": None}

_thumb_lock = threading.Lock()
# リサイズ生成はHDD+CPU競合を避けるため同時2件まで。
# 同じ画像への同時生成は名前別ロックで1件に寄せる。
_thumb_semaphore = threading.BoundedSemaphore(2)
_thumb_inflight = {}  # (dir, name) -> Lock
_evaluate_cache = {"key": None, "result": None, "checked_at": 0.0}
# 精度表示も補助表示なので1時間キャッシュ。最新が要るときは
# リプレイ再計測ボタンが逃げ道になる
EVALUATE_CACHE_TTL = float(os.environ.get("LABELING_EVALUATE_CACHE_TTL", "3600"))
_promote_state = {}
