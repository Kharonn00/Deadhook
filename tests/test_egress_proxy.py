import socket
from unittest.mock import AsyncMock, patch, MagicMock
import pytest
import httpx

from app import database
from app.config import settings
from app.models import Endpoint, WebhookEvent, EventStatus
from app.services.crypto import encrypt_value, decrypt_value, PayloadIntegrityError, encrypt_payload
from app.services.ssrf import (
    validate_proxy_url,
    resolve_and_validate_proxy,
    clear_resolution_cache,
    ResolvedTarget,
)
from app.services.dispatcher import dispatch_event
from app.services.circuit_breaker import circuit_breaker
from tests.conftest import get_event, http_response as httpx_response
import datetime
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def _generate_test_mtls_credentials():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "DeadHook Test"),
        x509.NameAttribute(NameOID.COMMON_NAME, "client.deadhook.local"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("utf-8")
    return cert_pem, key_pem


def _fake_getaddrinfo(ip: str):
    """Builds a socket.getaddrinfo replacement that returns one fixed address."""
    def _impl(host, port, *args, **kwargs):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]
    return _impl


def test_encrypt_decrypt_value():
    """Verify AES-256-GCM encryption and decryption of string values."""
    original = "http://user:secret123@proxy.enterprise.corp:8080"
    encrypted = encrypt_value(original)

    assert encrypted is not None
    assert isinstance(encrypted, str)
    # Stored as hex starting with 'DHG1' (44484731)
    assert encrypted.startswith("44484731")
    assert "secret123" not in encrypted

    # Decrypt recovers original
    decrypted = decrypt_value(encrypted)
    assert decrypted == original

    # Empty / None handling
    assert encrypt_value(None) is None
    assert encrypt_value("") is None
    assert decrypt_value(None) is None
    assert decrypt_value("") is None


def test_decrypt_value_fail_closed_on_tampering():
    """Verify decrypt_value raises PayloadIntegrityError when ciphertext is tampered."""
    original = "http://proxy.example.com:8080"
    encrypted = encrypt_value(original)
    assert encrypted is not None

    # Tamper with the ciphertext portion
    tampered = encrypted[:20] + ("00" if encrypted[20:22] != "00" else "ff") + encrypted[22:]

    with pytest.raises(PayloadIntegrityError):
        decrypt_value(tampered)


@pytest.mark.asyncio
async def test_endpoint_model_egress_proxy_encryption(setup_test_db):
    """Verify endpoint egress proxy URL is stored encrypted at rest in the database."""
    proxy_url = "http://corporate-proxy.example.internal:3128"

    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Proxy Route Endpoint",
            slug="proxy-route-endpoint",
            target_url="https://api.partner.com/events",
            secret_token="sec_proxy_endpoint_test",
        )
        ep.egress_proxy_url = proxy_url
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        # Raw column is encrypted hex string, not plaintext
        assert ep.egress_proxy_url_encrypted is not None
        assert ep.egress_proxy_url_encrypted.startswith("44484731")
        assert "corporate-proxy" not in ep.egress_proxy_url_encrypted

        # Property getter transparently decrypts
        assert ep.egress_proxy_url == proxy_url


def test_validate_proxy_url_rejections(monkeypatch):
    """Verify SSRF validation rejects private IPs, loopback, and bad schemes."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)

    # Disallowed scheme
    with pytest.raises(ValueError, match="Disallowed proxy scheme"):
        validate_proxy_url("socks5://proxy.example.com:1080")

    with pytest.raises(ValueError, match="Disallowed proxy scheme"):
        validate_proxy_url("ftp://proxy.example.com:21")

    # Private IP literals
    with pytest.raises(ValueError, match="restricted private or cloud metadata"):
        validate_proxy_url("http://127.0.0.1:8080")

    with pytest.raises(ValueError, match="restricted private or cloud metadata"):
        validate_proxy_url("http://169.254.169.254:8080")

    with pytest.raises(ValueError, match="restricted private or cloud metadata"):
        validate_proxy_url("http://10.0.0.1:3128")

    # Hostname resolving to private IP
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("127.0.0.1"))
    with pytest.raises(ValueError, match="restricted private or cloud metadata"):
        validate_proxy_url("http://internal-host.corporate.local:8080")


def test_validate_proxy_url_success(monkeypatch):
    """Verify valid public proxies (with or without credentials) pass validation."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))

    valid_url = "http://proxy.example.com:8080"
    assert validate_proxy_url(valid_url) == valid_url

    valid_with_auth = "http://myuser:mypassword@proxy.example.com:8080"
    assert validate_proxy_url(valid_with_auth) == valid_with_auth


