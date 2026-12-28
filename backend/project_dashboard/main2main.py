"""Read the last published Main2Main snapshot without contacting GitHub."""

from datetime import UTC, datetime
from typing import Any

from packaging.version import Version
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.persistence.models import Main2MainUpgrade, ProjectDashboardConfig

SNAPSHOT_KEY = "main2main_upgrades"


def iso_time(value: datetime | None) -> str | None:
    # The database session stores all timestamps in UTC.
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


async def get_snapshot(db: AsyncSession) -> ProjectDashboardConfig | None:
    return await db.scalar(
        select(ProjectDashboardConfig).where(ProjectDashboardConfig.config_key == SNAPSHOT_KEY)
    )


async def read_upgrades(db: AsyncSession) -> dict[str, Any]:
    snapshot = await get_snapshot(db)
    state = snapshot.config_value if snapshot else {}
    history = await db.scalars(
        select(Main2MainUpgrade).order_by(
            Main2MainUpgrade.merged_at.desc(), Main2MainUpgrade.pr_number.desc()
        )
    )
    return {
        "synced_at": state.get("synced_at"),
        "reconciled_at": state.get("reconciled_at"),
        "sync_failed": bool(state.get("sync_failed")),
        "tracks": state.get("tracks", {}),
        "history": [
            {
                "kind": row.kind,
                # Resolve direction on read so historical tags also work without release dates.
                "is_rollback": row.kind == "tag" and Version(row.to_ref) < Version(row.from_ref),
                "merge_sha": row.merge_sha,
                "pr_number": row.pr_number,
                "author": row.author,
                "merged_at": iso_time(row.merged_at),
                "from_ref": row.from_ref,
                "to_ref": row.to_ref,
                "from_time": iso_time(row.from_time),
                "to_time": iso_time(row.to_time),
            }
            for row in history
        ],
    }
