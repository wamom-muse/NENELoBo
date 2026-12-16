"""OCR 処理の優先キュー（同時実行数の上限付き）。

bot コンテナ由来のリクエストを優先し、bot-mini / API 経由
（dashboard・labeling-app 等）は後回しにするためのゲート。

- 同時実行数は max_concurrent まで（OCR は CPU とメモリを食うため）。
- 待ち行列が max_waiting を超えたら QueueFull で即座に断る
  （呼び出し側は 503「混雑中」を返す）。
- 低優先でも aging_seconds 以上待てば高優先と同格に昇格し、
  昇格後は到着順で処理される（飢餓防止）。高優先同士・
  低優先同士も到着順（FIFO）。
- wait_timeout_seconds 以上待たされたら QueueTimeout で断る
  （クライアント側タイムアウトや gunicorn の worker timeout より
  先に、きれいにエラーを返すため）。

gunicorn は本番で workers=1 / threads=4（docker-compose.prod.yml と
gunicorn_conf.py）。このゲートはプロセス内状態なので、worker を
増やすとキューが worker ごとに分かれる点に注意（その場合は
max_concurrent も worker 数分だけ実質増える）。
"""
import threading
import time
from contextlib import contextmanager


class QueueFull(Exception):
    """待ち行列が上限に達している。"""


class QueueTimeout(Exception):
    """待ち時間の上限を超えた。"""


class PriorityGate:
    def __init__(self, max_concurrent=2, max_waiting=20,
                 aging_seconds=60.0, wait_timeout_seconds=110.0,
                 clock=time.monotonic):
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_waiting = max(0, int(max_waiting))
        self.aging_seconds = float(aging_seconds)
        self.wait_timeout_seconds = float(wait_timeout_seconds)
        self._clock = clock
        self._cond = threading.Condition()
        self._running = 0
        self._seq = 0
        # 待機中チケット: {"seq", "priority" (0=高, 1=低), "enqueued_at"}
        self._waiting = []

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

    @contextmanager
    def acquire(self, priority):
        """priority は 'high'（bot 由来）か 'low'（それ以外）。

        実行枠が空くまでブロックし、with ブロックを抜けたら枠を返す。
        """
        prio = 0 if priority == "high" else 1
        with self._cond:
            if self._running < self.max_concurrent and not self._waiting:
                self._running += 1
                ticket = None
            else:
                if len(self._waiting) >= self.max_waiting:
                    raise QueueFull("OCR queue is full")
                self._seq += 1
                ticket = {
                    "seq": self._seq,
                    "priority": prio,
                    "enqueued_at": self._clock(),
                }
                self._waiting.append(ticket)
                deadline = ticket["enqueued_at"] + self.wait_timeout_seconds
                try:
                    while True:
                        now = self._clock()
                        if (self._running < self.max_concurrent
                                and self._is_next(ticket, now)):
                            break
                        remaining = deadline - now
                        if remaining <= 0:
                            raise QueueTimeout("OCR queue wait timed out")
                        # aging の昇格タイミングでも再判定できるよう、
                        # 長くても1秒ごとに起きる
                        self._cond.wait(timeout=min(remaining, 1.0))
                except BaseException:
                    if ticket in self._waiting:
                        self._waiting.remove(ticket)
                    self._cond.notify_all()
                    raise
                self._waiting.remove(ticket)
                self._running += 1
        try:
            yield
        finally:
            with self._cond:
                self._running -= 1
                self._cond.notify_all()

    def stats(self):
        with self._cond:
            return {
                "running": self._running,
                "waiting_high": sum(
                    1 for t in self._waiting if t["priority"] == 0),
                "waiting_low": sum(
                    1 for t in self._waiting if t["priority"] != 0),
                "max_concurrent": self.max_concurrent,
                "max_waiting": self.max_waiting,
            }
