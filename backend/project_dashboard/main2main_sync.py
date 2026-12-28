"""Collect merged changes to the two vLLM pins. No open-PR search is needed."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.clients.github_cache import get_github_cache
from infrastructure.clients.github_client import GitHubAPIError, GitHubClient
from infrastructure.persistence.models import Main2MainUpgrade, ProjectDashboardConfig
from project_dashboard.main2main import SNAPSHOT_KEY, get_snapshot, iso_time
from project_dashboard.main2main_history import PINS, VALID_REF, BaselineChange, scan_history

UPSTREAM = "/repos/vllm-project/vllm"


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)


class UpgradeCollector:
    def __init__(self, db: AsyncSession, github: GitHubClient):
        self.db = db
        self.github = github
        self.repo = f"/repos/{github.owner}/{github.repo}"
        self.times: dict[tuple[str, str], datetime | None] = {}
        self.known: dict[tuple[str, str], Main2MainUpgrade] = {}

    async def upstream_time(self, kind: str, ref: str) -> datetime | None:
        key = (kind, ref)
        if key not in self.times:
            # A lightweight tag, or an old removed release, may have no publication date.
            path = f"releases/tags/{quote(ref, safe='')}" if kind == "tag" else f"commits/{ref}"
            try:
                data = await self.github._request("GET", f"{UPSTREAM}/{path}")
            except GitHubAPIError as exc:
                if not re.search(r"\b(?:404 Not Found|422 Unprocessable)\b", str(exc)):
                    raise
                self.times[key] = None
            else:
                date = (
                    data.get("published_at")
                    if kind == "tag"
                    else data["commit"]["committer"]["date"]
                )
                self.times[key] = _utc(date) if date else None
        return self.times[key]

    async def record(self, change: BaselineChange) -> None:
        key = (change.kind, change.sha)
        row = self.known.get(key)
        if row is None:
            prs = await self.github._request("GET", f"{self.repo}/commits/{change.sha}/pulls")

            # Do not count other PRs for the same target, closed PRs, or direct pushes.
            def matches(p: dict) -> bool:
                return (
                    p["base"]["ref"] == "main"
                    and bool(p.get("merged_at"))
                    and p.get("merge_commit_sha") == change.sha
                )

            pr = next((p for p in prs if matches(p)), None)
            if pr is None and change.pr_number:
                candidate = await self.github.get_pr_detail(
                    self.github.owner, self.github.repo, change.pr_number
                )
                if candidate and matches(candidate):
                    pr = candidate
            if pr is None:
                return
            row = Main2MainUpgrade(
                kind=change.kind,
                merge_sha=change.sha,
                from_ref=change.before,
                to_ref=change.after,
                pr_number=pr["number"],
                author=(pr.get("user") or {}).get("login") or "—",
                merged_at=_utc(pr["merged_at"]),
            )
            self.known[key] = row
            self.db.add(row)
        if row.from_time is None:
            row.from_time = await self.upstream_time(change.kind, row.from_ref)
        if row.to_time is None:
            row.to_time = await self.upstream_time(change.kind, row.to_ref)

    async def read_pin(self, kind: str, head: str, old: dict) -> tuple[str, str]:
        """Page back to the last successful change, even after a multi-day outage."""
        path = PINS[kind]
        cursor = old.get("merge_sha")
        # On first run publish the two latest changes before the full mirror backfill.
        size = 30 if cursor else 1
        page = 1
        newest = None
        while True:
            commits = await self.github._request(
                "GET",
                f"{self.repo}/commits",
                params={"sha": head, "path": path, "page": page, "per_page": size},
            )
            for item in commits:
                sha = item["sha"]
                if sha == cursor:
                    return newest or (old["ref"], cursor)
                value = (await self.github.get_repository_file_content(path, sha)).strip()
                if not VALID_REF[kind].fullmatch(value):
                    raise ValueError(f"Invalid {kind} baseline at {sha}")
                if newest is None:
                    # A path-filtered log can expose a side-branch commit for a merge.
                    # Read the actual pin from the fixed main head in that case.
                    current = (
                        value
                        if sha == head
                        else (await self.github.get_repository_file_content(path, head)).strip()
                    )
                    if not VALID_REF[kind].fullmatch(current):
                        raise ValueError(f"Invalid {kind} baseline at {head}")
                    newest = (current, sha)
                if not item["parents"]:
                    continue
                parent = item["parents"][0]["sha"]
                try:
                    previous = (await self.github.get_repository_file_content(path, parent)).strip()
                except GitHubAPIError as exc:
                    # When a cursor is no longer reachable we can hit the anchor's creation.
                    if "404 Not Found" in str(exc) and item is commits[-1] and len(commits) < size:
                        continue
                    raise
                if previous != value and VALID_REF[kind].fullmatch(previous):
                    await self.record(BaselineChange(kind, sha, previous, value, None))
            if not cursor or len(commits) < size:
                break
            page += 1
        if not newest:
            raise RuntimeError(f"Missing {kind} baseline history")
        return newest

    async def track(self, kind: str, head: str, old: dict, now: datetime) -> dict:
        value, sha = await self.read_pin(kind, head, old)
        behind = None
        if kind == "commit":
            tip = (await self.github._request("GET", f"{UPSTREAM}/branches/main"))["commit"]
            latest = tip["sha"]
            latest_time = _utc(tip["commit"]["committer"]["date"])
            if value == latest:
                behind = 0
            elif value == old.get("ref") and latest == old.get("latest_ref"):
                behind = old.get("behind")
            else:
                comparison = await self.github._request(
                    "GET", f"{UPSTREAM}/compare/{value}...{latest}", params={"per_page": 1}
                )
                if comparison["behind_by"] == 0:
                    behind = comparison["ahead_by"]
        elif value == old.get("ref") and now - _utc(old["checked_at"]) < timedelta(minutes=30):
            return {**old, "merge_sha": sha}
        else:
            release = await self.github._request("GET", f"{UPSTREAM}/releases/latest")
            latest = release["tag_name"]
            latest_time = _utc(release["published_at"])
        self.times[kind, latest] = latest_time
        return {
            "ref": value,
            "merge_sha": sha,
            "time": iso_time(await self.upstream_time(kind, value)),
            "latest_ref": latest,
            "latest_time": iso_time(latest_time),
            "behind": behind,
            "checked_at": iso_time(now),
        }

    async def collect(self) -> None:
        snapshot = await get_snapshot(self.db)
        if snapshot is None:
            snapshot = ProjectDashboardConfig(config_key=SNAPSHOT_KEY, config_value={})
            self.db.add(snapshot)
        state = dict(snapshot.config_value)
        for row in await self.db.scalars(select(Main2MainUpgrade)):
            self.known[row.kind, row.merge_sha] = row
            if row.from_time:
                self.times[row.kind, row.from_ref] = row.from_time
            if row.to_time:
                self.times[row.kind, row.to_ref] = row.to_time

        head = await self.github.get_branch_head("main")
        if not head or not head.get("sha"):
            raise RuntimeError("Cannot resolve Ascend main")
        now = datetime.now(UTC).replace(tzinfo=None)
        tracks = {}
        for kind in PINS:
            old = state.get("tracks", {}).get(kind, {})
            tracks[kind] = await self.track(kind, head["sha"], old, now)
        state.update(tracks=tracks, synced_at=iso_time(now), sync_failed=False)
        snapshot.config_value = dict(state)
        await self.db.commit()

        # The first API page has only the latest change. A stale mirror branch
        # would skip any intervening changes until the next daily backfill.
        last = state.get("reconciled_at")
        if last and now - _utc(last) < timedelta(days=1):
            return
        cache = get_github_cache()
        if not (cache.cache_dir / ".git").exists():
            if not await asyncio.to_thread(cache.clone):
                raise RuntimeError("Cannot initialize the Ascend history mirror")
        ref = head["sha"]
        if not await asyncio.to_thread(cache.ensure_ref, ref, branch="main"):
            raise RuntimeError(f"Cannot fetch Ascend main at {ref} for history reconciliation")
        if cache.mirror and not cache.fetch_full_history():
            raise RuntimeError("Cannot reconcile an incomplete repository mirror")
        repo = cache.mirror.mirror_dir if cache.mirror else cache.cache_dir
        changes = await asyncio.to_thread(
            scan_history, repo, ref, allow_lazy_fetch=True
        )
        for index, change in enumerate(reversed(changes), start=1):
            await self.record(change)
            if index % 25 == 0:
                await self.db.commit()
        snapshot.config_value = {**state, "reconciled_at": iso_time(now)}
        await self.db.commit()


async def sync_main2main(db: AsyncSession, github: GitHubClient) -> None:
    try:
        await UpgradeCollector(db, github).collect()
    except Exception:
        await db.rollback()
        snapshot = await get_snapshot(db)
        if snapshot is None:
            snapshot = ProjectDashboardConfig(config_key=SNAPSHOT_KEY, config_value={})
            db.add(snapshot)
        snapshot.config_value = {**snapshot.config_value, "sync_failed": True}
        await db.commit()
        raise
