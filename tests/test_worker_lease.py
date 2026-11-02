"""Tests for the worker delivery lease floor (audit finding 9).

The lease must outlast the slowest possible dispatch. A configured value below
that bound used to be replaced by a hardcoded 510s with no signal.
"""

from app.config import settings
from app.services.worker import lease_duration_sec, lease_floor_sec


def test_floor_derives_from_dispatch_bounds():
    """Verify the floor covers every redirect hop at the maximum timeout."""
    assert settings.MAX_REDIRECT_HOPS == 3
    assert settings.MAX_ENDPOINT_TIMEOUT_SEC == 120.0
    assert settings.LEASE_SAFETY_MARGIN_SEC == 30.0

    assert lease_floor_sec() == 510.0


def test_configured_value_below_floor_is_raised(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_LEASE_DURATION_SEC", 60.0)

    assert lease_duration_sec() == 510.0


def test_configured_value_above_floor_is_honored(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_LEASE_DURATION_SEC", 900.0)

    assert lease_duration_sec() == 900.0


def test_floor_follows_hop_and_timeout_settings(monkeypatch):
    """Verify the floor is derived, not hardcoded."""
    monkeypatch.setattr(settings, "MAX_REDIRECT_HOPS", 5)
    monkeypatch.setattr(settings, "MAX_ENDPOINT_TIMEOUT_SEC", 60.0)
    monkeypatch.setattr(settings, "LEASE_SAFETY_MARGIN_SEC", 15.0)
    monkeypatch.setattr(settings, "WORKER_LEASE_DURATION_SEC", 100.0)

    assert lease_floor_sec() == 6 * 60.0 + 15.0
    assert lease_duration_sec() == 375.0
