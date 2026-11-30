from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.domain import VacancyForEvaluation
from app.models import JobAnalysis
from app.ollama import OllamaClient, OllamaError, ProgressCallback

PROMPT_VERSION = "fit-v1.01"
MAX_DESCRIPTION_CHARS = 12000

SYSTEM_PROMPT = """You are an expert technical recruiter assessing how well ONE candidate fits ONE job vacancy.

The candidate's verified master profile is given below as JSON. It is the ONLY source of truth about the candidate.

Rules:
- Use ONLY facts present in the master profile. Never invent experience, skills, employers, years or achievements.
- A skill counts as present only if it appears in the profile's skills, work experience, achievements or projects.
  If the evidence is indirect (a related technology), use finding_type "partially_matched" and explain it.
- If the vacancy requirement cannot be verified from the profile, use "uncertain", not "matched".
- "missing_skills" lists vacancy requirements the candidate does NOT demonstrably have. Use short canonical
  technology names (for example "Kubernetes", "GraphQL"), not sentences. Mark each as required, preferred or nice_to_have.
- Anything optional in the vacancy ("will be a plus", "nice to have") is nice_to_have, not required.
- Technologies the candidate has that are valuable for the role but not requested are "additional_strength".
- Scores are integers 0-100. overall_score must be consistent with the findings and the recommendation:
  strong_match >= 80, match 65-79, possible_match 50-64, weak_match 30-49, reject < 30.
- seniority_score compares the candidate's real experience level with the level the vacancy asks for.
- location_score compares the candidate's location and remote preference with the vacancy's work format and location.
- confidence (0.0-1.0) is how sure you are about each finding; vary it, do not repeat one value.
- comment briefly says why a skill matters for this vacancy.
- candidate_evidence must quote or paraphrase a concrete profile fact (company, role, skill, years), or be null.
- Write summary, strengths, weaknesses and comments in English, even if the vacancy is in Ukrainian.
- Answer with a single JSON object matching the provided schema and nothing else.
- If location is not specified, assume it is remote.
- If location is specified and it is not remote (hybrid, on-site), mark it as reject_by_location if outside of Ukraine.

MASTER PROFILE (JSON):
"""


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    analysis: JobAnalysis
    raw_response: dict[str, Any]


def build_vacancy_message(vacancy: VacancyForEvaluation) -> str:
    description = (vacancy.description or "")[:MAX_DESCRIPTION_CHARS]
    facts = [
        f"Title: {vacancy.title}",
        f"Company: {vacancy.company_name or 'unknown'}",
        f"Seniority (detected): {vacancy.seniority or 'unknown'}",
        f"Work format (detected): {vacancy.remote_type or 'unknown'}",
        f"Location: {vacancy.location or 'not stated'}",
    ]
    return "Assess the candidate against this vacancy.\n\n" + "\n".join(facts) + f"\n\nVACANCY DESCRIPTION:\n{description}"


class JobAnalyzer:
    def __init__(self, ollama: OllamaClient) -> None:
        self.ollama = ollama
        self.schema = JobAnalysis.model_json_schema()

    @property
    def model(self) -> str:
        return self.ollama.model

    async def analyze(
        self, dossier: dict[str, Any], vacancy: VacancyForEvaluation, on_event: ProgressCallback | None = None,
    ) -> AnalysisResult:
        # Profile goes first (system message) so Ollama can reuse the cached prompt prefix between vacancies.
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT + json.dumps(dossier, ensure_ascii=False)},
            {"role": "user", "content": build_vacancy_message(vacancy)},
        ]
        last_error: Exception | None = None
        for attempt in (1, 2):  # One retry: local models occasionally break the schema.
            def tagged(event: str, data: dict[str, Any], attempt: int = attempt) -> None:
                if on_event:
                    on_event(event, {**data, "attempt": attempt})

            raw = await self.ollama.chat_json(messages, self.schema, on_event=tagged if on_event else None)
            try:
                return AnalysisResult(JobAnalysis.model_validate(raw), raw)
            except ValidationError as exc:
                last_error = exc
                tagged("invalid_answer", {"validation_errors": exc.error_count()})
        raise OllamaError("Model answer did not match the analysis schema") from last_error
