"""Tests for asynchronous SSRF validation and DNS pinning on the dispatch path."""

import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app import database
from app.config import settings
from app.models import Endpoint, EventStatus, WebhookEvent
from app.services.circuit_breaker import circuit_breaker
from app.services.crypto import encrypt_payload
from app.services.dispatcher import dispatch_event
from app.services.ssrf import (
    ResolvedTarget,
    clear_resolution_cache,
    resolve_and_validate,
)
from tests.conftest import http_response as httpx_response


def _fake_getaddrinfo(ip: str):
    """Builds a socket.getaddrinfo replacement that returns one fixed address."""

    def _impl(host, port, *args, **kwargs):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    return _impl


@pytest.fixture(autouse=True)
def _reset_dns_state(monkeypatch):
    """Block private targets and clear the DNS cache for every test."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    clear_resolution_cache()
    yield
    clear_resolution_cache()


@pytest.mark.asyncio
async def test_hostname_resolving_to_private_ip_is_rejected(monkeypatch):
    """Verify a public-looking name that resolves to loopback is blocked."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("127.0.0.1"))

    with pytest.raises(ValueError) as exc_info:
        await resolve_and_validate("https://internal.example.com/hook")

    assert "restricted private" in str(exc_info.value)


@pytest.mark.asyncio
async def test_private_ip_literal_is_rejected_without_lookup(monkeypatch):
    """Verify an IP literal in the private range is blocked before any lookup."""

    def _must_not_run(*args, **kwargs):
        raise AssertionError("DNS lookup must not run for an IP literal")

    monkeypatch.setattr(socket, "getaddrinfo", _must_not_run)

    with pytest.raises(ValueError):
        await resolve_and_validate("http://169.254.169.254/latest/meta-data/")

    with pytest.raises(ValueError):
        await resolve_and_validate("http://10.0.0.5/webhook")


@pytest.mark.asyncio
async def test_public_target_is_pinned_and_keeps_logical_host(monkeypatch):
    """Verify the connect URL uses the resolved IP and keeps Host and SNI names."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))

    resolved = await resolve_and_validate("https://hooks.example.com/wh")

    assert resolved.pinned is True
    assert resolved.ip == "93.184.216.34"
    assert resolved.connect_url == "https://93.184.216.34/wh"
    assert resolved.host == "hooks.example.com"
    assert resolved.host_header == "hooks.example.com"
    assert resolved.sni_hostname == "hooks.example.com"


@pytest.mark.asyncio
async def test_non_default_port_is_preserved_in_connect_url_and_host_header(monkeypatch):
    """Verify a non-default port stays on the Host header and the connect URL."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("203.0.114.9"))

    resolved = await resolve_and_validate("https://hooks.example.com:8443/wh?tenant=a")

    assert resolved.connect_url == "https://203.0.114.9:8443/wh?tenant=a"
    assert resolved.host_header == "hooks.example.com:8443"


@pytest.mark.asyncio
async def test_http_target_is_pinned_without_sni(monkeypatch):
    """Verify plain HTTP targets are pinned but carry no SNI name."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("203.0.114.10"))

    resolved = await resolve_and_validate("http://hooks.example.com/wh")

    assert resolved.connect_url == "http://203.0.114.10/wh"
    assert resolved.sni_hostname is None


@pytest.mark.asyncio
async def test_resolution_is_cached(monkeypatch):
    """Verify repeated validations of one host do not repeat the DNS lookup."""
    calls = {"count": 0}
    base_impl = _fake_getaddrinfo("93.184.216.34")

    def _counting(host, port, *args, **kwargs):
        calls["count"] += 1
        return base_impl(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _counting)

    first = await resolve_and_validate("https://hooks.example.com/wh")
    second = await resolve_and_validate("https://hooks.example.com/other")

    assert first.ip == second.ip
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_private_targets_allowed_returns_unpinned_url(monkeypatch):
    """Verify local development mode keeps the original URL without pinning."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("DNS lookup must not run when private targets are allowed")

    monkeypatch.setattr(socket, "getaddrinfo", _must_not_run)

    resolved = await resolve_and_validate("http://localhost:3000/webhook")

    assert resolved.pinned is False
    assert resolved.connect_url == "http://localhost:3000/webhook"
    assert resolved.host_header == "localhost:3000"


@pytest.mark.asyncio
async def test_dispatcher_connects_to_pinned_ip_and_keeps_host(setup_test_db):
    """Verify the dispatcher sends the request to the pinned IP with Host and SNI."""
    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Pinned Target",
            slug="pinned-target",
            target_url="https://hooks.example.com/wh",
            secret_token="sec_pinned_target",
            max_retries=5,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"order_id": 7}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        endpoint_id = endpoint.id
        event_id = event.id

    pinned = ResolvedTarget(
        original_url="https://hooks.example.com/wh",
        connect_url="https://93.184.216.34/wh",
        host="hooks.example.com",
        host_header="hooks.example.com",
        ip="93.184.216.34",
        pinned=True,
        sni_hostname="hooks.example.com",
    )

    sent = {}

    async def mock_send(self, request, **kwargs):
        sent["url"] = str(request.url)
        sent["headers"] = dict(request.headers)
        sent["extensions"] = request.extensions
        return httpx_response(200, content=b'{"ok": true}')

    with patch(
        "app.services.dispatcher.resolve_and_validate",
        new=AsyncMock(return_value=pinned),
    ), patch.object(httpx.AsyncClient, "send", mock_send):
        async with database.AsyncSessionLocal() as session:
            success, error = await dispatch_event(session, event_id)

    assert success is True, error

    assert sent["url"].startswith("https://93.184.216.34")
    assert sent["headers"]["host"] == "hooks.example.com"
    assert sent["extensions"]["sni_hostname"] == "hooks.example.com"

    await circuit_breaker.reset(f"ep_{endpoint_id}")


@pytest.mark.asyncio
async def test_dispatcher_blocks_private_resolution(setup_test_db, monkeypatch):
    """Verify a blocked resolution marks the delivery failed and is not sent."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("127.0.0.1"))

    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Rebinding Target",
            slug="rebinding-target",
            target_url="https://rebind.example.com/wh",
            secret_token="sec_rebinding_target",
            max_retries=5,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"order_id": 8}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        endpoint_id = endpoint.id
        event_id = event.id

    request_mock = AsyncMock()

    with patch.object(httpx.AsyncClient, "send", request_mock):
        async with database.AsyncSessionLocal() as session:
            success, error = await dispatch_event(session, event_id)

    assert success is False
    assert "security validation error" in (error or "").lower()
    assert request_mock.called is False

    await circuit_breaker.reset(f"ep_{endpoint_id}")
