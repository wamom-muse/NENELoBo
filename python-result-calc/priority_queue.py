"""OCR 処理の優先キュー（同時実行数の上限付き）。

bot コンテナ由来のリクエストを優先し、bot-mini / API 経由
（dashboard・labeling-app 等）は後回しにするためのゲート。

- 同時実行数は現在の上限まで（OCR は CPU とメモリを食うため）。
- 待ち行列が max_waiting を超えたら QueueFull で即座に断る
  （呼び出し側は 503「混雑中」を返す）。
- 低優先でも aging_seconds 以上待てば高優先と同格に昇格し、
  昇格後は到着順で処理される（飢餓防止）。高優先同士・
  低優先同士も到着順（FIFO）。
- wait_timeout_seconds 以上待たされたら QueueTimeout で断る
  （クライアント側タイムアウトや gunicorn の worker timeout より
  先に、きれいにエラーを返すため）。

同時実行数の自動調整（adaptive=True のとき）:
2026-12-17 の実測（Ryzen 3 4300G、4コア8スレッド）では、ソロ8枚を
同時2で処理して39秒（1枚約10秒）、CPU使用率65〜90%でほぼ飽和
していた。つまり同時2が適正で、増やしても全体はほぼ速くならない。
自動調整の狙いは「増やす」より「他サービスが忙しいときに1へ
減らしてサーバー全体を圧迫しない」こと。範囲は既定1〜3、初期2。

主信号は OCR 処理時間。ソロ（約10秒）と5人マルチ（約23秒）で
素の処理時間が大きく違うため、呼び出し側が報告する人数
（work_units）で正規化する: 正規化時間 = 処理時間 / 人数**0.6。
実測値ではソロ 10/1=10、マルチ 23/5**0.6≒8.8 とほぼ揃う。
単独実行時の正規化時間の移動平均を基準（baseline）とし、
直近の正規化時間 / baseline を stretch と呼ぶ。

- stretch の移動平均が 1.6 を超えたら上限を1下げる
  （同時実行や他サービスの負荷で処理が伸びている）。
- stretch が 1.2 未満で、かつ待ち行列があった（需要がある）
  状態が2回続いたら上限を1上げる。
- 評価は4件完了ごと、変更の最小間隔は30秒。1.2〜1.6 の
  帯では何もしない（ヒステリシスで振動を防ぐ）。
- 上限を下げても実行中のものは止めない。新規開始を待たせるだけ。

安全弁として、メモリ空き（/proc/meminfo の MemAvailable）が
閾値を下回ったら上限を最小値へ強制し、閾値の1.5倍を超えて
回復するまで戻さない。

gunicorn は本番で workers=1 / threads=4（docker-compose.prod.yml と
gunicorn_conf.py）。このゲートはプロセス内状態なので、worker を
増やすとキューが worker ごとに分かれる点に注意（その場合は
上限も worker 数分だけ実質増える）。
"""
import threading
import time
from contextlib import contextmanager


class QueueFull(Exception):
    """待ち行列が上限に達している。"""


class QueueTimeout(Exception):
    """待ち時間の上限を超えた。"""


def _read_mem_available_mb():
    """MemAvailable を MB で返す。読めなければ None。"""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


class _Slot:
    """実行枠。呼び出し側は処理した人数を report_work で伝える。"""

    def __init__(self):
        self.work_units = 1.0
        # 計測用。実行枠を待った秒数（即時開始なら0）。
        self.wait_seconds = 0.0

    def report_work(self, units):
        try:
            units = float(units)
        except (TypeError, ValueError):
            return
        if units > 0:
            self.work_units = units


