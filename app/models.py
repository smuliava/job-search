from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl


SourceName = Literal["dou", "djinni", "remoteok", "jobicy"]
RunStatus = Literal["succeeded", "partial", "failed"]


class CollectionRequest(BaseModel):
    candidate_profile_id: UUID
    dry_run: bool = False


class SourceQueryResult(BaseModel):
    role: str
    url: HttpUrl
    unsupported_preferences: list[str] = Field(default_factory=list)
    status: Literal["succeeded", "failed"]
    items_found: int = 0
    error: str | None = None


class CollectionCounts(BaseModel):
    found: int = 0
    created: int = 0
    updated: int = 0
    failed: int = 0
    duplicates: int = 0
    too_old: int = 0


class CollectionRunResponse(BaseModel):
    correlation_id: UUID
    source: SourceName
    candidate_profile_id: UUID
    dry_run: bool
    collection_run_id: UUID | None = None
    status: RunStatus
    queries: list[SourceQueryResult]
    counts: CollectionCounts


Score = Annotated[int, Field(ge=0, le=100)]
Recommendation = Literal["strong_match", "match", "possible_match", "weak_match", "reject", "reject_by_location"]
FindingType = Literal["matched", "partially_matched", "missing", "uncertain", "additional_strength"]
RequirementType = Literal["required", "preferred", "nice_to_have"]


class Finding(BaseModel):
    requirement: str
    finding_type: FindingType
    candidate_evidence: str | None
    confidence: Annotated[float, Field(ge=0, le=1)]


class MissingSkill(BaseModel):
    skill: str
    requirement_type: RequirementType
    comment: str | None


class JobAnalysis(BaseModel):
    """Structured LLM verdict on how well the candidate fits a vacancy."""

    overall_score: Score
    technical_score: Score
    experience_score: Score
    seniority_score: Score
    location_score: Score
    recommendation: Recommendation
    summary: str
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    missing_skills: list[MissingSkill] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)


class EvaluationRequest(BaseModel):
    candidate_profile_id: UUID
    vacancy_id: UUID | None = None
    source: SourceName | None = "dou"
    limit: int = Field(default=3, ge=1, le=50)
    dry_run: bool = False


class EvaluationItem(BaseModel):
    vacancy_id: UUID
    title: str
    company: str | None = None
    url: str | None = None
    status: Literal["completed", "failed"]
    evaluation_id: UUID | None = None
    duration_ms: int
    analysis: JobAnalysis | None = None
    error: str | None = None


class EvaluationRunResponse(BaseModel):
    correlation_id: UUID
    candidate_profile_id: UUID
    model: str
    dry_run: bool
    items: list[EvaluationItem]


class EvaluatedVacancy(BaseModel):
    """A vacancy together with its latest completed AI evaluation, for the UI."""

    evaluation_id: UUID
    vacancy_id: UUID
    title: str
    company: str | None = None
    url: str | None = None
    description: str | None = None
    seniority: str | None = None
    location: str | None = None
    remote_type: str | None = None
    published_at: datetime | None = None
    evaluated_at: datetime
    model_name: str
    overall_score: float
    technical_score: float
    experience_score: float
    seniority_score: float
    location_score: float
    recommendation: Recommendation
    summary: str | None = None
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    missing_skills: list[MissingSkill] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    reviewed: bool = False


class EvaluationStats(BaseModel):
    """Collection / AI processing metrics for the UI header."""

    vacancies_total: int
    vacancies_with_description: int
    vacancies_evaluated: int
    vacancies_pending: int
    found_last_hour: int
    found_last_24h: int
    evaluations_last_hour: int
    evaluations_last_24h: int
    avg_processing_ms: float | None = None
    avg_processing_ms_last_hour: float | None = None
    last_evaluated_at: datetime | None = None

class ReviewedUpdate(BaseModel):
    reviewed: bool


class CollectionRunDetail(BaseModel):
    id: UUID
    source: SourceName
    status: Literal["running", "completed", "failed", "partial"]
    started_at: datetime
    completed_at: datetime | None
    counts: CollectionCounts
    error_message: str | None
    metadata: dict[str, object]

