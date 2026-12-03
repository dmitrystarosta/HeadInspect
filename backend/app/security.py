from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import HTTPException

from .config import DNS_TIMEOUT


logger = logging.getLogger("uvicorn.error")


BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
}

BLOCKED_IPS = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
}


# RFC 3986 scheme followed by ":".
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
# "example.ru:443" / "example.ru:443/path" - a bare host with a port, not a scheme.
_HOST_PORT_RE = re.compile(r"^[^:/?#]+:\d+(?:[/?#]|$)")


def _looks_like_host_port(raw_url: str) -> bool:
    return "://" not in raw_url and bool(_HOST_PORT_RE.match(raw_url))


def to_ascii_hostname(hostname: str) -> str:
    """Return the ASCII (IDNA A-label / punycode) form of a hostname, for the
    Host header, TLS SNI and DNS lookups. ASCII hostnames are returned as-is.
    A hostname that cannot be IDNA-encoded is a clean HTTP 400, not a crash."""
    if hostname.isascii():
        return hostname
    try:
        import idna  # dependency of httpx; UTS #46 / IDNA 2008

        return idna.encode(hostname, uts46=True).decode("ascii")
    except Exception:
        pass
    try:
        return hostname.encode("idna").decode("ascii")
    except (UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid hostname") from exc


def normalize_public_url(raw_url: str) -> str:
    raw_url = raw_url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="URL is required")

    # Detect an explicit scheme BEFORE adding a default one: "https://" is
    # prepended only to a bare host ("example.ru/path"), never to a URL that
    # already has a different scheme ("data:image/gif;base64,...",
    # "javascript:...", "mailto:..."), which used to become a bogus
    # "https://data:image/..." and crash later on .port.
    scheme_match = _SCHEME_RE.match(raw_url)
    if scheme_match and not _looks_like_host_port(raw_url):
        if scheme_match.group(1).lower() not in {"http", "https"}:
            raise HTTPException(status_code=400, detail="Only HTTP and HTTPS are allowed")
    elif "://" not in raw_url:
        raw_url = "https://" + raw_url

    try:
        parts = urlsplit(raw_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid URL") from exc

    if parts.scheme.lower() not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="Only HTTP and HTTPS are allowed")

    if not parts.hostname:
        raise HTTPException(status_code=400, detail="URL must contain a hostname")

    if parts.username is not None or parts.password is not None:
        raise HTTPException(status_code=400, detail="Credentials in URL are not allowed")

    hostname = parts.hostname.rstrip(".").lower()
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(".localhost"):
        raise HTTPException(status_code=400, detail="Local addresses are not allowed")

    try:
        port = parts.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid URL") from exc
    if port is not None and port not in {80, 443}:
        raise HTTPException(status_code=400, detail="Only ports 80 and 443 are allowed")

    netloc = hostname if port is None else f"{hostname}:{port}"
    path = parts.path or "/"

    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, ""))


def _is_forbidden_ip(ip: ipaddress._BaseAddress) -> bool:
    return (
        ip in BLOCKED_IPS
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def resolve_and_validate_host(url: str) -> list[str]:
    parts = urlsplit(url)
    hostname = parts.hostname
    if not hostname:
        raise HTTPException(status_code=400, detail="Missing hostname")

    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None

    if literal is not None:
        if _is_forbidden_ip(literal):
            raise HTTPException(status_code=400, detail="Private or local IP addresses are not allowed")
        return [str(literal)]

    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(
                to_ascii_hostname(hostname),
                parts.port or (443 if parts.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            ),
            timeout=DNS_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        logger.warning("DNS lookup timed out after %.0fs: %s", DNS_TIMEOUT, hostname)
        raise HTTPException(status_code=504, detail=f"DNS lookup timed out for {hostname}") from exc
    except socket.gaierror as exc:
        logger.warning("DNS lookup failed: %s", hostname)
        raise HTTPException(status_code=400, detail="Hostname cannot be resolved") from exc

    addresses: set[str] = set()
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if _is_forbidden_ip(ip):
            raise HTTPException(
                status_code=400,
                detail="Hostname resolves to a private, local, or otherwise forbidden IP address",
            )
        addresses.add(str(ip))

    if not addresses:
        raise HTTPException(status_code=400, detail="Hostname has no usable public IP address")

    return sorted(addresses)


async def validate_public_url(url: str) -> str:
    normalized = normalize_public_url(url)
    await resolve_and_validate_host(normalized)
    return normalized


def resolve_relative_url(base_url: str, candidate: str) -> str:
    return urljoin(base_url, candidate)