def test_mask_proxy_url_credentials():
    """Verify API responses mask embedded proxy credentials but keep host and port."""
    from app.routers.api import _mask_proxy_url

    # Password replaced with ****, username and endpoint preserved
    assert (
        _mask_proxy_url("http://myuser:mypassword@proxy.example.com:8080")
        == "http://myuser:****@proxy.example.com:8080"
    )
    # URL without credentials passes through unchanged
    assert _mask_proxy_url("http://proxy.example.com:8080") == "http://proxy.example.com:8080"
    # Empty / None
    assert _mask_proxy_url(None) is None
    assert _mask_proxy_url("") == ""


@pytest.mark.asyncio
async def test_resolve_and_validate_proxy_async(monkeypatch):
    """Verify asynchronous proxy SSRF validation."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    clear_resolution_cache()

    # Rejection of loopback
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("127.0.0.1"))
    with pytest.raises(ValueError, match="restricted private or cloud metadata"):
        await resolve_and_validate_proxy("http://rebinding-proxy.example.com:8080")

    # Success for public address
    clear_resolution_cache()
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))
    res = await resolve_and_validate_proxy("http://public-proxy.example.com:8080")
    # The validator returns the URL rewritten with the resolved IP. The pinned
    # IP is what the dispatcher connects to, so a second DNS answer cannot
    # redirect the connection (DNS rebinding).
    assert res == "http://93.184.216.34:8080"


@pytest.mark.asyncio
async def test_dispatcher_configures_httpx_proxy(setup_test_db, monkeypatch):
    """Verify dispatch_event passes decrypted egress proxy to httpx.AsyncClient."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    proxy_url = "http://proxy.corp.example:8080"

    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Proxy Dispatched Endpoint",
            slug="proxy-dispatched-ep",
            target_url="https://hooks.partner.com/webhook",
            secret_token="sec_proxy_dispatch",
            max_retries=3,
        )
        endpoint.egress_proxy_url = proxy_url
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"charge": "ch_proxy_123"}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        endpoint_id = endpoint.id
        event_id = event.id

    captured_client_kwargs = {}
    original_init = httpx.AsyncClient.__init__

    def wrapped_init(self, *args, **kwargs):
        captured_client_kwargs.update(kwargs)
        original_init(self, *args, **kwargs)

    async def mock_send(self, request, **kwargs):
        return httpx_response(200, content=b'{"received": true}')

    with patch.object(httpx.AsyncClient, "__init__", wrapped_init), \
         patch.object(httpx.AsyncClient, "send", mock_send):
        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)

    assert success is True, err
    assert "proxy" in captured_client_kwargs
    assert captured_client_kwargs["proxy"] == proxy_url

    await circuit_breaker.reset(f"ep_{endpoint_id}")


