"""Validation, normalization, preset registries, and log sanitization for image transfers."""
from __future__ import annotations

import base64
import ipaddress
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from image_build_monitor.registry_sources import GREEN_HARBOR_REPO

_DOCKER_PREFIX_RE = re.compile(r"^docker://", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_REPO_SEGMENT_RE = re.compile(r"^[a-z0-9]+(?:(?:[._-]|__)[a-z0-9]+)*$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s\"',;]+"
)
_CREDS_FLAG_RE = re.compile(r"(?i)(--(?:src-|dest-)?creds(?:=|\s+))[^\s\"']+")

_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_BLOCKED_METADATA_IPS = frozenset({"100.100.100.200", "169.254.169.254"})

_GREEN_HARBOR_HOST = GREEN_HARBOR_REPO.split("/", 1)[0].lower()

PUBLIC_REGISTRY_PRESETS: tuple[dict[str, Any], ...] = (
    {"registry": "quay.io", "label": "Quay.io", "group": "公网镜像源", "internal": False},
    {
        "registry": "swr.cn-north-12.myhuaweicloud.com",
        "label": "华为云 SWR 华北-乌兰察布（cn-north-12）",
        "group": "华为云 SWR",
        "internal": False,
    },
    {
        "registry": "swr.cn-north-4.myhuaweicloud.com",
        "label": "华为云 SWR 华北-北京四（cn-north-4）",
        "group": "华为云 SWR",
        "internal": False,
    },
    {
        "registry": "swr.cn-south-1.myhuaweicloud.com",
        "label": "华为云 SWR 华南-广州（cn-south-1）",
        "group": "华为云 SWR",
        "internal": False,
    },
    {
        "registry": "swr.cn-east-3.myhuaweicloud.com",
        "label": "华为云 SWR 华东-上海一（cn-east-3）",
        "group": "华为云 SWR",
        "internal": False,
    },
    {"registry": "ghcr.io", "label": "GitHub Container Registry", "group": "公网镜像源", "internal": False},
    {"registry": "docker.io", "label": "Docker Hub", "group": "公网镜像源", "internal": False},
    {"registry": "m.daocloud.io", "label": "DaoCloud 镜像代理", "group": "公网镜像源", "internal": False},
    {"registry": "quay.nju.edu.cn", "label": "NJU Quay 镜像", "group": "公网镜像源", "internal": False},
)

INTERNAL_REGISTRY_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "registry": _GREEN_HARBOR_HOST,
        "label": "绿区 Harbor",
        "group": "内部镜像源",
        "internal": True,
    },
)


def list_registry_presets(*, include_internal: bool) -> list[dict[str, Any]]:
    presets = list(PUBLIC_REGISTRY_PRESETS)
    if include_internal:
        presets.extend(INTERNAL_REGISTRY_PRESETS)
    return [dict(item) for item in presets]


@dataclass(frozen=True, slots=True)
class ParsedImageRef:
    registry: str
    repository: str
    reference: str  # tag (e.g. "latest") or digest ("sha256:...")
    is_digest: bool

    @property
    def image(self) -> str:
        sep = "@" if self.is_digest else ":"
        return f"{self.repository}{sep}{self.reference}"

    @property
    def full_ref(self) -> str:
        return f"{self.registry}/{self.image}"

    @property
    def docker_ref(self) -> str:
        return f"docker://{self.full_ref}"

    @property
    def api_host(self) -> str:
        if self.registry in {"docker.io", "index.docker.io"}:
            return "registry-1.docker.io"
        return self.registry

    @property
    def api_repository(self) -> str:
        if self.registry in {"docker.io", "index.docker.io", "registry-1.docker.io"} and "/" not in self.repository:
            return f"library/{self.repository}"
        return self.repository


