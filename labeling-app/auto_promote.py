"""バックフィル自動昇格スレッド。"""
import os
import threading
import time
from pathlib import Path

import promote_backfill
from state import DISCARDED_DIR, IMAGES_DIR, MEDIUM_DIR, THUMBS_DIR, _promote_state
from store import _cached_list_images, _mark_list_dirty, load_not_result
from views import _queue_tier_cached, _resized_path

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
        _mark_list_dirty()
    # キュー先頭（tier順・OCRした古い順）の中サイズとサムネイルを
    # 先に作っておく。昇格した分ではなく、次に表示される順に合わせる
    for name in _queue_head_names(20):
        _resized_path(name, MEDIUM_DIR, 1440, 82)
        _resized_path(name, THUMBS_DIR, 320, 70)
    if selected:
        _mark_list_dirty()
    return len(selected)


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
        tier, _reason, ocr_at = _queue_tier_cached(item["name"], item.get("ocr_at"))
        rows.append((tier, ocr_at if ocr_at is not None else float("inf"),
                     item["name"]))
    rows.sort()
    return [name for _tier, _at, name in rows[:limit]]


def _auto_promote_loop(interval, logger):
    while True:
        time.sleep(interval)
        try:
            promoted = _auto_promote_once()
            if promoted:
                logger.info("auto-promoted %d backfill images", promoted)
        except Exception:
            logger.exception("auto-promote failed")


def _start_auto_promote(logger):
    try:
        interval = int(os.environ.get("LABELING_AUTO_PROMOTE_SECONDS", "60"))
    except ValueError:
        interval = 60
    if interval <= 0:
        return None
    if not any(Path(s).is_dir() for s in promote_backfill.DEFAULT_SOURCES):
        return None
    thread = threading.Thread(
        target=_auto_promote_loop, args=(interval, logger), daemon=True,
        name="labeling-auto-promote")
    thread.start()
    return thread
