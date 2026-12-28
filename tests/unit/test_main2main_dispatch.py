"""Main2Main uses one durable queue entry across Collector nodes."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call

import pytest

from collector.executor import CollectorRunner
from collector.worker import TaskContext
from infrastructure.core.github_audit import github_feature
from scheduler.service import DataSyncScheduler


@pytest.mark.asyncio
async def test_main2main_schedule_uses_one_active_key(monkeypatch):
    scheduler = DataSyncScheduler()
    monkeypatch.setattr(scheduler, "_initialize_github_client", Mock())
    monkeypatch.setattr(
        "scheduler.service.settings.PROJECT_DASHBOARD_CACHE_INTERVAL_MINUTES", 1440
    )
    scheduler.scheduler.start(paused=True)
    try:
        scheduler.start()
        job = scheduler.scheduler.get_job("main2main_sync")
        assert job.next_run_time <= datetime.now(UTC)
        # The repository mirrors refresh at 04:30 Shanghai time.
        refresh = datetime(2026, 12, 27, 20, 30, tzinfo=UTC)
        first = job.trigger.get_next_fire_time(None, refresh)
        assert first == refresh + timedelta(minutes=5)
        assert job.trigger.get_next_fire_time(first, first) == first + timedelta(
            minutes=10
        )

        session = AsyncMock()
        db = session.__aenter__.return_value
        monkeypatch.setattr(
            "scheduler.service.SessionLocal", Mock(return_value=session)
        )
        enqueue = AsyncMock(side_effect=[42, None])
        monkeypatch.setattr(
            "infrastructure.tasks.task_manager.TaskManager.create_task", enqueue
        )
        await job.func()
        await job.func()
        expected = call(
            db,
            "main2main_sync",
            {},
            "main2main_sync:active",
            required_capability="python",
        )
        assert enqueue.await_args_list == [expected, expected]
        assert db.commit.await_count == 2
    finally:
        scheduler.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_main2main_dispatch_preserves_sync_failure_and_closes_client(monkeypatch):
    session = AsyncMock()
    db = session.__aenter__.return_value
    db.execute.return_value = Mock()
    db.execute.return_value.fetchone.return_value = (
        "main2main_sync",
        {},
        "main2main_sync:active",
    )
    monkeypatch.setattr("collector.executor.SessionLocal", Mock(return_value=session))
    github = AsyncMock()
    monkeypatch.setattr("collector.executor.GitHubClient", Mock(return_value=github))
    monkeypatch.setattr(
        "infrastructure.tasks.scheduler_config.load_scheduler_runtime_config",
        AsyncMock(),
    )
    load_config = AsyncMock()
    monkeypatch.setattr(
        "infrastructure.core.github_config.load_github_runtime_config", load_config
    )
    sync = AsyncMock(side_effect=RuntimeError("sync failed"))
    monkeypatch.setattr("project_dashboard.main2main_sync.sync_main2main", sync)

    runner = CollectorRunner(Mock(_renew_interval=60))
    ctx = TaskContext(task_id=42, lease_token="lease-token", lease_generation=1)
    original_feature = github_feature.get()
    with pytest.raises(RuntimeError, match="sync failed"):
        await runner._execute_task(ctx, AsyncMock())
    load_config.assert_awaited_once()
    sync.assert_awaited_once_with(db, github.__aenter__.return_value)
    github.__aexit__.assert_awaited_once()
    assert github_feature.get() == original_feature
