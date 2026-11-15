from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import random
import re
import time
from dataclasses import dataclass, field
from email import policy
from typing import Awaitable, Callable
from uuid import uuid4

import httpx
from bs4 import BeautifulSoup

from app.domain import NormalizedListing
from app.models import CollectionCounts
from app.sources import _detect_remote_type, _detect_seniority, clean_html

LINKEDIN_SOURCE = "linkedin"
LINKEDIN_BASE_URL = "https://www.linkedin.com/jobs/"
GUEST_JOB_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_JOB_LINK_RE = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#]*?-)?(\d+)", re.IGNORECASE)


class LinkedInFetchError(RuntimeError):
    """Transient failure (network, rate limit, 5xx) while fetching a guest job page; worth retrying later."""


@dataclass(frozen=True, slots=True)
class JobReference:
    job_id: str
    email_title: str | None


@dataclass(frozen=True, slots=True)
class MailMessage:
    uid: str
    html: str


@dataclass(frozen=True, slots=True)
class JobPosting:
    title: str | None
    company: str | None
    location: str | None
    description: str | None


def canonical_job_url(job_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{job_id}/"


def extract_job_references(html: str) -> list[JobReference]:
    """Return unique LinkedIn job ids (in order of appearance) from the anchors of an alert email body."""
    found: dict[str, str | None] = {}
    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        match = _JOB_LINK_RE.search(anchor["href"])
        if not match:
            continue
        text = " ".join(anchor.get_text(" ", strip=True).split()) or None
        job_id = match.group(1)
        if job_id not in found or (found[job_id] is None and text):
            found[job_id] = text
    return [JobReference(job_id, title) for job_id, title in found.items()]


def _text(node: object) -> str | None:
    value = " ".join(node.get_text(" ", strip=True).split()) if node is not None else ""  # type: ignore[attr-defined]
    return value or None


def parse_guest_job_page(page_html: str) -> JobPosting:
    soup = BeautifulSoup(page_html, "html.parser")
    markup = soup.select_one("div.show-more-less-html__markup")
    return JobPosting(
        title=_text(soup.select_one(".top-card-layout__title, .topcard__title")),
        company=_text(soup.select_one("a.topcard__org-name-link, .topcard__flavor a, .topcard__flavor")),
        location=_text(soup.select_one("span.topcard__flavor--bubble")),
        description=clean_html(str(markup)) if markup is not None else None,
    )


def _quiet_logout(connection: imaplib.IMAP4_SSL) -> None:
    try:
        connection.logout()
    except Exception:
        pass


class ImapMailbox:
    """Blocking IMAP access (imaplib). Call from a worker thread. Each call opens its own short connection."""

    def __init__(self, host: str, port: int, user: str, password: str, folder: str, logger: logging.Logger | None = None) -> None:
        self.host, self.port, self.user, self.password, self.folder = host, port, user, password, folder
        self.logger = logger or logging.getLogger("job_search")

    def _connect(self) -> imaplib.IMAP4_SSL:
        started = time.perf_counter()
        self.logger.info("linkedin_imap_connecting", extra={"host": self.host, "port": self.port, "user": self.user, "folder": self.folder})
        connection = imaplib.IMAP4_SSL(self.host, self.port)
        try:
            connection.login(self.user, self.password)
            status, data = connection.select(f'"{self.folder}"')
            if status != "OK":
                raise imaplib.IMAP4.error(f"Cannot open IMAP folder {self.folder!r}")
        except Exception as exc:
            self.logger.error("linkedin_imap_connect_failed", extra={
                "host": self.host, "folder": self.folder, "error_type": exc.__class__.__name__, "error": str(exc),
                "duration_ms": round((time.perf_counter() - started) * 1000),
            })
            _quiet_logout(connection)
            raise
        self.logger.info("linkedin_imap_connected", extra={
            "folder": self.folder, "messages_in_folder": data[0].decode() if data and data[0] else None,
            "duration_ms": round((time.perf_counter() - started) * 1000),
        })
        return connection

    def fetch_unseen(self) -> list[MailMessage]:
        connection = self._connect()
        try:
            status, data = connection.uid("SEARCH", None, "UNSEEN")
            if status != "OK":
                raise imaplib.IMAP4.error("IMAP UNSEEN search failed")
            uids = (data[0] or b"").decode().split()
            self.logger.info("linkedin_imap_unseen_found", extra={"count": len(uids), "uids": uids})
            messages: list[MailMessage] = []
            for uid in uids:
                # BODY.PEEK keeps the message unread until the worker confirms it was handled.
                status, parts = connection.uid("FETCH", uid, "(BODY.PEEK[])")
                raw = next((part[1] for part in parts if isinstance(part, tuple)), None) if status == "OK" else None
                if raw is None:
                    self.logger.warning("linkedin_email_fetch_failed", extra={"uid": uid, "imap_status": status})
                    continue
                message = email.message_from_bytes(raw, policy=policy.default)
                body = message.get_body(preferencelist=("html",))
                if body is None:
                    self.logger.warning("linkedin_email_no_html_body", extra={"uid": uid, "subject": str(message["subject"])})
                    continue
                content = body.get_content()
                self.logger.info("linkedin_email_fetched", extra={
                    "uid": uid, "subject": str(message["subject"]), "date": str(message["date"]), "html_chars": len(content),
                })
                messages.append(MailMessage(uid, content))
            return messages
        finally:
            _quiet_logout(connection)

    def mark_seen(self, uids: list[str]) -> None:
        if not uids:
            return
        connection = self._connect()
        try:
            for uid in uids:
                status, _ = connection.uid("STORE", uid, "+FLAGS", r"(\Seen)")
                event = "linkedin_email_marked_seen" if status == "OK" else "linkedin_email_mark_seen_failed"
                self.logger.info(event, extra={"uid": uid, "imap_status": status})
        finally:
            _quiet_logout(connection)


class GuestJobFetcher:
    """Phase B HTTP client: unauthenticated guest endpoint, browser User-Agent, polite 3-5 s jitter between requests."""

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient], min_delay: float = 8.0, max_delay: float = 35.0,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, logger: logging.Logger | None = None) -> None:
        self.client_factory = client_factory
        self.min_delay, self.max_delay, self.sleep = min_delay, max_delay, sleep
        self.logger = logger or logging.getLogger("job_search")

    async def fetch_all(self, job_ids: list[str]) -> dict[str, JobPosting | None | LinkedInFetchError]:
        """Fetch sequentially. Value is a posting, None when the job is gone (404/410), or the transient error."""
        results: dict[str, JobPosting | None | LinkedInFetchError] = {}
        self.logger.info("linkedin_fetch_batch_started", extra={"count": len(job_ids), "job_ids": job_ids})
        async with self.client_factory() as client:
            for index, job_id in enumerate(job_ids):
                if index:
                    delay = random.uniform(self.min_delay, self.max_delay)
                    self.logger.info("linkedin_fetch_delay", extra={"job_id": job_id, "delay_s": round(delay, 2)})
                    await self.sleep(delay)
                try:
                    results[job_id] = await self._fetch(client, job_id, f"{index + 1}/{len(job_ids)}")
                except LinkedInFetchError as exc:
                    results[job_id] = exc
        return results

    async def _fetch(self, client: httpx.AsyncClient, job_id: str, position: str) -> JobPosting | None:
        url = GUEST_JOB_URL.format(job_id=job_id)
        started = time.perf_counter()
        context = {"job_id": job_id, "position": position, "method": "GET", "url": url, "user_agent": BROWSER_USER_AGENT}
        self.logger.info("linkedin_fetch_request", extra=context)
        try:
            response = await client.get(url, headers={"User-Agent": BROWSER_USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
        except httpx.HTTPError as exc:
            self.logger.warning("linkedin_fetch_request_failed", extra={**context, "error_type": exc.__class__.__name__, "duration_ms": round((time.perf_counter() - started) * 1000)})
            raise LinkedInFetchError(f"request failed: {exc.__class__.__name__}") from exc
        response_info = {**context, "status_code": response.status_code, "response_chars": len(response.text), "duration_ms": round((time.perf_counter() - started) * 1000)}
        if response.status_code in (404, 410):
            self.logger.warning("linkedin_fetch_job_gone", extra=response_info)
            return None
        if response.status_code != 200:
            self.logger.warning("linkedin_fetch_bad_status", extra={**response_info, "retry_after": response.headers.get("retry-after")})
            raise LinkedInFetchError(f"unexpected status {response.status_code}")
        posting = parse_guest_job_page(response.text)
        if posting.description is None:
            self.logger.warning("linkedin_fetch_no_description", extra=response_info)
            raise LinkedInFetchError("job description block not found")
        self.logger.info("linkedin_fetch_parsed", extra={
            **response_info, "title": posting.title, "company": posting.company, "location": posting.location,
            "description_chars": len(posting.description),
        })
        return posting


@dataclass(slots=True)
class LinkedInRunResult:
    emails: int = 0
    emails_marked_seen: int = 0
    new_listings: int = 0
    counts: CollectionCounts = field(default_factory=CollectionCounts)


def _to_listing(job_id: str, reference: JobReference, posting: JobPosting) -> NormalizedListing:
    url = canonical_job_url(job_id)
    title = posting.title or reference.email_title or "Untitled vacancy"
    detection_text = f"{title} {posting.location or ''} {posting.description or ''}"
    return NormalizedListing(
        external_id=job_id, title=title, company_name=posting.company, description=posting.description,
        url=url, canonical_url=url, published_at=None, location=posting.location,
        remote_type=_detect_remote_type(detection_text), seniority=_detect_seniority(detection_text),
        raw_payload={"origin": "linkedin_email_alert", "job_id": job_id, "email_title": reference.email_title},
    )



class LinkedInWorker:
    """Phase A (IMAP alert emails -> job ids, dedup) followed by Phase B (guest page -> full description -> stored)."""

    def __init__(
        self, mailbox: ImapMailbox, repository_factory: Callable[[], object], fetcher: GuestJobFetcher,
        logger: logging.Logger, on_new_listings: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.mailbox = mailbox
        self.repository_factory = repository_factory
        self.fetcher = fetcher
        self.logger = logger
        self.on_new_listings = on_new_listings  # Hook for the pre-filter / Ollama scoring / notification pipeline.
        self._lock = asyncio.Lock()

    async def run_once(self) -> LinkedInRunResult:
        if self._lock.locked():
            raise RuntimeError("A LinkedIn run is already in progress")
        async with self._lock:
            result = LinkedInRunResult()
            correlation_id = uuid4()
            run_started = time.perf_counter()
            self.logger.info("linkedin_run_started", extra={"correlation_id": correlation_id})
            messages = await asyncio.to_thread(self.mailbox.fetch_unseen)
            result.emails = len(messages)
            if not messages:
                self.logger.info("linkedin_run_idle", extra={"correlation_id": correlation_id, "duration_ms": round((time.perf_counter() - run_started) * 1000)})
                return result
            references: dict[str, JobReference] = {}
            per_email: dict[str, list[str]] = {}
            for message in messages:
                refs = extract_job_references(message.html)
                per_email[message.uid] = [ref.job_id for ref in refs]
                self.logger.info("linkedin_email_parsed", extra={
                    "correlation_id": correlation_id, "uid": message.uid, "jobs_found": len(refs),
                    "jobs": [{"job_id": ref.job_id, "email_title": ref.email_title} for ref in refs],
                })
                for ref in refs:
                    if ref.job_id not in references or (references[ref.job_id].email_title is None and ref.email_title):
                        references[ref.job_id] = ref
            resolved: set[str] = set()  # Job ids that are stored, already known, or permanently gone.
            async with self.repository_factory() as repository:
                await self._process(repository, references, resolved, result, correlation_id, len(messages))
            # Only emails whose jobs were all handled are marked \Seen, so a transient failure is retried next poll.
            done = [uid for uid, ids in per_email.items() if all(job_id in resolved for job_id in ids)]
            retry = [uid for uid in per_email if uid not in done]
            if retry:
                self.logger.warning("linkedin_emails_left_unseen", extra={"correlation_id": correlation_id, "uids": retry})
            await asyncio.to_thread(self.mailbox.mark_seen, done)
            result.emails_marked_seen = len(done)
            self.logger.info("linkedin_run_finished", extra={
                "correlation_id": correlation_id, "emails": result.emails, "emails_marked_seen": len(done), "jobs": result.counts.found,
                "jobs_created": result.counts.created, "duplicates": result.counts.duplicates, "failed": result.counts.failed,
                "duration_ms": round((time.perf_counter() - run_started) * 1000),
            })
            if result.new_listings and self.on_new_listings:
                self.logger.info("linkedin_pipeline_started", extra={"correlation_id": correlation_id, "new_listings": result.new_listings})
                try:
                    await self.on_new_listings(result.new_listings)
                    self.logger.info("linkedin_pipeline_finished", extra={"correlation_id": correlation_id, "new_listings": result.new_listings})
                except Exception as exc:
                    self.logger.warning("linkedin_pipeline_failed", extra={"correlation_id": correlation_id, "error_type": exc.__class__.__name__, "error": str(exc)})
            return result

    async def _process(self, repository: object, references: dict[str, JobReference], resolved: set[str],
                       result: LinkedInRunResult, correlation_id: object, email_count: int) -> None:
        source_id = await repository.ensure_source(LINKEDIN_SOURCE, LINKEDIN_BASE_URL, "email")
        run_id = await repository.create_run(source_id, {"correlation_id": str(correlation_id), "emails": email_count})
        result.counts.found = len(references)
        self.logger.info("linkedin_collection_run_created", extra={"correlation_id": correlation_id, "source_id": source_id, "collection_run_id": run_id, "unique_jobs": len(references)})
        new_ids: list[str] = []
        for job_id in references:
            if await repository.listing_exists(source_id, job_id):
                result.counts.duplicates += 1
                resolved.add(job_id)
                self.logger.info("linkedin_job_duplicate", extra={"correlation_id": correlation_id, "job_id": job_id})
            else:
                new_ids.append(job_id)
                self.logger.info("linkedin_job_new", extra={"correlation_id": correlation_id, "job_id": job_id, "email_title": references[job_id].email_title})
        errors: list[str] = []
        fetched = await self.fetcher.fetch_all(new_ids) if new_ids else {}
        for job_id, outcome in fetched.items():
            if isinstance(outcome, LinkedInFetchError):
                result.counts.failed += 1
                errors.append(f"{job_id}: {outcome}")
                self.logger.warning("linkedin_fetch_failed", extra={"correlation_id": correlation_id, "job_id": job_id, "error": str(outcome)})
                continue
            if outcome is None:
                result.counts.failed += 1
                resolved.add(job_id)  # Removed posting: retrying will never help.
                errors.append(f"{job_id}: job no longer available")
                self.logger.warning("linkedin_job_unavailable", extra={"correlation_id": correlation_id, "job_id": job_id})
                continue
            listing = _to_listing(job_id, references[job_id], outcome)
            try:
                persisted = await repository.persist_listing(source_id, run_id, listing)
            except Exception as exc:  # Keep processing the other jobs of the batch.
                result.counts.failed += 1
                errors.append(f"{job_id}: persistence failed: {exc.__class__.__name__}")
                self.logger.error("linkedin_job_persist_failed", extra={"correlation_id": correlation_id, "job_id": job_id, "error_type": exc.__class__.__name__, "error": str(exc)})
                continue
            self.logger.info("linkedin_job_persisted", extra={
                "correlation_id": correlation_id, "job_id": job_id, "outcome": persisted, "title": listing.title,
                "company": listing.company_name, "location": listing.location, "remote_type": listing.remote_type,
                "seniority": listing.seniority, "description_chars": len(listing.description or ""), "url": listing.url,
            })
            result.counts.created += 1
            result.new_listings += 1
            resolved.add(job_id)
        status = "completed" if not errors else "partial" if result.counts.created or result.counts.duplicates else "failed"
        await repository.finish_run(
            run_id, status, result.counts, "; ".join(errors) or None,
            {"correlation_id": str(correlation_id), "emails": email_count, "duplicates": result.counts.duplicates},
        )


async def run_forever(worker: LinkedInWorker, interval_seconds: float, logger: logging.Logger) -> None:
    """Poll loop for the app lifespan. Errors are logged and never stop the loop."""
    logger.info("linkedin_poller_started", extra={"interval_seconds": interval_seconds})
    while True:
        try:
            await worker.run_once()
        except asyncio.CancelledError:
            logger.info("linkedin_poller_stopped")
            raise
        except Exception as exc:
            logger.error("linkedin_run_failed", exc_info=True, extra={"error_type": exc.__class__.__name__, "error": str(exc)})
        logger.info("linkedin_next_poll", extra={"in_seconds": interval_seconds})
        await asyncio.sleep(interval_seconds)

