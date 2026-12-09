"""Regression tests for P3 security and reliability audit findings."""

import asyncio
import json
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from starlette.requests import Request

from app.config import settings
from app.routers.ingest import _build_effective_url
from app.services.archival import ArchivalSweeper, export_events_to_jsonl
from app.services.circuit_breaker import CircuitBreaker, CircuitState
from app.services.client_ip import get_client_ip
from app.services.ssrf import (
    _resolve_public_ip,
    is_private_ip,
    resolve_and_validate_target_url,
    validate_target_url,
)
from app.services.tracing import OTLPExporter, Span


# ---------------------------------------------------------------------------
# P3-1: Client IP & forwarded header hardening
# ---------------------------------------------------------------------------


def test_p3_1_client_ip_ipv4_mapped_and_malformed_xff_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")

    # IPv4-mapped IPv6 peer must be recognized as trusted proxy 10.0.0.1.
    scope_mapped = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"203.0.113.9, ::ffff:10.0.0.2")],
        "client": ("::ffff:10.0.0.1", 12345),
    }
    assert get_client_ip(Request(scope_mapped)) == "203.0.113.9"

    # Malformed XFF hop must fail closed to socket peer rather than skipping.
    scope_bad_hop = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"203.0.113.9, not-an-ip")],
        "client": ("10.0.0.1", 12345),
    }
    assert get_client_ip(Request(scope_bad_hop)) == "10.0.0.1"


def test_p3_1_build_effective_url_rejects_bad_proto_and_prefers_last_header(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")

    def _req(extra_headers):
        return Request(
            {
                "type": "http",
                "scheme": "http",
                "server": ("internal.local", 80),
                "path": "/wh/ep1",
                "query_string": b"",
                "headers": [(b"host", b"internal.local")] + extra_headers,
                "client": ("10.0.0.5", 12345),
            }
        )

    # Reject non-http/https schemes such as javascript.
    r_bad_proto = _req([(b"x-forwarded-proto", b"javascript"), (b"x-forwarded-host", b"api.example.com")])
    assert _build_effective_url(r_bad_proto) == "http://api.example.com/wh/ep1"

    # Reject userinfo '@' in forwarded host.
    r_userinfo = _req([(b"x-forwarded-proto", b"https"), (b"x-forwarded-host", b"user@evil.example")])
    assert _build_effective_url(r_userinfo) == "https://internal.local/wh/ep1"

    # Prefer the last duplicate header (written by the nearest trusted proxy).
    r_dup = _req(
        [
            (b"x-forwarded-proto", b"http"),
            (b"x-forwarded-proto", b"HTTPS"),
            (b"x-forwarded-host", b"spoof.example.com"),
            (b"x-forwarded-host", b"real.example.com"),
        ]
    )
    assert _build_effective_url(r_dup) == "https://real.example.com/wh/ep1"


# ---------------------------------------------------------------------------
# P3-2: CircuitBreaker eviction on acquire_permit/reset & read-only get_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_2_circuit_breaker_evicts_at_capacity_and_get_status_is_readonly():
    cb = CircuitBreaker(idle_ttl_seconds=3600.0, max_entries=100) if False else CircuitBreaker(idle_ttl_sec=3600.0, max_entries=100)
    for i in range(120):
        allowed, _, _ = await cb.acquire_permit(f"ep_{i}")
        assert allowed is True
    assert len(cb._entries) <= 100

    # Open circuit and let cooldown expire; get_status must report HALF_OPEN
    # without mutating entry.state or probe_in_flight.
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await cb.record_result("ep_open", is_success=False, is_circuit_error=True)
    entry = cb._entries["ep_open"]
    assert entry.state == CircuitState.OPEN
    entry.cooldown_until = 0.0

    status = await cb.get_status("ep_open")
    assert status["state"] == CircuitState.HALF_OPEN.value
    assert cb._entries["ep_open"].state == CircuitState.OPEN


# ---------------------------------------------------------------------------
# P3-3: Bounded streaming reads in CLI & tracing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_3_forward_webhook_and_otlp_bound_response_reads(monkeypatch):
    from app.cli import forward_webhook

    streamed_chunks = [b"A" * 3000, b"B" * 3000, b"C" * 3000]
    yielded = []

    class LargeStreamResp:
        status_code = 200

        async def aiter_bytes(self):
            for c in streamed_chunks:
                yielded.append(len(c))
                yield c

    @asynccontextmanager
    async def fake_stream(*args, **kwargs):
        yield LargeStreamResp()

    async with httpx.AsyncClient() as client:
        with patch.object(client, "stream", fake_stream):
            res = await forward_webhook(
                client,
                "http://localhost:9999/hook",
                {"delivery_id": "del_1", "event_id": "evt_1", "payload_base64": ""},
            )
    assert res["status_code"] == 200
    assert len(res["response_body"]) == 4096
    # Stopped before reading the 3rd chunk.
    assert len(yielded) == 2

    # OTLPExporter._export_batch caps error body read to 4096 bytes.
    otlp_yielded = []

    class ErrorStreamResp:
        status_code = 500

        async def aiter_bytes(self):
            for c in streamed_chunks:
                otlp_yielded.append(len(c))
                yield c

    @asynccontextmanager
    async def fake_otlp_stream(self, *args, **kwargs):
        yield ErrorStreamResp()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_otlp_stream)
    exp = OTLPExporter(endpoint="https://otel.example.com/v1/traces")
    span = Span(name="s", trace_id="1" * 32, span_id="2" * 16)
    span.finish()
    await exp._export_batch([span])
    assert len(otlp_yielded) == 2


