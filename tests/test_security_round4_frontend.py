"""Round 4 security audit remediation tests for middleware, dashboard, templates, JS, and locales."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import time

import pytest

from app.config import settings
from app.main import _maybe_append_sliding_session_cookie
from app.models import ApiKey
from app.routers.dashboard import (
    AUTH_REDIRECT_ERROR_CODES,
    _static_version,
    locale_pref_limiter,
)
from app.services.auth import create_session_token, hash_api_key, verify_session_token
from app.services.i18n import SUPPORTED_LOCALES, has_translation_key, t
from scripts.check_i18n_parity import check_locales
from starlette.datastructures import MutableHeaders
from tests.conftest import TestSessionLocal


REPO_ROOT = Path(__file__).resolve().parent.parent
HMAC_JS = REPO_ROOT / "app" / "static" / "js" / "page-tool-hmac.js"
DASHBOARD_JS = REPO_ROOT / "app" / "static" / "js" / "app-dashboard.js"
ENDPOINTS_JS = REPO_ROOT / "app" / "static" / "js" / "page-endpoints.js"


def _extract_json_island(html: str, element_id: str) -> dict:
    match = re.search(
        rf'<script id="{re.escape(element_id)}" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None, f"Missing JSON config island #{element_id}"
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# L-1: HMAC tool copy-paste curl shell injection hardening
# ---------------------------------------------------------------------------


def test_l1_hmac_tool_validates_timestamp_strips_ctrl_chars_and_single_quotes_curl():
    """L-1: page-tool-hmac.js validates t= digits, strips control chars, and single-quotes curl args."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = f"""
const fs = require('fs');
const vm = require('vm');
const {{ webcrypto }} = require('crypto');
const code = fs.readFileSync({json.dumps(str(HMAC_JS))}, 'utf8');

function mkEl(value = '') {{
  return {{
    value,
    textContent: '',
    hidden: false,
    className: '',
    listeners: {{}},
    attrs: {{}},
    classList: {{ toggle: () => {{}} }},
    addEventListener(ev, fn) {{ this.listeners[ev] = fn; }},
    setAttribute(k, v) {{ this.attrs[k] = v; }},
    getAttribute(k) {{ return this.attrs[k] ?? null; }},
    closest() {{ return null; }},
  }};
}}

