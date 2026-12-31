"""Unit tests for cross-registry image transfer validation, engines, IAM, and API."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("JWT_SECRET", "testing-only-image-transfer-secret-0123456789")

from api.deps import get_current_user, get_db
from api.main import create_app
from iam import guard
from iam.catalog import PERMISSIONS, REQUIRED, ROUTE_PERMISSIONS, builtin_permissions
from iam.models import IAM_TABLES
from image_transfer import oci_client, service, skopeo_runner
from image_transfer.oci_client import RegistryCredentials, copy_image_oci, inspect_image_oci
from image_transfer.validation import (
    build_secret_redaction_values,
    build_skopeo_script,
    list_registry_presets,
    parse_image_ref,
    sanitize_log_text,
)
from infrastructure.persistence.models import (
    ActionsModulePermission,
    Base,
    ImageTransferTask,
    User,
)

# ── Validation & Sanitization ────────────────────────────────────────────


def test_parse_image_ref_supports_quay_swr_digests_and_full_ref_paste():
    src = parse_image_ref(
        "quay.io",
        "atlas-ci/vllm-atlas-temp:hy4-1120-a5-openeuler-44709527267-1-arm64-temp",
        role_label="源镜像",
    )
    assert src.registry == "quay.io"
    assert src.repository == "atlas-ci/vllm-atlas-temp"
    assert src.reference == "hy4-1120-a5-openeuler-44709527267-1-arm64-temp"
    assert src.full_ref == "quay.io/atlas-ci/vllm-atlas-temp:hy4-1120-a5-openeuler-44709527267-1-arm64-temp"
    assert src.docker_ref == f"docker://{src.full_ref}"

    dst = parse_image_ref(
        "swr.cn-north-12.myhuaweicloud.com",
        "atlas_inference/vllm-ascend:hy4-a5-openeuler-44709527267-1-arm64-20261120-temp",
        role_label="目标镜像",
    )
    assert dst.registry == "swr.cn-north-12.myhuaweicloud.com"
    assert dst.repository == "atlas_inference/vllm-ascend"
    assert not dst.is_digest

    # Pasting docker:// full reference with duplicated registry prefix still normalizes cleanly.
    pasted = parse_image_ref(
        "docker://quay.io/",
        "docker://quay.io/ascend/vllm-ascend@sha256:" + "a" * 64,
    )
    assert pasted.is_digest is True
    assert pasted.full_ref == f"quay.io/ascend/vllm-ascend@sha256:{'a' * 64}"

    # Docker Hub official single-segment repository API normalization.
    hub = parse_image_ref("docker.io", "alpine:3.19")
    assert hub.api_host == "registry-1.docker.io"
    assert hub.api_repository == "library/alpine"


@pytest.mark.parametrize(
    ("registry", "image"),
    [
        ("", "org/repo:tag"),
        ("quay.io", "org/repo"),  # missing tag or digest
        ("quay.io", "org/repo:tag; rm -rf /"),
        ("quay.io;echo", "org/repo:tag"),
        ("--src-creds=a:b", "org/repo:tag"),
        ("https://quay.io", "org/repo:tag"),
        ("169.254.169.254", "org/repo:tag"),
        ("100.100.100.200", "org/repo:tag"),
        ("metadata.google.internal", "org/repo:tag"),
        ("quay.io", "UPPERCASE/repo:tag"),
        ("quay.io", "../escape/repo:tag"),
        ("quay.io", "org/repo@sha256:short"),
    ],
)
def test_parse_image_ref_rejects_invalid_and_ssrf_inputs(registry: str, image: str):
    with pytest.raises(ValueError):
        parse_image_ref(registry, image)


def test_secret_sanitization_and_script_generation():
    secrets = build_secret_redaction_values("alice", "s3cr3t-pass!", None, None)
    b64 = base64.b64encode(b"alice:s3cr3t-pass!").decode("ascii")
    raw = f"Authorization: Bearer tok123 --src-creds=alice:s3cr3t-pass! basic={b64} pwd=s3cr3t-pass!"
    cleaned = sanitize_log_text(raw, secrets)
    assert "s3cr3t-pass!" not in cleaned
    assert b64 not in cleaned
    assert "tok123" not in cleaned
    assert "***" in cleaned

    src = parse_image_ref("quay.io", "ascend/vllm-ascend:v1")
    dst = parse_image_ref("swr.cn-north-12.myhuaweicloud.com", "atlas_inference/vllm-ascend:v1")
    script = build_skopeo_script(src, dst, copy_all=True, src_tls_verify=True, dst_tls_verify=False)
    assert "export SRC_REG=quay.io" in script
    assert "export DST_REG=swr.cn-north-12.myhuaweicloud.com" in script
    assert "skopeo copy --all --dest-tls-verify=false" in script
    assert "s3cr3t" not in script


def test_registry_presets_gate_internal_harbor():
    public_only = list_registry_presets(include_internal=False)
    assert all(not item["internal"] for item in public_only)
    assert any(item["registry"] == "quay.io" for item in public_only)
    assert any(item["registry"] == "swr.cn-north-12.myhuaweicloud.com" for item in public_only)

    with_internal = list_registry_presets(include_internal=True)
    assert len(with_internal) > len(public_only)
    assert any(item["internal"] for item in with_internal)


# ── Pure-Python OCI Registry v2 Engine ───────────────────────────────────


@pytest.mark.asyncio
async def test_oci_http_copy_multi_arch_with_bearer_auth_redirect_and_dedup():
    config_bytes = b'{"architecture":"arm64","os":"linux"}'
    config_digest = f"sha256:{hashlib.sha256(config_bytes).hexdigest()}"
    layer_a_bytes = b"layer-a-existing-content"
    layer_a_digest = f"sha256:{hashlib.sha256(layer_a_bytes).hexdigest()}"
    layer_b_bytes = b"layer-b-new-content-payload"
    layer_b_digest = f"sha256:{hashlib.sha256(layer_b_bytes).hexdigest()}"

    child_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": config_digest,
                "size": len(config_bytes),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_a_digest,
                    "size": len(layer_a_bytes),
                },
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_b_digest,
                    "size": len(layer_b_bytes),
                },
            ],
        }
    ).encode()
    child_digest = f"sha256:{hashlib.sha256(child_manifest).hexdigest()}"

    index_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": child_digest,
                    "size": len(child_manifest),
                    "platform": {"os": "linux", "architecture": "arm64"},
                }
            ],
        }
    ).encode()
    index_digest = f"sha256:{hashlib.sha256(index_manifest).hexdigest()}"

    cdn_saw_auth: list[str | None] = []
    dst_blobs: dict[str, bytes] = {layer_a_digest: layer_a_bytes}
    dst_manifests: dict[str, tuple[bytes, str]] = {}
    upload_buffers: dict[str, bytearray] = {}

    def src_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.example.invalid":
            cdn_saw_auth.append(request.headers.get("authorization"))
            if request.url.path == "/blob-b":
                return httpx.Response(200, content=layer_b_bytes)
            return httpx.Response(404)
        if request.url.path == "/auth/token":
            assert request.headers.get("authorization", "").startswith("Basic ")
            return httpx.Response(200, json={"token": "src-tok"})
        if request.headers.get("authorization") != "Bearer src-tok":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://src.example.invalid/auth/token",service="src"'
                },
            )
        if request.url.path == "/v2/org/app/manifests/v1":
            return httpx.Response(
                200,
                content=index_manifest,
                headers={
                    "Content-Type": "application/vnd.oci.image.index.v1+json",
                    "Docker-Content-Digest": index_digest,
                },
            )
        if request.url.path == f"/v2/org/app/manifests/{child_digest}":
            return httpx.Response(
                200,
                content=child_manifest,
                headers={
                    "Content-Type": "application/vnd.oci.image.manifest.v1+json",
                    "Docker-Content-Digest": child_digest,
                },
            )
        if request.url.path == f"/v2/org/app/blobs/{config_digest}":
            return httpx.Response(200, content=config_bytes)
        if request.url.path == f"/v2/org/app/blobs/{layer_b_digest}":
            return httpx.Response(307, headers={"Location": "https://cdn.example.invalid/blob-b"})
        return httpx.Response(404)

    def dst_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"token": "dst-tok"})
        if request.headers.get("authorization") != "Bearer dst-tok":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://dst.example.invalid/token",service="dst"'
                },
            )
        if request.method == "HEAD" and request.url.path.startswith("/v2/team/vllm/blobs/"):
            digest = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200 if digest in dst_blobs else 404)
        if request.method == "POST" and request.url.path == "/v2/team/vllm/blobs/uploads/":
            uid = f"u-{len(upload_buffers) + 1}"
            upload_buffers[uid] = bytearray()
            return httpx.Response(202, headers={"Location": f"/v2/team/vllm/blobs/uploads/{uid}"})
        if request.method == "PATCH" and request.url.path.startswith("/v2/team/vllm/blobs/uploads/"):
            uid = request.url.path.rsplit("/", 1)[-1]
            upload_buffers[uid].extend(request.content)
            return httpx.Response(202, headers={"Location": request.url.path})
        if request.method == "PUT" and request.url.path.startswith("/v2/team/vllm/blobs/uploads/"):
            uid = request.url.path.rsplit("/", 1)[-1]
            digest = request.url.params["digest"]
            upload_buffers[uid].extend(request.content)
            dst_blobs[digest] = bytes(upload_buffers[uid])
            return httpx.Response(201, headers={"Docker-Content-Digest": digest})
        if request.method == "PUT" and request.url.path.startswith("/v2/team/vllm/manifests/"):
            ref = request.url.path.rsplit("/", 1)[-1]
            dst_manifests[ref] = (request.content, request.headers.get("content-type", ""))
            return httpx.Response(
                201,
                headers={"Docker-Content-Digest": f"sha256:{hashlib.sha256(request.content).hexdigest()}"},
            )
        return httpx.Response(404)

    src_ref = parse_image_ref("src.example.invalid", "org/app:v1")
    dst_ref = parse_image_ref("dst.example.invalid", "team/vllm:v1-copy")
    logs: list[str] = []

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(src_handler)) as src_client,
        httpx.AsyncClient(transport=httpx.MockTransport(dst_handler)) as dst_client,
    ):
        inspected = await inspect_image_oci(
            src_ref,
            creds=RegistryCredentials("reader", "pass123"),
            client=src_client,
        )
        assert inspected.is_multi_arch is True
        assert inspected.platforms == ["linux/arm64"]

        result = await copy_image_oci(
            src_ref,
            dst_ref,
            copy_all=True,
            src_creds=RegistryCredentials("reader", "pass123"),
            dst_creds=RegistryCredentials("writer", "dstpass456"),
            on_log=AsyncMock(side_effect=logs.append),
            src_client=src_client,
            dst_client=dst_client,
        )

    assert result.engine == "oci_http"
    assert result.digest == index_digest
    assert result.skipped_blobs == 1  # layer_a already existed on dst
    assert result.copied_blobs == 2  # config + layer_b
    assert dst_blobs[config_digest] == config_bytes
    assert dst_blobs[layer_b_digest] == layer_b_bytes
    assert child_digest in dst_manifests
    assert "v1-copy" in dst_manifests
    # Cross-origin CDN redirect must NOT receive registry Authorization header.
    assert cdn_saw_auth == [None]


# ── Skopeo Subprocess Runner (Authfile Security) ─────────────────────────


@pytest.mark.asyncio
async def test_skopeo_runner_uses_ephemeral_authfiles_not_cli_creds(monkeypatch):
    captured_cmd: list[str] = []
    authfiles_seen: list[str] = []

    class _FakeStdout:
        def __init__(self) -> None:
            self._lines = [
                b"Getting image source signatures\n",
                b"Copying blob sha256:1111111111111111111111111111111111111111111111111111111111111111 done\n",
                b"Copying config done\n",
                b"Writing manifest to image destination\n",
                b"",
            ]

        async def readline(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

    class _FakeProc:
        returncode = 0
        stdout = _FakeStdout()

        async def wait(self) -> int:
            return 0

    async def fake_exec(*args, **kwargs):
        del kwargs
        captured_cmd.extend(str(a) for a in args)
        for arg in captured_cmd:
            if arg.startswith("--src-authfile=") or arg.startswith("--dest-authfile="):
                path = arg.split("=", 1)[1]
                authfiles_seen.append(path)
                assert os.path.exists(path)
                payload = json.loads(open(path, encoding="utf-8").read())
                assert "auths" in payload
        return _FakeProc()

    monkeypatch.setattr(skopeo_runner.shutil, "which", lambda name: "/usr/bin/skopeo" if name == "skopeo" else None)
    monkeypatch.setattr(skopeo_runner.asyncio, "create_subprocess_exec", fake_exec)

    src = parse_image_ref("quay.io", "ascend/vllm-ascend:v1")
    dst = parse_image_ref("swr.cn-north-12.myhuaweicloud.com", "atlas_inference/vllm-ascend:v1")
    res = await skopeo_runner.run_skopeo_copy(
        src,
        dst,
        copy_all=True,
        src_creds=RegistryCredentials("u1", "super-secret-src"),
        dst_creds=RegistryCredentials("u2", "super-secret-dst"),
    )

    assert res.engine == "skopeo"
    assert "--all" in captured_cmd
    # Passwords MUST NEVER appear on command line.
    joined = " ".join(captured_cmd)
    assert "super-secret-src" not in joined
    assert "super-secret-dst" not in joined
    assert "--src-creds" not in joined
    assert "--dest-creds" not in joined
    assert len(authfiles_seen) == 2
    # Ephemeral authfiles must be removed once copy exits.
    for path in authfiles_seen:
        assert not os.path.exists(path)


# ── IAM Policy & API Contract Tests ──────────────────────────────────────


def test_image_transfer_iam_catalog_and_role_defaults():
    assert ROUTE_PERMISSIONS["GET /api/v1/image-transfer/runtime"] == "image.transfer.read"
    assert ROUTE_PERMISSIONS["GET /api/v1/image-transfer/tasks"] == "image.transfer.read"
    assert ROUTE_PERMISSIONS["GET /api/v1/image-transfer/tasks/{task_id}"] == "image.transfer.read"
    assert ROUTE_PERMISSIONS["POST /api/v1/image-transfer/inspect"] == "image.transfer.run"
    assert ROUTE_PERMISSIONS["POST /api/v1/image-transfer/tasks"] == "image.transfer.run"
    assert ROUTE_PERMISSIONS["POST /api/v1/image-transfer/tasks/{task_id}/cancel"] == "image.transfer.run"
    assert ROUTE_PERMISSIONS["POST /api/v1/image-transfer/tasks/{task_id}/retry"] == "image.transfer.run"
    assert ROUTE_PERMISSIONS["DELETE /api/v1/image-transfer/tasks/{task_id}"] == "image.transfer.delete"

    assert REQUIRED["image.transfer.run"] == {"image.transfer.read", "image.transfer.run"}
    assert REQUIRED["image.transfer.delete"] == {"image.transfer.read", "image.transfer.delete"}
    assert PERMISSIONS["image.transfer.read"]["level"] == "O"
    assert PERMISSIONS["image.transfer.run"]["level"] == "O"
    assert PERMISSIONS["image.transfer.delete"]["level"] == "M"

    # Admin and super_admin have default access; regular users do NOT unless delegated.
    for code in ("image.transfer.read", "image.transfer.run", "image.transfer.delete"):
        assert code not in builtin_permissions("user")
        assert code in builtin_permissions("admin")
        assert code in builtin_permissions("super_admin")


class _SyncAsAsyncSession:
    def __init__(self, sess: Session) -> None:
        self._s = sess
        self.add = sess.add

    async def __aenter__(self) -> _SyncAsAsyncSession:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._s.close()

    async def execute(self, stmt):
        return self._s.execute(stmt)

    async def scalar(self, stmt):
        return self._s.scalar(stmt)

    async def get(self, model, ident):
        return self._s.get(model, ident)

    async def delete(self, obj):
        self._s.delete(obj)

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    async def refresh(self, obj):
        self._s.refresh(obj)


@pytest_asyncio.fixture
async def sqlite_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            ActionsModulePermission.__table__,
            ImageTransferTask.__table__,
            *IAM_TABLES,
        ],
    )

    def factory() -> _SyncAsAsyncSession:
        return _SyncAsAsyncSession(Session(engine, expire_on_commit=False))

    async with factory() as db:
        db.add(User(id=1, username="ops", password_hash="-", role="admin", is_active=True))
        db.add(User(id=2, username="member", password_hash="-", role="user", is_active=True))
        await db.commit()
    yield factory
    engine.dispose()


@pytest.mark.asyncio
async def test_background_transfer_rechecks_permission_and_never_stores_secrets(
    sqlite_env, monkeypatch
):
    monkeypatch.setattr(service, "detect_skopeo", lambda: (False, None))
    called_copy = AsyncMock(
        return_value=oci_client.CopyResult(
            engine="oci_http",
            digest="sha256:" + "b" * 64,
            copied_blobs=1,
            skipped_blobs=0,
            copied_bytes=1024,
        )
    )
    monkeypatch.setattr(service, "copy_image_oci", called_copy)

    async with sqlite_env() as db:
        task = await service.create_and_start_transfer(
            db,
            source_registry="quay.io",
            source_image="ascend/vllm-ascend:v1",
            dest_registry="swr.cn-north-12.myhuaweicloud.com",
            dest_image="atlas_inference/vllm-ascend:v1",
            src_username="ephemeral-user",
            src_password="ephemeral-password-999",
            dst_username="swr-user",
            dst_password="swr-secret-888",
            actor_id=2,  # member has NO image.transfer.run permission!
            actor_username="member",
            session_factory=sqlite_env,
            spawn_background=True,
        )
        active = service._ACTIVE_TRANSFERS.get(task.id)
        assert active is not None and active.runner_task is not None
        await active.runner_task

    called_copy.assert_not_awaited()
    async with sqlite_env() as db:
        row = await db.get(ImageTransferTask, task.id)
        assert row is not None
        assert row.status == "failed"
        assert "权限" in (row.error_message or "")
        assert row.src_auth_used is True
        assert row.dst_auth_used is True
        # Ensure zero credentials exist anywhere in persisted record.
        dump = json.dumps(service.serialize_task(row, include_logs=True), ensure_ascii=False)
        assert "ephemeral-password-999" not in dump
        assert "swr-secret-888" not in dump
        assert "ephemeral-user" not in dump
        assert "swr-user" not in dump


@pytest.mark.asyncio
async def test_recover_interrupted_transfers_marks_active_rows_failed(sqlite_env):
    async with sqlite_env() as db:
        db.add(
            ImageTransferTask(
                source_ref="quay.io/a/b:1",
                source_registry="quay.io",
                source_image="a/b:1",
                dest_ref="ghcr.io/a/b:1",
                dest_registry="ghcr.io",
                dest_image="a/b:1",
                status="running",
                phase="copying",
                created_by_username="ops",
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        await db.commit()

    recovered = await service.recover_interrupted_transfers(session_factory=sqlite_env)
    assert recovered == 1

    async with sqlite_env() as db:
        rows = (await db.execute(select(ImageTransferTask))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == "failed"
        assert rows[0].finished_at is not None


def test_api_enforces_minimal_permissions_and_hides_internal_presets(monkeypatch):
    app = create_app()
    sync_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(sync_engine, tables=[ImageTransferTask.__table__])

    actor = SimpleNamespace(id=1, role="user", username="reader", is_active=True)
    access = {"permissions": ["image.transfer.read"], "authorization_version": "v1"}

    async def override_db():
        async with _SyncAsAsyncSession(Session(sync_engine, expire_on_commit=False)) as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: actor
    monkeypatch.setattr(guard, "get_current_user", AsyncMock(return_value=actor))
    monkeypatch.setattr(guard, "effective_access", AsyncMock(return_value=access))

    try:
        client = TestClient(app, headers={"Authorization": "Bearer unit-test"})

        # Read-only user sees runtime (without internal Harbor) and empty task list.
        runtime = client.get("/api/v1/image-transfer/runtime")
        assert runtime.status_code == 200
        assert all(not p["internal"] for p in runtime.json()["presets"])
        assert client.get("/api/v1/image-transfer/tasks").status_code == 200

        # Read-only user is blocked from inspect / create / delete.
        payload = {
            "source_registry": "quay.io",
            "source_image": "ascend/vllm-ascend:v1",
            "dest_registry": "swr.cn-north-12.myhuaweicloud.com",
            "dest_image": "atlas_inference/vllm-ascend:v1",
        }
        assert client.post(
            "/api/v1/image-transfer/inspect",
            json={
                "source_registry": "quay.io",
                "source_image": "ascend/vllm-ascend:v1",
            },
        ).status_code == 403
        assert client.post("/api/v1/image-transfer/tasks", json=payload).status_code == 403

        # Grant internal registry view -> Harbor preset becomes visible.
        access["permissions"] = [
            "image.transfer.read",
            "image.monitor.read",
            "image.monitor.registry.internal",
        ]
        runtime_internal = client.get("/api/v1/image-transfer/runtime")
        assert any(p["internal"] for p in runtime_internal.json()["presets"])

        # Missing read dependency even if run is listed -> denied.
        access["permissions"] = ["image.transfer.run"]
        assert client.post("/api/v1/image-transfer/tasks", json=payload).status_code == 403

        # With read + run: can create task (stub background spawn), still blocked from delete.
        orig_create = service.create_and_start_transfer

        async def _no_bg_create(db_arg, **kwargs):
            kwargs["spawn_background"] = False
            return await orig_create(db_arg, **kwargs)

        monkeypatch.setattr("api.v1.image_transfer.create_and_start_transfer", _no_bg_create)
        access["permissions"] = ["image.transfer.read", "image.transfer.run"]
        created = client.post("/api/v1/image-transfer/tasks", json=payload)
        assert created.status_code == 201
        task_id = created.json()["id"]
        assert client.delete(f"/api/v1/image-transfer/tasks/{task_id}").status_code == 403

        # Cancel queued task, then verify delete succeeds with image.transfer.delete.
        cancelled = client.post(f"/api/v1/image-transfer/tasks/{task_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        access["permissions"] = ["image.transfer.read", "image.transfer.delete"]
        deleted = client.delete(f"/api/v1/image-transfer/tasks/{task_id}")
        assert deleted.status_code == 200
        assert deleted.json()["success"] is True
    finally:
        app.dependency_overrides.clear()
        sync_engine.dispose()
