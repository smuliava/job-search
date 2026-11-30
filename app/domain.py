from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class CandidateProfile:
    id: UUID
    headline: str | None
    location: str | None
    remote_preference: str
    employment_preferences: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SearchQuery:
    role: str
    location: str | None
    remote_preference: str
    url: str
    unsupported_preferences: tuple[str, ...]
    terms: tuple[str, ...] = ()  # Search anchors the query covers (used by local filtering in JSON sources).


@dataclass(frozen=True, slots=True)
class NormalizedListing:
    external_id: str
    title: str
    company_name: str | None
    description: str | None
    url: str
    canonical_url: str
    published_at: datetime | None
    location: str | None
    remote_type: str
    seniority: str | None
    raw_payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class VacancyForEvaluation:
    id: UUID
    title: str
    company_name: str | None
    description: str | None
    seniority: str | None
    location: str | None
    remote_type: str | None
    url: str | None


