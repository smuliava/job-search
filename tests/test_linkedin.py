from __future__ import annotations

import logging
from uuid import uuid4

import httpx
import pytest

from app.linkedin import (
    GuestJobFetcher, JobPosting, LinkedInFetchError, LinkedInWorker, MailMessage, extract_job_references,
    parse_guest_job_page,
)

ALERT_HTML = """
<html><body>
<a href="https://www.linkedin.com/comm/jobs/view/111?trackingId=x&amp;refId=y">Python Developer</a>
<a href="https://www.linkedin.com/comm/jobs/view/111?trk=other"><img src="a.png"></a>
<a href="https://linkedin.com/jobs/view/222/">Backend Engineer</a>
<a href="https://www.linkedin.com/jobs/view/senior-dev-at-acme-333">Senior Dev</a>
<a href="https://www.linkedin.com/comm/jobs/search?x=1">More jobs</a>
<a href="https://example.com/jobs/view/999">Other</a>
</body></html>
"""

GUEST_HTML = """
<h2 class="top-card-layout__title">Python Developer</h2>
<a class="topcard__org-name-link">Acme</a>
<span class="topcard__flavor topcard__flavor--bubble">Kyiv, Ukraine</span>
<div class="show-more-less-html__markup"><p>We need Python.</p><ul><li>FastAPI</li></ul></div>
"""


def test_extract_job_references_dedupes_and_ignores_other_links() -> None:
    refs = extract_job_references(ALERT_HTML)
    assert [ref.job_id for ref in refs] == ["111", "222", "333"]
    assert refs[0].email_title == "Python Developer"


def test_parse_guest_job_page() -> None:
    posting = parse_guest_job_page(GUEST_HTML)
    assert posting.title == "Python Developer"
    assert posting.company == "Acme"
    assert posting.location == "Kyiv, Ukraine"
    assert posting.description == "We need Python.\n- FastAPI"


class FakeMailbox:
    def __init__(self, messages: list[MailMessage]) -> None:
        self.messages = messages
        self.seen: list[str] = []

    def fetch_unseen(self) -> list[MailMessage]:
        return self.messages

    def mark_seen(self, uids: list[str]) -> None:
        self.seen.extend(uids)


class FakeRepository:
    def __init__(self, known: set[str]) -> None:
        self.known = known
        self.persisted: list[str] = []

    async def ensure_source(self, name: str, base_url: str, source_type: str = "rss"):
        assert (name, source_type) == ("linkedin", "email")
        return uuid4()

    async def create_run(self, source_id, metadata):
        return uuid4()

    async def listing_exists(self, source_id, external_id: str) -> bool:
        return external_id in self.known

    async def persist_listing(self, source_id, run_id, listing) -> str:
        assert listing.url == f"https://www.linkedin.com/jobs/view/{listing.external_id}/"
        self.persisted.append(listing.external_id)
        return "created"

    async def finish_run(self, run_id, status, counts, error_message, metadata) -> None:
        self.status = status


class FakeSession:
    def __init__(self, repository: FakeRepository) -> None:
        self.repository = repository

    def __call__(self) -> "FakeSession":
        return self

    async def __aenter__(self) -> FakeRepository:
        return self.repository

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeFetcher:
    def __init__(self, outcomes: dict) -> None:
        self.outcomes = outcomes
        self.requested: list[str] = []

    async def fetch_all(self, job_ids: list[str]) -> dict:
        self.requested = list(job_ids)
        return {job_id: self.outcomes[job_id] for job_id in job_ids}


@pytest.mark.asyncio
async def test_worker_dedupes_persists_and_marks_seen() -> None:
    posting = JobPosting("Python Developer", "Acme", "Kyiv", "We need Python.")
    mailbox = FakeMailbox([MailMessage("1", ALERT_HTML)])
    repository = FakeRepository(known={"222"})
    fetcher = FakeFetcher({"111": posting, "333": posting})
    notified: list[int] = []

    async def on_new(count: int) -> None:
        notified.append(count)

    worker = LinkedInWorker(mailbox, FakeSession(repository), fetcher, logging.getLogger("test"), on_new)
    result = await worker.run_once()

    assert fetcher.requested == ["111", "333"]
    assert repository.persisted == ["111", "333"]
    assert (result.counts.duplicates, result.counts.created) == (1, 2)
    assert mailbox.seen == ["1"]
    assert notified == [2]


@pytest.mark.asyncio
async def test_worker_leaves_email_unseen_on_transient_failure() -> None:
    mailbox = FakeMailbox([MailMessage("1", ALERT_HTML)])
    repository = FakeRepository(known={"222"})
    posting = JobPosting("T", "C", None, "desc")
    fetcher = FakeFetcher({"111": LinkedInFetchError("unexpected status 429"), "333": posting})
    worker = LinkedInWorker(mailbox, FakeSession(repository), fetcher, logging.getLogger("test"))
    result = await worker.run_once()

    assert repository.persisted == ["333"]
    assert result.counts.failed == 1
    assert mailbox.seen == []


@pytest.mark.asyncio
async def test_guest_fetcher_uses_browser_agent_and_jitter() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/2"):
            return httpx.Response(404)
        if request.url.path.endswith("/3"):
            return httpx.Response(429)
        return httpx.Response(200, text=GUEST_HTML)

    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    fetcher = GuestJobFetcher(lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)), sleep=fake_sleep)
    results = await fetcher.fetch_all(["1", "2", "3"])

    assert str(requests[0].url) == "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/1"
    assert "Mozilla/5.0" in requests[0].headers["user-agent"]
    assert results["1"].description == "We need Python.\n- FastAPI"
    assert results["2"] is None
    assert isinstance(results["3"], LinkedInFetchError)
    assert len(delays) == 2 and all(3.0 <= delay <= 5.0 for delay in delays)


@pytest.mark.asyncio
async def test_worker_log_fields_do_not_collide_with_logrecord_attributes(caplog) -> None:
    posting = JobPosting('Python Developer', 'Acme', 'Kyiv', 'We need Python.')
    mailbox = FakeMailbox([MailMessage('1', ALERT_HTML)])
    fetcher = FakeFetcher({'111': posting, '222': posting, '333': LinkedInFetchError('boom')})
    worker = LinkedInWorker(mailbox, FakeSession(FakeRepository(known=set())), fetcher, logging.getLogger('job_search'), None)
    logger = logging.getLogger('job_search')  # May have propagate=False once the app is imported, so attach the handler directly.
    logger.addHandler(caplog.handler)
    previous = logger.level
    logger.setLevel(logging.INFO)
    try:
        await worker.run_once()
    finally:
        logger.removeHandler(caplog.handler)
        logger.setLevel(previous)
    assert 'linkedin_run_finished' in [record.getMessage() for record in caplog.records]

