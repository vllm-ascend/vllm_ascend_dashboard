"""Contract checks against the actual FastAPI application. No live infrastructure."""
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET", "testing-only-iam-policy-contract-0123456789")

from api.deps import get_current_user, get_db
from api.main import create_app
from api.v1 import ci, community_overview
from iam import guard
from iam.catalog import PERMISSIONS, REQUIRED, ROUTE_PERMISSIONS, builtin_permissions
from image_build_monitor.service import ImageBuildMonitorService

OVERVIEW_ROUTES = {
    "GET /api/v1/community/overview/workflows",
    "GET /api/v1/community/overview/models",
    "GET /api/v1/community/overview/status",
    "GET /api/v1/community/overview/activity/{project}",
}


def test_every_registered_api_has_an_explicit_policy():
    menus = json.loads((Path(__file__).resolve().parents[2] / "frontend/src/permissions.json").read_text("utf-8"))
    assert len(menus) == len(set(menus.values())) == 42
    assert all(code.endswith(".read") and code in builtin_permissions("super_admin") for code in menus.values())
    assert sum(code in builtin_permissions("admin") for code in menus.values()) == 37
    paths = create_app().openapi()["paths"]
    methods = {"get", "post", "patch", "put", "delete", "head", "options"}
    actual = {f"{m.upper()} {path}" for path, spec in paths.items() for m in spec if m in methods}
    assert actual == set(ROUTE_PERMISSIONS)
    assert not builtin_permissions("invalid")
    for code, rule in PERMISSIONS.items():
        if rule["level"] in {"O", "D"}:
            assert all(PERMISSIONS[k]["level"] in {"O", "D"} for k in REQUIRED[code])
    assert "iam.role.assign" not in builtin_permissions("admin")
    assert "iam.user.reset" not in builtin_permissions("admin")
    assert "ci.failure.analyze" not in builtin_permissions("admin")


def test_member_defaults_allow_overview_metrics_selected_summaries_and_single_failure_edits():
    frontend = Path(__file__).resolve().parents[2] / "frontend/src"
    menus = json.loads((frontend / "permissions.json").read_text("utf-8"))
    summaries = json.loads((frontend / "communityPages.json").read_text("utf-8"))
    assert set(summaries) == {
        "/project", "/pr-pipeline", "/ci/daily-report", "/ci/nightly-cases", "/ci/workflow-status",
        "/daily-pipeline/cases", "/contributor-board", "/test-board", "/models", "/upstream-test",
        "/issue-board", "/code-metrics",
    }
    member = builtin_permissions("user")
    assert menus["/main2main/upgrades"] == "main2main.read"
    assert ROUTE_PERMISSIONS["GET /api/v1/project-dashboard/main2main/upgrades"] == "main2main.read"
    assert REQUIRED["main2main.read"] == {"main2main.read"}
    assert "main2main.read" in builtin_permissions("admin")
    assert "main2main.read" in member
    summary_routes = {}
    for path, page in summaries.items():
        code = page["permission"]
        assert code == menus[path].removesuffix(".read") + ".summary"
        assert PERMISSIONS[code]["level"] == "D" and REQUIRED[code] == {code}
        summary_routes[f"GET /api/v1/community/{page['source']}"] = code
    assert len(summary_routes) == len(summaries)
    assert summary_routes.items() <= ROUTE_PERMISSIONS.items()
    assert PERMISSIONS["home.metrics"]["level"] == "D"
    assert REQUIRED["home.metrics"] == {"home.read", "home.metrics"}
    assert {route for route, code in ROUTE_PERMISSIONS.items() if code == "home.metrics"} == OVERVIEW_ROUTES
    # The CI report remains a delegable page, but is no longer a member default.
    default_summaries = {route: code for route, code in summary_routes.items() if code != "ci.report.summary"}
    assert member == {
        "home.read", "home.metrics", "daily.overview.read", "main2main.read",
        "ci.failure.read", "ci.failure.update", "ci.failure.update_all",
        *default_summaries.values(),
    }
    assert all(guard.allows(member, code) for code in member)
    assert {route for route, code in ROUTE_PERMISSIONS.items() if code in member} == {
        *OVERVIEW_ROUTES,
        *default_summaries,
        "GET /api/v1/project-dashboard/main2main/upgrades",
        "GET /api/v1/daily-pipeline/overview",
        "GET /api/v1/ci/daily-failures",
        "GET /api/v1/ci/daily-failures/paginated",
        "PUT /api/v1/ci/daily-failures/{record_id}/status",
    }
    assert not guard.allows(member - {"ci.failure.read"}, "ci.failure.update_all")
    assert not guard.allows(member - {"ci.failure.update"}, "ci.failure.update_all")


