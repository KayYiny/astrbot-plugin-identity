import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests._stubs import install

install()

from src.db import RecordStore  # noqa: E402


class RecordStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tempdir.name) / "records.db")
        self.store = RecordStore(self.path)

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def _add(self, platform, group_id="group-1", user_id="user-1", kind="身份"):
        self.store.add(
            group_id=group_id,
            user_id=user_id,
            subject_id="subject-1",
            subject_name="被抽中者",
            with_at=False,
            kind=kind,
            platform=platform,
            user_name="发起者",
        )

    def test_queries_are_scoped_by_platform(self):
        self._add("aiocqhttp")
        self._add("discord")
        self.assertEqual(self.store.count_today("group-1", "aiocqhttp", "user-1", "身份"), 1)
        self.assertEqual(self.store.count_today("group-1", "discord", "user-1", "身份"), 1)
        self.assertEqual(len(self.store.today_group_all_records("group-1", "aiocqhttp")), 1)
        self.assertEqual(len(self.store.today_group_all_records("group-1", "discord")), 1)

    def test_reset_only_current_group_and_platform(self):
        self._add("aiocqhttp", group_id="group-1")
        self._add("aiocqhttp", group_id="group-2")
        self._add("discord", group_id="group-1")
        self.assertEqual(self.store.reset_today("group-1", "aiocqhttp"), 1)
        self.assertEqual(self.store.count_today("group-1", "aiocqhttp", "user-1", "身份"), 0)
        self.assertEqual(self.store.count_today("group-2", "aiocqhttp", "user-1", "身份"), 1)
        self.assertEqual(self.store.count_today("group-1", "discord", "user-1", "身份"), 1)

    def test_names_are_scoped_by_platform(self):
        self.store.add(
            group_id="group-1",
            user_id="drawer",
            subject_id="same-id",
            subject_name="OneBot Name",
            with_at=False,
            kind="身份",
            platform="aiocqhttp",
        )
        self.store.add(
            group_id="group-1",
            user_id="drawer",
            subject_id="same-id",
            subject_name="Discord Name",
            with_at=False,
            kind="身份",
            platform="discord",
        )
        self.assertEqual(
            self.store.latest_known_name("group-1", "aiocqhttp", "same-id"),
            "OneBot Name",
        )
        self.assertEqual(
            self.store.latest_known_name("group-1", "discord", "same-id"),
            "Discord Name",
        )

    def test_subjects_used_today_can_cross_identity_types(self):
        self._add("aiocqhttp", kind="狗狗")
        self._add("aiocqhttp", kind="主人", user_id="user-2")
        self.assertEqual(
            self.store.subjects_used_today("group-1", "aiocqhttp"),
            {"subject-1"},
        )
        self.assertEqual(
            self.store.subjects_used_today("group-1", "aiocqhttp", "主人"),
            {"subject-1"},
        )
        self.assertEqual(
            self.store.subjects_used_today("group-1", "discord"),
            set(),
        )

    def test_active_relations_replace_oldest_at_capacity(self):
        for subject in ("subject-1", "subject-2", "subject-3"):
            self.store.add_and_activate(
                group_id="group-1",
                user_id="user-1",
                subject_id=subject,
                subject_name=subject,
                with_at=False,
                kind="狗狗",
                platform="aiocqhttp",
                user_name="发起者",
                capacity=2,
            )
        active = self.store.active_relations(
            "group-1", "aiocqhttp", user_id="user-1", kind="狗狗"
        )
        self.assertEqual(
            [row["subject_id"] for row in active],
            ["subject-2", "subject-3"],
        )
        self.assertEqual(
            self.store.active_subject_ids("group-1", "aiocqhttp"),
            {"subject-2", "subject-3"},
        )
        self.assertEqual(
            self.store.conn.execute(
                "SELECT COUNT(*) FROM active_identity_relations"
            ).fetchone()[0],
            2,
        )

    def test_purge_inactive_relations(self):
        self.store.conn.execute(
            "INSERT INTO active_identity_relations "
            "(platform, group_id, user_id, kind, subject_id, subject_name, "
            "drawn_at, draw_date, active) VALUES "
            "('aiocqhttp', 'group-1', 'user-1', 'x', 'old', 'old', "
            "'2026-01-01 00:00:00', '2026-01-01', 0)"
        )
        self.store.conn.commit()
        self.assertEqual(self.store.purge_inactive_relations(), 1)

    def test_active_relation_updates_existing_subject_without_duplicate(self):
        for _ in range(2):
            self.store.add_and_activate(
                group_id="group-1",
                user_id="user-1",
                subject_id="subject-1",
                subject_name="subject-1",
                with_at=False,
                kind="狗狗",
                platform="aiocqhttp",
                capacity=1,
            )
        active = self.store.active_relations(
            "group-1", "aiocqhttp", user_id="user-1", kind="狗狗"
        )
        self.assertEqual(len(active), 1)

    def test_seed_active_relations_from_history(self):
        for index, subject in enumerate(("subject-1", "subject-2", "subject-3"), start=1):
            self.store.add(
                group_id="group-1",
                user_id="user-1",
                subject_id=subject,
                subject_name=subject,
                with_at=False,
                kind="狗狗",
                platform="aiocqhttp",
                user_name="发起者",
            )
        inserted = self.store.seed_active_relations({"狗狗": 2})
        self.assertEqual(inserted, 2)
        active = self.store.active_relations(
            "group-1", "aiocqhttp", user_id="user-1", kind="狗狗"
        )
        self.assertEqual([row["subject_id"] for row in active], ["subject-2", "subject-3"])
        self.assertEqual(self.store.seed_active_relations({"狗狗": 2}), 0)

    def test_legacy_rows_are_migrated_to_aiocqhttp(self):
        self.store.close()
        conn = sqlite3.connect(self.path)
        conn.execute("DROP TABLE IF EXISTS draw_records")
        conn.execute(
            "CREATE TABLE draw_records ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, "
            "user_id TEXT NOT NULL, subject_id TEXT NOT NULL, "
            "subject_name TEXT NOT NULL, with_at INTEGER NOT NULL DEFAULT 0, "
            "kind TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
        )
        conn.execute(
            "INSERT INTO draw_records "
            "(group_id, user_id, subject_id, subject_name, kind) "
            "VALUES ('group-legacy', 'u', 's', 'old', 'x')"
        )
        conn.commit()
        conn.close()
        migrated = RecordStore(self.path)
        self.addCleanup(migrated.close)
        self.assertEqual(
            migrated.count_today("group-legacy", "aiocqhttp", "u", "x"), 1
        )


if __name__ == "__main__":
    unittest.main()
