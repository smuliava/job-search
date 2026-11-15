from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Callable
from uuid import UUID, uuid4

from app.analyzer import PROMPT_VERSION, JobAnalyzer
from app.models import EvaluationItem, EvaluationRunResponse
from app.ollama import OllamaError
from app.service import ProfileNotFoundError


class EvaluationService:
    """Runs the local-LLM fit analysis. One model call at a time to avoid exhausting local RAM/VRAM."""

    def __init__(self, repository_factory: Callable[[], object], analyzer: JobAnalyzer, logger: logging.Logger, lock: asyncio.Lock) -> None:
        self.repository_factory = repository_factory
        self.analyzer = analyzer
        self.logger = logger
        self._lock = lock

    def _log(self, event: str, level: int = logging.INFO, **fields: object) -> None:
        self.logger.log(level, event, extra=fields)

    def _model_logger(self, context: dict[str, object]) -> Callable[[str, dict], None]:
        """Turn raw Ollama progress events into structured log lines carrying the run/vacancy context."""
        def on_event(event: str, data: dict) -> None:
            level = logging.WARNING if event == "invalid_answer" else logging.INFO
            self._log(f"model_{event}", level, **context, **data)
        return on_event

    async def evaluate(self, profile_id: UUID, source: str | None, vacancy_id: UUID | None, limit: int, dry_run: bool) -> EvaluationRunResponse:
        if self._lock.locked():
            raise RuntimeError("An evaluation run is already in progress")
        async with self._lock:
            correlation_id = uuid4()
            run = {"correlation_id": correlation_id, "candidate_profile_id": profile_id}
            run_started = time.perf_counter()
            items: list[EvaluationItem] = []
            self._log("evaluation_run_started", **run, model=self.analyzer.model, source=source, limit=limit, dry_run=dry_run, requested_vacancy_id=vacancy_id)
            async with self.repository_factory() as repository:
                dossier = await repository.load_candidate_dossier(profile_id)
                if dossier is None:
                    raise ProfileNotFoundError(str(profile_id))
                self._log(
                    "candidate_dossier_loaded", **run, dossier_chars=len(json.dumps(dossier, ensure_ascii=False)),
                    skills=len(dossier.get("skills", [])), work_experiences=len(dossier.get("work_experience", [])),
                    projects=len(dossier.get("projects", [])),
                )
                vacancies = await repository.load_vacancies_for_evaluation(
                    profile_id, self.analyzer.model, PROMPT_VERSION, source, vacancy_id, limit,
                )
                self._log("vacancies_selected", **run, count=len(vacancies), titles=[v.title for v in vacancies])
                for position, vacancy in enumerate(vacancies, start=1):
                    context = {**run, "vacancy_id": vacancy.id, "vacancy_title": vacancy.title,
                               "company": vacancy.company_name, "position": f"{position}/{len(vacancies)}"}
                    started = time.perf_counter()
                    self._log("vacancy_analysis_started", **context, description_chars=len(vacancy.description or ""))
                    try:
                        result = await self.analyzer.analyze(dossier, vacancy, self._model_logger(context))
                        duration_ms = round((time.perf_counter() - started) * 1000)
                        analysis = result.analysis
                        self._log(
                            "analysis_result", **context, overall_score=analysis.overall_score,
                            technical_score=analysis.technical_score, recommendation=analysis.recommendation,
                            missing_skills=[item.skill for item in analysis.missing_skills],
                            findings=len(analysis.findings),
                        )
                        evaluation_id = None
                        if not dry_run:
                            evaluation_id = await repository.save_evaluation(
                                vacancy.id, profile_id, self.analyzer.model, PROMPT_VERSION,
                                analysis, duration_ms, result.raw_response,
                            )
                            self._log("evaluation_saved", **context, evaluation_id=evaluation_id)
                        items.append(EvaluationItem(
                            vacancy_id=vacancy.id, title=vacancy.title, company=vacancy.company_name, url=vacancy.url,
                            status="completed", evaluation_id=evaluation_id, duration_ms=duration_ms, analysis=analysis,
                        ))
                        self._log("vacancy_analysis_finished", **context, duration_ms=duration_ms, dry_run=dry_run)
                    except OllamaError as exc:
                        duration_ms = round((time.perf_counter() - started) * 1000)
                        items.append(EvaluationItem(
                            vacancy_id=vacancy.id, title=vacancy.title, company=vacancy.company_name, url=vacancy.url,
                            status="failed", duration_ms=duration_ms, error=str(exc),
                        ))
                        self._log("vacancy_analysis_failed", logging.WARNING, **context, error_type=exc.__class__.__name__, error=str(exc), duration_ms=duration_ms)
            self._log(
                "evaluation_run_finished", **run, model=self.analyzer.model, vacancies=len(items),
                completed=sum(item.status == "completed" for item in items),
                failed=sum(item.status == "failed" for item in items),
                duration_ms=round((time.perf_counter() - run_started) * 1000),
            )
            return EvaluationRunResponse(
                correlation_id=correlation_id, candidate_profile_id=profile_id, model=self.analyzer.model,
                dry_run=dry_run, items=items,
            )

