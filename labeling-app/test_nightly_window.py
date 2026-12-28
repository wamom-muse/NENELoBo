import unittest
from datetime import datetime, timedelta, timezone

from nightly_window import (
    JST,
    WAIT_MESSAGE,
    estimate_seconds,
    fits_in_window,
    in_nightly_window,
    should_abort_verification,
    should_run_verification,
)

EMPTY = {"queue": {"waiting_high": 0, "waiting_low": 0}}
BUSY = {"queue": {"waiting_high": 1, "waiting_low": 0}}


def at(hour, minute=0):
    return datetime(2026, 12, 29, hour, minute, tzinfo=JST)


class NightlyWindowTest(unittest.TestCase):
    def test_window_bounds(self):
        self.assertFalse(in_nightly_window(at(2, 59)))
        self.assertTrue(in_nightly_window(at(3, 0)))
        self.assertTrue(in_nightly_window(at(5, 59)))
        self.assertFalse(in_nightly_window(at(6, 0)))
        self.assertFalse(in_nightly_window(at(15, 0)))

    def test_window_minute_precision_env(self):
        env = {
            "NIGHTLY_MAINTENANCE_START": "03:00",
            "NIGHTLY_MAINTENANCE_END": "06:30",
        }
        self.assertFalse(in_nightly_window(at(2, 59), env))
        self.assertTrue(in_nightly_window(at(3, 0), env))
        self.assertTrue(in_nightly_window(at(6, 29), env))
        self.assertFalse(in_nightly_window(at(6, 30), env))
        # HH:MM が *_HOUR より優先する。
        env2 = dict(env, NIGHTLY_MAINTENANCE_START_HOUR="0",
                    NIGHTLY_MAINTENANCE_END_HOUR="6")
        self.assertFalse(in_nightly_window(at(0, 30), env2))
        self.assertTrue(in_nightly_window(at(6, 15), env2))
        # 不正な HH:MM は *_HOUR / 既定へ落ちる。
        env3 = {"NIGHTLY_MAINTENANCE_END": "25:99"}
        self.assertTrue(in_nightly_window(at(5, 59), env3))
        self.assertFalse(in_nightly_window(at(6, 0), env3))

    def test_window_from_utc(self):
        # 18:30 UTC = 03:30 JST
        utc = datetime(2026, 12, 28, 18, 30, tzinfo=timezone.utc)
        self.assertTrue(in_nightly_window(utc))

    def test_run_requires_empty_queue(self):
        self.assertTrue(should_run_verification(at(4), EMPTY)[0])
        self.assertFalse(should_run_verification(at(4), BUSY)[0])
        self.assertFalse(should_run_verification(at(4), None)[0])
        self.assertFalse(should_run_verification(at(12), EMPTY)[0])

    def test_abort_on_waiting(self):
        self.assertFalse(should_abort_verification(EMPTY)[0])
        self.assertTrue(should_abort_verification(BUSY)[0])
        self.assertTrue(should_abort_verification(None)[0])

    def test_estimate(self):
        # 300件で1394秒が実測の基準
        self.assertAlmostEqual(estimate_seconds(300), 1394, places=6)
        # 2000件は3時間枠に収まる（約2.6時間）
        self.assertTrue(fits_in_window(2000))
        self.assertFalse(fits_in_window(3000))

    def test_wait_message(self):
        self.assertIn("ちょっと待ってね", WAIT_MESSAGE)


if __name__ == "__main__":
    unittest.main()
