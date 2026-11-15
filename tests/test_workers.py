from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest

from app.models import CollectionCounts, CollectionRunResponse
from app.service import SourceUnavailableError
from app.sources import DouRssAdapter
from app.workers import run_collection_forever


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
