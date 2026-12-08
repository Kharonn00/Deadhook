"""Verify DeadHook multi-language support across routing, APIs, emails, and JS.

This suite covers catalog parity, Tier 1 SEO and cache-poisoning immunity,
Tier 2 locale negotiation, client JS bundle caching, backend error and email
localization, legal disclaimers, and Node runtime fallbacks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import httpx
import pytest

from app.config import settings
from app.main import app
from app.services import email as email_service
from app.services.i18n import (
    CLIENT_BUNDLE_NAMES,
    NON_DEFAULT_LOCALES,
    OG_LOCALES,
    SUPPORTED_LOCALES,
    get_client_bundle,
    t,
)
from scripts import check_i18n_parity

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCALES_DIR = REPO_ROOT / "app" / "locales"
APP_I18N_JS = REPO_ROOT / "app" / "static" / "js" / "app-i18n.js"
APP_CORE_JS = REPO_ROOT / "app" / "static" / "js" / "app-core.js"


def test_i18n_catalog_parity_and_cli_script():
    """Confirm all 52 locale JSON files have exact key, placeholder, and safety parity."""
    json_files = sorted(LOCALES_DIR.glob("*/*.json"))
    assert len(json_files) == len(SUPPORTED_LOCALES) * len(check_i18n_parity.EXPECTED_FILES)
    assert check_i18n_parity.check_locales(LOCALES_DIR) == []
    assert check_i18n_parity.main(["--locales-dir", str(LOCALES_DIR)]) == 0


@pytest.mark.asyncio
async def test_tier1_localized_routes_seo_and_sitemap(client):
    """Verify Tier 1 paths, redirects, canonicals, hreflang, OG tags, JSON-LD, and sitemap."""
    # Check default English and localized public routes.
    for loc in SUPPORTED_LOCALES:
        prefix = "" if loc == "en" else f"/{loc}"
        for path in (
            "",
            "/landing",
            "/guide",
            "/tools",
            "/tools/hmac-verifier",
            "/tools/backoff-calculator",
            "/tools/payload-transform",
            "/integrations",
            "/integrations/stripe",
            "/integrations/shopify",
            "/integrations/github",
            "/integrations/twilio",
            "/privacy",
            "/terms",
            "/register",
        ):
            route = f"{prefix}{path}" or "/"
            res = await client.get(route)
            assert res.status_code == 200, f"{route} returned {res.status_code}"
            assert f'<html lang="{loc}"' in res.text, f"{route} missing lang={loc}"
            assert (
                f'<meta property="og:locale" content="{OG_LOCALES[loc]}">' in res.text
            ), f"{route} missing og:locale"

    # Trailing slash on non-default locale root redirects cleanly with 301.
    for loc in NON_DEFAULT_LOCALES:
        redir = await client.get(f"/{loc}/", follow_redirects=False)
        assert redir.status_code == 301
        assert redir.headers["location"] == f"/{loc}"

    # Unsupported locale prefix returns 404 instead of matching a wildcard.
    invalid = await client.get("/de/landing")
    assert invalid.status_code == 404

    base = settings.BASE_URL.rstrip("/")

    # Alias routes consolidate canonical URLs onto the primary cluster URL.
    landing_en = await client.get("/landing")
    assert f'<link rel="canonical" href="{base}/">' in landing_en.text
    for code, href in (
        ("en", f"{base}/"),
        ("es", f"{base}/es"),
        ("fr", f"{base}/fr"),
        ("nl", f"{base}/nl"),
        ("x-default", f"{base}/"),
    ):
        assert f'<link rel="alternate" hreflang="{code}" href="{href}">' in landing_en.text

    landing_es = await client.get("/es/landing")
    assert f'<link rel="canonical" href="{base}/es">' in landing_es.text
    ld_match = re.search(
        r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
        landing_es.text,
        re.DOTALL,
    )
    assert ld_match is not None
    ld_data = json.loads(ld_match.group(1))
    graph = ld_data["@graph"]
    web_page = next(item for item in graph if item.get("@type") == "WebPage")
    software = next(item for item in graph if item.get("@type") == "SoftwareApplication")
    assert web_page["inLanguage"] == "es"
    assert software["inLanguage"] == "es"

    signup_en = await client.get("/signup", follow_redirects=False)
    assert signup_en.status_code == 301
    assert signup_en.headers["location"] == "/register"

    signup_fr = await client.get("/fr/signup?plan=pro", follow_redirects=False)
    assert signup_fr.status_code == 301
    assert signup_fr.headers["location"] == "/fr/register?plan=pro"

    # Sitemap publishes 56 canonical entries (14 paths x 4 locales) with 5 bidirectional xhtml:link tags each.
    sitemap_res = await client.get("/sitemap.xml")
    assert sitemap_res.status_code == 200
    assert 'xmlns:xhtml="http://www.w3.org/1999/xhtml"' in sitemap_res.text

    root = ET.fromstring(sitemap_res.text)
    ns = {
        "sm": "http://www.sitemaps.org/schemas/sitemap/0.9",
        "xhtml": "http://www.w3.org/1999/xhtml",
    }
    urls = root.findall("sm:url", ns)
    assert len(urls) == 56
    for url_el in urls:
        links = url_el.findall("xhtml:link", ns)
        hreflangs = {link.attrib["hreflang"] for link in links}
        assert hreflangs == {"en", "es", "fr", "nl", "x-default"}


@pytest.mark.asyncio
async def test_tier1_landing_cache_poisoning_immunity(client):
    """Ensure public cached landing pages ignore cookies and Accept-Language."""
    res_en = await client.get(
        "/landing",
        headers={
            "Cookie": "deadhook_locale=fr",
            "Accept-Language": "es-ES,es;q=0.9",
        },
    )
    assert res_en.status_code == 200
    assert '<html lang="en"' in res_en.text
    assert res_en.headers.get("cache-control") == "public, max-age=300"
    # `Vary: Accept-Encoding` is legitimate gzip behavior. Cache poisoning is
    # prevented only when the response never varies on locale hints.
    vary_en = res_en.headers.get("vary", "").lower()
    assert "accept-language" not in vary_en
    assert "cookie" not in vary_en
    assert "set-cookie" not in {k.lower() for k in res_en.headers.keys()}
    assert res_en.headers["etag"].startswith('"en-')

    res_es = await client.get(
        "/es/landing",
        headers={
            "Cookie": "deadhook_locale=nl",
            "Accept-Language": "fr-FR,fr;q=0.9",
        },
    )
    assert res_es.status_code == 200
    assert '<html lang="es"' in res_es.text
    assert res_es.headers.get("cache-control") == "public, max-age=300"
    vary_es = res_es.headers.get("vary", "").lower()
    assert "accept-language" not in vary_es
    assert "cookie" not in vary_es
    assert res_es.headers["etag"].startswith('"es-')

    revalidated = await client.get(
        "/es/landing",
        headers={"If-None-Match": res_es.headers["etag"]},
    )
    assert revalidated.status_code == 304


@pytest.mark.asyncio
async def test_tier2_locale_resolution_and_no_store_headers(client, auth_client):
    """Verify Tier 2 precedence (?lang -> cookie -> Accept-Language -> en) and no-store headers."""
    # Query param overrides cookie and Accept-Language on auth entry pages.
    res_query = await client.get(
        "/login?lang=fr",
        headers={
            "Cookie": "deadhook_locale=es",
            "Accept-Language": "nl-NL,nl;q=0.9",
        },
    )
    assert res_query.status_code == 200
    assert '<html lang="fr"' in res_query.text
    assert res_query.headers.get("cache-control") == "no-store"

    # Cookie overrides Accept-Language.
    res_cookie = await client.get(
        "/login",
        headers={
            "Cookie": "deadhook_locale=es",
            "Accept-Language": "nl-NL,nl;q=0.9",
        },
    )
    assert res_cookie.status_code == 200
    assert '<html lang="es"' in res_cookie.text

    # Accept-Language resolves when no cookie or query param is sent.
    # Drop the cookie the `?lang=fr` request persisted above; a bare client
    # would otherwise replay it and shadow the Accept-Language header.
    client.cookies.clear()
    res_accept = await client.get(
        "/login",
        headers={"Accept-Language": "nl-NL,nl;q=0.9,en;q=0.5"},
    )
    assert res_accept.status_code == 200
    assert '<html lang="nl"' in res_accept.text

    # Absence of hints falls back to English.
    res_default = await client.get("/login")
    assert res_default.status_code == 200
    assert '<html lang="en"' in res_default.text

    # Authenticated Tier 2 routes honor Accept-Language and send no-store.
    for route in ("/dashboard", "/endpoints-ui", "/guide"):
        res_auth = await auth_client.get(
            route,
            headers={"Accept-Language": "fr-FR,fr;q=0.9"},
        )
        assert res_auth.status_code == 200
        assert '<html lang="fr"' in res_auth.text
        assert res_auth.headers.get("cache-control") == "no-store"

    guide_res = await auth_client.get("/guide")
    assert '<meta name="robots" content="noindex,nofollow">' in guide_res.text


@pytest.mark.asyncio
async def test_locale_preference_endpoint_csrf_validation_and_cookie(client):
    """Verify POST /api/preferences/locale enforces CSRF, schema validation, and cookie flags."""
    # The shared `client` fixture sends `X-Requested-With` on every request,
    # which satisfies the CSRF check. Use a bare client without that header
    # to exercise the negative case.
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as bare_client:
        no_csrf = await bare_client.post("/api/preferences/locale", json={"locale": "es"})
    assert no_csrf.status_code == 403

    csrf_headers = {"X-Requested-With": "XMLHttpRequest"}
    invalid = await client.post(
        "/api/preferences/locale",
        headers=csrf_headers,
        json={"locale": "de"},
    )
    assert invalid.status_code == 422

    ok = await client.post(
        "/api/preferences/locale",
        headers=csrf_headers,
        json={"locale": "fr"},
    )
    assert ok.status_code == 200
    assert ok.json() == {"status": "ok", "locale": "fr"}
    assert ok.headers.get("cache-control") == "no-store"

    set_cookie = " ".join(ok.headers.get_list("set-cookie"))
    assert "deadhook_locale=fr" in set_cookie
    assert "samesite=lax" in set_cookie.lower()
    # Client-side Tier 1 link handlers update this preference cookie directly.
    assert "httponly" not in set_cookie.lower()


@pytest.mark.asyncio
async def test_client_i18n_bundle_route_caching_csp_and_validation(client):
    """Verify compiled JS bundle caching, conditional immutable, ETag/304, and 404 guards."""
    for bundle in CLIENT_BUNDLE_NAMES:
        for loc in SUPPORTED_LOCALES:
            compiled = get_client_bundle(bundle, loc)
            assert compiled is not None

            # Unversioned or stale-hash requests must not receive immutable caching.
            unversioned = await client.get(f"/i18n/{bundle}-{loc}.js")
            assert unversioned.status_code == 200
            assert "application/javascript" in unversioned.headers["content-type"]
            assert unversioned.headers["x-content-type-options"] == "nosniff"
            assert unversioned.headers["content-security-policy"] == (
                "default-src 'none'; frame-ancestors 'none';"
            )
            assert unversioned.headers["cache-control"] == "public, max-age=3600"
            assert unversioned.headers["etag"] == compiled.etag
            assert "window.__DH_I18N__=Object.freeze(" in unversioned.text

            stale = await client.get(f"/i18n/{bundle}-{loc}.js?v=stalehash00")
            assert stale.status_code == 200
            assert stale.headers["cache-control"] == "public, max-age=3600"

            # Exact version hash enables 1-year immutable caching.
            versioned = await client.get(f"/i18n/{bundle}-{loc}.js?v={compiled.version}")
            assert versioned.status_code == 200
            assert versioned.headers["cache-control"] == "public, max-age=31536000, immutable"

            not_mod = await client.get(
                f"/i18n/{bundle}-{loc}.js?v={compiled.version}",
                headers={"If-None-Match": compiled.etag},
            )
            assert not_mod.status_code == 304

    for bad_path in ("/i18n/unknown-en.js", "/i18n/app-de.js", "/i18n/..-en.js"):
        res_bad = await client.get(bad_path)
        assert res_bad.status_code == 404

    # Rendered pages load the versioned bundle under strict script-src 'self'.
    page = await client.get("/es/landing")
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert 'src="/i18n/landing-es.js?v=' in page.text


@pytest.mark.asyncio
async def test_backend_api_errors_and_pydantic_422_localization(client):
    """Verify API errors and Pydantic 422 responses preserve English default and translate locales."""
    # Default English preserves exact legacy contract.
    login_en = await client.post(
        "/auth/login",
        json={"email": "missing-i18n@example.com", "password": "WrongPassword123!"},
    )
    assert login_en.status_code == 401
    assert login_en.json()["detail"] == "Invalid email or password."
    assert login_en.json()["error_code"] == "errors.auth.invalid_credentials"

    # Non-default locales translate detail while keeping error_code stable.
    for loc in NON_DEFAULT_LOCALES:
        login_loc = await client.post(
            "/auth/login",
            headers={"Accept-Language": f"{loc};q=0.9"},
            json={"email": f"missing-{loc}@example.com", "password": "WrongPassword123!"},
        )
        assert login_loc.status_code == 401
        payload = login_loc.json()
        assert payload["error_code"] == "errors.auth.invalid_credentials"
        assert payload["detail"] == t(loc, "errors.auth.invalid_credentials")
        assert payload["detail"] != "Invalid email or password."

    # Pydantic 422 validation keeps default English and translates es/fr/nl.
    bad_register = {"email": "not-an-email", "password": "123"}
    val_en = await client.post("/auth/register", json=bad_register)
    assert val_en.status_code == 422
    en_msgs = [item["msg"] for item in val_en.json()["detail"]]
    assert any("8 characters" in msg for msg in en_msgs)

    for loc in NON_DEFAULT_LOCALES:
        val_loc = await client.post(
            "/auth/register",
            headers={"Cookie": f"deadhook_locale={loc}"},
            json=bad_register,
        )
        assert val_loc.status_code == 422
        loc_msgs = [item["msg"] for item in val_loc.json()["detail"]]
        assert loc_msgs != en_msgs
        assert all(isinstance(msg, str) and msg.strip() for msg in loc_msgs)


@pytest.mark.asyncio
async def test_transactional_emails_localized_and_french_zero_plural(monkeypatch):
    """Verify OTP, verification, and reset emails localize copy and French 0/1 plurals."""
    captured: list[email_service.EmailMessage] = []

    async def fake_send_email(message: email_service.EmailMessage) -> None:
        captured.append(message)

    monkeypatch.setattr(email_service, "send_email", fake_send_email)

    for loc in NON_DEFAULT_LOCALES:
        captured.clear()
        await email_service.send_otp_email("dev@example.com", "654321", ttl_minutes=5, locale=loc)
        await email_service.send_verification_email(
            "dev@example.com",
            "https://deadhook.example/auth/verify-email?token=abc",
            ttl_hours=24,
            locale=loc,
        )
        await email_service.send_password_reset_email(
            "dev@example.com",
            "https://deadhook.example/auth/reset-password?token=xyz",
            ttl_minutes=30,
            locale=loc,
        )
        assert len(captured) == 3
        for msg in captured:
            assert f'<html lang="{loc}">' in msg.html_body
        assert captured[0].subject == t(loc, "emails.otp.subject", brand=settings.APP_NAME)
        assert captured[1].subject == t(loc, "emails.verify.subject", brand=settings.APP_NAME)
        assert captured[2].subject == t(loc, "emails.reset.subject", brand=settings.APP_NAME)

    # French CLDR plural rule treats 0 and 1 as singular ("minute") and 2+ as plural ("minutes").
    captured.clear()
    await email_service.send_otp_email("fr@example.com", "111111", ttl_minutes=0, locale="fr")
    await email_service.send_otp_email("fr@example.com", "222222", ttl_minutes=1, locale="fr")
    await email_service.send_otp_email("fr@example.com", "333333", ttl_minutes=5, locale="fr")
    assert "0 minute" in captured[0].text_body and "0 minutes" not in captured[0].text_body
    assert "1 minute" in captured[1].text_body and "1 minutes" not in captured[1].text_body
    assert "5 minutes" in captured[2].text_body


@pytest.mark.asyncio
async def test_legal_pages_disclaimer_and_locale_cookie_disclosure(client):
    """Verify non-English legal pages show the English-prevails banner and all disclose deadhook_locale."""
    terms_en = await client.get("/terms")
    privacy_en = await client.get("/privacy")
    assert terms_en.status_code == 200 and privacy_en.status_code == 200
    assert t("en", "legal.disclaimer.badge") not in terms_en.text
    assert t("en", "legal.disclaimer.badge") not in privacy_en.text
    assert "deadhook_locale" in privacy_en.text

    for loc in NON_DEFAULT_LOCALES:
        terms_loc = await client.get(f"/{loc}/terms")
        privacy_loc = await client.get(f"/{loc}/privacy")
        assert terms_loc.status_code == 200 and privacy_loc.status_code == 200

        badge = t(loc, "legal.disclaimer.badge")
        cta = t(loc, "legal.disclaimer.cta")
        assert badge in terms_loc.text
        assert cta in terms_loc.text
        assert 'href="/terms"' in terms_loc.text

        assert badge in privacy_loc.text
        assert cta in privacy_loc.text
        assert 'href="/privacy"' in privacy_loc.text
        assert "deadhook_locale" in privacy_loc.text


def test_node_vm_app_i18n_and_app_core_fallback():
    """Verify app-i18n.js and app-core.js degrade safely when DOM nodes are absent."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    fr_bundle = get_client_bundle("app", "fr")
    assert fr_bundle is not None
    fr_bundle_code = fr_bundle.body.decode("utf-8")

    # Windows limits command lines to ~32K chars, so the compiled bundle is
    # passed to Node as a temp file instead of inlining it into `-e`.
    bundle_fd, bundle_path = tempfile.mkstemp(suffix=".js")
    with os.fdopen(bundle_fd, "w", encoding="utf-8") as bundle_file:
        bundle_file.write(fr_bundle_code)

    script = f"""
const fs = require('fs');
const vm = require('vm');
const i18nCode = fs.readFileSync({json.dumps(str(APP_I18N_JS))}, 'utf8');
const coreCode = fs.readFileSync({json.dumps(str(APP_CORE_JS))}, 'utf8');
const frBundleCode = fs.readFileSync({json.dumps(bundle_path)}, 'utf8');

// 1. Minimal sandbox where document.getElementById returns null.
const nullSandbox = {{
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
  Map: Map,
  Intl: Intl,
  console: console,
}};
nullSandbox.window.window = nullSandbox.window;
vm.runInNewContext(i18nCode, nullSandbox);
vm.runInNewContext(coreCode, nullSandbox);

if (nullSandbox.window.DeadHookI18n.locale !== 'en') {{
  throw new Error('Expected fallback locale en');
}}
if (nullSandbox.window.DeadHookI18n.getLocaleHomeUrl() !== '/') {{
  throw new Error('Expected fallback home URL /');
}}
if (nullSandbox.window.dhT('missing.key', {{ n: 3 }}, 'Fallback {{n}}') !== 'Fallback 3') {{
  throw new Error('Fallback interpolation failed');
}}
if (typeof nullSandbox.window.DeadHookHud.extractErrorMessage !== 'function') {{
  throw new Error('app-core.js failed to initialize with app-i18n.js');
}}

// 2. French sandbox with #dh-i18n-config and compiled fr bundle.
const frSandbox = {{
  window: {{
    location: {{ origin: 'https://deadhook.example', pathname: '/dashboard', search: '' }},
    fetch: async () => ({{ status: 200, ok: true }}),
    matchMedia: () => ({{ matches: false }}),
    addEventListener: () => {{}},
  }},
  document: {{
    addEventListener: () => {{}},
    querySelectorAll: () => [],
    getElementById: (id) => (id === 'dh-i18n-config' ? {{ textContent: JSON.stringify({{ locale: 'fr' }}) }} : null),
  }},
  Headers: Headers,
  Request: Request,
  URL: URL,
  URLSearchParams: URLSearchParams,
  WeakMap: WeakMap,
  WeakSet: WeakSet,
  Set: Set,
  Map: Map,
  Intl: Intl,
  console: console,
}};
frSandbox.window.window = frSandbox.window;
vm.runInNewContext(frBundleCode, frSandbox);
vm.runInNewContext(i18nCode, frSandbox);
vm.runInNewContext(coreCode, frSandbox);

if (frSandbox.window.DeadHookI18n.locale !== 'fr') {{
  throw new Error('Expected locale fr');
}}
if (frSandbox.window.DeadHookI18n.getLocaleHomeUrl() !== '/fr') {{
  throw new Error('Expected home URL /fr');
}}
const frZero = frSandbox.window.dhTn('test.plural', 0, null, {{ one: '{{count}} item', other: '{{count}} items' }});
const frTwo = frSandbox.window.dhTn('test.plural', 2, null, {{ one: '{{count}} item', other: '{{count}} items' }});
if (frZero !== '0 item' || frTwo !== '2 items') {{
  throw new Error('French plural rule mismatch: ' + frZero + ' / ' + frTwo);
}}
console.log('I18N_NODE_VM_OK');
"""
    try:
        proc = subprocess.run(
            [node_bin, "-e", script], capture_output=True, text=True, check=False
        )
    finally:
        os.unlink(bundle_path)
    assert proc.returncode == 0, f"Node VM check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "I18N_NODE_VM_OK" in proc.stdout