def test_member_overview_does_not_grant_report_or_source_details(monkeypatch):
    app = create_app()
    actor = SimpleNamespace(id=10, role="user", username="viewer", is_active=True)
    empty = MagicMock()
    empty.all.return_value = []
    db = SimpleNamespace(execute=AsyncMock(return_value=empty), get=AsyncMock(return_value=None))
    store = SimpleNamespace(load_daily_data=AsyncMock(return_value=None))
    monkeypatch.setattr(community_overview, "DailyDataFileStore", lambda: store)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    monkeypatch.setattr(guard, "get_current_user", AsyncMock(return_value=actor))
    access = {"permissions": sorted(builtin_permissions("user")), "authorization_version": "v1"}
    monkeypatch.setattr(guard, "effective_access", AsyncMock(return_value=access))
    client = TestClient(app, headers={"Authorization": "Bearer unit-test"})
    report = "/api/v1/community/ci-report"
    for route in OVERVIEW_ROUTES:
        path = route.split()[1].format(project="ascend")
        assert client.get(path).status_code == 200, path
    for path in (
        report, "/api/v1/ci/reports/comprehensive", "/api/v1/ci/workflows/latest",
        "/api/v1/models/latest-results", "/api/v1/system/config/status",
        "/api/v1/daily-summary/ascend/2026-01-01/data",
    ):
        assert client.get(path).status_code == 403, path
    access["permissions"].append("ci.report.summary")
    assert client.get(report).status_code == 200
    assert client.get("/api/v1/ci/reports/comprehensive").status_code == 403
    for permission in ("home.read", "home.metrics"):
        access["permissions"] = [permission]
        for route in OVERVIEW_ROUTES:
            path = route.split()[1].format(project="ascend")
            assert client.get(path).status_code == 403, path


def test_publication_read_does_not_fetch_or_write_without_refresh(monkeypatch):
    app = create_app()
    actor = SimpleNamespace(id=10, role="user", username="viewer", is_active=True)
    run = SimpleNamespace(run_attempt=2)
    result = MagicMock()
    result.scalar_one_or_none.return_value = run
    db = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(id=1, release_workflow_id=1, target_kind="build")),
        execute=AsyncMock(return_value=result), commit=AsyncMock(),
    )
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    monkeypatch.setattr(guard, "get_current_user", AsyncMock(return_value=actor))
    access = {"permissions": sorted(builtin_permissions("user")), "authorization_version": "v1"}
    monkeypatch.setattr(guard, "effective_access", AsyncMock(return_value=access))
    cached = AsyncMock(return_value=None)
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(ImageBuildMonitorService, "_get_publication_row", cached)
    monkeypatch.setattr(ImageBuildMonitorService, "_ensure_publication", fetch)
    client = TestClient(app, headers={"Authorization": "Bearer unit-test"})
    path = "/api/v1/image-build-monitor/targets/1/runs/42/publication"
    assert client.get(path).status_code == 403
    access["permissions"] = ["image.monitor.read"]
    assert client.get(path).json() == {"publication": None}
    cached.assert_awaited_once_with(1, 42, 2)
    assert client.get(path + "?force=true").status_code == 403
    fetch.assert_not_awaited()
    db.commit.assert_not_awaited()
    access["permissions"].append("image.monitor.refresh")
    assert client.get(path + "?force=true").status_code == 200
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs == {"force": True}
    db.commit.assert_awaited_once()


