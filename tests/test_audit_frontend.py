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
    route_js = {
        "/login": "page-login.js",
        "/auth/otp": "page-otp-login.js",
        "/auth/2fa": "page-two-factor.js",
        "/register": "page-register.js",
    }
    for route, js_name in route_js.items():
        res = await client.get(route)
        assert res.status_code == 200, f"{route} returned {res.status_code}"
        # Wave 3: page logic is externalized to versioned static JS files.
        assert f"js/{js_name}" in res.text, f"{route} missing externalized script tag for {js_name}"
        js_text = (REPO_ROOT / "app" / "static" / "js" / js_name).read_text(encoding="utf-8")
        assert "sanitizeNextPath" in js_text, f"{js_name} missing sanitizeNextPath"
        assert legacy_snippet not in js_text, f"{js_name} still has legacy inline safeNext"


@pytest.mark.asyncio
async def test_reset_and_verify_pages_strip_token_from_url(client):
    """AUD-39: reset_password and verify_email call history.replaceState on load."""
    for route, js_name in (
        ("/auth/reset-password?token=tok_secret_123", "page-reset-password.js"),
        ("/auth/verify-email?token=tok_secret_123", "page-verify-email.js"),
    ):
        res = await client.get(route)
        assert res.status_code == 200
        # Wave 3: page logic is externalized; assert the tag and the file body.
        assert f"js/{js_name}" in res.text, f"{route} missing externalized script tag for {js_name}"
        js_text = (REPO_ROOT / "app" / "static" / "js" / js_name).read_text(encoding="utf-8")
        assert "history.replaceState(null, '', window.location.pathname)" in js_text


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
    assert 'data-event-id="evt_dup_stub_1"' not in dup_detail.text

    norm_detail = await auth_client.get("/events/evt_normal_1")
    assert norm_detail.status_code == 200
    assert 'title="Duplicate stub"' not in norm_detail.text
    assert 'data-action="replay-event" data-event-id="evt_normal_1"' in norm_detail.text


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


