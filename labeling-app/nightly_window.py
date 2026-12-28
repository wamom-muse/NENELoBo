"""深夜枠（既定03:00-06:00 JST）継続開発の判定ロジック。

検証・チューニングを投稿の少ない深夜枠で回すための純粋関数群。
本番優先が絶対条件で、本番キューに待ちが出たら検証は止める。
個人情報は扱わない（時刻とキュー件数だけ）。

窓は NIGHTLY_MAINTENANCE_START / _END（"HH:MM"）で分精度に
変えられ、既存の *_START_HOUR / *_END_HOUR より優先する。
bot・bot-mini・python-result-calc の窓判定と揃える。
"""
import os
import re
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
WINDOW_START_HOUR = 3
WINDOW_END_HOUR = 6
# 300件1394秒の実測から。1件平均秒。
SECONDS_PER_ITEM = 1394 / 300

WAIT_MESSAGE = "ちょっと待ってね、深夜メンテ中だよ。少ししたら結果を返すね。"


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
        start = _hour_env(
            env, "NIGHTLY_MAINTENANCE_START_HOUR",
            WINDOW_START_HOUR) * 60
    end = _time_env(env, "NIGHTLY_MAINTENANCE_END")
    if end is None:
        end = _hour_env(
            env, "NIGHTLY_MAINTENANCE_END_HOUR", WINDOW_END_HOUR) * 60
    if start >= end:
        start, end = WINDOW_START_HOUR * 60, WINDOW_END_HOUR * 60
    return start, end


def in_nightly_window(now=None, env=None):
    """深夜枠（既定 JST 03:00 <= now < 06:00）なら True。"""
    now = now or datetime.now(JST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    start, end = maintenance_window(env)
    local = now.astimezone(JST)
    return start <= local.hour * 60 + local.minute < end


def queue_waiting(healthz):
    """healthz応答から本番キューの待ち件数を取り出す。不明なら None。"""
    try:
        queue = healthz["queue"]
        return int(queue["waiting_high"]) + int(queue["waiting_low"])
    except (KeyError, TypeError, ValueError):
        return None


def should_run_verification(now=None, healthz=None, env=None):
    """検証を始めてよいか。(可否, 理由) を返す。

    - 深夜枠の外では始めない
    - 本番キューに待ちがあれば始めない（本番優先）
    - キュー状態が読めなければ始めない（安全側）
    """
    if not in_nightly_window(now, env):
        return False, "深夜枠の外"
    waiting = queue_waiting(healthz) if healthz is not None else None
    if waiting is None:
        return False, "本番キュー状態が読めない"
    if waiting > 0:
        return False, f"本番キューに待ち{waiting}件"
    return True, "深夜枠かつ本番キュー空き"


def should_abort_verification(healthz):
    """実行中の検証を打ち切るべきか。本番に待ちが出たら即打ち切り。"""
    waiting = queue_waiting(healthz) if healthz is not None else None
    if waiting is None:
        return True, "本番キュー状態が読めない"
    if waiting > 0:
        return True, f"本番キューに待ち{waiting}件"
    return False, "本番キュー空き"


def estimate_seconds(count, concurrency=1):
    """評価セット全件の所要時間見積もり（秒）。"""
    if count < 0 or concurrency < 1:
        raise ValueError("count>=0, concurrency>=1")
    return count * SECONDS_PER_ITEM / concurrency


def fits_in_window(count, concurrency=1, window_hours=3):
    """見積もりが深夜枠に収まるか。"""
    return estimate_seconds(count, concurrency) <= window_hours * 3600
