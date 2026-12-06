"""F1 - conservative detection of anti-bot challenge ("stub") pages.

Sites behind Cloudflare, DDoS-Guard or a JS-challenge proxy may answer a bot
with HTTP 200 and a browser-check page (spinner, inline script, often a
data: image, the same HTML on every URL) instead of the real content. The
audit then "succeeds" on the stub. This module flags that, without false
positives on thin pages, SPAs or tiny sites:

Per page (inspect_page, run on the HTML already fetched - no extra request):
  * `marker`  - an explicit challenge marker: a known challenge <title>, a
    challenge-only script token, or the `cf-mitigated: challenge` header.
    Deliberately NOT `Server: cloudflare` alone (most CF sites are normal)
    and NOT `/cdn-cgi/challenge-platform/scripts/jsd/` (CF injects it into
    ordinary pages too).
  * `thin`       - almost no visible text and at most a couple of links.
  * `stub_like`  - thin, no <title>, no external <script src> (an SPA shell
    has a title and loads bundles; a challenge stub is inline-only).
  * `fingerprint` - hash of the raw body, to spot identical HTML across URLs.
  Pages larger than STUB_MAX_BYTES are never stubs and are not parsed again.

Per audit (detect_stub over the checked 2xx pages), either rule:
  A. marker AND thin on at least half of the checked pages;
  B. no marker, but >= 2 different URLs return the very same stub_like HTML,
     and they make up at least half of the checked pages.
A single thin page without a marker is never enough.

401/403/429 answers are untouched: they are already reported as
access_blocked and never reach this module (only 2xx pages are inspected).
"""
from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from html.parser import HTMLParser

STUB_MAX_BYTES = 64 * 1024
THIN_MAX_TEXT_CHARS = 200
THIN_MAX_LINKS = 2

# (substring of the lowercased <title>, provider label)
_TITLE_MARKERS = (
    ("just a moment", "cloudflare"),
    ("один момент", "cloudflare"),
    ("attention required! | cloudflare", "cloudflare"),
    ("checking your browser", "challenge"),
    ("проверка браузера", "challenge"),
    ("ddos-guard", "ddos-guard"),
)
# (all tokens must appear in the body, provider label) - challenge-only tokens.
_BODY_MARKERS = (
    (("_cf_chl_opt",), "cloudflare"),
    (("/orchestrate/chl_page",), "cloudflare"),
    (("/.well-known/ddos-guard/",), "ddos-guard"),
    (("__js_p_", "get_jhash"), "js-challenge"),
)

_SKIP_TEXT_TAGS = {"script", "style", "noscript", "template", "head", "title"}


class _StubParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_chars = 0
        self.links = 0
        self.external_scripts = 0
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag in _SKIP_TEXT_TAGS:
            self._skip_depth += 1
        if tag == "a" and attrs.get("href"):
            self.links += 1
        if tag == "script" and attrs.get("src"):
            self.external_scripts += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in _SKIP_TEXT_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
            return
        if not self._skip_depth:
            self.text_chars += len("".join(data.split()))


def inspect_page(content: bytes, headers, html: str) -> dict | None:
    """Per-page stub signals, or None when the page cannot be a stub."""
    if not content or len(content) > STUB_MAX_BYTES:
        return None
    parser = _StubParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return None

    title = " ".join("".join(parser.title_parts).split()).lower()
    thin = parser.text_chars < THIN_MAX_TEXT_CHARS and parser.links <= THIN_MAX_LINKS

    marker = None
    mitigated = (headers.get("cf-mitigated") or "") if hasattr(headers, "get") else ""
    if mitigated.lower() == "challenge":
        marker = "cloudflare"
    if marker is None and title:
        marker = next((label for needle, label in _TITLE_MARKERS if needle in title), None)
    if marker is None:
        lowered = html.lower()
        marker = next(
            (label for tokens, label in _BODY_MARKERS if all(t in lowered for t in tokens)),
            None,
        )

    return {
        "marker": marker,
        "thin": thin,
        "stub_like": thin and not title and parser.external_scripts == 0,
        "fingerprint": hashlib.sha1(content).hexdigest(),
    }


def detect_stub(results) -> tuple[bool, str | None]:
    """(suspected, signal) over an audit's page results. signal is the
    provider label from rule A, or "identical" for rule B."""
    checked = [
        r for r in results
        if not r.check_failed and r.status_code is not None and 200 <= r.status_code < 300
    ]
    if not checked:
        return False, None
    signals = [(r, getattr(r, "_antibot", None)) for r in checked]

    # Rule A: explicit challenge marker on thin pages.
    marked = [s["marker"] for _r, s in signals if s and s["marker"] and s["thin"]]
    if marked and len(marked) * 2 >= len(checked):
        return True, Counter(marked).most_common(1)[0][0]

    # Rule B: the same near-empty, title-less, inline-only HTML on >= 2 URLs.
    groups: dict[str, set[str]] = defaultdict(set)
    for r, s in signals:
        if s and s["stub_like"]:
            groups[s["fingerprint"]].add(r.url)
    if groups:
        best = max(groups.values(), key=len)
        if len(best) >= 2 and len(best) * 2 >= len(checked):
            return True, "identical"
    return False, None
