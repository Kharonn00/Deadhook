"""Tests for Track 22: latency SLA monitoring, alerting, and the status API."""

import asyncio

import pytest
from unittest.mock import AsyncMock, patch

from app.config import settings
from app.services import latency_sla as sla_module
from app.services.latency_sla import (
    LatencySlaMonitor,
    STATE_BREACHING,
    STATE_HEALTHY,
    STATE_INSUFFICIENT_DATA,
    latency_sla,
    percentile,
    target_kind,
)
from tests.conftest import TestSessionLocal, http_response as httpx_response


@pytest.fixture(autouse=True)
def isolated_sla(monkeypatch):
    """Uses a small deterministic window and clears state around each test."""
    monkeypatch.setattr(settings, "LATENCY_SLA_ENABLED", True)
    monkeypatch.setattr(settings, "LATENCY_SLA_P95_MS", 500.0)
    monkeypatch.setattr(settings, "LATENCY_SLA_WINDOW_SIZE", 20)
    monkeypatch.setattr(settings, "LATENCY_SLA_MIN_SAMPLES", 20)
    monkeypatch.setattr(settings, "LATENCY_SLA_COOLDOWN_SEC", 300.0)
    latency_sla.reset()
    yield
    latency_sla.reset()


def _fill(monitor: LatencySlaMonitor, key: str, value: float, count: int, now: float = 1000.0):
    """Feeds samples and returns the list of observe() results."""
    return [monitor.observe(key, value, now=now) for _ in range(count)]


# --- percentile arithmetic ---

def test_percentile_interpolates_between_samples():
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert percentile([10.0], 95) == 10.0
    assert percentile([], 95) == 0.0
    assert percentile([100.0, 200.0], 100) == 200.0


def test_target_kind_maps_circuit_keys():
    assert target_kind("ep_abc") == "endpoint"
    assert target_kind("dst_abc") == "destination"
    assert target_kind("something_else") == "other"


# --- breach detection ---

def test_breach_fires_only_after_min_samples():
    monitor = LatencySlaMonitor()

    results = _fill(monitor, "ep_min", 600.0, 19)
    assert results == [None] * 19
    assert monitor.get_status("ep_min")["state"] == STATE_INSUFFICIENT_DATA

    last = monitor.observe("ep_min", 600.0, now=1000.0)
    assert last is not None
    assert last["state"] == STATE_BREACHING
    assert last["samples"] == 20
    assert last["p95_ms"] == pytest.approx(600.0)
    assert last["threshold_ms"] == 500.0


def test_fast_target_stays_healthy():
    monitor = LatencySlaMonitor()

    results = _fill(monitor, "ep_fast", 100.0, 20)
    assert results == [None] * 20

    status = monitor.get_status("ep_fast")
    assert status["state"] == STATE_HEALTHY
    assert status["samples"] == 20
    assert status["p95_ms"] < 500.0


def test_window_evicts_old_samples():
    """Verify that fast samples push slow samples out of the window."""
    monitor = LatencySlaMonitor()

    _fill(monitor, "ep_evict", 600.0, 20)
    assert monitor.get_status("ep_evict")["state"] == STATE_BREACHING

    for _ in range(20):
        monitor.observe("ep_evict", 50.0, now=2000.0)

    status = monitor.get_status("ep_evict")
    assert status["samples"] == 20
    assert status["p95_ms"] == pytest.approx(50.0)
    assert status["state"] == STATE_HEALTHY


def test_cooldown_suppresses_repeat_alert():
    monitor = LatencySlaMonitor()

    first = _fill(monitor, "ep_cool", 900.0, 20, now=1000.0)[-1]
    assert first is not None
    assert first["breach_count"] == 1

    # Inside the 300s cooldown: still breaching, but no new alert.
    assert monitor.observe("ep_cool", 900.0, now=1100.0) is None
    assert monitor.get_status("ep_cool")["state"] == STATE_BREACHING
    assert monitor.get_status("ep_cool")["breach_count"] == 1

    # After the cooldown: a new alert is due.
    second = monitor.observe("ep_cool", 900.0, now=1400.0)
    assert second is not None
    assert second["breach_count"] == 2


def test_disabled_monitor_records_nothing(monkeypatch):
    monkeypatch.setattr(settings, "LATENCY_SLA_ENABLED", False)
    monitor = LatencySlaMonitor()

    results = _fill(monitor, "ep_off", 900.0, 25)
    assert results == [None] * 25
    assert monitor.get_status("ep_off")["samples"] == 0


