# Architecture & Implementation Plan: Local LLM Job Processing & Tailored CV Generation

## 1. System Overview & Goals
This document defines the architecture for the post-ingestion AI processing pipeline of an automated job search aggregator. 

**Core Objectives:**
1. **Ingest** raw job listings from DOU (RSS), Djinni (RSS), and LinkedIn (Email Alerts via IMAP/Gmail API).
2. **Enrich** partial listings (especially LinkedIn email snippets) by fetching full job descriptions where possible.
3. **Evaluate & Filter** jobs using a local LLM via **Ollama** (`http://localhost:11434`) to extract structured metadata, assess role fit, and filter out irrelevant listings before notifying the user.
4. **Tailor & Generate** a custom CV (Markdown + PDF) strictly grounded in the candidate's Master Profile, optimized for the specific job description.
5. **Notify** the user via Telegram (or preferred webhook) with a concise AI summary, match score, original URL, and the attached tailored PDF CV.

---

## 2. End-to-End Pipeline Architecture

```text
[Ingestion Workers] ──► (Raw Job Saved to DB: status='NEW')
  ├── DOU RSS Poller
  ├── Djinni RSS Poller
  └── LinkedIn IMAP/Gmail Listener
         │
         ▼
[Async Processing Queue / Worker] (Sequential execution to prevent local GPU/RAM OOM)
         │
         ├──► Step 1: Content Enrichment (Fetch full JD if RSS/Email only had summary)
         ├──► Step 2: Context Extraction & Fit Scoring (Ollama JSON Mode)
         │       ├── If score < THRESHOLD ──► Mark DB status='REJECTED' & Stop
         │       └── If score >= THRESHOLD ──► Proceed
         ├──► Step 3: CV Content Tailoring (Ollama Structured Output + Master CV JSON/MD)
         └──► Step 4: PDF Rendering (WeasyPrint / Typst / Pandoc)
         │
         ▼
[Notification Dispatcher] ──► Telegram Bot (Summary + Score + Job Link + Tailored CV.pdf)
```

---

## 3. Recommended Local Ollama Models
Because local inference runs sequentially on consumer hardware, split the workload or select a model based on available VRAM/RAM:

* **Option A: Single Generalist Model (8GB–12GB VRAM / 16GB+ Unified RAM)**
  * `qwen2.5:14b` or `qwen3:14b` (or `gemma3:12b`): Exceptional at structured JSON extraction, following strict anti-hallucination rules, and multilingual nuances (English/Ukrainian job descriptions on DOU/Djinni).
* **Option B: Lightweight / Fast Setup (6GB–8GB VRAM)**
  * `qwen2.5:7b` or `llama3.1:8b`: Fast inference for classification and CV assembly.
* **Configuration Note:** Always set `num_ctx: 8192` (or `16384` if RAM allows) in Ollama API options so long job descriptions + Master CV JSON do not truncate.

---

## 4. Database Schema Extensions
* provided in the ai_instruction\database_structure.md from project root

---

## 5. Step-by-Step Implementation Plan for AI Assistant

### Phase 1: Master Candidate Profile ("Single Source of Truth")
To prevent the LLM from hallucinating fake experience or skills, store the candidate's complete history in a structured `master_profile.json` (or structured Markdown) file imported from database.
* **Contents:**
  * Contact info, links (GitHub, LinkedIn, Portfolio).
  * Core summary variations.
  * Exhaustive list of skills categorized by domain.
  * Detailed work history: Every role should include a superset of bullet points (metrics, technologies used, architectural decisions) so the LLM can **select and reorder** the most relevant ones rather than inventing new ones.
  * Education & Certifications.

### Phase 2: Content Enrichment Worker
* **DOU & Djinni RSS:** Usually contain full descriptions in `<description>` or `<content:encoded>`. Strip HTML tags cleanly (using `beautifulsoup4` or `html2text`) to save tokens.
* **LinkedIn Email Alerts:** Emails often contain only the Job Title, Company, Location, and a short snippet, plus a direct tracking URL (`linkedin.com/comm/jobs/view/...`).
  * Extract the canonical job ID (`view/<job_id>`).
  * Attempt an unauthenticated HTTP GET to the public guest endpoint (`https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/<job_id>`) with a standard User-Agent and exponential backoff.
  * *Fallback:* If LinkedIn rate-limits the guest fetch, pass the email snippet + title to Ollama with a prompt flag indicating partial context.

### Phase 3: Job Context & Fit Analysis (Ollama Stage 1)
Use Ollama's native `format` parameter (JSON Schema enforcement via `/api/chat`) to guarantee deterministic parsing.

