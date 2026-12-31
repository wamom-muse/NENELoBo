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
_tier_cache = {}    # name -> (mtime, size, tier, reason)
_boxes_queue_cache = {}  # name -> (stamp, item) 座標キューの優先度判定

_list_cache = {"at": 0.0, "items": None}
_thumb_lock = threading.Lock()
_evaluate_cache = {"key": None, "result": None}
_promote_state = {}
