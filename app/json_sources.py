from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from app.domain import CandidateProfile, NormalizedListing, SearchQuery
from app.profiles import derive_roles
from app.sources import MAX_SKILL_QUERIES, SourceFetchError, _detect_seniority, _unique_terms, canonicalize_url, clean_html

USER_AGENT = "JobSearchAggregator/1.0"
JOBICY_MAX_TAG_LENGTH = 50
JOBICY_MIN_TAG_LENGTH = 3

_ALLOWED_GEO = {"worldwide", "anywhere", "global", "remote", "europe", "emea", "ukraine", "eu", "cet", "eet"}
_GLOBAL_FALLBACK_RE = re.compile(r"\b(worldwide|anywhere|europe)\b", re.IGNORECASE)
_RESTRICTED_GEO_RE = re.compile(r"\b(usa|us only|united states|north america|canada|latam|uk only|apac|australia)\b", re.IGNORECASE)
_NEGATIVE_TITLE_RE = re.compile(r"\b(junior|jr\.?|intern|internship|trainee)\b", re.IGNORECASE)
_EXTRA_ALIASES = {"react": {"reactjs"}}


def anchor_aliases(anchor: str) -> set[str]:
    """Lowercase aliases of a search anchor: "Node.js" -> {"node.js", "nodejs", "node"}, "React" -> {"react", "reactjs"}."""
    base = " ".join(anchor.casefold().split())
    compact = re.sub(r"[\s.\-]+", "", base)
    aliases = {base, compact} | _EXTRA_ALIASES.get(compact, set())
    if compact.endswith("js") and len(compact) > 4:
        aliases.add(compact[:-2])
    return {alias for alias in aliases if alias}


def jobicy_tag(anchor: str) -> str:
    """Jobicy `tag` value: dots and spaces stripped ("Node.js" -> "nodejs")."""
    return re.sub(r"[\s.]+", "", anchor.casefold())


def matches_anchors(tags: list[str], title: str, anchors: list[str]) -> bool:
    """True when any anchor alias equals a tag or appears as a whole word in the title."""
    lowered_tags = {tag.casefold().strip() for tag in tags}
    lowered_title = title.casefold()
    for anchor in anchors:
        for alias in anchor_aliases(anchor):
            if alias in lowered_tags or re.search(rf"(?<![\w.]){re.escape(alias)}(?!\w)", lowered_title):
                return True
    return False


def is_geo_eligible(location_raw: str | None) -> bool:
    """Deterministic geographic pre-filter; rejects explicit US/LATAM/APAC-style restrictions without a global fallback."""
    text = (location_raw or "").strip().lower()
    if not text or text in _ALLOWED_GEO:
        return True
    if _RESTRICTED_GEO_RE.search(text) and not _GLOBAL_FALLBACK_RE.search(text):
        return False
    return True


def is_title_acceptable(title: str) -> bool:
    """Negative keyword pre-filter (Junior / Intern / Trainee)."""
    return _NEGATIVE_TITLE_RE.search(title) is None


