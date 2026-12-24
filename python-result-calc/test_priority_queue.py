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


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_adaptive_gate(clock, mem_mb=20000, **kwargs):
    params = dict(
        max_concurrent=3, min_concurrent=1, initial_concurrent=2,
        max_waiting=20, aging_seconds=3600, wait_timeout_seconds=10000,
        clock=clock, adaptive=True,
        mem_available_min_mb=2048, mem_reader=lambda: mem_mb,
    )
    params.update(kwargs)
    return PriorityGate(**params)


def run_job(gate, clock, duration, work_units=1):
    with gate.acquire("high") as slot:
        slot.report_work(work_units)
        clock.advance(duration)


class TestAdaptiveConcurrency(unittest.TestCase):
    def test_slow_jobs_lower_limit_to_one(self):
        clock = FakeClock()
        gate = make_adaptive_gate(clock)
        # 単独実行で基準を作る（正規化10秒）
        run_job(gate, clock, 10)
        self.assertEqual(gate.stats()["adaptive"]["limit"], 2)
        # 処理が2倍に伸びた状態が続くと 2 -> 1 に下がる
        for _ in range(8):
            clock.advance(31)  # 変更間隔を空ける
            run_job(gate, clock, 20)
        self.assertEqual(gate.stats()["adaptive"]["limit"], 1)
        self.assertEqual(gate.stats()["max_concurrent"], 1)

    def test_fast_jobs_with_demand_raise_limit(self):
        clock = FakeClock()
        gate = make_adaptive_gate(clock, initial_concurrent=1)
        run_job(gate, clock, 10)  # 基準
        # 需要（待ち行列）がある状態を模す
        gate._waiting_peak_since_eval = 3
        for _ in range(16):
            clock.advance(31)
            gate._waiting_peak_since_eval = max(
                gate._waiting_peak_since_eval, 1)
            run_job(gate, clock, 10)
        self.assertEqual(gate.stats()["adaptive"]["limit"], 3)

    def test_no_demand_no_raise(self):
        clock = FakeClock()
        gate = make_adaptive_gate(clock, initial_concurrent=1)
        for _ in range(16):
            clock.advance(31)
            run_job(gate, clock, 10)
        self.assertEqual(gate.stats()["adaptive"]["limit"], 1)

    def test_multiplayer_normalized_not_slow(self):
        clock = FakeClock()
        gate = make_adaptive_gate(clock)
        run_job(gate, clock, 10)  # ソロ基準10秒
        # 5人マルチ23秒は正規化すると約8.8秒で「遅い」扱いにならない
        for _ in range(12):
            clock.advance(31)
            run_job(gate, clock, 23, work_units=5)
        self.assertEqual(gate.stats()["adaptive"]["limit"], 2)

    def test_memory_pressure_forces_minimum(self):
        clock = FakeClock()
        mem = {"mb": 20000}
        gate = make_adaptive_gate(
            clock, mem_reader=lambda: mem["mb"])
        self.assertEqual(gate.stats()["max_concurrent"], 2)
        mem["mb"] = 1000  # 閾値2048を下回る
        clock.advance(6)  # メモリ読み取りキャッシュを切らす
        stats = gate.stats()
        self.assertEqual(stats["max_concurrent"], 1)
        self.assertTrue(stats["adaptive"]["memory_forced"])
        # 閾値超えでも1.5倍までは戻らない（ヒステリシス）
        mem["mb"] = 2500
        clock.advance(6)
        self.assertEqual(gate.stats()["max_concurrent"], 1)
        mem["mb"] = 20000
        clock.advance(6)
        self.assertEqual(gate.stats()["max_concurrent"], 2)

    def test_adaptive_off_is_fixed(self):
        clock = FakeClock()
        gate = make_adaptive_gate(clock, adaptive=False,
                                  initial_concurrent=3)
        run_job(gate, clock, 10)
        for _ in range(12):
            clock.advance(31)
            run_job(gate, clock, 30)
        self.assertEqual(gate.stats()["max_concurrent"], 3)
        self.assertFalse(gate.stats()["adaptive"]["enabled"])

    def test_stats_shape(self):
        clock = FakeClock()
        gate = make_adaptive_gate(clock)
        run_job(gate, clock, 10)
        stats = gate.stats()
        for key in ("running", "waiting_high", "waiting_low",
                    "max_concurrent", "max_waiting"):
            self.assertIn(key, stats)
        adaptive = stats["adaptive"]
        self.assertEqual(adaptive["limit"], 2)
        self.assertEqual(adaptive["min_concurrent"], 1)
        self.assertEqual(adaptive["limit_max"], 3)
        self.assertAlmostEqual(adaptive["baseline_seconds"], 10.0)
        self.assertIsNotNone(adaptive["recent_seconds"])
        self.assertIsNotNone(adaptive["stretch"])


class TestSlotWaitSeconds(unittest.TestCase):
    def test_immediate_and_queued_wait(self):
        gate = PriorityGate(max_concurrent=1, max_waiting=10)
        waits = {}
        release = threading.Event()
        entered = threading.Event()

        def holder():
            with gate.acquire("high") as slot:
                waits["first"] = slot.wait_seconds
                entered.set()
                release.wait(timeout=5)

        def waiter():
            with gate.acquire("low") as slot:
                waits["second"] = slot.wait_seconds

        t1 = threading.Thread(target=holder)
        t2 = threading.Thread(target=waiter)
        t1.start()
        entered.wait(timeout=5)
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(waits["first"], 0.0)
        self.assertGreaterEqual(waits["second"], 0.04)


if __name__ == "__main__":
    unittest.main()
