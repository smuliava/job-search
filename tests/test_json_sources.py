from uuid import uuid4

import httpx
import pytest

from app.domain import CandidateProfile
from app.json_sources import (
    JobicyAdapter, RemoteOkAdapter, anchor_aliases, is_geo_eligible, jobicy_tag, matches_anchors,
)
from app.sources import SourceFetchError

CANDIDATE = CandidateProfile(uuid4(), None, None, "remote", {})

REMOTEOK = [
    {"legal": "terms", "last_updated": 1},
    {"id": "1", "position": "Senior Frontend Engineer", "company": "Acme", "location": "", "tags": ["react", "senior"],
     "description": "<p>Build <b>UI</b></p>", "url": "https://remoteok.com/remote-jobs/1", "date": "2026-11-30T10:00:00+00:00"},
    {"id": 2, "position": "Junior React Developer", "tags": ["react"], "location": "Worldwide"},
    {"id": 3, "position": "Backend Engineer", "tags": ["python"], "location": "Worldwide"},
    {"id": 4, "position": "Angular Developer", "tags": [], "location": "USA Only"},
    {"id": 5, "position": "Node Engineer", "tags": ["nodejs"], "location": "Europe or USA"},
]


def test_anchor_aliases_and_matching() -> None:
    assert anchor_aliases("Node.js") == {"node.js", "nodejs", "node"}
    assert anchor_aliases("React") == {"react", "reactjs"}
    assert jobicy_tag("Node.js") == "nodejs"
    assert matches_anchors([], "Senior Angular Developer", ["angular"])
    assert not matches_anchors([], "Reactive Programmer", ["react"])


def test_geo_filter() -> None:
    assert all(is_geo_eligible(value) for value in (None, "", "Worldwide", "Anywhere", "EMEA", "Europe or USA", "Germany"))
    assert not any(is_geo_eligible(value) for value in ("USA Only", "LATAM", "Canada", "APAC"))


@pytest.mark.asyncio
async def test_remoteok_slices_metadata_and_filters_locally() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=REMOTEOK)

    query = RemoteOkAdapter().build_queries(CANDIDATE, ["react", "Angular", "node.js"])[0]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        listings = await RemoteOkAdapter().fetch(client, query)

    assert len(seen) == 1 and seen[0].headers["User-Agent"] == "JobSearchAggregator/1.0"
    assert [item.external_id for item in listings] == ["1", "5"]
    first = listings[0]
    assert (first.location, first.description, first.seniority, first.remote_type) == ("Worldwide", "Build UI", "senior", "remote")
    assert first.published_at is not None and first.published_at.year == 2026


@pytest.mark.asyncio
async def test_jobicy_builds_query_per_anchor_and_normalises() -> None:
    payload = {"jobs": [
        {"id": 10, "url": "https://jobicy.com/jobs/10-x", "jobTitle": "Lead Node Engineer", "companyName": "Beta",
         "jobIndustry": ["Engineering"], "jobLevel": "Senior", "jobGeo": "Anywhere", "jobDescription": "<ul><li>Node</li></ul>",
         "pubDate": "2026-11-30 09:00:00"},
        {"id": 11, "url": "https://jobicy.com/jobs/11-x", "jobTitle": "Node Dev", "jobGeo": "USA Only", "jobDescription": "x"},
        {"id": 12, "url": "https://jobicy.com/jobs/12-x", "jobTitle": "Intern Node", "jobGeo": "Anywhere", "jobDescription": "x"},
    ]}
    queries = JobicyAdapter().build_queries(CANDIDATE, ["Node.js", "ab"])
    assert [q.url for q in queries] == ["https://jobicy.com/api/v2/remote-jobs?industry=engineering&count=50&tag=nodejs"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))) as client:
        listings = await JobicyAdapter().fetch(client, queries[0])

    assert [item.external_id for item in listings] == ["10"]
    item = listings[0]
    assert (item.company_name, item.location, item.description, item.seniority) == ("Beta", "Anywhere", "- Node", "senior")
    assert item.raw_payload["tags"] == ["Engineering", "Senior"]


@pytest.mark.asyncio
async def test_invalid_json_raises_source_error() -> None:
    query = RemoteOkAdapter().build_queries(CANDIDATE, ["react"])[0]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"nope"))) as client:
        with pytest.raises(SourceFetchError, match="invalid JSON"):
            await RemoteOkAdapter().fetch(client, query)
