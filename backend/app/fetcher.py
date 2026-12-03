from __future__ import annotations

import asyncio
import ipaddress
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import HTTPException

from .config import CONNECT_TIMEOUT, GLOBAL_MAX_CONCURRENT_FETCHES, MAX_REDIRECTS, READ_TIMEOUT, USER_AGENT
from .security import normalize_public_url, resolve_and_validate_host, to_ascii_hostname


@dataclass
class FetchResult:
    url: str
    status_code: int
    headers: httpx.Headers
    content: bytes


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=CONNECT_TIMEOUT,
        read=READ_TIMEOUT,
        write=READ_TIMEOUT,
        pool=CONNECT_TIMEOUT,
    )


# A single process-wide cap on the number of HTTP requests to third-party
# sites that may be in flight at the same time, regardless of how many audit
# jobs are currently running or what PAGE_CONCURRENCY is set to for a single
# job. This is the PRIMARY resource limit for the service: every outbound
# request, from every job (discovery and page crawl alike), funnels through
# here, so total outbound concurrency - and hence peak sockets, response
# buffers and parse CPU - is bounded by GLOBAL_MAX_CONCURRENT_FETCHES no matter
# how many audits run concurrently or how many pages each one has. A single
# audit is separately capped at PAGE_CONCURRENCY (its worker-pool size), so it
# can never hold more than that many of these permits at once - which is what
# stops one big audit from monopolising the pool and lets several audits share
# it fairly.
_global_fetch_semaphore = asyncio.Semaphore(GLOBAL_MAX_CONCURRENT_FETCHES)


def _format_host_for_netloc(ip_literal: str) -> str:
    """Format a validated IP literal for use as a URL host, bracketing IPv6."""
    parsed = ipaddress.ip_address(ip_literal)
    if parsed.version == 6:
        return f"[{ip_literal}]"
    return ip_literal