def test_unknown_target_reports_insufficient_data():
    monitor = LatencySlaMonitor()

    status = monitor.get_status("ep_never_seen")
    assert status["state"] == STATE_INSUFFICIENT_DATA
    assert status["samples"] == 0
    assert status["p50_ms"] == 0.0
    assert status["p95_ms"] == 0.0


@pytest.mark.asyncio
async def test_record_sends_one_alert_and_metric():
    """Verify record() raises exactly one alert and one metric on a new breach."""
    monitor = LatencySlaMonitor()

    with patch.object(sla_module, "send_latency_sla_alert", new_callable=AsyncMock) as alert_mock, \
         patch.object(sla_module.metrics, "record_latency_sla_breach") as metric_mock:
        for _ in range(20):
            await monitor.record("dst_abc", 750.0, target_url="https://x.test/hook", endpoint_name="X")

    # The alert now runs in its own task. Wait for it before asserting.
    await monitor.flush()

    assert alert_mock.await_count == 1
    metric_mock.assert_called_once_with("destination")
    assert alert_mock.await_args is not None
    kwargs = alert_mock.await_args.kwargs
    assert kwargs["target_key"] == "dst_abc"
    assert kwargs["target_url"] == "https://x.test/hook"
    assert kwargs["samples"] == 20
    assert kwargs["p95_ms"] == pytest.approx(750.0)
    assert kwargs["threshold_ms"] == 500.0


@pytest.mark.asyncio
async def test_slow_alert_does_not_block_record():
    """Verify record() returns before the alert webhook completes.

    A delivery that tripped the SLA is already slow. It must not wait for the
    alert POST.
    """
    monitor = LatencySlaMonitor()

    async def _slow_alert(**kwargs):
        await asyncio.sleep(5)

    with patch.object(sla_module, "send_latency_sla_alert", side_effect=_slow_alert):
        loop = asyncio.get_running_loop()
        started = loop.time()
        for _ in range(20):
            await monitor.record("ep_slow", 900.0, target_url="https://x.test/hook")
        elapsed = loop.time() - started

        assert elapsed < 0.5, f"record() blocked for {elapsed:.2f}s on the alert webhook"
        assert len(monitor._alert_tasks) == 1

        for task in list(monitor._alert_tasks):
            task.cancel()


# --- API surface ---


@pytest.mark.asyncio
async def test_latency_endpoint_reports_stats(auth_client):
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "SLA Endpoint",
            "slug": "sla-endpoint",
            "target_url": "https://sla.test/hook",
            "provider": "generic",
        },
    )
    assert create_res.status_code == 201
    endpoint_id = create_res.json()["id"]

    for _ in range(20):
        latency_sla.observe(f"ep_{endpoint_id}", 800.0)

    res = await auth_client.get(f"/api/endpoints/{endpoint_id}/latency")
    assert res.status_code == 200

    body = res.json()
    assert body["endpoint_id"] == endpoint_id
    assert body["sla_enabled"] is True
    assert body["primary_target"]["key"] == f"ep_{endpoint_id}"
    assert body["primary_target"]["samples"] == 20
    assert body["primary_target"]["state"] == STATE_BREACHING
    assert body["primary_target"]["p95_ms"] == pytest.approx(800.0)
    assert body["primary_target"]["threshold_ms"] == 500.0
    assert body["destinations"] == []


@pytest.mark.asyncio
async def test_latency_endpoint_unknown_endpoint_is_404(auth_client):
    res = await auth_client.get("/api/endpoints/does-not-exist/latency")
    assert res.status_code == 404


# --- dispatcher seam ---

@pytest.mark.asyncio
async def test_dispatch_records_latency_sample(setup_test_db):
    """Verify one delivery feeds one sample into the target window."""
    from app.models import Endpoint, WebhookEvent, EventStatus
    from app.services.crypto import encrypt_payload
    from app.services.dispatcher import dispatch_event

    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            name="SLA Dispatch",
            slug="sla-dispatch",
            target_url="https://example.com/sla-hook",
            is_active=True,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=encrypt_payload(b'{"ping": true}'),
            status=EventStatus.PENDING,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        endpoint_id = endpoint.id
        event_id = event.id

    mock_resp = httpx_response(200, content=b'{"ok": true}', headers={"content-type": "application/json"})

    with patch("httpx.AsyncClient.send", new_callable=AsyncMock, return_value=mock_resp):
        async with TestSessionLocal() as session:
            ok, _ = await dispatch_event(session, event_id)
            assert ok is True

    status = latency_sla.get_status(f"ep_{endpoint_id}")
    assert status["samples"] == 1
    assert status["p50_ms"] >= 0.0
