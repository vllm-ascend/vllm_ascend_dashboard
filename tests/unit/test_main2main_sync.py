"""Main2Main collection against a private in-memory database and GitHub responses."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from infrastructure.clients.github_client import GitHubAPIError, GitHubClient
from infrastructure.persistence.models import Main2MainUpgrade, ProjectDashboardConfig
from project_dashboard.main2main import read_upgrades
from project_dashboard.main2main_history import PINS, BaselineChange
from project_dashboard.main2main_sync import UpgradeCollector, sync_main2main

ASCEND = "/repos/vllm-project/vllm-ascend"
UPSTREAM = "/repos/vllm-project/vllm"
START, END, TIP = "a" * 40, "b" * 40, "c" * 40
MERGE, PARENT = "d" * 40, "e" * 40
MERGED = "2026-12-28T03:33:03Z"


@pytest.fixture
def db():
    # Adapt only the methods used by the collector; no async SQLite driver needed.
    engine = create_engine("sqlite:///:memory:")
    Main2MainUpgrade.__table__.create(engine)
    ProjectDashboardConfig.__table__.create(engine)
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        yield SimpleNamespace(
            add=session.add,
            scalar=AsyncMock(wraps=session.scalar),
            scalars=AsyncMock(wraps=session.scalars),
            commit=AsyncMock(wraps=session.commit),
            rollback=AsyncMock(wraps=session.rollback),
        )
    engine.dispose()


def merged_pr(number=28862):
    return {
        "number": number,
        "base": {"ref": "main"},
        "user": {"login": "author"},
        "merge_commit_sha": MERGE,
        "merged_at": MERGED,
    }


@pytest.fixture
def github(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr("project_dashboard.main2main_sync.scan_history", Mock(return_value=[]))
    monkeypatch.setattr(
        "project_dashboard.main2main_sync.get_github_cache",
        lambda: SimpleNamespace(cache_dir=tmp_path, mirror=None, ensure_ref=Mock(return_value=True)),
    )
    github = Mock(spec=GitHubClient, owner="vllm-project", repo="vllm-ascend")
    github.get_branch_head.return_value = {"sha": MERGE}
    pins = {
        (PINS["commit"], MERGE): END,
        (PINS["commit"], PARENT): START,
        (PINS["tag"], MERGE): "v0.36.0",
        (PINS["tag"], PARENT): "v0.35.0",
    }
    github.get_repository_file_content.side_effect = lambda path, sha: (
        pins[path, sha] + "\n"
    )
    releases = {
        "v0.35.0": {"published_at": "2026-12-08T11:07:57Z"},
        "v0.36.0": {
            "published_at": "2026-12-25T10:21:27Z",
            "created_at": "2026-12-24T22:26:14Z",
        },
    }
    github.responses = {
        f"{ASCEND}/commits": [{"sha": MERGE, "parents": [{"sha": PARENT}]}],
        f"{ASCEND}/commits/{MERGE}/pulls": [
            {**merged_pr(1), "merged_at": None},
            merged_pr(),
        ],
        f"{UPSTREAM}/commits/{START}": {
            "commit": {"committer": {"date": "2026-12-26T16:20:11Z"}}
        },
        f"{UPSTREAM}/commits/{END}": {
            "commit": {
                "committer": {"date": "2026-12-27T23:38:06+08:00"},
                "author": {"date": "2026-12-26T15:38:06Z"},
            }
        },
        f"{UPSTREAM}/branches/main": {
            "commit": {
                "sha": TIP,
                "commit": {"committer": {"date": "2026-12-28T03:39:47Z"}},
            }
        },
        f"{UPSTREAM}/compare/{END}...{TIP}": {"ahead_by": 8, "behind_by": 0},
        f"{UPSTREAM}/releases/latest": {"tag_name": "v0.36.0", **releases["v0.36.0"]},
        **{f"{UPSTREAM}/releases/tags/{tag}": info for tag, info in releases.items()},
    }

    def request(method, url, params=None):
        assert method == "GET"
        return github.responses[url]

    github._request.side_effect = request
    return github


@pytest.mark.asyncio
async def test_dual_pin_merge_and_repeat_poll(db, github):
    # One merge can change both files. Each track owns its time source.
    await sync_main2main(db, github)
    result = await read_upgrades(db)
    assert result["synced_at"] and not result["sync_failed"]
    assert result["tracks"]["commit"]["behind"] == 8
    assert (
        result["tracks"]["tag"]["ref"]
        == result["tracks"]["tag"]["latest_ref"]
        == "v0.36.0"
    )
    commit, tag = sorted(result["history"], key=lambda row: row["kind"])
    assert commit["pr_number"] == tag["pr_number"] == 28862
    assert commit["is_rollback"] is tag["is_rollback"] is False
    assert commit["from_ref"] == START and commit["to_ref"] == END
    assert commit["from_time"] == "2026-12-26T16:20:11+00:00"
    assert commit["to_time"] == "2026-12-27T15:38:06+00:00"
    assert tag["from_time"] == "2026-12-08T11:07:57+00:00"
    assert tag["to_time"] == "2026-12-25T10:21:27+00:00"
    assert datetime.fromisoformat(commit["merged_at"]) - datetime.fromisoformat(
        commit["to_time"]
    ) == timedelta(hours=11, minutes=54, seconds=57)

    github.reset_mock()
    await sync_main2main(db, github)
    assert (await read_upgrades(db))["history"] == result["history"]
    github.get_repository_file_content.assert_not_awaited()
    urls = [call.args[1] for call in github._request.await_args_list]
    assert urls.count(f"{ASCEND}/commits") == 2
    assert f"{UPSTREAM}/branches/main" in urls
    assert all(not url.endswith(("/pulls", "/releases/latest")) for url in urls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start,end,rollback",
    [
        ("v0.29.0", "v0.28.0", True),
        ("v0.28.0", "v0.29.0", False),
        ("v0.9.0", "v0.10.0", False),
        ("v0.36.0", "v0.36.0rc1", True),
        ("v0.36.0rc1", "v0.36.0", False),
    ],
)
async def test_existing_tag_direction_is_independent_of_release_dates(db, start, end, rollback):
    # Old rows may have no published_at. Keep the change visible without collecting it again.
    db.add(
        Main2MainUpgrade(
            kind="tag",
            merge_sha=MERGE,
            pr_number=16949,
            author="author",
            merged_at=datetime(2026, 9, 20, 4, 54, 16),
            from_ref=start,
            to_ref=end,
        )
    )
    await db.commit()
    (row,) = (await read_upgrades(db))["history"]
    assert row["is_rollback"] is rollback
    assert row["from_ref"] == start and row["to_ref"] == end
    assert row["from_time"] is row["to_time"] is None


@pytest.mark.asyncio
async def test_skip_open_closed_unmerged_wrong_base_and_unrelated_merges(db, github):
    github.responses[f"{ASCEND}/commits/{MERGE}/pulls"] = [
        {**merged_pr(1), "state": "open", "merged_at": None},
        {**merged_pr(2), "state": "closed", "merged_at": None},
        {**merged_pr(3), "base": {"ref": "release"}},
        {**merged_pr(4), "merge_commit_sha": PARENT},
    ]
    await sync_main2main(db, github)
    result = await read_upgrades(db)
    assert result["history"] == []
    assert result["tracks"]["commit"]["ref"] == END


@pytest.mark.asyncio
async def test_no_invented_lag_or_release_date_when_data_is_missing(db, github):
    github.responses[f"{UPSTREAM}/compare/{END}...{TIP}"] = {
        "ahead_by": 8,
        "behind_by": 2,
    }
    github.responses[f"{UPSTREAM}/releases/tags/v0.35.0"] = {"created_at": MERGED}
    await sync_main2main(db, github)
    result = await read_upgrades(db)
    assert result["tracks"]["commit"]["behind"] is None
    tag = next(row for row in result["history"] if row["kind"] == "tag")
    assert tag["from_time"] is None


@pytest.mark.asyncio
async def test_failure_preserves_published_state_and_next_success_recovers(db, github):
    await sync_main2main(db, github)
    previous = await read_upgrades(db)
    request = github._request.side_effect
    read_pin = github.get_repository_file_content.side_effect
    # A new Commit row is staged before the Tag read fails. Only the old data should survive.
    newer = "f" * 40
    github.get_branch_head.return_value = {"sha": newer}
    github.responses[f"{ASCEND}/commits/{newer}/pulls"] = [
        {**merged_pr(28863), "merge_commit_sha": newer}
    ]
    github.responses[f"{UPSTREAM}/commits/{TIP}"] = github.responses[
        f"{UPSTREAM}/branches/main"
    ]["commit"]
    github.get_repository_file_content.side_effect = lambda path, sha: (
        TIP if sha == newer else read_pin(path, sha)
    )

    tag_unavailable = True

    def new_page(method, url, params=None):
        if url == f"{ASCEND}/commits":
            if params["path"] == PINS["commit"]:
                return [{"sha": newer, "parents": [{"sha": MERGE}]}] + github.responses[
                    url
                ]
            if tag_unavailable:
                raise GitHubAPIError("HTTP 503")
        return request(method, url, params)

    github._request.side_effect = new_page
    with pytest.raises(GitHubAPIError, match="503"):
        await sync_main2main(db, github)
    db.rollback.assert_awaited_once()
    assert await read_upgrades(db) == {**previous, "sync_failed": True}
    tag_unavailable = False
    await sync_main2main(db, github)
    recovered = await read_upgrades(db)
    assert not recovered["sync_failed"]
    assert recovered["tracks"]["commit"]["behind"] == 0
    assert [row["pr_number"] for row in recovered["history"]] == [28863, 28862, 28862]


@pytest.mark.asyncio
async def test_outage_pages_until_previous_successful_change(db, github):
    collector = UpgradeCollector(db, github)
    changes = [
        {"sha": f"{i:040x}", "parents": [{"sha": f"{i - 1:040x}"}]}
        for i in range(33, 0, -1)
    ]

    def list_changes(method, url, params):
        assert method == "GET" and url == f"{ASCEND}/commits"
        assert params["sha"] == MERGE and params["path"] == PINS["commit"]
        offset = (params["page"] - 1) * params["per_page"]
        return changes[offset : offset + params["per_page"]]

    github._request.side_effect = list_changes
    github.get_repository_file_content.side_effect = lambda path, ref: (
        f"{133:040x}" if ref == MERGE else f"{int(ref, 16) + 100:040x}"
    )
    collector.record = AsyncMock()
    newest = await collector.read_pin(
        "commit", MERGE, {"merge_sha": changes[-2]["sha"]}
    )
    assert newest == (f"{133:040x}", changes[0]["sha"])
    assert github._request.await_count == 2
    assert [call.args[0].sha for call in collector.record.await_args_list] == [
        item["sha"] for item in changes[:-2]
    ]


@pytest.mark.asyncio
async def test_mirror_backfill_skips_existing_changes_and_runs_once_per_day(
    db, github, tmp_path, monkeypatch
):
    # Both Tag changes landed after the last mirror refresh. The initial API page
    # contains only the newer one, so scanning the stale branch would miss PR 11.
    cache = Mock(cache_dir=tmp_path)
    cache.mirror.mirror_dir = tmp_path / "mirror.git"
    cache.mirror.resolve_ref.return_value = "0" * 40
    cache.ensure_ref.return_value = True
    cache.fetch_full_history.return_value = True
    monkeypatch.setattr("project_dashboard.main2main_sync.get_github_cache", lambda: cache)
    older = {
        **merged_pr(11),
        "merge_commit_sha": PARENT,
        "merged_at": "2026-12-26T05:00:00Z",
    }
    github.responses[f"{ASCEND}/commits/{PARENT}/pulls"] = [older]
    github.responses[f"{UPSTREAM}/releases/tags/v0.34.0"] = {
        "published_at": "2026-11-24T18:00:00Z"
    }

    def scan(repo, ref, *, allow_lazy_fetch):
        if ref != MERGE:
            return []
        return [
            BaselineChange("tag", PARENT, "v0.34.0", "v0.35.0", 11),
            BaselineChange("tag", MERGE, "v0.35.0", "v0.36.0", 28862),
        ]

    history = Mock(side_effect=scan)
    monkeypatch.setattr("project_dashboard.main2main_sync.scan_history", history)
    await sync_main2main(db, github)
    first = await read_upgrades(db)
    assert [row["pr_number"] for row in first["history"]] == [28862, 28862, 11]
    await sync_main2main(db, github)
    cache.ensure_ref.assert_called_once_with(MERGE, branch="main")
    history.assert_called_once_with(cache.mirror.mirror_dir, MERGE, allow_lazy_fetch=True)
    result = await read_upgrades(db)
    assert result["reconciled_at"]
    assert [row["pr_number"] for row in result["history"]] == [28862, 28862, 11]


@pytest.mark.asyncio
async def test_unavailable_snapshot_retries_without_waiting_a_day(db, github, tmp_path, monkeypatch):
    cache = Mock(cache_dir=tmp_path)
    cache.mirror.mirror_dir = tmp_path / "mirror.git"
    cache.ensure_ref.side_effect = [False, True]
    cache.fetch_full_history.return_value = True
    monkeypatch.setattr("project_dashboard.main2main_sync.get_github_cache", lambda: cache)
    scan = Mock(return_value=[])
    monkeypatch.setattr("project_dashboard.main2main_sync.scan_history", scan)

    with pytest.raises(RuntimeError, match="Ascend main"):
        await sync_main2main(db, github)
    scan.assert_not_called()
    pending = await read_upgrades(db)
    assert pending["sync_failed"] and pending["reconciled_at"] is None
    assert len(pending["history"]) == 2

    await sync_main2main(db, github)
    scan.assert_called_once_with(cache.mirror.mirror_dir, MERGE, allow_lazy_fetch=True)
    recovered = await read_upgrades(db)
    assert recovered["reconciled_at"] and not recovered["sync_failed"]
    assert recovered["history"] == pending["history"]


@pytest.mark.asyncio
async def test_bootstrap_and_reconcile_only_a_complete_mirror(db, github, tmp_path, monkeypatch):
    cache = Mock(cache_dir=tmp_path / "cold")
    cache.clone.return_value = True
    cache.mirror.mirror_dir = tmp_path / "mirror.git"
    cache.ensure_ref.return_value = True
    cache.fetch_full_history.return_value = False
    monkeypatch.setattr("project_dashboard.main2main_sync.get_github_cache", lambda: cache)
    scan = Mock(return_value=[])
    monkeypatch.setattr("project_dashboard.main2main_sync.scan_history", scan)
    with pytest.raises(RuntimeError, match="incomplete"):
        await sync_main2main(db, github)
    cache.clone.assert_called_once()
    scan.assert_not_called()
    pending = await read_upgrades(db)
    assert pending["sync_failed"] and pending["reconciled_at"] is None
    assert len(pending["history"]) == 2
    cache.fetch_full_history.return_value = True
    await sync_main2main(db, github)
    scan.assert_called_once_with(cache.mirror.mirror_dir, MERGE, allow_lazy_fetch=True)
    assert (await read_upgrades(db))["reconciled_at"]


@pytest.mark.asyncio
async def test_release_not_found_and_http_failure_are_distinct(db, github):
    collector = UpgradeCollector(db, github)
    github._request.side_effect = GitHubAPIError("Client error '404 Not Found'")
    assert await collector.upstream_time("tag", "v0.33.0") is None
    github._request.side_effect = GitHubAPIError("Server error '503' for /commits/404aa")
    with pytest.raises(GitHubAPIError, match="503"):
        await collector.upstream_time("commit", "404aa000")
