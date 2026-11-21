"""Audit remediation tests for frontend templates, dashboard router, and JS helpers."""

import json
from pathlib import Path
import shutil
import subprocess

import httpx
import pytest

from app.config import settings
from app.main import app
from app.models import Endpoint, EventStatus, User, WebhookEvent
from app.services.auth import create_session_token, hash_password
from tests.conftest import TestSessionLocal


REPO_ROOT = Path(__file__).resolve().parent.parent
APP_CORE_JS = REPO_ROOT / "app" / "static" / "js" / "app-core.js"


@pytest.mark.asyncio
async def test_auth_templates_use_shared_sanitize_next_path(client):
    """AUD-02: login, otp_login, two_factor, and register use DeadHookHud.sanitizeNextPath."""
    legacy_snippet = "!rawNext.startsWith('//') && !rawNext.startsWith('/\\\\')"
    for route in ("/login", "/auth/otp", "/auth/2fa", "/register"):
        res = await client.get(route)
        assert res.status_code == 200, f"{route} returned {res.status_code}"
        assert "sanitizeNextPath" in res.text, f"{route} missing sanitizeNextPath"
        assert legacy_snippet not in res.text, f"{route} still has legacy inline safeNext"


@pytest.mark.asyncio
async def test_reset_and_verify_pages_strip_token_from_url(client):
    """AUD-39: reset_password and verify_email call history.replaceState on load."""
    for route in ("/auth/reset-password?token=tok_secret_123", "/auth/verify-email?token=tok_secret_123"):
        res = await client.get(route)
        assert res.status_code == 200
        assert "history.replaceState(null, '', window.location.pathname)" in res.text


@pytest.mark.asyncio
async def test_sitemap_xml_escapes_urls(client, monkeypatch):
    """AUD-40: sitemap_xml XML-escapes special characters in BASE_URL."""
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.example/?a=1&b=2")
    res = await client.get("/sitemap.xml")
    assert res.status_code == 200
    assert "https://deadhook.example/?a=1&amp;b=2/" in res.text
    assert "?a=1&b=2" not in res.text


@pytest.mark.asyncio
async def test_dashboard_filter_q_escapes_sql_wildcards(auth_client, auth_user):
    """AUD-40: filter_q escapes SQL LIKE wildcards (%, _, \\) instead of matching everything."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_like_test",
            user_id=auth_user.id,
            name="Like Test Endpoint",
            slug="like-test",
            target_url="https://example.com/hook",
        )
        session.add(ep)
        session.add_all([
            WebhookEvent(
                id="evt_plain_alpha",
                endpoint_id=ep.id,
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.DELIVERED,
            ),
            WebhookEvent(
                id="evt_100%real",
                endpoint_id=ep.id,
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.DELIVERED,
            ),
        ])
        await session.commit()

    # Searching for '%' must match only the literal '%' event, not evt_plain_alpha.
    res_pct = await auth_client.get("/dashboard", params={"q": "%"})
    assert res_pct.status_code == 200
    assert "evt_100%real" in res_pct.text
    assert "evt_plain_alpha" not in res_pct.text

    # Searching for '100%' must not match evt_plain_alpha, and searching for 'z_' must match neither.
    res_under = await auth_client.get("/dashboard", params={"q": "z_"})
    assert res_under.status_code == 200
    assert "evt_plain_alpha" not in res_under.text
    assert "evt_100%real" not in res_under.text


@pytest.mark.asyncio
async def test_duplicate_stub_disables_replay_button_in_dashboard_and_detail(auth_client, auth_user):
    """AUD-41: duplicate events render a disabled Replay button with title='Duplicate stub'."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_dup_ui",
            user_id=auth_user.id,
            name="Dup UI Endpoint",
            slug="dup-ui",
            target_url="https://example.com/hook",
        )
        session.add(ep)
        session.add_all([
            WebhookEvent(
                id="evt_dup_stub_1",
                endpoint_id=ep.id,
                http_method="POST",
                headers={},
                raw_payload=b"",
                status=EventStatus.FILTERED,
                is_duplicate=True,
            ),
            WebhookEvent(
                id="evt_normal_1",
                endpoint_id=ep.id,
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.DELIVERED,
                is_duplicate=False,
            ),
        ])
        await session.commit()

    dash_res = await auth_client.get("/dashboard")
    assert dash_res.status_code == 200
    assert 'disabled title="Duplicate stub"' in dash_res.text

    dup_detail = await auth_client.get("/events/evt_dup_stub_1")
    assert dup_detail.status_code == 200
    assert 'disabled title="Duplicate stub"' in dup_detail.text
    assert "replayEvent('evt_dup_stub_1'" not in dup_detail.text

    norm_detail = await auth_client.get("/events/evt_normal_1")
    assert norm_detail.status_code == 200
    assert 'title="Duplicate stub"' not in norm_detail.text
    assert "replayEvent('evt_normal_1'" in norm_detail.text


