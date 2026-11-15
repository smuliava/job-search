from __future__ import annotations

import asyncio
import json
import logging
from uuid import UUID, uuid4

import httpx
import pytest

from app.analyzer import JobAnalyzer, PROMPT_VERSION
from app.domain import VacancyForEvaluation
from app.evaluation_service import EvaluationService
from app.ollama import OllamaClient, OllamaError
from app.service import ProfileNotFoundError

ANALYSIS = {
    "overall_score": 72, "technical_score": 80, "experience_score": 70, "seniority_score": 75, "location_score": 90,
    "recommendation": "match", "summary": "Good fit.", "strengths": ["Angular"], "weaknesses": ["No Go"],
    "missing_skills": [{"skill": "Go", "requirement_type": "preferred", "comment": None}],
    "findings": [{"requirement": "Angular", "finding_type": "matched", "candidate_evidence": "5y at X", "confidence": 0.9}],
}
VACANCY = VacancyForEvaluation(uuid4(), "Angular Developer", "Acme", "Angular, Go", "senior", None, "remote", "https://x/1")


def ollama_client(handler) -> OllamaClient:
    def routed(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:27b", "size_vram": 14 * 1024**3, "expires_at": "x"}]})
        return handler(request)

    return OllamaClient(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(routed)),
        base_url="http://ollama.test", model="qwen3.6:27b",
    )


def ok(content: object) -> httpx.Response:
    """A streamed Ollama reply: the answer split into pieces, then a final chunk with Ollama's counters."""
    text = json.dumps(content)
    middle = len(text) // 2
    lines = [
        {"message": {"content": text[:middle]}, "done": False},
        {"message": {"content": text[middle:]}, "done": False},
        {"message": {"content": ""}, "done": True, "done_reason": "stop", "total_duration": 5_000_000_000,
         "load_duration": 1_000_000_000, "prompt_eval_count": 4000, "prompt_eval_duration": 2_000_000_000,
         "eval_count": 300, "eval_duration": 3_000_000_000},
    ]
    return httpx.Response(200, content="\n".join(json.dumps(line) for line in lines).encode())


@pytest.mark.asyncio
async def test_analyzer_sends_profile_vacancy_and_schema_and_parses_answer() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return ok(ANALYSIS)

    result = await JobAnalyzer(ollama_client(handler)).analyze({"skills": [{"name": "Angular"}]}, VACANCY)

    assert result.analysis.recommendation == "match"
    assert result.analysis.missing_skills[0].skill == "Go"
    assert seen["model"] == "qwen3.6:27b" and seen["stream"] is True
    assert "properties" in seen["format"]
    assert '"Angular"' in seen["messages"][0]["content"]
    assert "Angular, Go" in seen["messages"][1]["content"]


@pytest.mark.asyncio
async def test_progress_events_report_model_state_and_ollama_metrics() -> None:
    events: list[tuple[str, dict]] = []

    await JobAnalyzer(ollama_client(lambda request: ok(ANALYSIS))).analyze(
        {}, VACANCY, on_event=lambda event, data: events.append((event, data)),
    )

    names = [name for name, _ in events]
    assert names == ["model_status", "request_sent", "response_started", "first_token", "completed"]
    data = dict(events)
    assert data["model_status"]["model_loaded"] is True and data["model_status"]["size_vram_gb"] == 14.0
    assert data["request_sent"]["num_ctx"] == 16384
    assert data["completed"]["completion_tokens"] == 300
    assert data["completed"]["tokens_per_s"] == 100.0
    assert data["completed"]["prompt_tokens"] == 4000 and data["completed"]["model_load_s"] == 1.0
    assert all(payload["attempt"] == 1 for _, payload in events)


@pytest.mark.asyncio
async def test_heartbeat_reports_waiting_and_current_field_while_streaming() -> None:
    from app.ollama import _StreamState, _heartbeat

    state = _StreamState()
    events: list[tuple[str, dict]] = []
    task = asyncio.create_task(_heartbeat(state, lambda event, data: events.append((event, data)), 0.01))
    await asyncio.sleep(0.03)
    state.first_token_at = state.started
    state.chunks, state.text = 7, '{"overall_score": 40, "missing_skills": [{"skill": "Go"}], "findings": [{"requirement": "x", "finding_type": "mis'
    await asyncio.sleep(0.03)
    task.cancel()

    assert events[0][0] == "waiting"
    generating = next(data for event, data in events if event == "generating")
    assert generating["current_field"] == "finding_type" and generating["findings_so_far"] == 1


