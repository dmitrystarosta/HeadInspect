from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException

from . import antibot
from .analyzers.canonical import analyze_canonical
from .analyzers.images import ImageAuditContext, analyze_images
from .analyzers.meta import analyze_meta
from .analyzers.open_graph import analyze_open_graph
from .analyzers.schema import analyze_schema
from .config import MAX_HTML_BYTES, PAGE_CONCURRENCY, PAGE_TIMEOUT
from .fetcher import safe_fetch
from .htmlmeta import MetadataParser, decode_html
from .models import CanonicalData, ImagesData, MetaData, OpenGraphData, PageResult, SchemaData
from .robots import fetch_robots, sitemap_urls_from_robots
from .security import validate_public_url
from .sitemap import discover_urls


logger = logging.getLogger("uvicorn.error")


ProgressCallback = Callable[[PageResult], Awaitable[None]]

# HTTP statuses that mean "the server is refusing/throttling automated
# access", not "here is the site's real content". A response in this set is
# still check_failed=True (Open Graph/Meta/Schema must not draw conclusions
# from it), but - unlike a genuine network/timeout failure - status_code IS
# known and kept on the result, so Sitemap (which cares about URL
# availability, not content trust) can keep treating it as a normal,
# informative HTTP status rather than "unavailable".
ACCESS_BLOCKED_STATUS_CODES = frozenset({401, 403, 429})

# Reused verbatim from common.js's renderAccessBlocked so a blocked *page*
# and a blocked *entry URL* explain themselves in the same voice.
ACCESS_BLOCKED_MESSAGES = {
    401: "Сервер требует авторизацию и не разрешил HeadInspect получить страницу.",
    403: "Сервер запретил HeadInspect автоматический доступ. При этом страница может открываться в обычном браузере.",
    429: "Сервер ограничил частоту автоматических запросов HeadInspect.",
}


def _classify_fetch_failure_reason(exc: HTTPException) -> str:
    """Turn safe_fetch's free-text HTTPException into one of the stable
    check_reason values, once, here - so no frontend has to pattern-match
    check_error text to know why a page couldn't be checked (item 5)."""
    detail = (exc.detail or "").lower()
    if exc.status_code == 504 or "timeout" in detail:
        return "timeout"
    if "content type" in detail or "too large" in detail:
        return "content_type"
    return "network"


async def analyze_page(
    url: str,
    semaphore: asyncio.Semaphore,
    *,
    stop_event: asyncio.Event | None = None,
    image_ctx: ImageAuditContext | None = None,
) -> PageResult | None:
    if stop_event is not None and stop_event.is_set():
        # Cheap early exit for workers whose turn comes after mid-audit
        # block detection already fired - avoids even queuing on the
        # semaphore for a site we've already decided to stop hammering.
        return None

    async with semaphore:
        # Re-check *after* acquiring the semaphore, not only before. With a
        # large URL list, every worker's pre-semaphore stop_event check can
        # run before a single real fetch has completed - detection only
        # fires after dozens of genuine responses come back, which takes
        # real wall-clock time. Without this second check, hundreds of
        # workers that already passed the first check end up merely queued
        # on the semaphore, and each one still makes a real request once its
        # turn comes, long after the site was already confirmed to be
        # blocking HeadInspect. Returning None here means "never attempted"
        # - the caller must not count it anywhere (not checked_urls, not
        # failed_checks, not results).
        if stop_event is not None and stop_event.is_set():
            return None

        # PAGE_TIMEOUT is deliberately applied *here* - after the semaphore
        # has actually been acquired - and not around this whole function.
        # Wrapping the semaphore wait in the same timeout used to mean a URL
        # could be reported as "did not respond in 30s" purely because it
        # spent all 30 of those seconds queued behind PAGE_CONCURRENCY,
        # never once touching the network. With up to MAX_AUDIT_URLS (500)
        # workers all created by asyncio.gather at nearly the same instant,
        # every one of them would start its own 30-second countdown at
        # essentially the same wall-clock moment - the deadline had nothing
        # to do with how long *this page's own* check actually took. Timing
        # only the real fetch-and-analyze work below means "не ответила за
        # 30 с" now means exactly that: this page's own check ran for 30
        # seconds after it started and did not finish.
        started = monotonic()
        try:
            page = await asyncio.wait_for(_fetch_and_analyze(url, image_ctx), timeout=PAGE_TIMEOUT)
            page._seconds = monotonic() - started
            return page
        except asyncio.TimeoutError:
            logger.warning("Page audit timed out after %.0fs: %s", PAGE_TIMEOUT, url)
            return PageResult(
                url=url,
                requested_url=url,
                status_code=None,
                check_failed=True,
                check_reason="timeout",
                check_error=f"Страница не ответила за {PAGE_TIMEOUT:.0f} с",
            )


