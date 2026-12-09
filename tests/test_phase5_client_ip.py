"""Phase 5 tests: client IP resolution with opt-in proxy trust.

A client can spoof X-Forwarded-For. The resolver must use the socket peer
unless the peer is a configured trusted proxy, and then take the first
untrusted address from the right.
"""

from starlette.requests import Request

from app.config import settings
from app.services.client_ip import get_client_ip


def _request(peer: str, forwarded: str | None = None) -> Request:
    headers = []
    if forwarded is not None:
        headers.append((b"x-forwarded-for", forwarded.encode()))
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": headers,
            "client": (peer, 1234),
            "server": ("testserver", 80),
        }
    )


def test_peer_is_used_when_proxy_trust_is_off(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    request = _request("203.0.113.7", "198.51.100.9")
    assert get_client_ip(request) == "203.0.113.7"


def test_trusted_peer_header_is_used(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", ["10.0.0.0/8"])
    request = _request("10.0.0.5", "198.51.100.9, 10.0.0.6")
    assert get_client_ip(request) == "198.51.100.9"


def test_untrusted_peer_header_is_ignored(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", ["10.0.0.0/8"])
    request = _request("203.0.113.7", "198.51.100.9")
    assert get_client_ip(request) == "203.0.113.7"


def test_invalid_hop_is_skipped(monkeypatch):
    """P3-1 fail-closed hardening: malformed XFF hops fall back to the socket peer."""
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", ["10.0.0.0/8"])
    request = _request("10.0.0.5", "198.51.100.9, not-an-ip")
    assert get_client_ip(request) == "10.0.0.5"


def test_missing_header_returns_peer(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", ["10.0.0.0/8"])
    request = _request("10.0.0.5")
    assert get_client_ip(request) == "10.0.0.5"
