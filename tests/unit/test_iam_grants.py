"""IAM contract tests use isolated SQLite, never the application's configured database."""

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

os.environ.setdefault("JWT_SECRET", "local-iam-test-signing-secret-not-for-live-use")

from database.migrations.iam import _iam_tables_for_schema, ensure_iam_user_view_tables

from api.deps import get_current_user
from api.v1.iam import router
from iam.catalog import builtin_permissions
from iam.models import IAM_TABLES, AuthorizationAudit, CustomRole, ReportShare, UserRole
from iam.sessions import begin_session
from iam.shares import ShareOptions, issue_share, resolve_share, revoke_shares
from iam.store import audit, effective_access, guard_user_change
from infrastructure.db.base import get_db
from infrastructure.persistence.models import ActionsModulePermission, Base, TokenBlacklist, User

pytestmark = pytest.mark.asyncio
MEMBER_DEFAULTS = sorted(builtin_permissions("user"))


class TestDBSession:
    __test__ = False

    def __init__(self, session):
        self.sync = session
        self.add = session.add

    async def execute(self, statement):
        return self.sync.execute(statement)

    async def scalar(self, statement):
        return self.sync.scalar(statement)

    async def delete(self, obj):
        self.sync.delete(obj)

    async def commit(self):
        self.sync.commit()

    async def rollback(self):
        self.sync.rollback()


@pytest_asyncio.fixture
async def iam():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        User.__table__, TokenBlacklist.__table__, ActionsModulePermission.__table__, *IAM_TABLES,
    ])
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        db = TestDBSession(session)
        session.add_all([
            User(id=1, username="root", password_hash="-", role="super_admin"),
            User(id=2, username="test", password_hash="-", role="user"),
            User(id=3, username="ops", password_hash="-", role="admin"),
        ])
        session.commit()
        app = FastAPI()
        app.include_router(router)
        state = SimpleNamespace(db=db, actor=1)

        async def get_actor():
            return session.get(User, state.actor)

        async def get_session():
            try:
                yield db
            finally:
                session.rollback()

        app.dependency_overrides[get_db] = get_session
        app.dependency_overrides[get_current_user] = get_actor
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            state.client = client
            yield state
    engine.dispose()


async def test_same_session_observes_permission_changes_then_logout(iam, monkeypatch):
    from api.main import create_app
    from api.v1 import ci

    app = create_app()
    app.dependency_overrides[get_db] = lambda: iam.db
    monkeypatch.setattr(ci, "get_watch_config", AsyncMock(return_value=ci.WorkflowWatchConfigSchema()))
    user = iam.db.sync.get(User, 2)
    pair = await begin_session(iam.db, user)
    auth = {"Authorization": f"Bearer {pair['access_token']}"}
    watch = "/api/v1/ci/workflow-watch-config"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(watch, headers=auth)).status_code == 403
        iam.db.add(CustomRole(id=1, name="CI", code="ci", permissions=["ci.workflow.read", "ci.workflow.watch_view"]))
        membership = UserRole(role_id=1, user_id=2)
        iam.db.add(membership)
        await iam.db.commit()
        assert (await client.get(watch, headers=auth)).status_code == 200
        assert (await client.put(watch, json={}, headers=auth)).status_code == 403
        await iam.db.delete(membership)
        await iam.db.commit()
        assert (await client.get(watch, headers=auth)).status_code == 403
        assert (await client.post("/api/v1/auth/logout", headers=auth)).status_code == 200
        assert (await client.get(watch, headers=auth)).status_code == 401
        refresh = {"Authorization": f"Bearer {pair['refresh_token']}"}
        assert (await client.post("/api/v1/auth/refresh", headers=refresh)).status_code == 401


