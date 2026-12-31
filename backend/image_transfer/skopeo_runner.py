"""Native ``skopeo copy`` subprocess runner with ephemeral 0600 authfiles."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from image_transfer.oci_client import (
    CopyResult,
    ImageTransferCancelledError,
    RegistryCredentials,
)
from image_transfer.validation import (
    ParsedImageRef,
    build_secret_redaction_values,
    sanitize_log_text,
)

LogCallback = Callable[[str], Awaitable[None]]
ProgressCallback = Callable[[str, int], Awaitable[None]]

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_DIGEST_IN_LINE_RE = re.compile(r"sha256:[a-f0-9]{64}")


def detect_skopeo() -> tuple[bool, str | None]:
    """Return ``(available, version_string)`` for the local ``skopeo`` binary."""
    binary = shutil.which("skopeo")
    if not binary:
        return False, None
    try:
        import subprocess

        completed = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        version = (completed.stdout or completed.stderr or "").strip().splitlines()
        return True, (version[0].strip() if version else "skopeo")
    except Exception:
        return True, "skopeo"


def _write_ephemeral_authfile(tmp_dir: Path, filename: str, registry: str, creds: RegistryCredentials) -> Path:
    """Write a short-lived 0600 OCI auth.json (never pass passwords on CLI args)."""
    auth_token = base64.b64encode(f"{creds.username}:{creds.password}".encode()).decode("ascii")
    auths: dict[str, dict[str, str]] = {registry: {"auth": auth_token}}
    if registry in {"docker.io", "index.docker.io", "registry-1.docker.io"}:
        auths["https://index.docker.io/v1/"] = {"auth": auth_token}
        auths["docker.io"] = {"auth": auth_token}

    path = tmp_dir / filename
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"auths": auths}, handle)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _parse_skopeo_progress(line: str, current_pct: int, seen_blobs: int) -> tuple[str, int, int]:
    lower = line.lower()
    if "getting image source signatures" in lower:
        return "inspecting", max(current_pct, 8), seen_blobs
    if "copying blob" in lower:
        seen_blobs += 1
        estimated = min(88, 12 + seen_blobs * 7)
        return "copying", max(current_pct, estimated), seen_blobs
    if "copying config" in lower:
        return "copying", max(current_pct, 92), seen_blobs
    if "writing manifest" in lower:
        return "copying", max(current_pct, 96), seen_blobs
    return "copying", current_pct, seen_blobs


async def run_skopeo_copy(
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
) -> CopyResult:
    """Execute ``skopeo copy`` asynchronously with sanitized live output and cancellation."""
    binary = shutil.which("skopeo")
    if not binary:
        raise FileNotFoundError("skopeo binary not found")

    secrets = build_secret_redaction_values(
        src_creds.username if src_creds else None,
        src_creds.password if src_creds else None,
        dst_creds.username if dst_creds else None,
        dst_creds.password if dst_creds else None,
    )

    async def _log(line: str) -> None:
        if on_log is not None:
            await on_log(sanitize_log_text(line, secrets))

    async def _progress(phase: str, pct: int) -> None:
        if on_progress is not None:
            await on_progress(phase, max(0, min(100, pct)))

    with tempfile.TemporaryDirectory(prefix="imgxfer-") as tmp:
        tmp_dir = Path(tmp)
        digest_file = tmp_dir / "digest.txt"
        cmd: list[str] = [
            binary,
            "copy",
            "--retry-times=3",
            f"--digestfile={digest_file}",
            f"--src-tls-verify={'true' if src_tls_verify else 'false'}",
            f"--dest-tls-verify={'true' if dst_tls_verify else 'false'}",
        ]
        if copy_all:
            cmd.append("--all")
        if src_creds and src_creds.provided:
            src_auth = _write_ephemeral_authfile(tmp_dir, "src-auth.json", source.registry, src_creds)
            cmd.append(f"--src-authfile={src_auth}")
        if dst_creds and dst_creds.provided:
            dst_auth = _write_ephemeral_authfile(tmp_dir, "dst-auth.json", dest.registry, dst_creds)
            cmd.append(f"--dest-authfile={dst_auth}")
        cmd.extend([source.docker_ref, dest.docker_ref])

        await _progress("inspecting", 5)
        await _log(f"[INFO] 源镜像:   {source.docker_ref}")
        await _log(f"[INFO] 目标镜像: {dest.docker_ref}")
        await _log("[INFO] 使用 skopeo 执行跨源镜像同步...")

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        cancelled = False

        async def _watch_cancel() -> None:
            nonlocal cancelled
            if cancel_event is None:
                return
            await cancel_event.wait()
            if proc.returncode is None:
                cancelled = True
                try:
                    proc.terminate()
                except ProcessLookupError:
                    return
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass

        cancel_task = asyncio.create_task(_watch_cancel()) if cancel_event is not None else None
        current_pct = 5
        seen_blobs = 0
        last_error_line = ""
        discovered_digest: str | None = None

        try:
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                decoded = raw_line.decode("utf-8", errors="replace")
                decoded = _ANSI_RE.sub("", decoded)
                # skopeo progress lines may contain \r; keep meaningful segments.
                for segment in decoded.replace("\r", "\n").splitlines():
                    cleaned = segment.strip()
                    if not cleaned:
                        continue
                    safe_line = sanitize_log_text(cleaned, secrets)
                    await _log(safe_line)
                    last_error_line = safe_line
                    match = _DIGEST_IN_LINE_RE.search(safe_line)
                    if match:
                        discovered_digest = match.group(0)
                    phase, current_pct, seen_blobs = _parse_skopeo_progress(
                        safe_line, current_pct, seen_blobs
                    )
                    await _progress(phase, current_pct)

            return_code = await proc.wait()
        finally:
            if cancel_task is not None:
                cancel_task.cancel()
                try:
                    await cancel_task
                except asyncio.CancelledError:
                    pass

        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            raise ImageTransferCancelledError("任务已取消")

        if return_code != 0:
            detail = last_error_line or f"skopeo copy 退出码 {return_code}"
            raise RuntimeError(f"skopeo 同步失败：{detail}")

        if digest_file.exists():
            file_digest = digest_file.read_text(encoding="utf-8").strip()
            if file_digest:
                discovered_digest = file_digest

        await _progress("succeeded", 100)
        await _log(f"[INFO] 同步完成: {dest.docker_ref}")
        return CopyResult(
            engine="skopeo",
            digest=discovered_digest,
            copied_blobs=seen_blobs,
            skipped_blobs=0,
            copied_bytes=0,
        )
