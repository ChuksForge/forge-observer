"""
packages/alerts/notifiers/url_guard.py

Outbound-URL safety for user-supplied webhook destinations (SSRF protection).

A webhook URL is chosen by whoever creates the rule, and the server makes the request.
Without a guard a user could point it at cloud metadata (169.254.169.254), localhost
services, or the internal network. The guard:

  * allows only http/https, with a host and no embedded credentials
  * rejects private, loopback, link-local, reserved, multicast and unspecified addresses,
    including IPv4-mapped IPv6 and names that merely resolve to such addresses
  * is enforced at SEND time by resolving the host and checking every address

Residual risk: the host is resolved here and again by the HTTP client, so a hostile DNS
server could change its answer in between (DNS rebinding). Run workers with network-level
egress restrictions if webhooks are exposed to untrusted users.

FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS=true disables the address checks (local development
and tests only).
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit


class UnsafeURLError(ValueError):
    """The URL is malformed or points somewhere webhooks must not go."""


def allow_private() -> bool:
    return os.getenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "false").lower() == "true"


def check_url_syntax(url):
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURLError("URL is required")
    if len(url) > 2048:
        raise UnsafeURLError("URL is too long")
    if any(ch in url for ch in "\r\n\t "):
        raise UnsafeURLError("URL contains whitespace")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError("only http and https URLs are allowed")
    if not parts.hostname:
        raise UnsafeURLError("URL has no host")
    if parts.username or parts.password:
        raise UnsafeURLError("credentials in the URL are not allowed")
    try:
        parts.port
    except ValueError:
        raise UnsafeURLError("URL has an invalid port")
    return parts


def is_public_ip(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return bool(ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified
                                      or ip.is_loopback or ip.is_link_local))


def _is_local_name(host: str) -> bool:
    h = host.lower().rstrip(".")
    return h == "localhost" or h.endswith(".localhost") or h.endswith(".local") \
        or h.endswith(".internal")


def check_literal_host(host: str) -> None:
    """Reject literal private IPs and obviously local names (no DNS lookup)."""
    if allow_private():
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _is_local_name(host):
            raise UnsafeURLError("local host names are not allowed")
        return
    if not is_public_ip(ip):
        raise UnsafeURLError("private or internal addresses are not allowed")


async def _resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def assert_public_destination(url: str) -> None:
    """Authoritative send-time check. Raises UnsafeURLError if the URL is not allowed."""
    parts = check_url_syntax(url)
    if allow_private():
        return
    host = parts.hostname
    check_literal_host(host)
    try:
        ipaddress.ip_address(host)
        return                                    # a public literal; already checked
    except ValueError:
        pass

    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addresses = await _resolve(host, port)
    except OSError:
        raise UnsafeURLError("could not resolve the host")
    if not addresses:
        raise UnsafeURLError("could not resolve the host")
    for addr in addresses:
        if not is_public_ip(ipaddress.ip_address(addr.split("%")[0])):
            raise UnsafeURLError("host resolves to a private or internal address")