async def _fetch_and_analyze(url: str, image_ctx: ImageAuditContext | None = None) -> PageResult:
    """The actual per-page work: fetch, decide access_blocked/ordinary, run
    the content analyzers. Split out from analyze_page so PAGE_TIMEOUT can
    wrap *only* this - not the semaphore wait that precedes it."""
    errors: list[str] = []
    warnings: list[str] = []

    try:
        result = await safe_fetch(
            url,
            max_bytes=MAX_HTML_BYTES,
            accepted_content_types=("text/html", "application/xhtml+xml"),
        )
    except HTTPException as exc:
        return PageResult(
            url=url,
            requested_url=url,
            status_code=None,
            check_failed=True,
            check_reason=_classify_fetch_failure_reason(exc),
            check_error=f"Не удалось проверить страницу: {exc.detail}",
        )

    if result.status_code in ACCESS_BLOCKED_STATUS_CODES:
        # A response WAS received, but it's very unlikely to be the
        # site's real page - typically a WAF/anti-bot "verification"
        # challenge. Deliberately do NOT run the content analyzers on
        # it: any "Нет og:title"/"Нет meta description"/etc. we'd
        # produce would describe the *block page*, not the real site,
        # and would be indistinguishable from a genuine SEO problem to
        # someone reading the results. Still worth a light parse for the
        # page's own <title> (e.g. "Verification required") purely as a
        # diagnostic detail for the person reading the report - this is
        # NOT used to classify the page, only to make check_error more
        # informative when the server happens to send one.
        blocked_title: str | None = None
        try:
            parser = MetadataParser()
            parser.feed(decode_html(result.content, result.headers.get("content-type")))
            blocked_title = parser.title
        except Exception:
            blocked_title = None

        explanation = ACCESS_BLOCKED_MESSAGES.get(
            result.status_code, "Сервер ограничил автоматический доступ HeadInspect к этой странице."
        )
        check_error = f"HTTP {result.status_code}. {explanation}"
        if blocked_title:
            check_error += f' Заголовок страницы, которую вернул сервер: «{blocked_title}».'

        return PageResult(
            url=result.url,
            requested_url=url,
            status_code=result.status_code,
            check_failed=True,
            check_reason="access_blocked",
            check_error=check_error,
            title=blocked_title,
        )

    if result.status_code >= 400:
        errors.append(f"HTTP {result.status_code}")
    elif result.status_code >= 300:
        warnings.append(f"HTTP {result.status_code}")

    parser = MetadataParser()
    html_text = ""
    try:
        html_text = decode_html(result.content, result.headers.get("content-type"))
        parser.feed(html_text)
    except Exception:
        errors.append("Не удалось разобрать HTML")

    # F1: per-page anti-bot stub signals (no extra request; small pages only).
    stub_signals = None
    if 200 <= result.status_code < 300 and html_text:
        try:
            stub_signals = antibot.inspect_page(result.content, result.headers, html_text)
        except Exception:
            logger.exception("Anti-bot stub inspection failed: %s", url)

    # Defence in depth: each analyzer is isolated, so an unexpected error in
    # one module (a malformed URL we did not anticipate, a parser edge case)
    # is logged and reported as that module's own error - the page, the
    # other modules and the audit carry on. The response shape is unchanged:
    # the failed module gets its default (empty) data plus an error line.
    try:
        og_data, og_errors, og_warnings = await analyze_open_graph(parser.og, result.url)
        errors.extend(og_errors)
        warnings.extend(og_warnings)
    except Exception:
        logger.exception("Open Graph analyzer failed: %s", url)
        og_data = OpenGraphData()
        errors.append(_analyzer_failed_message("Open Graph"))

    meta_data = _run_analyzer("Meta", MetaData, analyze_meta, parser, page_url=url)
    schema_data = _run_analyzer(
        "Schema.org", SchemaData, analyze_schema, parser.json_ld_blocks, parser.microdata_types, page_url=url
    )
    canonical_data = _run_analyzer(
        "Canonical", CanonicalData, analyze_canonical, parser, result.headers, url, result.url, page_url=url
    )
    images_started = monotonic()
    try:
        images_data = await analyze_images(parser, result.url, image_ctx)
    except Exception:
        logger.exception("Images analyzer failed: %s", url)
        images_data = ImagesData(errors=[_analyzer_failed_message("Images")])

    page = PageResult(
        url=result.url,
        requested_url=url,
        status_code=result.status_code,
        title=parser.title,
        meta_description=parser.meta_description,
        open_graph=og_data,
        meta=meta_data,
        schema_data=schema_data,
        canonical=canonical_data,
        images=images_data,
        errors=errors,
        warnings=warnings,
    )
    page._antibot = stub_signals
    page._images_seconds = monotonic() - images_started
    return page


