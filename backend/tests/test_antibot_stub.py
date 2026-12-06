"""F1 - anti-bot challenge stub detection: positives (serverspace-like JS
challenge, Cloudflare, DDoS-Guard) and, just as important, negatives (thin
page, 1-2 page site, SPA shell, ordinary site, ordinary Cloudflare site).
"""
from __future__ import annotations

import httpx
import pytest

from app import antibot
from app import audit as audit_module
from app import jobs as jobs_module
from app.analyzers import images as images_module
from app.fetcher import FetchResult
from app.jobs import Job, JobManager
from app.models import AuditJobStatus, PageResult

# --- fixtures: what real challenge pages look like ---------------------------

SERVERSPACE_LIKE = (
    '<html><head><meta name="robots" content="noindex, noarchive" />'
    '<style>.gorizontal-vertikal {position: absolute;width: 66px;}</style></head>'
    '<body><div class="gorizontal-vertikal"><img src="data:image/gif;base64,R0lGODlhQgBCAPMAAP" /></div>'
    '<script>var utm_set = null; function get_jhash(b){var x=123456789;return x;}'
    'function get_param(store){return document.cookie.indexOf("__js_p_");}</script></body></html>'
)

CLOUDFLARE = (
    '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title>'
    '<meta name="robots" content="noindex,nofollow"></head><body>'
    '<div class="main-wrapper"><noscript>Enable JavaScript and cookies to continue</noscript></div>'
    '<script>(function(){window._cf_chl_opt={cvId: "3",cZone: "example.ru"};'
    'var a=document.createElement("script");a.src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1";'
    '})();</script></body></html>'
)

DDOS_GUARD = (
    '<!DOCTYPE html><html><head><title>DDoS-Guard</title></head><body>'
    '<div id="ddg-loader"></div><script src="/.well-known/ddos-guard/check?context=free_splash"></script>'
    '</body></html>'
)

CLOUDFLARE_RU = '<html><head><title>Один момент…</title></head><body><script>window._cf_chl_opt={}</script></body></html>'

THIN_NORMAL = '<html><head><title>Контакты</title></head><body><p>Тел. +7 900 000-00-00</p></body></html>'

SPA_SHELL = (
    '<!doctype html><html><head><meta charset="utf-8"><title>Shop</title>'
    '<script type="module" src="/assets/index-4f2a.js"></script></head>'
    '<body><div id="root"></div></body></html>'
)


def normal_page(n: int) -> str:
    text = " ".join(f"Абзац {n} с описанием услуг компании и её преимуществ." for _ in range(20))
    links = "".join(f'<a href="/p{i}">Раздел {i}</a>' for i in range(8))
    return f"<html><head><title>Страница {n}</title></head><body><nav>{links}</nav><p>{text}</p></body></html>"


NORMAL_CF_SITE = (  # ordinary page served by Cloudflare with Bot Fight Mode JS detections
    normal_page(1).replace(
        "</body>", '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></body>'
    )
)


def sig(html: str, headers=None):
    return antibot.inspect_page(html.encode(), headers or {}, html)


def page(url: str, html: str | None, *, status=200, headers=None, failed=False) -> PageResult:
    p = PageResult(url=url, requested_url=url, status_code=status, check_failed=failed)
    p._antibot = sig(html, headers) if html is not None else None
    return p


# --- per-page signals ----------------------------------------------------------

@pytest.mark.parametrize("html,label", [
    (SERVERSPACE_LIKE, "js-challenge"),
    (CLOUDFLARE, "cloudflare"),
    (CLOUDFLARE_RU, "cloudflare"),
    (DDOS_GUARD, "ddos-guard"),
])
def test_known_challenge_pages_have_marker_and_are_thin(html, label):
    s = sig(html)
    assert s["marker"] == label
    assert s["thin"] is True


def test_cf_mitigated_header_is_a_marker():
    assert sig("<html><body></body></html>", {"cf-mitigated": "challenge"})["marker"] == "cloudflare"


@pytest.mark.parametrize("html,headers", [
    (THIN_NORMAL, {}),
    (SPA_SHELL, {}),
    (normal_page(1), {"server": "cloudflare"}),     # Server: cloudflare alone is NOT a marker
    (NORMAL_CF_SITE, {"server": "cloudflare"}),     # jsd script is NOT a marker
])
def test_ordinary_pages_have_no_marker(html, headers):
    assert sig(html, headers)["marker"] is None


def test_spa_shell_is_thin_but_not_stub_like():
    s = sig(SPA_SHELL)
    assert s["thin"] is True and s["stub_like"] is False   # has a title and an external bundle


def test_large_pages_are_not_inspected():
    big = "<html><body>" + "x" * (antibot.STUB_MAX_BYTES + 1) + "</body></html>"
    assert sig(big) is None


# --- audit-level decision: positives ------------------------------------------

@pytest.mark.parametrize("html,label", [
    (SERVERSPACE_LIKE, "js-challenge"),
    (CLOUDFLARE, "cloudflare"),
    (DDOS_GUARD, "ddos-guard"),
])
def test_single_page_audit_on_a_challenge_page_is_flagged(html, label):
    # serverspace.ru: robots/sitemap are stubbed too, so only 1 page is audited.
    assert antibot.detect_stub([page("https://s.ru/", html)]) == (True, label)


def test_identical_markerless_stub_on_several_urls_is_flagged():
    stub = '<html><body><div class="spin"><img src="data:image/gif;base64,AAA"></div><script>go()</script></body></html>'
    pages = [page(f"https://s.ru/p{i}", stub) for i in range(3)]
    assert antibot.detect_stub(pages) == (True, "identical")


