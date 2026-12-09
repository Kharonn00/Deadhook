"""Resolve the client IP address with opt-in proxy header trust.

The socket peer is the only address a client cannot forge. Behind a proxy, the
peer is the proxy, so every tenant shares one rate-limit bucket. Enable
TRUST_PROXY_HEADERS only when a trusted proxy sits in front of the app, and
list the proxy addresses or CIDRs in TRUSTED_PROXY_CIDRS.

The resolver walks X-Forwarded-For from the right and returns the first address
that is not a trusted proxy. A client can prepend arbitrary entries, so the
right side is the part written by the trusted proxy.
"""

from functools import lru_cache
import ipaddress
from typing import Optional

from fastapi import Request

from app.config import settings


def _parse_ip(value: str) -> Optional[ipaddress._BaseAddress]:
    try:
        addr = ipaddress.ip_address(value.strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        return addr
    except ValueError:
        return None


@lru_cache(maxsize=8)
def _parse_trusted_cidrs(
    cidrs: tuple[str, ...],
) -> tuple[ipaddress._BaseNetwork, ...]:
    parsed: list[ipaddress._BaseNetwork] = []
    for entry in cidrs:
        try:
            parsed.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return tuple(parsed)


def _is_trusted_proxy(value: str) -> bool:
    address = _parse_ip(value)
    if address is None:
        return False
    for network in _parse_trusted_cidrs(tuple(settings.trusted_proxy_cidrs)):
        if address in network:
            return True
    return False


def get_client_ip(request: Request) -> str:
    """Return the client IP. Trust X-Forwarded-For only from a trusted peer."""
    peer = request.client.host if request.client else "unknown"
    if not settings.TRUST_PROXY_HEADERS:
        return peer
    if not _is_trusted_proxy(peer):
        return peer

    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    # A request can carry the header more than once. Joining the values
    # keeps the hop order across all headers.
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    for hop in reversed(hops):
        address = _parse_ip(hop)
        if address is None:
            return peer
        if not _is_trusted_proxy(str(address)):
            return str(address)
    # Every hop is a trusted proxy, so no entry names the client. The peer
    # address is then the best available answer.
    return peer
