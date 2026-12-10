"""Task 11 - full audit coverage: per-audit image HEAD dedup (confirmed),
backfill of image results that arrived after a page's own budget, the soft
crawl deadline extended only while progressing (hard cap kept), and honest
reporting of pages the crawl never reached.
"""
from __future__ import annotations

import asyncio
import time
from io import BytesIO

import httpx
import pytest
from openpyxl import load_workbook

from app import jobs as jobs_module
from app.analyzers import images as images_module
from app.analyzers.images import PAGE_BUDGET_NOTE, ImageAuditContext, backfill_from_cache
from app.fetcher import FetchResult
from app.jobs import Job, JobManager, crawl_deadline_seconds, crawl_hard_deadline_seconds
from app.models import ImageItem, ImagesData, PageResult
from app.report import build_report_workbook


def _head_ok(url: str, status: int = 200) -> FetchResult:
    return FetchResult(url=url, status_code=status, content=b"",
                       headers=httpx.Headers({"content-type": "image/jpeg", "content-length": "1000"}))


# --- §1/§5: one network HEAD per unique URL per audit ------------------------

async def test_head_dedup_within_one_audit_counts_network_vs_cache(monkeypatch):
    calls: list[str] = []

    async def fake_fetch(url, **kw):
        calls.append(url)
        await asyncio.sleep(0.01)
        return _head_ok(url)

    monkeypatch.setattr(images_module, "safe_fetch", fake_fetch)
    ctx = ImageAuditContext()
    logo = "https://s.ru/logo.png"
    thumb_a = "https://s.ru/?basova_thumb=1&file64=QQ"
    thumb_b = "https://s.ru/?basova_thumb=1&file64=Qg"   # differs only in the query

    # "page 1" and "page 2" ask concurrently and later for the same URLs
    await asyncio.gather(*(ctx.availability(u) for u in (logo, thumb_a, logo, thumb_b)))
    await ctx.availability(logo)
    await ctx.availability(thumb_a)

    assert sorted(calls) == sorted([logo, thumb_a, thumb_b])   # query string is significant
    st = ctx.stats()
    assert st["lookups"] == 6 and st["network"] == 3 and st["cache_hits"] == 3


async def test_a_new_audit_does_not_reuse_the_previous_audits_cache(monkeypatch):
    calls: list[str] = []

    async def fake_fetch(url, **kw):
        calls.append(url)
        return _head_ok(url)

    monkeypatch.setattr(images_module, "safe_fetch", fake_fetch)
    await ImageAuditContext().availability("https://s.ru/a.jpg")
    await ImageAuditContext().availability("https://s.ru/a.jpg")
    assert len(calls) == 2


# --- backfill of results that arrived after the page budget -----------------

def _page_with_unresolved(url: str, src: str) -> PageResult:
    item = ImageItem(src=src, raw_src=src, has_alt=True, alt="x", availability_note=PAGE_BUDGET_NOTE)
    return PageResult(url=url, requested_url=url, status_code=200,
                      images=ImagesData(items=[item], total=1, checked_count=0))


async def test_backfill_applies_finished_results_and_recomputes_aggregates(monkeypatch):
    async def fake_fetch(url, **kw):
        return _head_ok(url, 404 if "broken" in url else 200)

    monkeypatch.setattr(images_module, "safe_fetch", fake_fetch)
    ctx = ImageAuditContext()
    await ctx.availability("https://s.ru/ok.jpg")
    await ctx.availability("https://s.ru/broken.jpg")

    pages = [
        _page_with_unresolved("https://s.ru/1", "https://s.ru/ok.jpg"),
        _page_with_unresolved("https://s.ru/2", "https://s.ru/broken.jpg"),
        _page_with_unresolved("https://s.ru/3", "https://s.ru/never-requested.jpg"),
    ]
    assert backfill_from_cache(pages, ctx) == 2

    ok, broken, never = (p.images for p in pages)
    assert ok.items[0].checked and ok.items[0].accessible is True and ok.items[0].availability_note is None
    assert ok.checked_count == 1 and ok.errors == []
    assert broken.items[0].accessible is False and broken.errors == ["https://s.ru/broken.jpg: HTTP 404"]
    assert never.items[0].checked is False and never.items[0].availability_note == PAGE_BUDGET_NOTE


