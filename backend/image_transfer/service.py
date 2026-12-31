"""Async orchestration and persistence lifecycle for cross-registry image transfers."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from iam.guard import can_execute
from image_transfer.oci_client import (
    CopyResult,
    ImageTransferCancelledError,
    InspectResult,
    RegistryCredentials,
    copy_image_oci,
    inspect_image_oci,
)
from image_transfer.skopeo_runner import detect_skopeo, run_skopeo_copy
from image_transfer.validation import (
    ParsedImageRef,
    build_secret_redaction_values,
    build_skopeo_script,
    list_registry_presets,
    parse_image_ref,
    sanitize_log_text,
)
from infrastructure.db.base import SessionLocal
from infrastructure.persistence.models import ImageTransferTask, User

logger = logging.getLogger(__name__)

MAX_CONCURRENT_TRANSFERS = 2
MAX_LOG_CHARS = 200_000
LOG_FLUSH_INTERVAL_SECONDS = 1.2


@dataclass
class _ActiveTransfer:
    task_id: int
    cancel_event: asyncio.Event
    runner_task: asyncio.Task[None] | None = None


_ACTIVE_TRANSFERS: dict[int, _ActiveTransfer] = {}
_SEMAPHORE: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _SEMAPHORE
    if _SEMAPHORE is None:
        _SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_TRANSFERS)
    return _SEMAPHORE


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _format_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _append_bounded_log(existing: str, lines: list[str]) -> str:
    if not lines:
        return existing
    chunk = "\n".join(lines)
    combined = f"{existing}\n{chunk}" if existing else chunk
    if len(combined) <= MAX_LOG_CHARS:
        return combined
    head_len = 24_000
    tail_len = MAX_LOG_CHARS - head_len - 64
    return (
        combined[:head_len]
        + "\n... [中间日志已截断以控制体积] ...\n"
        + combined[-tail_len:]
    )


def _split_image_ref(registry: str, image: str) -> ParsedImageRef:
    if "@" in image:
        repo, ref = image.split("@", 1)
        return ParsedImageRef(registry=registry, repository=repo, reference=ref, is_digest=True)
    if ":" in image:
        repo, ref = image.rsplit(":", 1)
        return ParsedImageRef(registry=registry, repository=repo, reference=ref, is_digest=False)
    return ParsedImageRef(registry=registry, repository=image, reference="latest", is_digest=False)


def serialize_task(task: ImageTransferTask, *, include_logs: bool = False) -> dict[str, Any]:
    duration_seconds: float | None = None
    if task.started_at is not None:
        end = task.finished_at or _utcnow_naive()
        duration_seconds = round(max(0.0, (end - task.started_at).total_seconds()), 1)

    source = _split_image_ref(task.source_registry, task.source_image)
    dest = _split_image_ref(task.dest_registry, task.dest_image)

    payload: dict[str, Any] = {
        "id": task.id,
        "source_ref": task.source_ref,
        "source_registry": task.source_registry,
        "source_image": task.source_image,
        "dest_ref": task.dest_ref,
        "dest_registry": task.dest_registry,
        "dest_image": task.dest_image,
        "copy_all": bool(task.copy_all),
        "src_tls_verify": bool(task.src_tls_verify),
        "dst_tls_verify": bool(task.dst_tls_verify),
        "src_auth_used": bool(task.src_auth_used),
        "dst_auth_used": bool(task.dst_auth_used),
        "engine": task.engine or "",
        "status": task.status,
        "phase": task.phase or "",
        "progress_percent": int(task.progress_percent or 0),
        "digest": task.digest,
        "error_message": task.error_message,
        "created_by_id": task.created_by_id,
        "created_by_username": task.created_by_username or "",
        "created_at": _format_iso_utc(task.created_at),
        "started_at": _format_iso_utc(task.started_at),
        "finished_at": _format_iso_utc(task.finished_at),
        "duration_seconds": duration_seconds,
        "script": build_skopeo_script(
            source,
            dest,
            copy_all=bool(task.copy_all),
            src_tls_verify=bool(task.src_tls_verify),
            dst_tls_verify=bool(task.dst_tls_verify),
        ),
    }
    if include_logs:
        payload["log_text"] = task.log_text or ""
    return payload


def get_runtime_info(*, include_internal: bool) -> dict[str, Any]:
    has_skopeo, skopeo_version = detect_skopeo()
    return {
        "skopeo_available": has_skopeo,
        "skopeo_version": skopeo_version,
        "active_engine": "skopeo" if has_skopeo else "oci_http",
        "max_concurrent": MAX_CONCURRENT_TRANSFERS,
        "active_tasks": len(_ACTIVE_TRANSFERS),
        "presets": list_registry_presets(include_internal=include_internal),
    }


async def inspect_source_image(
    *,
    source_registry: str,
    source_image: str,
    username: str | None = None,
    password: str | None = None,
    tls_verify: bool = True,
) -> InspectResult:
    parsed = parse_image_ref(source_registry, source_image, role_label="源镜像")
    creds = RegistryCredentials(username=username, password=password)
    return await inspect_image_oci(parsed, creds=creds, tls_verify=tls_verify)


async def recover_interrupted_transfers(
    session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
) -> int:
    """Mark queued/running tasks left behind by a previous API process restart as failed."""
    try:
        async with session_factory() as db:
            now = _utcnow_naive()
            result = await db.execute(
                update(ImageTransferTask)
                .where(ImageTransferTask.status.in_(["queued", "running"]))
                .values(
                    status="failed",
                    phase="failed",
                    error_message="后端服务重启，传递任务已中断，请重新发起",
                    finished_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
            count = int(result.rowcount or 0)
            if count:
                logger.warning("Recovered %d interrupted image transfer tasks on startup", count)
            return count
    except Exception as exc:  # noqa: BLE001
        logger.warning("Skipping interrupted image transfer recovery: %s", exc)
        return 0


async def list_transfer_tasks(
    db: AsyncSession,
    *,
    status: str | None = None,
    query: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    stmt = select(ImageTransferTask)
    count_stmt = select(func.count(ImageTransferTask.id))

    cleaned_status = (status or "").strip().lower()
    if cleaned_status and cleaned_status != "all":
        if cleaned_status == "active":
            cond = ImageTransferTask.status.in_(["queued", "running"])
        else:
            cond = ImageTransferTask.status == cleaned_status
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)

    cleaned_q = (query or "").strip().lower()
    if cleaned_q:
        like_expr = f"%{cleaned_q}%"
        search_cond = or_(
            func.lower(ImageTransferTask.source_ref).like(like_expr),
            func.lower(ImageTransferTask.dest_ref).like(like_expr),
            func.lower(ImageTransferTask.created_by_username).like(like_expr),
        )
        stmt = stmt.where(search_cond)
        count_stmt = count_stmt.where(search_cond)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = (
        await db.execute(
            stmt.order_by(desc(ImageTransferTask.created_at), desc(ImageTransferTask.id))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()

    summary_rows = (
        await db.execute(
            select(ImageTransferTask.status, func.count(ImageTransferTask.id)).group_by(
                ImageTransferTask.status
            )
        )
    ).all()
    counts_by_status = {str(st): int(cnt) for st, cnt in summary_rows}
    summary = {
        "total": sum(counts_by_status.values()),
        "active": counts_by_status.get("queued", 0) + counts_by_status.get("running", 0),
        "succeeded": counts_by_status.get("succeeded", 0),
        "failed": counts_by_status.get("failed", 0),
        "cancelled": counts_by_status.get("cancelled", 0),
    }

    return {
        "items": [serialize_task(row, include_logs=False) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "summary": summary,
    }


async def _execute_transfer_background(
    task_id: int,
    *,
    source: ParsedImageRef,
    dest: ParsedImageRef,
    copy_all: bool,
    src_creds: RegistryCredentials,
    dst_creds: RegistryCredentials,
    src_tls_verify: bool,
    dst_tls_verify: bool,
    actor_id: int | None,
    cancel_event: asyncio.Event,
    session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
) -> None:
    secrets = build_secret_redaction_values(
        src_creds.username,
        src_creds.password,
        dst_creds.username,
        dst_creds.password,
    )
    pending_logs: list[str] = []
    last_flush = time.monotonic()
    latest_phase = "queued"
    latest_pct = 0

    async def _flush_state(*, force: bool = False) -> None:
        nonlocal last_flush
        if not force and (time.monotonic() - last_flush) < LOG_FLUSH_INTERVAL_SECONDS:
            return
        batch = list(pending_logs)
        pending_logs.clear()
        last_flush = time.monotonic()
        async with session_factory() as db:
            row = await db.get(ImageTransferTask, task_id)
            if row is None or row.status in {"cancelled", "succeeded", "failed"}:
                return
            row.log_text = _append_bounded_log(row.log_text or "", batch)
            row.phase = latest_phase
            row.progress_percent = latest_pct
            row.updated_at = _utcnow_naive()
            await db.commit()

    async def _on_log(line: str) -> None:
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        safe = sanitize_log_text(line, secrets)
        pending_logs.append(f"[{ts} UTC] {safe}")
        await _flush_state(force=False)

    async def _on_progress(phase: str, pct: int) -> None:
        nonlocal latest_phase, latest_pct
        latest_phase = phase
        latest_pct = pct
        await _flush_state(force=False)

    try:
        async with _get_semaphore():
            if cancel_event.is_set():
                raise ImageTransferCancelledError("任务在排队阶段已取消")

            # Re-verify initiator's current permission before starting async execution.
            if actor_id is not None:
                async with session_factory() as db:
                    actor = await db.get(User, actor_id)
                    if not await can_execute(db, actor, "image.transfer.run"):
                        raise PermissionError("发起人权限已变更，任务终止执行")

            has_skopeo, _ = detect_skopeo()
            engine_name = "skopeo" if has_skopeo else "oci_http"

            async with session_factory() as db:
                row = await db.get(ImageTransferTask, task_id)
                if row is None or row.status == "cancelled":
                    return
                row.status = "running"
                row.phase = "inspecting"
                row.engine = engine_name
                row.progress_percent = 3
                row.started_at = _utcnow_naive()
                row.updated_at = _utcnow_naive()
                await db.commit()

            if has_skopeo:
                result: CopyResult = await run_skopeo_copy(
                    source,
                    dest,
                    copy_all=copy_all,
                    src_creds=src_creds,
                    dst_creds=dst_creds,
                    src_tls_verify=src_tls_verify,
                    dst_tls_verify=dst_tls_verify,
                    on_log=_on_log,
                    on_progress=_on_progress,
                    cancel_event=cancel_event,
                )
            else:
                await _on_log("[INFO] 当前运行环境未检测到 skopeo，自动使用内置 OCI Registry v2 流式引擎")
                result = await copy_image_oci(
                    source,
                    dest,
                    copy_all=copy_all,
                    src_creds=src_creds,
                    dst_creds=dst_creds,
                    src_tls_verify=src_tls_verify,
                    dst_tls_verify=dst_tls_verify,
                    on_log=_on_log,
                    on_progress=_on_progress,
                    cancel_event=cancel_event,
                )

            async with session_factory() as db:
                row = await db.get(ImageTransferTask, task_id)
                if row is None:
                    return
                row.log_text = _append_bounded_log(row.log_text or "", pending_logs)
                pending_logs.clear()
                row.engine = result.engine
                row.digest = result.digest
                row.status = "succeeded"
                row.phase = "succeeded"
                row.progress_percent = 100
                row.error_message = None
                row.finished_at = _utcnow_naive()
                row.updated_at = _utcnow_naive()
                await db.commit()

    except (ImageTransferCancelledError, asyncio.CancelledError):
        async with session_factory() as db:
            row = await db.get(ImageTransferTask, task_id)
            if row is not None and row.status not in {"succeeded", "failed"}:
                pending_logs.append("[INFO] 任务已取消")
                row.log_text = _append_bounded_log(row.log_text or "", pending_logs)
                pending_logs.clear()
                row.status = "cancelled"
                row.phase = "cancelled"
                row.error_message = "任务已由用户取消"
                row.finished_at = _utcnow_naive()
                row.updated_at = _utcnow_naive()
                await db.commit()
    except Exception as exc:  # noqa: BLE001
        safe_err = sanitize_log_text(str(exc) or exc.__class__.__name__, secrets)
        logger.warning("Image transfer task %s failed: %s", task_id, safe_err)
        async with session_factory() as db:
            row = await db.get(ImageTransferTask, task_id)
            if row is not None:
                pending_logs.append(f"[ERROR] {safe_err}")
                row.log_text = _append_bounded_log(row.log_text or "", pending_logs)
                pending_logs.clear()
                row.status = "failed"
                row.phase = "failed"
                row.error_message = safe_err[:1000]
                row.finished_at = _utcnow_naive()
                row.updated_at = _utcnow_naive()
                await db.commit()
    finally:
        _ACTIVE_TRANSFERS.pop(task_id, None)


async def create_and_start_transfer(
    db: AsyncSession,
    *,
    source_registry: str,
    source_image: str,
    dest_registry: str,
    dest_image: str,
    copy_all: bool = True,
    src_tls_verify: bool = True,
    dst_tls_verify: bool = True,
    src_username: str | None = None,
    src_password: str | None = None,
    dst_username: str | None = None,
    dst_password: str | None = None,
    actor_id: int | None,
    actor_username: str,
    session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
    spawn_background: bool = True,
) -> ImageTransferTask:
    source = parse_image_ref(source_registry, source_image, role_label="源镜像")
    dest = parse_image_ref(dest_registry, dest_image, role_label="目标镜像")
    if source.full_ref == dest.full_ref:
        raise ValueError("源镜像与目标镜像地址完全相同，无需传递")

    src_creds = RegistryCredentials(username=(src_username or "").strip() or None, password=src_password or None)
    dst_creds = RegistryCredentials(username=(dst_username or "").strip() or None, password=dst_password or None)

    has_skopeo, _ = detect_skopeo()
    task = ImageTransferTask(
        source_ref=source.full_ref,
        source_registry=source.registry,
        source_image=source.image,
        dest_ref=dest.full_ref,
        dest_registry=dest.registry,
        dest_image=dest.image,
        copy_all=copy_all,
        src_tls_verify=src_tls_verify,
        dst_tls_verify=dst_tls_verify,
        src_auth_used=src_creds.provided,
        dst_auth_used=dst_creds.provided,
        engine="skopeo" if has_skopeo else "oci_http",
        status="queued",
        phase="queued",
        progress_percent=0,
        log_text="",
        created_by_id=actor_id,
        created_by_username=actor_username,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)

    if spawn_background:
        cancel_event = asyncio.Event()
        active = _ActiveTransfer(task_id=task.id, cancel_event=cancel_event)
        _ACTIVE_TRANSFERS[task.id] = active
        active.runner_task = asyncio.create_task(
            _execute_transfer_background(
                task.id,
                source=source,
                dest=dest,
                copy_all=copy_all,
                src_creds=src_creds,
                dst_creds=dst_creds,
                src_tls_verify=src_tls_verify,
                dst_tls_verify=dst_tls_verify,
                actor_id=actor_id,
                cancel_event=cancel_event,
                session_factory=session_factory,
            ),
            name=f"image-transfer-{task.id}",
        )

    return task


async def cancel_transfer_task(db: AsyncSession, task_id: int) -> ImageTransferTask | None:
    task = await db.get(ImageTransferTask, task_id)
    if task is None:
        return None
    if task.status not in {"queued", "running"}:
        raise ValueError("仅排队中或传递中的任务可以取消")

    active = _ACTIVE_TRANSFERS.get(task_id)
    if active is not None:
        active.cancel_event.set()

    task.status = "cancelled"
    task.phase = "cancelled"
    task.error_message = "任务已由用户取消"
    task.finished_at = _utcnow_naive()
    task.updated_at = _utcnow_naive()
    await db.commit()
    await db.refresh(task)
    return task
