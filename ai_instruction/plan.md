# Job-Collection Implementation Plan

## Summary

The specifications establish PostgreSQL as the authoritative, auditable store: raw listings are preserved, canonical vacancies are deduplicated, and later AI/Telegram work must use historical evaluations and an outbox. The current repository is only a FastAPI starter; its reachable PostgreSQL instance has no application integration yet.

The first implemented slice will be collection only: manually run DOU, then Djinni, using an explicit candidate profile ID to derive role, location, and work-mode filters. AI scoring, CV generation, Telegram delivery, LinkedIn, and scheduling are deferred.

On execution, create this plan as `ai_instruction/job_collection_implementation_plan.md`.

## Phase 0 — Foundation and schema audit

- Add Python project metadata, runtime settings, dependency lock strategy, `.env.example`, and a `.gitignore` that excludes secrets, local logs, generated artifacts, and IDE data.
- Use FastAPI, async HTTP fetching, Pydantic request/response models, parameterized PostgreSQL access, and structured JSON logging.
- Inspect the live `public` schema and populated candidate data read-only before writing repositories. Bind queries only to verified tables, columns, constraints, statuses, and profile-preference fields; do not infer them from the conceptual document.
- If required collection tables or fields are absent, stop before write-path implementation and add a separately reviewed migration.

## Phase 1 — Manual DOU collection endpoint

- Implement `POST /api/v1/collections/dou` with:
  - Request: `candidate_profile_id` (UUID, required) and `dry_run` (boolean, default `false`).
  - Candidate profile selection is always explicit; never silently select an “active” profile.
  - Response: correlation ID, persisted collection-run ID when applicable, derived query plan, per-query status/errors, fetched/parsed/created/updated/duplicate counts, and final `succeeded`, `partial`, or `failed` status.
- Load desired positions plus location and remote/work-format preferences from the verified profile schema. Normalize and deduplicate preferences; reject requests with no usable desired position.
- Convert those preferences to DOU-supported feed parameters. Where a preference has no DOU RSS equivalent, fetch the broader feed, report the unsupported filter in the response/logs, and retain returned listings rather than silently excluding them. Validate against DOU’s published vacancies RSS feed during implementation. [DOU vacancies](https://jobs.dou.ua/)
- Parse each feed item into normalized vacancy fields and preserve the unmodified item in `vacancy_listings.raw_payload`.
- For non-dry runs, create/update the source record, collection run, company, canonical vacancy, and listing through transactions. Deduplicate source listings by the actual unique source/external-ID constraint; never merge canonical vacancies merely by title.
- A dry run performs profile loading, request construction, fetching, and parsing, but writes nothing to PostgreSQL.

## Phase 2 — Manual Djinni collection endpoint

- Implement `POST /api/v1/collections/djinni` with the identical request and response contract.
- Keep source-specific URL construction and RSS parsing isolated in a Djinni adapter; reuse the profile-query planner, normalized listing contract, persistence service, run accounting, and log format from DOU.
- Execute DOU and Djinni independently so either can be called and debugged from Postman without invoking the other source.

## Reliability, observability, and API behavior

- Run collection synchronously for this first slice; protect the same source/profile from concurrent runs and return a clear conflict response if already running.
- Treat query-level fetch/parse failures as partial success: persist successful results, record errors and counts on the collection run, and return complete per-query diagnostics. If all queries fail, persist a failed run and return an upstream-source error.
- Emit JSON logs to console and a rotating local JSONL file. Every event includes timestamp, level, correlation ID, source, candidate profile ID, run ID when persisted, query index, duration, counts, outcome, and safe error class. Never log credentials, raw feed bodies, or candidate contact details.
- Add `GET /api/v1/collection-runs/{run_id}` after the live schema audit, returning only verified run metadata, statistics, and errors needed for log analysis.

## Verification and staged rollout

- Unit-test profile preference normalization, source query mapping, RSS parsing, HTML cleanup, and stable external-ID extraction using saved DOU/Djinni fixtures.
- Integration-test dry runs, successful persistence, repeat-run idempotency, cross-query duplicates, missing/unknown profile IDs, invalid profiles, partial source failure, total source failure, and transaction rollback.
- Manually validate each endpoint in Postman: start with `dry_run: true`, inspect the returned query plan and correlation ID, then run with persistence and inspect the associated collection-run and vacancy/listing records.
- Analyze logs after each source is enabled; fix parser/mapping issues before enabling the next source or any scheduler.

## Subsequent milestones

1. Add a scheduled runner only after both manual collection endpoints are stable.
2. Add deterministic matching plus Ollama evaluation, saving immutable `vacancy_evaluations` and evidence-backed findings.
3. Create `notification_events` for eligible evaluations and implement a retrying Telegram outbox dispatcher.
4. Add grounded tailored-CV JSON generation, claim validation against candidate records, deterministic PDF rendering, and document metadata persistence.
5. Add LinkedIn email ingestion and full-description enrichment as a separate authenticated source integration.

## Defaults and boundaries

- The initial collection scope uses roles, location, and work mode only; it does not generate skill-keyword searches or use an LLM.
- The database remains the source of truth; candidate data is read but never altered by collection.
- No Telegram messages are sent in Phases 0–2, despite the overall project goal.
