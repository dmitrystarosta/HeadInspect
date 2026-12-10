"""Images module: SEO analysis of a page's image markup, plus lightweight
availability checks of unique image URLs.

Deliberately does NOT download image bytes - no GET, not even as a fallback,
no Pillow, no hashing, nothing written to disk or memory. Markup (alt,
width/height, loading, srcset/<picture>, format guessed from the URL
extension) comes from the already-fetched HTML; availability (HTTP status,
Content-Type, Content-Length) comes from HTTP HEAD only, through the existing
safe_fetch (so SSRF/DNS-pinning is fully preserved). HEAD requests are
deduplicated per audit, capped in number and concurrency, and bounded by a
per-page time budget; any HEAD error, timeout or ambiguous answer is reported
as "не удалось определить" and never fails the page or the other modules.
"""
from __future__ import annotations

import asyncio
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException

from ..config import (
    IMAGES_ALT_MAX_LENGTH,
    IMAGES_HEAD_CONCURRENCY,
    IMAGES_HEAD_TIMEOUT,
    IMAGES_MAX_PER_PAGE,
    IMAGES_MAX_UNIQUE_FETCH_PER_AUDIT,
    IMAGES_PAGE_BUDGET_SECONDS,
    IMAGES_WARN_IMAGE_BYTES,
)
from ..fetcher import safe_fetch
from ..models import ImageItem, ImagesData
from ..security import normalize_public_url, resolve_relative_url


logger = logging.getLogger("uvicorn.error")

# Note on an image whose HEAD did not finish within its page's budget.
PAGE_BUDGET_NOTE = "не проверено: лимит времени страницы"

# A HEAD never carries a body, so the global size cap is irrelevant here; pass
# a value large enough that safe_fetch's Content-Length guard never trips on a
# (legitimately large) image we are only measuring, not downloading.
_HEAD_MAX_BYTES = 1 << 40

_IMAGE_HEAD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; HeadInspectBot/0.5; +https://headinspect.ru/)",
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
}

# Status codes that mean "this server does not support HEAD", not "the image
# is broken" - reported as inconclusive rather than an error (see brief).
_HEAD_UNSUPPORTED = frozenset({405, 501})

_EXT_FORMATS = {
    "jpg": "JPEG", "jpeg": "JPEG", "jfif": "JPEG",
    "png": "PNG", "gif": "GIF", "webp": "WEBP", "avif": "AVIF",
    "svg": "SVG", "bmp": "BMP", "ico": "ICO", "tif": "TIFF", "tiff": "TIFF",
}


_DATA_MEDIA_RE = re.compile(r"^data:\s*image/([a-z0-9.+\-]+)", re.IGNORECASE)
_DATA_MEDIA_FORMATS = {**_EXT_FORMATS, "svg+xml": "SVG", "x-icon": "ICO",
                       "vnd.microsoft.icon": "ICO", "pjpeg": "JPEG"}
_URL_SCHEME_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9+.\-]*):")
_DATA_RAW_MAX = 80
_DATA_NOTE = "встроенное изображение (data:), доступность не проверяется"


def _raw_scheme(raw: str | None) -> str | None:
    """Explicit URL scheme of a raw src as written in the HTML (lowercased),
    or None for a relative / protocol-relative / bare reference."""
    if not raw:
        return None
    m = _URL_SCHEME_RE.match(raw)
    return m.group(1).lower() if m else None


def _is_data_uri(raw: str | None) -> bool:
    return _raw_scheme(raw) == "data"


def _is_foreign_scheme(raw: str | None) -> bool:
    """blob:, about:, javascript:, etc. - neither http(s) nor data:. Such a
    src is skipped: no network check, no error."""
    scheme = _raw_scheme(raw)
    return scheme is not None and scheme not in {"http", "https", "data"}


def _data_uri_format(raw: str) -> str | None:
    m = _DATA_MEDIA_RE.match(raw.strip())
    if not m:
        return None
    sub = m.group(1).lower()
    return _DATA_MEDIA_FORMATS.get(sub, sub.upper())


