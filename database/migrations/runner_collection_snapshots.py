"""Persist per-cluster runner collection snapshots for stale-safe reads."""
from __future__ import annotations

from sqlalchemy import text

from infrastructure.db.base import SessionLocal

MIGRATION_VERSION = "20261228_01_runner_collection_snapshots"


async def run() -> str:
    async with SessionLocal() as db:
        exists = await db.execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'runner_collection_snapshots' LIMIT 1"
            )
        )
        if exists.scalar_one_or_none() is None:
            await db.execute(
                text(
                    """
                    CREATE TABLE runner_collection_snapshots (
                        cluster_id INT PRIMARY KEY,
                        cluster_name VARCHAR(100) NOT NULL,
                        last_attempt_at TIMESTAMP NULL,
                        last_success_at TIMESTAMP NULL,
                        duration_ms INT NOT NULL DEFAULT 0,
                        consecutive_failures INT NOT NULL DEFAULT 0,
                        last_error TEXT NULL,
                        payload JSON NULL,
                        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
        for column_name in ("pending", "completed"):
            column_exists = await db.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = 'runner_health_snapshots' "
                    "AND column_name = :column_name LIMIT 1"
                ),
                {"column_name": column_name},
            )
            if column_exists.scalar_one_or_none() is None:
                await db.execute(
                    text(
                        f"ALTER TABLE runner_health_snapshots "
                        f"ADD COLUMN {column_name} INT NOT NULL DEFAULT 0"
                    )
                )
        await db.execute(
            text(
                "INSERT INTO migration_history (version) VALUES (:version) "
                "ON DUPLICATE KEY UPDATE version = VALUES(version)"
            ),
            {"version": MIGRATION_VERSION},
        )
        await db.commit()
    return MIGRATION_VERSION