async def test_bulk_user_changes_are_atomic_and_refresh_cannot_renew_recent_login(iam):
    from api.main import create_app
    from iam.sessions import tokens
    from infrastructure.core.security import decode_token

    app = create_app()
    app.dependency_overrides[get_db] = lambda: iam.db
    root = iam.db.sync.get(User, 1)
    normal = iam.db.sync.get(User, 2)
    pair = await begin_session(iam.db, root)
    member = await begin_session(iam.db, normal)
    admin = {"Authorization": f"Bearer {pair['access_token']}"}
    path = "/api/v1/users/batch-status"
    body = {"is_active": False, "ids": [2, 1], "reason": "测试"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, headers=admin, json=body)).status_code == 403
        assert normal.is_active
        body["ids"] = [2, 9999]
        assert (await client.post(path, headers=admin, json=body)).status_code == 404
        assert normal.is_active
        body["ids"] = [2]
        old = tokens(root, decode_token(pair["access_token"])["sid"], 1)
        refresh = await client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {old['refresh_token']}"})
        assert refresh.status_code == 200
        stale = {"Authorization": f"Bearer {refresh.json()['access_token']}"}
        assert (await client.post(path, headers=stale, json=body)).status_code == 428
        assert normal.is_active
        assert (await client.post(path, headers=admin, json=body)).status_code == 200
        assert not normal.is_active
        body["is_active"] = True
        assert (await client.post(path, headers=admin, json=body)).status_code == 200
        old_member = {"Authorization": f"Bearer {member['refresh_token']}"}
        assert (await client.post("/api/v1/auth/refresh", headers=old_member)).status_code == 401


async def test_deleted_name_is_reserved_for_legacy_owners(iam):
    from api.v1.users import delete_user
    from iam.store import name_retired
    from services.github_oauth import _allocate_unique_username

    # Account deletion traverses the pre-existing login, usage and binding relationships.
    related = [rel.mapper.local_table for rel in User.__mapper__.relationships]
    Base.metadata.create_all(iam.db.sync.get_bind(), tables=related)
    await delete_user(db=iam.db, user_id=2, current_user=iam.db.sync.get(User, 1))
    assert await name_retired(iam.db, "Test")
    assert await _allocate_unique_username(iam.db, "test", "900") == "test_2"


async def test_expiring_report_capabilities(iam):
    actor = iam.db.sync.get(User, 1)
    iam.db.get = AsyncMock(return_value=SimpleNamespace(analysis_status="completed"))
    response = await issue_share(iam.db, actor, "ci", 10, ShareOptions())
    token = response["share_token"]
    row = iam.db.sync.scalar(select(ReportShare))
    assert row.token_hash != token
    assert await resolve_share(iam.db, "ci", token) == (10, False)
    for kind, download, code in [("contributor", False, 404), ("ci", True, 403)]:
        with pytest.raises(HTTPException) as denied:
            await resolve_share(iam.db, kind, token, download=download)
        assert denied.value.status_code == code
    row.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    await iam.db.commit()
    with pytest.raises(HTTPException):
        await resolve_share(iam.db, "ci", token)
    link = await issue_share(iam.db, actor, "ci", 10, ShareOptions(allow_download=True))
    assert await resolve_share(iam.db, "ci", link["share_token"], download=True) == (10, True)
    await revoke_shares(iam.db, actor, "ci", 10)
    with pytest.raises(HTTPException):
        await resolve_share(iam.db, "ci", link["share_token"])


def role(**overrides):
    return {
        "code": "reader", "name": "观察员", "description": "", "version": 0,
        "permissions": ["project.read"], "reason": "评审通过", **overrides,
    }


async def member_change(client, user_id=2, **overrides):
    row = next(u for u in (await client.get("/users")).json()["items"] if u["id"] == user_id)
    return {
        "authorization_version": row["authorization_version"], "role": row["role"],
        "roles": [r for r in row["roles"] if r != row["role"]],
        "actions_permission": row["actions_permission"], "reason": "调整工作范围", **overrides,
    }


async def approve(client, body, path="/roles"):
    preview = await client.post(f"{path}/preview", json=body)
    assert preview.status_code == 200, preview.text
    url = path if path == "/roles" else f"{path}/roles"
    result = await client.put(url, json={**body, "preview_token": preview.json()["preview_token"]})
    assert result.status_code == 200, result.text
    return preview.json()