@pytest.mark.asyncio
async def test_analyzer_retries_once_on_schema_violation() -> None:
    answers = [{"overall_score": 500}, ANALYSIS]

    result = await JobAnalyzer(ollama_client(lambda request: ok(answers.pop(0)))).analyze({}, VACANCY)

    assert result.analysis.overall_score == 72
    assert answers == []


@pytest.mark.asyncio
async def test_analyzer_raises_after_repeated_invalid_answers() -> None:
    with pytest.raises(OllamaError, match="schema"):
        await JobAnalyzer(ollama_client(lambda request: ok({"overall_score": 500}))).analyze({}, VACANCY)


@pytest.mark.asyncio
async def test_unreachable_ollama_raises_safe_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(OllamaError, match="ConnectError"):
        await JobAnalyzer(ollama_client(handler)).analyze({}, VACANCY)


class FakeRepository:
    def __init__(self, dossier: dict | None, vacancies: list[VacancyForEvaluation]) -> None:
        self.dossier, self.vacancies, self.saved = dossier, vacancies, []

    async def load_candidate_dossier(self, profile_id: UUID):
        return self.dossier

    async def load_vacancies_for_evaluation(self, *args):
        return self.vacancies

    async def save_evaluation(self, vacancy_id, profile_id, model, prompt_version, analysis, duration_ms, raw_response) -> UUID:
        self.saved.append((vacancy_id, prompt_version))
        return uuid4()


class FakeSession:
    def __init__(self, repository: FakeRepository) -> None:
        self.repository = repository

    async def __aenter__(self) -> FakeRepository:
        return self.repository

    async def __aexit__(self, *args: object) -> None:
        return None


def make_service(repository: FakeRepository, handler) -> EvaluationService:
    return EvaluationService(
        lambda: FakeSession(repository), JobAnalyzer(ollama_client(handler)), logging.getLogger("test.eval"), asyncio.Lock(),
    )


@pytest.mark.asyncio
async def test_dry_run_analyses_without_saving() -> None:
    repository = FakeRepository({"skills": []}, [VACANCY])

    result = await make_service(repository, lambda request: ok(ANALYSIS)).evaluate(uuid4(), "dou", None, 1, dry_run=True)

    assert result.items[0].status == "completed" and result.items[0].evaluation_id is None
    assert repository.saved == []


@pytest.mark.asyncio
async def test_run_logs_each_stage_with_vacancy_context(caplog) -> None:
    repository = FakeRepository({"skills": [{"name": "Angular"}]}, [VACANCY])

    with caplog.at_level(logging.INFO, logger="test.eval"):
        await make_service(repository, lambda request: ok(ANALYSIS)).evaluate(uuid4(), "dou", None, 1, dry_run=True)

    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "evaluation_run_started", "candidate_dossier_loaded", "vacancies_selected", "vacancy_analysis_started",
        "model_model_status", "model_request_sent", "model_response_started", "model_first_token", "model_completed", "analysis_result",
        "vacancy_analysis_finished", "evaluation_run_finished",
    ]
    result = next(r for r in caplog.records if r.getMessage() == "analysis_result")
    assert result.vacancy_title == "Angular Developer" and result.position == "1/1"
    assert result.missing_skills == ["Go"] and result.overall_score == 72


@pytest.mark.asyncio
async def test_persisted_run_saves_evaluation() -> None:
    repository = FakeRepository({"skills": []}, [VACANCY])

    result = await make_service(repository, lambda request: ok(ANALYSIS)).evaluate(uuid4(), "dou", None, 1, dry_run=False)

    assert result.items[0].evaluation_id is not None
    assert repository.saved == [(VACANCY.id, PROMPT_VERSION)]


@pytest.mark.asyncio
async def test_model_failure_is_reported_per_vacancy_and_not_saved() -> None:
    repository = FakeRepository({"skills": []}, [VACANCY])

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    result = await make_service(repository, handler).evaluate(uuid4(), "dou", None, 1, dry_run=False)

    assert result.items[0].status == "failed" and "ConnectError" in (result.items[0].error or "")
    assert repository.saved == []


@pytest.mark.asyncio
async def test_unknown_profile_raises_not_found() -> None:
    with pytest.raises(ProfileNotFoundError):
        await make_service(FakeRepository(None, []), lambda request: ok(ANALYSIS)).evaluate(uuid4(), "dou", None, 1, True)
