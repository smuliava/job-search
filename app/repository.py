from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any, AsyncIterator, Protocol
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from app.domain import CandidateProfile, NormalizedListing, VacancyForEvaluation
from app.models import CollectionCounts, CollectionRunDetail, EvaluatedVacancy, EvaluationStats, JobAnalysis


def normalise_name(value: str) -> str:
    return " ".join(value.casefold().split())


def _json_default(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)  # Decimal and UUID values become plain strings/numbers for the prompt.


SEARCHABLE_SKILL_CATEGORIES = (
    "programming_language", "runtime", "framework", "library", "architecture", "accessibility",
)


class CollectionRepository(Protocol):
    async def load_profile(self, profile_id: UUID) -> CandidateProfile | None: ...
    async def load_skill_terms(self, profile_id: UUID) -> list[str]: ...
    async def load_candidate_dossier(self, profile_id: UUID) -> dict[str, Any] | None: ...
    async def load_vacancies_for_evaluation(self, profile_id: UUID, model: str, source: str | None, vacancy_id: UUID | None, limit: int) -> list[VacancyForEvaluation]: ...
    async def save_evaluation(self, vacancy_id: UUID, profile_id: UUID, model: str, prompt_version: str, analysis: JobAnalysis, duration_ms: int, raw_response: dict[str, Any]) -> UUID: ...
    async def get_evaluation_stats(self, candidate_id: UUID | None) -> EvaluationStats: ...
    async def set_evaluation_reviewed(self, evaluation_id: UUID, reviewed: bool) -> bool: ...
    async def ensure_source(self, name: str, base_url: str, source_type: str = "rss") -> UUID: ...
    async def listing_exists(self, source_id: UUID, external_id: str) -> bool: ...
    async def create_run(self, source_id: UUID, metadata: dict[str, object]) -> UUID: ...
    async def persist_listing(self, source_id: UUID, run_id: UUID, listing: NormalizedListing) -> str: ...
    async def finish_run(self, run_id: UUID, status: str, counts: CollectionCounts, error_message: str | None, metadata: dict[str, object]) -> None: ...
    async def get_run(self, run_id: UUID) -> CollectionRunDetail | None: ...