async def test_builtin_menu_changes_reach_existing_sessions(iam, monkeypatch):
    from api.main import create_app
    from api.v1 import ci

    app = create_app()
    app.dependency_overrides[get_db] = lambda: iam.db
    monkeypatch.setattr(ci, "get_watch_config", AsyncMock(return_value=ci.WorkflowWatchConfigSchema()))
    pair = await begin_session(iam.db, iam.db.sync.get(User, 2))
    auth = {"Authorization": f"Bearer {pair['access_token']}"}
    path = "/api/v1/ci/workflow-watch-config"
    permissions = ["ci.workflow.read", "ci.workflow.watch_view"]
    body = role(builtin=True, code="user", name="社区成员", permissions=permissions)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=auth) as client:
        assert (await client.get(path)).status_code == 403
        preview = await approve(iam.client, body)
        assert preview["affected_users"] == 1 and preview["added"] == permissions
        assert preview["removed"] == MEMBER_DEFAULTS
        assert (await client.get(path)).status_code == 200
        assert (await client.put(path, json={})).status_code == 403
        rows = (await iam.client.get("/roles")).json()["items"]
        assert len(rows) == 3
        member = next(r for r in rows if r["code"] == "user")
        assert member["builtin"] and member["version"] == 1 and member["permissions"] == permissions
        revoked = await approve(iam.client, {**body, "version": 1, "permissions": []})
        assert revoked["removed"] == permissions
        assert (await effective_access(iam.db, iam.db.sync.get(User, 2)))["permissions"] == []
        assert (await client.get(path)).status_code == 403
    latest = (await iam.client.get("/audit")).json()["items"][0]
    assert latest["action"] == "role.update" and latest["actor_id"] == 1
    assert latest["before"]["permissions"] == permissions and latest["after"]["permissions"] == []


async def test_main2main_read_follows_member_policy_in_existing_session(iam, monkeypatch):
    from api.main import create_app
    from api.v1 import project_dashboard

    app = create_app()
    app.dependency_overrides[get_db] = lambda: iam.db
    read = AsyncMock(return_value={"history": []})
    monkeypatch.setattr(project_dashboard, "read_upgrades", read)
    pair = await begin_session(iam.db, iam.db.sync.get(User, 2))
    auth = {"Authorization": f"Bearer {pair['access_token']}"}
    path = "/api/v1/project-dashboard/main2main/upgrades"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=auth)).status_code == 200
        restricted = [code for code in MEMBER_DEFAULTS if code != "main2main.read"]
        preview = await approve(iam.client, role(builtin=True, code="user", name="社区成员", permissions=restricted))
        assert preview["removed"] == ["main2main.read"]
        assert (await client.get(path, headers=auth)).status_code == 403
    read.assert_awaited_once()


async def test_member_can_be_restricted_to_own_records_without_losing_read_or_update(iam):
    user = iam.db.sync.get(User, 2)
    original = await effective_access(iam.db, user)
    own_only = sorted(set(MEMBER_DEFAULTS) - {"ci.failure.update_all"})
    preview = await approve(iam.client, role(builtin=True, code="user", name="社区成员", permissions=own_only))
    assert preview["removed"] == ["ci.failure.update_all"] and not preview["added"]
    reduced = await effective_access(iam.db, user)
    assert reduced["permissions"] == own_only
    assert reduced["authorization_version"] != original["authorization_version"]