def test_app_core_error_extractor_and_toast():
    """F-01: extractErrorMessage, readApiError, and showToast handle strings, 422 arrays, and non-JSON errors."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(APP_CORE_JS))}, 'utf8');

const toastEl = {{
  textContent: '',
  style: {{}},
  classList: {{ remove: () => {{}}, add: () => {{}} }},
}};
const sandbox = {{
  window: {{
    location: {{ origin: 'https://deadhook.example', pathname: '/register', search: '' }},
    fetch: async () => ({{ status: 200, ok: true }}),
    matchMedia: () => ({{ matches: false }}),
    addEventListener: () => {{}},
    setTimeout: () => 1,
    clearTimeout: () => {{}},
  }},
  document: {{
    addEventListener: () => {{}},
    querySelectorAll: () => [],
    getElementById: (id) => (id === 'toast' ? toastEl : null),
  }},
  Headers: Headers,
  Request: Request,
  URL: URL,
  URLSearchParams: URLSearchParams,
  WeakMap: WeakMap,
  WeakSet: WeakSet,
  Set: Set,
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  console: console,
}};
sandbox.window.window = sandbox.window;
vm.runInNewContext(code, sandbox);

const {{ extractErrorMessage, readApiError }} = sandbox.window.DeadHookHud;
if (typeof extractErrorMessage !== 'function' || typeof readApiError !== 'function') {{
  throw new Error('Missing extractErrorMessage or readApiError export');
}}

const assertEq = (got, expected, label) => {{
  if (got !== expected) throw new Error(`${{label}}: expected ${{JSON.stringify(expected)}}, got ${{JSON.stringify(got)}}`);
}};

// 1. Plain string detail (403 plan-limit, 400 SSRF)
assertEq(
  extractErrorMessage({{ detail: 'Free plan is limited to 3 active endpoints.' }}, 'Fallback'),
  'Free plan is limited to 3 active endpoints.',
  'string detail'
);

// 2. FastAPI 422 validation array
const slugErr = extractErrorMessage({{
  detail: [{{
    type: 'string_pattern_mismatch',
    loc: ['body', 'slug'],
    msg: "String should match pattern '^[a-zA-Z0-9_-]+$'",
    input: '   ',
  }}],
}}, 'Fallback');
if (!slugErr.includes("String should match pattern '^[a-zA-Z0-9_-]+$'") || slugErr.includes('[object Object]')) {{
  throw new Error('Unexpected slug error formatting: ' + slugErr);
}}

// 3. Multi-field array & Pydantic "Value error, " stripping
const multiErr = extractErrorMessage({{
  detail: [
    {{ loc: ['body', 'email'], msg: 'Value error, Invalid email address format' }},
    {{ loc: ['body', 'password'], msg: 'String should have at least 8 characters' }},
  ],
}}, 'Fallback');
assertEq(
  multiErr,
  'email: Invalid email address format; password: String should have at least 8 characters',
  'multi-field 422 array'
);

// 4. Unusable object detail falls back cleanly (never [object Object])
assertEq(
  extractErrorMessage({{ detail: {{ nested: 123 }} }}, 'Fallback message'),
  'Fallback message',
  'unusable object detail'
);

// 5. showToast coerces objects safely
sandbox.showToast({{ detail: [{{ loc: ['body', 'slug'], msg: 'Bad slug' }}] }}, 'error');
if (toastEl.textContent.includes('[object Object]') || !toastEl.textContent.includes('Bad slug')) {{
  throw new Error('showToast rendered unsafe text: ' + toastEl.textContent);
}}

// 6. readApiError handles JSON 422, plain text, HTML gateway page, and empty body
(async () => {{
  const mkRes = (body) => ({{ text: async () => body }});
  const from422 = await readApiError(mkRes(JSON.stringify({{
    detail: [{{ loc: ['body', 'password'], msg: 'String should have at least 8 characters' }}],
  }})), 'Fallback');
  assertEq(from422, 'password: String should have at least 8 characters', 'readApiError 422');

  const fromHtml = await readApiError(mkRes('<html><body>502 Bad Gateway</body></html>'), 'Gateway error');
  assertEq(fromHtml, 'Gateway error', 'readApiError HTML');

  const fromText = await readApiError(mkRes('Upstream rate limited'), 'Fallback');
  assertEq(fromText, 'Upstream rate limited', 'readApiError text');

  const fromEmpty = await readApiError(mkRes('   '), 'Empty fallback');
  assertEq(fromEmpty, 'Empty fallback', 'readApiError empty');

  console.log('ERR_HELPERS_OK');
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "ERR_HELPERS_OK" in proc.stdout


@pytest.mark.asyncio
async def test_templates_use_centralized_error_helper(client, auth_client):
    """F-01: Auth, dashboard, and endpoints templates use readApiError rather than raw detail interpolation."""
    route_js = {
        "/register": ("page-register.js", False),
        "/login": ("page-login.js", False),
        "/dashboard": ("page-index.js", True),
        "/endpoints-ui": ("page-endpoints.js", True),
    }
    for route, (js_name, authed) in route_js.items():
        res = await (auth_client if authed else client).get(route)
        assert res.status_code == 200
        # Wave 3: page logic is externalized; the helper lives in the page JS file.
        assert f"js/{js_name}" in res.text, f"{route} missing externalized script tag for {js_name}"
        js_text = (REPO_ROOT / "app" / "static" / "js" / js_name).read_text(encoding="utf-8")
        assert "readApiError(" in js_text, f"{js_name} missing readApiError"
        assert "data.detail" not in js_text, f"{js_name} still interpolates data.detail"
        assert "data.detail" not in res.text, f"{route} still interpolates data.detail"
        if authed:
            assert "err.detail" not in js_text, f"{js_name} still interpolates err.detail"
            assert "err.detail" not in res.text, f"{route} still interpolates err.detail"


@pytest.mark.asyncio
async def test_endpoints_ui_hides_ingest_token_and_hardens_dialogs(auth_client, auth_user):
    """F-02, F-03, F-04: Masked ingest URL has no full secret in DOM; modals clear secrets; delete confirm is case-insensitive."""
    full_token = "b96f527663694f75a4646e263d25a33a"
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_dom_mask",
            user_id=auth_user.id,
            name="Masked Token Endpoint",
            slug="limit-three",
            secret_token=full_token,
            target_url="https://example.com/hook",
        )
        session.add(ep)
        await session.commit()

    res = await auth_client.get("/endpoints-ui")
    assert res.status_code == 200

    # F-02: Full secret token must never appear in HTML markup pre-reveal.
    assert full_token not in res.text
    assert "data-full=" not in res.text
    assert "copyToClipboard('http" not in res.text or f"/wh/{full_token}" not in res.text
    assert f"/wh/{full_token[:6]}...{full_token[-4:]}" in res.text
    assert f'data-secret-url-toggle="{ep.id}"' in res.text
    assert f'data-secret-url-copy="{ep.id}"' in res.text

    # F-03: Key & rotated signing secret modals clear inputs on open/close.
    # Wave 3: these live in the externalized page JS file now.
    endpoints_js = (REPO_ROOT / "app" / "static" / "js" / "page-endpoints.js").read_text(encoding="utf-8")
    assert "clearKeyModalSecrets()" in endpoints_js
    assert "keyModal.addEventListener('close'" in endpoints_js
    assert "signingModal.addEventListener('close'" in endpoints_js

    # F-04: Typed delete confirmation compares case-insensitively.
    assert "delInput.value.trim().toLowerCase() !== expectedSlug" in endpoints_js


@pytest.mark.asyncio
async def test_dashboard_refresh_preserves_search_and_empty_state_copy(auth_client, auth_user):
    """F-05 & F-06: Refresh preserves #filter-q, and filtered-empty copy distinguishes 0-total vs filtered-out."""
    res_zero = await auth_client.get("/dashboard")
    assert res_zero.status_code == 200
    assert "Waiting for inbound webhooks" in res_zero.text
    assert "NO EVENTS MATCHING FILTER" not in res_zero.text

    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_dash_filter",
            user_id=auth_user.id,
            name="Filter Test EP",
            slug="filter-test-ep",
            target_url="https://example.com/hook",
        )
        session.add(ep)
        session.add_all([
            WebhookEvent(
                id="evt_filter_keep_1",
                endpoint_id=ep.id,
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.DELIVERED,
            ),
            WebhookEvent(
                id="evt_filter_keep_2",
                endpoint_id=ep.id,
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.DELIVERED,
            ),
        ])
        await session.commit()

    # F-05: Search query round-trips into #filter-q and Refresh uses refreshDashboard().
    res_search = await auth_client.get("/dashboard", params={"q": "evt_filter_keep_1", "status": "delivered"})
    assert res_search.status_code == 200
    assert 'id="dashboard-refresh-btn"' in res_search.text
    assert 'data-action="refresh-dashboard"' in res_search.text
    # Wave 3: window.refreshDashboard now lives in the externalized page JS.
    page_index_js = (REPO_ROOT / "app" / "static" / "js" / "page-index.js").read_text(encoding="utf-8")
    assert "window.refreshDashboard" in page_index_js
    assert 'onclick="window.location.reload()"' not in res_search.text
    assert 'id="filter-q" name="q" type="search" value="evt_filter_keep_1"' in res_search.text

    # F-06: With 2 delivered events and status=dead_letter, filtered empty copy is shown.
    res_empty_dlq = await auth_client.get("/dashboard", params={"status": "dead_letter"})
    assert res_empty_dlq.status_code == 200
    assert "NO EVENTS MATCHING FILTER" in res_empty_dlq.text
    assert "No events match the current filter" in res_empty_dlq.text
    assert "Clear filters to see all 2 events." in res_empty_dlq.text
    assert "Waiting for inbound webhooks" not in res_empty_dlq.text


