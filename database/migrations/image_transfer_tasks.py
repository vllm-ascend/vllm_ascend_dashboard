"""Migration: create image_transfer_tasks table for cross-registry image transfers."""
from __future__ import annotations

import logging
import os

from sqlalchemy import text

from database.migrations.task_queue import MIGRATION_HISTORY_DDL
from infrastructure.db.base import engine
from infrastructure.persistence.models import ImageTransferTask

logger = logging.getLogger("image_transfer_tasks_migration")
MIGRATION_VERSION = "20261231_01_image_transfer_tasks"


async def run() -> None:
    table = ImageTransferTask.__table__
    async with engine.begin() as conn:
        await conn.execute(text(MIGRATION_HISTORY_DDL))
        await conn.run_sync(table.create, checkfirst=True)
        if os.getenv("ENVIRONMENT", "").lower() == "production":
            await conn.execute(
                text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{table.name}` TO :account@'%'"),
                {"account": os.getenv("CONTROL_DB_USER", "control_svc")},
            )
        await conn.execute(
            text("INSERT IGNORE INTO migration_history (version) VALUES (:version)"),
            {"version": MIGRATION_VERSION},
        )
    logger.info("Ensured table %s", table.name)