async def test_settle_waits_only_for_scheduled_heads_and_cancel_pending_stops_the_rest(monkeypatch):
    async def slow(url, **kw):
        await asyncio.sleep(0.05 if "fast" in url else 5)
        return _head_ok(url)

    monkeypatch.setattr(images_module, "safe_fetch", slow)
    ctx = ImageAuditContext()
    fast = asyncio.ensure_future(ctx.availability("https://s.ru/fast.jpg"))
    stuck = asyncio.ensure_future(ctx.availability("https://s.ru/stuck.jpg"))
    await asyncio.sleep(0)
    started = time.monotonic()
    await ctx.settle(0.3)
    assert time.monotonic() - started < 1.0
    assert ctx.finished_result("https://s.ru/fast.jpg") is not None
    assert ctx.finished_result("https://s.ru/stuck.jpg") is None
    ctx.cancel_pending()
    await asyncio.sleep(0)
    assert ctx._cache["https://s.ru/stuck.jpg"].cancelled()
    await fast
    stuck.cancel()


# --- §2: soft deadline extended only while progressing, hard cap kept -------

def test_budget_numbers():
    assert crawl_deadline_seconds(18) == pytest.approx(49.8)
    assert crawl_hard_deadline_seconds(18) == pytest.approx(138.0)      # 30 + 6 * 18
    assert crawl_hard_deadline_seconds(500) == 600.0                    # global ceiling kept
    for n in (1, 18, 90, 500):
        assert crawl_hard_deadline_seconds(n) >= crawl_deadline_seconds(n)


def _paced_run_pages(interval: float, total_pages: int):
    async def fake_run_pages(urls, on_result, *, stop_event=None, image_ctx=None):
        for url in urls[:total_pages]:
            await asyncio.sleep(interval)
            await on_result(PageResult(url=url, requested_url=url, status_code=200))
        await asyncio.sleep(10)   # whatever is left never finishes
    return fake_run_pages


async def test_progressing_crawl_is_extended_past_the_soft_deadline_to_completion(monkeypatch):
    monkeypatch.setattr(jobs_module, "CRAWL_EXTEND_PROGRESS_WINDOW", 0.3)
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 5.0)
    urls = [f"https://s.ru/{i}" for i in range(8)]

    async def run_all(urls, on_result, *, stop_event=None, image_ctx=None):
        for url in urls:
            await asyncio.sleep(0.05)
            await on_result(PageResult(url=url, requested_url=url, status_code=200))

    monkeypatch.setattr(jobs_module, "run_pages", run_all)
    job = Job(job_id="ext", requested_url="https://s.ru/")
    outcome = await JobManager()._supervised_crawl(
        job, urls, asyncio.Event(), 0.1, None, hard_deadline_seconds=5.0)
    assert outcome == "completed" and job.checked_urls == 8 and job.crawl_extended


async def test_extension_never_passes_the_hard_deadline(monkeypatch):
    monkeypatch.setattr(jobs_module, "CRAWL_EXTEND_PROGRESS_WINDOW", 0.3)
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 5.0)
    monkeypatch.setattr(jobs_module, "run_pages", _paced_run_pages(0.05, 1000))
    job = Job(job_id="hard", requested_url="https://s.ru/")
    started = time.monotonic()
    outcome = await JobManager()._supervised_crawl(
        job, [f"https://s.ru/{i}" for i in range(1000)], asyncio.Event(), 0.1, None,
        hard_deadline_seconds=0.6)
    elapsed = time.monotonic() - started
    assert outcome == "deadline" and job.crawl_extended
    assert 0.55 <= elapsed < 1.2, elapsed


async def test_no_extension_without_recent_progress(monkeypatch):
    # Pages complete only every 0.5 s - slower than the 0.2 s progress window:
    # the crawl stops at the soft deadline even though the hard one is far.
    monkeypatch.setattr(jobs_module, "CRAWL_EXTEND_PROGRESS_WINDOW", 0.2)
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 5.0)
    monkeypatch.setattr(jobs_module, "run_pages", _paced_run_pages(0.5, 100))
    job = Job(job_id="slow", requested_url="https://s.ru/")
    started = time.monotonic()
    outcome = await JobManager()._supervised_crawl(
        job, [f"https://s.ru/{i}" for i in range(100)], asyncio.Event(), 0.3, None,
        hard_deadline_seconds=30.0)
    assert outcome == "deadline"
    assert time.monotonic() - started < 2.0


async def test_without_hard_deadline_the_soft_one_is_final(monkeypatch):
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 5.0)
    monkeypatch.setattr(jobs_module, "run_pages", _paced_run_pages(0.02, 1000))
    job = Job(job_id="legacy", requested_url="https://s.ru/")
    outcome = await JobManager()._supervised_crawl(
        job, [f"https://s.ru/{i}" for i in range(1000)], asyncio.Event(), 0.2)
    assert outcome == "deadline" and not job.crawl_extended