class PriorityGate:
    def __init__(self, max_concurrent=2, max_waiting=20,
                 aging_seconds=60.0, wait_timeout_seconds=110.0,
                 clock=time.monotonic,
                 adaptive=False, min_concurrent=1,
                 initial_concurrent=None,
                 mem_available_min_mb=0, mem_reader=None,
                 adjust_every=4, min_adjust_interval=30.0,
                 stretch_down=1.6, stretch_up=1.2):
        self.max_concurrent = max(1, int(max_concurrent))
        self.min_concurrent = max(
            1, min(int(min_concurrent), self.max_concurrent))
        if initial_concurrent is None:
            initial_concurrent = self.max_concurrent
        self._limit = max(self.min_concurrent,
                          min(int(initial_concurrent),
                              self.max_concurrent))
        self.adaptive = bool(adaptive)
        self.max_waiting = max(0, int(max_waiting))
        self.aging_seconds = float(aging_seconds)
        self.wait_timeout_seconds = float(wait_timeout_seconds)
        self._clock = clock
        self._cond = threading.Condition()
        self._running = 0
        self._seq = 0
        # 待機中チケット: {"seq", "priority" (0=高, 1=低), "enqueued_at"}
        self._waiting = []
        # 実行中ジョブ: id -> {"started_at", "max_running", "slot"}
        self._active = {}
        # --- 自動調整の状態 ---
        self._mem_available_min_mb = max(0, int(mem_available_min_mb))
        self._mem_reader = mem_reader or _read_mem_available_mb
        self._mem_available_mb = None
        self._mem_checked_at = None
        self._memory_forced = False
        self._adjust_every = max(1, int(adjust_every))
        self._min_adjust_interval = float(min_adjust_interval)
        self._stretch_down = float(stretch_down)
        self._stretch_up = float(stretch_up)
        self._baseline_seconds = None   # 単独実行時の正規化時間 EMA
        self._recent_seconds = None     # 直近の正規化時間 EMA
        self._stretch_ema = None
        self._completions_since_eval = 0
        self._waiting_peak_since_eval = 0
        self._good_streak = 0
        self._last_change_at = None
        self._completed_total = 0

    # --- 上限・メモリ安全弁 ---

    def _refresh_memory_locked(self, now):
        """メモリ空きを（5秒キャッシュで）読み、強制フラグを更新する。"""
        if self._mem_available_min_mb <= 0:
            return
        if (self._mem_checked_at is not None
                and now - self._mem_checked_at < 5.0):
            return
        self._mem_checked_at = now
        avail = self._mem_reader()
        if avail is None:
            return
        self._mem_available_mb = avail
        if avail < self._mem_available_min_mb:
            self._memory_forced = True
        elif avail > self._mem_available_min_mb * 1.5:
            self._memory_forced = False

    def _effective_limit_locked(self, now):
        self._refresh_memory_locked(now)
        if self._memory_forced:
            return self.min_concurrent
        return self._limit

    # --- 自動調整 ---

    def _record_completion_locked(self, duration, work_units,
                                  max_running, now):
        """完了1件を記録し、条件が揃えば上限を調整する。"""
        self._completed_total += 1
        if duration <= 0:
            return
        normalized = duration / (max(1.0, work_units) ** 0.6)
        if self._recent_seconds is None:
            self._recent_seconds = normalized
        else:
            self._recent_seconds += 0.35 * (
                normalized - self._recent_seconds)
        if self._baseline_seconds is None:
            self._baseline_seconds = normalized
            stretch = 1.0
        else:
            stretch = normalized / self._baseline_seconds
            # 基準は単独実行で、かつ極端に遅くないときだけ追随させる。
            # 他サービスが重いときの遅い単独実行で基準が上がると、
            # stretch が下がって「余裕あり」と誤判定するため。
            if max_running <= 1 and stretch < 1.3:
                self._baseline_seconds += 0.15 * (
                    normalized - self._baseline_seconds)
        if self._stretch_ema is None:
            self._stretch_ema = stretch
        else:
            self._stretch_ema += 0.35 * (stretch - self._stretch_ema)
        if not self.adaptive:
            return
        self._completions_since_eval += 1
        if self._completions_since_eval < self._adjust_every:
            return
        if (self._last_change_at is not None
                and now - self._last_change_at
                < self._min_adjust_interval):
            return  # 間隔が空くまで評価を先送り（件数は溜めたまま）
        demand = (self._waiting_peak_since_eval > 0
                  or len(self._waiting) > 0)
        self._completions_since_eval = 0
        self._waiting_peak_since_eval = 0
        if (self._stretch_ema > self._stretch_down
                and self._limit > self.min_concurrent):
            self._limit -= 1
            self._last_change_at = now
            self._good_streak = 0
        elif (self._stretch_ema < self._stretch_up
                and demand
                and self._limit < self.max_concurrent):
            self._good_streak += 1
            if self._good_streak >= 2:
                self._limit += 1
                self._last_change_at = now
                self._good_streak = 0
        elif self._stretch_ema >= self._stretch_up:
            self._good_streak = 0

    # --- 優先キュー本体 ---

    def _effective_priority(self, ticket, now):
        if ticket["priority"] == 0:
            return 0
        if now - ticket["enqueued_at"] >= self.aging_seconds:
            return 0  # aging で高優先と同格に昇格
        return 1

    def _is_next(self, ticket, now):
        """ticket が次に実行すべき先頭かどうか。"""
        my_key = (self._effective_priority(ticket, now), ticket["seq"])
        for other in self._waiting:
            if other is ticket:
                continue
            other_key = (self._effective_priority(other, now), other["seq"])
            if other_key < my_key:
                return False
        return True

    def _start_locked(self, slot, now):
        self._running += 1
        for job in self._active.values():
            job["max_running"] = max(job["max_running"], self._running)
        self._active[id(slot)] = {
            "started_at": now,
            "max_running": self._running,
            "slot": slot,
        }

    @contextmanager
    def acquire(self, priority):
        """priority は 'high'（bot 由来）か 'low'（それ以外）。

        実行枠が空くまでブロックし、with ブロックを抜けたら枠を返す。
        with ... as slot: slot.report_work(人数) で処理量を伝えると
        自動調整の正規化に使われる（伝えなければ1人分として扱う）。
        """
        prio = 0 if priority == "high" else 1
        slot = _Slot()
        with self._cond:
            now = self._clock()
            if (self._running < self._effective_limit_locked(now)
                    and not self._waiting):
                slot.wait_seconds = 0.0
                self._start_locked(slot, now)
                ticket = None
            else:
                if len(self._waiting) >= self.max_waiting:
                    raise QueueFull("OCR queue is full")
                self._seq += 1
                ticket = {
                    "seq": self._seq,
                    "priority": prio,
                    "enqueued_at": now,
                }
                self._waiting.append(ticket)
                self._waiting_peak_since_eval = max(
                    self._waiting_peak_since_eval, len(self._waiting))
                deadline = ticket["enqueued_at"] + self.wait_timeout_seconds
                try:
                    while True:
                        now = self._clock()
                        if (self._running
                                < self._effective_limit_locked(now)
                                and self._is_next(ticket, now)):
                            break
                        remaining = deadline - now
                        if remaining <= 0:
                            raise QueueTimeout("OCR queue wait timed out")
                        # aging の昇格やメモリ回復でも再判定できるよう、
                        # 長くても1秒ごとに起きる
                        self._cond.wait(timeout=min(remaining, 1.0))
                except BaseException:
                    if ticket in self._waiting:
                        self._waiting.remove(ticket)
                    self._cond.notify_all()
                    raise
                self._waiting.remove(ticket)
                slot.wait_seconds = max(
                    0.0, now - ticket["enqueued_at"])
                self._start_locked(slot, now)
        try:
            yield slot
        finally:
            with self._cond:
                now = self._clock()
                job = self._active.pop(id(slot), None)
                self._running -= 1
                if job is not None:
                    self._record_completion_locked(
                        duration=now - job["started_at"],
                        work_units=slot.work_units,
                        max_running=job["max_running"],
                        now=now,
                    )
                self._cond.notify_all()

    def stats(self):
        with self._cond:
            now = self._clock()
            effective = self._effective_limit_locked(now)
            return {
                "running": self._running,
                "waiting_high": sum(
                    1 for t in self._waiting if t["priority"] == 0),
                "waiting_low": sum(
                    1 for t in self._waiting if t["priority"] != 0),
                # 既存フィールド。意味は「現在の同時実行上限」
                "max_concurrent": effective,
                "max_waiting": self.max_waiting,
                "adaptive": {
                    "enabled": self.adaptive,
                    "limit": self._limit,
                    "effective_limit": effective,
                    "min_concurrent": self.min_concurrent,
                    "limit_max": self.max_concurrent,
                    "baseline_seconds": (
                        round(self._baseline_seconds, 2)
                        if self._baseline_seconds is not None else None),
                    "recent_seconds": (
                        round(self._recent_seconds, 2)
                        if self._recent_seconds is not None else None),
                    "stretch": (
                        round(self._stretch_ema, 2)
                        if self._stretch_ema is not None else None),
                    "memory_forced": self._memory_forced,
                    "mem_available_mb": self._mem_available_mb,
                    "completed_total": self._completed_total,
                },
            }
