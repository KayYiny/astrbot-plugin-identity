"""抽取记录的 SQLite 持久化。

表结构与旧版（v1.x）兼容：沿用 ``draw_records`` 表与外键含义，升级时补齐
``platform``、``user_name``、``draw_date`` 列。所有查询都按 ``platform`` 和
``group_id`` 隔离，避免不同平台/适配器实例的同名 ID 串数据。

同时维护 ``active_identity_relations``：这是“当前拥有的身份/群身份榜单”的
有效关系表。历史抽取记录不删除；新抽取按容量替换当前关系。
"""

import sqlite3
from datetime import datetime
from typing import Any

from astrbot.api import logger


def _today() -> str:
    """返回本机时区的日期，和 SQLite 的 localtime 语义保持一致。"""
    return datetime.now().date().isoformat()


class RecordStore:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        self.cursor = self.conn.cursor()
        self._init_schema()

    # ---------- 结构 ----------

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS draw_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                subject_name TEXT NOT NULL,
                with_at INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                platform TEXT NOT NULL DEFAULT '',
                user_name TEXT NOT NULL DEFAULT '',
                draw_date TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_identity_relations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                group_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                subject_name TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                slot INTEGER NOT NULL DEFAULT 1,
                source_record_id INTEGER,
                drawn_at TEXT NOT NULL,
                draw_date TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                replaced_at TEXT
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        self._add_column_if_missing("draw_records", "platform", "TEXT NOT NULL DEFAULT ''")
        self._add_column_if_missing("draw_records", "user_name", "TEXT NOT NULL DEFAULT ''")
        self._add_column_if_missing("draw_records", "draw_date", "TEXT NOT NULL DEFAULT ''")

        # v1.x 只有 OneBot/QQ 适配器，空 platform 的老记录统一归档到 aiocqhttp。
        self.conn.execute(
            "UPDATE draw_records SET platform='aiocqhttp' "
            "WHERE platform IS NULL OR platform=''"
        )
        self.conn.execute(
            "UPDATE draw_records SET draw_date=date(created_at) "
            "WHERE draw_date IS NULL OR draw_date=''"
        )

        # 新索引包含 platform/draw_date，让“今天”查询不再对 date(created_at) 做全表函数扫描。
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_scope_lookup "
            "ON draw_records(platform, group_id, user_id, kind, draw_date)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_scope_group_kind "
            "ON draw_records(platform, group_id, kind, draw_date)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_scope_group_date "
            "ON draw_records(platform, group_id, draw_date)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_user_kind "
            "ON active_identity_relations(platform, group_id, user_id, kind, active, id)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_group "
            "ON active_identity_relations(platform, group_id, active, kind, id)"
        )
        self.conn.commit()

    def _add_column_if_missing(self, table: str, column: str, ddl: str) -> None:
        columns = {
            row["name"]
            for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column in columns:
            return
        try:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            logger.info(f"抽取记录表已升级: 新增列 {table}.{column}")
        except Exception as exc:
            logger.warning(f"新增列失败: {table}.{column} error={exc}")

    # ---------- 查询 ----------

    def count_today(
        self, group_id: str, platform: str, user_id: str, kind: str
    ) -> int:
        row = self.cursor.execute(
            "SELECT COUNT(*) FROM draw_records "
            "WHERE platform=? AND group_id=? AND user_id=? AND kind=? "
            "AND draw_date=?",
            (platform, group_id, user_id, kind, _today()),
        ).fetchone()
        return int(row[0]) if row else 0

    def today_record(
        self, group_id: str, platform: str, user_id: str, kind: str
    ) -> sqlite3.Row | None:
        return self.cursor.execute(
            "SELECT * FROM draw_records "
            "WHERE platform=? AND group_id=? AND user_id=? AND kind=? "
            "AND draw_date=? ORDER BY id DESC LIMIT 1",
            (platform, group_id, user_id, kind, _today()),
        ).fetchone()

    def today_user_records(
        self, group_id: str, platform: str, user_id: str
    ) -> dict[str, sqlite3.Row]:
        rows = self.cursor.execute(
            "SELECT * FROM draw_records "
            "WHERE platform=? AND group_id=? AND user_id=? "
            "AND draw_date=? ORDER BY id DESC",
            (platform, group_id, user_id, _today()),
        ).fetchall()
        records: dict[str, sqlite3.Row] = {}
        for row in rows:
            # 每个身份保留最新一条，避免 daily_limit > 1 时显示第一次抽取结果。
            records[row["kind"]] = row
        return records

    def today_group_records(
        self, group_id: str, platform: str, kind: str
    ) -> list[sqlite3.Row]:
        return self.cursor.execute(
            "SELECT * FROM draw_records "
            "WHERE platform=? AND group_id=? AND kind=? "
            "AND draw_date=? ORDER BY id ASC",
            (platform, group_id, kind, _today()),
        ).fetchall()

    def today_group_all_records(
        self, group_id: str, platform: str
    ) -> list[sqlite3.Row]:
        """该群今天全部身份的抽取记录（不限 kind），按 id 升序。"""
        return self.cursor.execute(
            "SELECT * FROM draw_records "
            "WHERE platform=? AND group_id=? "
            "AND draw_date=? ORDER BY id ASC",
            (platform, group_id, _today()),
        ).fetchall()

    def subjects_used_today(
        self, group_id: str, platform: str, kind: str | None = None
    ) -> set[str]:
        """返回今天已经被抽中的 subject_id；kind 为空时统计所有身份。"""
        sql = (
            "SELECT subject_id FROM draw_records "
            "WHERE platform=? AND group_id=? AND draw_date=?"
        )
        params: list[Any] = [platform, group_id, _today()]
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        rows = self.cursor.execute(sql, params).fetchall()
        return {str(row["subject_id"]) for row in rows}

    def subject_used_today(
        self, group_id: str, platform: str, kind: str
    ) -> set[str]:
        return self.subjects_used_today(group_id, platform, kind)

    def purge_inactive_relations(self) -> int:
        """清理已经被替换的旧关系；历史仍保留在 draw_records 中。"""
        self.cursor.execute(
            "DELETE FROM active_identity_relations WHERE active=0"
        )
        deleted = self.cursor.rowcount
        if deleted:
            self.conn.commit()
        return int(deleted or 0)

    def active_relations(
        self,
        group_id: str,
        platform: str,
        user_id: str = "",
        kind: str = "",
    ) -> list[sqlite3.Row]:
        """查询当前有效身份关系；用于“我的身份”和“群身份榜单”。"""
        sql = (
            "SELECT * FROM active_identity_relations "
            "WHERE platform=? AND group_id=? AND active=1"
        )
        params: list[Any] = [platform, group_id]
        if user_id:
            sql += " AND user_id=?"
            params.append(user_id)
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY kind, id DESC"
        return self.cursor.execute(sql, params).fetchall()

    def trim_active_relations(
        self, group_id: str, platform: str, capacities: dict[str, int]
    ) -> tuple[int, int]:
        """把每个 (用户, 身份) 的有效关系裁剪到容量上限，保留最新的几条。

        容量按身份名查 ``capacities``，未列出的身份按 1 算。「最新」以自增 id 为准
        （与抽卡时的替换口径一致）。返回 (删除条数, 涉及的用户数)。
        """
        rows = self.cursor.execute(
            "SELECT id, user_id, kind FROM active_identity_relations "
            "WHERE platform=? AND group_id=? AND active=1 "
            "ORDER BY user_id, kind, id DESC",
            (platform, group_id),
        ).fetchall()

        kept: dict[tuple[str, str], int] = {}
        doomed: list[int] = []
        users: set[str] = set()
        for row in rows:
            key = (str(row["user_id"]), str(row["kind"]))
            limit = max(1, int(capacities.get(key[1], 1) or 1))
            count = kept.get(key, 0)
            if count < limit:
                kept[key] = count + 1
            else:
                doomed.append(int(row["id"]))
                users.add(key[0])

        for record_id in doomed:
            self.cursor.execute(
                "DELETE FROM active_identity_relations WHERE id=?", (record_id,)
            )
        if doomed:
            self.conn.commit()
        return len(doomed), len(users)

    def active_subject_ids(self, group_id: str, platform: str) -> set[str]:
        rows = self.cursor.execute(
            "SELECT DISTINCT subject_id FROM active_identity_relations "
            "WHERE platform=? AND group_id=? AND active=1",
            (platform, group_id),
        ).fetchall()
        return {str(row["subject_id"]) for row in rows}

    def latest_known_name(
        self, group_id: str, platform: str, user_id: str
    ) -> str:
        """用历史记录兜底取名：该用户被别人抽中时留下的名字。"""
        row = self.cursor.execute(
            "SELECT subject_name FROM draw_records "
            "WHERE platform=? AND group_id=? AND subject_id=? "
            "AND subject_name<>'' ORDER BY id DESC LIMIT 1",
            (platform, group_id, user_id),
        ).fetchone()
        return str(row["subject_name"]) if row else ""

    def names_in_group(self, group_id: str, platform: str) -> dict[str, str]:
        """群内出现过的 user_id -> 名字映射，用于补全历史记录。"""
        rows = self.cursor.execute(
            "SELECT subject_id, subject_name FROM draw_records "
            "WHERE platform=? AND group_id=? AND subject_name<>'' "
            "ORDER BY id DESC",
            (platform, group_id),
        ).fetchall()
        names: dict[str, str] = {}
        for row in rows:
            subject_id = str(row["subject_id"])
            if subject_id not in names:
                names[subject_id] = str(row["subject_name"])
        return names

    # ---------- 写入 ----------

    def add(
        self,
        *,
        group_id: str,
        user_id: str,
        subject_id: str,
        subject_name: str,
        with_at: bool,
        kind: str,
        platform: str = "",
        user_name: str = "",
    ) -> int:
        self.cursor.execute(
            "INSERT INTO draw_records "
            "(group_id, user_id, subject_id, subject_name, with_at, kind, "
            "platform, user_name, draw_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                group_id,
                user_id,
                subject_id,
                subject_name,
                1 if with_at else 0,
                kind,
                platform,
                user_name,
                _today(),
            ),
        )
        record_id = int(self.cursor.lastrowid)
        self.conn.commit()
        return record_id

    def _activate_relation(
        self,
        *,
        group_id: str,
        platform: str,
        user_id: str,
        subject_id: str,
        subject_name: str,
        kind: str,
        user_name: str,
        capacity: int,
        source_record_id: int | None,
        drawn_at: str,
        draw_date: str,
    ) -> list[dict]:
        capacity = max(1, int(capacity or 1))
        existing = self.cursor.execute(
            "SELECT id FROM active_identity_relations "
            "WHERE platform=? AND group_id=? AND user_id=? AND kind=? "
            "AND subject_id=? AND active=1 LIMIT 1",
            (platform, group_id, user_id, kind, subject_id),
        ).fetchone()
        if existing:
            self.cursor.execute(
                "UPDATE active_identity_relations "
                "SET subject_name=?, user_name=?, source_record_id=?, drawn_at=?, draw_date=? "
                "WHERE id=?",
                (subject_name, user_name, source_record_id, drawn_at, draw_date, existing["id"]),
            )
            return []

        rows = self.cursor.execute(
            "SELECT * FROM active_identity_relations "
            "WHERE platform=? AND group_id=? AND user_id=? AND kind=? AND active=1 "
            "ORDER BY id ASC",
            (platform, group_id, user_id, kind),
        ).fetchall()
        overflow = max(0, len(rows) - capacity + 1)
        replaced: list[dict] = []
        if overflow:
            # 历史抽取记录仍在 draw_records 中；有效关系表只保留当前关系，
            # 被替换的旧关系直接删除，避免长期运行无限增长。
            for row in rows[:overflow]:
                replaced.append(
                    {
                        "kind": str(row["kind"]),
                        "subject_id": str(row["subject_id"]),
                        "subject_name": str(row["subject_name"]),
                        "user_name": str(row["user_name"] or ""),
                    }
                )
                self.cursor.execute(
                    "DELETE FROM active_identity_relations WHERE id=?",
                    (row["id"],),
                )

        active_count = self.cursor.execute(
            "SELECT COUNT(*) FROM active_identity_relations "
            "WHERE platform=? AND group_id=? AND user_id=? AND kind=? AND active=1",
            (platform, group_id, user_id, kind),
        ).fetchone()[0]
        self.cursor.execute(
            "INSERT INTO active_identity_relations "
            "(platform, group_id, user_id, kind, subject_id, subject_name, user_name, "
            "slot, source_record_id, drawn_at, draw_date, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                platform,
                group_id,
                user_id,
                kind,
                subject_id,
                subject_name,
                user_name,
                int(active_count) + 1,
                source_record_id,
                drawn_at,
                draw_date,
            ),
        )
        return replaced

    def add_and_activate(
        self,
        *,
        group_id: str,
        user_id: str,
        subject_id: str,
        subject_name: str,
        with_at: bool,
        kind: str,
        platform: str = "",
        user_name: str = "",
        capacity: int = 1,
    ) -> tuple[int, list[dict]]:
        """写入每日抽取记录，并同步更新当前有效身份关系。"""
        with self.conn:
            self.cursor.execute(
                "INSERT INTO draw_records "
                "(group_id, user_id, subject_id, subject_name, with_at, kind, "
                "platform, user_name, draw_date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    group_id,
                    user_id,
                    subject_id,
                    subject_name,
                    1 if with_at else 0,
                    kind,
                    platform,
                    user_name,
                    _today(),
                ),
            )
            record_id = int(self.cursor.lastrowid)
            replaced = self._activate_relation(
                group_id=group_id,
                platform=platform,
                user_id=user_id,
                subject_id=subject_id,
                subject_name=subject_name,
                kind=kind,
                user_name=user_name,
                capacity=capacity,
                source_record_id=record_id,
                drawn_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                draw_date=_today(),
            )
            return record_id, replaced

    def seed_active_relations(self, capacities: dict[str, int] | None = None) -> int:
        """首次升级时，从历史抽取记录重建当前有效身份关系。"""
        if self.get_meta("active_relations_seeded_v3") == "1":
            return 0
        capacities = capacities or {}
        rows = self.cursor.execute(
            "SELECT * FROM draw_records ORDER BY id DESC"
        ).fetchall()
        seen: set[tuple[str, str, str, str, str]] = set()
        counts: dict[tuple[str, str, str, str], int] = {}
        selected = []
        for row in rows:
            key = (
                str(row["platform"]),
                str(row["group_id"]),
                str(row["user_id"]),
                str(row["kind"]),
            )
            capacity = max(1, int(capacities.get(str(row["kind"]), 1) or 1))
            subject_key = (*key, str(row["subject_id"]))
            if subject_key in seen:
                continue
            if counts.get(key, 0) >= capacity:
                continue
            seen.add(subject_key)
            counts[key] = counts.get(key, 0) + 1
            selected.append((capacity, row))
        inserted = 0
        for capacity, row in sorted(selected, key=lambda item: int(item[1]["id"])):
            self._activate_relation(
                group_id=str(row["group_id"]),
                platform=str(row["platform"]),
                user_id=str(row["user_id"]),
                subject_id=str(row["subject_id"]),
                subject_name=str(row["subject_name"]),
                kind=str(row["kind"]),
                user_name=str(row["user_name"] or ""),
                capacity=capacity,
                source_record_id=int(row["id"]),
                drawn_at=str(row["created_at"]),
                draw_date=str(row["draw_date"] or row["created_at"][:10]),
            )
            inserted += 1
        self.set_meta("active_relations_seeded_v3", "1")
        return inserted

    def reset_today(self, group_id: str, platform: str) -> int:
        """只重置当前平台当前群的今日记录。"""
        if not group_id or not platform:
            return 0
        self.cursor.execute(
            "DELETE FROM draw_records "
            "WHERE platform=? AND group_id=? AND draw_date=?",
            (platform, group_id, _today()),
        )
        deleted = self.cursor.rowcount
        self.conn.commit()
        return int(deleted or 0)

    # ---------- 其他 ----------

    def set_meta(self, key: str, value: Any) -> None:
        self.cursor.execute(
            "REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value))
        )
        self.conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.cursor.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return str(row[0]) if row else default

    def close(self) -> None:
        try:
            self.conn.commit()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception as exc:  # pragma: no cover
            logger.warning(f"关闭数据库失败: {exc}")