@pytest.mark.asyncio
async def test_dispatcher_egress_proxy_with_mtls(setup_test_db, monkeypatch):
    """Verify dispatch_event configures BOTH egress proxy AND mTLS client certificates."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    cert_pem, key_pem = _generate_test_mtls_credentials()
    proxy_url = "http://proxy.bank.corp:3128"

    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Proxy mTLS Banking Target",
            slug="proxy-mtls-banking",
            target_url="https://core-banking.bank.com/webhook",
            secret_token="sec_proxy_mtls",
            mtls_enabled=True,
            mtls_certificate_pem=cert_pem,
        )
        endpoint.mtls_private_key = key_pem
        endpoint.egress_proxy_url = proxy_url
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"transfer_id": "tx_999"}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        endpoint_id = endpoint.id
        event_id = event.id

    captured_client_kwargs = {}
    original_init = httpx.AsyncClient.__init__

    def wrapped_init(self, *args, **kwargs):
        captured_client_kwargs.update(kwargs)
        original_init(self, *args, **kwargs)

    async def mock_send(self, request, **kwargs):
        return httpx_response(200, content=b'{"status": "processed"}')

    with patch.object(httpx.AsyncClient, "__init__", wrapped_init), \
         patch.object(httpx.AsyncClient, "send", mock_send):
        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)

    assert success is True, err
    assert captured_client_kwargs.get("proxy") == proxy_url
    assert captured_client_kwargs.get("verify") is not True
    assert captured_client_kwargs.get("verify") is not None  # Loaded SSLContext

    await circuit_breaker.reset(f"ep_{endpoint_id}")


@pytest.mark.asyncio
async def test_dispatcher_egress_proxy_fail_closed_on_corrupted_key(setup_test_db):
    """Verify corrupted egress proxy ciphertext fails closed into DEAD_LETTER without unproxied dispatch."""
    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Corrupted Proxy EP",
            slug="corrupted-proxy-ep",
            target_url="https://api.victim.com/sensitive-hook",
            secret_token="sec_corrupt_proxy",
            egress_proxy_url_encrypted="44484731deadbeefbadtag00000000000000000000",
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"secret": "data"}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        event_id = event.id
        endpoint_id = endpoint.id

    request_mock = AsyncMock()
    with patch.object(httpx.AsyncClient, "send", request_mock):
        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)

    assert success is False
    assert "decryption failed" in err.lower()
    # Request MUST NEVER have been sent directly without the proxy!
    assert request_mock.called is False

    # Event in database must be DEAD_LETTER
    async with database.AsyncSessionLocal() as session:
        refreshed = await get_event(session, event_id)
        assert refreshed.status == EventStatus.DEAD_LETTER
        assert "Egress proxy decryption failed" in refreshed.last_error

    await circuit_breaker.reset(f"ep_{endpoint_id}")


@pytest.mark.asyncio
async def test_dispatcher_blocks_private_proxy_resolution(setup_test_db, monkeypatch):
    """Verify SSRF guard blocks dispatch if proxy resolves to a restricted private address."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    clear_resolution_cache()
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("127.0.0.1"))

    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Malicious Proxy EP",
            slug="malicious-proxy-ep",
            target_url="https://api.partner.com/events",
            secret_token="sec_malicious_proxy",
        )
        endpoint.egress_proxy_url = "http://internal-metadata.evil.com:8080"
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"attack": "ssrf"}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        event_id = event.id
        endpoint_id = endpoint.id

    request_mock = AsyncMock()
    with patch.object(httpx.AsyncClient, "send", request_mock):
        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)

    assert success is False
    assert "security validation error" in (err or "").lower()
    assert request_mock.called is False

    await circuit_breaker.reset(f"ep_{endpoint_id}")


@pytest.mark.asyncio
async def test_endpoint_api_crud_egress_proxy(auth_client, setup_test_db, monkeypatch):
    """Verify API create, get, and update routes handle egress_proxy_url correctly."""
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    proxy_url = "http://enterprise-proxy.test.local:8080"

    # 1. Create endpoint with egress_proxy_url
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "API Proxy Test EP",
            "slug": "api-proxy-test-ep",
            "target_url": "https://api.external.com/webhooks",
            "egress_proxy_url": proxy_url,
        },
    )
    assert create_res.status_code == 201
    created_data = create_res.json()
    assert created_data["egress_proxy_url"] == proxy_url
    ep_id = created_data["id"]

    # 2. Get endpoint returns decrypted egress_proxy_url
    get_res = await auth_client.get(f"/api/endpoints/{ep_id}")
    assert get_res.status_code == 200
    get_data = get_res.json()
    assert get_data["egress_proxy_url"] == proxy_url

    # 2b. Get endpoint with embedded credentials masks the password in the response
    cred_proxy = "http://svcuser:svcpassword@example-proxy.test.local:8080"
    cred_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "API Cred Proxy EP",
            "slug": "api-cred-proxy-ep",
            "target_url": "https://api.external.com/webhooks",
            "egress_proxy_url": cred_proxy,
        },
    )
    assert cred_res.status_code == 201
    assert cred_res.json()["egress_proxy_url"] == "http://svcuser:****@example-proxy.test.local:8080"
    assert "svcpassword" not in cred_res.json()["egress_proxy_url"]
    cred_ep_id = cred_res.json()["id"]

    # 3. Update egress_proxy_url
    new_proxy = "http://new-proxy.test.local:3128"
    put_res = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"egress_proxy_url": new_proxy},
    )
    assert put_res.status_code == 200
    assert put_res.json()["egress_proxy_url"] == new_proxy

    # 4. Remove egress_proxy_url
    clear_res = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"egress_proxy_url": None},
    )
    assert clear_res.status_code == 200
    assert clear_res.json()["egress_proxy_url"] is None

    # 5. Reject invalid SSRF proxy URL on create when private targets disallowed
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    bad_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Bad SSRF Proxy EP",
            "slug": "bad-ssrf-proxy-ep",
            "target_url": "https://api.external.com/webhooks",
            "egress_proxy_url": "http://127.0.0.1:8080",
        },
    )
    assert bad_res.status_code == 400
    assert "Invalid egress proxy URL" in bad_res.json()["detail"]