def _validate_registry_host(raw_registry: str, *, field_label: str) -> str:
    value = _DOCKER_PREFIX_RE.sub("", (raw_registry or "").strip()).rstrip("/")
    if not value:
        raise ValueError(f"{field_label}不能为空")
    if len(value) > 255:
        raise ValueError(f"{field_label}长度不能超过 255 个字符")
    if _CONTROL_OR_SPACE_RE.search(value) or _SCHEME_RE.match(value):
        raise ValueError(f"{field_label}格式无效，请仅填写仓库域名或 域名:端口")
    if "/" in value or "?" in value or "#" in value or "@" in value or value.startswith("-"):
        raise ValueError(f"{field_label}格式无效，请仅填写仓库域名或 域名:端口")

    lower = value.lower()
    host = lower
    port_str: str | None = None

    if lower.startswith("["):
        if "]" not in lower:
            raise ValueError(f"{field_label} IPv6 地址格式无效")
        end_idx = lower.index("]")
        host = lower[1:end_idx]
        rest = lower[end_idx + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise ValueError(f"{field_label}端口格式无效")
            port_str = rest[1:]
    elif ":" in lower:
        host, port_str = lower.rsplit(":", 1)

    if port_str is not None:
        if not port_str.isdigit():
            raise ValueError(f"{field_label}端口必须为数字")
        port_num = int(port_str)
        if not 1 <= port_num <= 65535:
            raise ValueError(f"{field_label}端口范围必须为 1–65535")

    if not host or host in _BLOCKED_METADATA_HOSTS:
        raise ValueError(f"{field_label}地址不允许访问")

    # Check IP literals (block cloud metadata / link-local / unspecified addresses).
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if (
            str(ip_obj) in _BLOCKED_METADATA_IPS
            or ip_obj.is_link_local
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
        ):
            raise ValueError(f"{field_label}地址不允许访问")
        return f"[{ip_obj}]:{port_str}" if (ip_obj.version == 6 and port_str) else (
            f"[{ip_obj}]" if ip_obj.version == 6 else (f"{ip_obj}:{port_str}" if port_str else str(ip_obj))
        )

    labels = host.split(".")
    if any(not _HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise ValueError(f"{field_label}域名格式无效")
    if len(labels) == 1 and port_str is None and host != "localhost":
        raise ValueError(f"{field_label}需要完整的仓库域名（如 quay.io 或 swr.cn-north-12.myhuaweicloud.com）")
    return lower


def _parse_image_path(raw_image: str, *, field_label: str) -> tuple[str, str, bool]:
    value = (raw_image or "").strip().lstrip("/")
    if not value:
        raise ValueError(f"{field_label}不能为空")
    if len(value) > 512:
        raise ValueError(f"{field_label}长度不能超过 512 个字符")
    if _CONTROL_OR_SPACE_RE.search(value) or "?" in value or "#" in value or "\\" in value:
        raise ValueError(f"{field_label}包含非法字符")
    if value.startswith("-"):
        raise ValueError(f"{field_label}不能以 '-' 开头")

    is_digest = False
    if "@" in value:
        repo_and_opt_tag, digest = value.split("@", 1)
        if not _DIGEST_RE.match(digest):
            raise ValueError(f"{field_label}摘要格式无效，应为 @sha256:<64位十六进制>")
        repo = repo_and_opt_tag.split(":", 1)[0] if ":" in repo_and_opt_tag else repo_and_opt_tag
        reference = digest
        is_digest = True
    elif ":" in value:
        repo, tag = value.rsplit(":", 1)
        if not _TAG_RE.match(tag):
            raise ValueError(f"{field_label}标签格式无效：{tag}")
        reference = tag
    else:
        raise ValueError(f"{field_label}必须包含明确标签（如 :tag）或摘要（@sha256:...）")

    segments = repo.split("/")
    if not segments or any(not seg or seg in {".", ".."} or not _REPO_SEGMENT_RE.match(seg) for seg in segments):
        raise ValueError(f"{field_label}仓库路径格式无效（仅支持小写字母、数字、.、_、- 和 /）")
    return repo, reference, is_digest


def parse_image_ref(
    registry: str,
    image: str,
    *,
    role_label: str = "镜像",
) -> ParsedImageRef:
    """Parse and strictly validate (registry, image:tag) into a normalized ParsedImageRef."""
    clean_reg = _DOCKER_PREFIX_RE.sub("", (registry or "").strip()).rstrip("/")
    clean_img = _DOCKER_PREFIX_RE.sub("", (image or "").strip()).lstrip("/")

    # Support callers passing a full reference in `image` when `registry` is empty.
    if not clean_reg and "/" in clean_img:
        first, rest = clean_img.split("/", 1)
        if "." in first or ":" in first or first == "localhost":
            clean_reg = first
            clean_img = rest

    validated_registry = _validate_registry_host(clean_reg, field_label=f"{role_label}源")
    # Strip duplicated leading registry prefix if user pasted full ref into image box.
    prefix = f"{validated_registry}/"
    if clean_img.lower().startswith(prefix):
        clean_img = clean_img[len(prefix) :]

    repository, reference, is_digest = _parse_image_path(clean_img, field_label=f"{role_label}路径与标签")
    return ParsedImageRef(
        registry=validated_registry,
        repository=repository,
        reference=reference,
        is_digest=is_digest,
    )


def sanitize_log_text(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Redact any credentials, base64 Basic tokens, or Authorization headers from logs."""
    if not text:
        return ""
    result = _AUTH_HEADER_RE.sub(r"\1***", text)
    result = _CREDS_FLAG_RE.sub(r"\1***", result)
    for secret in secrets:
        if not secret:
            continue
        if len(secret) >= 2:
            result = result.replace(secret, "***")
    return result


def build_secret_redaction_values(
    src_username: str | None,
    src_password: str | None,
    dst_username: str | None,
    dst_password: str | None,
) -> list[str]:
    values: list[str] = []
    for user, pwd in ((src_username, src_password), (dst_username, dst_password)):
        if pwd:
            values.append(pwd)
            if user:
                raw = f"{user}:{pwd}".encode()
                values.append(base64.b64encode(raw).decode("ascii"))
    return values


def build_skopeo_script(
    source: ParsedImageRef,
    dest: ParsedImageRef,
    *,
    copy_all: bool = True,
    src_tls_verify: bool = True,
    dst_tls_verify: bool = True,
) -> str:
    """Generate a reproducible shell script matching the user's skopeo workflow (zero secrets)."""
    flags: list[str] = []
    if copy_all:
        flags.append("--all")
    if not src_tls_verify:
        flags.append("--src-tls-verify=false")
    if not dst_tls_verify:
        flags.append("--dest-tls-verify=false")
    flags_str = (" " + " ".join(flags)) if flags else ""

    return "\n".join(
        [
            "#!/bin/bash",
            "# 跨源同步容器镜像",
            "set -euo pipefail",
            "",
            f"export SRC_REG={shlex.quote(source.registry)}",
            f"export SRC_IMAGE={shlex.quote(source.image)}",
            f"export DST_REG={shlex.quote(dest.registry)}",
            f"export DST_IMAGE={shlex.quote(dest.image)}",
            "",
            'SRC_REF="docker://${SRC_REG}/${SRC_IMAGE}"',
            'DST_REF="docker://${DST_REG}/${DST_IMAGE}"',
            "",
            "# 私有仓库请先登录：",
            '# skopeo login "${SRC_REG}"',
            '# skopeo login "${DST_REG}"',
            "",
            f'skopeo copy{flags_str} "${{SRC_REF}}" "${{DST_REF}}"',
        ]
    )
