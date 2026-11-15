# Technical Reference: DOU & Djinni RSS Feed Ingestion

## 1. Overview
Both **DOU (`jobs.dou.ua`)** and **Djinni (`djinni.co`)** expose native, unauthenticated XML/RSS endpoints that mirror their web search filters. Using RSS feeds avoids headless browser overhead, bypasses HTML layout fragility, and provides clean structured fields (`title`, `link`, `description`, `pubDate`, `guid`) suitable for high-frequency polling (every 5–10 minutes) and downstream local LLM processing.

---

## 2. DOU (`jobs.dou.ua`) RSS Specification

### 2.1 Base Endpoint
```text
https://jobs.dou.ua/vacancies/feeds/
```

### 2.2 Supported Query Parameters
Parameters can be combined using standard URL query syntax (`?param1=val1&param2=val2`):

| Parameter | Description | Examples |
| :--- | :--- | :--- |
| `search` | Keyword query (supports `+` for AND, `-` for NOT, quotes for exact phrase) | `search=angular`, `search=react+typescript`, `search=node.js+-junior` |
| `category` | Official DOU job category slug | `category=Front+End`, `category=Node.js`, `category=Full+Stack`, `category=Architect` |
| `city` | City name in Ukrainian or English | `city=Київ`, `city=Львів` |
| `remote` | Filter exclusively for remote positions | `remote` (flag parameter, e.g., `?category=Front+End&remote`) |
| `relocation` | Filter for jobs offering relocation | `relocation` |
| `exp` | Minimum/range years of experience | `exp=3-5`, `exp=5plus` |

### 2.3 Ready-to-Use DOU Feed Examples
* **Angular (Broad):**
  `https://jobs.dou.ua/vacancies/feeds/?search=angular`
* **React (Excluding Junior):**
  `https://jobs.dou.ua/vacancies/feeds/?search=react+-junior`
* **Node.js (Category + Remote):**
  `https://jobs.dou.ua/vacancies/feeds/?category=Node.js&remote`
* **Front End Category + Remote + 5+ Years Experience:**
  `https://jobs.dou.ua/vacancies/feeds/?category=Front+End&remote&exp=5plus`
* **Web Developer Keyword:**
  `https://jobs.dou.ua/vacancies/feeds/?search=web+developer`

### 2.4 DOU RSS Feed Peculiarities
* **Full Content Included:** DOU includes the complete HTML job description inside the `<description>` tag of every RSS item. No secondary HTTP scrape is required to get the full job text.
* **Canonical Job ID Extraction:**
  * Entry `<link>` format: `https://jobs.dou.ua/companies/<company-slug>/vacancies/<numeric_id>/?from=rss`
  * Always strip `?from=rss` before storing or hashing the URL, and extract `<numeric_id>` via regex (`/vacancies/(\d+)/`) as your `external_job_id`.
* **Update Behavior:** If a recruiter bumps/updates an old vacancy on DOU, its `<pubDate>` updates, though `<numeric_id>` stays identical.

---

## 3. Djinni (`djinni.co`) RSS Specification

### 3.1 Base Endpoint
Djinni mirrors its `/jobs/` search filter parameters on its `/jobs/rss/` endpoint:
```text
https://djinni.co/jobs/rss/
```

### 3.2 Supported Query Parameters
Djinni uses repeated query keys for multi-select filters:

| Parameter | Description | Examples |
| :--- | :--- | :--- |
| `primary_keyword` | Primary specialization tag (repeatable) | `primary_keyword=JavaScript`, `primary_keyword=Node.js`, `primary_keyword=Fullstack` |
| `keywords` | Free-text search query | `keywords=angular`, `keywords=react+architect` |
| `exp_level` | Experience bucket (repeatable) | `exp_level=3y`, `exp_level=5y`, `exp_level=7y` |
| `employment` | Work arrangement | `employment=remote` |
| `region` | Candidate location region | `region=UKR`, `region=EU` |
| `salary` | Minimum salary threshold (USD) | `salary=4000` |
| `english_level` | Minimum English level | `english_level=upper`, `english_level=fluent` |