async def test_builtin_admin_policy_replaces_defaults_and_projects_member_role_changes(iam):
    client = iam.client
    body = role(builtin=True, code="admin", name="管理员", permissions=[])
    removed = await approve(client, body)
    assert "project.read" in removed["removed"]
    assert (await effective_access(iam.db, iam.db.sync.get(User, 3)))["permissions"] == []
    # A preview for a new admin must include the target role's actual policy, not its factory defaults.
    promote = await member_change(client, role="admin")
    old = (await client.post("/users/2/preview", json=promote)).json()
    assert old["added"] == []
    policy = ["project.assign", "project.claim", "project.read"]
    change = {**body, "permissions": policy, "version": 1}
    await approve(client, change)
    stale = {**promote, "preview_token": old["preview_token"]}
    assert (await client.put("/users/2/roles", json=stale)).status_code == 409
    promote = await member_change(client, role="admin")
    assert (await approve(client, promote, "/users/2"))["added"] == policy
    assert (await effective_access(iam.db, iam.db.sync.get(User, 2)))["permissions"] == policy
    # Revoking the default policy must preserve overlapping custom grants.
    await approve(client, role())
    await approve(client, await member_change(client, roles=["reader"]), "/users/2")
    preview = await approve(client, {**body, "version": 2})
    assert preview["affected_users"] == 2
    assert (await effective_access(iam.db, iam.db.sync.get(User, 2)))["permissions"] == ["project.read"]


async def test_builtin_change_requires_current_revision_and_member_set(iam):
    client = iam.client
    change = role(builtin=True, code="user", name="社区成员")
    preview = (await client.post("/roles/preview", json=change)).json()
    assert (await effective_access(iam.db, iam.db.sync.get(User, 2)))["permissions"] == MEMBER_DEFAULTS
    await approve(client, await member_change(client, 3, role="user"), "/users/3")
    assert (await client.put("/roles", json={**change, "preview_token": preview["preview_token"]})).status_code == 409
    member_before = await member_change(client)
    current = await approve(client, change)
    assert current["affected_users"] == 2
    assert (await client.put("/roles", json={**change, "preview_token": current["preview_token"]})).status_code == 409
    assert (await client.post("/users/2/preview", json=member_before)).status_code == 409


async def test_builtin_policies_cannot_be_assigned_as_custom_roles_or_changed_without_a_diff(iam):
    client = iam.client
    body = role(builtin=True, code="admin", name="管理员")
    await approve(client, body)
    no_change = {**body, "version": 1}
    assert (await client.post("/roles/preview", json=no_change)).status_code == 422
    for code in ("admin", "user", "super_admin"):
        draft = await member_change(client, roles=[code])
        assert (await client.post("/users/2/preview", json=draft)).status_code == 422
    assert (await effective_access(iam.db, iam.db.sync.get(User, 2)))["permissions"] == MEMBER_DEFAULTS
    assert len((await client.get("/audit")).json()["items"]) == 1


@pytest.mark.parametrize("overrides", [
    {"builtin": False}, {"code": "super_admin", "name": "超级管理员"},
    {"name": "改名"}, {"description": "改说明"}, {"remove": True},
    {"permissions": ["project.read", "project.assign"]},
    {"permissions": ["project.claim"]}, {"permissions": ["entry.login"]},
    {"code": "admin", "name": "管理员", "permissions": ["iam.role.assign"]},
    {"code": "admin", "name": "管理员", "permissions": ["entry.login"]},
])
async def test_builtin_role_metadata_and_permission_boundaries(iam, overrides):
    body = {**role(builtin=True, code="user", name="社区成员"), **overrides}
    assert (await iam.client.post("/roles/preview", json=body)).status_code in {403, 422}
    assert iam.db.sync.scalar(select(AuthorizationAudit)) is None


