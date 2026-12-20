import time
import unittest


class FakeRNG:
    def __init__(self, random_value=0.0, choice_index=0):
        self.random_value = random_value
        self.choice_index = choice_index
        self.random_calls = 0

    def random(self):
        self.random_calls += 1
        return self.random_value

    def choice(self, seq):
        return seq[self.choice_index % len(seq)]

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

    def test_fresh_drawer_can_link_to_existing_subject(self):
        rng = FakeRNG(random_value=0.0, choice_index=0)
        linked = {"user_id": "already-drawn", "last_active": None}
        unrelated = {"user_id": "unrelated", "last_active": None}
        selected = pick(
            [unrelated, linked],
            active_days=0,
            linked_candidates=[linked],
            fallback_candidates=[unrelated],
            linked_ratio=40,
            rng=rng,
        )
        self.assertEqual(selected["user_id"], "already-drawn")

    def test_link_bias_zero_keeps_normal_pool(self):
        rng = FakeRNG(random_value=0.0, choice_index=0)
        linked = {"user_id": "already-drawn", "last_active": None}
        unrelated = {"user_id": "unrelated", "last_active": None}
        selected = pick(
            [unrelated, linked],
            active_days=0,
            linked_candidates=[linked],
            linked_ratio=0,
            rng=rng,
        )
        self.assertEqual(selected["user_id"], "unrelated")

    def test_unique_fallback_excludes_linked_until_link_bias_hits(self):
        rng = FakeRNG(random_value=1.0, choice_index=0)
        linked = {"user_id": "already-drawn", "last_active": None}
        unrelated = {"user_id": "unrelated", "last_active": None}
        selected = pick(
            [unrelated, linked],
            active_days=0,
            linked_candidates=[linked],
            fallback_candidates=[unrelated],
            linked_ratio=100,
            rng=rng,
        )
        self.assertEqual(selected["user_id"], "unrelated")

    def test_link_bias_can_be_disabled_for_non_fresh_drawer(self):
        rng = FakeRNG(random_value=0.0, choice_index=0)
        linked = {"user_id": "already-drawn", "last_active": None}
        unrelated = {"user_id": "unrelated", "last_active": None}
        selected = pick(
            [unrelated, linked],
            active_days=0,
            linked_candidates=[linked],
            linked_ratio=100,
            use_link_bias=False,
            rng=rng,
        )
        self.assertEqual(selected["user_id"], "unrelated")


if __name__ == "__main__":
    unittest.main()
