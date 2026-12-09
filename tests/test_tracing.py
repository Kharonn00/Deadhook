"""Unit and integration tests for Track 28 OpenTelemetry and W3C Tracing."""

import pytest
from app.services.tracing import (
    TraceContext,
    Span,
    generate_trace_id,
    generate_span_id,
    parse_traceparent,
    extract_or_generate_trace_context,
    create_child_trace_context,
    OTLPExporter,
)


def test_generate_trace_and_span_ids():
    """Verify trace IDs are 32 hex characters and span IDs are 16 hex characters."""
    tid = generate_trace_id()
    sid = generate_span_id()
    assert len(tid) == 32
    assert int(tid, 16) > 0
    assert len(sid) == 16
    assert int(sid, 16) > 0


def test_parse_valid_traceparent():
    """Verify valid W3C traceparent headers parse accurately."""
    raw = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = parse_traceparent(raw)
    assert ctx is not None
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.span_id == "00f067aa0ba902b7"
    assert ctx.sampled is True
    assert ctx.to_traceparent() == raw


def test_parse_invalid_traceparent():
    """Verify invalid traceparent formats return None."""
    assert parse_traceparent(None) is None
    assert parse_traceparent("") is None
    assert parse_traceparent("invalid-header") is None
    # Version ff is explicitly invalid in W3C spec
    assert parse_traceparent("ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") is None
    # All zeros are invalid
    assert parse_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01") is None
    assert parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01") is None
    # Short length
    assert parse_traceparent("00-4bf9-00f0-01") is None


def test_extract_or_generate_trace_context_existing():
    """Verify trace context extraction preserves inbound trace ID and creates a new span."""
    inbound_tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    headers = {"Traceparent": inbound_tp, "Tracestate": "congo=t61rcWkgMzE"}

    ctx, is_new = extract_or_generate_trace_context(headers)
    assert is_new is False
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.parent_id == "00f067aa0ba902b7"
    assert ctx.span_id != "00f067aa0ba902b7"
    assert ctx.sampled is True
    assert ctx.tracestate == "congo=t61rcWkgMzE"


def test_extract_or_generate_trace_context_missing():
    """Verify missing traceparent generates a new root trace context."""
    headers = {"content-type": "application/json"}
    ctx, is_new = extract_or_generate_trace_context(headers)
    assert is_new is True
    assert len(ctx.trace_id) == 32
    assert len(ctx.span_id) == 16
    assert ctx.parent_id is None
    assert ctx.sampled is True


def test_create_child_trace_context():
    """Verify child trace context generation keeps trace ID and sets parent span ID."""
    parent = TraceContext(
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="1111222233334444",
        parent_id=None,
        sampled=True,
    )
    child = create_child_trace_context(parent)
    assert child.trace_id == parent.trace_id
    assert child.parent_id == parent.span_id
    assert child.span_id != parent.span_id
    assert child.sampled == parent.sampled


def test_span_otlp_serialization():
    """Verify Span converts to valid OpenTelemetry OTLP JSON format."""
    span = Span(
        name="webhook.test",
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="1111222233334444",
        parent_span_id="0000111122223333",
        kind=2,
    )
    span.set_attribute("http.status_code", 200)
    span.set_attribute("http.method", "POST")
    span.set_attribute("is_retry", False)
    span.set_status("OK")
    span.finish()

    otlp = span.to_otlp_dict()
    assert otlp["name"] == "webhook.test"
    assert otlp["traceId"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert otlp["spanId"] == "1111222233334444"
    assert otlp["parentSpanId"] == "0000111122223333"
    assert otlp["status"]["code"] == 1  # OK
    assert int(otlp["endTimeUnixNano"]) >= int(otlp["startTimeUnixNano"])

    attrs = {item["key"]: item["value"] for item in otlp["attributes"]}
    assert attrs["http.status_code"] == {"intValue": "200"}
    assert attrs["http.method"] == {"stringValue": "POST"}
    assert attrs["is_retry"] == {"boolValue": False}


@pytest.mark.asyncio
async def test_otlp_exporter_batch_export(monkeypatch):
    """Verify OTLPExporter batches spans and sends them asynchronously."""
    from contextlib import asynccontextmanager

    sent_payloads = []

    class DummyResponse:
        status_code = 200

        async def aiter_bytes(self):
            yield b"OK"

    @asynccontextmanager
    async def fake_stream(self, method, url, headers=None, json=None):
        sent_payloads.append(json)
        yield DummyResponse()

    import httpx
    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)

    exporter = OTLPExporter(
        endpoint="http://localhost:4318/v1/traces",
        service_name="deadhook-test",
    )

    span = Span(
        name="test.span",
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="1111222233334444",
    )
    span.finish()

    await exporter._export_batch([span])

    assert len(sent_payloads) == 1
    exported = sent_payloads[0]
    resource_spans = exported["resourceSpans"]
    assert len(resource_spans) == 1
    svc_attr = resource_spans[0]["resource"]["attributes"][0]
    assert svc_attr["value"]["stringValue"] == "deadhook-test"
    spans = resource_spans[0]["scopeSpans"][0]["spans"]
    assert len(spans) == 1
    assert spans[0]["name"] == "test.span"
