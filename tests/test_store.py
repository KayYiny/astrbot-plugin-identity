import tempfile
import unittest
from pathlib import Path

from tests._stubs import install

install()

import src.store as store  # noqa: E402


class StoreMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.plugin_data = self.root / "plugin_data"
        self.legacy = self.plugin_data / store.LEGACY_PLUGIN_DATA_DIR_NAME
        self.legacy.mkdir(parents=True)
        self.original_root = store._plugin_data_root
        store._plugin_data_root = lambda: str(self.plugin_data)

    def tearDown(self):
        store._plugin_data_root = self.original_root
        self.tempdir.cleanup()

    def test_legacy_data_is_copied_without_overwrite(self):
        for name in (
            "identity_records.db",
            "identity_records.db-wal",
            "identity_records.db-shm",
            store.PROFILE_FILE_NAME,
        ):
            (self.legacy / name).write_text(name, encoding="utf-8")

        target = self.plugin_data / store.PLUGIN_DATA_DIR_NAME
        store.migrate_legacy_data(str(target))
        for name in (
            "identity_records.db",
            "identity_records.db-wal",
            "identity_records.db-shm",
            store.PROFILE_FILE_NAME,
        ):
            self.assertEqual((target / name).read_text(encoding="utf-8"), name)

        (target / store.PROFILE_FILE_NAME).write_text("new", encoding="utf-8")
        (self.legacy / store.PROFILE_FILE_NAME).write_text("old", encoding="utf-8")
        store.migrate_legacy_data(str(target))
        self.assertEqual(
            (target / store.PROFILE_FILE_NAME).read_text(encoding="utf-8"), "new"
        )

    def test_get_data_dir_uses_normalized_name(self):
        target = store.get_data_dir()
        self.assertTrue(target.endswith(store.PLUGIN_DATA_DIR_NAME))
        self.assertTrue(Path(target).is_dir())


if __name__ == "__main__":
    unittest.main()
