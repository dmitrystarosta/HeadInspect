"""Task 2b - malformed URLs in Canonical / Sitemap never fail the audit, and
an unexpected error in one analyzer never takes down the page or the other
modules.

Before the fix, <link rel="canonical" href="https://site.ru:abc/"> (bad /
out-of-range port) or href="http://[bad/" (unterminated IPv6 literal) raised
a bare ValueError from analyze_canonical, which audit._fetch_and_analyze did
not catch, so the whole audit ended as "Audit failed".
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx
import pytest

from app import audit as audit_module
from app import jobs as jobs_module
from app import sitemap
from app.analyzers import images as images_module
from app.analyzers.canonical import analyze_canonical
from app.fetcher import FetchResult
from app.htmlmeta import MetadataParser
from app.jobs import Job, JobManager
from app.urlnorm import canonical_equiv_key, urls_equivalent

BAD_HREFS = [
    "https://example.ru:abc/",
    "https://example.ru:99999/",
    "http://[bad/",
    "//[::1/x",
]


def _canon(html: str = "", headers=None, url: str = "https://example.ru/"):
    p = MetadataParser()
    p.feed(html)
    return analyze_canonical(p, headers or {}, url, url)


@pytest.mark.parametrize("href", ["https://example.ru:abc/", "https://example.ru:99999/", "http://ex.ru:-1/"])
def test_canonical_equiv_key_bad_port_is_none(href):
    assert canonical_equiv_key(href) is None
    assert urls_equivalent(href, "https://example.ru/") is False


@pytest.mark.parametrize("href", BAD_HREFS)
def test_bad_canonical_in_html_is_module_error_not_crash(href):
    data = _canon(f'<link rel="canonical" href="{href}">')
    assert any("Некорректный URL в canonical" in e for e in data.errors), data.errors


@pytest.mark.parametrize("href", BAD_HREFS)
def test_bad_canonical_in_link_header_is_module_error_not_crash(href):
    data = _canon(headers={"link": f'<{href}>; rel="canonical"'})
    assert any("Некорректный URL в canonical" in e for e in data.errors), data.errors


def test_bad_base_href_is_ignored_not_crash():
    data = _canon('<base href="http://[bad/"><link rel="canonical" href="/page">')
    assert data.base_href_used is False
    assert not any("Некорректный" in e for e in data.errors)


def test_bad_canonical_mixed_with_valid_one_still_reports():
    data = _canon('<link rel="canonical" href="https://example.ru/">',
                  headers={"link": '<https://example.ru:abc/>; rel="canonical"'})
    assert any("Некорректный URL в canonical" in e for e in data.errors)


# ------------------------------------------------------------ end to end

def _page_html(canonical_href: str) -> bytes:
    return (f'<html><head><title>Т</title><link rel="canonical" href="{canonical_href}">'
            f'</head><body></body></html>').encode()


def _install_site(monkeypatch, pages: dict[str, bytes]):
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 30.0)

    async def fake_discover(url):
        return {
            "normalized_url": "https://example.ru/", "robots_url": None, "robots_found": False,
            "robots_sitemap_urls": [], "sitemap_urls": [], "sitemap_issues": [],
            "urls": list(pages), "limited": False, "access_blocked_status": None,
        }

    async def fake_fetch(url, **kw):
        return FetchResult(url=url, status_code=200,
                           headers=httpx.Headers({"content-type": "text/html; charset=utf-8"}),
                           content=pages[url])

    async def no_head(url, **kw):  # no images on these pages anyway
        raise AssertionError("unexpected image HEAD")

    monkeypatch.setattr(jobs_module, "discover_audit_urls", fake_discover)
    monkeypatch.setattr(audit_module, "safe_fetch", fake_fetch)
    monkeypatch.setattr(images_module, "safe_fetch", no_head)


@pytest.mark.parametrize("href", BAD_HREFS)
async def test_bad_canonical_does_not_fail_the_audit(monkeypatch, href):
    """Through JobManager._run, real analyze_page and real resolve_canonicals."""
    _install_site(monkeypatch, {
        "https://example.ru/": _page_html(href),
        "https://example.ru/b": _page_html("https://example.ru/b"),
    })
    job = Job(job_id="bad-canonical", requested_url="https://example.ru/")
    await JobManager()._run(job)

    assert job.status == "completed", (job.status, job.error)
    by_url = {r.url: r for r in job.results}
    assert any("Некорректный URL в canonical" in e for e in by_url["https://example.ru/"].canonical.errors)
    assert by_url["https://example.ru/b"].canonical.is_self is True


async def test_one_analyzer_crashing_does_not_take_down_the_others(monkeypatch):
    _install_site(monkeypatch, {"https://example.ru/": _page_html("https://example.ru/")})

    def boom(*a, **kw):
        raise RuntimeError("unexpected analyzer bug")

    monkeypatch.setattr(audit_module, "analyze_schema", boom)
    job = Job(job_id="schema-crash", requested_url="https://example.ru/")
    await JobManager()._run(job)

    assert job.status == "completed", (job.status, job.error)
    page = job.results[0]
    assert any("Schema.org" in e and "не удалось проанализировать" in e for e in page.schema_data.errors)
    # Other modules still filled in.
    assert page.title == "Т"
    assert page.canonical.is_self is True
    assert page.meta is not None and page.images is not None


@pytest.mark.parametrize("target", ["analyze_open_graph", "analyze_images", "analyze_meta", "analyze_canonical"])
async def test_each_analyzer_is_isolated(monkeypatch, target):
    _install_site(monkeypatch, {"https://example.ru/": _page_html("https://example.ru/")})

    async def aboom(*a, **kw):
        raise RuntimeError("unexpected analyzer bug")

    def boom(*a, **kw):
        raise RuntimeError("unexpected analyzer bug")

    monkeypatch.setattr(audit_module, target, aboom if target in {"analyze_open_graph", "analyze_images"} else boom)
    job = Job(job_id="iso-" + target, requested_url="https://example.ru/")
    await JobManager()._run(job)
    assert job.status == "completed", (job.status, job.error)
    page = job.results[0]
    assert page.title == "Т"
    all_errors = (page.errors + page.meta.errors + page.schema_data.errors
                  + page.canonical.errors + page.images.errors)
    assert any("не удалось проанализировать" in e for e in all_errors)


# ------------------------------------------------------------ sitemap

@dataclass
class FakeFetchResult:
    url: str
    status_code: int = 200
    headers: dict | None = None
    content: bytes = b""


BAD_LOC_URLSET = b"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.ru/ok</loc></url>
  <url><loc>https://example.ru:abc/bad-port</loc></url>
  <url><loc>https://example.ru:99999/out-of-range</loc></url>
  <url><loc>http://[bad/ipv6</loc></url>
  <url><loc>data:text/html,hello</loc></url>
  <url><loc>javascript:alert(1)</loc></url>
  <url><loc>https://example.ru/ok2</loc></url>
</urlset>"""

