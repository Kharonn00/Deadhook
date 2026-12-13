"""Regression tests for legal disclosures, email-only notices, and signup clickwrap."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.config import LEGAL_EFFECTIVE_DATE, settings
from app.models import User
from app.routers.auth import auth_limiter
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_privacy_and_terms_cover_controller_split_and_webhook_risk_clauses(
    client, monkeypatch
):
    """Verify /privacy and /terms include role split, liability protections, and email-only contact."""
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", "support@deadhook.dev")
    monkeypatch.setattr(settings, "LEGAL_EMAIL", "legal@deadhook.dev")
    monkeypatch.setattr(settings, "PRIVACY_EMAIL", "privacy@deadhook.dev")

    privacy_res = await client.get("/privacy")
    assert privacy_res.status_code == 200
    privacy_html = privacy_res.text
    for expected in (
        "Data Controller",
        "Data Processor",
        "Service Provider",
        "United States",
        "14 rolling snapshots",
        "query parameters",
        "privacy@deadhook.dev",
        "support@deadhook.dev",
    ):
        assert expected in privacy_html

    terms_res = await client.get("/terms")
    assert terms_res.status_code == 200
    terms_html = terms_res.text
    for expected in (
        "AGPL-3.0-only",
        "idempotency",
        "PCI-DSS",
        "HIPAA",
        "$50",
        "consequential",
        "indemnify",
        "30 days",
        "United States",
        "legal@deadhook.dev",
        "support@deadhook.dev",
    ):
        assert expected in terms_html


@pytest.mark.asyncio
async def test_register_page_renders_clickwrap_checkbox_and_oauth_notice(
    client, monkeypatch
):
    """Verify /register includes an unchecked required clickwrap checkbox and OAuth notice."""
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret")

    res = await client.get("/register")
    assert res.status_code == 200
    html = res.text
    assert 'id="terms_accepted"' in html
    assert 'name="terms_accepted"' in html
    assert "required" in html
    assert 'href="/terms"' in html
    assert 'href="/privacy"' in html
    assert "By signing up with GitHub or Google" in html


@pytest.mark.asyncio
async def test_register_endpoint_enforces_and_persists_terms_acceptance(client):
    """POST /auth/register rejects unaccepted terms and persists consent timestamp/version."""
    await auth_limiter.clear()

    missing_res = await client.post(
        "/auth/register",
        json={"email": "no_terms@example.com", "password": "Password123!"},
    )
    assert missing_res.status_code == 400
    assert "Terms of Service" in missing_res.json()["detail"]

    false_res = await client.post(
        "/auth/register",
        json={
            "email": "false_terms@example.com",
            "password": "Password123!",
            "terms_accepted": False,
        },
    )
    assert false_res.status_code == 400
    assert "Terms of Service" in false_res.json()["detail"]

    ok_res = await client.post(
        "/auth/register",
        json={
            "email": "accepted_terms@example.com",
            "password": "Password123!",
            "terms_accepted": True,
        },
    )
    assert ok_res.status_code == 201

    async with TestSessionLocal() as session:
        user = (
            await session.execute(
                select(User).where(User.email == "accepted_terms@example.com")
            )
        ).scalar_one()
        assert user.terms_accepted_at is not None
        assert user.terms_version == LEGAL_EFFECTIVE_DATE.isoformat()
