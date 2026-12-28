"""深夜メンテ枠（既定 03:00-06:00 JST）の「ちょっと待ってね」判定。

公開APIは同期応答のため事前表示はできない。代わりに healthz と
busy 応答、キュー待ちが長かった成功応答に maintenance_wait_message
を載せ、呼び出し側が表示できるようにする。
"""
import os
import re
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


def _time_env(env, name):
    """ "HH:MM" を0時からの分数へ。不正なら None。"""
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})", str(env.get(name, "")).strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    return hour * 60 + minute if hour <= 23 and minute <= 59 else None


def maintenance_window(env=None):
    """窓を0時からの分数で返す。HH:MM形式が *_HOUR より優先。"""
    env = os.environ if env is None else env
    start = _time_env(env, "NIGHTLY_MAINTENANCE_START")
    if start is None:
        start = _hour_env(env, "NIGHTLY_MAINTENANCE_START_HOUR", 3) * 60
    end = _time_env(env, "NIGHTLY_MAINTENANCE_END")
    if end is None:
        end = _hour_env(env, "NIGHTLY_MAINTENANCE_END_HOUR", 6) * 60
    if start >= end:
        start, end = 3 * 60, 6 * 60
    return start, end


def in_nightly_window(now=None, env=None):
    now = now or datetime.now(JST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    start, end = maintenance_window(env)
    local = now.astimezone(JST)
    return start <= local.hour * 60 + local.minute < end


def wait_message_if_needed(queue_wait_ms=None, now=None, env=None, busy=False):
    """表示すべき文面。不要なら None。"""
    if not in_nightly_window(now, env):
        return None
    if busy:
        return WAIT_MESSAGE
    if queue_wait_ms is not None and queue_wait_ms >= WAIT_MESSAGE_MIN_QUEUE_MS:
        return WAIT_MESSAGE
    return None
