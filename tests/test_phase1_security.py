import os
import subprocess
import sys
from pathlib import Path
from typing import Any
import pytest
import pytest_asyncio
import httpx
from unittest.mock import patch, AsyncMock
from pydantic import ValidationError

from app.config import Settings, INSECURE_DEFAULT_SECRET_KEY, settings
from app.services.ssrf import is_private_ip, validate_target_url
from app.models import Endpoint, WebhookEvent, EventStatus
from app.services.dispatcher import dispatch_event
import app.database as db_module
from tests.conftest import http_response as httpx_response


# Production-grade datastore and host values. These tests assert on the secret
# and payload guards, so the datastore and host guards must not fire first.
PROD_KWARGS: dict[str, Any] = dict(
    METRICS_SECRET_TOKEN="metrics-token",
    DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/deadhook",
    ALLOWED_HOSTS=["api.deadhook.test"],
    BASE_URL="https://api.deadhook.test",
)


def test_production_secrets_validation():
    """F-01: Settings should refuse to start with DEBUG=False if SECRET_KEY is insecure or PAYLOAD_ENCRYPTION_KEY is unset."""
    # 1. Insecure default secret key
    with pytest.raises(ValidationError) as exc1:
        Settings(
            DEBUG=False,
            SECRET_KEY=INSECURE_DEFAULT_SECRET_KEY,
            PAYLOAD_ENCRYPTION_KEY="valid_32_byte_key_1234567890123",
            **PROD_KWARGS,
        )
    assert "SECRET_KEY must be overridden" in str(exc1.value)

    # 2. Too short secret key (<32 chars)
    with pytest.raises(ValidationError) as exc2:
        Settings(
            DEBUG=False,
            SECRET_KEY="short_key_123",
            PAYLOAD_ENCRYPTION_KEY="valid_32_byte_key_1234567890123",
            **PROD_KWARGS,
        )
    assert "SECRET_KEY must be overridden" in str(exc2.value)

    # 3. Missing payload encryption key when ENCRYPT_PAYLOADS_AT_REST is True
    with pytest.raises(ValidationError) as exc3:
        Settings(
            DEBUG=False,
            SECRET_KEY="a" * 32,
            ENCRYPT_PAYLOADS_AT_REST=True,
            PAYLOAD_ENCRYPTION_KEY=None,
            **PROD_KWARGS,
        )
    assert "PAYLOAD_ENCRYPTION_KEY must be explicitly set" in str(exc3.value)

    # 4. Valid production settings succeed
    valid_settings = Settings(
        DEBUG=False,
        SECRET_KEY="a" * 32,
        ENCRYPT_PAYLOADS_AT_REST=True,
        PAYLOAD_ENCRYPTION_KEY="b" * 32,
        **PROD_KWARGS,
    )
    assert valid_settings.DEBUG is False
    assert len(valid_settings.SECRET_KEY) == 32


def test_metrics_token_required_when_not_debug():
    """NET-1: /metrics must never run unauthenticated outside DEBUG. The
    production validator refuses to boot without METRICS_SECRET_TOKEN."""
    with pytest.raises(ValidationError) as exc:
        Settings(
            DEBUG=False,
            SECRET_KEY="a" * 32,
            ENCRYPT_PAYLOADS_AT_REST=True,
            PAYLOAD_ENCRYPTION_KEY="b" * 32,
            **{**PROD_KWARGS, "METRICS_SECRET_TOKEN": None},
        )
    assert "METRICS_SECRET_TOKEN must be set" in str(exc.value)


