from unittest.mock import patch, AsyncMock
import pytest
from app.cli import main
from app.config import settings
from tests.conftest import TestSessionLocal
from app.models import Endpoint, ApiKey, User
from app.services.auth import hash_password, create_session_token


# --- 1. Security Headers Verification ---

@pytest.mark.asyncio
async def test_security_headers_middleware(client):
    """Verifies that defense-in-depth HTTP security headers are attached to responses."""
    resp = await client.get("/healthz")
    assert resp.status_code == 200

    # Content Security Policy
    csp = resp.headers.get("Content-Security-Policy")
    assert csp is not None
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp

    # Framing and MIME-sniffing protection
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"


@pytest.mark.asyncio
async def test_hsts_header_in_production(client, monkeypatch):
    """Verifies that HSTS is enabled when settings.DEBUG=False."""
    monkeypatch.setattr(settings, "DEBUG", False)
    resp = await client.get("/healthz")
    assert "Strict-Transport-Security" in resp.headers
    assert "max-age=31536000" in resp.headers["Strict-Transport-Security"]


# --- 2. Billing Error Masking ---

@pytest.mark.asyncio
async def test_billing_checkout_and_portal_error_masking(auth_client):
    """Verifies that internal exceptions during Stripe session generation are masked."""
    # Simulate internal Stripe error in create_checkout_session
    with patch(
        "app.routers.billing.create_checkout_session",
        side_effect=RuntimeError("stripe_internal_connection_failure_at_ip_10_0_0_1"),
    ):
        resp = await auth_client.post("/api/billing/checkout")
        assert resp.status_code == 500
        # Internal IP or raw exception string must NOT leak
        assert "stripe_internal_connection_failure" not in resp.text
        assert resp.json()["detail"] == "Failed to initialize payment checkout session."

    # Simulate internal Stripe error in create_customer_portal_session
    with patch(
        "app.routers.billing.create_customer_portal_session",
        side_effect=RuntimeError("stripe_customer_portal_secret_leak_database_down"),
    ):
        resp = await auth_client.post("/api/billing/portal")
        assert resp.status_code == 500
        assert "secret_leak" not in resp.text
        assert resp.json()["detail"] == "Failed to generate customer billing portal session."


# --- 3. Login Timing Side-Channel Mitigation ---

@pytest.mark.asyncio
async def test_login_non_existent_account_runs_dummy_hash(client):
    """Verifies that logging in with a non-existent account invokes verify_password on dummy hash."""
    with patch("app.routers.auth.verify_password", return_value=False) as mock_verify:
        resp = await client.post(
            "/auth/login",
            json={"email": "nonexistent_account_never_created@example.com", "password": "Password123!"},
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid email or password."
        # verify_password MUST have been called to maintain constant-time behavior
        assert mock_verify.called


# --- 4. Bounded Pagination on List Endpoints and API Keys ---

@pytest.mark.asyncio
async def test_list_endpoints_pagination(auth_client, auth_user):
    """Verifies that list_endpoints honors limit and offset parameters."""
    # Create 4 test endpoints
    for i in range(1, 5):
        # We deactivate to bypass the free tier limit of 3 active endpoints
        await auth_client.post(
            "/api/endpoints",
            json={
                "name": f"Paging Ep {i}",
                "slug": f"paging-ep-{i}",
                "target_url": f"http://localhost:9999/wh/{i}",
                "is_active": False,
            },
        )

    # Page 1: limit=2, offset=0
    resp_p1 = await auth_client.get("/api/endpoints?limit=2&offset=0")
    assert resp_p1.status_code == 200
    p1_items = resp_p1.json()
    assert len(p1_items) == 2

    # Page 2: limit=2, offset=2
    resp_p2 = await auth_client.get("/api/endpoints?limit=2&offset=2")
    assert resp_p2.status_code == 200
    p2_items = resp_p2.json()
    assert len(p2_items) == 2

    # IDs between page 1 and page 2 must be disjoint
    p1_ids = {item["id"] for item in p1_items}
    p2_ids = {item["id"] for item in p2_items}
    assert p1_ids.isdisjoint(p2_ids)

    # Validation: limit > 100 must be rejected with 422
    resp_invalid = await auth_client.get("/api/endpoints?limit=500")
    assert resp_invalid.status_code == 422


@pytest.mark.asyncio
async def test_list_api_keys_pagination(auth_client):
    """Verifies that list_api_keys honors limit and offset parameters."""
    for i in range(1, 4):
        await auth_client.post("/api/keys", json={"name": f"Key {i}"})

    resp = await auth_client.get("/api/keys?limit=2&offset=0")
    assert resp.status_code == 200
    assert len(resp.json()) == 2

    # Validation: limit < 1 must be rejected with 422
    resp_invalid = await auth_client.get("/api/keys?limit=0")
    assert resp_invalid.status_code == 422


# --- 5. CLI Workers and Insecure TLS Flags ---

def test_cli_server_workers_flag(monkeypatch):
    """Verify deadhook server with --workers passes workers count to uvicorn."""
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    with patch("uvicorn.run") as mock_uvicorn:
        main(["server", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"])
        mock_uvicorn.assert_called_once_with(
            "app.main:app",
            host="0.0.0.0",
            port=8000,
            reload=False,
            ws_max_size=65536,
            proxy_headers=False,
            workers=4,
        )


def test_cli_listen_insecure_flag(monkeypatch):
    """Verify deadhook listen --insecure passes verify_tls=False to run_tunnel."""
    monkeypatch.delenv("DEADHOOK_API_KEY", raising=False)
    with patch("app.cli.run_tunnel") as mock_tunnel:
        with patch("asyncio.run", side_effect=lambda coro: coro.close() if hasattr(coro, "close") else None):
            main([
                "listen",
                "-e", "test-ep",
                "-f", "http://localhost:3000/wh",
                "-k", "dh_live_secret",
                "--insecure",
            ])
            mock_tunnel.assert_called_once_with(
                server_url="http://localhost:8000",
                endpoint="test-ep",
                api_key="dh_live_secret",
                forward_to="http://localhost:3000/wh",
                mode="forward",
                timeout_sec=10.0,
                verify_tls=False,
            )


@pytest.mark.asyncio
async def test_oversized_pagination_offset_returns_422_not_500(auth_client):
    """Huge offset values must fail validation with 422 instead of overflowing SQLite/PG ints."""
    for path in ("/api/endpoints", "/api/events", "/api/keys"):
        res = await auth_client.get(f"{path}?offset=99999999999999999999")
        assert res.status_code == 422, f"{path} returned {res.status_code}: {res.text}"
