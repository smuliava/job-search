from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest

from app.models import CollectionCounts, CollectionRunResponse
from app.service import SourceUnavailableError
from app.sources import DouRssAdapter
from app.models import EvaluationItem, EvaluationRunResponse
from app.workers import run_collection_forever, run_evaluation_forever


class FakeService:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, bool]] = []

    async def collect(self, adapter: object, profile_id: object, dry_run: bool) -> CollectionRunResponse:
        self.calls.append((adapter.name, dry_run))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _response(created: int = 0) -> CollectionRunResponse:
    return CollectionRunResponse(
        correlation_id=uuid4(), source="dou", candidate_profile_id=uuid4(), dry_run=False,
        status="succeeded", queries=[], counts=CollectionCounts(created=created),
    )


@pytest.mark.asyncio
async def test_worker_runs_persisted_collection_and_sleeps_10_to_15_minutes_surviving_errors() -> None:
    service = FakeService([RuntimeError("boom"), _response(created=2), SourceUnavailableError(_response())])
    sleeps: list[float] = []
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logging.getLogger("test").addHandler(Capture())
    logging.getLogger("test").setLevel(logging.INFO)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_collection_forever(DouRssAdapter(), service, uuid4(), logging.getLogger("test"), sleep=fake_sleep)

    assert not [r for r in records if r.levelno >= logging.ERROR and r.getMessage() != "dou_worker_run_failed"]
    assert sum(r.getMessage() == "dou_worker_run_failed" for r in records) == 1  # Only the deliberate RuntimeError.
    assert any(r.getMessage() == "dou_worker_run_finished" and r.items_created == 2 for r in records)
    assert service.calls == [("dou", False)] * 3
    assert len(sleeps) == 3
    assert all(600 <= delay <= 900 for delay in sleeps)


@pytest.mark.asyncio
async def test_worker_calls_hook_with_created_count() -> None:
    service = FakeService([_response(created=3)])
    counts: list[int] = []

    async def hook(count: int) -> None:
        counts.append(count)

    async def stop(delay: float) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_collection_forever(DouRssAdapter(), service, uuid4(), logging.getLogger("test"), hook, sleep=stop)

    assert counts == [3]


class FakeEvaluationService:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[object, ...]] = []
        self.running = False

    async def evaluate(self, profile_id: object, source: object, vacancy_id: object, limit: int, dry_run: bool) -> EvaluationRunResponse:
        assert not self.running  # Never two evaluations at once.
        self.running = True
        try:
            await asyncio.sleep(0)
            self.calls.append((source, vacancy_id, limit, dry_run))
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            statuses = outcome
        finally:
            self.running = False
        items = [
            EvaluationItem(vacancy_id=uuid4(), title="t", status=status, duration_ms=1, error="x" if status == "failed" else None)
            for status in statuses
        ]
        return EvaluationRunResponse(correlation_id=uuid4(), candidate_profile_id=uuid4(), model="m", dry_run=dry_run, items=items)


@pytest.mark.asyncio
async def test_evaluation_worker_drains_queue_then_waits_5_minutes_and_survives_errors() -> None:
    service = FakeEvaluationService([
        ["completed", "completed"], ["completed"], [],   # drained -> sleep
        RuntimeError("An evaluation run is already in progress"),  # lock busy -> sleep
        ["failed"],                                       # only failures -> sleep, no tight loop
        ValueError("boom"),                               # unexpected -> sleep
    ])
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 4:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_evaluation_forever(service, uuid4(), logging.getLogger("test"), sleep=fake_sleep)

    assert sleeps == [300.0] * 4
    assert len(service.calls) == 6
    assert all(call == (None, None, 50, False) for call in service.calls)
