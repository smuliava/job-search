from __future__ import annotations

import hashlib
import html
import json
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.domain import CandidateProfile, NormalizedListing, SearchQuery
from app.profiles import derive_locations, derive_roles


class SourceFetchError(RuntimeError):
    pass


_BLOCK_TAGS = {"p", "div", "ul", "ol", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}


class _TextExtractor(HTMLParser):
    """Plain text that keeps the document structure (paragraphs, bullet points) for the LLM."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0  # Inside the "apply for this vacancy" link DOU appends to every item.

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and any(key == "href" and "#reply-btn" in (val or "") for key, val in attrs):
            self._skip_depth += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._skip_depth:
            self._skip_depth -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        lines = (" ".join(line.split()) for line in "".join(self.parts).splitlines())
        return "\n".join(line for line in lines if line and line != "-")


def clean_html(value: str | None) -> str | None:
    if not value:
        return None
    parser = _TextExtractor()
    parser.feed(value)
    parser.close()
    text = html.unescape(parser.text())
    # Adjacent inline tags can leave a cosmetic space before punctuation.
    text = re.sub(r"[ \t]+([,.;:!?])", r"\1", text)
    return text or None


def canonicalize_url(value: str) -> str:
    parts = urlsplit(value)
    allowed_query = [(key, val) for key, val in parse_qsl(parts.query) if key not in {"utm_source", "utm_medium", "utm_campaign", "ref"}]
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), urlencode(allowed_query), ""))


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None


def _tag_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _element_payload(item: ET.Element) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for child in item:
        key = _tag_name(child.tag)
        value = child.text or ""
        if key in payload:
            existing = payload[key]
            payload[key] = existing + [value] if isinstance(existing, list) else [existing, value]
        else:
            payload[key] = value
    return payload


def _item_value(payload: dict[str, Any], *names: str) -> str | None:
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


_REMOTE_MARKERS = {"віддалено", "remote"}


def _split_title_company(title: str) -> tuple[str, str | None, str | None]:
    """Split a DOU title "<role> в <company>, <city>, <city>, віддалено" into role, company, location."""
    match = re.search(r"\s+(?:в|at)\s+", title, flags=re.IGNORECASE)
    if not match:
        return title.strip(), None, None
    tail = [part.strip() for part in title[match.end() :].split(",") if part.strip()]
    company = tail[0] if tail else None
    places = [part for part in tail[1:] if part.casefold() not in _REMOTE_MARKERS]
    return title[: match.start()].strip(), company, ", ".join(places) or None


def _detect_remote_type(text: str) -> str:
    lowered = text.casefold()
    if any(token in lowered for token in ("віддалено", "remote", "remotely")):
        return "remote"
    if "hybrid" in lowered or "гібрид" in lowered:
        return "hybrid"
    if any(token in lowered for token in ("onsite", "on-site", "офіс", "office")):
        return "onsite"
    return "unknown"


def _detect_seniority(text: str) -> str | None:
    lowered = text.casefold()
    for label, terms in (("senior", ("senior", "сеньйор")), ("middle", ("middle", "mid-level", "мідл")), ("junior", ("junior", "trainee", "інтерн", "джун")), ("lead", ("tech lead", "team lead", "lead "))):
        if any(term in lowered for term in terms):
            return label
    return None


def parse_rss_items(content: bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise SourceFetchError("Source returned invalid RSS/XML") from exc
    return [_element_payload(item) for item in root.findall(".//item")]


MAX_SKILL_QUERIES = 15
SEARCH_CATEGORIES_PATH = Path(__file__).with_name("search_categories.json")


def load_search_categories(path: Path = SEARCH_CATEGORIES_PATH) -> dict[str, Any]:
    """Load the hardcoded per-source category limits from the dedicated JSON file."""
    return json.loads(path.read_text(encoding="utf-8"))


def _unique_terms(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        term = " ".join(value.split())
        if term and term.casefold() not in seen:
            seen.add(term.casefold())
            result.append(term)
    return result


class RssSourceAdapter(ABC):
    name: str
    base_url: str
    source_type: str = "rss"

    def build_queries(self, profile: CandidateProfile, skill_terms: list[str] | None = None) -> list[SearchQuery]:
        """Build one feed query per candidate skill (OR semantics across feeds).

        Neither DOU nor Djinni RSS supports OR inside a single keyword query, so each skill
        becomes its own feed and results are de-duplicated by external id. When the candidate
        has no searchable skills, fall back to the target roles / headline.
        """
        terms = _unique_terms(skill_terms or [])[:MAX_SKILL_QUERIES]
        if not terms:
            terms = derive_roles(profile)
        if not terms:
            raise ValueError("Candidate profile has no searchable skills, target role or headline")
        locations = derive_locations(profile)
        queries: list[SearchQuery] = []
        for term in terms:
            queries.extend(self._build_queries(term, locations, profile.remote_preference))
        return queries

    async def enrich(self, client: httpx.AsyncClient, listing: NormalizedListing) -> NormalizedListing:
        """Hook for adapters to fill fields missing from the feed. Called only for listings about to be stored."""
        return listing

    @abstractmethod
    def _build_queries(self, term: str, locations: list[str], remote_preference: str) -> list[SearchQuery]:
        raise NotImplementedError

    async def fetch(self, client: httpx.AsyncClient, query: SearchQuery) -> list[NormalizedListing]:
        try:
            response = await client.get(query.url, headers={"User-Agent": "job-search-collector/0.1"})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SourceFetchError(f"{self.name} RSS request failed: {exc.__class__.__name__}") from exc
        return [self._normalise(item) for item in parse_rss_items(response.content)]

    def _normalise(self, payload: dict[str, Any]) -> NormalizedListing:
        raw_title = _item_value(payload, "title") or "Untitled vacancy"
        title, company_name, location = _split_title_company(raw_title)
        url = _item_value(payload, "link", "guid")
        if not url:
            raise SourceFetchError("RSS item has no listing URL")
        canonical_url = canonicalize_url(url)
        external_id = self._external_id(canonical_url)
        description_html = _item_value(payload, "encoded", "description")
        description = clean_html(description_html)
        detection_text = f"{raw_title} {description or ''}"
        return NormalizedListing(
            external_id=external_id,
            title=title,
            company_name=company_name,
            description=description,
            url=url,
            canonical_url=canonical_url,
            published_at=parse_date(_item_value(payload, "pubDate", "published")),
            location=location,
            remote_type=_detect_remote_type(detection_text),
            seniority=_detect_seniority(detection_text),
            raw_payload=payload,
        )

    def _external_id(self, canonical_url: str) -> str:
        match = re.search(r"/(?:vacancies|jobs)/(\d+)(?:[-/]|$)", canonical_url)
        if match:
            return match.group(1)
        return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


class DouRssAdapter(RssSourceAdapter):
    name = "dou"
    base_url = "https://jobs.dou.ua/vacancies/feeds/"

    def _build_queries(self, term: str, locations: list[str], remote_preference: str) -> list[SearchQuery]:
        config = load_search_categories()["dou"]
        remote = bool(config.get("remote"))
        unsupported = ["location"] if locations else []
        if remote_preference != "any" and not remote:
            unsupported.append("remote_preference")
        queries: list[SearchQuery] = []
        for raw_category in config["categories"]:
            category = raw_category.replace("+", " ")  # tolerate URL-style "Front+End"; urlencode re-adds the "+"
            url = f"{self.base_url}?{urlencode({'search': term, 'category': category})}"
            if remote:
                url += "&remote"  # DOU expects a bare flag parameter.
            queries.append(SearchQuery(
                f"{term} / {category}", locations[0] if locations else None, remote_preference, url, tuple(unsupported),
            ))
        return queries


_JSON_LD_RE = re.compile(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)


def extract_hiring_organization(page_html: str) -> str | None:
    """Return the company name from a vacancy page's schema.org JobPosting JSON-LD, if present."""
    for block in _JSON_LD_RE.findall(page_html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for node in data if isinstance(data, list) else [data]:
            organization = node.get("hiringOrganization") if isinstance(node, dict) else None
            name = organization.get("name") if isinstance(organization, dict) else None
            if isinstance(name, str) and name.strip():
                return name.strip()
    return None


class DjinniRssAdapter(RssSourceAdapter):
    name = "djinni"
    base_url = "https://djinni.co/jobs/rss/"

    async def enrich(self, client: httpx.AsyncClient, listing: NormalizedListing) -> NormalizedListing:
        """The Djinni feed has no company field; read it from the vacancy page. Failures keep the listing as is."""
        if listing.company_name:
            return listing
        try:
            response = await client.get(listing.url, headers={"User-Agent": "Mozilla/5.0 (compatible; job-search-collector/0.1)"})
            response.raise_for_status()
        except httpx.HTTPError:
            return listing
        company = extract_hiring_organization(response.text)
        return replace(listing, company_name=company) if company else listing

    def _build_queries(self, term: str, locations: list[str], remote_preference: str) -> list[SearchQuery]:
        groups: dict[str, list[str]] = load_search_categories()["djinni"]["primary_keywords"]
        unsupported = ["location"] if locations else []
        if remote_preference != "any":
            unsupported.append("remote_preference")
        queries: list[SearchQuery] = []
        for group, keywords in groups.items():
            # primary_keyword is a repeatable key; keywords inside a group are alternatives.
            params = [("keywords", term)] + [("primary_keyword", keyword) for keyword in keywords]
            url = f"{self.base_url}?{urlencode(params)}"
            queries.append(SearchQuery(
                f"{term} / {group}", locations[0] if locations else None, remote_preference, url, tuple(unsupported),
            ))
        return queries

