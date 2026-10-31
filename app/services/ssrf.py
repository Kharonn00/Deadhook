import ipaddress
import logging
import socket
from urllib.parse import urlparse
from app.config import settings

logger = logging.getLogger(__name__)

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
]


def is_private_ip(ip_str: str) -> bool:
    """Checks whether an IP address falls within private, link-local, or reserved ranges."""
    try:
        ip = ipaddress.ip_address(ip_str)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return True
        return any(ip in net for net in BLOCKED_NETWORKS)
    except ValueError:
        return True


def validate_target_url(url: str, allow_private: bool = False) -> str:
    """Validates that a destination URL is safe to dispatch to.
    
    Checks scheme, userinfo, and resolves DNS to prevent SSRF to internal networks.
    Raises ValueError if URL is invalid or targets a forbidden network.
    """
    if not url:
        raise ValueError("Target URL cannot be empty.")

    if url == "tunnel" or url.startswith("tunnel://"):
        return url

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Disallowed URL scheme: '{parsed.scheme}'. Only HTTP and HTTPS are permitted.")

    if parsed.username or parsed.password:
        raise ValueError("Target URL must not contain embedded user credentials.")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Target URL lacks a valid hostname.")

    if allow_private or settings.ALLOW_PRIVATE_TARGETS:
        return url

    # Resolve hostname to verify destination IP addresses
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve target hostname '{hostname}': {exc}") from exc

    for _, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        if is_private_ip(ip_str):
            raise ValueError(
                f"Target URL resolves to restricted private or cloud metadata IP address: {ip_str}"
            )

    return url
