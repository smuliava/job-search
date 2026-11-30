from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from app.domain import CandidateProfile, NormalizedListing
from app.service import CollectionService, SourceUnavailableError
from app.sources import DouRssAdapter, SourceFetchError


class FakeRepository:
    def __init__(self, profile: CandidateProfile) -> None:
        self.profile = profile
        self.created_runs: list[UUID] = []
        self.persisted: list[NormalizedListing] = []
        self.finished: list[tuple[str, object]] = []

    async def load_profile(self, profile_id: UUID) -> CandidateProfile | None:
        return self.profile if profile_id == self.profile.id else None

    async def load_skill_terms(self, profile_id: UUID) -> list[str]:
        return []

    async def ensure_source(self, name: str, base_url: str, source_type: str = "rss") -> UUID:
        return uuid4()

    async def create_run(self, source_id: UUID, metadata: dict[str, object]) -> UUID:
        run_id = uuid4()
        self.created_runs.append(run_id)
        return run_id

    async def persist_listing(self, source_id: UUID, run_id: UUID, listing: NormalizedListing) -> str:
        self.persisted.append(listing)
        return "created"

    async def finish_run(self, run_id: UUID, status: str, counts: object, error_message: str | None, metadata: dict[str, object]) -> None:
        self.finished.append((status, counts))


class FakeSession:
    def __init__(self, repository: FakeRepository) -> None:
        self.repository = repository

    async def __aenter__(self) -> FakeRepository:
        return self.repository

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeClient:
    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class SuccessfulAdapter(DouRssAdapter):
    async def fetch(self, client: httpx.AsyncClient, query: object) -> list[NormalizedListing]:
        return [
            NormalizedListing(
                external_id="1", title="Python Developer", company_name="Example", description="desc",
                url="https://example.test/jobs/1", canonical_url="https://example.test/jobs/1",
                published_at=None, location=None, remote_type="remote", seniority="middle", raw_payload={"title": "x"},
            )
        ]


class FailingAdapter(DouRssAdapter):
    async def fetch(self, client: httpx.AsyncClient, query: object) -> list[NormalizedListing]:
        raise SourceFetchError("DOU RSS request failed: ConnectError")


def make_service(repository: FakeRepository) -> CollectionService:
    return CollectionService.create(
        repository_factory=lambda: FakeSession(repository),
        client_factory=FakeClient,
        logger=logging.getLogger("test.collection"),
    )


@pytest.mark.asyncio
async def test_dry_run_fetches_without_creating_a_run_or_writing_listings() -> None:
    profile = CandidateProfile(uuid4(), None, "Kyiv", "remote", {"target_roles": ["Python"]})
    repository = FakeRepository(profile)

    result = await make_service(repository).collect(SuccessfulAdapter(), profile.id, dry_run=True)

    assert result.status == "succeeded"
    assert result.collection_run_id is None
    assert result.counts.found == 1
    assert repository.created_runs == []
    assert repository.persisted == []


@pytest.mark.asyncio
async def test_persisted_run_counts_created_listings() -> None:
    profile = CandidateProfile(uuid4(), None, None, "any", {"target_roles": ["Python"]})
    repository = FakeRepository(profile)

    result = await make_service(repository).collect(SuccessfulAdapter(), profile.id, dry_run=False)

    assert result.status == "succeeded"
    assert result.collection_run_id is not None
    assert result.counts.created == 1
    assert len(repository.persisted) == 1
    assert repository.finished[0][0] == "completed"


def listing(external_id: str, published_at: datetime | None) -> NormalizedListing:
    return NormalizedListing(
        external_id=external_id, title="Dev", company_name=None, description="d", url="https://x/" + external_id,
        canonical_url="https://x/" + external_id, published_at=published_at, location=None, remote_type="remote",
        seniority=None, raw_payload={},
    )


class MixedAgeAdapter(DouRssAdapter):
    async def fetch(self, client: httpx.AsyncClient, query: object) -> list[NormalizedListing]:
        now = datetime.now(UTC)
        return [
            listing("new", now - timedelta(hours=2)),
            listing("old", now - timedelta(days=3)),
            listing("undated", None),
        ]


@pytest.mark.asyncio
async def test_vacancies_older_than_one_day_are_skipped_by_default() -> None:
    profile = CandidateProfile(uuid4(), None, None, "any", {"target_roles": ["Python"]})
    repository = FakeRepository(profile)

    result = await make_service(repository).collect(MixedAgeAdapter(), profile.id, dry_run=False)

    assert result.counts.too_old == 3  # one old listing per query (3 DOU categories)
    assert [item.external_id for item in repository.persisted] == ["new", "undated"]


@pytest.mark.asyncio
async def test_age_limit_is_configurable_and_can_be_disabled() -> None:
    profile = CandidateProfile(uuid4(), None, None, "any", {"target_roles": ["Python"]})

    wide = FakeRepository(profile)
    service = make_service(wide)
    service.max_age = timedelta(days=7)
    await service.collect(MixedAgeAdapter(), profile.id, dry_run=False)
    assert [item.external_id for item in wide.persisted] == ["new", "old", "undated"]

    off = FakeRepository(profile)
    service = make_service(off)
    service.max_age = None
    result = await service.collect(MixedAgeAdapter(), profile.id, dry_run=False)
    assert result.counts.too_old == 0


@pytest.mark.asyncio
async def test_all_failed_queries_finish_the_run_and_raise_source_error() -> None:
    profile = CandidateProfile(uuid4(), None, None, "any", {"target_roles": ["Python"]})
    repository = FakeRepository(profile)

    with pytest.raises(SourceUnavailableError) as error:
        await make_service(repository).collect(FailingAdapter(), profile.id, dry_run=False)

    assert error.value.response.status == "failed"
    assert repository.finished[0][0] == "failed"
