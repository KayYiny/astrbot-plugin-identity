import time
import unittest

from src.picker import pick, split_by_activity


class PickerTests(unittest.TestCase):
    def test_zero_ratio_uses_full_pool(self):
        now = time.time()
        candidates = [
            {"user_id": "active", "last_active": now},
            {"user_id": "inactive", "last_active": None},
        ]
        active, inactive = split_by_activity(candidates, 7)
        self.assertEqual([item["user_id"] for item in active], ["active"])
        self.assertEqual([item["user_id"] for item in inactive], ["inactive"])
        self.assertIn(pick(candidates, active_days=7, active_ratio=0)["user_id"], {"active", "inactive"})

    def test_full_ratio_prefers_active(self):
        now = time.time()
        candidates = [
            {"user_id": "active", "last_active": now},
            {"user_id": "inactive", "last_active": None},
        ]
        for _ in range(50):
            self.assertEqual(
                pick(candidates, active_days=7, active_ratio=100)["user_id"],
                "active",
            )

    def test_empty_pool(self):
        self.assertIsNone(pick([], active_days=7, active_ratio=90))


if __name__ == "__main__":
    unittest.main()
