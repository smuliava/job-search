from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Callable
from uuid import UUID, uuid4

import httpx

from app.config import DEFAULT_MAX_VACANCY_AGE
from app.domain import CandidateProfile, NormalizedListing
from app.models import CollectionCounts, CollectionRunResponse, SourceQueryResult
from app.repository import CollectionRepository
from app.json_sources import JsonSourceAdapter
from app.sources import RssSourceAdapter, SourceFetchError

SourceAdapter = RssSourceAdapter | JsonSourceAdapter


class ProfileNotFoundError(LookupError):
    pass


class SourceUnavailableError(RuntimeError):
    def __init__(self, response: CollectionRunResponse) -> None:
        super().__init__("All source queries failed")
        self.response = response


@dataclass(slots=True)
class CollectionService:
    repository_factory: Callable[[], object]
    client_factory: Callable[[], httpx.AsyncClient]
    logger: logging.Logger
    _locks: defaultdict[str, asyncio.Lock]
    max_age: timedelta | None = DEFAULT_MAX_VACANCY_AGE

    @classmethod
    def create(cls, repository_factory: Callable[[], object], client_factory: Callable[[], httpx.AsyncClient], logger: logging.Logger, max_age: timedelta | None = DEFAULT_MAX_VACANCY_AGE) -> "CollectionService":
        return cls(repository_factory, client_factory, logger, defaultdict(asyncio.Lock), max_age)

    async def collect(self, adapter: SourceAdapter, profile_id: UUID, dry_run: bool) -> CollectionRunResponse:
        lock = self._locks[f"{adapter.name}:{profile_id}"]
        if lock.locked():
            raise RuntimeError("A collection run for this source and candidate is already in progress")
        async with lock:
            correlation_id = uuid4()
            async with self.repository_factory() as repository:
                profile = await repository.load_profile(profile_id)
                if profile is None:
                    raise ProfileNotFoundError(str(profile_id))
                skill_terms = await repository.load_skill_terms(profile_id)
                queries = adapter.build_queries(profile, skill_terms)
                return await self._collect_loaded_profile(
                    repository, adapter, profile, queries, dry_run, correlation_id
                )

    def _drop_old(self, listings: list[NormalizedListing]) -> list[NormalizedListing]:
        """Keep listings published within max_age. Listings without a date are kept: their age is unknown."""
        if self.max_age is None:
            return listings
        cutoff = datetime.now(UTC) - self.max_age
        return [item for item in listings if item.published_at is None or item.published_at >= cutoff]

    async def _collect_loaded_profile(self, repository: CollectionRepository, adapter: SourceAdapter, profile: CandidateProfile, queries: list, dry_run: bool, correlation_id: UUID) -> CollectionRunResponse:
        source_id: UUID | None = None
        run_id: UUID | None = None
        if not dry_run:
            source_id = await repository.ensure_source(adapter.name, adapter.base_url, adapter.source_type)
            run_id = await repository.create_run(source_id, {"correlation_id": str(correlation_id), "queries": [query.url for query in queries]})
        counts = CollectionCounts()
        results: list[SourceQueryResult] = []
        all_errors: list[str] = []
        seen: set[str] = set()
        async with self.client_factory() as client:
            for index, query in enumerate(queries):
                started = time.perf_counter()
                try:
                    listings = await adapter.fetch(client, query)
                    fresh = self._drop_old(listings)
                    counts.too_old += len(listings) - len(fresh)
                    listings = fresh
                    # Overlapping feeds (skill x category) return the same vacancy; count it once per run.
                    unique = [listing for listing in listings if listing.external_id not in seen]
                    seen.update(listing.external_id for listing in unique)
                    unique = [await adapter.enrich(client, listing) for listing in unique]
                    counts.found += len(unique)
                    counts.duplicates += len(listings) - len(unique)
                    if not dry_run and source_id and run_id:
                        for listing in unique:
                            try:
                                outcome = await repository.persist_listing(source_id, run_id, listing)
                                if outcome == "created":
                                    counts.created += 1
                                else:
                                    counts.updated += 1
                            except Exception as exc:  # Per-listing savepoints preserve other valid listings.
                                counts.failed += 1
                                all_errors.append(f"item persistence failed: {exc.__class__.__name__}")
                    results.append(SourceQueryResult(
                        role=query.role, url=query.url, unsupported_preferences=list(query.unsupported_preferences),
                        status="succeeded", items_found=len(listings),
                    ))
                    self.logger.info("collection_query_succeeded", extra={"correlation_id": correlation_id, "source": adapter.name, "candidate_profile_id": profile.id, "collection_run_id": run_id, "query_index": index, "items_found": len(listings), "duration_ms": round((time.perf_counter() - started) * 1000)})
                except (SourceFetchError, httpx.HTTPError) as exc:
                    counts.failed += 1
                    message = str(exc)
                    all_errors.append(message)
                    results.append(SourceQueryResult(
                        role=query.role, url=query.url, unsupported_preferences=list(query.unsupported_preferences),
                        status="failed", error=message,
                    ))
                    self.logger.warning("collection_query_failed", extra={"correlation_id": correlation_id, "source": adapter.name, "candidate_profile_id": profile.id, "collection_run_id": run_id, "query_index": index, "error_type": exc.__class__.__name__, "duration_ms": round((time.perf_counter() - started) * 1000)})
        successes = sum(result.status == "succeeded" for result in results)
        status = "succeeded" if successes == len(results) and not all_errors else "partial" if successes else "failed"
        response = CollectionRunResponse(
            correlation_id=correlation_id, source=adapter.name, candidate_profile_id=profile.id,
            dry_run=dry_run, collection_run_id=run_id, status=status, queries=results, counts=counts,
        )
        if run_id:
            await repository.finish_run(
                run_id, "completed" if status == "succeeded" else status, counts,
                "; ".join(all_errors) or None,
                {"correlation_id": str(correlation_id), "duplicates": counts.duplicates, "too_old": counts.too_old, "query_results": [result.model_dump(mode="json") for result in results]},
            )
        if status == "failed":
            raise SourceUnavailableError(response)
        return response