* **System Prompt Directives:**
  * Analyze the job description (handle both English and Ukrainian seamlessly, outputting analysis in English).
  * Extract: `role_title`, `seniority`, `work_mode` (Remote/Hybrid/Office), `required_skills`, `nice_to_have_skills`, `domain`, `language_requirements`, `red_flags` (e.g., unpaid test tasks, legacy-only stack, mismatching location).
  * Score the job (`0-100`) against the candidate's `master_profile.json` and explicit user preferences (`preferences.json`, e.g., minimum salary, excluded industries, target stack).
  * Provide a 3-bullet `fit_summary` explaining *why* it matches or fails.
* **Routing Logic:**
  * If `ai_match_score < 70` (configurable): Update DB `status = 'REJECTED'`, log the reason, and terminate processing for this record.

### Phase 4: Tailored CV Generation (Ollama Stage 2)
Only triggered for high-scoring jobs (`score >= 70`).

* **Strict Guardrails (Anti-Hallucination Prompting):**
  * *"You are an expert technical recruiter and CV editor. Using ONLY the facts, dates, companies, metrics, and skills present in `master_profile.json`, generate a tailored CV for the provided Job Description."*
  * *"Rules: Do NOT invent experience, job titles, or tools not present in the Master Profile. Reorder skills to prioritize those mentioned in the JD. Rewrite the Professional Summary (3-4 sentences) to align directly with the company's domain and role requirements. Select the top 3-5 most relevant bullet points per past role."*
* **Output Format:**
  * Request structured JSON representing CV sections (`summary`, `highlighted_skills`, `experience_entries`, `projects`), OR clean Markdown with strict section headers. Structured JSON is recommended so your PDF template controls layout consistently.

### Phase 5: Deterministic PDF Rendering
Do not let the LLM generate HTML/CSS from scratch, as page breaks and margins often break.
* **Implementation:**
  1. Inject the structured JSON output from Phase 4 into a clean Jinja2 HTML/CSS template (designed for 1–2 page ATS-friendly layout).
  2. Render HTML to PDF using **WeasyPrint** (Python) or **Playwright PDF**.
  3. Save to `./artifacts/cvs/{platform}_{job_id}_{company_slug}.pdf`.

### Phase 6: Queue & Concurrency Management
Local LLMs bottleneck on concurrent requests.
* Implement a single-worker FIFO queue (e.g., Python `asyncio.Queue`, Celery with concurrency=1, or a simple DB polling loop with `SELECT ... FOR UPDATE SKIP LOCKED`).
* Set `keep_alive: "10m"` in Ollama API requests so the model stays loaded in VRAM between jobs during burst updates, then unloads cleanly when idle.

---

## 6. Suggested Directory Structure for Implementation

```text
job-hunter/
├── config/
│   ├── master_profile.json      # Complete candidate history & skills superset
│   ├── preferences.json         # Dealbreakers, target roles, min score threshold
│   └── prompts/
│       ├── analyze_job.txt      # Stage 1 system prompt
│       └── tailor_cv.txt        # Stage 2 system prompt
├── src/
│   ├── ingestion/
│   │   ├── dou_rss.py
│   │   ├── djinni_rss.py
│   │   └── linkedin_imap.py
│   ├── ai/
│   │   ├── ollama_client.py     # Async httpx wrapper with retry & JSON schema validation
│   │   ├── analyzer.py          # Stage 1 logic
│   │   └── cv_tailor.py         # Stage 2 logic
│   ├── pdf/
│   │   ├── template.html        # ATS-friendly Jinja2 CV template
│   │   └── renderer.py          # WeasyPrint generator
│   ├── notifier/
│   │   └── telegram_bot.py      # Sends formatted summary + PDF attachment
│   └── worker.py                # Main sequential orchestrator
└── artifacts/
    └── cvs/                     # Generated PDFs
```

---

## 7. Implementation Checklist for the AI Coding Assistant
When instructing your AI assistant to build this module, execute in the following order:
1. **Create Pydantic Models:** Define strict schemas for `JobAnalysisResult` and `TailoredCVContent` to pass into Ollama's `format` parameter and validate responses.
2. **Build `ollama_client.py`:** Implement async calls to `http://localhost:11434/api/chat` with `temperature: 0.1` for analysis and `temperature: 0.3` for CV tailoring.
3. **Create Jinja2 + WeasyPrint Template:** Build and test a static HTML-to-PDF renderer with dummy JSON first to verify margins, fonts, and page-break behavior.
4. **Wire the Worker Loop:** Connect DB polling (`status = 'NEW'`) -> Enrichment -> Stage 1 -> Threshold Gate -> Stage 2 -> PDF Render -> Telegram Notification -> DB Update (`status = 'COMPLETED'`).