# ---------------------------------------------------------------------------
# P3-4: IPv6 site-local/6to4/TEREDO, empty userinfo, OTLP scheme, archive path, JS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_4_ssrf_otlp_and_archive_containment(tmp_path):
    assert is_private_ip("fec0::1") is True
    assert is_private_ip("192.88.99.1") is True
    assert is_private_ip("2001:20::1") is True

    for bad_url in ("https://:@example.com/hook", "https://@example.com/hook"):
        with pytest.raises(ValueError):
            validate_target_url(bad_url)
        with pytest.raises(ValueError):
            await resolve_and_validate_target_url(bad_url)

    exp = OTLPExporter(endpoint="file:///etc/passwd")
    assert exp.endpoint is None

    with pytest.raises(ValueError):
        await export_events_to_jsonl([], "../../evil", str(tmp_path))


def test_p3_4_public_core_sanitize_next_path():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    js_path = Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "public-core.js"
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(js_path))}, 'utf8');
const sandbox = {{
  window: {{ location: {{ origin: 'https://deadhook.example' }}, addEventListener: () => {{}} }},
  document: {{ addEventListener: () => {{}}, querySelectorAll: () => [], getElementById: () => null }},
  URL: URL,
  console: console,
  requestAnimationFrame: () => {{}},
}};
sandbox.window.window = sandbox.window;
vm.runInNewContext(code, sandbox);
const fn = sandbox.window.DeadHookHud.sanitizeNextPath;
for (const bad of ['/%09/evil.com', '/%5cevil.com', '//evil.com', 'https://evil.com/x']) {{
  if (fn(bad, '/dashboard') !== '/dashboard') throw new Error('Failed to reject: ' + bad);
}}
if (fn('/events/evt_1?tab=2', '/dashboard') !== '/events/evt_1?tab=2') throw new Error('Rejected valid');
console.log('PUBLIC_JS_OK');
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "PUBLIC_JS_OK" in proc.stdout


# ---------------------------------------------------------------------------
# P3-6: ArchivalSweeper graceful wake, orphaned DNS exception, ws.send guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_6_archival_sweeper_wakes_promptly_and_dns_cancel_is_clean(monkeypatch):
    monkeypatch.setattr(settings, "RETENTION_SWEEPER_ENABLED", True)
    monkeypatch.setattr(settings, "RETENTION_SWEEPER_INTERVAL_SEC", 3600.0)

    sweeper = ArchivalSweeper()
    with patch("app.services.archival.execute_retention_sweep", AsyncMock(return_value=SimpleNamespace(total_deleted=0, total_archived=0, elapsed_ms=1.0))):
        with patch("app.services.archival.prune_payload_schema", AsyncMock(return_value=(0, 0))):
            with patch("app.services.archival.prune_expired_email_otps", AsyncMock(return_value=0)):
                await sweeper.start()
                await asyncio.sleep(0.05)
                await asyncio.wait_for(sweeper.stop(), timeout=1.0)
    assert sweeper.is_running is False
    assert sweeper._task is None

    # Cancelled caller on _resolve_public_ip must not leave unretrieved exception.
    async def failing_dns(*args, **kwargs):
        await asyncio.sleep(0.05)
        raise ValueError("dns failed")

    with patch("app.services.ssrf._do_resolve_public_ip", side_effect=failing_dns):
        t = asyncio.create_task(_resolve_public_ip("slow-fail.example.com", 443))
        await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await asyncio.sleep(0.06)