def test_challenge_on_most_pages_is_flagged():
    pages = [page(f"https://s.ru/p{i}", CLOUDFLARE) for i in range(3)] + [page("https://s.ru/ok", normal_page(1))]
    assert antibot.detect_stub(pages) == (True, "cloudflare")


# --- audit-level decision: negatives ------------------------------------------

def test_one_thin_page_without_marker_is_not_enough():
    stub_like = '<html><body><img src="data:image/gif;base64,AAA"><script>x()</script></body></html>'
    assert antibot.detect_stub([page("https://s.ru/", stub_like)]) == (False, None)


def test_small_one_or_two_page_sites_are_not_flagged():
    assert antibot.detect_stub([page("https://s.ru/", THIN_NORMAL)]) == (False, None)
    two = [page("https://s.ru/", THIN_NORMAL), page("https://s.ru/contacts", THIN_NORMAL)]
    assert antibot.detect_stub(two) == (False, None)  # identical but has a title -> not stub_like


def test_spa_with_identical_shell_on_every_url_is_not_flagged():
    pages = [page(f"https://spa.ru/r{i}", SPA_SHELL) for i in range(10)]
    assert antibot.detect_stub(pages) == (False, None)


def test_ordinary_site_and_ordinary_cloudflare_site_are_not_flagged():
    assert antibot.detect_stub([page(f"https://s.ru/{i}", normal_page(i)) for i in range(5)]) == (False, None)
    cf = [page(f"https://s.ru/{i}", NORMAL_CF_SITE, headers={"server": "cloudflare"}) for i in range(5)]
    assert antibot.detect_stub(cf) == (False, None)


def test_occasional_challenge_page_among_normal_ones_is_not_flagged():
    pages = [page("https://s.ru/x", CLOUDFLARE)] + [page(f"https://s.ru/{i}", normal_page(i)) for i in range(3)]
    assert antibot.detect_stub(pages) == (False, None)


def test_failed_and_non_2xx_pages_are_ignored():
    pages = [
        page("https://s.ru/a", CLOUDFLARE, status=403),                  # access_blocked territory
        page("https://s.ru/b", None, status=None, failed=True),
        page("https://s.ru/c", normal_page(1)),
    ]
    assert antibot.detect_stub(pages) == (False, None)
    assert antibot.detect_stub([]) == (False, None)


def test_markerless_identical_stub_is_not_flagged_when_it_is_a_minority():
    stub = '<html><body><script>go()</script></body></html>'
    pages = [page("https://s.ru/a", stub), page("https://s.ru/b", stub)] + [
        page(f"https://s.ru/{i}", normal_page(i)) for i in range(3)
    ]
    assert antibot.detect_stub(pages) == (False, None)


# --- end to end through JobManager._run and the real analyze_page -------------

def _install_site(monkeypatch, pages: dict[str, tuple[str, dict]]):
    monkeypatch.setattr(jobs_module, "CRAWL_STALL_TIMEOUT", 30.0)

    async def fake_discover(url, **kw):
        return {
            "normalized_url": "https://s.ru/", "robots_url": None, "robots_found": True,
            "robots_sitemap_urls": [], "sitemap_urls": [], "sitemap_issues": [],
            "urls": list(pages), "limited": False, "access_blocked_status": None,
            "sitemap_declared_unfetched": False, "sitemap_not_found": len(pages) == 1,
        }

    async def fake_fetch(url, **kw):
        html, headers = pages[url]
        h = {"content-type": "text/html; charset=utf-8", **headers}
        return FetchResult(url=url, status_code=200, headers=httpx.Headers(h), content=html.encode())

    async def no_head(url, **kw):
        raise AssertionError("no image HEAD expected")

    monkeypatch.setattr(jobs_module, "discover_audit_urls", fake_discover)
    monkeypatch.setattr(audit_module, "safe_fetch", fake_fetch)
    monkeypatch.setattr(images_module, "safe_fetch", no_head)


async def test_e2e_serverspace_like_stub_completed_with_flag(monkeypatch):
    _install_site(monkeypatch, {"https://s.ru/": (SERVERSPACE_LIKE, {"set-cookie": "__js_p_=345,1800,0,0,0"})})
    manager = JobManager()
    job = Job(job_id="stub", requested_url="https://s.ru/")
    await manager._run(job)
    status = manager.status_model(job)
    assert status.status == "completed"
    assert status.antibot_stub_suspected is True
    assert status.antibot_stub_signal == "js-challenge"
    # private signals never leak into the API
    assert "_antibot" not in manager.results_model(job).results[0].model_dump()


async def test_e2e_normal_site_not_flagged(monkeypatch):
    _install_site(monkeypatch, {f"https://s.ru/{i}": (normal_page(i), {"server": "cloudflare"}) for i in range(3)})
    manager = JobManager()
    job = Job(job_id="ok", requested_url="https://s.ru/")
    await manager._run(job)
    status = manager.status_model(job)
    assert status.status == "completed"
    assert status.antibot_stub_suspected is False and status.antibot_stub_signal is None


def test_status_fields_are_additive_with_defaults():
    fields = AuditJobStatus.model_fields
    assert fields["antibot_stub_suspected"].default is False
    assert fields["antibot_stub_signal"].default is None
    status = JobManager().status_model(Job(job_id="d", requested_url="https://s.ru/"))
    assert status.antibot_stub_suspected is False
