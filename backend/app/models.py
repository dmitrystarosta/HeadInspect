from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr


class AuditRequest(BaseModel):
    url: str = Field(..., examples=["https://example.ru"])
    # Which surface started the audit (home → "general", a module page →
    # "meta"/"images"/…). Optional and additive: old clients that omit it keep
    # working. Used only for the internal daily-report statistics (audit type);
    # never affects the audit itself. No personal data.
    source: str | None = Field(default=None, max_length=32)
    # F6: deliberate check of just the entered page - no robots.txt / sitemap
    # discovery, not subject to (and not arming) the domain cooldown.
    # Optional and additive: old clients that omit it get the normal audit.
    single_page: bool = False


class OpenGraphData(BaseModel):
    title: str | None = None
    description: str | None = None
    url: str | None = None
    type: str | None = None

    image: str | None = None
    image_count: int = 0
    image_width_declared: str | None = None
    image_height_declared: str | None = None

    image_accessible: bool | None = None
    image_status_code: int | None = None
    image_content_type: str | None = None
    image_format: str | None = None
    image_bytes: int | None = None
    image_width: int | None = None
    image_height: int | None = None


class MetaData(BaseModel):
    title: str | None = None
    title_count: int = 0
    description: str | None = None
    description_count: int = 0
    keywords: str | None = None
    keywords_count: int = 0
    robots: str | None = None
    robots_count: int = 0
    viewport: str | None = None
    viewport_count: int = 0
    lang: str | None = None
    charset: str | None = None
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SchemaProperty(BaseModel):
    # One "field -> value" line of a Schema.org object. `value` is a bounded,
    # JSON-safe normalized value produced by the schema analyzer:
    #   - a string / number / bool (a scalar);
    #   - a list of such normalized values (e.g. sameAs);
    #   - a nested object as a plain dict {"type": str, "properties": [ {"key",
    #     "value"} ... ]} (same shape as SchemaObject minus the flags), so the
    #     frontend can render nested data (author: Person, breadcrumb items,
    #     ...) recursively without ever receiving the raw, untrusted JSON-LD.
    # `truncated` marks that this value itself was shortened (long string, long
    # array, or too-deep nesting) so the UI can say so honestly.
    key: str
    value: Any = None
    truncated: bool = False


class SchemaObject(BaseModel):
    # A single top-level Schema.org entity (a node that actually has an
    # @type - the @graph wrapper and technical nested structures are not
    # promoted here; see analyzers/schema.py). Human-readable, already
    # size-limited, safe to serialize for up to 500 pages.
    type: str = ""
    properties: list[SchemaProperty] = Field(default_factory=list)
    truncated: bool = False  # some of this object's properties were omitted


