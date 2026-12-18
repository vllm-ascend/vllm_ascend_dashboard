"""创建 Issue 看板 overview 缓存表。

``create_tables_with_latest_schema`` 会按 ORM 元数据建出缺失的表，这里再显式
确认一次表和列齐全，兼容元数据未同步的旧库。幂等，可重复执行。
"""
from __future__ import annotations

import logging

from sqlalchemy import text

from infrastructure.db.base import SessionLocal

logger = logging.getLogger("issue_board_cache_migration")
MIGRATION_VERSION = "20261218_01_issue_board_overview_cache"


async def run() -> dict[str, int]:
    applied = {"table_ready": 0, "columns_added": 0}
    async with SessionLocal() as db:
        exists = await db.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'issue_board_overview_cache'"
            )
        )
        if int(exists.scalar_one()) == 0:
            await db.execute(
                text(
                    "CREATE TABLE issue_board_overview_cache ("
                    "days INT NOT NULL, "
                    "payload JSON NOT NULL, "
                    "generated_at DATETIME NOT NULL, "
                    "updated_at DATETIME NOT NULL, "
                    "PRIMARY KEY (days)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                )
            )
            applied["table_ready"] = 1
            logger.info("Created issue_board_overview_cache")
        else:
            # 旧表可能缺列，逐列补齐
            result = await db.execute(
                text(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'issue_board_overview_cache'"
                )
            )
            columns = {row[0] for row in result}
            for name, definition in (
                ("payload", "JSON NOT NULL"),
                ("generated_at", "DATETIME NOT NULL"),
                ("updated_at", "DATETIME NOT NULL"),
            ):
                if name in columns:
                    continue
                await db.execute(
                    text(f"ALTER TABLE issue_board_overview_cache ADD COLUMN {name} {definition}")
                )
                applied["columns_added"] += 1
                logger.info("Added column issue_board_overview_cache.%s", name)
        await db.commit()
    return applied