async def test_effective_access_and_audit_follow_assignment_and_revocation(iam):
    client = iam.client
    user = iam.db.sync.get(User, 2)
    baseline = await effective_access(iam.db, user)
    assert baseline["permissions"] == MEMBER_DEFAULTS
    await approve(client, role())
    await approve(client, role(code="runner", name="调度员", permissions=["actions.command.read", "actions.command.run"]))
    body = await member_change(client, roles=["reader", "runner"], actions_permission=True)
    preview = await approve(client, body, "/users/2")
    assert preview["added"] == ["actions.command.read", "actions.command.run", "project.read"]
    access = await effective_access(iam.db, user)
    assert access["permissions"] == sorted(MEMBER_DEFAULTS + preview["added"]) and access["actions_permission"]
    assert access["authorization_version"] != baseline["authorization_version"]
    assert access["roles"] == ["user", "reader", "runner"]
    roles = (await client.get("/roles")).json()["items"]
    assert next(r for r in roles if r["code"] == "reader")["user_count"] == 1
    assert (await client.post("/roles/preview", json=role(version=1, remove=True))).status_code == 409

    delta = await approve(client, role(version=1, permissions=[]))
    assert delta["affected_users"] == 1 and delta["removed"] == ["project.read"]
    reduced = await effective_access(iam.db, user)
    assert "project.read" not in reduced["permissions"]
    assert access["authorization_version"] != reduced["authorization_version"]
    assert (await client.post("/users/2/preview", json=body)).status_code == 409

    await approve(client, await member_change(client, roles=[], actions_permission=False), "/users/2")
    revoked = await effective_access(iam.db, user)
    assert revoked["permissions"] == MEMBER_DEFAULTS and not revoked["actions_permission"]
    assert revoked["authorization_version"] != baseline["authorization_version"]
    await approve(client, role(version=2, remove=True))
    records = (await client.get("/audit")).json()["items"]
    assert records[0]["action"] == "role.delete"
    assert records[1]["before"]["actions_permission"] and not records[1]["after"]["actions_permission"]
    assert records[1]["actor_id"] == 1 and records[1]["reason"] == "调整工作范围"


@pytest.mark.parametrize("bad", [
    role(code="admin"), role(code="super_admin"), role(permissions=["iam.role.read"]),
    role(permissions=["entry.login"]), role(permissions=["actions.command.run"]),
    role(permissions=["not.registered"]), role(reason="  "),
])
async def test_invalid_grants_are_rejected(iam, bad):
    assert (await iam.client.post("/roles/preview", json=bad)).status_code in {403, 422}
    assert iam.db.sync.scalar(select(AuthorizationAudit)) is None


async def test_only_super_admin_and_no_self_assignment(iam):
    client = iam.client
    body = await member_change(client, 1, actions_permission=True)
    assert (await client.post("/users/1/preview", json=body)).status_code == 403
    for actor in (2, 3):
        iam.actor = actor
        for path in ("/users", "/roles", "/permissions", "/audit"):
            assert (await client.get(path)).status_code == 403
        for change in (role(), role(builtin=True, code="user", name="社区成员")):
            assert (await client.post("/roles/preview", json=change)).status_code == 403
            assert (await client.put("/roles", json=change)).status_code == 403


async def test_requires_current_preview_and_exact_changes(iam, monkeypatch):
    client = iam.client
    preview = (await client.post("/roles/preview", json=role())).json()
    assert iam.db.sync.scalar(select(CustomRole)) is None
    token = preview["preview_token"]
    for bad in (role(), role(reason="新原因", preview_token=token), role(code="other", preview_token=token)):
        assert (await client.put("/roles", json=bad)).status_code == 409
    with monkeypatch.context() as patch:
        patch.setattr("api.v1.iam.time.time", lambda: int(token.split(".")[0]) + 301)
        assert (await client.put("/roles", json=role(preview_token=token))).status_code == 409
    assert (await client.put("/roles", json=role(preview_token=token))).status_code == 200
    assert (await client.put("/roles", json=role(preview_token=token))).status_code == 409
    edit = role(version=1, permissions=[])
    old = (await client.post("/roles/preview", json=edit)).json()["preview_token"]
    await approve(client, await member_change(client, roles=["reader"]), "/users/2")
    # Same role version, but the affected member set changed since preview.
    assert (await client.put("/roles", json={**edit, "preview_token": old})).status_code == 409


