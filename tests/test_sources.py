import asyncio
from uuid import uuid4

import httpx
import pytest

from app.domain import CandidateProfile, NormalizedListing
from app.sources import DjinniRssAdapter, DouRssAdapter, SourceFetchError, clean_html, parse_rss_items


RSS = b'''<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>
<title>Senior Python Developer \xd0\xb2 Example Corp</title>
<link>https://jobs.dou.ua/companies/example/vacancies/12345/?utm_source=rss</link>
<guid>https://jobs.dou.ua/companies/example/vacancies/12345/</guid>
<pubDate>Wed, 11 Nov 2026 10:00:00 +0000</pubDate>
<content:encoded><![CDATA[<p>Remote role with <strong>Python</strong>.</p>]]></content:encoded>
</item></channel></rss>'''


def test_parser_preserves_item_fields_and_html_is_cleaned() -> None:
    items = parse_rss_items(RSS)

    assert len(items) == 1
    assert items[0]["encoded"] == "<p>Remote role with <strong>Python</strong>.</p>"
    assert clean_html(items[0]["encoded"]) == "Remote role with Python."


@pytest.mark.asyncio
async def test_dou_adapter_normalises_rss_listing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["search"] == "Python Developer"
        assert "remote" in request.url.params
        return httpx.Response(200, content=RSS)

    candidate = CandidateProfile(uuid4(), None, "Kyiv", "remote", {"target_roles": ["Python Developer"]})
    query = DouRssAdapter().build_queries(candidate)[0]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        listings = await DouRssAdapter().fetch(client, query)

    assert len(listings) == 1
    listing = listings[0]
    assert listing.external_id == "12345"
    assert listing.title == "Senior Python Developer"
    assert listing.company_name == "Example Corp"
    assert listing.description == "Remote role with Python."
    assert listing.canonical_url == "https://jobs.dou.ua/companies/example/vacancies/12345"
    assert listing.remote_type == "remote"
    assert listing.seniority == "senior"


def test_adapters_report_filters_not_supported_by_rss_endpoints() -> None:
    candidate = CandidateProfile(uuid4(), None, "Kyiv", "remote", {"target_roles": ["Python Developer"]})

    dou_query = DouRssAdapter().build_queries(candidate)[0]
    djinni_query = DjinniRssAdapter().build_queries(candidate)[0]

    assert dou_query.unsupported_preferences == ("location",)  # remote is applied via the &remote flag
    assert djinni_query.unsupported_preferences == ("location", "remote_preference")


def test_dou_title_is_split_into_role_company_and_location() -> None:
    adapter = DouRssAdapter()

    one = adapter._normalise({"title": "Middle Back-end Engineer в BINTIME, віддалено", "link": "https://jobs.dou.ua/companies/bintime/vacancies/379683/?utm_source=jobsrss"})
    many = adapter._normalise({"title": "Product Engineer (Backend) — Dressly в SKELAR, Київ, Львів, Варшава (Польща), віддалено", "link": "https://jobs.dou.ua/companies/skelar/vacancies/379654/?utm_source=jobsrss"})

    assert (one.title, one.company_name, one.location, one.remote_type) == ("Middle Back-end Engineer", "BINTIME", None, "remote")
    assert (many.company_name, many.location) == ("SKELAR", "Київ, Львів, Варшава (Польща)")


def test_clean_html_keeps_structure_and_drops_apply_link() -> None:
    html_text = (
        "<p><strong>Requirements</strong></p><ul><li>Node.js and <strong>TypeScript.</strong></li><li>AWS</li></ul>"
        '<div><a href="https://jobs.dou.ua/companies/x/vacancies/1/#reply-btn-id">Відгукнутись на вакансію</a></div>'
    )

    assert clean_html(html_text) == "Requirements\n- Node.js and TypeScript.\n- AWS"


def test_queries_are_built_per_skill_and_deduplicated() -> None:
    candidate = CandidateProfile(uuid4(), "Some long headline", None, "any", {})

    dou = DouRssAdapter().build_queries(candidate, ["python", "Node.js", "PYTHON"])
    djinni = DjinniRssAdapter().build_queries(candidate, ["python", "node.js"])

    assert [q.role for q in dou] == [
        "python / Front End", "python / Node.js", "python / Java",
        "Node.js / Front End", "Node.js / Node.js", "Node.js / Java",
    ]
    assert len(djinni) == 6  # 2 skills x 3 Djinni groups


def test_dou_queries_are_limited_by_category_and_remote_flag() -> None:
    candidate = CandidateProfile(uuid4(), None, None, "any", {})

    urls = [q.url for q in DouRssAdapter().build_queries(candidate, ["react"])]

    assert urls == [
        "https://jobs.dou.ua/vacancies/feeds/?search=react&category=Front+End&remote",
        "https://jobs.dou.ua/vacancies/feeds/?search=react&category=Node.js&remote",
        "https://jobs.dou.ua/vacancies/feeds/?search=react&category=Java&remote",
    ]


def test_djinni_queries_are_limited_by_primary_keyword_groups() -> None:
    candidate = CandidateProfile(uuid4(), None, None, "any", {})

    urls = [q.url for q in DjinniRssAdapter().build_queries(candidate, ["react"])]

    assert urls[0] == (
        "https://djinni.co/jobs/rss/?keywords=react&primary_keyword=JavaScript&primary_keyword=Angular"
        "&primary_keyword=React&primary_keyword=Node.js&primary_keyword=Fullstack&primary_keyword=TypeScript"
    )
    assert urls[1] == "https://djinni.co/jobs/rss/?keywords=react&primary_keyword=Java"
    assert urls[2] == "https://djinni.co/jobs/rss/?keywords=react&primary_keyword=Architect&primary_keyword=Lead&primary_keyword=CTO"

def test_extract_hiring_organization_reads_json_ld() -> None:
    from app.sources import extract_hiring_organization

    page = '<script type="application/ld+json">{"@type": "JobPosting", "hiringOrganization": {"name": "Wayforpay"}}</script>'

    assert extract_hiring_organization(page) == "Wayforpay"
    assert extract_hiring_organization("<html></html>") is None




def test_queries_fall_back_to_roles_without_skills() -> None:
    candidate = CandidateProfile(uuid4(), None, None, "any", {"target_roles": ["Python Developer"]})

    assert DouRssAdapter().build_queries(candidate, [])[0].role == "Python Developer / Front End"


@pytest.mark.asyncio
async def test_invalid_feed_raises_safe_source_error() -> None:
    candidate = CandidateProfile(uuid4(), None, None, "any", {"target_roles": ["Python"]})
    query = DouRssAdapter().build_queries(candidate)[0]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"not rss"))) as client:
        with pytest.raises(SourceFetchError, match="invalid RSS/XML"):
            await DouRssAdapter().fetch(client, query)

