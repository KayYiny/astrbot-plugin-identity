import json
import unittest
from pathlib import Path

from src.config import get_config_value, migrate_legacy_config


class ConfigValueTests(unittest.TestCase):
    def test_reads_grouped_config(self):
        config = {"draw": {"daily_limit": 3}}
        self.assertEqual(get_config_value(config, "daily_limit", 1, "draw"), 3)

    def test_falls_back_to_legacy_flat_config(self):
        config = {"daily_limit": 4}
        self.assertEqual(get_config_value(config, "daily_limit", 1, "draw"), 4)

    def test_prefers_group_over_flat_value(self):
        config = {"daily_limit": 4, "draw": {"daily_limit": 2}}
        self.assertEqual(get_config_value(config, "daily_limit", 1, "draw"), 2)

    def test_schema_is_grouped(self):
        schema = json.loads(Path("_conf_schema.json").read_text(encoding="utf-8"))
        self.assertTrue(
            {"draw", "activity", "display", "qq_official", "data"}.issubset(schema)
        )
        self.assertEqual(schema["draw"]["type"], "object")
        self.assertIn("linked_subject_ratio", schema["activity"]["items"])
        self.assertEqual(schema["display"]["items"]["graph_max_nodes"]["default"], 200)
        self.assertTrue(schema["identities"]["invisible"])
        self.assertTrue(schema["_config_version"]["invisible"])

    def test_migrates_flat_config_to_groups(self):
        config = {
            "identities": ["狗狗", "主人"],
            "daily_limit": 3,
            "active_ratio": 75,
            "graph_max_nodes": 40,
        }
        self.assertTrue(migrate_legacy_config(config))
        self.assertEqual(config["draw"]["identities"], ["狗狗", "主人"])
        self.assertEqual(config["draw"]["daily_limit"], 3)
        self.assertEqual(config["activity"]["active_ratio"], 75)
        self.assertEqual(config["display"]["graph_max_nodes"], 200)
        self.assertEqual(config["_config_version"], 2)

    def test_migration_does_not_overwrite_after_completion(self):
        config = {
            "_config_version": 2,
            "daily_limit": 5,
            "draw": {"daily_limit": 2},
        }
        self.assertFalse(migrate_legacy_config(config))
        self.assertEqual(config["draw"]["daily_limit"], 2)


if __name__ == "__main__":
    unittest.main()
