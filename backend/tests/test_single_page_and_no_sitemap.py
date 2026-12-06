"""F6 - deliberate single-page check; F7 - "no sitemap found" notice.

F6 (AuditRequest.single_page=True): discovery reads neither robots.txt nor
any sitemap, audits only the entered URL (the entry-page 401/403/429 check
stays), the job is marked single_page, is not blocked by and does not arm
the domain cooldown (per-IP limit stays), ends `completed`, and never shows
the F7 notice.

F7 (normal mode): sitemap_not_found is set only when no sitemap was declared
in robots.txt and none was fetched from the standard locations, so discovery
fell back to the entry page. Distinct from sitemap_declared_unfetched.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import audit, sitemap
from app import jobs as jobs_module
from app import main as main_module
from app.jobs import Job, JobManager
from app.models import AuditRequest, PageResult


@dataclass
class FakeFetchResult:
    url: str
    status_code: int = 200
    headers: dict | None = None
    content: bytes = b""

    def __post_init__(self):
        if self.headers is None:
            self.headers = {}


def _urlset(*paths, host="example.ru"):
    locs = "".join(f"<url><loc>https://{host}{p}</loc></url>" for p in paths)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'.encode()


async def _identity(url):
    return url


def _wire(monkeypatch, *, robots_text="", robots_found=True, entry_status=200, sitemaps=None):
    """sitemaps: url -> urlset bytes; any other sitemap URL -> 404."""
    calls = {"robots": 0, "sitemap": []}

    async def entry_fetch(url, **kwargs):
        return FakeFetchResult(url=url, status_code=entry_status,
                               headers={"content-type": "text/html"}, content=b"<html></html>")

    async def fake_robots(site_url):
        calls["robots"] += 1
        return ("https://example.ru/robots.txt", robots_found, robots_text)

    async def sitemap_fetch(url, **kwargs):
        calls["sitemap"].append(url)
        if sitemaps and url in sitemaps:
            return FakeFetchResult(url=url, headers={"content-type": "application/xml"}, content=sitemaps[url])
        raise HTTPException(status_code=404, detail="Not found")

    monkeypatch.setattr(audit, "validate_public_url", _identity)
    monkeypatch.setattr(audit, "safe_fetch", entry_fetch)
    monkeypatch.setattr(audit, "fetch_robots", fake_robots)
    monkeypatch.setattr(sitemap, "validate_public_url", _identity)
    monkeypatch.setattr(sitemap, "safe_fetch", sitemap_fetch)
    return calls


# ---------------------------------------------------------------- F6 discovery

async def test_single_page_discovery_skips_robots_and_sitemap(monkeypatch):
    calls = _wire(monkeypatch, robots_text="Sitemap: https://example.ru/sitemap.xml\n",
                  sitemaps={"https://example.ru/sitemap.xml": _urlset("/a", "/b")})
    d = await audit.discover_audit_urls("https://example.ru/page", single_page=True)
    assert calls["robots"] == 0 and calls["sitemap"] == []
    assert d["urls"] == ["https://example.ru/page"]
    assert d["robots_found"] is None and d["sitemap_urls"] == []
    assert d["sitemap_not_found"] is False and d["sitemap_declared_unfetched"] is False
    assert d["access_blocked_status"] is None


@pytest.mark.parametrize("status", [401, 403, 429])
async def test_single_page_keeps_entry_block_check(monkeypatch, status):
    calls = _wire(monkeypatch, entry_status=status)
    d = await audit.discover_audit_urls("https://example.ru/", single_page=True)
    assert d["access_blocked_status"] == status
    assert d["urls"] == []
    assert calls["robots"] == 0


async def test_default_discovery_is_unchanged_without_flag(monkeypatch):
    calls = _wire(monkeypatch, robots_text="Sitemap: https://example.ru/sitemap.xml\n",
                  sitemaps={"https://example.ru/sitemap.xml": _urlset("/a", "/b")})
    d = await audit.discover_audit_urls("https://example.ru/")
    assert calls["robots"] == 1
    assert d["urls"] == ["https://example.ru/a", "https://example.ru/b"]
    assert d["sitemap_not_found"] is False


# ---------------------------------------------------------------- F7 discovery

async def test_f7_no_robots_no_sitemap(monkeypatch):
    _wire(monkeypatch, robots_found=False)
    d = await audit.discover_audit_urls("https://example.ru/")
    assert d["sitemap_not_found"] is True
    assert d["robots_found"] is False
    assert d["urls"] == ["https://example.ru/"]
    assert d["sitemap_declared_unfetched"] is False


async def test_f7_robots_without_sitemap_line(monkeypatch):
    _wire(monkeypatch, robots_text="User-agent: *\nDisallow:\n")
    d = await audit.discover_audit_urls("https://example.ru/")
    assert d["sitemap_not_found"] is True
    assert d["robots_found"] is True
    assert d["robots_sitemap_urls"] == []


async def test_f7_off_when_declared_sitemap_unfetched(monkeypatch):
    _wire(monkeypatch, robots_text="Sitemap: https://example.ru/sitemap.xml\n")  # 404
    d = await audit.discover_audit_urls("https://example.ru/")
    assert d["sitemap_declared_unfetched"] is True
    assert d["sitemap_not_found"] is False


async def test_f7_off_when_default_location_sitemap_exists(monkeypatch):
    _wire(monkeypatch, robots_text="User-agent: *\n",
          sitemaps={"https://example.ru/sitemap.xml": _urlset("/a")})
    d = await audit.discover_audit_urls("https://example.ru/")
    assert d["urls"] == ["https://example.ru/a"]
    assert d["sitemap_not_found"] is False


async def test_f7_off_when_declared_sitemap_found(monkeypatch):
    _wire(monkeypatch, robots_text="Sitemap: https://example.ru/s.xml\n",
          sitemaps={"https://example.ru/s.xml": _urlset("/a", "/b")})
    d = await audit.discover_audit_urls("https://example.ru/")
    assert d["sitemap_not_found"] is False


async def test_f7_off_when_sitemap_exists_but_lists_no_pages_of_this_site(monkeypatch):
    # A sitemap was found (it just lists another host) - that is a Sitemap
    # module finding, not "no sitemap".
    _wire(monkeypatch, robots_text="User-agent: *\n",
          sitemaps={"https://example.ru/sitemap.xml": _urlset("/a", host="other.ru")})
    d = await audit.discover_audit_urls("https://example.ru/")
    assert d["urls"] == ["https://example.ru/"]
    assert d["sitemap_not_found"] is False


# ---------------------------------------------------------------- JobManager._run

def _wire_run(monkeypatch, discovered_extra: dict, seen: dict | None = None):
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 30.0)

    async def discover(url, **kwargs):
        if seen is not None:
            seen["kwargs"] = kwargs
        base = {
            "normalized_url": "https://example.ru/", "robots_url": None, "robots_found": False,
            "robots_sitemap_urls": [], "sitemap_urls": [], "sitemap_issues": [],
            "urls": ["https://example.ru/"], "limited": False, "access_blocked_status": None,
            "sitemap_declared_unfetched": False, "sitemap_not_found": False,
        }
        base.update(discovered_extra)
        return base

    async def run_pages(urls, on_result, *, stop_event=None, image_ctx=None):
        for u in urls:
            await on_result(PageResult(url=u, requested_url=u, status_code=200))

    monkeypatch.setattr(jobs_module, "discover_audit_urls", discover)
    monkeypatch.setattr(jobs_module, "run_pages", run_pages)


async def test_run_single_page_status_completed_and_flag_passed(monkeypatch):
    seen = {}
    # Even if discovery reported "no sitemap", single-page mode never shows F7.
    _wire_run(monkeypatch, {"sitemap_not_found": True}, seen)
    manager = JobManager()
    job = Job(job_id="sp", requested_url="https://example.ru/", single_page=True)
    await manager._run(job)
    assert seen["kwargs"] == {"single_page": True}
    status = manager.status_model(job)
    assert status.status == "completed"
    assert status.single_page is True
    assert status.sitemap_not_found is False
    assert status.partial_reason is None


async def test_run_normal_mode_calls_discovery_without_kwargs(monkeypatch):
    seen = {}
    _wire_run(monkeypatch, {}, seen)
    manager = JobManager()
    job = Job(job_id="n", requested_url="https://example.ru/")
    await manager._run(job)
    assert seen["kwargs"] == {}
    assert manager.status_model(job).single_page is False


async def test_run_f7_is_completed_with_flag(monkeypatch):
    _wire_run(monkeypatch, {"sitemap_not_found": True, "robots_found": True})
    manager = JobManager()
    job = Job(job_id="f7", requested_url="https://example.ru/")
    await manager._run(job)
    status = manager.status_model(job)
    assert status.status == "completed"
    assert status.sitemap_not_found is True
    assert status.robots_found is True
    assert status.partial_reason is None


async def test_run_declared_unfetched_stays_partial_without_f7(monkeypatch):
    _wire_run(monkeypatch, {"sitemap_declared_unfetched": True,
                            "robots_sitemap_urls": ["https://example.ru/sitemap.xml"],
                            "sitemap_issues": ["https://example.ru/sitemap.xml: 404"]})
    manager = JobManager()
    job = Job(job_id="du", requested_url="https://example.ru/")
    await manager._run(job)
    status = manager.status_model(job)
    assert status.status == "completed_partial"
    assert status.sitemap_not_found is False


# ---------------------------------------------------------------- cooldown

async def _noop_run(self, job) -> None:
    return None


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(JobManager, "_run", _noop_run)
    return JobManager()


async def test_single_page_bypasses_existing_domain_cooldown(manager):
    await manager.create("https://example.ru/", client_ip="1.1.1.1")
    job = await manager.create("https://example.ru/contacts", client_ip="1.1.1.1", single_page=True)
    assert job.single_page is True


async def test_single_page_does_not_arm_cooldown(manager):
    await manager.create("https://example.ru/", client_ip="1.1.1.1", single_page=True)
    assert "example.ru" not in manager._domain_cooldowns
    job = await manager.create("https://example.ru/", client_ip="1.1.1.1")  # full audit allowed
    assert job.single_page is False
    assert "example.ru" in manager._domain_cooldowns


async def test_normal_audit_still_blocked_by_cooldown(manager):
    await manager.create("https://example.ru/", client_ip="1.1.1.1")
    with pytest.raises(HTTPException) as exc_info:
        await manager.create("https://example.ru/", client_ip="1.1.1.1")
    assert exc_info.value.status_code == 429


async def test_single_page_still_subject_to_per_ip_limit(manager):
    for _ in range(jobs_module.RATE_LIMIT_AUDITS):
        await manager.create("https://example.ru/", client_ip="1.1.1.1", single_page=True)
    with pytest.raises(HTTPException) as exc_info:
        await manager.create("https://example.ru/", client_ip="1.1.1.1", single_page=True)
    assert exc_info.value.status_code == 429


async def test_single_page_still_recorded_in_stats_with_site(manager, monkeypatch):
    recorded = []
    monkeypatch.setattr(jobs_module.stats, "record_created",
                        lambda job_id, site, source, created_at: recorded.append(site))
    await manager.create("https://example.ru/", client_ip="1.1.1.1", single_page=True)
    assert recorded == ["example.ru"]


# ---------------------------------------------------------------- API (additive)

def test_model_default_is_false_for_old_clients():
    assert AuditRequest(url="https://example.ru").single_page is False
    assert AuditRequest(url="https://example.ru", single_page=True).single_page is True


@pytest.mark.parametrize("body,expected", [
    ({"url": "https://example.ru/"}, False),                       # old client
    ({"url": "https://example.ru/", "source": "general"}, False),
    ({"url": "https://example.ru/", "single_page": True}, True),
])
def test_api_passes_single_page_flag(monkeypatch, body, expected):
    seen = {}

    async def fake_create(url, *, client_ip, source=None, single_page=False):
        seen["single_page"] = single_page
        return Job(job_id="x", requested_url=url)

    monkeypatch.setattr(main_module.job_manager, "create", fake_create)
    with TestClient(main_module.app) as client:
        resp = client.post("/api/audits", json=body)
    assert resp.status_code == 202
    assert seen["single_page"] is expected


def test_status_model_new_fields_default_false():
    manager = JobManager()
    status = manager.status_model(Job(job_id="d", requested_url="https://example.ru/"))
    dumped = status.model_dump()
    assert dumped["single_page"] is False and dumped["sitemap_not_found"] is False