async def safe_fetch(
    url: str,
    *,
    max_bytes: int,
    accepted_content_types: tuple[str, ...] | None = None,
    request_headers: dict[str, str] | None = None,
    method: str = "GET",
) -> FetchResult:
    # `method` is additive: GET keeps the exact previous behaviour; "HEAD" is
    # used by the Images module to check availability (status / Content-Type /
    # Content-Length) without downloading any body. The whole SSRF/DNS-pinning
    # path below is identical for both - only the HTTP method on the pinned
    # request changes, and a HEAD simply returns an empty body.
    current = normalize_public_url(url)

    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if request_headers:
        headers.update(request_headers)

    async with httpx.AsyncClient(
        timeout=_timeout(),
        follow_redirects=False,
        headers=headers,
    ) as client:
        for redirect_no in range(MAX_REDIRECTS + 1):
            parts = urlsplit(current)
            original_host = parts.hostname
            if not original_host:
                raise HTTPException(status_code=400, detail="Missing hostname")

            # Resolve and validate ALL candidate addresses once. We then try
            # them in turn, but ONLY the connection-establishment phase falls
            # back from one address to the next (see the inner loop). Crucially
            # we do NOT re-resolve between attempts: every address here was
            # already validated by this single resolve call, so the DNS-pinning
            # / DNS-rebinding (TOCTOU) guarantee is fully preserved - a hostile
            # authoritative server gets no second, unpinned lookup to swap in a
            # private/loopback/link-local/metadata address. Connecting directly
            # to a pre-validated IP is what closes that gap.
            pinned_ips = await resolve_and_validate_host(current)

            port = parts.port or (443 if parts.scheme == "https" else 80)

            # The Host header keeps name-based virtual hosting working even
            # though we connect by IP. The "sni_hostname" extension keeps TLS
            # SNI (and certificate hostname verification) pinned to the real
            # hostname instead of the IP literal, for HTTPS targets.
            # Non-ASCII (IDN, e.g. Cyrillic) hosts go on the wire as their
            # IDNA A-label: header values must be ASCII, and SNI expects it.
            ascii_host = to_ascii_hostname(original_host)
            per_request_headers = {"Host": ascii_host}
            extensions: dict[str, object] = {}
            if parts.scheme == "https":
                extensions["sni_hostname"] = ascii_host

            # Outcome of trying this hop's validated addresses.
            fetch_result: FetchResult | None = None
            redirect_to: str | None = None
            last_connect_exc: Exception | None = None

            for pinned_ip in pinned_ips:
                pinned_netloc = _format_host_for_netloc(pinned_ip)
                if parts.port is not None:
                    pinned_netloc = f"{pinned_netloc}:{port}"
                pinned_url = urlunsplit((parts.scheme, pinned_netloc, parts.path or "/", parts.query, ""))

                try:
                    request = client.build_request(
                        method,
                        pinned_url,
                        headers=per_request_headers,
                        extensions=extensions,
                    )
                except httpx.InvalidURL as exc:
                    raise HTTPException(status_code=400, detail="Invalid URL") from exc

                # The global cap is held for the full lifecycle of each attempt
                # (connect through body read/close), released between attempts.
                async with _global_fetch_semaphore:
                    try:
                        response = await client.send(request, stream=True)
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        # Connection to THIS address could not be established.
                        # Fall back to the next already-validated address:
                        # anycast / multi-A-record hosts (e.g. GitHub Pages)
                        # expose several equivalent IPs, and one transiently
                        # unreachable edge must not fail the whole fetch. No
                        # re-resolution happens - we only try IPs already
                        # validated above.
                        last_connect_exc = exc
                        continue
                    except httpx.TimeoutException as exc:
                        # A non-connect timeout (e.g. waiting for response
                        # headers on an established connection) is a real
                        # failure of this attempt - surface it as before, do
                        # NOT switch addresses.
                        raise HTTPException(status_code=504, detail=f"Timeout while fetching {current}") from exc
                    except httpx.RequestError as exc:
                        raise HTTPException(status_code=502, detail=f"Cannot fetch {current}") from exc

                    # Connection established: we are committed to this response
                    # and never switch addresses from here on. Any read-phase
                    # error (or HTTP status, including 4xx/5xx) is handled here,
                    # never by trying another IP.
                    try:
                        status = response.status_code

                        if status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise HTTPException(status_code=502, detail="Redirect without Location header")
                            if redirect_no >= MAX_REDIRECTS:
                                raise HTTPException(status_code=502, detail="Too many redirects")
                            # Resolve the redirect relative to the *logical* URL
                            # (real hostname), never to the pinned-IP URL we
                            # actually connected to - otherwise a relative
                            # Location header would get joined onto an IP literal.
                            redirect_to = normalize_public_url(urljoin(current, location))
                            break

                        content_type = response.headers.get("content-type", "").lower()
                        if accepted_content_types and content_type:
                            if not any(token in content_type for token in accepted_content_types):
                                raise HTTPException(
                                    status_code=502,
                                    detail=f"Unexpected content type: {content_type}",
                                )

                        content_length = response.headers.get("content-length")
                        if content_length:
                            try:
                                if int(content_length) > max_bytes:
                                    raise HTTPException(status_code=502, detail="Remote response is too large")
                            except ValueError:
                                pass

                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise HTTPException(status_code=502, detail="Remote response is too large")
                            chunks.append(chunk)

                        # Report the logical (hostname-based) URL, never the
                        # pinned-IP URL we actually connected to - callers
                        # (dedup, sitemap display, Meta/OG/Schema, etc.) must
                        # keep seeing the real hostname.
                        fetch_result = FetchResult(
                            url=current,
                            status_code=status,
                            headers=response.headers,
                            content=b"".join(chunks),
                        )
                        break
                    except httpx.TimeoutException as exc:
                        raise HTTPException(status_code=504, detail=f"Timeout while fetching {current}") from exc
                    except httpx.RequestError as exc:
                        raise HTTPException(status_code=502, detail=f"Cannot fetch {current}") from exc
                    finally:
                        await response.aclose()

            if fetch_result is not None:
                return fetch_result
            if redirect_to is not None:
                current = redirect_to
                continue
            # Every validated address failed to establish a connection. Surface
            # the same error shape the single-address code produced before.
            if isinstance(last_connect_exc, httpx.TimeoutException):
                raise HTTPException(status_code=504, detail=f"Timeout while fetching {current}") from last_connect_exc
            raise HTTPException(status_code=502, detail=f"Cannot fetch {current}") from last_connect_exc

    raise HTTPException(status_code=502, detail="Fetch failed")