BAD_INDEX = b"""<?xml version="1.0"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.ru:abc/s1.xml</loc></sitemap>
  <sitemap><loc>http://[bad/s2.xml</loc></sitemap>
  <sitemap><loc>data:application/xml,x</loc></sitemap>
  <sitemap><loc>https://example.ru/good.xml</loc></sitemap>
</sitemapindex>"""


async def test_sitemap_bad_locs_are_skipped(monkeypatch):
    async def fetch(url, **kw):
        return FakeFetchResult(url=url, content=BAD_LOC_URLSET, headers={"content-type": "application/xml"})

    monkeypatch.setattr(sitemap, "safe_fetch", fetch)

    async def validate(url):
        return url

    monkeypatch.setattr(sitemap, "validate_public_url", validate)
    pages, _processed, _limited, _issues = await sitemap.discover_urls(
        "https://example.ru/", ["https://example.ru/sitemap.xml"], site_host="example.ru")
    assert pages == ["https://example.ru/ok", "https://example.ru/ok2"]


async def test_sitemap_index_bad_child_locs_are_skipped(monkeypatch):
    fetched = []

    async def fetch(url, **kw):
        fetched.append(url)
        body = BAD_INDEX if url.endswith("/sitemap.xml") else BAD_LOC_URLSET
        return FakeFetchResult(url=url, content=body, headers={"content-type": "application/xml"})

    monkeypatch.setattr(sitemap, "safe_fetch", fetch)

    async def validate(url):  # real syntactic checks, no DNS
        return sitemap.normalize_public_url(url)

    monkeypatch.setattr(sitemap, "validate_public_url", validate)
    pages, _processed, _limited, _issues = await sitemap.discover_urls(
        "https://example.ru/", ["https://example.ru/sitemap.xml"], site_host="example.ru")
    assert fetched == ["https://example.ru/sitemap.xml", "https://example.ru/good.xml"]
    assert pages == ["https://example.ru/ok", "https://example.ru/ok2"]
