"""抽取记录的 SQLite 持久化。

表结构与旧版（v1.x）兼容：沿用 ``draw_records`` 表与外键含义，升级时补齐
``platform``、``user_name``、``draw_date`` 列。所有查询都按 ``platform`` 和
``group_id`` 隔离，避免不同平台/适配器实例的同名 ID 串数据。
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
    ) -> None:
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
        self.conn.commit()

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