def _guess_format(url: str | None) -> str | None:
    if not url:
        return None
    path = urlsplit(url).path
    last = path.rsplit("/", 1)[-1]
    if "." not in last:
        return None
    return _EXT_FORMATS.get(last.rsplit(".", 1)[-1].lower())


# Known analytics / tracking-pixel endpoints. These are not content images, so
# they are excluded from the Images audit entirely - not counted, not
# HEAD-checked, never producing warnings or errors. Recognised by their host
# (and, for hosts that also serve real content, by path) - i.e. by purpose,
# NOT by a 1×1 size - so ordinary small, empty-alt or third-party images are
# never dropped just for being small. Matched on the resolved absolute URL, so
# it works however the pixel is written in the HTML (protocol-relative src,
# inside <noscript>, query strings, etc.).
_TRACKER_HOST_SUFFIXES = (
    "mc.yandex.ru", "mc.yandex.com", "mc.yandex.by", "mc.yandex.kz", "mc.yandex.com.tr",
    "google-analytics.com", "analytics.google.com", "googletagmanager.com",
    "doubleclick.net", "googleadservices.com", "googlesyndication.com",
    "connect.facebook.net", "top-fwz1.mail.ru", "top.mail.ru",
    "counter.yadro.ru", "ads.vk.com",
)
# General hosts that also serve real content - treated as a tracker only when
# the path marks a tracking endpoint.
_TRACKER_HOST_PATHS = (
    ("yandex.ru", "/watch/"),
    ("facebook.com", "/tr"),
    ("vk.com", "/rtrg"),
    ("vk.com", "/rtd"),
    ("ok.ru", "/dk"),
    ("google.com", "/pagead"),
    ("google.com", "/ads"),
)


