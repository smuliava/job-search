# Implementation Plan: Remote OK & Jobicy JSON API Ingestion Connectors

## 1. Architectural Integration Overview

Both **Remote OK** and **Jobicy** provide public, unauthenticated JSON REST endpoints that deliver full HTML job descriptions in a single HTTP request. Unlike LinkedIn, neither requires a secondary detail-fetching step before entering your existing Ollama pipeline.

### Pipeline Flow
1. **Anchor Extraction:** Query `candidate_skills` where `is_search_anchor = TRUE` (e.g., `["angular", "react", "nodejs"]`).
2. **Source Ingestion:**
   * **Remote OK:** Fetch the single master JSON feed once per cycle (`GET https://remoteok.com/api`) and filter locally against your `is_search_anchor` array. *(Avoids redundant HTTP requests per keyword).*
   * **Jobicy:** Execute parameterized `GET` requests per search anchor (`GET https://jobicy.com/api/v2/remote-jobs?industry=engineering&tag=<anchor>&count=50`).
3. **Normalization & Global Deduplication:** Map both JSON schemas into your canonical `RawVacancy` model, deduplicate in-memory across anchors, and check `UNIQUE(source, external_id)` in PostgreSQL.
4. **Deterministic Pre-Filter:** Apply your existing seniority (`Senior`/`Lead`/`Architect`), negative keyword (`Junior`/`Intern`), and geographic eligibility checks (`Worldwide` / `Europe` / `EMEA` / `Ukraine`).
5. **Existing Post-AI Pipeline:** Enqueue surviving new jobs directly into your working **Ollama scoring & CV generation worker**.

---

## 2. Endpoint Specifications & Normalization Mapping

### A. Remote OK (`GET https://remoteok.com/api`)
* **Request Headers:** Must include a descriptive `User-Agent` (e.g., `User-Agent: JobSearchAggregator/1.0`) to prevent HTTP 403/429 blocks.
* **Payload Quirks:**
  * Returns a JSON array `[metadata_object, job_1, job_2, ...]`.
  * **Index `0` is always a legal/terms metadata object** (contains `legal` and `last_updated` keys, no `id` or `position`). Always slice `response_json[1:]`.
  * `description` contains HTML entities and tags; strip HTML before passing to Ollama.
  * `tags` is an array of lowercase strings (e.g., `["frontend", "react", "typescript", "senior"]`).

#### Remote OK Field Mapping
| Canonical Field | Remote OK JSON Key | Transformation / Fallback |
| :--- | :--- | :--- |
| `source` | Constant: `"remoteok"` | — |
| `external_id` | `id` (string/int) | Cast to `str(item["id"])` |
| `url` | `url` (or `apply_url`) | Canonical listing URL (`https://remoteok.com/remote-jobs/...`) |
| `title` | `position` | Raw string |
| `company` | `company` | Raw string |
| `location_raw` | `location` | Defaults to `"Worldwide"` if empty string `""` |
| `tags` | `tags` | List of lowercase strings |
| `description_html` | `description` | Sanitize HTML to clean Markdown/plain text |
| `salary_min` / `max` | `salary_min` / `salary_max` | Nullable integers (USD) |
| `published_at` | `date` | Parse ISO-8601 timestamp (`2026-11-30T...`) |

---

### B. Jobicy (`GET https://jobicy.com/api/v2/remote-jobs`)
* **Supported Query Parameters:**
  * `count`: `1` to `100` (use `count=50` for polling cycles).
  * `industry`: `engineering` (or `dev`, verify via `?get=industries`).
  * `tag`: Search anchor keyword (`angular`, `react`, `nodejs`) — accepts 3–50 chars.
  * `geo`: Optional region filter (`europe`, `anywhere`). *Tip: Omit `geo` in the API call and filter `jobGeo` locally so jobs tagged `"Worldwide"` or `"EMEA"` are not accidentally excluded.*
* **Rate Limit:** 30 requests/sec per IP; public feed covers a rolling 7-day window.
* **Payload Structure:** Returns a JSON object with a top-level `"jobs"` array (`response_json.get("jobs", [])`).

