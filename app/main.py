from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import AsyncIterator
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status

from app.config import Settings
from app.logging import configure_logging
from app.analyzer import JobAnalyzer
from app.evaluation_service import EvaluationService
from app.linkedin import GuestJobFetcher, ImapMailbox, LinkedInWorker, run_forever
from app.models import (
    CollectionRequest, CollectionRunDetail, CollectionRunResponse, EvaluatedVacancy, EvaluationRequest, EvaluationStats, EvaluationRunResponse,
    Recommendation, ReviewedUpdate,
)
from app.ollama import OllamaClient
from app.repository import Database
from app.service import CollectionService, ProfileNotFoundError, SourceUnavailableError
from app.json_sources import JobicyAdapter, RemoteOkAdapter
from app.sources import DjinniRssAdapter, DouRssAdapter
from app.workers import (
    JSON_MAX_INTERVAL_SECONDS, JSON_MIN_INTERVAL_SECONDS, run_collection_forever, run_evaluation_forever,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_environment()
    configure_logging(settings.log_dir)
    logger = logging.getLogger("job_search")

    evaluation_lock = asyncio.Lock()  # Shared: only one local-model run at a time across all requests.

    def build_evaluation_service(database: Database) -> EvaluationService:
        ollama = OllamaClient(
            client_factory=lambda: httpx.AsyncClient(timeout=settings.ollama_timeout_seconds),
            base_url=settings.ollama_base_url, model=settings.ollama_model, num_ctx=settings.ollama_num_ctx,
        )
        return EvaluationService(database.session, JobAnalyzer(ollama), logger, evaluation_lock)

    def build_linkedin_worker(database: Database) -> LinkedInWorker | None:
        if not settings.enable_linkedin_search:
            logger.info("linkedin_worker_disabled", extra={"reason": "ENABLE_LINKEDIN_SEARCH is not true"})
            return None
        if not (settings.imap_user and settings.imap_password):
            logger.warning("linkedin_worker_disabled", extra={"reason": "IMAP_USER / IMAP_PASSWORD not set"})
            return None
        logger.info("linkedin_worker_enabled", extra={
            "imap_host": settings.imap_host, "imap_port": settings.imap_port, "imap_user": settings.imap_user,
            "folder": settings.linkedin_folder, "poll_seconds": settings.linkedin_poll_seconds,
        })
        return LinkedInWorker(
            ImapMailbox(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password, settings.linkedin_folder, logger),
            database.session,
            GuestJobFetcher(lambda: httpx.AsyncClient(timeout=settings.http_timeout_seconds, follow_redirects=True), logger=logger),
            logger,
        )

    def build_collection_workers(database: Database, profile_id: UUID | None) -> list[asyncio.Task[None]]:
        adapters = [
            adapter for adapter, enabled in (
                (DouRssAdapter(), settings.enable_dou_search), (DjinniRssAdapter(), settings.enable_djinni_search),
                (RemoteOkAdapter(), settings.enable_remoteok_search), (JobicyAdapter(), settings.enable_jobicy_search),
            ) if enabled
        ]
        if not adapters:
            logger.info("collection_workers_disabled", extra={"reason": "No ENABLE_*_SEARCH collection flag is true"})
            return []
        if profile_id is None:
            logger.warning("collection_workers_disabled", extra={"reason": "COLLECTION_CANDIDATE_PROFILE_ID not set"})
            return []
        service = CollectionService.create(
            repository_factory=database.session,
            client_factory=lambda: httpx.AsyncClient(timeout=settings.http_timeout_seconds, follow_redirects=True),
            logger=logger,
        )
        return [
            asyncio.create_task(
                run_collection_forever(adapter, service, profile_id, logger, **(
                    {"min_seconds": JSON_MIN_INTERVAL_SECONDS, "max_seconds": JSON_MAX_INTERVAL_SECONDS}
                    if isinstance(adapter, (RemoteOkAdapter, JobicyAdapter)) else {}
                ))
            )
            for adapter in adapters
        ]

    def build_evaluation_worker(database: Database, profile_id: UUID | None) -> list[asyncio.Task[None]]:
        if not settings.enable_ollama_processing:
            logger.info("evaluation_worker_disabled", extra={"reason": "ENABLE_OLLAMA_PROCESSING is not true"})
            return []
        if profile_id is None:
            logger.warning("evaluation_worker_disabled", extra={"reason": "COLLECTION_CANDIDATE_PROFILE_ID not set"})
            return []
        return [asyncio.create_task(run_evaluation_forever(build_evaluation_service(database), profile_id, logger))]

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        tasks: list[asyncio.Task[None]] = []
        if settings.database_url:
            app.state.database = Database(settings.database_url)
            profile_id = UUID(settings.collection_candidate_profile_id) if settings.collection_candidate_profile_id else None
            worker = build_linkedin_worker(app.state.database)
            if worker is not None:
                tasks.append(asyncio.create_task(run_forever(worker, settings.linkedin_poll_seconds, logger)))
            tasks.extend(build_collection_workers(app.state.database, profile_id))
            tasks.extend(build_evaluation_worker(app.state.database, profile_id))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()

    app = FastAPI(title="Job Search Collector", version="0.1.0", lifespan=lifespan)

    def get_service(request: Request) -> CollectionService:
        database = getattr(request.app.state, "database", None)
        if database is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DATABASE_URL is not configured")
        return CollectionService.create(
            repository_factory=database.session,
            client_factory=lambda: httpx.AsyncClient(timeout=settings.http_timeout_seconds, follow_redirects=True),
            logger=logger,
        )

    async def run_collection(adapter: DouRssAdapter | DjinniRssAdapter | RemoteOkAdapter | JobicyAdapter, body: CollectionRequest, service: CollectionService) -> CollectionRunResponse:
        try:
            return await service.collect(adapter, body.candidate_profile_id, body.dry_run)
        except ProfileNotFoundError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate profile was not found") from None
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except SourceUnavailableError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.response.model_dump(mode="json")) from exc

    def get_evaluation_service(request: Request) -> EvaluationService:
        database = getattr(request.app.state, "database", None)
        if database is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DATABASE_URL is not configured")
        return build_evaluation_service(database)

    @app.post("/api/v1/evaluations", response_model=EvaluationRunResponse)
    async def evaluate_vacancies(body: EvaluationRequest, service: EvaluationService = Depends(get_evaluation_service)) -> EvaluationRunResponse:
        try:
            return await service.evaluate(body.candidate_profile_id, body.source, body.vacancy_id, body.limit, body.dry_run)
        except ProfileNotFoundError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate profile was not found") from None
        except RuntimeError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @app.get("/api/v1/evaluated-vacancies", response_model=list[EvaluatedVacancy])
    async def list_evaluated_vacancies(
        request: Request,
        recommendation: list[Recommendation] = Query(default=["match", "possible_match", "strong_match"]),
        candidate_profile_id: UUID | None = None,
        evaluated_from: datetime | None = None,
        evaluated_to: datetime | None = None,
        reviewed: bool | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[EvaluatedVacancy]:
        database = getattr(request.app.state, "database", None)
        if database is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DATABASE_URL is not configured")
        async with database.session() as repository:
            return await repository.list_evaluated_vacancies(
                list(recommendation), candidate_profile_id, limit, offset, evaluated_from, evaluated_to, reviewed,
            )

    @app.get("/api/v1/evaluation-stats", response_model=EvaluationStats)
    async def get_evaluation_stats(request: Request, candidate_profile_id: UUID | None = None) -> EvaluationStats:
        database = getattr(request.app.state, "database", None)
        if database is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DATABASE_URL is not configured")
        async with database.session() as repository:
            return await repository.get_evaluation_stats(candidate_profile_id)

    @app.patch("/api/v1/evaluations/{evaluation_id}/reviewed", response_model=ReviewedUpdate)
    async def set_evaluation_reviewed(evaluation_id: UUID, body: ReviewedUpdate, request: Request) -> ReviewedUpdate:
        database = getattr(request.app.state, "database", None)
        if database is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DATABASE_URL is not configured")
        async with database.session() as repository:
            updated = await repository.set_evaluation_reviewed(evaluation_id, body.reviewed)
        if not updated:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluation was not found")
        return body

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/collections/dou", response_model=CollectionRunResponse)
    async def collect_dou(body: CollectionRequest, service: CollectionService = Depends(get_service)) -> CollectionRunResponse:
        return await run_collection(DouRssAdapter(), body, service)

    @app.post("/api/v1/collections/djinni", response_model=CollectionRunResponse)
    async def collect_djinni(body: CollectionRequest, service: CollectionService = Depends(get_service)) -> CollectionRunResponse:
        return await run_collection(DjinniRssAdapter(), body, service)

    @app.post("/api/v1/collections/remoteok", response_model=CollectionRunResponse)
    async def collect_remoteok(body: CollectionRequest, service: CollectionService = Depends(get_service)) -> CollectionRunResponse:
        return await run_collection(RemoteOkAdapter(), body, service)

    @app.post("/api/v1/collections/jobicy", response_model=CollectionRunResponse)
    async def collect_jobicy(body: CollectionRequest, service: CollectionService = Depends(get_service)) -> CollectionRunResponse:
        return await run_collection(JobicyAdapter(), body, service)

    @app.get("/api/v1/collection-runs/{run_id}", response_model=CollectionRunDetail)
    async def get_collection_run(run_id: UUID, request: Request) -> CollectionRunDetail:
        database = getattr(request.app.state, "database", None)
        if database is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DATABASE_URL is not configured")
        async with database.session() as repository:
            result = await repository.get_run(run_id)
        if result is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection run was not found")
        return result

    return app


app = create_app()

