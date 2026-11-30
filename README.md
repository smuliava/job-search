# Job Search Collector

The first delivery collects role-relevant vacancies from DOU and Djinni into the
existing PostgreSQL `job_search` schema. It does not score jobs, generate CVs,
send Telegram messages, or schedule background work yet.

## Configure and run

1. Create a local `.env` from `.env.example` and set `DATABASE_URL` to the
   existing `job_search` PostgreSQL database. Keep the file private.
2. Install dependencies with `python -m pip install -r requirements.txt`.
3. Start the API with `./.venv/Scripts/python.exe -m uvicorn main:app --reload`.
4. Set `@candidate_profile_id` in `test_main.http` to an existing
   `candidate_profiles.id`, then issue the dry-run requests before a persisted
   collection.

The endpoints are:

- `POST /api/v1/collections/dou`
- `POST /api/v1/collections/djinni`
- `GET /api/v1/collection-runs/{run_id}`

Each collection request is:

```json
{
  "candidate_profile_id": "candidate UUID",
  "dry_run": true
}
```

`dry_run: true` loads the candidate, derives the source requests, fetches and
parses RSS, and returns counts without writing to PostgreSQL. Set it to `false`
only after checking the returned query plan.

## Candidate search preferences

The collector reads `candidate_profiles.employment_preferences`. Use one of
these role arrays, in precedence order: `target_roles`, `desired_positions`,
`roles`, or `positions`. `target_roles` is the recommended key. It optionally
uses `preferred_locations`, `locations`, or `location_preferences`; otherwise
it falls back to `candidate_profiles.location`.

Example:

```json
{
  "target_roles": ["Python Backend Engineer", "Platform Engineer"],
  "preferred_locations": ["Kyiv", "Lviv"]
}
```

If the JSON object has no role array, the candidate's existing `headline` is
used. If neither is set, the endpoint returns HTTP 422 and writes nothing.

Current RSS endpoints accept the role query. Location and remote preferences
are returned as `unsupported_preferences` rather than silently filtering jobs
away; they will be used by a later source-specific enhancement.

## Local LLM fit analysis (Ollama)

`POST /api/v1/evaluations` feeds the candidate's master profile (skills, work
experience, verified achievements, projects, education, languages; no contact
details) and then each collected vacancy to a local Ollama model, and returns
scores, strengths, weaknesses, **missing skills** and per-requirement findings.

```json
{ "candidate_profile_id": "candidate UUID", "source": "dou", "limit": 3, "dry_run": true }
```

- `dry_run: true` (default) analyses and returns the result without saving.
  `dry_run: false` saves to `vacancy_evaluations` and `evaluation_findings`.
- Vacancies come from the database (run a persisted collection first). Newest
  first; vacancies already evaluated for this candidate with the same model and
  prompt version are skipped. Pass `vacancy_id` to analyse one specific vacancy.
- Runs are sequential (one at a time). A 27B model takes roughly 4 minutes per
  vacancy on this machine, so start with `limit: 1`.

Optional `.env` settings: `OLLAMA_BASE_URL` (default `http://localhost:11434`),
`OLLAMA_MODEL` (default `qwen3.6:27b`; `qwen3.6:35b` is also installed),
`OLLAMA_TIMEOUT_SECONDS` (900), `OLLAMA_NUM_CTX` (16384).

## Logs and outcome analysis

JSON logs go to the console and `logs/collection.jsonl`. A request response
contains its `correlation_id` and, for non-dry runs, `collection_run_id`.
Filter the log file by either value, then inspect the saved run using the GET
endpoint. Logs store identifiers, counts, timings, query state, and safe error
classes—not raw feed payloads or candidate contact details.

## Validation

Run the test suite with:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

## Background workers

Workers start with the API and are all **off by default**. Enable them in `.env`:

| Flag | Worker |
| --- | --- |
| `ENABLE_DOU_SEARCH=true` | DOU collection, persisted, every 10-15 min (random) |
| `ENABLE_DJINNI_SEARCH=true` | Djinni collection, persisted, every 10-15 min (random) |
| `ENABLE_REMOTEOK_SEARCH=true` | Remote OK JSON feed (`app/json_sources.py`), one request per cycle filtered locally by search anchors, every 15-30 min |
| `ENABLE_JOBICY_SEARCH=true` | Jobicy JSON API, one request per search anchor (`tag`), every 15-30 min |
| `ENABLE_LINKEDIN_SEARCH=true` | LinkedIn alert-email worker (needs `IMAP_USER` / `IMAP_PASSWORD`) |
| `ENABLE_OLLAMA_PROCESSING=true` | Ollama evaluation of unprocessed vacancies, one by one |

DOU, Djinni and Ollama workers use `COLLECTION_CANDIDATE_PROFILE_ID`; without it they stay off.

The Ollama worker evaluates all unprocessed vacancies (same selection as `POST /api/v1/evaluations`, all sources),
and once none are left it checks again after 5 minutes. The next check only starts after the current processing
finishes, and it is skipped while an API-triggered evaluation holds the shared lock.
New LinkedIn vacancies are no longer scored inline; the Ollama worker picks them up.