@pytest.mark.asyncio
async def test_production_docs_disabled_and_metrics_gated(client, auth_client, monkeypatch):
    """F-09: Production config unmounts /docs, /redoc, /openapi.json and gates /metrics behind Bearer token."""
    repo_root = Path(__file__).resolve().parent.parent
    prod_env = dict(os.environ)
    prod_env.update({
        "DEBUG": "false",
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/deadhook",
        "SECRET_KEY": "s" * 40,
        "PAYLOAD_ENCRYPTION_KEY": "k" * 40,
        "ALLOWED_HOSTS": "prod.deadhook.test",
        "BASE_URL": "https://prod.deadhook.test",
        "METRICS_SECRET_TOKEN": "prod_metrics_secret_123",
        "ALLOW_PRIVATE_TARGETS": "false",
        "COOKIE_SECURE": "true",
        "ENCRYPT_PAYLOADS_AT_REST": "true",
        "EMAIL_PROVIDER": "none",
        "QUEUE_BACKEND": "builtin",
        "STATE_BACKEND": "memory",
        "PROCESS_MODE": "server",
        "WEB_CONCURRENCY": "1",
    })
    probe_script = (
        "from starlette.testclient import TestClient\n"
        "from app.main import app\n"
        "c = TestClient(app)\n"
        "hdrs = {'Host': 'prod.deadhook.test'}\n"
        "for p in ('/docs', '/redoc', '/openapi.json'):\n"
        "    r = c.get(p, headers=hdrs)\n"
        "    assert r.status_code == 404, f'{p} -> {r.status_code}'\n"
        "assert c.get('/metrics', headers=hdrs).status_code == 401\n"
        "assert c.get('/metrics?token=prod_metrics_secret_123', headers=hdrs).status_code == 401\n"
        "assert c.get('/metrics', headers={**hdrs, 'Authorization': 'Bearer wrong'}).status_code == 401\n"
        "ok = c.get('/metrics', headers={**hdrs, 'Authorization': 'Bearer prod_metrics_secret_123'})\n"
        "assert ok.status_code == 200, ok.text\n"
        "print('PROD_GATE_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        cwd=str(repo_root),
        env=prod_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "PROD_GATE_OK" in proc.stdout

    # Also verify template docs_enabled gating and /metrics token / fail-closed behavior in-process.
    monkeypatch.setattr(settings, "DEBUG", False)

    home_res = await client.get("/")
    assert home_res.status_code == 200
    assert 'href="/docs"' not in home_res.text

    dash_res = await auth_client.get("/dashboard")
    assert dash_res.status_code == 200
    assert 'href="/docs"' not in dash_res.text

    monkeypatch.setattr(settings, "METRICS_SECRET_TOKEN", None)
    assert (await client.get("/metrics")).status_code == 503

    monkeypatch.setattr(settings, "METRICS_SECRET_TOKEN", "prod_metrics_secret_123")
    assert (await client.get("/metrics")).status_code == 401
    assert (await client.get("/metrics?token=prod_metrics_secret_123")).status_code == 401
    assert (
        await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
    ).status_code == 401
    assert (
        await client.get("/metrics", headers={"Authorization": "Bearer prod_metrics_secret_123"})
    ).status_code == 200


def test_ssrf_ipv6_and_unspecified_blocking():
    """F-02: is_private_ip blocks IPv4-mapped IPv6 and unspecified IPv6 addresses."""
    assert is_private_ip("::ffff:169.254.169.254") is True
    assert is_private_ip("::ffff:127.0.0.1") is True
    assert is_private_ip("::ffff:10.0.0.1") is True
    assert is_private_ip("::") is True
    assert is_private_ip("127.0.0.1") is True
    assert is_private_ip("169.254.169.254") is True
    assert is_private_ip("8.8.8.8") is False


@pytest.mark.asyncio
async def test_endpoint_ssrf_validation_on_create_and_update(auth_client):
    """F-02: POST /api/endpoints and PUT /api/endpoints/{id} enforce SSRF checks."""
    # When ALLOW_PRIVATE_TARGETS is False, loopback / private IPs are rejected
    with patch("app.services.ssrf.settings.ALLOW_PRIVATE_TARGETS", False):
        # 1. Reject loopback on creation
        res = await auth_client.post(
            "/api/endpoints",
            json={
                "name": "Internal Service",
                "slug": "internal-svc",
                "target_url": "http://127.0.0.1:8080/hook",
            },
        )
        assert res.status_code == 400
        assert "restricted private or cloud metadata IP address" in res.json()["detail"]

        # 2. Reject cloud metadata address
        res_meta = await auth_client.post(
            "/api/endpoints",
            json={
                "name": "Metadata Service",
                "slug": "meta-svc",
                "target_url": "http://169.254.169.254/latest/meta-data/",
            },
        )
        assert res_meta.status_code == 400
        assert "restricted private or cloud metadata IP address" in res_meta.json()["detail"]

    # 3. Valid public URL succeeds
    res_ok = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Valid External Service",
            "slug": "valid-ext-svc",
            "target_url": "https://example.com/webhook",
        },
    )
    assert res_ok.status_code == 201
    ep_id = res_ok.json()["id"]

    # 4. Reject update to loopback target
    with patch("app.services.ssrf.settings.ALLOW_PRIVATE_TARGETS", False):
        res_update = await auth_client.put(
            f"/api/endpoints/{ep_id}",
            json={"target_url": "http://192.168.1.1/admin"},
        )
        assert res_update.status_code == 400
        assert "restricted private or cloud metadata IP address" in res_update.json()["detail"]


