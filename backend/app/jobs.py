from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlsplit
import uuid

from fastapi import HTTPException

from . import stats
from .analyzers.images import ImageAuditContext, backfill_from_cache
from .antibot import detect_stub
from .audit import ACCESS_BLOCKED_STATUS_CODES, discover_audit_urls, run_pages
from .canonical_resolve import resolve_canonicals
from .config import (
    CRAWL_BASE_SECONDS,
    CRAWL_EXTEND_PROGRESS_WINDOW,
    CRAWL_HARD_PER_PAGE_SECONDS,
    CRAWL_MAX_SECONDS,
    CRAWL_PER_PAGE_SECONDS,
    CRAWL_STALL_TIMEOUT,
    DISCOVERY_TIMEOUT,
    DOMAIN_COOLDOWN_SECONDS,
    IMAGES_SETTLE_SECONDS,
    JOB_TTL_SECONDS,
    MAX_AUDIT_URLS,
    MAX_CONCURRENT_AUDITS,
    MAX_JOBS,
    MAX_QUEUED_AUDITS,
    RATE_LIMIT_AUDITS,
    RATE_LIMIT_WINDOW_SECONDS,
)
from .models import AuditJobStatus, AuditResultsResponse, JobStatus, PageResult
from .security import normalize_public_url


logger = logging.getLogger("uvicorn.error")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# A page whose only outcome was a per-page timeout or an outright connection
# failure is NOT a sign the crawl is making progress - the site never actually
# answered. These are the check_reason values (see
# audit._classify_fetch_failure_reason and audit.analyze_page) that the stall
# watchdog must NOT treat as progress.
_STALL_LIVENESS_FAILURE_REASONS = frozenset({"timeout", "network"})


def crawl_deadline_seconds(num_pages: int) -> float:
    """Wall-clock budget for the page-crawl phase, scaled to the amount of real
    work (number of discovered pages) and capped by a hard maximum.

    This is what makes the up-to-MAX_AUDIT_URLS limit a *real* functional limit
    rather than a formal one: a healthy site whose pages answer in a few seconds
    is given enough time to actually finish all of them, while the hard cap
    bounds how long any single audit can occupy the (single) audit slot, and a
    small pathological site is given only a correspondingly small budget.
    """
    return min(CRAWL_MAX_SECONDS, CRAWL_BASE_SECONDS + CRAWL_PER_PAGE_SECONDS * num_pages)


def crawl_hard_deadline_seconds(num_pages: int) -> float:
    """Upper bound for a crawl that is still making progress after its soft
    deadline (crawl_deadline_seconds) - see CRAWL_HARD_PER_PAGE_SECONDS."""
    return max(
        crawl_deadline_seconds(num_pages),
        min(CRAWL_MAX_SECONDS, CRAWL_BASE_SECONDS + CRAWL_HARD_PER_PAGE_SECONDS * num_pages),
    )


def _format_wait(seconds: int) -> str:
    seconds = max(1, seconds)
    minutes, seconds = divmod(seconds, 60)
    if minutes and seconds:
        return f"{minutes} мин {seconds} сек"
    if minutes:
        return f"{minutes} мин"
    return f"{seconds} сек"


# --- Conservative mid-audit "site started blocking us" heuristic (see
# JobManager._make_on_result below) --------------------------------------
#
# A single 401/403/429 on one page is not evidence the whole site is
# blocking HeadInspect - some pages are legitimately restricted. But a WAF
# or anti-bot system that kicks in mid-crawl typically does so abruptly: a
# long run of normal responses is suddenly followed by a dense, sustained
# run of 401/403/429 responses. We only act on the latter shape:
#   - at least BLOCK_DETECT_MIN_GOOD_BEFORE pages must already have been
#     checked *without* being blocked (proves the site was letting us
#     through, so this isn't just "this site 403s everything"), and
#   - at least BLOCK_DETECT_WINDOW of the most recent results must be
#     401/403/429 at a rate of at least BLOCK_DETECT_RATIO.
BLOCK_DETECT_WINDOW = 12
BLOCK_DETECT_MIN_GOOD_BEFORE = 5
BLOCK_DETECT_RATIO = 0.9
# Reuse audit.py's set rather than maintaining a second copy of the same
# three status codes - they must never silently drift apart.
BLOCK_DETECT_STATUS_CODES = ACCESS_BLOCKED_STATUS_CODES