class PsycopgCollectionRepository:
    def __init__(self, connection: AsyncConnection[dict[str, object]]) -> None:
        self.connection = connection

    async def load_profile(self, profile_id: UUID) -> CandidateProfile | None:
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT id, headline, location, remote_preference, employment_preferences
                FROM public.candidate_profiles
                WHERE id = %s
                """,
                (profile_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        preferences = row["employment_preferences"]
        if isinstance(preferences, str):
            preferences = json.loads(preferences)
        return CandidateProfile(
            id=row["id"], headline=row["headline"], location=row["location"],
            remote_preference=row["remote_preference"], employment_preferences=preferences,
        )

    async def load_skill_terms(self, profile_id: UUID) -> list[str]:
        """Return search terms (skills.normalized_name) for the candidate's skills in searchable categories.

        Only skills flagged ``is_search_anchor`` are used. Categories are combined with OR (``= ANY``). Strongest skills come first so that
        a cap on the number of queries keeps the most relevant ones.
        """
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT s.normalized_name
                FROM public.candidate_skills cs
                JOIN public.skills s ON s.id = cs.skill_id
                WHERE cs.candidate_id = %s
                  AND s.is_search_anchor IS TRUE
                  AND s.category = ANY(%s)
                ORDER BY cs.years_experience DESC NULLS LAST, cs.last_used DESC NULLS LAST, s.normalized_name
                """,
                (profile_id, list(SEARCHABLE_SKILL_CATEGORIES)),
            )
            rows = await cursor.fetchall()
        return [row["normalized_name"] for row in rows]

    async def load_candidate_dossier(self, profile_id: UUID) -> dict[str, Any] | None:
        """Assemble the verified candidate facts (profile, skills, experience, projects...) as JSON-safe data.

        Contact details (name, email, phone, links) are deliberately excluded: the model does not need them.
        """
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT headline, professional_summary, location, remote_preference, employment_preferences,
                       salary_min, salary_max, salary_currency, salary_period
                FROM public.candidate_profiles WHERE id = %s
                """,
                (profile_id,),
            )
            profile = await cursor.fetchone()
            if profile is None:
                return None
            await cursor.execute(
                """
                SELECT s.name, s.category, cs.proficiency, cs.years_experience, cs.last_used
                FROM public.candidate_skills cs JOIN public.skills s ON s.id = cs.skill_id
                WHERE cs.candidate_id = %s
                ORDER BY cs.years_experience DESC NULLS LAST, s.name
                """,
                (profile_id,),
            )
            skills = await cursor.fetchall()
            await cursor.execute(
                """
                SELECT w.id, w.company_name, w.position, w.employment_type, w.start_date, w.end_date,
                       w.is_current, w.description,
                       COALESCE((SELECT array_agg(s.name ORDER BY s.name)
                                 FROM public.experience_skills es JOIN public.skills s ON s.id = es.skill_id
                                 WHERE es.experience_id = w.id), '{}') AS skills
                FROM public.work_experiences w
                WHERE w.candidate_id = %s
                ORDER BY w.start_date DESC, w.sort_order
                """,
                (profile_id,),
            )
            experiences = await cursor.fetchall()
            await cursor.execute(
                """
                SELECT a.experience_id, a.title, a.description, a.measurable_result
                FROM public.achievements a JOIN public.work_experiences w ON w.id = a.experience_id
                WHERE w.candidate_id = %s AND a.is_verified
                """,
                (profile_id,),
            )
            achievements = await cursor.fetchall()
            await cursor.execute(
                """
                SELECT p.name, p.description, p.role,
                       COALESCE((SELECT array_agg(s.name ORDER BY s.name)
                                 FROM public.project_skills ps JOIN public.skills s ON s.id = ps.skill_id
                                 WHERE ps.project_id = p.id), '{}') AS skills
                FROM public.candidate_projects p WHERE p.candidate_id = %s
                """,
                (profile_id,),
            )
            projects = await cursor.fetchall()
            await cursor.execute(
                "SELECT institution, degree, field_of_study, start_date, end_date FROM public.candidate_education WHERE candidate_id = %s",
                (profile_id,),
            )
            education = await cursor.fetchall()
            await cursor.execute(
                "SELECT language, proficiency FROM public.candidate_languages WHERE candidate_id = %s",
                (profile_id,),
            )
            languages = await cursor.fetchall()
        by_experience: dict[UUID, list[dict[str, Any]]] = {}
        for item in achievements:
            by_experience.setdefault(item["experience_id"], []).append(
                {"title": item["title"], "description": item["description"], "measurable_result": item["measurable_result"]}
            )
        experience_rows = [
            {**{key: value for key, value in row.items() if key != "id"}, "achievements": by_experience.get(row["id"], [])}
            for row in experiences
        ]
        dossier = {
            "profile": dict(profile), "skills": skills, "work_experience": experience_rows,
            "projects": projects, "education": education, "languages": languages,
        }
        return json.loads(json.dumps(dossier, default=_json_default))

    async def load_vacancies_for_evaluation(
        self, profile_id: UUID, model: str, source: str | None, vacancy_id: UUID | None, limit: int,
    ) -> list[VacancyForEvaluation]:
        """Newest vacancies with a description; skips ones this candidate already has a completed evaluation
        for with this model (the prompt version is deliberately ignored)."""
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT v.id, v.title, v.description, v.seniority, v.location, v.remote_type, c.name AS company_name,
                       (SELECT l.url FROM public.vacancy_listings l
                        JOIN public.job_sources js ON js.id = l.source_id
                        WHERE l.vacancy_id = v.id AND (%(source)s::text IS NULL OR js.name = %(source)s::text)
                        ORDER BY l.last_seen_at DESC LIMIT 1) AS url
                FROM public.vacancies v
                LEFT JOIN public.companies c ON c.id = v.company_id
                WHERE v.description IS NOT NULL
                  AND (
                    v.id = %(vacancy_id)s::uuid
                    OR (
                      %(vacancy_id)s::uuid IS NULL AND v.status = 'active'
                      AND EXISTS (SELECT 1 FROM public.vacancy_listings l
                                  JOIN public.job_sources js ON js.id = l.source_id
                                  WHERE l.vacancy_id = v.id AND (%(source)s::text IS NULL OR js.name = %(source)s::text))
                      AND NOT EXISTS (SELECT 1 FROM public.vacancy_evaluations e
                                      WHERE e.vacancy_id = v.id AND e.candidate_id = %(candidate)s::uuid
                                        AND e.model_name = %(model)s
                                        AND e.processing_status = 'completed')
                    )
                  )
                ORDER BY v.published_at DESC NULLS LAST, v.first_seen_at DESC
                LIMIT %(limit)s
                """,
                {"source": source, "vacancy_id": vacancy_id, "candidate": profile_id, "model": model,
                 "limit": limit},
            )
            rows = await cursor.fetchall()
        return [
            VacancyForEvaluation(
                id=row["id"], title=row["title"], company_name=row["company_name"], description=row["description"],
                seniority=row["seniority"], location=row["location"], remote_type=row["remote_type"], url=row["url"],
            )
            for row in rows
        ]

    async def save_evaluation(
        self, vacancy_id: UUID, profile_id: UUID, model: str, prompt_version: str,
        analysis: JobAnalysis, duration_ms: int, raw_response: dict[str, Any],
    ) -> UUID:
        async with self.connection.transaction():
            async with self.connection.cursor() as cursor:
                await cursor.execute(
                    """
                    INSERT INTO public.vacancy_evaluations
                        (vacancy_id, candidate_id, model_name, prompt_version, overall_score, technical_score,
                         experience_score, seniority_score, location_score, recommendation, summary,
                         strengths, weaknesses, missing_skills, reasoning, processing_status,
                         processing_time_ms, raw_response)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, 'completed', %s, %s::jsonb)
                    RETURNING id
                    """,
                    (vacancy_id, profile_id, model, prompt_version, analysis.overall_score, analysis.technical_score,
                     analysis.experience_score, analysis.seniority_score, analysis.location_score,
                     analysis.recommendation, analysis.summary, json.dumps(analysis.strengths),
                     json.dumps(analysis.weaknesses),
                     json.dumps([item.model_dump(mode="json") for item in analysis.missing_skills]),
                     json.dumps({"findings_count": len(analysis.findings)}), duration_ms, json.dumps(raw_response)),
                )
                evaluation_id = (await cursor.fetchone())["id"]
                for finding in analysis.findings:
                    await cursor.execute(
                        """
                        INSERT INTO public.evaluation_findings
                            (evaluation_id, finding_type, requirement, candidate_evidence, confidence)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (evaluation_id, finding.finding_type, finding.requirement, finding.candidate_evidence,
                         round(finding.confidence, 3)),
                    )
        # The session connection is not autocommit and earlier reads already opened a transaction, so the block above is
        # only a savepoint. Commit now: each evaluation must be durable before the next (minutes-long) model call starts,
        # and a cancelled/failed run must not roll back evaluations that were already reported as saved.
        await self.connection.commit()
        return evaluation_id

    async def list_evaluated_vacancies(
        self, recommendations: list[str], candidate_id: UUID | None, limit: int, offset: int,
        evaluated_from: datetime | None = None, evaluated_to: datetime | None = None,
        reviewed: bool | None = None,
    ) -> list[EvaluatedVacancy]:
        """Latest completed evaluation per vacancy (and candidate), filtered by recommendation, best score first."""
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT e.id AS evaluation_id, e.vacancy_id, e.created_at AS evaluated_at, e.model_name,
                       e.overall_score, e.technical_score, e.experience_score, e.seniority_score, e.location_score,
                       e.recommendation, e.summary, e.strengths, e.weaknesses, e.missing_skills, e.reviewed,
                       v.title, v.description, v.seniority, v.location, v.remote_type, v.published_at,
                       c.name AS company,
                       (SELECT l.url FROM public.vacancy_listings l
                        WHERE l.vacancy_id = v.id ORDER BY l.last_seen_at DESC LIMIT 1) AS url,
                       (SELECT COALESCE(json_agg(json_build_object(
                                   'requirement', f.requirement, 'finding_type', f.finding_type,
                                   'candidate_evidence', f.candidate_evidence, 'confidence', COALESCE(f.confidence, 0)::float8
                               ) ORDER BY f.created_at), '[]'::json)
                        FROM public.evaluation_findings f WHERE f.evaluation_id = e.id) AS findings
                FROM (
                    SELECT DISTINCT ON (vacancy_id, candidate_id) *
                    FROM public.vacancy_evaluations
                    WHERE processing_status = 'completed'
                      AND (%(candidate)s::uuid IS NULL OR candidate_id = %(candidate)s::uuid)
                    ORDER BY vacancy_id, candidate_id, created_at DESC
                ) e
                JOIN public.vacancies v ON v.id = e.vacancy_id
                LEFT JOIN public.companies c ON c.id = v.company_id
                WHERE e.recommendation = ANY(%(recommendations)s::text[])
                  AND (%(evaluated_from)s::timestamptz IS NULL OR e.created_at >= %(evaluated_from)s::timestamptz)
                  AND (%(evaluated_to)s::timestamptz IS NULL OR e.created_at < %(evaluated_to)s::timestamptz)
                  AND (%(reviewed)s::boolean IS NULL OR e.reviewed = %(reviewed)s::boolean)
                ORDER BY e.overall_score DESC, e.created_at DESC
                LIMIT %(limit)s OFFSET %(offset)s
                """,
                {"recommendations": recommendations, "candidate": candidate_id, "limit": limit, "offset": offset,
                 "evaluated_from": evaluated_from, "evaluated_to": evaluated_to, "reviewed": reviewed},
            )
            rows = await cursor.fetchall()
        return [
            EvaluatedVacancy(
                **{key: value for key, value in row.items() if key not in {"strengths", "weaknesses", "missing_skills", "findings"}},
                strengths=row["strengths"] or [], weaknesses=row["weaknesses"] or [],
                missing_skills=row["missing_skills"] or [], findings=row["findings"] or [],
            )
            for row in rows
        ]

    async def get_evaluation_stats(self, candidate_id: UUID | None) -> EvaluationStats:
        """Vacancy / AI processing counters and speed metrics (a vacancy counts as evaluated once it has a
        completed evaluation for the candidate)."""
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                WITH ev AS (
                    SELECT vacancy_id, created_at, processing_time_ms FROM public.vacancy_evaluations
                    WHERE processing_status = 'completed'
                      AND (%(candidate)s::uuid IS NULL OR candidate_id = %(candidate)s::uuid)
                )
                SELECT
                  (SELECT COUNT(*) FROM public.vacancies) AS vacancies_total,
                  (SELECT COUNT(*) FROM public.vacancies WHERE description IS NOT NULL) AS vacancies_with_description,
                  (SELECT COUNT(DISTINCT vacancy_id) FROM ev) AS vacancies_evaluated,
                  (SELECT COUNT(*) FROM public.vacancies v WHERE v.description IS NOT NULL AND v.status = 'active'
                     AND NOT EXISTS (SELECT 1 FROM ev WHERE ev.vacancy_id = v.id)) AS vacancies_pending,
                  (SELECT COUNT(*) FROM public.vacancies WHERE first_seen_at >= NOW() - INTERVAL '1 hour') AS found_last_hour,
                  (SELECT COUNT(*) FROM public.vacancies WHERE first_seen_at >= NOW() - INTERVAL '24 hours') AS found_last_24h,
                  (SELECT COUNT(*) FROM ev WHERE created_at >= NOW() - INTERVAL '1 hour') AS evaluations_last_hour,
                  (SELECT COUNT(*) FROM ev WHERE created_at >= NOW() - INTERVAL '24 hours') AS evaluations_last_24h,
                  (SELECT AVG(processing_time_ms)::float8 FROM ev WHERE processing_time_ms IS NOT NULL) AS avg_processing_ms,
                  (SELECT AVG(processing_time_ms)::float8 FROM ev
                     WHERE processing_time_ms IS NOT NULL AND created_at >= NOW() - INTERVAL '1 hour') AS avg_processing_ms_last_hour,
                  (SELECT MAX(created_at) FROM ev) AS last_evaluated_at
                """,
                {"candidate": candidate_id},
            )
            row = await cursor.fetchone()
        return EvaluationStats(**row)

    async def set_evaluation_reviewed(self, evaluation_id: UUID, reviewed: bool) -> bool:
        """Mark an evaluation as reviewed/not reviewed. Returns False when the evaluation does not exist."""
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE public.vacancy_evaluations SET reviewed = %s WHERE id = %s RETURNING id",
                (reviewed, evaluation_id),
            )
            updated = await cursor.fetchone() is not None
        await self.connection.commit()
        return updated

    async def listing_exists(self, source_id: UUID, external_id: str) -> bool:
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                "SELECT 1 FROM public.vacancy_listings WHERE source_id = %s AND external_id = %s",
                (source_id, external_id),
            )
            return await cursor.fetchone() is not None

    async def ensure_source(self, name: str, base_url: str, source_type: str = "rss") -> UUID:
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO public.job_sources (name, source_type, base_url, configuration)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (name) DO UPDATE SET
                    base_url = EXCLUDED.base_url,
                    source_type = EXCLUDED.source_type,
                    is_active = TRUE
                RETURNING id
                """,
                (name, source_type, base_url, json.dumps({"collector": source_type})),
            )
            row = await cursor.fetchone()
        return row["id"]

    async def create_run(self, source_id: UUID, metadata: dict[str, object]) -> UUID:
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO public.collection_runs (source_id, metadata)
                VALUES (%s, %s::jsonb)
                RETURNING id
                """,
                (source_id, json.dumps(metadata)),
            )
            row = await cursor.fetchone()
        return row["id"]

    async def persist_listing(self, source_id: UUID, run_id: UUID, listing: NormalizedListing) -> str:
        async with self.connection.transaction():
            async with self.connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT vacancy_id FROM public.vacancy_listings WHERE source_id = %s AND external_id = %s",
                    (source_id, listing.external_id),
                )
                existing = await cursor.fetchone()
                company_id: UUID | None = None
                if listing.company_name:
                    await cursor.execute(
                        """
                        INSERT INTO public.companies (name, normalized_name)
                        VALUES (%s, %s)
                        ON CONFLICT (normalized_name) DO UPDATE SET name = EXCLUDED.name
                        RETURNING id
                        """,
                        (listing.company_name, normalise_name(listing.company_name)),
                    )
                    company_id = (await cursor.fetchone())["id"]
                if existing:
                    vacancy_id = existing["vacancy_id"]
                    await cursor.execute(
                        """
                        UPDATE public.vacancies
                        SET company_id = COALESCE(%s, company_id), title = %s, description = %s,
                            seniority = %s, location = %s, remote_type = %s,
                            published_at = COALESCE(%s, published_at), last_seen_at = NOW(), status = 'active'
                        WHERE id = %s
                        """,
                        (company_id, listing.title, listing.description, listing.seniority, listing.location,
                         listing.remote_type, listing.published_at, vacancy_id),
                    )
                    await cursor.execute(
                        """
                        UPDATE public.vacancy_listings
                        SET collection_run_id = %s, url = %s, canonical_url = %s,
                            published_at = COALESCE(%s, published_at), last_seen_at = NOW(), is_active = TRUE,
                            raw_payload = %s::jsonb
                        WHERE source_id = %s AND external_id = %s
                        """,
                        (run_id, listing.url, listing.canonical_url, listing.published_at,
                         json.dumps(listing.raw_payload), source_id, listing.external_id),
                    )
                    return "updated"
                await cursor.execute(
                    """
                    INSERT INTO public.vacancies
                        (company_id, title, description, seniority, location, remote_type, published_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (company_id, listing.title, listing.description, listing.seniority, listing.location,
                     listing.remote_type, listing.published_at),
                )
                vacancy_id = (await cursor.fetchone())["id"]
                await cursor.execute(
                    """
                    INSERT INTO public.vacancy_listings
                        (vacancy_id, source_id, collection_run_id, external_id, url, canonical_url, published_at, raw_payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (vacancy_id, source_id, run_id, listing.external_id, listing.url, listing.canonical_url,
                     listing.published_at, json.dumps(listing.raw_payload)),
                )
        return "created"

    async def finish_run(self, run_id: UUID, status: str, counts: CollectionCounts, error_message: str | None, metadata: dict[str, object]) -> None:
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE public.collection_runs
                SET completed_at = NOW(), status = %s, items_found = %s, items_created = %s,
                    items_updated = %s, items_failed = %s, error_message = %s, metadata = %s::jsonb
                WHERE id = %s
                """,
                (status, counts.found, counts.created, counts.updated, counts.failed,
                 error_message, json.dumps(metadata), run_id),
            )

    async def get_run(self, run_id: UUID) -> CollectionRunDetail | None:
        async with self.connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT r.id, s.name AS source, r.status, r.started_at, r.completed_at,
                       r.items_found, r.items_created, r.items_updated, r.items_failed,
                       r.error_message, r.metadata
                FROM public.collection_runs r
                JOIN public.job_sources s ON s.id = r.source_id
                WHERE r.id = %s
                """,
                (run_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        metadata = row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        return CollectionRunDetail(
            id=row["id"], source=row["source"], status=row["status"], started_at=row["started_at"],
            completed_at=row["completed_at"], counts=CollectionCounts(
                found=row["items_found"], created=row["items_created"], updated=row["items_updated"],
                failed=row["items_failed"], duplicates=metadata.get("duplicates", 0), too_old=metadata.get("too_old", 0),
            ), error_message=row["error_message"], metadata=metadata,
        )


class Database:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    @asynccontextmanager
    async def session(self) -> AsyncIterator[PsycopgCollectionRepository]:
        async with await AsyncConnection.connect(self.database_url, row_factory=dict_row) as connection:
            yield PsycopgCollectionRepository(connection)

