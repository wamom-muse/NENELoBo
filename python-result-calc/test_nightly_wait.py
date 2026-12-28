import unittest
from datetime import datetime, timedelta, timezone

from nightly_wait import WAIT_MESSAGE, in_nightly_window, wait_message_if_needed

JST = timezone(timedelta(hours=9))
IN = datetime(2026, 12, 29, 4, 0, tzinfo=JST)
OUT = datetime(2026, 12, 29, 12, 0, tzinfo=JST)


class NightlyWaitTest(unittest.TestCase):
    def test_window(self):
        self.assertTrue(in_nightly_window(IN, {}))
        self.assertFalse(in_nightly_window(OUT, {}))
        early = datetime(2026, 12, 29, 0, 30, tzinfo=JST)
        self.assertFalse(in_nightly_window(early, {}))
        self.assertTrue(in_nightly_window(
            early, {"NIGHTLY_MAINTENANCE_START_HOUR": "0"}))

    def test_message_conditions(self):
        self.assertEqual(wait_message_if_needed(busy=True, now=IN, env={}), WAIT_MESSAGE)
        self.assertIsNone(wait_message_if_needed(busy=True, now=OUT, env={}))
        self.assertEqual(
            wait_message_if_needed(queue_wait_ms=5000, now=IN, env={}), WAIT_MESSAGE)
        self.assertIsNone(wait_message_if_needed(queue_wait_ms=100, now=IN, env={}))


if __name__ == "__main__":
    unittest.main()
