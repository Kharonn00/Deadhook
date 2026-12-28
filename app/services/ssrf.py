"""SSRF target validation and DNS pinning.

Two entry points exist.

1. validate_target_url(): synchronous check. Resolves the host and rejects
   private, loopback, link-local, and metadata addresses. Use it for control
   plane input (endpoint create and update).

2. resolve_and_validate(): asynchronous check for the dispatch path. It resolves
   the host without blocking the event loop. It returns a ResolvedTarget that
   carries a connect URL with a pinned IP address. The dispatcher connects to
   that IP. The Host header and the TLS SNI name keep the logical hostname.

Why pinning matters. A check-then-connect flow resolves the name two times. The
first answer passes the check. A hostile DNS server can answer the second lookup
with a private address. That is DNS rebinding. Pinning removes the second lookup.
"""

import asyncio
import ipaddress
import logging
import socket
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse, urlunparse

from app.config import settings
from app.services.metrics import record_dns_cache_hit, record_dns_cache_miss

logger = logging.getLogger(__name__)

DEFAULT_PORTS = {"http": 80, "https": 443}

# The cache stores pins for a short TTL only. A stale pin can route traffic
# to an address that the current DNS record no longer names. The timestamps
# use time.monotonic(), so a wall-clock change cannot corrupt the TTL checks.
_resolution_cache: Dict[Tuple[str, int], Tuple[float, str]] = {}


@dataclass(frozen=True)
class ResolvedTarget:
    """A validated dispatch target with an optional pinned IP address."""

    original_url: str
    connect_url: str
    host: str
    host_header: str
    ip: str
    pinned: bool
    sni_hostname: Optional[str]


class SSRFValidationError(ValueError):
    """Carry a translation code and parameters on an SSRF validation error.

    The string representation stays in English for logs and internal callers.
    API routers translate code and params for the caller locale.
    """

    def __init__(self, message: str, code: str, **params: object) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local / AWS / GCP / Azure metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fec0::/10"),
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("2001:20::/28"),
]


def is_private_ip(ip_str: str) -> bool:
    """Checks whether an IP address falls within private, link-local, or reserved ranges."""
    try:
        ip = ipaddress.ip_address(ip_str)
        # An IPv6 address can encode an IPv4 address. Unwrap it, or a mapped
        # private address would pass the v4 checks.
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or getattr(ip, "is_site_local", False)
        ):
            return True
        return any(ip in net for net in BLOCKED_NETWORKS)
    except ValueError:
        return True


def _validate_target_scheme(scheme: str, allow_private: bool = False) -> None:
    """Validate that an outbound target URL uses an allowed scheme.

    Rejects non-HTTP(S) schemes always, and rejects plain HTTP in production
    unless private targets are explicitly permitted.

    Args:
        scheme: Parsed URL scheme string.
        allow_private: Whether private/local targets are allowed.

    Raises:
        ValueError: If the scheme is disallowed.
    """
    if scheme not in ("http", "https"):
        raise SSRFValidationError(
            f"Disallowed URL scheme: '{scheme}'. Only HTTP and HTTPS are permitted.",
            "errors.api.ssrf_disallowed_scheme",
            scheme=scheme,
        )
    if (
        scheme == "http"
        and settings.is_production
        and not allow_private
        and not settings.ALLOW_PRIVATE_TARGETS
    ):
        raise SSRFValidationError(
            "Plain HTTP target URLs are not permitted in production. "
            "Use HTTPS or a CLI tunnel.",
            "errors.api.ssrf_http_not_permitted_prod",
        )