def test_mobile_drawer_header_labels_keep_nowrap():
    """F-07: Drawer headers table uses dh-kv-table and dh-kv-key enforces white-space: nowrap."""
    deadhook_css = (REPO_ROOT / "app" / "static" / "deadhook.css").read_text(encoding="utf-8")
    app_core_js = APP_CORE_JS.read_text(encoding="utf-8")

    assert '<table class="dh-kv-table"><tbody>${headerRows}</tbody></table>' in app_core_js
    assert '<td class="dh-kv-val-cell">' in app_core_js
    assert "white-space: nowrap;" in deadhook_css
    assert "width: 32%;" not in deadhook_css


@pytest.mark.asyncio
async def test_whitespace_only_names_rejected_and_trimmed(auth_client):
    """ISSUE-001: Whitespace-only endpoint, destination, and API key names return 422."""
    ep_bad = await auth_client.post(
        "/api/endpoints",
        json={"name": "   ", "slug": "ws-reject-ep", "target_url": "https://example.com/hook"},
    )
    assert ep_bad.status_code == 422

    ep_ok = await auth_client.post(
        "/api/endpoints",
        json={"name": "  Trimmed EP  ", "slug": "trimmed-ep-01", "target_url": "https://example.com/hook"},
    )
    assert ep_ok.status_code == 201
    ep_id = ep_ok.json()["id"]
    assert ep_ok.json()["name"] == "Trimmed EP"

    ep_put_bad = await auth_client.put(f"/api/endpoints/{ep_id}", json={"name": "   "})
    assert ep_put_bad.status_code == 422

    dest_bad = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "   ", "target_url": "https://example.com/dest"},
    )
    assert dest_bad.status_code == 422

    key_bad = await auth_client.post("/api/keys", json={"name": "   "})
    assert key_bad.status_code == 422