@pytest.mark.asyncio
async def test_simulate_upgrade_disabled_in_production(auth_client):
    """F-03: POST /api/billing/simulate-upgrade returns 403 Forbidden when DEBUG=False."""
    with patch("app.routers.billing.settings.DEBUG", False):
        res = await auth_client.post("/api/billing/simulate-upgrade")
        assert res.status_code == 403
        assert "Plan simulation is disabled in production" in res.json()["detail"]


@pytest.mark.asyncio
async def test_dispatcher_cross_origin_redirect_strips_sensitive_headers():
    """F-05: Dispatcher handles cross-origin redirects without NameError and strips sensitive headers."""
    async with db_module.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_test123",
            name="Redirect Test",
            slug="redirect-test-ep",
            target_url="https://primary.example.com/hook",
            is_active=True,
            max_retries=3,
            timeout_sec=5.0,
        )
        ep.set_custom_headers({
            "Authorization": "Bearer downstream_token",
            "X-Api-Key": "secret_key_123",
            "X-Custom-Trace": "trace_abc",
        })
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"msg": "test"}',
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)

        # Mock httpx client:
        # Hop 1: https://primary.example.com/hook returns 302 Location: https://secondary.example.com/final
        # Hop 2: https://secondary.example.com/final returns 200 OK
        hop_requests = []

        async def mock_send(request, **kwargs):
            url = str(request.url)
            hop_requests.append({"url": url, "headers": dict(request.headers)})
            if url == "https://primary.example.com/hook":
                return httpx_response(
                    302,
                    headers={"location": "https://secondary.example.com/final"},
                )
            return httpx_response(200, content=b"Success")

        with patch("httpx.AsyncClient.send", side_effect=mock_send):
            success, err = await dispatch_event(session, evt.id)

        assert success is True
        assert len(hop_requests) == 2
        
        # Verify Hop 1 had authorization & custom headers
        hop1_ci = {k.lower(): v for k, v in hop_requests[0]["headers"].items()}
        assert hop1_ci.get("authorization") == "Bearer downstream_token"
        assert hop1_ci.get("x-api-key") == "secret_key_123"
        assert hop1_ci.get("x-custom-trace") == "trace_abc"

        # Verify Hop 2 (cross-origin) had authorization and all custom headers stripped
        hop2_ci = {k.lower(): v for k, v in hop_requests[1]["headers"].items()}
        assert "authorization" not in hop2_ci
        assert "x-api-key" not in hop2_ci
        assert "x-custom-trace" not in hop2_ci
        assert hop2_ci.get("content-type") == "application/json"


@pytest.mark.asyncio
async def test_dispatcher_payload_integrity_alert():
    """F-05: Dispatcher calls send_dead_letter_alert with 6 parameters on PayloadIntegrityError."""
    async with db_module.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_test123",
            name="Integrity Endpoint",
            slug="integrity-ep",
            target_url="https://example.com/webhook",
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            status=EventStatus.PENDING,
            attempts_count=0,
            # Corrupted payload starting with DHG1 magic prefix
            raw_payload=b"DHG1" + b"x" * 40,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)

        with patch("app.services.dispatcher.send_dead_letter_alert", new_callable=AsyncMock) as mock_alert:
            success, err = await dispatch_event(session, evt.id)

        assert success is False
        assert "Integrity check failed" in err
        mock_alert.assert_called_once()
        args, kwargs = mock_alert.call_args
        # Should be called with (event_id, endpoint_name, target_url, attempts, status_code, error_message)
        assert args[0] == evt.id
        assert args[1] == ep.name
        assert args[2] == ep.target_url
        assert args[3] == 1  # First attempt
        assert args[4] is None  # Status code None
        assert "Payload integrity check failed" in args[5]