def _validate_url_characters_and_port(url: str) -> None:
    """Reject control characters and an invalid port before any early return.

    Python 3.12 strips CR, LF, and TAB inside urlparse(), and ``parsed.port``
    raises ValueError only when it is read. An IP-literal URL returns early in
    the target and proxy validators, so both checks run first, here.
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise SSRFValidationError(
            "URL must not contain control characters.",
            "errors.api.ssrf_url_control_chars",
        )
    try:
        parsed_port = urlparse(url).port
    except ValueError:
        raise SSRFValidationError(
            "URL has an invalid port number.",
            "errors.api.ssrf_url_invalid_port",
        )
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise SSRFValidationError(
            "URL has an invalid port number.",
            "errors.api.ssrf_url_invalid_port",
        )


def validate_target_url(url: str, allow_private: bool = False) -> str:
    """Validates that a destination URL is safe to dispatch to.
    
    Checks scheme, userinfo, and resolves DNS to prevent SSRF to internal networks.
    Raises ValueError if URL is invalid or targets a forbidden network.
    """
    if not url:
        raise SSRFValidationError(
            "Target URL cannot be empty.",
            "errors.api.ssrf_target_empty",
        )

    if url == "tunnel" or url.startswith("tunnel://"):
        return url

    _validate_url_characters_and_port(url)
    parsed = urlparse(url)
    _validate_target_scheme(parsed.scheme, allow_private=allow_private)

    if parsed.username is not None or parsed.password is not None:
        raise SSRFValidationError(
            "Target URL must not contain embedded user credentials.",
            "errors.api.ssrf_target_userinfo",
        )

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError(
            "Target URL lacks a valid hostname.",
            "errors.api.ssrf_target_no_host",
        )

    if allow_private or settings.ALLOW_PRIVATE_TARGETS:
        return url

    # Resolve hostname to verify destination IP addresses
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SSRFValidationError(
            f"Cannot resolve target hostname '{hostname}': {exc}",
            "errors.api.ssrf_dns_unresolvable",
            hostname=hostname,
            error=str(exc),
        ) from exc

    for _, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        if is_private_ip(ip_str):
            raise SSRFValidationError(
                f"Target URL resolves to restricted private or cloud metadata IP address: {ip_str}",
                "errors.api.ssrf_private_ip",
                ip=ip_str,
            )

    return url


async def resolve_and_validate_target_url(url: str, allow_private: bool = False) -> str:
    """Asynchronously validates that a destination URL is safe to dispatch to.

    Resolves the hostname without blocking the event loop (F-5).
    Raises ValueError if URL is invalid or targets a forbidden network.
    """
    if not url or not url.strip():
        raise SSRFValidationError(
            "Target URL cannot be empty.",
            "errors.api.ssrf_target_empty",
        )

    url_clean = url.strip()
    if url_clean == "tunnel" or url_clean.startswith("tunnel://"):
        return url_clean

    _validate_url_characters_and_port(url_clean)
    parsed = urlparse(url_clean)
    _validate_target_scheme(parsed.scheme, allow_private=allow_private)

    if parsed.username is not None or parsed.password is not None:
        raise SSRFValidationError(
            "Target URL must not contain embedded user credentials.",
            "errors.api.ssrf_target_userinfo",
        )

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError(
            "Target URL lacks a valid hostname.",
            "errors.api.ssrf_target_no_host",
        )

    if allow_private or settings.ALLOW_PRIVATE_TARGETS:
        return url_clean

    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if is_private_ip(hostname):
            raise SSRFValidationError(
                f"Target URL resolves to restricted private or cloud metadata IP address: {hostname}",
                "errors.api.ssrf_private_ip",
                ip=hostname,
            )
        return url_clean

    port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    await _resolve_public_ip(hostname, port)
    return url_clean


def _parse_target(url: str, allow_private: bool = False):
    """Parses the URL and checks its shape. Raises ValueError on a bad URL."""
    if not url:
        raise SSRFValidationError(
            "Target URL cannot be empty.",
            "errors.api.ssrf_target_empty",
        )

    parsed = urlparse(url)
    _validate_url_characters_and_port(url)
    _validate_target_scheme(parsed.scheme, allow_private=allow_private)

    if parsed.username is not None or parsed.password is not None:
        raise SSRFValidationError(
            "Target URL must not contain embedded user credentials.",
            "errors.api.ssrf_target_userinfo",
        )

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError(
            "Target URL lacks a valid hostname.",
            "errors.api.ssrf_target_no_host",
        )

    port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    return parsed, hostname, port, parsed.scheme


def _format_host_header(hostname: str, port: int, scheme: str) -> str:
    """Builds a Host header value that includes the port only when non-default."""
    if port == DEFAULT_PORTS[scheme]:
        return hostname
    return f"{hostname}:{port}"


def _format_netloc(ip: str, port: int, scheme: str) -> str:
    """Builds a URL netloc from a pinned IP address."""
    host_part = f"[{ip}]" if ":" in ip else ip
    if port == DEFAULT_PORTS[scheme]:
        return host_part
    return f"{host_part}:{port}"


_in_flight_dns: Dict[Tuple[str, int, int], asyncio.Task] = {}
_last_dns_prune_at: float = 0.0


def clear_dns_cache() -> None:
    """Clear all cached DNS resolutions (used for testing and cache reset)."""
    _resolution_cache.clear()
    _in_flight_dns.clear()


def _prune_resolution_cache(now: float) -> None:
    """Removes expired entries from DNS cache, and prunes oldest entries if over capacity."""
    global _last_dns_prune_at
    ttl = getattr(settings, "DNS_CACHE_TTL_SEC", 30.0)
    max_entries = getattr(settings, "DNS_CACHE_MAX_ENTRIES", 1000)
    if len(_resolution_cache) < max_entries and (now - _last_dns_prune_at) < max(ttl, 30.0):
        return
    _last_dns_prune_at = now

    # 1. Prune expired entries
    expired_keys = [k for k, (cached_at, _) in _resolution_cache.items() if (now - cached_at) >= ttl]
    for k in expired_keys:
        _resolution_cache.pop(k, None)

    # 2. If still over capacity, evict oldest 20%
    if len(_resolution_cache) >= max_entries:
        sorted_keys = sorted(_resolution_cache.keys(), key=lambda k: _resolution_cache[k][0])
        evict_count = max(1, len(sorted_keys) // 5)
        for k in sorted_keys[:evict_count]:
            _resolution_cache.pop(k, None)


async def _do_resolve_public_ip(hostname: str, port: int, cache_key: Tuple[str, int]) -> str:
    loop = asyncio.get_running_loop()
    try:
        addr_info = await asyncio.wait_for(
            loop.getaddrinfo(
                hostname,
                port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            ),
            timeout=5.0,
        )
    except asyncio.TimeoutError as exc:
        raise SSRFValidationError(
            f"DNS resolution timed out for '{hostname}'",
            "errors.api.ssrf_dns_timeout",
            hostname=hostname,
        ) from exc
    except socket.gaierror as exc:
        raise SSRFValidationError(
            f"Cannot resolve target hostname '{hostname}': {exc}",
            "errors.api.ssrf_dns_unresolvable",
            hostname=hostname,
            error=str(exc),
        ) from exc

    resolved_ips = []
    for entry in addr_info:
        sockaddr = entry[4]
        resolved_ips.append(str(sockaddr[0]))
    if not resolved_ips:
        raise SSRFValidationError(
            f"Cannot resolve target hostname '{hostname}': no addresses returned",
            "errors.api.ssrf_dns_no_addresses",
            hostname=hostname,
        )

    for ip_str in resolved_ips:
        if is_private_ip(ip_str):
            raise SSRFValidationError(
                f"Target URL resolves to restricted private or cloud metadata IP address: {ip_str}",
                "errors.api.ssrf_private_ip",
                ip=ip_str,
            )

    chosen_ip = next((ip for ip in resolved_ips if ":" not in ip), resolved_ips[0])
    now = time.monotonic()
    _prune_resolution_cache(now)
    _resolution_cache[cache_key] = (now, chosen_ip)
    return chosen_ip


async def _resolve_public_ip(hostname: str, port: int) -> str:
    """Resolves a hostname to one public IP address without blocking the event loop.

    All answers are checked. If any answer is private, the target is rejected.
    IPv4 answers are preferred for connection compatibility.
    Raises ValueError on a lookup failure or a blocked address.
    """
    cache_key = (hostname.lower(), port)
    now = time.monotonic()
    ttl = getattr(settings, "DNS_CACHE_TTL_SEC", 30.0)

    cached = _resolution_cache.get(cache_key)
    if cached is not None:
        cached_at, cached_ip = cached
        if (now - cached_at) < ttl:
            record_dns_cache_hit()
            return cached_ip
        _resolution_cache.pop(cache_key, None)

    record_dns_cache_miss()
    loop_id = id(asyncio.get_running_loop())
    flight_key = (cache_key[0], cache_key[1], loop_id)
    owner_task = _in_flight_dns.get(flight_key)
    is_owner = owner_task is None or owner_task.done()
    if is_owner:
        owner_task = asyncio.create_task(_do_resolve_public_ip(hostname, port, cache_key))
        owner_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        _in_flight_dns[flight_key] = owner_task
    try:
        return await asyncio.shield(owner_task)
    finally:
        if is_owner and _in_flight_dns.get(flight_key) is owner_task:
            _in_flight_dns.pop(flight_key, None)


async def resolve_and_validate(url: str, allow_private: bool = False) -> ResolvedTarget:
    """Resolves a dispatch target and returns a pinned connection description.

    The IP is pinned when private targets are blocked and the host is a name.
    The connect URL uses the pinned IP. The Host header and the TLS SNI name keep
    the logical hostname.
    """
    parsed, hostname, port, scheme = _parse_target(url, allow_private=allow_private)
    host_header = _format_host_header(hostname, port, scheme)

    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if allow_private or settings.ALLOW_PRIVATE_TARGETS:
        return ResolvedTarget(
            original_url=url,
            connect_url=url,
            host=hostname,
            host_header=host_header,
            ip=hostname if is_ip_literal else "",
            pinned=False,
            sni_hostname=None,
        )

    if is_ip_literal:
        if is_private_ip(hostname):
            raise SSRFValidationError(
                f"Target URL resolves to restricted private or cloud metadata IP address: {hostname}",
                "errors.api.ssrf_private_ip",
                ip=hostname,
            )
        return ResolvedTarget(
            original_url=url,
            connect_url=url,
            host=hostname,
            host_header=host_header,
            ip=hostname,
            pinned=False,
            sni_hostname=None,
        )

    pinned_ip = await _resolve_public_ip(hostname, port)
    connect_netloc = _format_netloc(pinned_ip, port, scheme)
    connect_url = urlunparse(
        (
            scheme,
            connect_netloc,
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",  # Do not forward a fragment.
        )
    )

    return ResolvedTarget(
        original_url=url,
        connect_url=connect_url,
        host=hostname,
        host_header=host_header,
        ip=pinned_ip,
        pinned=True,
        sni_hostname=hostname if scheme == "https" else None,
    )


# Alias that keeps the previous cache-reset name working for callers.
clear_resolution_cache = clear_dns_cache


def validate_proxy_url(url: str, allow_private: bool = False) -> str:
    """Validates that an egress proxy URL is safe and well-formed.

    Checks scheme (http/https), validates hostname, and resolves DNS to prevent
    internal proxy exploitation (e.g., SSRF targeting loopback, private ranges,
    or cloud metadata services). Embedded proxy credentials (user:pass) are permitted.
    Raises ValueError if the proxy URL is invalid or targets a forbidden network.
    """
    if not url or not url.strip():
        raise SSRFValidationError(
            "Proxy URL cannot be empty.",
            "errors.api.ssrf_proxy_empty",
        )

    url_str = url.strip()
    _validate_url_characters_and_port(url_str)
    parsed = urlparse(url_str)
    if parsed.scheme not in ("http", "https"):
        raise SSRFValidationError(
            f"Disallowed proxy scheme: '{parsed.scheme}'. Only HTTP and HTTPS proxies are permitted.",
            "errors.api.ssrf_proxy_disallowed_scheme",
            scheme=parsed.scheme,
        )

    # Proxy-Authorization over plain HTTP is readable in transit. In
    # production, a credentialed proxy URL must use HTTPS.
    if (
        parsed.scheme == "http"
        and (parsed.username is not None or parsed.password is not None)
        and not (allow_private or settings.ALLOW_PRIVATE_TARGETS)
        and not settings.DEBUG
    ):
        raise SSRFValidationError(
            "Plain HTTP proxy URLs with embedded credentials are not permitted in production. "
            "Use an HTTPS proxy URL.",
            "errors.api.ssrf_proxy_credentials_require_https",
        )

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError(
            "Proxy URL lacks a valid hostname.",
            "errors.api.ssrf_proxy_no_host",
        )

    if allow_private or settings.ALLOW_PRIVATE_TARGETS:
        return url_str

    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if is_private_ip(hostname):
            raise SSRFValidationError(
                f"Proxy URL resolves to restricted private or cloud metadata IP address: {hostname}",
                "errors.api.ssrf_proxy_private_ip",
                ip=hostname,
            )
        return url_str

    port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    try:
        addr_info = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SSRFValidationError(
            f"Cannot resolve proxy hostname '{hostname}': {exc}",
            "errors.api.ssrf_proxy_unresolvable",
            hostname=hostname,
            error=str(exc),
        ) from exc

    for entry in addr_info:
        sockaddr = entry[4]
        ip_str = sockaddr[0]
        if is_private_ip(ip_str):
            raise SSRFValidationError(
                f"Proxy URL resolves to restricted private or cloud metadata IP address: {ip_str}",
                "errors.api.ssrf_proxy_private_ip",
                ip=ip_str,
            )

    return url_str


async def resolve_and_validate_proxy(url: str, allow_private: bool = False) -> str:
    """Asynchronously validates an egress proxy URL against SSRF and private networks.

    Resolves the proxy hostname without blocking the event loop.
    Raises ValueError if the proxy URL is invalid or resolves to a restricted address.
    """
    if not url or not url.strip():
        raise SSRFValidationError(
            "Proxy URL cannot be empty.",
            "errors.api.ssrf_proxy_empty",
        )

    url_str = url.strip()
    _validate_url_characters_and_port(url_str)
    parsed = urlparse(url_str)
    if parsed.scheme not in ("http", "https"):
        raise SSRFValidationError(
            f"Disallowed proxy scheme: '{parsed.scheme}'. Only HTTP and HTTPS proxies are permitted.",
            "errors.api.ssrf_proxy_disallowed_scheme",
            scheme=parsed.scheme,
        )

    # Proxy-Authorization over plain HTTP is readable in transit. In
    # production, a credentialed proxy URL must use HTTPS.
    if (
        parsed.scheme == "http"
        and (parsed.username is not None or parsed.password is not None)
        and not (allow_private or settings.ALLOW_PRIVATE_TARGETS)
        and not settings.DEBUG
    ):
        raise SSRFValidationError(
            "Plain HTTP proxy URLs with embedded credentials are not permitted in production. "
            "Use an HTTPS proxy URL.",
            "errors.api.ssrf_proxy_credentials_require_https",
        )

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError(
            "Proxy URL lacks a valid hostname.",
            "errors.api.ssrf_proxy_no_host",
        )

    if allow_private or settings.ALLOW_PRIVATE_TARGETS:
        return url_str

    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if is_private_ip(hostname):
            raise SSRFValidationError(
                f"Proxy URL resolves to restricted private or cloud metadata IP address: {hostname}",
                "errors.api.ssrf_proxy_private_ip",
                ip=hostname,
            )
        return url_str

    port = parsed.port or DEFAULT_PORTS[parsed.scheme]
    pinned_ip = await _resolve_public_ip(hostname, port)

    if parsed.scheme == "https":
        # Keep hostname for TLS certificate verification; all resolved IPs were validated above.
        return url_str

    # Reconstruct URL with pinned IP to prevent proxy DNS rebinding
    netloc = _format_netloc(pinned_ip, port, parsed.scheme)
    if parsed.username or parsed.password:
        user_info = ""
        if parsed.username:
            user_info += parsed.username
        if parsed.password:
            user_info += f":{parsed.password}"
        netloc = f"{user_info}@{netloc}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


class _SSRFSafeNetworkBackend:
    """Wrap httpcore's AnyIOBackend to validate fresh DNS & pin IP at TCP connect time.

    Prevents DNS-rebinding TOCTOU when connecting to unpinned HTTPS proxies or
    hostnames without breaking TLS hostname verification (SNI/cert matching).
    """

    def __init__(self, inner=None, *, allow_private: bool = False) -> None:
        if inner is None:
            from httpcore._backends.anyio import AnyIOBackend

            inner = AnyIOBackend()
        self._inner = inner
        self._allow_private = allow_private

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options=None,
    ):
        target_host = host
        if not self._allow_private and not settings.ALLOW_PRIVATE_TARGETS:
            stripped_host = host.strip("[]")
            try:
                ipaddress.ip_address(stripped_host)
                is_literal = True
            except ValueError:
                is_literal = False

            if is_literal:
                if is_private_ip(stripped_host):
                    raise SSRFValidationError(
                        f"Target URL resolves to restricted private or cloud metadata IP address: {stripped_host}",
                        "errors.api.ssrf_private_ip",
                        ip=stripped_host,
                    )
                target_host = stripped_host
            else:
                loop = asyncio.get_running_loop()
                try:
                    addr_info = await asyncio.wait_for(
                        loop.getaddrinfo(
                            host,
                            port,
                            type=socket.SOCK_STREAM,
                            proto=socket.IPPROTO_TCP,
                        ),
                        timeout=5.0,
                    )
                except asyncio.TimeoutError as exc:
                    raise SSRFValidationError(
                        f"DNS resolution timed out for '{host}'",
                        "errors.api.ssrf_dns_timeout",
                        hostname=host,
                    ) from exc
                except socket.gaierror as exc:
                    raise SSRFValidationError(
                        f"Cannot resolve target hostname '{host}': {exc}",
                        "errors.api.ssrf_dns_unresolvable",
                        hostname=host,
                        error=str(exc),
                    ) from exc

                resolved_ips = [str(entry[4][0]) for entry in addr_info]
                if not resolved_ips:
                    raise SSRFValidationError(
                        f"Cannot resolve target hostname '{host}': no addresses returned",
                        "errors.api.ssrf_dns_no_addresses",
                        hostname=host,
                    )
                for ip_str in resolved_ips:
                    if is_private_ip(ip_str):
                        raise SSRFValidationError(
                            f"Target URL resolves to restricted private or cloud metadata IP address: {ip_str}",
                            "errors.api.ssrf_private_ip",
                            ip=ip_str,
                        )
                target_host = next(
                    (ip for ip in resolved_ips if ":" not in ip),
                    resolved_ips[0],
                )

        return await self._inner.connect_tcp(
            target_host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: Optional[float] = None,
        socket_options=None,
    ):
        return await self._inner.connect_unix_socket(
            path,
            timeout=timeout,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def install_ssrf_network_backend(client, *, allow_private: bool = False) -> None:
    """Attach `_SSRFSafeNetworkBackend` to an httpx.AsyncClient's transport and proxy mounts."""
    transports = []
    primary = getattr(client, "_transport", None)
    if primary is not None:
        transports.append(primary)
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, dict):
        transports.extend(mounts.values())

    for transport in transports:
        pool = getattr(transport, "_pool", None)
        if pool is not None and hasattr(pool, "_network_backend"):
            inner = getattr(pool, "_network_backend", None)
            if not isinstance(inner, _SSRFSafeNetworkBackend):
                pool._network_backend = _SSRFSafeNetworkBackend(
                    inner=inner,
                    allow_private=allow_private,
                )
