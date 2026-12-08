import pytest


@pytest.mark.asyncio
async def test_guide_page_unauthenticated(client):
    """Ensure /guide is publicly accessible, indexable, and has TechArticle JSON-LD."""
    response = await client.get("/guide", follow_redirects=False)
    assert response.status_code == 200
    html = response.text
    assert '<meta name="robots" content="index,follow">' in html
    assert 'TechArticle' in html
    assert "DeadHook Developer Guide" in html
    assert "Provider Presets" in html
    assert "Log out" not in html


@pytest.mark.asyncio
async def test_guide_page_authenticated(auth_client):
    """Ensure the /guide route renders correctly for logged-in users."""
    response = await auth_client.get("/guide")
    assert response.status_code == 200
    html = response.text

    assert "DeadHook Developer Guide" in html
    assert "Provider Presets" in html
    assert "Stripe-Signature" in html
    assert "X-Hub-Signature-256" in html
    assert "X-Shopify-Hmac-Sha256" in html
    assert "X-Twilio-Signature" in html
    assert "deadhook listen" in html
    assert "deadhook tail" in html
    assert "Circuit Breaker" in html
    assert "HALF_OPEN" in html
    assert "Dead-Letter Queue" in html
    assert "Declarative Payload Transformations" in html
    assert "Log out" in html
    assert 'aria-current="page"' in html


@pytest.mark.asyncio
async def test_guide_navigation_links(client, auth_client):
    """Ensure public and authenticated pages link to /guide (plus public tools & integrations)."""
    public_res = await client.get("/")
    assert public_res.status_code == 200
    assert 'href="/guide"' in public_res.text
    assert 'href="/tools"' in public_res.text
    assert 'href="/integrations"' in public_res.text

    auth_res = await auth_client.get("/dashboard")
    assert auth_res.status_code == 200
    assert 'href="/guide"' in auth_res.text
