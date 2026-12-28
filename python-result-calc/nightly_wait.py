"""深夜メンテ枠（既定 03:00-06:00 JST）の「ちょっと待ってね」判定。

公開APIは同期応答のため事前表示はできない。代わりに healthz と
busy 応答、キュー待ちが長かった成功応答に maintenance_wait_message
を載せ、呼び出し側が表示できるようにする。
"""
import os
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
WAIT_MESSAGE = "ちょっと待ってね、深夜メンテ中だよ。少ししたら結果を返すね。"
# 成功応答に載せるキュー待ちの下限（ms）。通常の短い待ちでは出さない。
WAIT_MESSAGE_MIN_QUEUE_MS = 3000


def _hour_env(env, name, fallback):
    try:
        value = int(env.get(name, ""))
    except (TypeError, ValueError):
        return fallback
    return value if 0 <= value <= 23 else fallback


def maintenance_window(env=None):
    env = os.environ if env is None else env
    start = _hour_env(env, "NIGHTLY_MAINTENANCE_START_HOUR", 3)
    end = _hour_env(env, "NIGHTLY_MAINTENANCE_END_HOUR", 6)
    if start >= end:
        start, end = 3, 6
    return start, end


def in_nightly_window(now=None, env=None):
    now = now or datetime.now(JST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    start, end = maintenance_window(env)
    return start <= now.astimezone(JST).hour < end


def wait_message_if_needed(queue_wait_ms=None, now=None, env=None, busy=False):
    """表示すべき文面。不要なら None。"""
    if not in_nightly_window(now, env):
        return None
    if busy:
        return WAIT_MESSAGE
    if queue_wait_ms is not None and queue_wait_ms >= WAIT_MESSAGE_MIN_QUEUE_MS:
        return WAIT_MESSAGE
    return None
