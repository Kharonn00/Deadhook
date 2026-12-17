"""Phase 1 hardening tests: cookie flags and Host header validation.

These tests prove two controls:

1. An explicit COOKIE_SECURE=false is rejected outside debug mode.
2. A request whose Host header is not an allowed domain returns 400.
   /healthz and /readyz stay reachable for platform health probes and
   external monitors.
"""

import httpx
import pytest

from app.config import Settings, settings
from app.main import app
from app.services.auth import extract_host_name, is_allowed_host


def _production_settings(**overrides):
    values = dict(
        ENVIRONMENT="production",
        DEBUG=False,
        DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/deadhook",
        SECRET_KEY="s" * 64,
        PAYLOAD_ENCRYPTION_KEY="k" * 64,
        METRICS_SECRET_TOKEN="metrics-token",
        ALLOWED_HOSTS=["deadhook.test"],
        BASE_URL="https://deadhook.test",
    )
    values.update(overrides)
    return Settings(**values)


def test_cookie_secure_false_is_rejected_in_production():
    with pytest.raises(ValueError, match="COOKIE_SECURE=false"):
        _production_settings(COOKIE_SECURE=False)


def test_cookie_secure_defaults_to_secure_when_debug_is_false():
    assert _production_settings().cookie_secure is True


def test_cookie_secure_defaults_to_insecure_when_debug_is_true():
    local = Settings(ENVIRONMENT="development", DEBUG=True, COOKIE_SECURE=None)
    assert local.cookie_secure is False


async def _get(path: str, base_url: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        return await client.get(path)


@pytest.mark.asyncio
async def test_host_header_rejects_unknown_domain(monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["deadhook.test"])
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.test")
    monkeypatch.setattr(settings, "DEBUG", False)

    bad = await _get("/definitely-not-a-route", "http://evil.example")
    assert bad.status_code == 400
    assert bad.json()["detail"] == "Invalid Host header"

    good = await _get("/definitely-not-a-route", "https://deadhook.test")
    assert good.status_code == 404

    health = await _get("/healthz", "http://evil.example")
    assert health.status_code == 200

    ready = await _get("/readyz", "http://evil.example")
    assert ready.status_code == 200


@pytest.mark.asyncio
async def test_host_header_allows_wildcard_subdomain_and_strips_port(monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["*.deadhook.test"])
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.test")
    monkeypatch.setattr(settings, "DEBUG", False)

    subdomain = await _get("/definitely-not-a-route", "https://api.deadhook.test")
    assert subdomain.status_code == 404

    with_port = await _get("/definitely-not-a-route", "http://deadhook.test:8080")
    assert with_port.status_code == 404


def test_is_allowed_host_supports_bracketed_ipv6_and_rejects_malformed(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.test")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["[::1]", "2001:db8::1"])

    assert extract_host_name("[::1]:8001") == "::1"
    assert extract_host_name("[0:0:0:0:0:0:0:1]:8001") == "::1"
    assert is_allowed_host("[::1]:8001") is True
    assert is_allowed_host("[::1]") is True
    assert is_allowed_host("[0:0:0:0:0:0:0:1]:8001") is True
    assert is_allowed_host("[2001:db8::1]:443") is True
    assert is_allowed_host("[2001:db8::2]:443") is False

    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["*"])
    for bad in ("[::1", "[::1]:abc", "[::1]:99999", "[::1]evil", "[not-ipv6]:8000", "deadhook.test:abc", "deadhook.test:"):
        assert extract_host_name(bad) is None
        assert is_allowed_host(bad) is False

    monkeypatch.setattr(settings, "DEBUG", True)
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["deadhook.test"])
    assert is_allowed_host("[::1]:8001") is True


@pytest.mark.asyncio
async def test_host_header_middleware_allows_bracketed_ipv6(monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["[::1]"])
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.test")
    monkeypatch.setattr(settings, "DEBUG", False)

    ok_resp = await _get("/definitely-not-a-route", "http://[::1]:8001")
    assert ok_resp.status_code == 404

    bad_resp = await _get("/definitely-not-a-route", "http://[2001:db8::2]:8001")
    assert bad_resp.status_code == 400
    assert bad_resp.json()["detail"] == "Invalid Host header"
