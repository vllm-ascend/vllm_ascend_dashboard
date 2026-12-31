"""Pure-Python async OCI Registry v2 inspect and streaming copy client.

Used as an automatic fallback when the ``skopeo`` CLI is not installed in the
current runtime, and for lightweight manifest inspection.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse, urlsplit, urlunsplit

import httpx

from image_transfer.validation import ParsedImageRef

ACCEPT_MANIFEST_HEADERS = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.v1+prettyjws",
    ]
)

INDEX_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)

MONOLITHIC_UPLOAD_LIMIT = 4 * 1024 * 1024  # 4 MiB
UPLOAD_CHUNK_SIZE = 16 * 1024 * 1024  # 16 MiB
DEFAULT_TIMEOUT = httpx.Timeout(connect=20.0, read=120.0, write=120.0, pool=30.0)

LogCallback = Callable[[str], Awaitable[None]]
ProgressCallback = Callable[[str, int], Awaitable[None]]

_CHALLENGE_PARAM_RE = re.compile(r'([a-zA-Z0-9_]+)\s*=\s*(?:"([^"]*)"|([^,\s]*))')


class ImageTransferCancelledError(Exception):
    """Raised when a running image transfer is cancelled by the user."""


class OCIRegistryError(RuntimeError):
    """Raised when an OCI registry returns an unexpected error."""


@dataclass(frozen=True, slots=True)
class RegistryCredentials:
    username: str | None = None
    password: str | None = None

    @property
    def provided(self) -> bool:
        return bool((self.username or "").strip() and self.password)

    def basic_header(self) -> str | None:
        if not self.provided:
            return None
        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode("ascii")
        return f"Basic {token}"


@dataclass(frozen=True, slots=True)
class InspectResult:
    ref: str
    media_type: str
    digest: str
    is_multi_arch: bool
    platforms: list[str]
    layer_count: int | None
    total_size_bytes: int | None


@dataclass(frozen=True, slots=True)
class CopyResult:
    engine: str
    digest: str | None
    copied_blobs: int
    skipped_blobs: int
    copied_bytes: int


def parse_www_authenticate(header_value: str) -> tuple[str, dict[str, str]]:
    """Parse ``WWW-Authenticate`` scheme and parameters (Bearer / Basic)."""
    raw = (header_value or "").strip()
    if not raw:
        return "", {}
    parts = raw.split(None, 1)
    scheme = parts[0].lower()
    if len(parts) == 1:
        return scheme, {}
    params: dict[str, str] = {}
    for match in _CHALLENGE_PARAM_RE.finditer(parts[1]):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        params[key] = val
    return scheme, params


def _append_query_param(url: str, key: str, value: str) -> str:
    split = urlsplit(url)
    extra = urlencode({key: value})
    query = f"{split.query}&{extra}" if split.query else extra
    return urlunsplit((split.scheme, split.netloc, split.path, query, split.fragment))


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MiB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GiB"


def _same_origin(url_a: str, url_b: str) -> bool:
    a, b = urlparse(url_a), urlparse(url_b)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


class _RegistrySession:
    """Thin authenticated OCI v2 HTTP client for one registry endpoint."""

    def __init__(
        self,
        api_host: str,
        *,
        creds: RegistryCredentials | None = None,
        tls_verify: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_host = api_host
        self.base_url = f"https://{api_host}"
        self.creds = creds or RegistryCredentials()
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            verify=tls_verify,
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=False,
        )
        self._tokens: dict[str, str] = {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def _auth_headers(self, scope_key: str) -> dict[str, str]:
        token = self._tokens.get(scope_key)
        if token:
            return {"Authorization": token}
        return {}

    async def _authenticate(self, challenge: str, scope_key: str) -> str:
        scheme, params = parse_www_authenticate(challenge)
        if scheme == "basic":
            basic = self.creds.basic_header()
            if not basic:
                raise OCIRegistryError(f"仓库 {self.api_host} 需要认证，请填写用户名与密码")
            self._tokens[scope_key] = basic
            return basic
        if scheme != "bearer" or not params.get("realm"):
            basic = self.creds.basic_header()
            if basic:
                self._tokens[scope_key] = basic
                return basic
            raise OCIRegistryError(f"仓库 {self.api_host} 认证失败，请检查账号凭据或仓库权限")

        realm = params["realm"]
        query: dict[str, str] = {}
        if params.get("service"):
            query["service"] = params["service"]
        if params.get("scope"):
            query["scope"] = params["scope"]
        headers: dict[str, str] = {}
        basic = self.creds.basic_header()
        if basic:
            headers["Authorization"] = basic

        resp = await self.client.get(realm, params=query, headers=headers, follow_redirects=True)
        if resp.status_code in (401, 403):
            raise OCIRegistryError(f"仓库 {self.api_host} 认证被拒绝（HTTP {resp.status_code}），请检查用户名/密码或权限")
        if resp.status_code >= 400:
            raise OCIRegistryError(f"获取仓库 {self.api_host} 访问令牌失败（HTTP {resp.status_code}）")
        payload = resp.json()
        token = payload.get("token") or payload.get("access_token")
        if not token:
            raise OCIRegistryError(f"仓库 {self.api_host} 返回的令牌格式无效")
        auth_val = f"Bearer {token}"
        self._tokens[scope_key] = auth_val
        return auth_val

    async def request(
        self,
        method: str,
        url_or_path: str,
        *,
        scope_key: str,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        url = url_or_path if url_or_path.startswith("http") else urljoin(self.base_url + "/", url_or_path.lstrip("/"))
        req_headers = dict(headers or {})
        if _same_origin(url, self.base_url):
            req_headers.update(self._auth_headers(scope_key))

        resp = await self.client.request(method, url, headers=req_headers, content=content)
        if resp.status_code == 401 and _same_origin(url, self.base_url):
            challenge = resp.headers.get("www-authenticate", "")
            auth_val = await self._authenticate(challenge, scope_key)
            retry_headers = dict(headers or {})
            retry_headers["Authorization"] = auth_val
            resp = await self.client.request(method, url, headers=retry_headers, content=content)
        return resp

    async def get_manifest(self, repository: str, reference: str) -> tuple[bytes, str, str]:
        scope_key = f"pull:{repository}"
        path = f"/v2/{repository}/manifests/{reference}"
        resp = await self.request(
            "GET",
            path,
            scope_key=scope_key,
            headers={"Accept": ACCEPT_MANIFEST_HEADERS},
        )
        if resp.status_code == 404:
            raise OCIRegistryError(f"源镜像不存在：{self.api_host}/{repository}:{reference}")
        if resp.status_code in (401, 403):
            raise OCIRegistryError(f"无权拉取镜像 {self.api_host}/{repository}（HTTP {resp.status_code}）")
        if resp.status_code >= 400:
            raise OCIRegistryError(f"拉取 Manifest 失败（HTTP {resp.status_code}）：{resp.text[:200]}")

        raw = resp.content
        media_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip()
        if not media_type:
            try:
                media_type = str(json.loads(raw).get("mediaType") or "")
            except Exception:
                media_type = "application/vnd.docker.distribution.manifest.v2+json"
        digest = (resp.headers.get("docker-content-digest") or "").strip()
        if not digest:
            digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        return raw, media_type, digest

    async def blob_exists(self, repository: str, digest: str) -> bool:
        scope_key = f"push:{repository}"
        resp = await self.request("HEAD", f"/v2/{repository}/blobs/{digest}", scope_key=scope_key)
        return resp.status_code == 200

    async def try_mount_blob(self, dst_repo: str, src_repo: str, digest: str) -> bool:
        scope_key = f"push:{dst_repo}"
        path = f"/v2/{dst_repo}/blobs/uploads/?{urlencode({'mount': digest, 'from': src_repo})}"
        resp = await self.request("POST", path, scope_key=scope_key)
        return resp.status_code == 201

    async def start_blob_upload(self, repository: str) -> str:
        scope_key = f"push:{repository}"
        resp = await self.request("POST", f"/v2/{repository}/blobs/uploads/", scope_key=scope_key)
        if resp.status_code not in (200, 202):
            raise OCIRegistryError(
                f"目标仓库 {self.api_host}/{repository} 初始化上传失败（HTTP {resp.status_code}）：{resp.text[:200]}"
            )
        location = resp.headers.get("location")
        if not location:
            raise OCIRegistryError(f"目标仓库 {self.api_host} 未返回上传 Location")
        return urljoin(self.base_url + "/", location)

    async def put_manifest(self, repository: str, reference: str, raw: bytes, media_type: str) -> str:
        scope_key = f"push:{repository}"
        resp = await self.request(
            "PUT",
            f"/v2/{repository}/manifests/{reference}",
            scope_key=scope_key,
            headers={"Content-Type": media_type},
            content=raw,
        )
        if resp.status_code not in (200, 201, 202):
            raise OCIRegistryError(
                f"推送 Manifest 到 {self.api_host}/{repository}:{reference} 失败（HTTP {resp.status_code}）：{resp.text[:200]}"
            )
        digest = (resp.headers.get("docker-content-digest") or "").strip()
        return digest or f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _format_platform(platform: dict[str, Any] | None) -> str:
    if not isinstance(platform, dict):
        return "unknown"
    os_name = str(platform.get("os") or "unknown")
    arch = str(platform.get("architecture") or "unknown")
    variant = str(platform.get("variant") or "")
    return f"{os_name}/{arch}/{variant}" if variant else f"{os_name}/{arch}"


async def inspect_image_oci(
    source: ParsedImageRef,
    *,
    creds: RegistryCredentials | None = None,
    tls_verify: bool = True,
    client: httpx.AsyncClient | None = None,
) -> InspectResult:
    session = _RegistrySession(source.api_host, creds=creds, tls_verify=tls_verify, client=client)
    try:
        raw, media_type, digest = await session.get_manifest(source.api_repository, source.reference)
        doc = json.loads(raw)
        manifests = doc.get("manifests")
        if isinstance(manifests, list) and (media_type in INDEX_MEDIA_TYPES or manifests):
            platforms: list[str] = []
            for entry in manifests:
                if not isinstance(entry, dict):
                    continue
                label = _format_platform(entry.get("platform"))
                if label != "unknown/unknown" and label not in platforms:
                    platforms.append(label)
            return InspectResult(
                ref=source.full_ref,
                media_type=media_type,
                digest=digest,
                is_multi_arch=True,
                platforms=platforms,
                layer_count=None,
                total_size_bytes=None,
            )

        layers = doc.get("layers") if isinstance(doc.get("layers"), list) else []
        config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
        total_size = int(config.get("size") or 0) + sum(
            int(layer.get("size") or 0) for layer in layers if isinstance(layer, dict)
        )
        return InspectResult(
            ref=source.full_ref,
            media_type=media_type,
            digest=digest,
            is_multi_arch=False,
            platforms=[],
            layer_count=len(layers),
            total_size_bytes=total_size,
        )
    finally:
        await session.aclose()


async def _stream_single_blob(
    src: _RegistrySession,
    dst: _RegistrySession,
    *,
    src_repo: str,
    dst_repo: str,
    digest: str,
    expected_size: int | None,
    cancel_event: asyncio.Event | None,
) -> int:
    if cancel_event and cancel_event.is_set():
        raise ImageTransferCancelledError("任务已取消")

    scope_pull = f"pull:{src_repo}"
    scope_push = f"push:{dst_repo}"
    blob_url = urljoin(src.base_url + "/", f"/v2/{src_repo}/blobs/{digest}")

    # Resolve auth & optional redirect without leaking Authorization to CDN/OBS/S3.
    headers = src._auth_headers(scope_pull)
    stream_url = blob_url
    stream_headers = dict(headers)

    # Open upload session on destination, then open source blob stream ONCE
    # (handling 401 and 30x redirects explicitly without leaking Authorization to CDN/OBS).
    upload_url = await dst.start_blob_upload(dst_repo)

    total_written = 0
    async with AsyncExitStack() as stack:
        resp: httpx.Response | None = None
        for _ in range(5):
            candidate = await stack.enter_async_context(
                src.client.stream("GET", stream_url, headers=stream_headers)
            )
            if candidate.status_code == 401 and _same_origin(stream_url, src.base_url):
                auth_val = await src._authenticate(
                    candidate.headers.get("www-authenticate", ""), scope_pull
                )
                await candidate.aclose()
                stream_headers = {"Authorization": auth_val}
                continue
            if candidate.status_code in (301, 302, 303, 307, 308):
                loc = candidate.headers.get("location")
                await candidate.aclose()
                if not loc:
                    raise OCIRegistryError(f"下载 Blob {digest[:19]} 重定向缺少 Location")
                next_url = urljoin(stream_url, loc)
                stream_headers = stream_headers if _same_origin(next_url, stream_url) else {}
                stream_url = next_url
                continue
            if candidate.status_code >= 400:
                status_code = candidate.status_code
                await candidate.aclose()
                raise OCIRegistryError(
                    f"拉取源 Blob {digest[:19]} 失败（HTTP {status_code}）"
                )
            resp = candidate
            break

        if resp is None:
            raise OCIRegistryError(f"下载源 Blob {digest[:19]} 重定向次数过多")

        # Fast path for small blobs (configs / small layers): monolithic PUT.
        if expected_size is not None and expected_size <= MONOLITHIC_UPLOAD_LIMIT:
            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=256 * 1024):
                if cancel_event and cancel_event.is_set():
                    raise ImageTransferCancelledError("任务已取消")
                buf.extend(chunk)
            final_url = _append_query_param(upload_url, "digest", digest)
            put_resp = await dst.request(
                "PUT",
                final_url,
                scope_key=scope_push,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(buf)),
                },
                content=bytes(buf),
            )
            if put_resp.status_code not in (200, 201, 202):
                raise OCIRegistryError(
                    f"上传 Blob {digest[:19]} 失败（HTTP {put_resp.status_code}）：{put_resp.text[:200]}"
                )
            return len(buf)

        # Streaming chunked PATCH upload for large layers (keeps RAM bounded).
        chunk_buf = bytearray()
        offset = 0

        async def _flush_chunk() -> None:
            nonlocal upload_url, offset
            if not chunk_buf:
                return
            payload = bytes(chunk_buf)
            chunk_buf.clear()
            end_byte = offset + len(payload) - 1
            patch_resp = await dst.request(
                "PATCH",
                upload_url,
                scope_key=scope_push,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(payload)),
                    "Content-Range": f"{offset}-{end_byte}",
                },
                content=payload,
            )
            if patch_resp.status_code not in (200, 202, 204):
                raise OCIRegistryError(
                    f"分片上传 Blob {digest[:19]} 失败（HTTP {patch_resp.status_code}）：{patch_resp.text[:200]}"
                )
            next_loc = patch_resp.headers.get("location")
            if next_loc:
                upload_url = urljoin(dst.base_url + "/", next_loc)
            offset += len(payload)

        async for part in resp.aiter_bytes(chunk_size=512 * 1024):
            if cancel_event and cancel_event.is_set():
                raise ImageTransferCancelledError("任务已取消")
            chunk_buf.extend(part)
            total_written += len(part)
            if len(chunk_buf) >= UPLOAD_CHUNK_SIZE:
                await _flush_chunk()

        await _flush_chunk()

    final_url = _append_query_param(upload_url, "digest", digest)
    finish_resp = await dst.request(
        "PUT",
        final_url,
        scope_key=scope_push,
        headers={"Content-Length": "0"},
        content=b"",
    )
    if finish_resp.status_code not in (200, 201, 202):
        raise OCIRegistryError(
            f"提交 Blob {digest[:19]} 失败（HTTP {finish_resp.status_code}）：{finish_resp.text[:200]}"
        )
    return total_written


async def copy_image_oci(
    source: ParsedImageRef,
    dest: ParsedImageRef,
    *,
    copy_all: bool = True,
    src_creds: RegistryCredentials | None = None,
    dst_creds: RegistryCredentials | None = None,
    src_tls_verify: bool = True,
    dst_tls_verify: bool = True,
    on_log: LogCallback | None = None,
    on_progress: ProgressCallback | None = None,
    cancel_event: asyncio.Event | None = None,
    src_client: httpx.AsyncClient | None = None,
    dst_client: httpx.AsyncClient | None = None,
) -> CopyResult:
    """Copy a single-arch or multi-arch image via standard OCI Registry v2 HTTP APIs."""

    async def _log(msg: str) -> None:
        if on_log is not None:
            await on_log(msg)

    async def _progress(phase: str, pct: int) -> None:
        if on_progress is not None:
            await on_progress(phase, max(0, min(100, pct)))

    src = _RegistrySession(
        source.api_host, creds=src_creds, tls_verify=src_tls_verify, client=src_client
    )
    dst = _RegistrySession(
        dest.api_host, creds=dst_creds, tls_verify=dst_tls_verify, client=dst_client
    )
    copied_blobs = 0
    skipped_blobs = 0
    copied_bytes = 0
    seen_blobs: set[str] = set()

    async def _copy_manifest_tree(
        src_ref: str,
        dst_ref: str,
        *,
        allow_index: bool,
        pct_start: int,
        pct_end: int,
    ) -> str:
        nonlocal copied_blobs, skipped_blobs, copied_bytes
        if cancel_event and cancel_event.is_set():
            raise ImageTransferCancelledError("任务已取消")

        raw, media_type, manifest_digest = await src.get_manifest(source.api_repository, src_ref)
        doc = json.loads(raw)
        manifests = doc.get("manifests")

        if isinstance(manifests, list) and (media_type in INDEX_MEDIA_TYPES or manifests):
            if allow_index:
                await _log(f"[INFO] 检测到多架构索引（{len(manifests)} 个子 Manifest），按 --all 完整同步")
                span = max(1, pct_end - pct_start - 4)
                for idx, entry in enumerate(manifests):
                    if not isinstance(entry, dict) or not entry.get("digest"):
                        continue
                    child_digest = str(entry["digest"])
                    platform_label = _format_platform(entry.get("platform"))
                    await _log(f"[INFO] 同步子镜像 ({idx + 1}/{len(manifests)}): {platform_label} ({child_digest[:19]})")
                    c_start = pct_start + int(span * idx / max(1, len(manifests)))
                    c_end = pct_start + int(span * (idx + 1) / max(1, len(manifests)))
                    await _copy_manifest_tree(
                        child_digest,
                        child_digest,
                        allow_index=True,
                        pct_start=c_start,
                        pct_end=c_end,
                    )
                pushed_digest = await dst.put_manifest(dest.api_repository, dst_ref, raw, media_type)
                await _log(f"[INFO] 已写入多架构索引 Manifest：{pushed_digest}")
                await _progress("copying", pct_end)
                return pushed_digest

            # Single-arch mode on a manifest list: pick linux/amd64 or linux/arm64 or first non-unknown.
            chosen = next(
                (
                    entry
                    for entry in manifests
                    if isinstance(entry, dict)
                    and entry.get("digest")
                    and (entry.get("platform") or {}).get("os") == "linux"
                    and (entry.get("platform") or {}).get("architecture") in {"arm64", "amd64"}
                ),
                next((entry for entry in manifests if isinstance(entry, dict) and entry.get("digest")), None),
            )
            if chosen is None:
                raise OCIRegistryError("多架构索引中未找到可复制的子镜像")
            platform_label = _format_platform(chosen.get("platform"))
            await _log(f"[INFO] 单架构模式：选择 {platform_label} ({str(chosen['digest'])[:19]})")
            return await _copy_manifest_tree(
                str(chosen["digest"]),
                dst_ref,
                allow_index=False,
                pct_start=pct_start,
                pct_end=pct_end,
            )

        # Single image manifest: collect config + layers.
        blobs: list[tuple[str, int | None, str]] = []
        config = doc.get("config")
        if isinstance(config, dict) and config.get("digest"):
            blobs.append((str(config["digest"]), int(config["size"]) if config.get("size") is not None else None, "config"))
        for layer in doc.get("layers") or []:
            if isinstance(layer, dict) and layer.get("digest"):
                blobs.append((str(layer["digest"]), int(layer["size"]) if layer.get("size") is not None else None, "layer"))

        total_blobs = len(blobs)
        for idx, (blob_digest, blob_size, kind) in enumerate(blobs, start=1):
            if cancel_event and cancel_event.is_set():
                raise ImageTransferCancelledError("任务已取消")
            if blob_digest in seen_blobs:
                continue
            seen_blobs.add(blob_digest)
            size_label = f" ({_format_bytes(blob_size)})" if blob_size is not None else ""
            if await dst.blob_exists(dest.api_repository, blob_digest):
                skipped_blobs += 1
                await _log(f"[SKIP] {kind} {idx}/{total_blobs} {blob_digest[:19]}{size_label} 已存在于目标仓库")
            elif source.api_host == dest.api_host and await dst.try_mount_blob(
                dest.api_repository, source.api_repository, blob_digest
            ):
                skipped_blobs += 1
                await _log(f"[MOUNT] {kind} {idx}/{total_blobs} {blob_digest[:19]}{size_label} 同源跨仓库秒传")
            else:
                await _log(f"[COPY] {kind} {idx}/{total_blobs} {blob_digest[:19]}{size_label} 传输中...")
                written = await _stream_single_blob(
                    src,
                    dst,
                    src_repo=source.api_repository,
                    dst_repo=dest.api_repository,
                    digest=blob_digest,
                    expected_size=blob_size,
                    cancel_event=cancel_event,
                )
                copied_blobs += 1
                copied_bytes += written
                await _log(f"[DONE] {kind} {idx}/{total_blobs} {blob_digest[:19]} ({_format_bytes(written)})")

            pct = pct_start + int((pct_end - pct_start) * idx / max(1, total_blobs))
            await _progress("copying", min(pct, 96))

        pushed_digest = await dst.put_manifest(dest.api_repository, dst_ref, raw, media_type)
        await _log(f"[INFO] 已写入 Manifest：{pushed_digest}")
        return pushed_digest or manifest_digest

    try:
        await _progress("inspecting", 5)
        await _log(f"[INFO] 源镜像:   {source.docker_ref}")
        await _log(f"[INFO] 目标镜像: {dest.docker_ref}")
        digest = await _copy_manifest_tree(
            source.reference,
            dest.reference,
            allow_index=copy_all,
            pct_start=8,
            pct_end=98,
        )
        await _progress("succeeded", 100)
        await _log(
            f"[INFO] 同步完成: {dest.docker_ref}（新传 {copied_blobs} 层 / 复用 {skipped_blobs} 层 / {_format_bytes(copied_bytes)}）"
        )
        return CopyResult(
            engine="oci_http",
            digest=digest,
            copied_blobs=copied_blobs,
            skipped_blobs=skipped_blobs,
            copied_bytes=copied_bytes,
        )
    finally:
        await src.aclose()
        await dst.aclose()
