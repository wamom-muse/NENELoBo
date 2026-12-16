"""優先キュー（priority_queue.PriorityGate）のテスト。"""
import threading
import time
import unittest

from priority_queue import PriorityGate, QueueFull, QueueTimeout


def run_order(gate, jobs):
    """jobs: [(name, priority)] を順に投入し、実行開始順を返す。

    最初の1件が実行枠を握っている間に残りを並べ、解放してから
    どの順で実行されるかを見る。
    """
    started = []
    release_first = threading.Event()
    lock = threading.Lock()

    def worker(name, priority, hold=False):
        with gate.acquire(priority):
            with lock:
                started.append(name)
            if hold:
                release_first.wait(timeout=5)

    first_name, first_prio = jobs[0]
    threads = [threading.Thread(
        target=worker, args=(first_name, first_prio, True))]
    threads[0].start()
    # 1件目が枠を取ったことを確認してから残りを投入する
    deadline = time.time() + 5
    while not started and time.time() < deadline:
        time.sleep(0.005)
    for name, priority in jobs[1:]:
        t = threading.Thread(target=worker, args=(name, priority))
        t.start()
        threads.append(t)
        time.sleep(0.02)  # 到着順を確定させる
    release_first.set()
    for t in threads:
        t.join(timeout=5)
    return started


class TestPriorityGate(unittest.TestCase):
    def test_high_priority_runs_before_low(self):
        gate = PriorityGate(max_concurrent=1, max_waiting=10,
                            aging_seconds=3600)
        order = run_order(gate, [
            ("first", "low"),
            ("low1", "low"),
            ("high1", "high"),
            ("low2", "low"),
            ("high2", "high"),
        ])
        self.assertEqual(
            order, ["first", "high1", "high2", "low1", "low2"])

    def test_fifo_within_same_priority(self):
        gate = PriorityGate(max_concurrent=1, max_waiting=10,
                            aging_seconds=3600)
        order = run_order(gate, [
            ("first", "high"),
            ("a", "low"),
            ("b", "low"),
            ("c", "low"),
        ])
        self.assertEqual(order, ["first", "a", "b", "c"])

    def test_aging_promotes_old_low(self):
        # aging 0.05秒: 先に並んだ low は、後から来た high より先に実行される
        gate = PriorityGate(max_concurrent=1, max_waiting=10,
                            aging_seconds=0.05)
        started = []
        release = threading.Event()

        def worker(name, priority, hold=False):
            with gate.acquire(priority):
                started.append(name)
                if hold:
                    release.wait(timeout=5)

        threads = [threading.Thread(target=worker, args=("first", "high", True))]
        threads[0].start()
        while not started:
            time.sleep(0.005)
        t_low = threading.Thread(target=worker, args=("old-low", "low"))
        t_low.start()
        time.sleep(0.15)  # low が aging で昇格するまで待つ
        t_high = threading.Thread(target=worker, args=("new-high", "high"))
        t_high.start()
        time.sleep(0.05)
        release.set()
        for t in threads + [t_low, t_high]:
            t.join(timeout=5)
        self.assertEqual(started, ["first", "old-low", "new-high"])

    def test_queue_full_raises(self):
        gate = PriorityGate(max_concurrent=1, max_waiting=1,
                            aging_seconds=3600)
        release = threading.Event()
        entered = threading.Event()

        def holder():
            with gate.acquire("high"):
                entered.set()
                release.wait(timeout=5)

        def waiter():
            with gate.acquire("low"):
                pass

        t1 = threading.Thread(target=holder)
        t1.start()
        entered.wait(timeout=5)
        t2 = threading.Thread(target=waiter)
        t2.start()
        time.sleep(0.05)  # t2 が待ち行列に入る
        with self.assertRaises(QueueFull):
            with gate.acquire("low"):
                pass
        # 高優先でも、待ち行列が満杯なら断る（無制限に積まない）
        with self.assertRaises(QueueFull):
            with gate.acquire("high"):
                pass
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

    def test_wait_timeout_raises(self):
        gate = PriorityGate(max_concurrent=1, max_waiting=10,
                            aging_seconds=3600, wait_timeout_seconds=0.1)
        release = threading.Event()
        entered = threading.Event()

        def holder():
            with gate.acquire("high"):
                entered.set()
                release.wait(timeout=5)

        t = threading.Thread(target=holder)
        t.start()
        entered.wait(timeout=5)
        with self.assertRaises(QueueTimeout):
            with gate.acquire("low"):
                pass
        release.set()
        t.join(timeout=5)
        # タイムアウトしたチケットが残っていない
        self.assertEqual(gate.stats()["waiting_low"], 0)

    def test_concurrent_limit_and_stats(self):
        gate = PriorityGate(max_concurrent=2, max_waiting=10)
        with gate.acquire("high"):
            with gate.acquire("low"):
                stats = gate.stats()
                self.assertEqual(stats["running"], 2)
                self.assertEqual(stats["max_concurrent"], 2)
        self.assertEqual(gate.stats()["running"], 0)

    def test_unknown_priority_is_low(self):
        gate = PriorityGate(max_concurrent=1, max_waiting=10,
                            aging_seconds=3600)
        order = run_order(gate, [
            ("first", "high"),
            ("api", "dashboard"),
            ("bot", "high"),
        ])
        self.assertEqual(order, ["first", "bot", "api"])


if __name__ == "__main__":
    unittest.main()