# --- Domain cooldown (see JobManager._cooldown_site_key / JobManager.create)
#
# Semantics, decided up front so the reasoning lives in one place:
#
# - **Site key**: the lowercased hostname from normalize_public_url() - the
#   same normalization already used to validate every audit URL - and
#   nothing else. Scheme (http/https), explicit default port, path, query
#   string and fragment are all ignored: none of them identify a
#   *different* site to audit, and letting any of them vary the key would
#   make the cooldown trivial to bypass by editing the URL. www/non-www are
#   deliberately kept as *separate* keys: HeadInspect never aliases them
#   from the URL string alone anywhere else in the codebase - the only
#   place it treats them as the same site is discover_audit_urls, and only
#   *after* actually following a same-site redirect on the entry page (see
#   tests/test_www_nonwww.py). Guessing that equivalence here, before any
#   request has been made, would be a new rule invented just for this
#   feature, not the existing one.
# - **Starts at job creation** (i.e. the moment the job is accepted into
#   the queue), not at the start of execution or at completion. The heavy
#   cost this protects against - real HTTP requests hitting the audited
#   site - begins essentially as soon as the job is accepted (queue wait is
#   bounded by MAX_QUEUED_AUDITS/MAX_CONCURRENT_AUDITS and is normally
#   short), and recording it at creation, in the same place and using the
#   same `now` as RATE_LIMIT_AUDITS's per-IP bookkeeping, needs no
#   additional coordination with the background `_run` task.
# - **Kept after `completed` / `completed_partial`** - a real crawl took
#   place. **Lifted after `failed`**: a failed audit gave the user nothing,
#   and keeping the lock only turned every retry into a 429 (see
#   JobManager._release_cooldown_if_failed). Frequent retries are still
#   bounded by the per-IP RATE_LIMIT_AUDITS limit. A URL that fails even
#   basic normalization (see _cooldown_site_key) never arms it at all.


