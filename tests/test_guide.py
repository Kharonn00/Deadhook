import pytest


@pytest.mark.asyncio
async def test_guide_page_unauthenticated(client):
    """Ensure the /guide route is publicly accessible and returns documentation."""
    response = await client.get("/guide")
    assert response.status_code == 200
    html = response.text

    # Core sections must be present in the HTML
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


@pytest.mark.asyncio
async def test_guide_page_authenticated(auth_client):
    """Ensure the /guide route renders correctly for logged-in users."""
    response = await auth_client.get("/guide")
    assert response.status_code == 200
    html = response.text

    assert "DeadHook Developer Guide" in html
    assert "Log out" in html
    assert 'aria-current="page"' in html


@pytest.mark.asyncio
async def test_guide_navigation_links(client):
    """Ensure public pages include the /guide link in their navigation."""
    response = await client.get("/")
    assert response.status_code == 200
    assert 'href="/guide"' in response.text