### 3.3 How to Generate Exact Djinni RSS URLs
Because Djinni occasionally adds new filter slugs:
1. Open [djinni.co/jobs/](https://djinni.co/jobs/) in a browser and check all desired filters in the left sidebar (e.g., *JavaScript*, *Node.js*, *Remote*, *5+ years*).
2. Copy the resulting URL from your address bar, e.g.:
   `https://djinni.co/jobs/?primary_keyword=JavaScript&primary_keyword=Node.js&exp_level=5y&employment=remote`
3. Replace `/jobs/?` with `/jobs/rss/?`:
   `https://djinni.co/jobs/rss/?primary_keyword=JavaScript&primary_keyword=Node.js&exp_level=5y&employment=remote`

### 3.4 Ready-to-Use Djinni Feed Examples
* **JavaScript / Frontend (Remote, 5+ Years):**
  `https://djinni.co/jobs/rss/?primary_keyword=JavaScript&exp_level=5y&employment=remote`
* **Angular Keyword Search (Remote):**
  `https://djinni.co/jobs/rss/?keywords=angular&employment=remote`
* **Node.js (Remote, 3+ & 5+ Years):**
  `https://djinni.co/jobs/rss/?primary_keyword=Node.js&exp_level=3y&exp_level=5y&employment=remote`

### 3.5 Djinni RSS Feed Peculiarities
* **Canonical Job ID Extraction:**
  * Entry `<link>` format: `https://djinni.co/jobs/<numeric_id>-<job-slug>/`
  * Extract `<numeric_id>` via regex (`/jobs/(\d+)-`) as your `external_job_id`.
* **Description Completeness:** Djinni's RSS `<description>` contains the full vacancy description formatted in HTML, making secondary scraping unnecessary.

---

## 4. Multi-Feed Polling & Deduplication Strategy

Because broad queries (e.g., polling separate feeds for `angular`, `react`, and `nodejs`) will frequently return overlapping vacancies (such as a Full-Stack React/Node.js role), your ingestion layer must handle cross-feed deduplication cleanly.

### 4.1 Recommended Polling Configuration (`feeds.yaml`)
```yaml
polling_interval_seconds: 300 # 5 minutes

feeds:
  - platform: "dou"
    name: "DOU Angular"
    url: "https://jobs.dou.ua/vacancies/feeds/?search=angular"
  - platform: "dou"
    name: "DOU React"
    url: "https://jobs.dou.ua/vacancies/feeds/?search=react+-junior"
  - platform: "dou"
    name: "DOU Node.js"
    url: "https://jobs.dou.ua/vacancies/feeds/?category=Node.js&remote"
  - platform: "djinni"
    name: "Djinni JS/Node Remote"
    url: "https://djinni.co/jobs/rss/?primary_keyword=JavaScript&primary_keyword=Node.js&exp_level=5y&employment=remote"
  - platform: "djinni"
    name: "Djinni Angular Keyword"
    url: "https://djinni.co/jobs/rss/?keywords=angular&employment=remote"
```

### 4.2 Database Uniqueness Constraint
Enforce deduplication at the database schema level using a composite unique index:
```sql
CREATE UNIQUE INDEX idx_unique_platform_job 
ON jobs (platform, external_job_id);
```
When inserting parsed RSS items, use `INSERT INTO jobs (...) VALUES (...) ON CONFLICT (platform, external_job_id) DO NOTHING;`. Only newly inserted rows (`rowcount == 1`) are queued for Ollama LLM evaluation.

---

## 5. Reference Python Parser Implementation

```python
import re
import httpx
import feedparser
from bs4 import BeautifulSoup
from dataclasses import dataclass
from typing import List, Optional

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PersonalJobAggregator/1.0)"
}

@dataclass
class ParsedJob:
    platform: str
    external_job_id: str
    title: str
    url: str
    published_at: str
    clean_description: str

def clean_html(raw_html: str) -> str:
    """Strips HTML tags from RSS description to minimize LLM token usage."""
    soup = BeautifulSoup(raw_html or "", "html.parser")
    text = soup.get_text(separator="\n")
    # Collapse excessive blank lines
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)

def extract_job_id(platform: str, url: str) -> Optional[str]:
    if platform == "dou":
        match = re.search(r"/vacancies/(\d+)/", url)
        return match.group(1) if match else None
    elif platform == "djinni":
        match = re.search(r"/jobs/(\d+)-", url)
        return match.group(1) if match else None
    return None

async def fetch_rss_jobs(platform: str, feed_url: str) -> List[ParsedJob]:
    async with httpx.AsyncClient(headers=HEADERS, timeout=15.0, follow_redirects=True) as client:
        response = await client.get(feed_url)
        response.raise_for_status()

    parsed_feed = feedparser.parse(response.text)
    jobs: List[ParsedJob] = []

    for entry in parsed_feed.entries:
        raw_link = entry.get("link", "")
        clean_url = raw_link.split("?")[0]  # Strip ?from=rss or UTM params
        job_id = extract_job_id(platform, clean_url)

        if not job_id:
            continue

        jobs.append(
            ParsedJob(
                platform=platform,
                external_job_id=job_id,
                title=entry.get("title", "").strip(),
                url=clean_url,
                published_at=entry.get("published", ""),
                clean_description=clean_html(entry.get("description", ""))
            )
        )

    return jobs
```

---

## 6. Operational Best Practices
1. **HTTP Caching (`ETag` / `Last-Modified`):** Store the response `ETag` and `Last-Modified` headers per feed URL and send `If-None-Match` / `If-Modified-Since` on subsequent polls. Both DOU and Djinni respond with `304 Not Modified` when no new listings exist, saving bandwidth and avoiding unnecessary XML parsing.
2. **Polite Staggering:** When polling 5–10 separate keyword feeds, add a small `1–2 second` jitter (`await asyncio.sleep(1.5)`) between requests rather than firing all HTTP requests simultaneously.
3. **HTML Sanitization Before Ollama:** Always run `clean_html()` before storing `raw_description` or sending text to Ollama—raw RSS `<description>` payloads contain `<p>`, `<br>`, `<ul>`, and `<li>` tags that waste 20–30% of your context window tokens.