def _host_matches(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def _path_has_marker(path: str, marker: str) -> bool:
    """Match a path marker on a segment boundary, not as a loose prefix: a short
    marker like "/tr" (Meta Pixel) must match "/tr", "/tr/" or "/tr?…" but NOT
    "/train/photo.jpg" or "/trends". A marker that already ends with "/" is a
    boundary in itself."""
    if path == marker:
        return True
    if not path.startswith(marker):
        return False
    if marker.endswith("/"):
        return True
    rest = path[len(marker):]
    return rest[0] in "/?#;," if rest else True


def _is_tracking_pixel(url: str | None) -> bool:
    if not url:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        return False
    for suffix in _TRACKER_HOST_SUFFIXES:
        if _host_matches(host, suffix):
            return True
    path = parts.path or ""
    for general_host, marker in _TRACKER_HOST_PATHS:
        if _host_matches(host, general_host) and _path_has_marker(path, marker):
            return True
    return False


def _parse_srcset(srcset: str) -> list[str]:
    """Extract the candidate URLs from a srcset value, dropping the
    width/pixel descriptors. Follows the HTML srcset algorithm: a URL is a
    run of non-whitespace (it may itself contain commas, e.g. a
    "data:image/gif;base64,..." candidate), trailing commas end it, and the
    descriptors run up to the next comma outside parentheses."""
    urls: list[str] = []
    i, n = 0, len(srcset)
    while i < n:
        while i < n and (srcset[i].isspace() or srcset[i] == ","):
            i += 1
        if i >= n:
            break
        start = i
        while i < n and not srcset[i].isspace():
            i += 1
        url = srcset[start:i]
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            depth = 0
            while i < n:
                ch = srcset[i]
                if ch == "(":
                    depth += 1
                elif ch == ")" and depth:
                    depth -= 1
                elif ch == "," and not depth:
                    break
                i += 1
        if url:
            urls.append(url)
    return urls


class ImageAuditContext:
    """Per-audit shared state for image availability: one HEAD per unique URL
    across the whole audit (concurrent requests to the same URL share one
    task), a hard cap on unique HEADs, and a concurrency cap. Each HEAD still
    passes through the process-wide fetch semaphore inside safe_fetch, so the
    global load cap is never exceeded."""

    def __init__(self) -> None:
        self._cache: dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(IMAGES_HEAD_CONCURRENCY)
        self._unique_count = 0
        # Diagnostics (task 11, logged once per audit): how many availability
        # lookups were made, how many went to the network vs were answered
        # from this audit's cache, how many were refused by the per-audit cap,
        # and how the network HEADs went.
        self.lookups = 0
        self.cache_hits = 0
        self.cap_refused = 0
        self.head_timeouts = 0
        self.head_seconds = 0.0
        self.page_budget_unresolved = 0

    @property
    def network_requests(self) -> int:
        """Unique URLs actually sent to the network (one HEAD each)."""
        return self._unique_count

    def stats(self) -> dict:
        return {
            "lookups": self.lookups,
            "network": self._unique_count,
            "cache_hits": self.cache_hits,
            "cap_refused": self.cap_refused,
            "head_timeouts": self.head_timeouts,
            "head_seconds": round(self.head_seconds, 1),
            "page_budget_unresolved": self.page_budget_unresolved,
        }

    async def settle(self, timeout: float) -> None:
        """Give HEADs that are already scheduled up to `timeout` seconds to
        finish (no new URLs are added). Used after a fully completed crawl so
        results that arrived after a page's own budget can be backfilled."""
        pending = [t for t in self._cache.values() if not t.done()]
        if pending and timeout > 0:
            await asyncio.wait(pending, timeout=timeout)

    def cancel_pending(self) -> None:
        """Stop HEADs still queued or in flight once the audit is over, so
        nothing keeps hitting the site after the result is final."""
        for task in self._cache.values():
            if not task.done():
                task.cancel()

    def finished_result(self, url: str | None) -> dict | None:
        """The HEAD result for `url` if it has already finished, else None."""
        task = self._cache.get(url) if url else None
        if task is None or not task.done() or task.cancelled() or task.exception() is not None:
            return None
        return task.result()

    async def availability(self, url: str) -> dict:
        async with self._lock:
            self.lookups += 1
            task = self._cache.get(url)
            if task is not None:
                self.cache_hits += 1
            else:
                if self._unique_count >= IMAGES_MAX_UNIQUE_FETCH_PER_AUDIT:
                    self.cap_refused += 1
                    return {"checked": False,
                            "note": "не проверено: превышен лимит проверок изображений за аудит"}
                self._unique_count += 1
                task = asyncio.ensure_future(self._head(url))
                self._cache[url] = task
        # Awaited outside the lock so concurrent callers for different URLs do
        # not serialise. Shielded so one caller's timeout/cancel cannot cancel
        # the shared task other callers are also awaiting.
        return await asyncio.shield(task)

    async def _head(self, url: str) -> dict:
        async with self._semaphore:
            started = monotonic()
            try:
                return await self._head_request(url)
            finally:
                self.head_seconds += monotonic() - started

    async def _head_request(self, url: str) -> dict:
        try:
            result = await asyncio.wait_for(
                safe_fetch(url, max_bytes=_HEAD_MAX_BYTES, method="HEAD",
                           request_headers=_IMAGE_HEAD_HEADERS),
                timeout=IMAGES_HEAD_TIMEOUT,
            )
        except asyncio.TimeoutError:
            self.head_timeouts += 1
            return {"checked": True, "note": "не удалось определить: HEAD не ответил вовремя"}
        except HTTPException as exc:
            # Connection refused / DNS / blocked by SSRF validation / other
            # transport error: ambiguous for availability, not a definite
            # broken image - report as inconclusive, never download a body.
            return {"checked": True, "note": f"не удалось определить: {exc.detail}"}
        return _classify_head(result)


def _classify_head(result) -> dict:
    status = result.status_code
    content_type = (result.headers.get("content-type", "").split(";", 1)[0].strip().lower() or None)
    raw_len = result.headers.get("content-length")
    size = int(raw_len) if raw_len and raw_len.isdigit() else None

    info: dict = {"checked": True, "status": status, "content_type": content_type, "bytes": size}

    if status in _HEAD_UNSUPPORTED:
        info["note"] = "не удалось определить: сервер не поддерживает HEAD"
        return info
    if status >= 400:
        info["accessible"] = False
        info["error"] = f"HTTP {status}"
        return info

    info["accessible"] = True
    warnings: list[str] = []
    if content_type and not content_type.startswith("image/"):
        warnings.append(f"Content-Type не является изображением: {content_type}")
    if size is not None and size > IMAGES_WARN_IMAGE_BYTES:
        warnings.append(f"Возможно тяжёлое изображение: {size / 1024 / 1024:.1f} МБ")
    elif size is None:
        info["note"] = "размер не сообщён сервером"
    info["warnings"] = warnings
    return info


def _apply_availability(item: ImageItem, info: dict) -> None:
    item.checked = bool(info.get("checked"))
    if "status" in info:
        item.status_code = info["status"]
    if "content_type" in info:
        item.content_type = info["content_type"]
    if "bytes" in info:
        item.bytes = info["bytes"]
    if info.get("accessible") is not None:
        item.accessible = info["accessible"]
    if info.get("note"):
        item.availability_note = info["note"]
    if info.get("error"):
        item.errors.append(info["error"])
    for warning in info.get("warnings", []):
        item.warnings.append(warning)


async def _check_availability(items: list[ImageItem], ctx: ImageAuditContext) -> None:
    """HEAD-check each item's URL under a single per-page wall-clock budget.
    Items not resolved within the budget are marked inconclusive, never
    errored - a slow image host must not fail the page."""
    async def one(item: ImageItem) -> None:
        try:
            info = await ctx.availability(item.src)
            _apply_availability(item, info)
        except Exception:
            # Defence in depth: an unexpected error checking one image is
            # inconclusive for that image only.
            logger.exception("Images: unexpected error checking %s", item.src)
            if item.availability_note is None:
                item.availability_note = "не удалось определить: внутренняя ошибка проверки"

    try:
        await asyncio.wait_for(
            asyncio.gather(*(one(item) for item in items)),
            timeout=IMAGES_PAGE_BUDGET_SECONDS,
        )
    except asyncio.TimeoutError:
        for item in items:
            if not item.checked and item.availability_note is None:
                item.availability_note = PAGE_BUDGET_NOTE
                ctx.page_budget_unresolved += 1


async def analyze_images(parser, page_url: str, ctx: ImageAuditContext | None) -> ImagesData:
    data = ImagesData()

    def resolve(raw: str) -> str | None:
        # Only http(s) (absolute or relative) references resolve to a
        # checkable URL; data:/blob:/javascript:/... never touch the network.
        if not raw or _raw_scheme(raw) not in {None, "http", "https"}:
            return None
        try:
            return normalize_public_url(resolve_relative_url(page_url, raw))
        except (HTTPException, ValueError):
            return None

    # Analytics/tracking pixels are not content images - drop them up front so
    # they never enter the count, availability checks, warnings or errors.
    def keep(rec: dict) -> bool:
        try:
            return not _is_foreign_scheme(rec["src"]) and not _is_tracking_pixel(resolve(rec["src"]))
        except Exception:
            logger.exception("Images: unexpected error filtering image, page=%s", page_url)
            return False

    records = [rec for rec in parser.images if keep(rec)]
    data.total = len(records)

    items_by_url: dict[str, ImageItem] = {}
    order: list[ImageItem] = []

    def add_candidate(raw: str, url: str | None, source: str) -> ImageItem | None:
        if url is not None:
            existing = items_by_url.get(url)
            if existing is not None:
                return existing
        item = ImageItem(
            src=url, raw_src=raw or None, source=source,
            format_guess=_guess_format(url),
        )
        if url is not None:
            items_by_url[url] = item
        order.append(item)
        return item

    def add_record(idx: int, rec: dict) -> None:
        raw = rec["src"]
        url = resolve(raw)
        item = add_candidate(raw, url, "img")
        if url is None and _is_data_uri(raw):
            # Inline image: a valid picture, not a broken URL. Never checked
            # over the network, never an error; format from the media type.
            item.format_guess = item.format_guess or _data_uri_format(raw)
            item.availability_note = _DATA_NOTE
            # Base64 payloads can be huge - keep only a short prefix for display.
            if raw and len(raw) > _DATA_RAW_MAX:
                item.raw_src = raw[:_DATA_RAW_MAX] + "…"

        # Markup lives on the <img>, so set it on the (possibly shared) item.
        has_alt = rec["alt"] is not None
        alt_text = rec["alt"].strip() if has_alt else None
        alt_empty = has_alt and not alt_text
        item.has_alt = item.has_alt or has_alt
        if alt_text and not item.alt:
            item.alt = alt_text
        # Decorative (empty alt) only while no non-empty alt was seen for this URL.
        if not item.alt:
            item.alt_empty = item.alt_empty or alt_empty
        if rec["width"] is not None:
            item.width_attr = item.width_attr or rec["width"]
        if rec["height"] is not None:
            item.height_attr = item.height_attr or rec["height"]
        if rec["loading"]:
            item.loading = item.loading or rec["loading"]

        warnings: list[str] = []
        if not has_alt:
            warnings.append("нет атрибута alt")
        elif alt_empty:
            # Empty alt is valid for decorative images - no warning.
            pass
        elif len(alt_text) > IMAGES_ALT_MAX_LENGTH:
            warnings.append(f"слишком длинный alt ({len(alt_text)} симв.)")
        if rec["width"] is None or rec["height"] is None:
            warnings.append("не заданы атрибуты width/height (возможен сдвиг макета, если размеры не заданы в CSS)")
        if idx == 0 and rec["loading"] == "lazy":
            warnings.append("lazy-loading у первого изображения (возможно важное)")
        for w in warnings:
            if w not in item.warnings:
                item.warnings.append(w)

        if url is None and item.availability_note is None:
            item.availability_note = "нет src" if not raw else "некорректный URL изображения"

        add_srcset(rec["srcset"])

    def add_srcset(srcset: str) -> None:
        for cand in _parse_srcset(srcset):
            try:
                # Inline/foreign-scheme candidates are skipped, not "broken".
                if _raw_scheme(cand) not in {None, "http", "https"}:
                    continue
                cand_url = resolve(cand)
                if cand_url and _is_tracking_pixel(cand_url):
                    continue
                add_candidate(cand, cand_url, "srcset")
            except Exception:
                logger.exception("Images: unexpected error on srcset candidate, page=%s", page_url)

    # Defence in depth: one odd image must never fail the page, the other
    # modules or the audit - an unexpected error is logged and the image is
    # skipped (or noted), and processing continues with the next one.
    for idx, rec in enumerate(records[:IMAGES_MAX_PER_PAGE]):
        try:
            add_record(idx, rec)
        except Exception:
            logger.exception("Images: unexpected error on image, page=%s", page_url)

    for srcset in parser.picture_source_srcsets:
        add_srcset(srcset)

    if len(order) > IMAGES_MAX_PER_PAGE:
        order = order[:IMAGES_MAX_PER_PAGE]
        data.truncated = True
    elif data.total > IMAGES_MAX_PER_PAGE:
        data.truncated = True

    checkable = [it for it in order if it.src]
    if ctx is not None and checkable:
        await _check_availability(checkable, ctx)

    data.items = order
    _summarize(data)
    return data


def _summarize(data: ImagesData) -> None:
    """(Re)compute a page's Images aggregates from its items."""
    errors: list[str] = []
    warnings: list[str] = []
    checked = 0
    for it in data.items:
        if it.checked:
            checked += 1
        label = it.src or it.raw_src or "изображение"
        for e in it.errors:
            errors.append(f"{label}: {e}")
        for w in it.warnings:
            warnings.append(f"{label}: {w}")
    data.checked_count = checked
    data.errors = errors
    data.warnings = warnings


def backfill_from_cache(results, ctx: ImageAuditContext) -> int:
    """After the crawl: an image left "не проверено: лимит времени страницы"
    on one page may have been HEAD-checked meanwhile (the shared request kept
    running, or another page waited for it). Apply those already-available
    results - in memory only, no network - and recompute the page's Images
    aggregates. Returns how many image entries were filled in."""
    filled = 0
    for page in results:
        images = getattr(page, "images", None)
        if images is None or not images.items:
            continue
        changed = False
        for item in images.items:
            if item.checked or item.availability_note != PAGE_BUDGET_NOTE:
                continue
            info = ctx.finished_result(item.src)
            if info is None:
                continue
            item.availability_note = None
            _apply_availability(item, info)
            filled += 1
            changed = True
        if changed:
            _summarize(images)
    return filled
