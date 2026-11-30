from __future__ import annotations

import asyncio
import logging
import random
from typing import Awaitable, Callable
from uuid import UUID

from app.evaluation_service import EvaluationService
from app.models import CollectionRunResponse
from app.service import CollectionService, SourceUnavailableError
from app.service import SourceAdapter

EVALUATION_CHECK_SECONDS = 300.0  # 5 minutes
EVALUATION_BATCH_SIZE = 50
MIN_INTERVAL_SECONDS = 600.0  # 10 minutes
MAX_INTERVAL_SECONDS = 900.0  # 15 minutes
JSON_MIN_INTERVAL_SECONDS = 900.0  # Global remote boards (Remote OK, Jobicy) update less often: 15-30 minutes.
JSON_MAX_INTERVAL_SECONDS = 1800.0


async def run_collection_forever(
    adapter: SourceAdapter,
    service: CollectionService,
    profile_id: UUID,
    logger: logging.Logger,
    on_new_listings: Callable[[int], Awaitable[None]] | None = None,
    min_seconds: float = MIN_INTERVAL_SECONDS,
    max_seconds: float = MAX_INTERVAL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Persisted collection loop for one RSS source. Waits a random 10-15 minutes between runs.

    Errors are logged and never stop the loop; cancellation stops it.
    """
    name = adapter.name
    logger.info(f"{name}_worker_started", extra={"source": name, "candidate_profile_id": profile_id, "min_seconds": min_seconds, "max_seconds": max_seconds})
    while True:
        try:
            response: CollectionRunResponse = await service.collect(adapter, profile_id, False)
            logger.info(f"{name}_worker_run_finished", extra={
                "source": name, "collection_run_id": response.collection_run_id, "status": response.status,
                "items_found": response.counts.found, "items_created": response.counts.created, "items_updated": response.counts.updated,
                "items_duplicates": response.counts.duplicates, "items_failed": response.counts.failed,
            })
            if response.counts.created and on_new_listings is not None:
                try:
                    await on_new_listings(response.counts.created)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(f"{name}_worker_pipeline_failed", extra={"source": name, "error_type": exc.__class__.__name__, "error": str(exc)})
        except asyncio.CancelledError:
            logger.info(f"{name}_worker_stopped", extra={"source": name})
            raise
        except SourceUnavailableError:
            logger.warning(f"{name}_worker_source_unavailable", extra={"source": name})
        except Exception as exc:
            logger.error(f"{name}_worker_run_failed", exc_info=True, extra={"source": name, "error_type": exc.__class__.__name__, "error": str(exc)})
        delay = random.uniform(min_seconds, max_seconds)
        logger.info(f"{name}_worker_next_run", extra={"source": name, "in_seconds": round(delay)})
        await sleep(delay)


async def run_evaluation_forever(
    service: EvaluationService,
    profile_id: UUID,
    logger: logging.Logger,
    interval_seconds: float = EVALUATION_CHECK_SECONDS,
    batch_size: int = EVALUATION_BATCH_SIZE,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Ollama processing loop: evaluates all unprocessed vacancies one by one, then checks again after 5 minutes.

    The loop is sequential, so a new check never starts while processing is running. The service's shared lock
    also keeps it from overlapping with API-triggered evaluations (the check is then skipped until next time).
    A pass repeats while it completes at least one vacancy; vacancies that only fail are retried on the next check.
    """
    logger.info("evaluation_worker_started", extra={"candidate_profile_id": profile_id, "interval_seconds": interval_seconds})
    while True:
        try:
            processed = 0
            while True:
                response = await service.evaluate(profile_id, None, None, batch_size, False)
                completed = sum(item.status == "completed" for item in response.items)
                processed += completed
                if completed == 0:  # Nothing left, or only failing vacancies remain.
                    break
            logger.info("evaluation_worker_idle", extra={"candidate_profile_id": profile_id, "items_completed": processed})
        except asyncio.CancelledError:
            logger.info("evaluation_worker_stopped")
            raise
        except RuntimeError as exc:  # Another evaluation (API / LinkedIn hook) holds the lock.
            logger.info("evaluation_worker_skipped", extra={"reason": str(exc)})
        except Exception as exc:
            logger.error("evaluation_worker_run_failed", exc_info=True, extra={"error_type": exc.__class__.__name__, "error": str(exc)})
        logger.info("evaluation_worker_next_check", extra={"in_seconds": interval_seconds})
        await sleep(interval_seconds)