@pytest.mark.asyncio
async def test_authenticated_pages_send_no_store_and_bfcache_guard(client, auth_client):
    """ISSUE-002: Authenticated HTML routes emit Cache-Control: no-store; unauth / does not."""
    unauth_home = await client.get("/")
    assert unauth_home.status_code == 200
    assert unauth_home.headers.get("cache-control") != "no-store"

    ep_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "NoStore EP", "slug": "nostore-ep-1", "target_url": "https://example.com/hook"},
    )
    assert ep_res.status_code == 201
    ep_id = ep_res.json()["id"]

    async with TestSessionLocal() as session:
        evt = WebhookEvent(
            id="evt_nostore_1",
            endpoint_id=ep_id,
            http_method="POST",
            headers={},
            raw_payload=b"{}",
            status=EventStatus.DELIVERED,
        )
        session.add(evt)
        await session.commit()

    for route in ("/", "/dashboard", "/endpoints-ui", "/events/evt_nostore_1", "/guide"):
        res = await auth_client.get(route)
        assert res.status_code == 200, f"{route} returned {res.status_code}"
        assert res.headers.get("cache-control") == "no-store", f"{route} missing no-store"
        assert res.headers.get("pragma") == "no-cache", f"{route} missing no-cache"

    dashboard_js = (REPO_ROOT / "app" / "static" / "js" / "app-dashboard.js").read_text(encoding="utf-8")
    assert "event.persisted" in dashboard_js
    assert "getLocaleHomeUrl()" in dashboard_js
    assert "window.location.replace(" in dashboard_js


def test_select_width_constraints_prevent_horizontal_overflow():
    """ISSUE-003: .dh-select and retention/dashboard select wrappers enforce min-inline-size/max-width."""
    deadhook_css = (REPO_ROOT / "app" / "static" / "deadhook.css").read_text(encoding="utf-8")
    endpoints_html = (REPO_ROOT / "app" / "templates" / "endpoints.html").read_text(encoding="utf-8")
    index_html = (REPO_ROOT / "app" / "templates" / "index.html").read_text(encoding="utf-8")

    assert "max-inline-size: 100%;" in deadhook_css
    assert "min-inline-size: 0;" in deadhook_css
    assert "text-overflow: ellipsis;" in deadhook_css
    assert 'class="min-w-0 w-full sm:w-64 max-w-full"' in endpoints_html
    assert 'id="retention-ep-select" class="dh-select w-full max-w-full min-w-0"' in endpoints_html
    assert 'class="min-w-0 w-full sm:w-56 max-w-full"' in index_html


@pytest.mark.asyncio
async def test_csp_uses_rotating_nonce_and_templates_have_no_inline_handlers(client, auth_client):
    """ISSUE-004: CSP uses per-request script nonce without unsafe-inline; zero inline event handlers."""
    import re

    r1 = await client.get("/login")
    r2 = await client.get("/login")
    assert r1.status_code == 200 and r2.status_code == 200

    csp1 = r1.headers["Content-Security-Policy"]
    csp2 = r2.headers["Content-Security-Policy"]
    script_src1 = [p.strip() for p in csp1.split(";") if p.strip().startswith("script-src")][0]
    script_src2 = [p.strip() for p in csp2.split(";") if p.strip().startswith("script-src")][0]
    # Wave 3 externalization: zero executable inline scripts remain, so the
    # CSP drops the per-request nonce entirely — script-src is 'self' only.
    assert script_src1 == "script-src 'self'"
    assert script_src2 == "script-src 'self'"
    assert "'unsafe-inline'" not in script_src1
    assert "<script nonce=" not in r1.text
    assert "js/page-login.js" in r1.text

    dash = await auth_client.get("/dashboard")
    dash_csp = dash.headers["Content-Security-Policy"]
    dash_script_src = [p.strip() for p in dash_csp.split(";") if p.strip().startswith("script-src")][0]
    assert dash_script_src == "script-src 'self'"
    assert "<script nonce=" not in dash.text
    assert "js/page-index.js" in dash.text

    templates_dir = REPO_ROOT / "app" / "templates"
    inline_re = re.compile(r"\bon(?:click|submit|change|input)\s*=", re.IGNORECASE)
    for tpl in templates_dir.glob("*.html"):
        text = tpl.read_text(encoding="utf-8")
        assert not inline_re.search(text), f"Inline handler found in {tpl.name}"
        assert "<script nonce=" not in text, f"Inline nonce script found in {tpl.name}"
