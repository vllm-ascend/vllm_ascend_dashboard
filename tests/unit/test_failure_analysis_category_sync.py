from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from contracts.schemas import DailyFailureBatchUpdateRequest
from failure_analysis.failure_analysis import FailureAnalysisService


def _result(records):
    return SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: records),
    )


@pytest.mark.asyncio
async def test_sync_does_not_backfill_actual_problem_category_from_ai():
    record = SimpleNamespace(problem_category=None, is_ci_issue=None, updated_by=None, conclusion="failure")
    db = AsyncMock()
    db.execute.return_value = _result([record])

    changed = await FailureAnalysisService._sync_problem_category_to_daily_failure(
        db,
        job_id=123,
        run_id=456,
        workflow_name="Nightly-A3",
        job_name="test-job",
        problem_category="环境问题",
        is_ci_issue=True,
    )

    assert changed == 1
    assert record.problem_category is None
    assert record.is_ci_issue is True
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_sync_falls_back_for_legacy_daily_record_is_ci_issue_only():
    record = SimpleNamespace(problem_category="其他", is_ci_issue=None, updated_by=None, conclusion="failure")
    db = AsyncMock()
    db.execute.side_effect = [_result([]), _result([record])]

    changed = await FailureAnalysisService._sync_problem_category_to_daily_failure(
        db,
        job_id=123,
        run_id=456,
        workflow_name="Nightly-A3",
        job_name="test-job",
        problem_category="环境问题",
        is_ci_issue=False,
    )

    assert changed == 1
    assert record.problem_category == "其他"
    assert record.is_ci_issue is False
    assert db.execute.await_count == 2


@pytest.mark.asyncio
async def test_sync_preserves_manual_is_ci_issue_and_ignores_category_only_call():
    manual_record = SimpleNamespace(
        problem_category=None,
        is_ci_issue=False,
        updated_by="alice",
        conclusion="failure",
    )
    db = AsyncMock()
    db.execute.return_value = _result([manual_record])

    changed_manual = await FailureAnalysisService._sync_problem_category_to_daily_failure(
        db,
        job_id=123,
        run_id=456,
        workflow_name="Nightly-A3",
        job_name="test-job",
        problem_category="环境问题",
        is_ci_issue=True,
    )
    assert changed_manual == 0
    assert manual_record.problem_category is None
    assert manual_record.is_ci_issue is False

    db2 = AsyncMock()
    changed_none = await FailureAnalysisService._sync_problem_category_to_daily_failure(
        db2,
        job_id=123,
        run_id=456,
        workflow_name="Nightly-A3",
        job_name="test-job",
        problem_category="环境问题",
        is_ci_issue=None,
    )
    assert changed_none == 0
    db2.execute.assert_not_awaited()


def test_extract_ledger_is_ci_issue():
    assert FailureAnalysisService._extract_ledger_is_ci_issue(None) is None
    assert FailureAnalysisService._extract_ledger_is_ci_issue(SimpleNamespace(evidence_ledger=None)) is None
    assert (
        FailureAnalysisService._extract_ledger_is_ci_issue(
            SimpleNamespace(evidence_ledger={"classification": {"is_ci_issue": True}})
        )
        is True
    )
    assert (
        FailureAnalysisService._extract_ledger_is_ci_issue(
            SimpleNamespace(evidence_ledger={"classification": {"is_ci_issue": False}})
        )
        is False
    )
    assert (
        FailureAnalysisService._extract_ledger_is_ci_issue(
            SimpleNamespace(evidence_ledger={"classification": {"is_ci_issue": "yes"}})
        )
        is None
    )


def test_daily_failure_batch_update_preserves_unset_fields():
    update = DailyFailureBatchUpdateRequest(processing_status="处理中")

    assert update.model_fields_set == {"processing_status"}
    assert update.model_dump(exclude_unset=True) == {"processing_status": "处理中"}


def test_daily_failure_batch_update_tracks_owner_assignment():
    update = DailyFailureBatchUpdateRequest(owner="admin")

    assert update.model_fields_set == {"owner"}
    assert update.model_dump(exclude_unset=True) == {"owner": "admin"}


def test_daily_failure_batch_update_tracks_owner_clear():
    update = DailyFailureBatchUpdateRequest(owner=None)

    assert update.model_fields_set == {"owner"}
    assert update.model_dump(exclude_unset=True) == {"owner": None}
