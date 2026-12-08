"""Comprehensive SEO, AEO/GEO, discovery, JSON-LD, and interactive tool parity tests."""

from __future__ import annotations

import hmac
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET

from unittest.mock import patch

import pytest

from app.config import settings
from app.main import _canonical_www_redirect_url
from app.services.i18n import CANONICAL_TIER1_PATHS, SUPPORTED_LOCALES, canonical_url_for
from app.services.provider import verify_provider_signature
from app.services.signature import generate_deadhook_signature
from app.services.transform import apply_transformations

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_discovery_files_and_ai_directives(client):
    """Verify /robots.txt, /llms.txt, /llms-full.txt, security.txt, and site.webmanifest."""
    robots = await client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /auth/oauth/" in robots.text
    assert "Disallow: /healthz" in robots.text
    assert "Disallow: /readyz" in robots.text
    assert "User-agent: OAI-SearchBot" in robots.text
    assert "User-agent: GPTBot" in robots.text
    assert "User-agent: ClaudeBot" in robots.text
    assert "User-agent: PerplexityBot" in robots.text
    assert "User-agent: Bytespider\nDisallow: /" in robots.text

    for path, expected_sub in (
        ("/llms.txt", "# DeadHook"),
        ("/llms-full.txt", "## 1. Architecture & Guarantees"),
        ("/.well-known/security.txt", "Contact: mailto:"),
        ("/site.webmanifest", '"start_url":"/"'),
    ):
        res = await client.get(path)
        assert res.status_code == 200, f"{path} returned {res.status_code}"
        assert expected_sub in res.text
        assert res.headers.get("content-security-policy") == "default-src 'none'; frame-ancestors 'none';"
        etag = res.headers.get("etag")
        assert etag
        reval = await client.get(path, headers={"If-None-Match": etag})
        assert reval.status_code == 304

    manifest = json.loads((await client.get("/site.webmanifest")).text)
    for icon in manifest["icons"]:
        rel = icon["src"].split("?")[0].lstrip("/")
        assert (REPO_ROOT / "app" / rel).exists(), f"Missing manifest icon: {rel}"


