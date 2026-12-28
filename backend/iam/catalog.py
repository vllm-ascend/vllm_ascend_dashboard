"""Authoritative permission vocabulary; deployment fails on invalid declarations."""
import json
from pathlib import Path


def _load(name: str):
    return json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8"))


_entries = _load("permissions.json")
PERMISSIONS = {p["code"]: p for p in _entries}
if len(PERMISSIONS) != len(_entries):
    raise ValueError("Duplicate permission code")


def requirements(code: str, seen: tuple[str, ...] = ()) -> set[str]:
    if code in seen:
        raise ValueError(f"Circular permission dependency: {seen} -> {code}")
    result = {code}
    for parent in PERMISSIONS[code]["requires"]:
        result.update(requirements(parent, (*seen, code)))
    return result


REQUIRED = {code: requirements(code) for code in PERMISSIONS}


def builtin_permissions(role: str) -> set[str]:
    if role == "user":
        # Explicit opt-in only: new catalog entries must not expand self-registered accounts.
        return {
            "home.read",
            "home.metrics",
            "project.summary",
            "pr.summary",
            "ci.nightly.summary",
            "ci.workflow.summary",
            "daily.case.summary",
            "contributor.summary",
            "test.summary",
            "model.summary",
            "upstream.summary",
            "issue.summary",
            "code.summary",
            "main2main.read",
            "daily.overview.read",
            "ci.failure.read",
            "ci.failure.update",
            "ci.failure.update_all",
        }
    levels = {"admin": {"O", "M"}, "super_admin": {"O", "M", "D", "S"}}.get(role, set())
    return {k for k, p in PERMISSIONS.items() if p["level"] in levels}


ROUTE_PERMISSIONS: dict[str, str] = _load("routes.json")
if missing := set(ROUTE_PERMISSIONS.values()) - PERMISSIONS.keys():
    raise ValueError(f"Undeclared route permissions: {missing}")
