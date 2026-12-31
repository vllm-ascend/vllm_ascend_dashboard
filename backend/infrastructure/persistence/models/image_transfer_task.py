"""Persistence model for cross-registry OCI image transfer tasks."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.persistence.models import Base

TransferStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ImageTransferTask(Base):
    """Cross-registry container image copy task (metadata and sanitized logs only).

    Registry credentials are intentionally NEVER persisted in this table.
    """

    __tablename__ = "image_transfer_tasks"
    __table_args__ = (
        Index("ix_image_transfer_tasks_status_created", "status", "created_at"),
        Index("ix_image_transfer_tasks_created_at", "created_at"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    source_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    source_registry: Mapped[str] = mapped_column(String(255), nullable=False)
    source_image: Mapped[str] = mapped_column(String(512), nullable=False)
    dest_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    dest_registry: Mapped[str] = mapped_column(String(255), nullable=False)
    dest_image: Mapped[str] = mapped_column(String(512), nullable=False)

    copy_all: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    src_tls_verify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    dst_tls_verify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    src_auth_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dst_auth_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    engine: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued")
    phase: Mapped[str] = mapped_column(String(64), nullable=False, default="queued")
    progress_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    digest: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    log_text: Mapped[str] = mapped_column(
        Text().with_variant(mysql.MEDIUMTEXT, "mysql"),
        nullable=False,
        default="",
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    created_by_username: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow_naive)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=_utcnow_naive,
        onupdate=_utcnow_naive,
    )
