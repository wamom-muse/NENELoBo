import unittest
from datetime import datetime, timedelta, timezone

from posting_heatmap import JST, build_heatmap, extract_times, quiet_slots


class PostingHeatmapTest(unittest.TestCase):
    def test_extract_and_aggregate_jst(self):
        payload = {"records": [
            {"posted_at": "2026-12-28T12:00:00Z"},   # 月曜21時JST
            {"postedAt": "2026-12-28T21:30:00+09:00"},
            {"posted_at": "invalid"},
            {"song": "ignored"},
        ]}
        times = extract_times(payload)
        grid, total = build_heatmap(times)
        self.assertEqual(total, 2)
        self.assertEqual(grid[0][21], 2)

    def test_days_filter_and_quiet_slots(self):
        now = datetime(2026, 12, 28, tzinfo=JST)
        times = [now - timedelta(days=1), now - timedelta(days=100)]
        grid, total = build_heatmap(times, days=30, now=now)
        self.assertEqual(total, 1)
        self.assertEqual(quiet_slots(grid, top=1)[0][0], 0)


if __name__ == "__main__":
    unittest.main()