class SchemaData(BaseModel):
    json_ld_count: int = 0
    valid_json_ld_count: int = 0
    invalid_json_ld_count: int = 0
    node_count: int = 0
    types: list[str] = Field(default_factory=list)
    microdata_count: int = 0
    microdata_types: list[str] = Field(default_factory=list)
    # The actual contents of the JSON-LD objects found on the page, normalized
    # and bounded (see analyzers/schema.py and config.py SCHEMA_MAX_* limits).
    # Additive: none of the counters above change, and an empty list simply
    # means "no Schema.org objects with an @type were found".
    objects: list[SchemaObject] = Field(default_factory=list)
    # True when whole objects (beyond SCHEMA_MAX_OBJECTS_PER_PAGE) or the
    # per-page size budget forced some data on this page to be dropped.
    objects_truncated: bool = False
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class CanonicalData(BaseModel):
    # --- Phase A: from this page's own HTML + response headers, no network.
    present: bool = False
    count: int = 0                      # distinct canonical *targets* found
    html_count: int = 0                 # <link rel="canonical"> tags seen
    header_count: int = 0               # Link: rel="canonical" values seen
    raw_href: str | None = None         # first raw href, as written
    raw_hrefs: list[str] = Field(default_factory=list)
    resolved_url: str | None = None     # chosen canonical, absolute
    source: Literal["none", "html", "header", "both"] = "none"
    is_relative: bool = False
    empty_href: bool = False
    valid_url: bool = False
    is_self: bool | None = None
    same_site: bool | None = None
    cross_domain: bool | None = None
    scheme_mismatch: bool | None = None
    host_variant_mismatch: bool | None = None  # www vs non-www vs the page
    has_fragment: bool = False
    has_query: bool = False
    base_href_used: bool = False        # a <base href> affected resolution
    conflict: bool = False              # several *different* signals
    # This page's own indexability, from <meta name="robots"> AND the
    # X-Robots-Tag response header - stored per page so the resolution pass
    # can read a *target* page's noindex without any extra request.
    page_noindex: bool = False

    # --- Phase B: filled by the post-audit resolution pass, purely from the
    # already-collected results map. None means "not applicable / not
    # resolvable from what this audit actually fetched".
    target_in_audit: bool | None = None
    target_status: int | None = None
    target_redirected: bool | None = None
    target_final_url: str | None = None
    target_noindex: bool | None = None
    target_canonical: str | None = None
    chain: list[str] = Field(default_factory=list)
    cycle: bool = False

    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ImageItem(BaseModel):
    # One <img> (or a srcset/<picture> candidate URL) on a page. Markup fields
    # come from the already-fetched HTML; availability fields come from a HEAD
    # request to the unique URL (never a GET - image bytes are never
    # downloaded). All availability fields stay None when the URL was not or
    # could not be checked.
    src: str | None = None              # absolute/normalized URL when possible
    raw_src: str | None = None          # as written in the HTML
    source: Literal["img", "srcset"] = "img"  # where the URL came from
    alt: str | None = None              # None => attribute absent
    has_alt: bool = False
    alt_empty: bool = False             # alt present but empty (decorative)
    width_attr: str | None = None       # declared width attribute
    height_attr: str | None = None      # declared height attribute
    loading: str | None = None          # e.g. "lazy"
    format_guess: str | None = None     # guessed from URL extension, may be None

    # Availability (HEAD only).
    checked: bool = False
    accessible: bool | None = None
    status_code: int | None = None
    content_type: str | None = None
    bytes: int | None = None            # from Content-Length, when provided
    availability_note: str | None = None  # "не удалось определить" and why

    reuse_count: int = 1                # on how many audited pages this URL appears

    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ImagesData(BaseModel):
    # Per-page Images result. `items` holds the per-image detail for the UI;
    # `errors`/`warnings` are the flat aggregate lines (one per finding) the
    # general audit counts, exactly like the other modules' data objects.
    items: list[ImageItem] = Field(default_factory=list)
    total: int = 0                      # <img> count on the page (pre-truncation)
    truncated: bool = False             # more than IMAGES_MAX_PER_PAGE images
    checked_count: int = 0              # unique URLs actually HEAD-checked
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


CheckFailureReason = Literal["network", "timeout", "content_type", "access_blocked"]