def parse_iso_datetime(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp (also "YYYY-MM-DD HH:MM:SS"); naive values are taken as UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _text(value: object) -> str | None:
    if isinstance(value, list):  # e.g. Jobicy `jobGeo` can be a list of regions.
        value = ", ".join(str(part).strip() for part in value if str(part).strip())
    return value.strip() or None if isinstance(value, str) else None


class JsonSourceAdapter(ABC):
    """JSON REST source with the same adapter interface as the RSS ones (build_queries / fetch / enrich)."""

    name: str
    base_url: str
    source_type: str = "api"

    def build_queries(self, profile: CandidateProfile, skill_terms: list[str] | None = None) -> list[SearchQuery]:
        anchors = _unique_terms(skill_terms or [])[:MAX_SKILL_QUERIES]
        if not anchors:
            anchors = derive_roles(profile)
        if not anchors:
            raise ValueError("Candidate profile has no searchable skills, target role or headline")
        return self._build_queries(anchors, profile.remote_preference)

    async def enrich(self, client: httpx.AsyncClient, listing: NormalizedListing) -> NormalizedListing:
        return listing  # Full descriptions arrive in the list response; nothing to fetch.

    @abstractmethod
    def _build_queries(self, anchors: list[str], remote_preference: str) -> list[SearchQuery]:
        raise NotImplementedError

    @abstractmethod
    async def fetch(self, client: httpx.AsyncClient, query: SearchQuery) -> list[NormalizedListing]:
        raise NotImplementedError

    async def _get_json(self, client: httpx.AsyncClient, url: str) -> Any:
        try:
            response = await client.get(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as exc:
            raise SourceFetchError(f"{self.name} API request failed: {exc.__class__.__name__}") from exc
        except ValueError as exc:
            raise SourceFetchError(f"{self.name} API returned invalid JSON") from exc


class RemoteOkAdapter(JsonSourceAdapter):
    """One master feed per cycle, filtered locally against all search anchors."""

    name = "remoteok"
    base_url = "https://remoteok.com/api"

    def _build_queries(self, anchors: list[str], remote_preference: str) -> list[SearchQuery]:
        return [SearchQuery(", ".join(anchors), None, remote_preference, self.base_url, ("location", "remote_preference"), tuple(anchors))]

    async def fetch(self, client: httpx.AsyncClient, query: SearchQuery) -> list[NormalizedListing]:
        data = await self._get_json(client, query.url)
        if not isinstance(data, list):
            raise SourceFetchError("remoteok API returned an unexpected payload")
        listings: list[NormalizedListing] = []
        for item in data[1:]:  # Index 0 is the legal / terms metadata object.
            if not isinstance(item, dict) or not item.get("id") or not item.get("position"):
                continue
            listing = self._normalise(item)
            tags = [str(tag) for tag in item.get("tags") or []]
            if (matches_anchors(tags, listing.title, list(query.terms)) and is_title_acceptable(listing.title)
                    and is_geo_eligible(listing.location)):
                listings.append(listing)
        return listings

    def _normalise(self, item: dict[str, Any]) -> NormalizedListing:
        title = str(item["position"]).strip()
        url = _text(item.get("url")) or _text(item.get("apply_url")) or f"https://remoteok.com/remote-jobs/{item['id']}"
        tags = " ".join(str(tag) for tag in item.get("tags") or [])
        return NormalizedListing(
            external_id=str(item["id"]), title=title, company_name=_text(item.get("company")),
            description=clean_html(item.get("description")), url=url, canonical_url=canonicalize_url(url),
            published_at=parse_iso_datetime(item.get("date")), location=_text(item.get("location")) or "Worldwide",
            remote_type="remote", seniority=_detect_seniority(f"{title} {tags}"),
            raw_payload={key: value for key, value in item.items() if key != "description"},
        )


class JobicyAdapter(JsonSourceAdapter):
    """One request per search anchor (`tag`); geography is filtered locally instead of via the `geo` parameter."""

    name = "jobicy"
    base_url = "https://jobicy.com/api/v2/remote-jobs"

    def _build_queries(self, anchors: list[str], remote_preference: str) -> list[SearchQuery]:
        queries: list[SearchQuery] = []
        for anchor in anchors:
            tag = jobicy_tag(anchor)
            if not JOBICY_MIN_TAG_LENGTH <= len(tag) <= JOBICY_MAX_TAG_LENGTH:
                continue  # The API only accepts 3-50 character tags.
            url = f"{self.base_url}?{urlencode({'industry': 'engineering', 'count': 50, 'tag': tag})}"
            queries.append(SearchQuery(anchor, None, remote_preference, url, ("location", "remote_preference"), (anchor,)))
        if not queries:
            raise ValueError("No search anchor is usable as a Jobicy tag")
        return queries

    async def fetch(self, client: httpx.AsyncClient, query: SearchQuery) -> list[NormalizedListing]:
        data = await self._get_json(client, query.url)
        if not isinstance(data, dict):
            raise SourceFetchError("jobicy API returned an unexpected payload")
        listings: list[NormalizedListing] = []
        for item in data.get("jobs") or []:
            if not isinstance(item, dict) or not item.get("id") or not item.get("jobTitle") or not item.get("url"):
                continue
            listing = self._normalise(item)
            if is_title_acceptable(listing.title) and is_geo_eligible(listing.location):
                listings.append(listing)
        return listings

    def _normalise(self, item: dict[str, Any]) -> NormalizedListing:
        title = str(item["jobTitle"]).strip()
        url = str(item["url"]).strip()
        level = item.get("jobLevel")
        industry = item.get("jobIndustry")
        tags = [tag for value in (industry, level) for tag in (value if isinstance(value, list) else [value]) if isinstance(tag, str) and tag.strip()]
        payload = {key: value for key, value in item.items() if key != "jobDescription"}
        payload["tags"] = tags
        return NormalizedListing(
            external_id=str(item["id"]), title=title, company_name=_text(item.get("companyName")),
            description=clean_html(item.get("jobDescription") or item.get("jobExcerpt")),
            url=url, canonical_url=canonicalize_url(url), published_at=parse_iso_datetime(item.get("pubDate")),
            location=_text(item.get("jobGeo")), remote_type="remote",
            seniority=_detect_seniority(f"{title} {' '.join(tags)}"), raw_payload=payload,
        )