def _analyzer_failed_message(module: str) -> str:
    return f"{module}: не удалось проанализировать страницу (внутренняя ошибка анализатора)"


def _run_analyzer(module: str, empty_model, func, *args, page_url: str):
    """Run a synchronous analyzer; on an unexpected exception log it and
    return the module's empty data with an error line instead of failing."""
    try:
        return func(*args)
    except Exception:
        logger.exception("%s analyzer failed: %s", module, page_url)
        return empty_model(errors=[_analyzer_failed_message(module)])


async def discover_audit_urls(raw_url: str, *, single_page: bool = False) -> dict:
    normalized = await validate_public_url(raw_url)

    # Сначала проверяем сам введённый URL. Если сайт уже на входе запрещает
    # автоматический доступ, дальнейший обход robots/sitemap даст недостоверный
    # результат и только создаст лишнюю нагрузку.
    try:
        entry = await safe_fetch(
            normalized,
            max_bytes=MAX_HTML_BYTES,
            accepted_content_types=("text/html", "application/xhtml+xml"),
        )
    except HTTPException:
        entry = None

    if entry is not None and entry.status_code in (401, 403, 429):
        return {
            "normalized_url": entry.url,
            "robots_url": None,
            "robots_found": None,
            "robots_sitemap_urls": [],
            "sitemap_urls": [],
            "sitemap_issues": [],
            "urls": [],
            "limited": False,
            "access_blocked_status": entry.status_code,
            "sitemap_declared_unfetched": False,
            "sitemap_not_found": False,
        }

    if single_page:
        # F6: deliberate single-page check. robots.txt and sitemaps are not
        # read at all; only the entered page is audited (the entry-page
        # 401/403/429 check above still applies).
        return {
            "normalized_url": normalized,
            "robots_url": None,
            "robots_found": None,
            "robots_sitemap_urls": [],
            "sitemap_urls": [],
            "sitemap_issues": [],
            "urls": [normalized],
            "limited": False,
            "access_blocked_status": None,
            "sitemap_declared_unfetched": False,
            "sitemap_not_found": False,
        }

    robots_url, robots_found, robots_text = await fetch_robots(normalized)
    robots_sitemaps = sitemap_urls_from_robots(robots_text) if robots_found else []

    # Sitemap URLs are matched against the site's *actual* host, not
    # necessarily the exact host the user typed: if the entry page redirects
    # example.ru -> www.example.ru (or vice versa) over an ordinary HTTP
    # redirect, www.example.ru is the site's real host and sitemap entries on
    # that host must not be discarded as "a different site". This only ever
    # trusts a host that the entry page itself redirected to (already
    # revalidated by safe_fetch/resolve_and_validate_host on every hop) - it
    # does not allow arbitrary same-eTLD+1 subdomains such as shop./forum./
    # admin.example.ru, which are genuinely different sites.
    effective_host = urlsplit(entry.url).hostname if entry is not None else urlsplit(normalized).hostname

    urls, processed_sitemaps, limited, sitemap_issues = await discover_urls(
        normalized,
        robots_sitemaps,
        site_host=effective_host,
    )

    # Discovery is "degraded" only in the specific case the user must be warned
    # about: a sitemap was explicitly declared in robots.txt, it could not be
    # fetched/parsed (so `sitemap_issues` is non-empty), and as a result no
    # pages were discovered at all - discovery therefore falls back to auditing
    # just the entry page below. This deliberately does NOT fire when there was
    # no declared sitemap (small sites, guessed-default misses) or when a
    # sitemap was fetched fine and simply contained a single page (in that case
    # `urls` is non-empty here and there are no issues).
    sitemap_declared_unfetched = bool(robots_sitemaps) and not urls and bool(sitemap_issues)

    # F7: no sitemap exists as far as HeadInspect can tell - robots.txt
    # declared none and nothing was fetched from the standard locations - so
    # discovery falls back to the entry page only. Never overlaps with
    # sitemap_declared_unfetched (that requires a declared sitemap). A sitemap
    # that was fetched but listed no pages of this site is a different
    # situation (shown by the Sitemap module) and does not set this flag.
    sitemap_not_found = not urls and not robots_sitemaps and not processed_sitemaps

    if not urls:
        urls = [normalized]

    return {
        "normalized_url": normalized,
        "robots_url": robots_url,
        "robots_found": robots_found,
        "robots_sitemap_urls": robots_sitemaps,
        "sitemap_urls": processed_sitemaps,
        "sitemap_issues": sitemap_issues,
        "urls": urls,
        "limited": limited,
        "access_blocked_status": None,
        "sitemap_declared_unfetched": sitemap_declared_unfetched,
        "sitemap_not_found": sitemap_not_found,
    }


