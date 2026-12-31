"""Cross-registry OCI image transfer API endpoints."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from api.deps import CurrentUser, DbSession
from iam.guard import allows
from image_transfer.oci_client import OCIRegistryError
from image_transfer.service import (
    cancel_transfer_task,
    create_and_start_transfer,
    get_runtime_info,
    inspect_source_image,
    list_transfer_tasks,
    serialize_task,
)
from infrastructure.persistence.models import ImageTransferTask

router = APIRouter()
logger = logging.getLogger(__name__)


class ImageInspectRequest(BaseModel):
    source_registry: str = Field(..., min_length=1, max_length=255)
    source_image: str = Field(..., min_length=1, max_length=512)
    src_username: str | None = Field(default=None, max_length=255)
    src_password: str | None = Field(default=None, max_length=512)
    src_tls_verify: bool = True


class ImageTransferCreateRequest(BaseModel):
    source_registry: str = Field(..., min_length=1, max_length=255)
    source_image: str = Field(..., min_length=1, max_length=512)
    dest_registry: str = Field(..., min_length=1, max_length=255)
    dest_image: str = Field(..., min_length=1, max_length=512)
    copy_all: bool = True
    src_tls_verify: bool = True
    dst_tls_verify: bool = True
    src_username: str | None = Field(default=None, max_length=255)
    src_password: str | None = Field(default=None, max_length=512)
    dst_username: str | None = Field(default=None, max_length=255)
    dst_password: str | None = Field(default=None, max_length=512)


class ImageTransferRetryRequest(BaseModel):
    src_username: str | None = Field(default=None, max_length=255)
    src_password: str | None = Field(default=None, max_length=512)
    dst_username: str | None = Field(default=None, max_length=255)
    dst_password: str | None = Field(default=None, max_length=512)


def _include_internal_registry(request: Request) -> bool:
    return allows(
        getattr(request.state, "grants", ()),
        "image.monitor.registry.internal",
    )


@router.get("/runtime")
async def get_transfer_runtime(request: Request, _: CurrentUser) -> dict[str, Any]:
    """Return active transfer engine status (skopeo / oci_http) and preset registries."""
    return get_runtime_info(include_internal=_include_internal_registry(request))


@router.post("/inspect")
async def inspect_transfer_source(
    payload: ImageInspectRequest,
    _: CurrentUser,
) -> dict[str, Any]:
    """Inspect a source OCI image manifest before initiating transfer (credentials are ephemeral)."""
    try:
        info = await inspect_source_image(
            source_registry=payload.source_registry,
            source_image=payload.source_image,
            username=payload.src_username,
            password=payload.src_password,
            tls_verify=payload.src_tls_verify,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OCIRegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("Source image inspect failed: %s", exc.__class__.__name__)
        raise HTTPException(status_code=502, detail=f"探测源镜像失败：{exc}") from exc

    return {
        "ref": info.ref,
        "media_type": info.media_type,
        "digest": info.digest,
        "is_multi_arch": info.is_multi_arch,
        "platforms": info.platforms,
        "layer_count": info.layer_count,
        "total_size_bytes": info.total_size_bytes,
    }


@router.get("/tasks")
async def list_tasks(
    db: DbSession,
    _: CurrentUser,
    status: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=200),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    return await list_transfer_tasks(db, status=status, query=q, page=page, page_size=page_size)


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: int,
    db: DbSession,
    _: CurrentUser,
) -> dict[str, Any]:
    task = await db.get(ImageTransferTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="镜像传递任务不存在")
    return serialize_task(task, include_logs=True)


@router.post("/tasks", status_code=201)
async def create_task(
    payload: ImageTransferCreateRequest,
    db: DbSession,
    current_user: CurrentUser,
) -> dict[str, Any]:
    try:
        task = await create_and_start_transfer(
            db,
            source_registry=payload.source_registry,
            source_image=payload.source_image,
            dest_registry=payload.dest_registry,
            dest_image=payload.dest_image,
            copy_all=payload.copy_all,
            src_tls_verify=payload.src_tls_verify,
            dst_tls_verify=payload.dst_tls_verify,
            src_username=payload.src_username,
            src_password=payload.src_password,
            dst_username=payload.dst_username,
            dst_password=payload.dst_password,
            actor_id=getattr(current_user, "id", None),
            actor_username=getattr(current_user, "username", "") or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return serialize_task(task, include_logs=True)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: int,
    db: DbSession,
    _: CurrentUser,
) -> dict[str, Any]:
    try:
        task = await cancel_transfer_task(db, task_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail="镜像传递任务不存在")
    return serialize_task(task, include_logs=True)


@router.post("/tasks/{task_id}/retry", status_code=201)
async def retry_task(
    task_id: int,
    db: DbSession,
    current_user: CurrentUser,
    payload: ImageTransferRetryRequest | None = None,
) -> dict[str, Any]:
    original = await db.get(ImageTransferTask, task_id)
    if original is None:
        raise HTTPException(status_code=404, detail="镜像传递任务不存在")
    if original.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="任务仍在运行中，无需重试")

    creds_payload = payload or ImageTransferRetryRequest()
    try:
        task = await create_and_start_transfer(
            db,
            source_registry=original.source_registry,
            source_image=original.source_image,
            dest_registry=original.dest_registry,
            dest_image=original.dest_image,
            copy_all=bool(original.copy_all),
            src_tls_verify=bool(original.src_tls_verify),
            dst_tls_verify=bool(original.dst_tls_verify),
            src_username=creds_payload.src_username,
            src_password=creds_payload.src_password,
            dst_username=creds_payload.dst_username,
            dst_password=creds_payload.dst_password,
            actor_id=getattr(current_user, "id", None),
            actor_username=getattr(current_user, "username", "") or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return serialize_task(task, include_logs=True)


@router.delete("/tasks/{task_id}")
async def delete_task(
    task_id: int,
    db: DbSession,
    _: CurrentUser,
) -> dict[str, Any]:
    task = await db.get(ImageTransferTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="镜像传递任务不存在")
    if task.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="请先取消运行中的任务后再删除")
    await db.delete(task)
    await db.commit()
    return {"success": True, "id": task_id}