#### Jobicy Field Mapping
| Canonical Field | Jobicy JSON Key | Transformation / Fallback |
| :--- | :--- | :--- |
| `source` | Constant: `"jobicy"` | — |
| `external_id` | `id` (integer) | Cast to `str(item["id"])` |
| `url` | `url` | Canonical Jobicy URL |
| `title` | `jobTitle` | Raw string |
| `company` | `companyName` | Raw string |
| `location_raw` | `jobGeo` | e.g., `"Anywhere"`, `"Europe"`, `"USA Only"` |
| `tags` | `jobIndustry` + `jobLevel` | Combine into list (e.g., `["Engineering", "Senior"]`) |
| `description_html` | `jobDescription` | Full HTML string — sanitize before Ollama |
| `salary_min` / `max` | `salaryMin` / `salaryMax` | Nullable numbers + `salaryCurrency` |
| `published_at` | `pubDate` | Parse ISO-8601 timestamp |

---

## 3. Search Anchor Normalization Rules

Your database stores `is_search_anchor` skills (e.g., `Angular`, `React`, `Node.js`). Normalize them per connector:

1. **Remote OK Local Matcher:**
   * Normalize anchors to lowercase aliases:
     * `"Node.js"` → `{"node", "nodejs", "node.js"}`
     * `"Angular"` → `{"angular"}`
     * `"React"` → `{"react", "reactjs"}`
   * A Remote OK item passes initial anchor matching if **any** alias matches either `item["tags"]` OR appears as a whole word in `item["position"]`.
2. **Jobicy Query Builder:**
   * Strip dots/spaces for the `tag` parameter (`"Node.js"` → `tag=nodejs`, `"Angular"` → `tag=angular`, `"React"` → `tag=react`).
   * Deduplicate returned jobs across anchor queries using `seen_job_ids` before inserting into PostgreSQL.

---

## 4. Geographic Eligibility Pre-Filter (Critical for Global Boards)

Unlike DOU/Djinni, Remote OK and Jobicy include many **"US-Only"** or **"LATAM-Only"** remote positions. Add a deterministic geographic filter in your pre-filter stage before spending Ollama tokens:

* **Allow if `location_raw` (case-insensitive) matches:**
  * Empty / null, `"worldwide"`, `"anywhere"`, `"global"`, `"remote"`, `"europe"`, `"emea"`, `"ukraine"`, `"eu"`, `"cet"`, `"eet"`.
* **Reject immediately if `location_raw` explicitly restricts to non-eligible regions without global fallback:**
  * Matches `\b(usa|us only|united states|north america|canada|latam|uk only|apac|australia)\b` AND does **not** contain `"worldwide"`, `"anywhere"`, or `"europe"`.

---

## 5. Implementation Steps for AI Coding Assistant

1. **Create Connector Modules:**
   * `connectors/remoteok.py`: Implement `fetch_remoteok_vacancies(anchors: list[str]) -> list[NormalizedVacancy]`. Slice `data[1:]`, match against anchor aliases, clean HTML via `beautifulsoup4` / `html2text`, and return normalized objects.
   * `connectors/jobicy.py`: Implement `fetch_jobicy_vacancies(anchors: list[str]) -> list[NormalizedVacancy]`. Loop through normalized anchors against `https://jobicy.com/api/v2/remote-jobs?industry=engineering&count=50&tag={anchor}`, deduplicate by `id` in memory, clean `jobDescription` HTML, and return normalized objects.
2. **Register Sources in Scheduler:**
   * Add `remoteok` and `jobicy` to your polling orchestrator (recommended interval: **every 15–30 minutes**, as global remote boards update less frequently than DOU/Djinni).
3. **Wire to Existing Database & Ollama Queue:**
   * Insert new records via `INSERT INTO vacancies (...) ON CONFLICT (source, external_id) DO NOTHING RETURNING id`.
   * Push newly inserted IDs into the **existing Ollama evaluation & CV generation queue** with zero changes required to your downstream LLM prompt or notification dispatcher.