@pytest.mark.asyncio
async def test_sitemap_reciprocity_jsonld_and_onpage_seo_all_56_urls(client):
    """Validate all 56 canonical Tier 1 URLs for 200, canonical, hreflang, JSON-LD, and meta lengths."""
    base = settings.BASE_URL.rstrip("/")
    sm_res = await client.get("/sitemap.xml")
    assert sm_res.status_code == 200
    root = ET.fromstring(sm_res.text)
    ns = {
        "sm": "http://www.sitemaps.org/schemas/sitemap/0.9",
        "xhtml": "http://www.w3.org/1999/xhtml",
    }
    url_nodes = root.findall("sm:url", ns)
    assert len(url_nodes) == len(CANONICAL_TIER1_PATHS) * len(SUPPORTED_LOCALES) == 56

    for loc in SUPPORTED_LOCALES:
        for canon_path in CANONICAL_TIER1_PATHS:
            abs_url = canonical_url_for(base, canon_path, loc)
            rel_path = abs_url[len(base) :] or "/"
            res = await client.get(rel_path)
            assert res.status_code == 200, f"{rel_path} -> {res.status_code}"
            html = res.text

            assert '<meta name="robots" content="index,follow">' in html, f"{rel_path} missing index,follow"
            assert f'<link rel="canonical" href="{abs_url}">' in html, f"{rel_path} canonical mismatch"

            # Title and meta description length bounds
            title_m = re.search(r"<title>(.*?)</title>", html, re.S)
            desc_m = re.search(r'<meta name="description" content="(.*?)">', html)
            assert title_m is not None and desc_m is not None
            title_len = len(title_m.group(1).strip())
            desc_len = len(desc_m.group(1).strip())
            assert 25 <= title_len <= 62, f"{rel_path} title length {title_len}: {title_m.group(1)!r}"
            assert 120 <= desc_len <= 165, f"{rel_path} desc length {desc_len}: {desc_m.group(1)!r}"

            # Single <h1>
            h1s = re.findall(r"<h1\b[^>]*>", html)
            assert len(h1s) == 1, f"{rel_path} has {len(h1s)} h1 tags"

            # Strict JSON-LD syntax and @graph check
            ld_m = re.search(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', html, re.S)
            assert ld_m is not None, f"{rel_path} missing JSON-LD"
            ld = json.loads(ld_m.group(1))
            assert ld.get("@context") == "https://schema.org"
            assert isinstance(ld.get("@graph"), list) and len(ld["@graph"]) >= 2
            if canon_path == "/":
                types = {node.get("@type") for node in ld["@graph"]}
                assert {"Organization", "WebSite", "WebPage", "SoftwareApplication", "FAQPage"} <= types
                sw = next(n for n in ld["@graph"] if n.get("@type") == "SoftwareApplication")
                assert len(sw.get("offers", [])) == 2


@pytest.mark.asyncio
async def test_trailing_slash_301_404_hygiene_and_crawlability_fixes(client):
    """Verify 301 trailing slashes, 404 noindex/no-canonical, NL copy fix, SSR content, and probes."""
    for slash_path, target in (
        ("/privacy/", "/privacy"),
        ("/es/privacy/", "/es/privacy"),
        ("/guide/", "/guide"),
        ("/tools/", "/tools"),
        ("/integrations/stripe/", "/integrations/stripe"),
    ):
        r = await client.get(slash_path, follow_redirects=False)
        assert r.status_code == 301, f"{slash_path} returned {r.status_code}"
        assert r.headers["location"] == target

    # 404 hygiene
    nf_es = await client.get("/es/nonexistent-seo-page", headers={"Accept": "text/html"})
    assert nf_es.status_code == 404
    assert '<html lang="es"' in nf_es.text
    assert '<link rel="canonical"' not in nf_es.text
    assert '<meta property="og:url"' not in nf_es.text
    assert nf_es.headers.get("x-robots-tag") == "noindex, nofollow"

    # Dutch privacy space bug fixed
    nl_priv = await client.get("/nl/privacy")
    assert nl_priv.status_code == 200
    assert "Servicevoorwaardenraadplegen" not in nl_priv.text
    assert "Servicevoorwaarden" in nl_priv.text
    assert "/endpoints-ui" not in nl_priv.text

    # Register OAuth nofollow
    reg = await client.get("/register")
    assert 'href="/auth/oauth/' not in reg.text or 'rel="nofollow"' in reg.text

    # Landing SSR pipeline & initial payload
    home = await client.get("/")
    assert "HMAC VERIFIED" in home.text
    assert "DLQ READY" in home.text
    assert '"invoice.payment_failed"' in home.text

    # Probes emit X-Robots-Tag: noindex
    hz = await client.get("/healthz")
    assert hz.status_code == 200
    assert hz.headers.get("x-robots-tag") == "noindex"


def test_hmac_tool_algorithms_match_backend():
    """Verify Web Crypto HMAC formulas match app/services/provider.py and signature.py."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not installed")

    secret = "whsec_parity_test_secret_123456"
    json_body = b'{"id":"evt_1","type":"invoice.payment_failed"}'
    twilio_url = "https://example.com/wh/twilio-sms"
    twilio_body = b"MessageSid=SM123&AccountSid=AC999&SmsStatus=delivered"
    ts = int(time.time())

    node_script = f"""
    const {{ webcrypto }} = require('node:crypto');
    const enc = new TextEncoder();
    async function hmac(algo, secret, msg) {{
      const k = await webcrypto.subtle.importKey('raw', enc.encode(secret), {{ name: 'HMAC', hash: algo }}, false, ['sign']);
      return new Uint8Array(await webcrypto.subtle.sign('HMAC', k, enc.encode(msg)));
    }}
    const hex = (b) => Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
    const b64 = (b) => Buffer.from(b).toString('base64');
    (async () => {{
      const s = {json.dumps(secret)};
      const jb = {json.dumps(json_body.decode())};
      const ts = {ts};
      const stripe = `t=${{ts}},v1=${{hex(await hmac('SHA-256', s, `${{ts}}.${{jb}}`))}}`;
      const shopify = b64(await hmac('SHA-256', s, jb));
      const github = 'sha256=' + hex(await hmac('SHA-256', s, jb));
      const deadhook = `t=${{ts}},v1=${{hex(await hmac('SHA-256', s, `t=${{ts}}.${{jb}}`))}}`;
      const twilio = b64(await hmac('SHA-1', s, {json.dumps(twilio_url)} + 'AccountSidAC999MessageSidSM123SmsStatusdelivered'));
      console.log(JSON.stringify({{ stripe, shopify, github, deadhook, twilio }}));
    }})();
    """
    proc = subprocess.run([node_bin, "-e", node_script], capture_output=True, text=True, check=True)
    sigs = json.loads(proc.stdout)

    assert verify_provider_signature("stripe", json_body, {"stripe-signature": sigs["stripe"]}, secret)
    assert verify_provider_signature("shopify", json_body, {"x-shopify-hmac-sha256": sigs["shopify"]}, secret)
    assert verify_provider_signature("github", json_body, {"x-hub-signature-256": sigs["github"]}, secret)
    assert verify_provider_signature("twilio", twilio_body, {"x-twilio-signature": sigs["twilio"], "content-type": "application/x-www-form-urlencoded"}, secret, url=twilio_url)
    assert sigs["deadhook"] == generate_deadhook_signature(json_body, secret, timestamp=ts)


def test_transform_playground_backend_rules_sanity():
    """Verify the transform presets used in page-tool-transform.js execute cleanly in backend."""
    js_src = (REPO_ROOT / "app/static/js/page-tool-transform.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js_src
    assert "outerHTML" not in js_src
    assert "insertAdjacentHTML" not in js_src

    payload = json.dumps({"id": "evt_1", "data": {"object": {"id": "ch_1", "email": "alex@example.com"}}}).encode()
    rules = [
        {"action": "extract_root", "path": "data.object"},
        {"action": "rename", "from_path": "id", "to_path": "charge_id"},
        {"action": "mask", "path": "email", "keep_last": 4},
        {"action": "set", "path": "source", "value": "stripe_webhook"},
    ]
    out_bytes, modified, err = apply_transformations(payload, rules)
    assert modified is True and err is None
    out = json.loads(out_bytes.decode())
    assert out == {"charge_id": "ch_1", "email": "************.com", "source": "stripe_webhook"}


def test_canonical_www_redirect_url_cases():
    """Verify _canonical_www_redirect_url normalizes paths, queries, and safety edges."""
    assert (
        _canonical_www_redirect_url("https://deadhook.dev", "www.deadhook.dev", "/", b"")
        == "https://deadhook.dev/"
    )
    assert (
        _canonical_www_redirect_url(
            "https://deadhook.dev",
            "WWW.DEADHOOK.DEV:443",
            "/tools/hmac-verifier",
            b"provider=stripe",
        )
        == "https://deadhook.dev/tools/hmac-verifier?provider=stripe"
    )
    assert (
        _canonical_www_redirect_url(
            "https://deadhook.dev", "www.deadhook.dev", "/es/guide/", b""
        )
        == "https://deadhook.dev/es/guide"
    )
    # Non-www apex, localhost, IP literals, and already-www BASE_URL never redirect.
    assert _canonical_www_redirect_url("https://deadhook.dev", "deadhook.dev", "/", b"") is None
    assert _canonical_www_redirect_url("http://localhost:8000", "www.localhost", "/", b"") is None
    assert _canonical_www_redirect_url("http://127.0.0.1:8000", "www.127.0.0.1", "/", b"") is None
    assert _canonical_www_redirect_url("https://www.deadhook.dev", "www.deadhook.dev", "/", b"") is None
    # Reject scheme/backslash/double-slash open-redirect tricks.
    assert (
        _canonical_www_redirect_url("https://deadhook.dev", "www.deadhook.dev", "//evil.com", b"")
        == "https://deadhook.dev/"
    )
    assert (
        _canonical_www_redirect_url("https://deadhook.dev", "www.deadhook.dev", "/\\evil.com", b"")
        == "https://deadhook.dev/"
    )


@pytest.mark.asyncio
async def test_www_redirect_middleware_end_to_end(client):
    """Verify WwwRedirectMiddleware issues 301s to apex while exempting probes and POST."""
    with (
        patch.object(settings, "BASE_URL", "https://deadhook.dev"),
        patch.object(settings, "ALLOWED_HOSTS", ["deadhook.dev", "www.deadhook.dev"]),
    ):
        r_root = await client.get("/", headers={"Host": "www.deadhook.dev"}, follow_redirects=False)
        assert r_root.status_code == 301
        assert r_root.headers["location"] == "https://deadhook.dev/"

        r_qs = await client.get(
            "/es/guide/?foo=bar",
            headers={"Host": "www.deadhook.dev"},
            follow_redirects=False,
        )
        assert r_qs.status_code == 301
        assert r_qs.headers["location"] == "https://deadhook.dev/es/guide?foo=bar"

        r_head = await client.head(
            "/tools/hmac-verifier",
            headers={"Host": "www.deadhook.dev"},
            follow_redirects=False,
        )
        assert r_head.status_code == 301
        assert r_head.headers["location"] == "https://deadhook.dev/tools/hmac-verifier"

        r_apex = await client.get("/", headers={"Host": "deadhook.dev"}, follow_redirects=False)
        assert r_apex.status_code == 200

        r_hz = await client.get("/healthz", headers={"Host": "www.deadhook.dev"}, follow_redirects=False)
        assert r_hz.status_code == 200

        r_rz = await client.get("/readyz", headers={"Host": "www.deadhook.dev"}, follow_redirects=False)
        assert r_rz.status_code == 200

        r_post = await client.post("/wh/nonexistent", headers={"Host": "www.deadhook.dev"}, follow_redirects=False)
        assert r_post.status_code != 301