async def run_pages(
    urls: list[str],
    on_result: ProgressCallback,
    *,
    stop_event: asyncio.Event | None = None,
    image_ctx: ImageAuditContext | None = None,
) -> None:
    # Bounded worker pool instead of one task per URL. Previously this created
    # len(urls) worker coroutines up front (up to MAX_AUDIT_URLS = 500) all
    # parked on the semaphore; that both risked hundreds of live tasks per audit
    # and, once several audits run at once, let a big audit fan out far more work
    # than a small one. Here EXACTLY PAGE_CONCURRENCY workers pull URLs from a
    # shared queue, so an audit holds at most PAGE_CONCURRENCY tasks and issues
    # at most PAGE_CONCURRENCY concurrent requests - the structural per-audit cap
    # that keeps one audit from grabbing a disproportionate share of the global
    # fetch pool (fetcher._global_fetch_semaphore), which is the real limit on
    # total outbound concurrency across all audits.
    semaphore = asyncio.Semaphore(PAGE_CONCURRENCY)
    pending = deque(urls)

    async def worker() -> None:
        # popleft() has no await between the emptiness check and the pop, so on
        # asyncio's single thread no two workers can take the same URL.
        while pending:
            if stop_event is not None and stop_event.is_set():
                return
            url = pending.popleft()
            result = await analyze_page(url, semaphore, stop_event=stop_event, image_ctx=image_ctx)
            if result is None:
                continue
            await on_result(result)

    workers = [asyncio.create_task(worker()) for _ in range(min(PAGE_CONCURRENCY, len(urls)))]
    try:
        await asyncio.gather(*workers)
    finally:
        # On cancellation (crawl deadline / stall / stop) make sure no worker is
        # left pending: cancel any still running and await their unwind.
        for w in workers:
            if not w.done():
                w.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