class PageResult(BaseModel):
    # Internal per-page anti-bot stub signals (app.antibot.inspect_page);
    # private, never serialized into the API response.
    _antibot: dict | None = PrivateAttr(default=None)
    # Internal timings for the per-audit diagnostics log (task 11); private,
    # never serialized. None for pages that timed out or failed early.
    _seconds: float | None = PrivateAttr(default=None)
    _images_seconds: float | None = PrivateAttr(default=None)

    url: str
    requested_url: str | None = None
    status_code: int | None = None
    check_failed: bool = False
    check_error: str | None = None
    # Structured reason a check_failed page could not be reliably checked -
    # lets the frontend branch on a stable value instead of pattern-matching
    # check_error's free text (which is still shown to the user as-is, but
    # is no longer the only way to know *why*):
    #   "network"        - DNS/connection failure, no HTTP response at all
    #   "timeout"         - no HTTP response within the time budget
    #   "content_type"    - a response was received but wasn't analyzable
    #                       HTML (wrong content type, or too large)
    #   "access_blocked"  - a response WAS received (status_code is set),
    #                       but it was 401/403/429 - likely a WAF/verification
    #                       page rather than the site's real content, so
    #                       Open Graph/Meta/Schema analysis was skipped
    # None when check_failed is False.
    check_reason: CheckFailureReason | None = None
    title: str | None = None
    meta_description: str | None = None
    open_graph: OpenGraphData = Field(default_factory=OpenGraphData)
    meta: MetaData = Field(default_factory=MetaData)
    schema_data: SchemaData = Field(default_factory=SchemaData, serialization_alias="schema")
    canonical: CanonicalData = Field(default_factory=CanonicalData)
    images: ImagesData = Field(default_factory=ImagesData)
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


JobStatus = Literal["queued", "discovering", "running", "completed", "completed_partial", "failed"]


class AuditCreateResponse(BaseModel):
    job_id: str
    status: JobStatus
    status_url: str
    results_url: str


class AuditJobStatus(BaseModel):
    job_id: str
    status: JobStatus
    requested_url: str
    normalized_url: str | None = None
    robots_url: str | None = None
    robots_found: bool | None = None
    robots_sitemap_urls: list[str] = Field(default_factory=list)
    sitemap_urls: list[str] = Field(default_factory=list)
    sitemap_issues: list[str] = Field(default_factory=list)
    discovered_urls: int = 0
    checked_urls: int = 0
    max_urls: int = 500
    limited: bool = False
    progress_percent: int = 0
    errors_found: int = 0
    warnings_found: int = 0
    failed_checks: int = 0
    access_blocked_status: int | None = None
    # Set when the site appears to have started blocking HeadInspect's
    # automated requests partway through the audit (see JobManager's
    # mid-audit block detection), as opposed to a single page legitimately
    # returning 401/403/429 on its own.
    blocked_mid_audit: bool = False
    mid_audit_block_status: int | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    # Populated only when status == "completed_partial": a human-readable,
    # non-alarming explanation of why the audit is incomplete (the crawl
    # deadline was reached, the site stalled, or it started blocking automated
    # requests), distinct from `error`, which is reserved for status ==
    # "failed".
    partial_reason: str | None = None
    # F6: the audit was started in single-page mode (only the entered URL).
    single_page: bool = False
    # F7: normal mode, no sitemap was found at all - none declared in
    # robots.txt and none at the standard locations - so only the start page
    # was checked. Distinct from the "declared in robots.txt but could not be
    # fetched" case (which ends as completed_partial with partial_reason).
    # Use together with `robots_found` to tell "no robots.txt" from
    # "robots.txt without a Sitemap line".
    sitemap_not_found: bool = False
    # F1: the site most likely answered with an anti-bot challenge page
    # (Cloudflare / DDoS-Guard / JS check) instead of its content, so the
    # results describe the stub and are unreliable. Status stays completed.
    # `antibot_stub_signal`: "cloudflare" | "ddos-guard" | "js-challenge" |
    # "challenge" (known marker) or "identical" (same near-empty HTML on
    # several URLs). Never set for 401/403/429 (that is access_blocked).
    antibot_stub_suspected: bool = False
    antibot_stub_signal: str | None = None
    # Task 11: discovered pages the crawl never got to (stopped by the time
    # limit, a stall or a mid-audit block). Listed so a partial audit is never
    # read as "no problems found" on pages that were simply not checked.
    not_checked_count: int = 0
    not_checked_urls: list[str] = Field(default_factory=list)


class AuditResultsResponse(BaseModel):
    job_id: str
    status: JobStatus
    checked_urls: int
    discovered_urls: int
    failed_checks: int = 0
    results: list[PageResult] = Field(default_factory=list)