def test_business_routes_reject_anonymous_and_zero_permissions(monkeypatch):
    app = create_app()
    client = TestClient(app)
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/v1/ci/runs").status_code == 401
    actor = SimpleNamespace(id=10, role="user", username="viewer", is_active=True)
    monkeypatch.setattr(guard, "get_current_user", AsyncMock(return_value=actor))
    access = {"permissions": [], "authorization_version": "v1"}
    monkeypatch.setattr(guard, "effective_access", AsyncMock(return_value=access))
    headers = {"Authorization": "Bearer unit-test"}
    for path in ["/api/v1/ci/runs", "/api/v1/users", "/api/v1/iam/users", "/api/v1/ci/daily-failures/export"]:
        reply = client.get(path, headers=headers)
        assert reply.status_code == 403, path
        assert "尚未登记" not in reply.text
    for route in ROUTE_PERMISSIONS:
        if route.startswith("GET /api/v1/community/"):
            assert client.get(route.split()[1].format(project="ascend"), headers=headers).status_code == 403
    access["permissions"] = sorted(builtin_permissions("user"))
    for path in ["/api/v1/ci/runs", "/api/v1/ci/workflow-watch-config", "/api/v1/iam/users"]:
        assert client.get(path, headers=headers).status_code == 403
    assert client.post("/api/v1/ci/failure-analysis/analyze/13", headers=headers).status_code == 403
    assert client.get("/api/v1/ci/daily-failures/export", headers=headers).status_code == 403
    access["permissions"] = ["ci.workflow.watch_view"]
    watch = "/api/v1/ci/workflow-watch-config"
    assert client.get(watch, headers=headers).status_code == 403  # missing prerequisite
    access["permissions"].append("ci.workflow.read")
    monkeypatch.setattr(ci, "get_watch_config", AsyncMock(return_value=ci.WorkflowWatchConfigSchema(syncDaysBack=7)))
    assert client.get(watch, headers=headers).status_code == 200
    assert client.put(watch, json={}, headers=headers).status_code == 403
    access["permissions"] = []
    assert client.get(watch, headers=headers).status_code == 403
    actor.role = "admin"
    access["permissions"] = sorted(builtin_permissions("admin"))
    assert client.get("/api/v1/iam/roles", headers=headers).status_code == 403
    actor.role = "super_admin"
    access["permissions"] = sorted(builtin_permissions("super_admin"))
    assert client.get("/api/v1/iam/roles/unknown", headers=headers).status_code == 404
    assert client.get("/api/v1/iam/permissions", headers=headers).status_code == 200


@pytest.mark.asyncio
async def test_history_expansion_with_analysis_needs_extra_permission_and_confirmation(monkeypatch):
    from services import ci_agent_config

    request = SimpleNamespace(state=SimpleNamespace(grants=builtin_permissions("admin")))
    actor = SimpleNamespace(username="tester")
    old = ci.WorkflowWatchConfigSchema(syncDaysBack=7)
    new = ci.WorkflowWatchConfigSchema(syncDaysBack=30)
    save = AsyncMock(return_value=new)
    monkeypatch.setattr(ci, "save_watch_config", save)
    monkeypatch.setattr(ci, "get_watch_config", AsyncMock(return_value=old))
    monkeypatch.setattr(ci_agent_config, "get_ci_auto_analysis_state", AsyncMock(return_value=(True, None)))
    with pytest.raises(HTTPException) as forbidden:
        await ci.update_workflow_watch_config(new, None, actor, request, 7)
    assert forbidden.value.status_code == 403
    request.state.grants = builtin_permissions("super_admin")
    with pytest.raises(HTTPException) as conflict:
        await ci.update_workflow_watch_config(new, None, actor, request, 6)
    assert conflict.value.status_code == 409 and conflict.value.detail["before"] == 7
    save.assert_not_awaited()
    assert await ci.update_workflow_watch_config(new, None, actor, request, 7) == new


def test_analysis_read_does_not_grant_debug_or_public_sharing():
    request = SimpleNamespace(state=SimpleNamespace(grants={"ci.failure.read", "ci.failure.report"}))
    report = {
        "id": 1, "job_id": 1, "run_id": 2, "workflow_name": "w", "job_name": "j",
        "failure_date": datetime.now(UTC), "agent_trace": [{"step": 1}], "error_detail": "private",
        "share_token": "legacy", "report_file_path": "internal",
    }
    data = ci._analysis_view(request, report).model_dump()
    assert data["agent_trace"] is None and data["error_detail"] is None
    assert "share_token" not in data and "report_file_path" not in data