async def test_demotion_rechecks_actor_and_last_admin(iam):
    db = iam.db
    for change in ({"role": "user"}, {"is_active": False}, {"deleting": True}):
        with pytest.raises(HTTPException) as exc:
            await guard_user_change(db, 1, 1, **change)
        assert exc.value.status_code == 409
    await approve(iam.client, await member_change(iam.client, role="super_admin"), "/users/2")
    iam.actor = 2
    await approve(iam.client, await member_change(iam.client, 1, role="user"), "/users/1")
    with pytest.raises(HTTPException) as exc:
        await guard_user_change(db, 1, 2, deleting=True)
    assert exc.value.status_code == 403


async def test_non_delegable_stored_permissions_never_grant_admin_rights(iam):
    db = iam.db
    db.add(CustomRole(id=1, code="old", name="旧角色", permissions=["iam.role.read", "project.read"]))
    db.add(UserRole(user_id=2, role_id=1))
    await db.commit()
    assert (await effective_access(db, db.sync.get(User, 2)))["permissions"] == sorted(MEMBER_DEFAULTS + ["project.read"])
    await audit(db, 1, "rollback", "user:2", {}, {}, "事务取消")
    db.sync.flush()
    await db.rollback()
    assert db.sync.scalar(select(AuthorizationAudit)) is None


async def test_role_expiry_is_utc_and_takes_effect_without_a_new_session(iam):
    client = iam.client
    await approve(client, role())
    deadline = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    assignment = await member_change(client, roles=["reader"], role_expirations={"reader": deadline.isoformat()})
    await approve(client, assignment, "/users/2")
    user = iam.db.sync.get(User, 2)
    initial = await effective_access(iam.db, user)
    assert initial["permissions"] == sorted(MEMBER_DEFAULTS + ["project.read"])
    assert initial["role_expirations"] == {"reader": deadline.replace(tzinfo=None).isoformat() + "Z"}
    # An unrelated edit must not silently turn a temporary grant into a permanent one.
    await approve(client, await member_change(client, actions_permission=True), "/users/2")
    current = await effective_access(iam.db, user)
    assert current["role_expirations"] == initial["role_expirations"]

    binding = iam.db.sync.scalar(select(UserRole))
    binding.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    await iam.db.commit()
    expired = await effective_access(iam.db, user)
    assert expired["permissions"] == MEMBER_DEFAULTS and expired["roles"] == ["user"]
    assert expired["authorization_version"] != current["authorization_version"]
    renew = await member_change(client, roles=["reader"], role_expirations={"reader": None})
    await approve(client, renew, "/users/2")
    assert (await effective_access(iam.db, user))["permissions"] == sorted(MEMBER_DEFAULTS + ["project.read"])


@pytest.mark.parametrize("expiration", ["2020-01-01T00:00:00Z", "2099-01-01T00:00:00"])
async def test_reject_invalid_role_expiration(iam, expiration):
    await approve(iam.client, role())
    bad = await member_change(iam.client, roles=["reader"], role_expirations={"reader": expiration})
    assert (await iam.client.post("/users/2/preview", json=bad)).status_code == 422


async def test_iam_view_migration_uses_physical_users_only():
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[
            SimpleNamespace(scalar_one_or_none=lambda: "BASE TABLE"),
            SimpleNamespace(scalar_one_or_none=lambda: "VIEW"),
            SimpleNamespace(all=lambda: [("control_db", "users")]),
        ]),
        run_sync=AsyncMock(),
    )
    await ensure_iam_user_view_tables(db)
    db.run_sync.assert_not_called()
    await ensure_iam_user_view_tables(db)
    tables = db.run_sync.await_args.kwargs["tables"]
    assert {t.name for t in tables} == {t.name for t in IAM_TABLES}
    ddl = "\n".join(str(CreateTable(t).compile(dialect=mysql.dialect())) for t in tables)
    assert ddl.count("REFERENCES control_db.users") == 3
    assert "REFERENCES iam_roles" in ddl
    assert "CREATE TABLE control_db.users" not in ddl
    # A second migration must not leave schema names patched into the shared ORM.
    assert len(_iam_tables_for_schema("other")[1]) == len(tables)
    assert all("control_db" not in f.target_fullname for t in IAM_TABLES for f in t.foreign_keys)
