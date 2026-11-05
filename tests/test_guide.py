import pytest


@pytest.mark.asyncio
async def test_guide_page_unauthenticated(client):
    """Ensure the /guide route redirects unauthenticated visitors to login."""
    response = await client.get("/guide", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert "/login" in response.headers["location"]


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
    """Ensure public pages hide the /guide link, and authenticated pages show it."""
    public_res = await client.get("/")
    assert public_res.status_code == 200
    assert 'href="/guide"' not in public_res.text

    auth_res = await auth_client.get("/dashboard")
    assert auth_res.status_code == 200
    assert 'href="/guide"' in auth_res.text