const els = {{
  'hmac-secret': mkEl('whsec_test_secret'),
  'hmac-header': mkEl(''),
  'hmac-header-name': mkEl(''),
  'hmac-header-wrap': mkEl(''),
  'hmac-url-wrap': mkEl(''),
  'hmac-url': mkEl('https://example.com/hook'),
  'hmac-payload': mkEl('{{"hello":"it\\'s"}}'),
  'hmac-status-badge': mkEl(''),
  'hmac-expected-out': mkEl(''),
  'hmac-curl-out': mkEl(''),
  'hmac-run-btn': mkEl(''),
  'hmac-sample-btn': mkEl(''),
  'hmac-copy-expected': mkEl(''),
  'hmac-copy-curl': mkEl(''),
  'hmac-secret-wrap': mkEl(''),
}};

const providerBtns = ['stripe', 'shopify', 'github', 'twilio', 'deadhook'].map((p) => {{
  const b = mkEl('');
  b.setAttribute('data-hmac-provider', p);
  return b;
}});
const modeBtns = ['verify', 'generate'].map((m) => {{
  const b = mkEl('');
  b.setAttribute('data-hmac-mode', m);
  return b;
}});

const sandbox = {{
  window: {{
    location: {{ search: '' }},
    DeadHookHud: {{}},
  }},
  document: {{
    getElementById: (id) => els[id] || null,
    querySelectorAll: (sel) => {{
      if (sel === '[data-hmac-provider]') return providerBtns;
      if (sel === '[data-hmac-mode]') return modeBtns;
      return [];
    }},
    querySelector: () => null,
  }},
  URLSearchParams,
  TextEncoder,
  crypto: webcrypto,
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  console,
}};
sandbox.window.window = sandbox.window;

(async () => {{
  vm.runInNewContext(code, sandbox);
  await new Promise((r) => setTimeout(r, 30));

  // 1. Malicious t= injection in Stripe verify mode must be rejected (not reflected into curl).
  els['hmac-header'].value = 't=12345"; rm -rf / #,v1=deadbeef';
  els['hmac-payload'].value = "{{\\"msg\\":\\"it's $(id)\\"}}";
  await els['hmac-run-btn'].listeners.click();
  await new Promise((r) => setTimeout(r, 30));

  const stripeCurl = els['hmac-curl-out'].textContent;
  const stripeExp = els['hmac-expected-out'].textContent;
  if (stripeCurl.includes('rm -rf') || stripeExp.includes('rm -rf')) {{
    throw new Error('Injected t= leaked into output: ' + stripeCurl);
  }}
  if (!/^Stripe-Signature: t=\\d+,v1=[0-9a-f]{{64}}$/.test(stripeExp)) {{
    throw new Error('Expected strict numeric timestamp in expectedOut, got: ' + stripeExp);
  }}
  if (stripeCurl.includes('curl -X POST "') || stripeCurl.includes('-H "')) {{
    throw new Error('Double-quoted curl arguments still present: ' + stripeCurl);
  }}
  if (!stripeCurl.includes("curl -X POST 'https://deadhook.dev/wh/stripe-test'")) {{
    throw new Error('URL not single-quoted: ' + stripeCurl);
  }}
  if (!stripeCurl.includes("it'\\\\''s $(id)")) {{
    throw new Error('Single quote in body not POSIX-escaped: ' + stripeCurl);
  }}
  if (!els['hmac-status-badge'].textContent.includes('INVALID')) {{
    throw new Error('Malicious timestamp should produce INVALID status, got: ' + els['hmac-status-badge'].textContent);
  }}

  // 2. Twilio URL with shell metacharacters & control chars (\\r, \\n, \\0).
  const twilioBtn = providerBtns.find((b) => b.getAttribute('data-hmac-provider') === 'twilio');
  twilioBtn.listeners.click();
  await new Promise((r) => setTimeout(r, 30));
  els['hmac-url'].value = "https://evil.test/$(whoami)`id`'quoted'\\r\\nInjected: 1\\0tail";
  await els['hmac-run-btn'].listeners.click();
  await new Promise((r) => setTimeout(r, 30));

  const twilioCurl = els['hmac-curl-out'].textContent;
  if (twilioCurl.includes('\\r') || twilioCurl.includes('\\0')) {{
    throw new Error('Control chars leaked into Twilio curl: ' + JSON.stringify(twilioCurl));
  }}
  const firstLine = twilioCurl.split('\\n')[0];
  if (!firstLine.startsWith("curl -X POST 'https://evil.test/$(whoami)`id`'\\\\''quoted'\\\\''Injected: 1tail'")) {{
    throw new Error('Unexpected sanitized Twilio curl URL line: ' + firstLine);
  }}
  if (twilioCurl.includes('-H "')) {{
    throw new Error('Twilio curl headers must be single-quoted: ' + twilioCurl);
  }}

  console.log('L1_HMAC_OK');
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "L1_HMAC_OK" in proc.stdout


# ---------------------------------------------------------------------------
# L-2: Allowlisted redirect `?error=` and `?oauth_linked=` (no UI spoofing)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l2_login_and_register_reject_arbitrary_error_and_resolve_allowlisted(client):
    """L-2: /login and /register ignore unknown ?error= values and localize allowlisted codes."""
    spoof = "URGENT Call 1-800-SCAM-NOW to unlock your account"

    for path in ("/login", "/register", "/es/register", "/fr/register", "/nl/register"):
        res = await client.get(path, params={"error": spoof})
        assert res.status_code == 200
        assert spoof not in res.text
        assert "1-800-SCAM-NOW" not in res.text

    # Allowlisted code resolves via i18n in English on /login
    ok_login = await client.get("/login", params={"error": "oauth_not_configured_github"})
    assert ok_login.status_code == 200
    assert "GitHub OAuth is not configured on this server." in ok_login.text

    # Allowlisted code resolves in Spanish on /es/register
    ok_es_reg = await client.get("/es/register", params={"error": "oauth_email_exists_password"})
    assert ok_es_reg.status_code == 200
    assert t("es", "errors.auth.oauth_email_exists_password") in ok_es_reg.text

    # Every allowlisted code resolves cleanly across all 4 locales
    assert len(AUTH_REDIRECT_ERROR_CODES) == 16
    for code, (key, params) in AUTH_REDIRECT_ERROR_CODES.items():
        for loc in SUPPORTED_LOCALES:
            resolved = t(loc, key, **params)
            assert resolved and resolved != key, f"Unresolved {code} -> {key} in {loc}"


@pytest.mark.asyncio
async def test_l2_endpoints_ui_resolves_allowlisted_flash_in_json_island(auth_client):
    """L-2: /endpoints-ui passes only server-allowlisted flash values in #dh-endpoints-config."""
    spoof_res = await auth_client.get(
        "/endpoints-ui",
        params={"error": "Spoofed phishing error", "oauth_linked": "evilcorp"},
    )
    assert spoof_res.status_code == 200
    assert "Spoofed phishing error" not in spoof_res.text
    assert "evilcorp" not in spoof_res.text
    cfg_spoof = _extract_json_island(spoof_res.text, "dh-endpoints-config")
    assert cfg_spoof == {"flashError": None, "flashOauthLinked": None}

    err_res = await auth_client.get(
        "/endpoints-ui",
        params={"error": "oauth_already_linked_other_google"},
    )
    assert err_res.status_code == 200
    cfg_err = _extract_json_island(err_res.text, "dh-endpoints-config")
    assert cfg_err["flashOauthLinked"] is None
    assert cfg_err["flashError"] == t(
        "en", "errors.auth.oauth_already_linked_other", provider="Google"
    )

    linked_res = await auth_client.get(
        "/endpoints-ui",
        params={"oauth_linked": "GitHub"},
    )
    assert linked_res.status_code == 200
    cfg_linked = _extract_json_island(linked_res.text, "dh-endpoints-config")
    assert cfg_linked == {"flashError": None, "flashOauthLinked": "github"}


def test_l2_and_m3_page_endpoints_js_uses_server_flash_and_posts_oauth_link():
    """L-2 & M-3: page-endpoints.js ignores raw URL flash text and uses POST for OAuth linking."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(ENDPOINTS_JS))}, 'utf8');

async function runScenario({{ search, islandJson, clickProvider, fetchImpl }}) {{
  const toasts = [];
  const replacedUrls = [];
  const docListeners = {{}};
  const fetchCalls = [];
  const configEl = {{ textContent: JSON.stringify(islandJson) }};

  class FakeElement {{
    constructor(attrs = {{}}) {{
      this.attrs = attrs;
      this.dataset = {{}};
      for (const [k, v] of Object.entries(attrs)) {{
        if (k.startsWith('data-')) {{
          const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
          this.dataset[camel] = v;
        }}
      }}
      this.disabled = false;
    }}
    getAttribute(k) {{ return this.attrs[k] ?? null; }}
    closest(sel) {{
      if (sel === '[data-action]' && this.attrs['data-action']) return this;
      return null;
    }}
  }}

  const sandbox = {{
    Element: FakeElement,
    window: {{
      location: {{
        pathname: '/endpoints-ui',
        search,
        hash: '#sec-security',
        href: 'https://deadhook.example/endpoints-ui' + search + '#sec-security',
      }},
      history: {{
        replaceState: (_s, _t, url) => replacedUrls.push(url),
      }},
      DeadHookHud: {{ enableLightDismissFallback: () => {{}} }},
    }},
    document: {{
      hidden: true,
      addEventListener: (ev, fn) => {{ (docListeners[ev] ||= []).push(fn); }},
      getElementById: (id) => (id === 'dh-endpoints-config' ? configEl : null),
      querySelectorAll: () => [],
    }},
    URLSearchParams,
    Set,
    setInterval: () => 1,
    showToast: (msg, type = 'success') => toasts.push({{ msg, type }}),
    readApiError: async (res, fallback) => {{
      const d = await res.json().catch(() => ({{}}));
      return d.detail || fallback;
    }},
    fetch: async (url, opts = {{}}) => {{
      fetchCalls.push({{ url, opts }});
      if (fetchImpl) return fetchImpl(url, opts);
      return {{ ok: true, json: async () => ({{}}) }};
    }},
    console,
  }};
  sandbox.window.window = sandbox.window;

  vm.runInNewContext(code, sandbox);
  for (const fn of (docListeners['DOMContentLoaded'] || [])) fn();

  if (clickProvider) {{
    const btn = new FakeElement({{
      'data-action': 'link-oauth',
      'data-provider': clickProvider,
    }});
    for (const fn of (docListeners['click'] || [])) fn({{ target: btn }});
    await new Promise((r) => setTimeout(r, 20));
  }}

  return {{ toasts, replacedUrls, fetchCalls, href: sandbox.window.location.href }};
}}

(async () => {{
  // 1. Spoofed query params with null server island -> zero toasts, URL stripped.
  const r1 = await runScenario({{
    search: '?error=Call+1-800-SCAM&oauth_linked=evil&keep=1',
    islandJson: {{ flashError: null, flashOauthLinked: null }},
  }});
  if (r1.toasts.length !== 0) throw new Error('Expected no toast for spoofed params: ' + JSON.stringify(r1.toasts));
  if (r1.replacedUrls[0] !== '/endpoints-ui?keep=1#sec-security') {{
    throw new Error('Expected query params stripped cleanly, got: ' + JSON.stringify(r1.replacedUrls));
  }}

  // 2. Server-resolved allowlisted flashError -> error toast shown.
  const r2 = await runScenario({{
    search: '?error=verify_email_required',
    islandJson: {{ flashError: 'Verify your email address before performing this action.', flashOauthLinked: null }},
  }});
  if (r2.toasts.length !== 1 || r2.toasts[0].type !== 'error' || !r2.toasts[0].msg.includes('Verify your email')) {{
    throw new Error('Unexpected flashError toast: ' + JSON.stringify(r2.toasts));
  }}

  // 3. Server-resolved allowlisted flashOauthLinked -> success toast shown.
  const r3 = await runScenario({{
    search: '?oauth_linked=github',
    islandJson: {{ flashError: null, flashOauthLinked: 'github' }},
  }});
  if (r3.toasts.length !== 1 || r3.toasts[0].type !== 'success' || !r3.toasts[0].msg.includes('GITHUB')) {{
    throw new Error('Unexpected flashOauthLinked toast: ' + JSON.stringify(r3.toasts));
  }}

  // 4. M-3: Clicking Link GitHub issues POST with CSRF header and navigates to authorization_url.
  const r4 = await runScenario({{
    search: '',
    islandJson: {{ flashError: null, flashOauthLinked: null }},
    clickProvider: 'github',
    fetchImpl: async () => ({{
      ok: true,
      json: async () => ({{ authorization_url: 'https://github.com/login/oauth/authorize?state=abc' }}),
    }}),
  }});
  const linkCall = r4.fetchCalls.find((c) => c.url === '/auth/oauth/github/link');
  if (!linkCall || linkCall.opts.method !== 'POST' || linkCall.opts.headers['X-Requested-With'] !== 'XMLHttpRequest') {{
    throw new Error('Expected CSRF-protected POST /auth/oauth/github/link, got: ' + JSON.stringify(r4.fetchCalls));
  }}
  if (r4.href !== 'https://github.com/login/oauth/authorize?state=abc') {{
    throw new Error('Expected redirect to authorization_url, got: ' + r4.href);
  }}

  // 5. M-3: Failed POST shows error toast instead of navigating.
  const r5 = await runScenario({{
    search: '',
    islandJson: {{ flashError: null, flashOauthLinked: null }},
    clickProvider: 'google',
    fetchImpl: async () => ({{
      ok: false,
      status: 403,
      json: async () => ({{ detail: 'Verify your email address before performing this action.' }}),
    }}),
  }});
  if (r5.toasts.length !== 1 || r5.toasts[0].type !== 'error' || !r5.toasts[0].msg.includes('Verify your email')) {{
    throw new Error('Expected error toast on failed OAuth link POST: ' + JSON.stringify(r5.toasts));
  }}

  console.log('L2_M3_ENDPOINTS_OK');
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "L2_M3_ENDPOINTS_OK" in proc.stdout


@pytest.mark.asyncio
async def test_m3_endpoints_template_renders_oauth_link_buttons_not_get_links(
    auth_client, monkeypatch
):
    """M-3: endpoints.html renders POST button triggers for OAuth linking, not GET anchors."""
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-secret")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "gg-id")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "gg-secret")

    res = await auth_client.get("/endpoints-ui")
    assert res.status_code == 200
    assert 'data-action="link-oauth" data-provider="github"' in res.text
    assert 'data-action="link-oauth" data-provider="google"' in res.text
    assert 'href="/auth/oauth/github/link"' not in res.text
    assert 'href="/auth/oauth/google/link"' not in res.text
    assert "script-src 'self'" in res.headers["content-security-policy"]


# ---------------------------------------------------------------------------
# L-3: No automatic POST /api/billing/checkout on ?plan=pro load
# ---------------------------------------------------------------------------


def test_l3_dashboard_js_plan_pro_shows_confirmation_banner_instead_of_auto_checkout():
    """L-3: ?plan=pro strips URL param and renders confirmation banner requiring explicit click."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(DASHBOARD_JS))}, 'utf8');

class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.id = '';
    this.className = '';
    this.textContent = '';
    this.type = '';
    this.disabled = false;
    this.attrs = {{}};
    this.children = [];
    this.parent = null;
    this.listeners = {{}};
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k] ?? null; }}
  appendChild(ch) {{ ch.parent = this; this.children.push(ch); return ch; }}
  prepend(ch) {{ ch.parent = this; this.children.unshift(ch); return ch; }}
  remove() {{
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  closest(sel) {{
    let cur = this;
    while (cur) {{
      if (sel === '[data-action]' && cur.attrs['data-action']) return cur;
      cur = cur.parent;
    }}
    return null;
  }}
  findById(id) {{
    if (this.id === id) return this;
    for (const c of this.children) {{
      const found = c.findById(id);
      if (found) return found;
    }}
    return null;
  }}
}}

async function run({{ isPro }}) {{
  const mainEl = new FakeNode('main');
  mainEl.id = 'main';
  const docListeners = {{}};
  const fetchCalls = [];
  const replacedUrls = [];
  const toasts = [];

  const sandbox = {{
    Element: FakeNode,
    window: {{
      location: {{
        pathname: '/dashboard',
        search: '?plan=pro&status=delivered',
        hash: '#live',
        href: 'https://deadhook.example/dashboard?plan=pro&status=delivered#live',
      }},
      history: {{
        replaceState: (_s, _t, url) => replacedUrls.push(url),
      }},
      addEventListener: () => {{}},
      matchMedia: () => ({{ matches: false }}),
    }},
    document: {{
      hidden: false,
      body: mainEl,
      addEventListener: (ev, fn) => {{ (docListeners[ev] ||= []).push(fn); }},
      createElement: (tag) => new FakeNode(tag),
      getElementById: (id) => (id === 'main' ? mainEl : mainEl.findById(id)),
      querySelector: (sel) => {{
        if (sel === '[data-action="open-portal"]') return isPro ? new FakeNode('button') : null;
        if (sel === '[data-action="start-checkout"]') return isPro ? null : new FakeNode('button');
        return null;
      }},
      querySelectorAll: () => [],
    }},
    URLSearchParams,
    Set,
    showToast: (m, t = 'success') => toasts.push({{ m, t }}),
    readApiError: async () => 'err',
    fetch: async (url, opts) => {{
      fetchCalls.push({{ url, opts }});
      return {{
        ok: true,
        json: async () => ({{ checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_123' }}),
      }};
    }},
    console,
  }};
  sandbox.window.window = sandbox.window;

  vm.runInNewContext(code, sandbox);
  for (const fn of (docListeners['DOMContentLoaded'] || [])) fn();
  await new Promise((r) => setTimeout(r, 20));

  return {{ mainEl, docListeners, fetchCalls, replacedUrls, sandbox }};
}}

(async () => {{
  // 1. Free user visiting ?plan=pro: NO auto-checkout POST; URL cleaned; banner rendered.
  const free = await run({{ isPro: false }});
  if (free.fetchCalls.length !== 0) {{
    throw new Error('Auto-checkout must NOT fire on DOMContentLoaded: ' + JSON.stringify(free.fetchCalls));
  }}
  if (free.replacedUrls[0] !== '/dashboard?status=delivered#live') {{
    throw new Error('?plan=pro not cleanly stripped: ' + JSON.stringify(free.replacedUrls));
  }}
  const banner = free.mainEl.findById('pro-upgrade-banner');
  const confirmBtn = free.mainEl.findById('pro-upgrade-confirm-btn');
  const dismissBtn = free.mainEl.findById('pro-upgrade-dismiss-btn');
  if (!banner || !confirmBtn || !dismissBtn) {{
    throw new Error('Pro upgrade confirmation banner elements missing');
  }}

  // 2. Explicit click on confirm button triggers POST /api/billing/checkout.
  for (const fn of (free.docListeners['click'] || [])) fn({{ target: confirmBtn }});
  await new Promise((r) => setTimeout(r, 20));
  if (free.fetchCalls.length !== 1 || free.fetchCalls[0].url !== '/api/billing/checkout' || free.fetchCalls[0].opts.method !== 'POST') {{
    throw new Error('Expected POST /api/billing/checkout after explicit click, got: ' + JSON.stringify(free.fetchCalls));
  }}
  if (free.sandbox.window.location.href !== 'https://checkout.stripe.com/c/pay/cs_test_123') {{
    throw new Error('Expected navigation to Stripe checkout_url, got: ' + free.sandbox.window.location.href);
  }}

  // 3. Dismiss button removes banner without calling checkout.
  const freeDismiss = await run({{ isPro: false }});
  const dBtn = freeDismiss.mainEl.findById('pro-upgrade-dismiss-btn');
  for (const fn of (dBtn.listeners['click'] || [])) fn();
  if (freeDismiss.mainEl.findById('pro-upgrade-banner') !== null || freeDismiss.fetchCalls.length !== 0) {{
    throw new Error('Dismiss did not cleanly remove banner without checkout');
  }}

  // 4. Pro user visiting ?plan=pro: URL stripped, no banner, no checkout call.
  const pro = await run({{ isPro: true }});
  if (pro.mainEl.findById('pro-upgrade-banner') !== null || pro.fetchCalls.length !== 0) {{
    throw new Error('Pro user should not see upgrade banner or trigger checkout');
  }}

  console.log('L3_PLAN_PRO_OK');
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "L3_PLAN_PRO_OK" in proc.stdout


# ---------------------------------------------------------------------------
# L-4: Cache-Control: no-store & Vary: Cookie on /register redirect and sliding cookie
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l4_authenticated_register_redirect_sets_no_store_and_vary_cookie(
    client, auth_user, monkeypatch
):
    """L-4: Authenticated /register and /{loc}/register redirects emit no-store and Vary: Cookie."""
    now = int(time.time())
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_SECONDS", 1000)
    monkeypatch.setattr(settings, "SESSION_SLIDING_REFRESH_INTERVAL_SECONDS", 200)
    sliding_token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        issued_at=now - 1000,
        absolute_exp=now + 5000,
        idle_seconds=600,
    )

    for path in ("/register", "/es/register", "/fr/register", "/nl/register"):
        res = await client.get(
            path,
            headers={"Cookie": f"{settings.session_cookie_name}={sliding_token}"},
            follow_redirects=False,
        )
        assert res.status_code in (302, 307)
        assert res.headers["location"] == "/dashboard"
        assert res.headers.get("cache-control") == "no-store"
        assert res.headers.get("pragma") == "no-cache"
        vary_tokens = {v.strip().lower() for v in res.headers.get("vary", "").split(",")}
        assert "cookie" in vary_tokens
        assert any(
            f"{settings.session_cookie_name}=" in h
            for h in res.headers.get_list("set-cookie")
        )


def test_l4_sliding_cookie_helper_defensively_forces_no_store_and_preserves_vary(monkeypatch):
    """L-4: _maybe_append_sliding_session_cookie enforces no-store and appends Cookie to Vary."""
    now = int(time.time())
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_SECONDS", 1000)
    monkeypatch.setattr(settings, "SESSION_SLIDING_REFRESH_INTERVAL_SECONDS", 200)
    token = create_session_token(
        "usr_sliding_cache",
        session_version=1,
        issued_at=now - 1000,
        absolute_exp=now + 5000,
        idle_seconds=600,
    )
    payload = verify_session_token(token)
    assert payload is not None

    headers = MutableHeaders(
        headers={"Cache-Control": "public, max-age=3600", "Vary": "Accept-Encoding"}
    )
    scope = {
        "type": "http",
        "path": "/some-route",
        "query_string": b"",
        "state": {
            "session_payload": payload,
            "session_user_id": "usr_sliding_cache",
        },
    }
    _maybe_append_sliding_session_cookie(
        scope=scope,
        path="/some-route",
        status_code=200,
        headers=headers,
    )
    assert any(
        k.lower() == "set-cookie" and f"{settings.session_cookie_name}=" in v
        for k, v in headers.items()
    )
    assert headers["cache-control"] == "no-store"
    assert headers["pragma"] == "no-cache"
    vary_tokens = {tok.strip().lower() for tok in headers["vary"].split(",")}
    assert vary_tokens == {"accept-encoding", "cookie"}


# ---------------------------------------------------------------------------
# L-5: VersionedStaticFiles validates ?v= against _static_version(path)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l5_versioned_static_files_only_emits_immutable_for_exact_hash(client):
    """L-5: Arbitrary or stale ?v= on /static/* falls back to max-age=3600; exact hash is immutable."""
    asset = "deadhook.css"
    expected_v = _static_version(asset)
    assert expected_v and expected_v != "0"

    unversioned = await client.get(f"/static/{asset}")
    assert unversioned.status_code == 200
    assert unversioned.headers["cache-control"] == "public, max-age=3600"

    arbitrary = await client.get(f"/static/{asset}?v=attacker123")
    assert arbitrary.status_code == 200
    assert arbitrary.headers["cache-control"] == "public, max-age=3600"
    assert "immutable" not in arbitrary.headers["cache-control"]

    exact = await client.get(f"/static/{asset}?v={expected_v}")
    assert exact.status_code == 200
    assert exact.headers["cache-control"] == "public, max-age=31536000, immutable"

    # Fonts remain immutable without ?v=
    font_res = await client.get("/static/fonts/plus-jakarta-sans-latin-var.woff2")
    assert font_res.status_code == 200
    assert font_res.headers["cache-control"] == "public, max-age=31536000, immutable"


# ---------------------------------------------------------------------------
# L-6: /api/stats?summary_only=true excluded from sliding idle refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l6_stats_summary_only_poll_does_not_refresh_sliding_idle_cookie(
    client, auth_user, monkeypatch
):
    """L-6: Background /api/stats?summary_only=true polling must not extend idle timeout."""
    now = int(time.time())
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_SECONDS", 1000)
    monkeypatch.setattr(settings, "SESSION_SLIDING_REFRESH_INTERVAL_SECONDS", 200)
    near_refresh_token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        issued_at=now - 1000,
        absolute_exp=now + 5000,
        idle_seconds=600,
    )
    cookie_header = {"Cookie": f"{settings.session_cookie_name}={near_refresh_token}"}

    for qs in ("summary_only=true", "summary_only=1", "summary_only=TRUE"):
        poll_res = await client.get(f"/api/stats?{qs}", headers=cookie_header)
        assert poll_res.status_code == 200
        assert not any(
            f"{settings.session_cookie_name}=" in h
            for h in poll_res.headers.get_list("set-cookie")
        ), f"/api/stats?{qs} unexpectedly slid session cookie"

    # Non-summary /api/stats still slides the idle deadline normally.
    full_res = await client.get("/api/stats", headers=cookie_header)
    assert full_res.status_code == 200
    assert any(
        f"{settings.session_cookie_name}=" in h
        for h in full_res.headers.get_list("set-cookie")
    )


# ---------------------------------------------------------------------------
# L-14 (dashboard side): /endpoints-ui caps SSR API keys query at 100 rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l14_endpoints_ui_limits_ssr_api_keys_to_100(auth_client, auth_user):
    """L-14: /endpoints-ui renders at most 100 active API keys."""
    async with TestSessionLocal() as session:
        keys = [
            ApiKey(
                id=f"key_cap_{i:03d}",
                user_id=auth_user.id,
                name=f"Cap Key {i:03d}",
                key_prefix=f"dh_live_c{i:03d}",
                key_hash=hash_api_key(f"dh_live_secret_cap_{i:03d}"),
                is_active=True,
            )
            for i in range(105)
        ]
        session.add_all(keys)
        await session.commit()

    res = await auth_client.get("/endpoints-ui")
    assert res.status_code == 200
    revoke_buttons = re.findall(r'data-action="revoke-api-key"', res.text)
    assert len(revoke_buttons) == 100


# ---------------------------------------------------------------------------
# Locales: New Round 4 keys and full 4-locale parity
# ---------------------------------------------------------------------------


def test_round4_locale_keys_exist_with_full_4_locale_parity():
    """Verify new error & UI keys exist across en/es/fr/nl and pass check_i18n_parity."""
    errors = check_locales(REPO_ROOT / "app" / "locales")
    assert errors == [], f"Locale parity errors: {errors}"

    required_keys = (
        "errors.auth.2fa_already_enabled",
        "errors.api.api_key_limit_reached",
        "client_app.dashboard.pro_banner_aria",
        "client_app.dashboard.pro_banner_msg",
        "client_app.dashboard.pro_banner_cta",
        "client_app.dashboard.pro_banner_dismiss",
        "client_app.endpoints.oauth_link_failed",
        "client_app.endpoints.oauth_link_network_error",
    )
    for loc in SUPPORTED_LOCALES:
        for key in required_keys:
            assert has_translation_key(loc, key), f"Missing {key} in locale {loc}"
            val = t(loc, key)
            assert val and val != key


# ---------------------------------------------------------------------------
# I-2: Distinct Redis limiter prefix on locale_pref_limiter
# ---------------------------------------------------------------------------


def test_i2_locale_pref_limiter_uses_distinct_redis_prefix():
    """I-2: locale_pref_limiter uses prefix='limiter:locale' to avoid shared Redis key space."""
    assert locale_pref_limiter._prefix == "limiter:locale"
    assert locale_pref_limiter._redis_key("1.2.3.4") == "deadhook:limiter:locale:1.2.3.4"