@pytest.mark.asyncio
async def test_unauthenticated_redirects_preserve_next_param(client):
    """AUD-41: /events/{id} and /endpoints-ui redirect to /login with ?next=."""
    r1 = await client.get("/events/evt_abc", follow_redirects=False)
    assert r1.status_code in (302, 307)
    assert r1.headers["location"] == "/login?next=%2Fevents%2Fevt_abc"

    r2 = await client.get("/endpoints-ui", follow_redirects=False)
    assert r2.status_code in (302, 307)
    assert r2.headers["location"] == "/login?next=%2Fendpoints-ui"


@pytest.mark.asyncio
async def test_endpoints_page_uses_context_retention_for_pro_user():
    """AUD-25: endpoints.html renders pro_delivered_days (14) and pro_dlq_days (90), not 30."""
    async with TestSessionLocal() as session:
        pro_user = User(
            id="usr_pro_ret",
            email="proret@example.com",
            hashed_password=hash_password("Password123!"),
            plan="pro",
            is_active=True,
            session_version=1,
        )
        session.add(pro_user)
        session.add(
            Endpoint(
                id="ep_pro_ret",
                user_id=pro_user.id,
                name="Pro Retention Endpoint",
                slug="pro-ret",
                target_url="https://example.com/hook",
            )
        )
        await session.commit()

    token = create_session_token(pro_user.id, session_version=pro_user.session_version)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={"deadhook_session": token},
    ) as pro_client:
        res = await pro_client.get("/endpoints-ui")
        assert res.status_code == 200
        assert "defaults: 14d delivered · 90d DLQ" in res.text
        assert 'id="ep-retention-delivered" value="14"' in res.text
        assert 'id="ep-retention-dead-letter" value="90"' in res.text
        assert "30d DLQ" not in res.text
        assert 'value="30"' not in res.text


def test_app_core_highlight_json_and_sanitize_next_path():
    """AUD-24 & AUD-02: verify highlightJson and sanitizeNextPath in Node if available."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(APP_CORE_JS))}, 'utf8');

const sandbox = {{
  window: {{
    location: {{ origin: 'https://deadhook.example', pathname: '/login', search: '' }},
    fetch: async () => ({{ status: 200, ok: true }}),
    matchMedia: () => ({{ matches: false }}),
    addEventListener: () => {{}},
  }},
  document: {{
    addEventListener: () => {{}},
    querySelectorAll: () => [],
    getElementById: () => null,
  }},
  Headers: Headers,
  Request: Request,
  URL: URL,
  URLSearchParams: URLSearchParams,
  WeakMap: WeakMap,
  WeakSet: WeakSet,
  Set: Set,
  console: console,
}};
sandbox.window.window = sandbox.window;
vm.runInNewContext(code, sandbox);

const hud = sandbox.window.DeadHookHud;
if (!hud || typeof hud.highlightJson !== 'function' || typeof hud.sanitizeNextPath !== 'function') {{
  throw new Error('DeadHookHud exports missing');
}}

// AUD-24: single quote must escape to &#39; WITHOUT highlighting 39 as a number.
const highlighted = hud.highlightJson(JSON.stringify({{ msg: "it's <script> 42", ok: true, empty: null }}));
if (highlighted.includes('<span class="dh-tok-num">39</span>')) {{
  throw new Error('Entity &#39; was tokenized as a number: ' + highlighted);
}}
if (!highlighted.includes('<span class="dh-tok-key">&quot;msg&quot;</span>')) {{
  throw new Error('Key not highlighted: ' + highlighted);
}}
if (!highlighted.includes('&lt;script&gt;')) {{
  throw new Error('HTML not escaped: ' + highlighted);
}}
if (!highlighted.includes('<span class="dh-tok-bool">true</span>') || !highlighted.includes('<span class="dh-tok-null">null</span>')) {{
  throw new Error('Bool/null not highlighted: ' + highlighted);
}}

// AUD-02: open-redirect vectors must fall back to /dashboard.
const bad = ['/%09/evil.com', '/\\t/evil.com', '//evil.com', '/\\\\evil.com', 'https://evil.com/x', 'javascript:alert(1)'];
for (const b of bad) {{
  const got = hud.sanitizeNextPath(b, '/dashboard');
  if (got !== '/dashboard') throw new Error('Failed to reject ' + JSON.stringify(b) + ', got ' + got);
}}
if (hud.sanitizeNextPath('/events/evt_1?tab=2', '/dashboard') !== '/events/evt_1?tab=2') {{
  throw new Error('Rejected valid relative path');
}}
console.log('NODE_OK');
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "NODE_OK" in proc.stdout