@dataclass
class Job:
    job_id: str
    requested_url: str
    client_ip: str = "unknown"
    source: str | None = None
    status: JobStatus = "queued"
    normalized_url: str | None = None
    robots_url: str | None = None
    robots_found: bool | None = None
    robots_sitemap_urls: list[str] = field(default_factory=list)
    sitemap_urls: list[str] = field(default_factory=list)
    sitemap_issues: list[str] = field(default_factory=list)
    discovered_urls: int = 0
    checked_urls: int = 0
    limited: bool = False
    errors_found: int = 0
    warnings_found: int = 0
    failed_checks: int = 0
    access_blocked_status: int | None = None
    blocked_mid_audit: bool = False
    mid_audit_block_status: int | None = None
    sitemap_declared_unfetched: bool = False
    single_page: bool = False          # F6: only the entered URL, no discovery
    sitemap_not_found: bool = False    # F7: no sitemap anywhere -> start page only
    antibot_stub_suspected: bool = False  # F1: results describe a challenge page
    antibot_stub_signal: str | None = None
    # Task 11: discovered pages the crawl never reached (time limit / stall /
    # mid-audit block), and whether the soft crawl deadline was extended.
    not_checked_urls: list[str] = field(default_factory=list)
    crawl_extended: bool = False
    crawl_stop: str | None = None      # "completed" | "deadline" | "stall"
    created_at: datetime = field(default_factory=utcnow)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    partial_reason: str | None = None
    results: list[PageResult] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Domain-cooldown stamp armed by JobManager.create() for this job (None if
    # the URL did not normalize) - lets a `failed` job lift exactly its own.
    cooldown_key: str | None = None
    cooldown_started: float | None = None


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.audit_slots = asyncio.Semaphore(MAX_CONCURRENT_AUDITS)
        self._cleanup_lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()
        self._rate_attempts: dict[str, deque[float]] = defaultdict(deque)
        # site key (see _cooldown_site_key) -> monotonic time the most
        # recent audit of that site was created.
        self._domain_cooldowns: dict[str, float] = {}

    @staticmethod
    def _cooldown_site_key(requested_url: str) -> str | None:
        """The key domain cooldown is tracked under - see the module-level
        comment above BLOCK_DETECT_STATUS_CODES for the full reasoning.
        Returns None if the URL doesn't even pass basic normalization; such
        a URL is not blocked by cooldown here, it simply fails later, same
        as it already does today once the job actually runs.
        """
        try:
            normalized = normalize_public_url(requested_url)
        except HTTPException:
            return None
        return urlsplit(normalized).hostname

    async def _release_cooldown_if_failed(self, job: Job) -> None:
        """Lift the domain cooldown armed by create() when the job ended
        `failed`. Only the stamp this very job set is removed (a newer one,
        e.g. after the cooldown expired and another audit started, is kept)."""
        if job.status != "failed" or job.cooldown_key is None:
            return
        async with self._create_lock:
            if self._domain_cooldowns.get(job.cooldown_key) == job.cooldown_started:
                self._domain_cooldowns.pop(job.cooldown_key, None)

    async def create(
        self,
        requested_url: str,
        *,
        client_ip: str,
        source: str | None = None,
        single_page: bool = False,
    ) -> Job:
        await self.cleanup()

        async with self._create_lock:
            if len(self.jobs) >= MAX_JOBS:
                # cleanup() just above only evicts while strictly *over*
                # MAX_JOBS (see its MAX_JOBS handling) - sitting exactly
                # *at* the cap is deliberately left alone there, since
                # cleanup() on its own has no reason to assume a new job is
                # about to be added. Here we DO know that, so make room for
                # exactly the one job this call is about to create: evict
                # the single oldest safely-finished job (same criterion as
                # cleanup() - completed_at is not None - so queued/running/
                # discovering are never candidates), if one exists. Only if
                # every one of MAX_JOBS jobs is still active (not reachable
                # today: MAX_QUEUED_AUDITS + MAX_CONCURRENT_AUDITS is far
                # below MAX_JOBS) does this fall through to the 503 below -
                # never unbounded growth, never a crash, never touches an
                # active job.
                oldest_finished = min(
                    (job for job in self.jobs.values() if job.completed_at is not None),
                    key=lambda job: job.completed_at,
                    default=None,
                )
                if oldest_finished is not None:
                    self.jobs.pop(oldest_finished.job_id, None)
                else:
                    logger.warning(
                        "Audit rejected: MAX_JOBS reached (%s/%s), ip=%s, url=%s",
                        len(self.jobs),
                        MAX_JOBS,
                        client_ip,
                        requested_url,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail="Сервис сейчас занят: достигнут предел одновременно хранимых проверок. Попробуйте через несколько минут.",
                        headers={"Retry-After": "60"},
                    )

            queued_count = sum(1 for job in self.jobs.values() if job.status == "queued")
            if queued_count >= MAX_QUEUED_AUDITS:
                logger.warning(
                    "Audit rejected: queue full (%s/%s), ip=%s, url=%s",
                    queued_count,
                    MAX_QUEUED_AUDITS,
                    client_ip,
                    requested_url,
                )
                raise HTTPException(
                    status_code=503,
                    detail="Сервис сейчас занят: очередь проверок заполнена. Попробуйте через несколько минут.",
                    headers={"Retry-After": "60"},
                )

            now = monotonic()
            attempts = self._rate_attempts[client_ip]
            cutoff = now - RATE_LIMIT_WINDOW_SECONDS
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()

            if len(attempts) >= RATE_LIMIT_AUDITS:
                retry_after = max(1, int(attempts[0] + RATE_LIMIT_WINDOW_SECONDS - now + 0.999))
                logger.warning(
                    "Audit rate limited: ip=%s, retry_after=%ss, url=%s",
                    client_ip,
                    retry_after,
                    requested_url,
                )
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"Вы уже запустили {RATE_LIMIT_AUDITS} проверки за последние 2 минуты. "
                        f"Следующую проверку можно запустить через {_format_wait(retry_after)}."
                    ),
                    headers={"Retry-After": str(retry_after)},
                )

            site_key = self._cooldown_site_key(requested_url)
            # F6: a single-page check makes one or two requests, not a site
            # crawl - it is neither blocked by the domain cooldown nor arms
            # it. The per-IP RATE_LIMIT_AUDITS limit above still applies.
            # `stats_site` keeps the site in the daily report either way.
            stats_site = site_key
            if single_page:
                site_key = None
            if site_key is not None:
                last_started = self._domain_cooldowns.get(site_key)
                if last_started is not None:
                    site_elapsed = now - last_started
                    if site_elapsed < DOMAIN_COOLDOWN_SECONDS:
                        site_retry_after = max(1, int(DOMAIN_COOLDOWN_SECONDS - site_elapsed + 0.999))
                        logger.warning(
                            "Audit rejected: domain cooldown active (%s), retry_after=%ss, ip=%s, url=%s",
                            site_key,
                            site_retry_after,
                            client_ip,
                            requested_url,
                        )
                        raise HTTPException(
                            status_code=429,
                            detail=(
                                "Этот сайт уже проверялся недавно. Полный аудит одного и того же сайта "
                                f"можно запускать не чаще, чем раз в {_format_wait(DOMAIN_COOLDOWN_SECONDS)}. "
                                f"Следующую проверку этого сайта можно запустить через {_format_wait(site_retry_after)}."
                            ),
                            headers={"Retry-After": str(site_retry_after)},
                        )

            attempts.append(now)
            if site_key is not None:
                self._domain_cooldowns[site_key] = now
            job = Job(
                cooldown_key=site_key,
                cooldown_started=now if site_key is not None else None,
                job_id=uuid.uuid4().hex,
                requested_url=requested_url,
                client_ip=client_ip,
                source=source,
                single_page=single_page,
            )
            self.jobs[job.job_id] = job

        logger.info("Audit %s queued: ip=%s url=%s", job.job_id, client_ip, requested_url)
        # Record minimal, non-personal run metadata for the daily report (no-op
        # unless HEADINSPECT_STATS_DB is set). Off the event loop so it never
        # delays the audit; failures are swallowed inside stats.
        await asyncio.to_thread(stats.record_created, job.job_id, stats_site, source, job.created_at)
        asyncio.create_task(self._run(job))
        return job

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Audit job not found")
        return job

    @staticmethod
    def _make_on_result(job: Job, stop_event: asyncio.Event):
        """Build the on_result callback for a single job run.

        Bundles normal result bookkeeping with the mid-audit block heuristic
        described above the module-level constants. State (recent_outcomes,
        good_checks_seen, block_triggered) is private to this one job run.
        """
        recent_outcomes: deque[bool] = deque(maxlen=BLOCK_DETECT_WINDOW)
        state = {"good_checks_seen": 0, "block_triggered": False}

        async def on_result(result: PageResult) -> None:
            async with job.lock:
                # NOTE: this must key off status_code alone, never
                # result.check_failed. Since access_blocked pages (see
                # audit.py::analyze_page) are now ALSO check_failed=True,
                # `not result.check_failed` would silently exclude every
                # single 401/403/429 response from this detector - the exact
                # mass-block signal it exists to catch. status_code is still
                # populated for access_blocked pages (only genuine
                # network/timeout failures leave it as None, and `None in
                # BLOCK_DETECT_STATUS_CODES` is already False), so this is a
                # pure simplification, not a behavior change for those cases.
                is_block_response = result.status_code in BLOCK_DETECT_STATUS_CODES

                if not state["block_triggered"]:
                    recent_outcomes.append(is_block_response)
                    if not is_block_response:
                        state["good_checks_seen"] += 1

                    if (
                        state["good_checks_seen"] >= BLOCK_DETECT_MIN_GOOD_BEFORE
                        and len(recent_outcomes) == BLOCK_DETECT_WINDOW
                        and sum(recent_outcomes) / BLOCK_DETECT_WINDOW >= BLOCK_DETECT_RATIO
                    ):
                        state["block_triggered"] = True
                        job.blocked_mid_audit = True
                        job.mid_audit_block_status = result.status_code
                        logger.warning(
                            "Audit %s: site appears to have started blocking HeadInspect "
                            "mid-audit (HTTP %s), stopping further requests after %s checked pages, ip=%s",
                            job.job_id,
                            result.status_code,
                            job.checked_urls,
                            job.client_ip,
                        )
                        stop_event.set()

                if state["block_triggered"] and is_block_response:
                    # Part of the block storm itself, not a real page error:
                    # count it as an unavailable check, but do not let it
                    # inflate errors_found or show up as a normal page result.
                    job.failed_checks += 1
                    return

                job.results.append(result)
                job.checked_urls += 1
                if result.check_failed:
                    job.failed_checks += 1
                elif result.errors:
                    job.errors_found += 1
                elif result.warnings:
                    job.warnings_found += 1

        return on_result

    async def _supervised_crawl(
        self,
        job: Job,
        urls: list[str],
        stop_event: asyncio.Event,
        deadline_seconds: float,
        image_ctx: ImageAuditContext | None = None,
        hard_deadline_seconds: float | None = None,
    ) -> str:
        """Run the page crawl under two independent bounds and return why it
        ended: "completed" (every page attempted), "deadline" (the work-scaled
        crawl deadline was reached), or "stall" (no page completed for
        CRAWL_STALL_TIMEOUT - a genuine total stall).

        The crawl primitive (audit.run_pages) is unchanged: it dispatches all
        workers at PAGE_CONCURRENCY, each page bounded by PAGE_TIMEOUT, and each
        finished page is reported through on_result. This method only supervises
        it - watching wall-clock and progress, and, on either bound firing,
        setting stop_event (cheap early-out for not-yet-started workers) and
        cancelling the crawl task (hard-stops in-flight fetches). It then awaits
        the cancelled task so no worker/httpx task is left pending afterwards.
        Results already delivered to on_result stay in the job untouched, so the
        partial result is honest.

        `deadline_seconds` is soft when `hard_deadline_seconds` is given: past
        it, the crawl goes on only while a page completed within the last
        CRAWL_EXTEND_PROGRESS_WINDOW, and never past the hard deadline. Without
        a hard deadline the soft one is final (the original behaviour).
        """
        last_progress = monotonic()

        base_on_result = self._make_on_result(job, stop_event)

        async def on_result(result: PageResult) -> None:
            nonlocal last_progress
            # "Progress" for the stall watchdog means the site actually
            # responded to at least one page - NOT merely that another
            # PageResult was produced. A page that only ever hit its own
            # PAGE_TIMEOUT (or failed to connect at all) yields a check_failed
            # result with check_reason "timeout"/"network" every ~PAGE_TIMEOUT;
            # since PAGE_TIMEOUT (30 s) < CRAWL_STALL_TIMEOUT (60 s), a totally
            # unresponsive site would emit such a batch inside every stall
            # window and, if that counted as progress, keep the watchdog from
            # ever firing - letting a dead site hold the slot until the full
            # CRAWL_MAX_SECONDS. So those two reasons are excluded here. Every
            # other outcome - a 2xx, an HTTP 4xx/5xx, an access_blocked 401/403,
            # a wrong content-type, or a page with SEO errors - means the server
            # genuinely answered, and DOES count as progress, so ordinary
            # HTTP/SEO failures never cause a false stall.
            if not (result.check_failed and result.check_reason in _STALL_LIVENESS_FAILURE_REASONS):
                last_progress = monotonic()
            await base_on_result(result)

        crawl = asyncio.ensure_future(
            run_pages(urls, on_result, stop_event=stop_event, image_ctx=image_ctx)
        )
        started_at = monotonic()
        deadline_at = started_at + deadline_seconds
        hard_at = started_at + max(deadline_seconds, hard_deadline_seconds or 0.0)
        outcome = "completed"
        try:
            while not crawl.done():
                now = monotonic()
                time_to_deadline = deadline_at - now
                if time_to_deadline <= 0:
                    # Soft deadline passed: extend only while progressing.
                    progressing = now - last_progress < CRAWL_EXTEND_PROGRESS_WINDOW
                    if now >= hard_at or not progressing:
                        outcome = "deadline"
                        break
                    if not job.crawl_extended:
                        job.crawl_extended = True
                        logger.info(
                            "Audit %s soft crawl deadline %.0fs reached with progress, "
                            "extending up to %.0fs, ip=%s",
                            job.job_id, deadline_seconds, hard_at - started_at, job.client_ip,
                        )
                    # Re-check soon: stop as soon as progress dries up.
                    time_to_deadline = min(
                        hard_at - now,
                        last_progress + CRAWL_EXTEND_PROGRESS_WINDOW - now,
                    )
                # Wake at least every CRAWL_STALL_TIMEOUT to evaluate progress,
                # but never sleep past the deadline.
                slice_timeout = max(0.05, min(time_to_deadline, CRAWL_STALL_TIMEOUT))
                done, _pending = await asyncio.wait({crawl}, timeout=slice_timeout)
                if crawl in done:
                    # Propagate any unexpected exception from the crawl (a real
                    # bug) instead of silently reporting "completed".
                    crawl.result()
                    outcome = "completed"
                    break
                if monotonic() - last_progress >= CRAWL_STALL_TIMEOUT:
                    outcome = "stall"
                    break
        finally:
            if not crawl.done():
                # Tell not-yet-started workers to bail cheaply, then hard-cancel
                # whatever is still in flight and await the unwind so nothing is
                # left pending (no "Task was destroyed but it is pending").
                stop_event.set()
                crawl.cancel()
                try:
                    await crawl
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Audit %s crawl cleanup raised, ip=%s", job.job_id, job.client_ip)

        return outcome

    async def _run(self, job: Job) -> None:
        queued_at = monotonic()
        async with self.audit_slots:
            queue_wait = monotonic() - queued_at
            try:
                async with job.lock:
                    job.status = "discovering"
                    job.started_at = utcnow()

                logger.info(
                    "Audit %s started after %.3fs queue wait: ip=%s url=%s",
                    job.job_id,
                    queue_wait,
                    job.client_ip,
                    job.requested_url,
                )

                # ---- Phase 1: discovery, bounded on its own so a slow or
                # stalled robots/sitemap phase can never consume the crawl's
                # budget (see DISCOVERY_TIMEOUT). ----
                discovery_started = monotonic()
                try:
                    discovered = await asyncio.wait_for(
                        (
                            discover_audit_urls(job.requested_url, single_page=True)
                            if job.single_page
                            else discover_audit_urls(job.requested_url)
                        ),
                        timeout=DISCOVERY_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    logger.error(
                        "Audit %s discovery timed out after %.0fs: ip=%s url=%s",
                        job.job_id,
                        DISCOVERY_TIMEOUT,
                        job.client_ip,
                        job.requested_url,
                    )
                    async with job.lock:
                        job.status = "failed"
                        job.error = (
                            "Не удалось получить структуру сайта (robots.txt / sitemap) за "
                            f"{int(DISCOVERY_TIMEOUT)} секунд. Попробуйте ещё раз позже."
                        )
                        job.completed_at = utcnow()
                    return

                urls: list[str] = discovered["urls"]
                access_blocked_status = discovered.get("access_blocked_status")
                logger.info(
                    "Audit %s discovery completed in %.3fs: %s pages, %s sitemap(s), ip=%s",
                    job.job_id,
                    monotonic() - discovery_started,
                    len(urls),
                    len(discovered["sitemap_urls"]),
                    job.client_ip,
                )

                async with job.lock:
                    job.normalized_url = discovered["normalized_url"]
                    job.robots_url = discovered["robots_url"]
                    job.robots_found = discovered["robots_found"]
                    job.robots_sitemap_urls = discovered["robots_sitemap_urls"]
                    job.sitemap_urls = discovered["sitemap_urls"]
                    job.sitemap_issues = discovered.get("sitemap_issues", [])
                    job.sitemap_declared_unfetched = discovered.get("sitemap_declared_unfetched", False)
                    job.sitemap_not_found = (
                        not job.single_page and discovered.get("sitemap_not_found", False)
                    )
                    job.discovered_urls = len(urls)
                    job.limited = discovered["limited"]
                    job.access_blocked_status = access_blocked_status
                    job.status = "running"

                # In-progress runs appear in the daily report with a live
                # status, so record the transition to "running" too.
                await asyncio.to_thread(stats.record_status, job.job_id, "running", job.started_at)

                if access_blocked_status is not None:
                    logger.warning(
                        "Audit %s stopped at entry URL: HTTP %s blocks automated access, ip=%s url=%s",
                        job.job_id,
                        access_blocked_status,
                        job.client_ip,
                        job.requested_url,
                    )
                    async with job.lock:
                        job.status = "completed"
                        job.completed_at = utcnow()
                    return

                # ---- Phase 2: page crawl, bounded by a work-scaled deadline
                # plus a no-progress stall watchdog, with clean cancellation of
                # any in-flight workers on stop (see _supervised_crawl). ----
                stop_event = asyncio.Event()
                crawl_deadline = crawl_deadline_seconds(len(urls))
                hard_deadline = crawl_hard_deadline_seconds(len(urls))
                image_ctx = ImageAuditContext()
                crawl_started = monotonic()
                try:
                    outcome = await self._supervised_crawl(
                        job, urls, stop_event, crawl_deadline, image_ctx, hard_deadline
                    )
                    crawl_seconds = monotonic() - crawl_started
                    # Fill in image results that arrived after their page's
                    # own budget (in memory; settle only waits for HEADs that
                    # are already scheduled, and only after a full crawl).
                    if outcome == "completed" and not job.blocked_mid_audit:
                        await image_ctx.settle(
                            min(IMAGES_SETTLE_SECONDS, max(0.0, hard_deadline - crawl_seconds))
                        )
                    filled = backfill_from_cache(job.results, image_ctx)
                finally:
                    image_ctx.cancel_pending()
                attempted = {r.requested_url for r in job.results} | {r.url for r in job.results}
                not_checked = [u for u in urls if u not in attempted]
                async with job.lock:
                    job.not_checked_urls = not_checked
                    job.crawl_stop = outcome
                self._log_crawl_metrics(
                    job, outcome, crawl_deadline, hard_deadline, crawl_seconds, image_ctx, filled
                )

                # Cross-page passes over whatever we collected. Both cover the
                # full-completion and the stopped-early (deadline/stall/blocked)
                # cases identically: they are synchronous, never touch the
                # network, and a target missing from a partial map is simply
                # "not checked", never an error.
                self._apply_meta_duplicate_warnings(job.results)
                self._apply_image_reuse(job.results)
                resolve_canonicals(job.results)
                try:
                    stub, stub_signal = detect_stub(job.results)
                except Exception:
                    logger.exception("Audit %s anti-bot stub detection failed", job.job_id)
                    stub, stub_signal = False, None
                if stub:
                    logger.warning(
                        "Audit %s: anti-bot stub suspected (%s), ip=%s url=%s",
                        job.job_id, stub_signal, job.client_ip, job.requested_url,
                    )
                async with job.lock:
                    job.antibot_stub_suspected = stub
                    job.antibot_stub_signal = stub_signal

                async with job.lock:
                    if outcome == "completed":
                        if job.blocked_mid_audit:
                            job.status = "completed_partial"
                            job.partial_reason = (
                                "Сайт начал ограничивать автоматические запросы HeadInspect во время "
                                f"проверки (сервер стал отвечать HTTP {job.mid_audit_block_status}). "
                                f"Показаны результаты {job.checked_urls} страниц, проверенных до начала "
                                "ограничения; остальные страницы не проверялись, чтобы не создавать лишнюю "
                                "нагрузку на сайт."
                            )
                        elif job.sitemap_declared_unfetched:
                            # A sitemap was declared in robots.txt but could not
                            # be fetched, so discovery fell back to auditing only
                            # the entry page. Surface that via the standard
                            # partial-completion notice (HI.renderPartialNotice).
                            job.status = "completed_partial"
                            job.partial_reason = (
                                "Sitemap указан в robots.txt, но HeadInspect не смог его получить. "
                                "Проверена только стартовая страница."
                            )
                        else:
                            job.status = "completed"
                    else:
                        # outcome in {"deadline", "stall"}: the crawl was stopped
                        # before every discovered page could be checked. Keep the
                        # pages we did collect as an honest partial result.
                        if job.checked_urls > 0:
                            job.status = "completed_partial"
                            if job.blocked_mid_audit:
                                job.partial_reason = (
                                    "Сайт начал ограничивать автоматические запросы HeadInspect во время "
                                    f"проверки (сервер стал отвечать HTTP {job.mid_audit_block_status}), а "
                                    "затем проверка была остановлена по лимиту времени. Показаны результаты "
                                    f"{job.checked_urls} страниц из {job.discovered_urls} найденных."
                                )
                            elif outcome == "stall":
                                job.partial_reason = (
                                    "Проверка была остановлена: сайт перестал отвечать (ни одного ответа "
                                    f"дольше {int(CRAWL_STALL_TIMEOUT)} секунд). Показаны результаты "
                                    f"{job.checked_urls} страниц из {job.discovered_urls} найденных."
                                )
                            else:  # deadline
                                job.partial_reason = (
                                    f"Проверка достигла лимита времени HeadInspect ({int(crawl_seconds)} секунд) "
                                    "и была остановлена до завершения. Показаны результаты "
                                    f"{job.checked_urls} страниц из {job.discovered_urls} найденных; "
                                    f"{len(job.not_checked_urls)} страниц не проверено — это ограничение "
                                    "сервиса, а не признак отсутствия проблем на этих страницах."
                                )
                        else:
                            job.status = "failed"
                            if outcome == "stall":
                                job.error = (
                                    "Сайт перестал отвечать, ни одной страницы проверить не удалось. "
                                    "Попробуйте ещё раз позже."
                                )
                            else:  # deadline
                                job.error = (
                                    f"Проверка достигла лимита времени ({int(crawl_seconds)} секунд), "
                                    "ни одной страницы проверить не удалось. Попробуйте ещё раз позже."
                                )
                    job.completed_at = utcnow()

                elapsed = (job.completed_at - job.started_at).total_seconds() if job.started_at and job.completed_at else 0.0
                logger.info(
                    "Audit %s finished (%s, %s) in %.3fs: %s/%s pages, errors=%s, warnings=%s, blocked_mid_audit=%s, ip=%s",
                    job.job_id,
                    job.status,
                    outcome,
                    elapsed,
                    job.checked_urls,
                    job.discovered_urls,
                    job.errors_found,
                    job.warnings_found,
                    job.blocked_mid_audit,
                    job.client_ip,
                )
            except HTTPException as exc:
                logger.warning("Audit %s failed: %s, ip=%s", job.job_id, exc.detail, job.client_ip)
                async with job.lock:
                    job.status = "failed"
                    job.error = str(exc.detail)
                    job.completed_at = utcnow()
            except Exception:
                logger.exception("Audit %s failed with unexpected error, ip=%s", job.job_id, job.client_ip)
                async with job.lock:
                    job.status = "failed"
                    job.error = "Audit failed"
                    job.completed_at = utcnow()
            finally:
                await self._release_cooldown_if_failed(job)
                # Final status for the daily report (no-op unless stats enabled).
                await asyncio.to_thread(stats.record_status, job.job_id, job.status, job.started_at)

    @staticmethod
    def _log_crawl_metrics(job: Job, outcome: str, deadline: float, hard_deadline: float,
                           crawl_seconds: float, image_ctx: ImageAuditContext, filled: int) -> None:
        """One diagnostics line per crawled audit (task 11): the budget that
        applied, why the crawl ended, page timings and the image HEAD
        picture (network vs per-audit cache). No PII beyond the job id."""
        try:
            times = [r._seconds for r in job.results if r._seconds is not None]
            img_times = [r._images_seconds for r in job.results if r._images_seconds is not None]
            avg = lambda xs: sum(xs) / len(xs) if xs else 0.0
            st = image_ctx.stats()
            logger.info(
                "Audit %s crawl metrics: stop=%s budget=%.0fs/%.0fs extended=%s used=%.1fs "
                "pages=%s/%s not_reached=%s "
                "page_s avg=%.1f max=%.1f images_s avg=%.1f max=%.1f | image lookups=%s "
                "network=%s cache_hits=%s cap_refused=%s head_timeouts=%s head_s=%.1f "
                "page_budget_unresolved=%s backfilled=%s",
                job.job_id, outcome, deadline, hard_deadline, job.crawl_extended, crawl_seconds,
                job.checked_urls, job.discovered_urls, len(job.not_checked_urls),
                avg(times), max(times, default=0.0), avg(img_times), max(img_times, default=0.0),
                st["lookups"], st["network"], st["cache_hits"], st["cap_refused"],
                st["head_timeouts"], st["head_seconds"], st["page_budget_unresolved"], filled,
            )
        except Exception:
            logger.exception("Audit %s crawl metrics logging failed", job.job_id)

    @staticmethod
    def _apply_meta_duplicate_warnings(results: list[PageResult]) -> None:
        checks = (
            ("title", "Одинаковый <title> используется на нескольких страницах"),
            ("description", "Одинаковый meta description используется на нескольких страницах"),
            ("keywords", "Одинаковый meta keywords используется на нескольких страницах"),
        )

        for field_name, message in checks:
            groups: dict[str, list[PageResult]] = {}
            for result in results:
                # Не считаем редиректный URL отдельной страницей при поиске дублей.
                # Его содержимое относится к конечному URL и иначе создаёт ложные
                # дубли title/description/keywords. Сам редирект показывает Sitemap.
                if result.check_failed or (
                    result.requested_url
                    and result.url
                    and result.requested_url != result.url
                ):
                    continue

                value = getattr(result.meta, field_name, None)
                if not value:
                    continue
                normalized = " ".join(value.split()).casefold()
                groups.setdefault(normalized, []).append(result)

            for matches in groups.values():
                if len(matches) < 2:
                    continue
                warning = f"{message}: {len(matches)} страниц"
                for result in matches:
                    if warning not in result.meta.warnings:
                        result.meta.warnings.append(warning)

    @staticmethod
    def _apply_image_reuse(results: list[PageResult]) -> None:
        """Count, per image URL, on how many audited pages it appears, and
        record it on each image item (informational - reuse of the same image
        across pages is normal, e.g. logos). Synchronous, no network."""
        pages_by_url: dict[str, set[str]] = {}
        for result in results:
            page_key = result.url or result.requested_url or ""
            seen: set[str] = set()
            for item in result.images.items:
                if item.src and item.src not in seen:
                    seen.add(item.src)
                    pages_by_url.setdefault(item.src, set()).add(page_key)

        for result in results:
            for item in result.images.items:
                if item.src:
                    item.reuse_count = len(pages_by_url.get(item.src, {""}))

    def status_model(self, job: Job) -> AuditJobStatus:
        total = job.discovered_urls
        progress = 0
        if job.status == "completed":
            progress = 100
        elif job.status == "completed_partial":
            # Genuinely incomplete: show the real checked/discovered ratio
            # rather than claiming 100%, but don't get stuck below the
            # displayed maximum for an in-progress-looking bar either.
            progress = min(99, round(job.checked_urls / total * 100)) if total > 0 else 100
        elif total > 0:
            progress = min(99, round(job.checked_urls / total * 100))

        return AuditJobStatus(
            job_id=job.job_id,
            status=job.status,
            requested_url=job.requested_url,
            normalized_url=job.normalized_url,
            robots_url=job.robots_url,
            robots_found=job.robots_found,
            robots_sitemap_urls=job.robots_sitemap_urls,
            sitemap_urls=job.sitemap_urls,
            sitemap_issues=job.sitemap_issues,
            discovered_urls=job.discovered_urls,
            checked_urls=job.checked_urls,
            max_urls=MAX_AUDIT_URLS,
            limited=job.limited,
            progress_percent=progress,
            errors_found=job.errors_found,
            warnings_found=job.warnings_found,
            failed_checks=job.failed_checks,
            access_blocked_status=job.access_blocked_status,
            blocked_mid_audit=job.blocked_mid_audit,
            mid_audit_block_status=job.mid_audit_block_status,
            created_at=job.created_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            error=job.error,
            partial_reason=job.partial_reason,
            single_page=job.single_page,
            sitemap_not_found=job.sitemap_not_found,
            not_checked_count=len(job.not_checked_urls),
            not_checked_urls=list(job.not_checked_urls),
            antibot_stub_suspected=job.antibot_stub_suspected,
            antibot_stub_signal=job.antibot_stub_signal,
        )

    def results_model(self, job: Job) -> AuditResultsResponse:
        return AuditResultsResponse(
            job_id=job.job_id,
            status=job.status,
            checked_urls=job.checked_urls,
            discovered_urls=job.discovered_urls,
            failed_checks=job.failed_checks,
            results=list(job.results),
        )

    async def cleanup(self) -> None:
        async with self._cleanup_lock:
            cutoff = utcnow() - timedelta(seconds=JOB_TTL_SECONDS)
            stale = [
                job_id
                for job_id, job in self.jobs.items()
                if job.completed_at is not None and job.completed_at < cutoff
            ]
            for job_id in stale:
                self.jobs.pop(job_id, None)

            # MAX_JOBS: same "safely finished" criterion as TTL above
            # (completed_at is not None - queued/running/discovering jobs
            # are never candidates), oldest-finished-first, evicting only as
            # many as needed to get back under the cap. This runs *after*
            # the TTL pass above, so a job that's both over MAX_JOBS and
            # past its TTL is simply already gone by this point - no double
            # bookkeeping. Deliberately only fires while strictly *over* the
            # cap - sitting exactly *at* MAX_JOBS is left alone here, since
            # cleanup() has no reason to assume a new job is about to be
            # added; create()'s own backstop (see above) makes room for
            # exactly one more job when it's the one asking. If everything
            # left is still active, nothing is evicted here (not reachable
            # today - see MAX_JOBS in config.py); create()'s backstop still
            # caps the dict regardless.
            if len(self.jobs) > MAX_JOBS:
                finished = sorted(
                    (job for job in self.jobs.values() if job.completed_at is not None),
                    key=lambda job: job.completed_at,
                )
                overflow = len(self.jobs) - MAX_JOBS
                for job in finished[:overflow]:
                    self.jobs.pop(job.job_id, None)

            # Keep the in-memory rate-limit map small on a long-running service.
            now = monotonic()
            rate_cutoff = now - RATE_LIMIT_WINDOW_SECONDS
            empty_ips: list[str] = []
            for ip, attempts in self._rate_attempts.items():
                while attempts and attempts[0] <= rate_cutoff:
                    attempts.popleft()
                if not attempts:
                    empty_ips.append(ip)
            for ip in empty_ips:
                self._rate_attempts.pop(ip, None)

            # Same idea for the domain-cooldown map: an entry is only ever
            # useful while its cooldown window hasn't expired yet.
            cooldown_cutoff = now - DOMAIN_COOLDOWN_SECONDS
            expired_sites = [
                site
                for site, started in self._domain_cooldowns.items()
                if started <= cooldown_cutoff
            ]
            for site in expired_sites:
                self._domain_cooldowns.pop(site, None)


job_manager = JobManager()
