"""Task 2 - audit resilience regressions:

- data:-URI images (lazy-load placeholders, anti-bot spinners) used to crash
  the whole audit ("Audit failed") via normalize_public_url -> .port ValueError;
- other non-http(s) schemes in <img src> must be skipped without a crash;
- one unexpectedly failing image must never fail the page or the audit;
- IDN (Cyrillic) hosts must go on the wire as punycode (no UnicodeEncodeError);
- a `failed` job lifts its domain cooldown, completed/partial ones keep it.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import HTTPException

from app import audit as audit_module
from app import fetcher
from app import jobs as jobs_module
from app import security
from app.analyzers import images as images_module
from app.analyzers.images import ImageAuditContext, analyze_images
from app.fetcher import FetchResult
from app.htmlmeta import MetadataParser
from app.jobs import Job, JobManager
from app.models import PageResult
from app.security import normalize_public_url, to_ascii_hostname

GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


def parse(html: str) -> MetadataParser:
    p = MetadataParser()
    p.feed(html)
    return p


def forbid_network(monkeypatch, calls):
    async def fake_safe_fetch(url, **kw):
        calls.append(url)
        return FetchResult(url=url, status_code=200,
                           headers=httpx.Headers({"content-type": "image/png"}), content=b"")

    monkeypatch.setattr(images_module, "safe_fetch", fake_safe_fetch)


# ---------------------------------------------------------------- Fix 1

@pytest.mark.parametrize("raw", [
    GIF,
    "data:image/png;base64,iVBORw0KGgo=",
    "javascript:alert(1)",
    "blob:https://site.ru/123",
    "about:blank",
    "mailto:a@b.ru",
    "ftp://example.ru/",
])
def test_normalize_rejects_foreign_schemes_with_http_exception(raw):
    with pytest.raises(HTTPException) as exc_info:
        normalize_public_url(raw)
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Only HTTP and HTTPS are allowed"


@pytest.mark.parametrize("raw", [
    "https://example.ru:abc/",
    "https://example.ru:99999999/",
    "example.ru:-1/",
])
def test_normalize_bad_port_is_http_exception_not_value_error(raw):
    with pytest.raises(HTTPException) as exc_info:
        normalize_public_url(raw)
    assert exc_info.value.status_code == 400


def test_normalize_still_adds_https_to_bare_host_and_host_port():
    assert normalize_public_url("example.ru") == "https://example.ru/"
    assert normalize_public_url("example.ru/a?b=1") == "https://example.ru/a?b=1"
    assert normalize_public_url("example.ru:443/x") == "https://example.ru:443/x"
    assert normalize_public_url("HTTP://Example.ru/") == "http://example.ru/"
    with pytest.raises(HTTPException):
        normalize_public_url("example.ru:8080")


# ---------------------------------------------------------------- Fix 2/3

async def test_data_uri_image_is_inline_no_network_no_errors(monkeypatch):
    calls = []
    forbid_network(monkeypatch, calls)
    html = f'<img src="{GIF}" alt="x" width="1" height="1"><img src="/real.png" alt="y" width="1" height="1">'
    data = await analyze_images(parse(html), "https://site.ru/", ImageAuditContext())

    assert calls == ["https://site.ru/real.png"], "data: must never touch the network"
    inline = [it for it in data.items if it.src is None]
    assert len(inline) == 1
    item = inline[0]
    assert item.checked is False
    assert item.format_guess == "GIF"
    assert "data:" in item.availability_note and "не проверяется" in item.availability_note
    assert item.errors == []
    assert data.errors == []
    assert data.total == 2


async def test_data_uri_svg_format_and_long_payload_is_truncated(monkeypatch):
    forbid_network(monkeypatch, [])
    raw = "data:image/svg+xml;base64," + "A" * 5000
    data = await analyze_images(parse(f'<img src="{raw}" alt="" width="1" height="1">'),
                                "https://site.ru/", ImageAuditContext())
    item = data.items[0]
    assert item.format_guess == "SVG"
    assert len(item.raw_src) < 100


@pytest.mark.parametrize("raw", ["blob:https://site.ru/1", "about:blank", "javascript:void(0)", "JAVASCRIPT:x"])
async def test_other_non_http_schemes_are_skipped(monkeypatch, raw):
    calls = []
    forbid_network(monkeypatch, calls)
    data = await analyze_images(parse(f'<img src="{raw}" alt="x"><img src="/ok.png" alt="x" width="1" height="1">'),
                                "https://site.ru/", ImageAuditContext())
    assert calls == ["https://site.ru/ok.png"]
    assert [it.src for it in data.items] == ["https://site.ru/ok.png"]
    assert data.errors == []


async def test_data_and_foreign_srcset_candidates_are_skipped(monkeypatch):
    calls = []
    forbid_network(monkeypatch, calls)
    html = f'<img src="/a.png" alt="x" width="1" height="1" srcset="{GIF} 1x, blob:x 2x, /a2.png 3x">'
    data = await analyze_images(parse(html), "https://site.ru/", ImageAuditContext())
    assert sorted(calls) == ["https://site.ru/a.png", "https://site.ru/a2.png"]
    assert data.errors == []


def test_parse_srcset_keeps_commas_inside_urls():
    p = images_module._parse_srcset
    assert p("/a.png 1x, /b.png 2x") == ["/a.png", "/b.png"]
    assert p("/a.png,/b.png") == ["/a.png,/b.png"]  # per spec: one URL with a comma
    assert p("/a.png, /b.png") == ["/a.png", "/b.png"]
    assert p(f"{GIF} 1x, /b.png 2x") == [GIF, "/b.png"]
    assert p("/a.png 100w,\n  /b.png 200w") == ["/a.png", "/b.png"]
    assert p("") == []


async def test_resolve_value_error_does_not_crash(monkeypatch):
    forbid_network(monkeypatch, [])

    def broken(raw):
        raise ValueError("boom")

    monkeypatch.setattr(images_module, "normalize_public_url", broken)
    data = await analyze_images(parse('<img src="/a.png" alt="x">'), "https://site.ru/", ImageAuditContext())
    assert data.items[0].src is None
    assert data.items[0].availability_note == "некорректный URL изображения"


async def test_unexpected_error_on_one_image_does_not_fail_page(monkeypatch):
    forbid_network(monkeypatch, [])
    real_guess = images_module._guess_format

    def flaky_guess(url):
        if url and "bad" in url:
            raise RuntimeError("unexpected")
        return real_guess(url)

    monkeypatch.setattr(images_module, "_guess_format", flaky_guess)
    html = '<img src="/bad.png" alt="x"><img src="/good.png" alt="x" width="1" height="1">'
    data = await analyze_images(parse(html), "https://site.ru/", ImageAuditContext())
    assert "https://site.ru/good.png" in [it.src for it in data.items]


async def test_unexpected_error_in_availability_is_inconclusive(monkeypatch):
    async def exploding(url, **kw):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(images_module, "safe_fetch", exploding)
    data = await analyze_images(parse('<img src="/a.png" alt="x" width="1" height="1">'),
                                "https://site.ru/", ImageAuditContext())
    assert data.items[0].availability_note.startswith("не удалось определить")
    assert data.errors == []


ANTIBOT_HTML = f"""<!doctype html><html><head><title>Проверка браузера</title></head>
<body><div class="spinner"><img src="{GIF}"></div>
<p>Подождите, идёт проверка...</p></body></html>""".encode()


async def test_antibot_stub_page_does_not_fail_the_audit(monkeypatch):
    """End to end through JobManager._run + the real analyze_page: an
    anti-bot stub with a data:-spinner used to end in "Audit failed"."""
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 30.0)

    async def fake_discover(url):
        return {
            "normalized_url": "https://example.ru/", "robots_url": "https://example.ru/robots.txt",
            "robots_found": True, "robots_sitemap_urls": [], "sitemap_urls": [],
            "sitemap_issues": [], "urls": ["https://example.ru/", "https://example.ru/b"],
            "limited": False, "access_blocked_status": None,
        }

    async def fake_page_fetch(url, **kw):
        return FetchResult(url=url, status_code=200,
                           headers=httpx.Headers({"content-type": "text/html; charset=utf-8"}),
                           content=ANTIBOT_HTML)

    image_calls = []
    forbid_network(monkeypatch, image_calls)
    monkeypatch.setattr(jobs_module, "discover_audit_urls", fake_discover)
    monkeypatch.setattr(audit_module, "safe_fetch", fake_page_fetch)

    manager = JobManager()
    job = Job(job_id="antibot", requested_url="https://example.ru/")
    await manager._run(job)

    assert job.status == "completed", (job.status, job.error)
    assert job.error is None
    assert job.checked_urls == 2
    assert image_calls == []
    for result in job.results:
        assert result.images is not None
        assert result.images.errors == []
        assert result.images.items[0].availability_note.startswith("встроенное изображение")


# ---------------------------------------------------------------- Fix 4

def test_to_ascii_hostname():
    assert to_ascii_hostname("example.ru") == "example.ru"
    assert to_ascii_hostname("пример.рф") == "xn--e1afmkfd.xn--p1ai"
    assert to_ascii_hostname("www.сайт.рф") == "www.xn--80aswg.xn--p1ai"


async def test_idn_host_goes_on_the_wire_as_punycode(monkeypatch):
    resolved = []

    async def fake_resolve(url):
        resolved.append(url)
        return ["203.0.113.10"]

    monkeypatch.setattr(fetcher, "resolve_and_validate_host", fake_resolve)
    built = []

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def build_request(self, method, url, headers=None, extensions=None):
            # Like httpx: header values must be ASCII-encodable.
            for v in (headers or {}).values():
                v.encode("ascii")
            built.append((url, headers, extensions))
            return (url, headers)

        async def send(self, request, stream=False):
            class R:
                status_code = 301 if len(built) == 1 else 200
                headers = ({"location": "https://www.пример.рф/b"} if len(built) == 1
                           else {"content-type": "text/html"})

                async def aiter_bytes(self):
                    yield b"ok"

                async def aclose(self):
                    pass

            return R()

    monkeypatch.setattr(fetcher.httpx, "AsyncClient", Client)
    result = await fetcher.safe_fetch("https://пример.рф/a", max_bytes=1000)

    assert result.content == b"ok"
    assert built[0][1]["Host"] == "xn--e1afmkfd.xn--p1ai"
    assert built[0][2]["sni_hostname"] == "xn--e1afmkfd.xn--p1ai"
    assert built[1][1]["Host"] == "www.xn--e1afmkfd.xn--p1ai"
    assert built[1][2]["sni_hostname"] == "www.xn--e1afmkfd.xn--p1ai"
    assert len(resolved) == 2


async def test_idn_dns_lookup_uses_ascii_hostname(monkeypatch):
    seen = []

    async def fake_getaddrinfo(host, port, **kw):
        seen.append(host)
        return [(None, None, None, None, ("93.184.216.34", port))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    assert await security.resolve_and_validate_host("https://пример.рф/") == ["93.184.216.34"]
    assert seen == ["xn--e1afmkfd.xn--p1ai"]


def test_unencodable_hostname_is_clean_400():
    with pytest.raises(HTTPException) as exc_info:
        to_ascii_hostname("a" * 70 + ".рф")  # label longer than 63 chars
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------- Fix 5

def _manager_with_outcome(monkeypatch, status):
    """Real _run, with discovery/pages faked so the job ends in `status`."""
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 30.0)

    async def fake_discover(url):
        if status == "failed":
            raise HTTPException(status_code=400, detail="Hostname cannot be resolved")
        return {
            "normalized_url": "https://example.ru/", "robots_url": None, "robots_found": False,
            "robots_sitemap_urls": [], "sitemap_urls": [], "sitemap_issues": [],
            "urls": ["https://example.ru/"], "limited": False, "access_blocked_status": None,
        }

    async def fake_run_pages(urls, on_result, *, stop_event=None, image_ctx=None):
        await on_result(PageResult(url=urls[0], requested_url=urls[0], status_code=200))
        if status == "completed_partial":
            await asyncio.sleep(10)

    if status == "completed_partial":
        monkeypatch.setattr(jobs_module, "CRAWL_BASE_SECONDS", 0.05)
        monkeypatch.setattr(jobs_module, "CRAWL_PER_PAGE_SECONDS", 0.0)
        monkeypatch.setattr(jobs_module, "CRAWL_MAX_SECONDS", 0.05)

    monkeypatch.setattr(jobs_module, "discover_audit_urls", fake_discover)
    monkeypatch.setattr(jobs_module, "run_pages", fake_run_pages)
    return JobManager()


async def _wait_done(job):
    for _ in range(200):
        if job.status in {"failed", "completed", "completed_partial"}:
            # let the _run finally (cooldown release) finish
            await asyncio.sleep(0.01)
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"job did not finish: {job.status}")


async def test_failed_job_lifts_domain_cooldown(monkeypatch):
    manager = _manager_with_outcome(monkeypatch, "failed")
    job = await manager.create("https://example.ru/", client_ip="1.1.1.1")
    await _wait_done(job)
    assert job.status == "failed"
    assert "example.ru" not in manager._domain_cooldowns

    job2 = await manager.create("https://example.ru/", client_ip="1.1.1.1")
    assert job2.job_id != job.job_id


async def test_crash_failed_job_lifts_domain_cooldown(monkeypatch):
    manager = _manager_with_outcome(monkeypatch, "completed")

    async def crash(url):
        raise ValueError("unexpected")

    monkeypatch.setattr(jobs_module, "discover_audit_urls", crash)
    job = await manager.create("https://example.ru/", client_ip="1.1.1.1")
    await _wait_done(job)
    assert (job.status, job.error) == ("failed", "Audit failed")
    await manager.create("https://example.ru/", client_ip="1.1.1.1")


@pytest.mark.parametrize("status", ["completed", "completed_partial"])
async def test_completed_jobs_keep_domain_cooldown(monkeypatch, status):
    manager = _manager_with_outcome(monkeypatch, status)
    job = await manager.create("https://example.ru/", client_ip="1.1.1.1")
    await _wait_done(job)
    assert job.status == status

    with pytest.raises(HTTPException) as exc_info:
        await manager.create("https://example.ru/", client_ip="1.1.1.1")
    assert exc_info.value.status_code == 429


async def test_failed_job_does_not_lift_a_newer_cooldown_stamp(monkeypatch):
    manager = JobManager()
    job = Job(job_id="old", requested_url="https://example.ru/", status="failed",
              cooldown_key="example.ru", cooldown_started=1.0)
    manager._domain_cooldowns["example.ru"] = 2.0  # armed by a later audit
    await manager._release_cooldown_if_failed(job)
    assert manager._domain_cooldowns["example.ru"] == 2.0
