# Evaluated vacancies UI

Minimal React (Vite) page over `GET /api/v1/evaluated-vacancies`.

```
# terminal 1 (repo root): API on :8000
uvicorn app.main:app

# terminal 2
cd frontend
npm install
npm run dev      # http://localhost:5173 (proxies /api to :8000; override with API_URL)
```

The recommendation filter defaults to `match` + `possible_match`. API query params:
`recommendation` (repeatable), `evaluated_from` / `evaluated_to` (ISO datetimes, `to` exclusive; the UI
sends them for its date filter: today, yesterday, 1h/2h/4h/8h ago, default 4h), `candidate_profile_id`, `limit` (1-200, default 50), `offset`.