# --- §3: pages never reached are listed, never read as "no problems" --------

async def _run_partial(monkeypatch, checked: int, total: int) -> tuple[JobManager, Job]:
    monkeypatch.setattr(jobs_module, "CRAWL_BASE_SECONDS", 0.2)
    monkeypatch.setattr(jobs_module, "CRAWL_PER_PAGE_SECONDS", 0.0)
    monkeypatch.setattr(jobs_module, "CRAWL_HARD_PER_PAGE_SECONDS", 0.0)
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 30.0)
    urls = [f"https://s.ru/p{i}" for i in range(total)]

    async def fake_discover(url, **kw):
        return {"normalized_url": "https://s.ru/", "robots_url": None, "robots_found": True,
                "robots_sitemap_urls": [], "sitemap_urls": ["https://s.ru/sitemap.xml"],
                "sitemap_issues": [], "urls": urls, "limited": False,
                "access_blocked_status": None, "sitemap_declared_unfetched": False,
                "sitemap_not_found": False}

    async def fake_run_pages(urls, on_result, *, stop_event=None, image_ctx=None):
        for url in urls[:checked]:
            await on_result(PageResult(url=url, requested_url=url, status_code=200))
        if checked < total:
            await asyncio.sleep(10)   # the rest never gets its turn

    monkeypatch.setattr(jobs_module, "discover_audit_urls", fake_discover)
    monkeypatch.setattr(jobs_module, "run_pages", fake_run_pages)
    manager = JobManager()
    job = Job(job_id="partial", requested_url="https://s.ru/")
    await manager._run(job)
    return manager, job


async def test_status_lists_not_reached_pages_and_says_it_is_a_service_limit(monkeypatch):
    manager, job = await _run_partial(monkeypatch, checked=3, total=7)
    status = manager.status_model(job)
    assert status.status == "completed_partial"
    assert status.checked_urls == 3 and status.not_checked_count == 4
    assert status.not_checked_urls == [f"https://s.ru/p{i}" for i in range(3, 7)]
    assert "4 страниц не проверено" in status.partial_reason
    assert "ограничение сервиса" in status.partial_reason


async def test_report_summary_has_four_categories_coverage_and_a_not_checked_sheet(monkeypatch):
    _manager, job = await _run_partial(monkeypatch, checked=3, total=7)
    job.results.append(PageResult(url="https://s.ru/x", requested_url="https://s.ru/x",
                                  check_failed=True, check_reason="access_blocked", status_code=403))
    job.results.append(PageResult(url="https://s.ru/y", requested_url="https://s.ru/y",
                                  check_failed=True, check_reason="timeout"))
    wb = load_workbook(BytesIO(build_report_workbook(job)))
    summary = {r[0]: r[1] for r in wb["Сводка"].iter_rows(min_row=2, values_only=True) if r[0]}
    assert summary["Проверено успешно"] == "3"
    assert summary["С техническими ошибками"] == "1"
    assert summary["Не удалось проверить (доступ ограничен)"] == "1"
    assert summary["Не проверено (не дошла очередь)"].startswith("4")
    assert "по 3 проверенным страницам из 7 найденных" in summary["Meta"]
    assert "доступность изображений проверена" in summary["Images"]

    rows = list(wb["Не проверено"].iter_rows(min_row=2, values_only=True))
    assert [r[0] for r in rows] == [f"https://s.ru/p{i}" for i in range(3, 7)]
    assert all("лимиту времени" in r[1] for r in rows)
    problems = [r for r in wb["Проблемы"].iter_rows(min_row=2, values_only=True) if r[2] == "Не проверено"]
    assert {r[0] for r in problems} >= {f"https://s.ru/p{i}" for i in range(3, 7)}


async def test_full_audit_has_no_not_checked_sheet_and_fields_are_additive(monkeypatch):
    manager, job = await _run_partial(monkeypatch, checked=4, total=4)
    status = manager.status_model(job)
    assert status.status == "completed" and status.not_checked_count == 0 and status.not_checked_urls == []
    assert "Не проверено" not in load_workbook(BytesIO(build_report_workbook(job))).sheetnames
    blank = manager.status_model(Job(job_id="b", requested_url="https://s.ru/"))
    assert blank.not_checked_count == 0 and blank.not_checked_urls == []
