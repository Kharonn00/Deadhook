"""OpenTelemetry and W3C Trace Context Distributed Tracing Service (Track 28).

This module implements:
1. W3C Trace Context parsing, validation, and generation (traceparent and tracestate).
2. Distributed span context propagation across ingest, queue, and outbound HTTP dispatch.
3. Lightweight, asynchronous OpenTelemetry Protocol (OTLP/HTTP JSON) span exporter.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# W3C Trace Context Regex: version (00) - trace_id (32 hex) - parent_id (16 hex) - trace_flags (2 hex)
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


@dataclass(slots=True, frozen=True)
class TraceContext:
    """Immutable representation of a W3C trace context."""
    trace_id: str
    span_id: str
    parent_id: Optional[str] = None
    sampled: bool = True
    tracestate: Optional[str] = None

    @property
    def trace_flags(self) -> str:
        """Returns 2-character hex trace flags."""
        return "01" if self.sampled else "00"

    def to_traceparent(self) -> str:
        """Formats the context into standard W3C traceparent string."""
        return f"00-{self.trace_id}-{self.span_id}-{self.trace_flags}"


def generate_trace_id() -> str:
    """Generates a random 128-bit trace ID (32 hex characters).
    
    Guarantees non-zero trace ID according to W3C specification.
    """
    while True:
        tid = secrets.token_hex(16)
        if tid != "0" * 32:
            return tid


def generate_span_id() -> str:
    """Generates a random 64-bit span ID (16 hex characters).
    
    Guarantees non-zero span ID according to W3C specification.
    """
    while True:
        sid = secrets.token_hex(8)
        if sid != "0" * 16:
            return sid


def parse_traceparent(header_val: Optional[str]) -> Optional[TraceContext]:
    """Parses and validates a W3C traceparent header value.
    
    Returns None if the header is missing, malformed, all zeros, or invalid.
    """
    if not header_val or not isinstance(header_val, str):
        return None

    cleaned = header_val.strip().lower()
    match = _TRACEPARENT_RE.match(cleaned)
    if not match:
        return None

    version, trace_id, parent_id, flags = match.groups()

    # Spec mandates: version ff is invalid; version 00 must be exactly 4 parts
    if version == "ff":
        return None

    # Disallow all-zero identifiers
    if trace_id == "0" * 32 or parent_id == "0" * 16:
        return None

    # Last bit indicates sampled
    sampled = (int(flags, 16) & 0x01) == 1

    return TraceContext(
        trace_id=trace_id,
        span_id=parent_id,
        parent_id=None,
        sampled=sampled,
    )


_MAX_TRACESTATE_LEN = 512


def _sanitize_tracestate(raw: Optional[str]) -> Optional[str]:
    """Keep printable ASCII tracestate bounded to <=512 chars; return None if empty."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = "".join(ch for ch in raw.strip() if 0x20 <= ord(ch) <= 0x7E)
    if not cleaned:
        return None
    return cleaned[:_MAX_TRACESTATE_LEN]


def extract_or_generate_trace_context(
    headers: Mapping[str, Any],
) -> Tuple[TraceContext, bool]:
    """Extracts valid W3C traceparent from headers or generates a new root trace context.
    
    Returns:
        (trace_context: TraceContext, is_new_root: bool)
    """
    raw_header = None
    tracestate = None
    for k, v in headers.items():
        k_lower = k.lower()
        if k_lower == "traceparent":
            raw_header = str(v)
        elif k_lower == "tracestate":
            tracestate = str(v)

    parsed = parse_traceparent(raw_header)
    if parsed:
        new_span_id = generate_span_id()
        ctx = TraceContext(
            trace_id=parsed.trace_id,
            span_id=new_span_id,
            parent_id=parsed.span_id,
            sampled=parsed.sampled,
            tracestate=_sanitize_tracestate(tracestate),
        )
        return ctx, False

    root_ctx = TraceContext(
        trace_id=generate_trace_id(),
        span_id=generate_span_id(),
        parent_id=None,
        sampled=True,
        tracestate=None,
    )
    return root_ctx, True


def create_child_trace_context(parent_ctx: TraceContext) -> TraceContext:
    """Creates a child trace context preserving trace_id and flags with a new span ID."""
    return TraceContext(
        trace_id=parent_ctx.trace_id,
        span_id=generate_span_id(),
        parent_id=parent_ctx.span_id,
        sampled=parent_ctx.sampled,
        tracestate=parent_ctx.tracestate,
    )


@dataclass
class Span:
    """In-memory representation of an OpenTelemetry trace span."""
    name: str
    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    kind: int = 1  # 1 = INTERNAL, 2 = SERVER, 3 = CLIENT, 4 = PRODUCER, 5 = CONSUMER
    start_time_ns: int = field(default_factory=lambda: time.time_ns())
    end_time_ns: Optional[int] = None
    status_code: str = "UNSET"  # "UNSET", "OK", "ERROR"
    status_message: Optional[str] = None
    attributes: Dict[str, Any] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)

    def set_attribute(self, key: str, value: Any) -> None:
        """Sets a span attribute."""
        self.attributes[key] = value

    def set_status(self, code: str, message: Optional[str] = None) -> None:
        """Sets the span status."""
        self.status_code = code
        if message:
            self.status_message = message

    def finish(self, end_time_ns: Optional[int] = None) -> None:
        """Marks the span as completed."""
        if self.end_time_ns is None:
            self.end_time_ns = end_time_ns or time.time_ns()

    def to_otlp_dict(self) -> Dict[str, Any]:
        """Converts the span to standard OpenTelemetry OTLP/HTTP JSON format."""
        status_code_map = {"UNSET": 0, "OK": 1, "ERROR": 2}

        otlp_attrs = []
        for k, v in self.attributes.items():
            attr_val: Dict[str, Any] = {}
            if isinstance(v, bool):
                attr_val = {"boolValue": v}
            elif isinstance(v, int):
                attr_val = {"intValue": str(v)}
            elif isinstance(v, float):
                attr_val = {"doubleValue": v}
            elif isinstance(v, (list, tuple)):
                attr_val = {"arrayValue": {"values": [{"stringValue": str(item)} for item in v]}}
            else:
                attr_val = {"stringValue": str(v)}
            otlp_attrs.append({"key": k, "value": attr_val})

        span_dict: Dict[str, Any] = {
            "traceId": self.trace_id,
            "spanId": self.span_id,
            "name": self.name,
            "kind": self.kind,
            "startTimeUnixNano": str(self.start_time_ns),
            "endTimeUnixNano": str(self.end_time_ns or self.start_time_ns),
            "attributes": otlp_attrs,
            "status": {
                "code": status_code_map.get(self.status_code, 0),
            },
        }
        if self.parent_span_id:
            span_dict["parentSpanId"] = self.parent_span_id
        if self.status_message:
            span_dict["status"]["message"] = self.status_message

        return span_dict


class OTLPExporter:
    """Asynchronous, non-blocking OpenTelemetry Protocol (OTLP/HTTP JSON) span exporter."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        service_name: str = "deadhook",
        headers_str: Optional[str] = None,
        max_queue_size: int = 1000,
        batch_size: int = 50,
        flush_interval_sec: float = 2.0,
    ):
        self.endpoint = endpoint or settings.OTEL_EXPORTER_OTLP_ENDPOINT
        self.service_name = service_name or settings.OTEL_SERVICE_NAME
        self.batch_size = batch_size
        self.flush_interval_sec = flush_interval_sec
        self._max_queue_size = max_queue_size
        self._queue: Optional[asyncio.Queue[Span]] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._headers: Dict[str, str] = {"Content-Type": "application/json"}

        raw_headers = headers_str or settings.OTEL_EXPORTER_OTLP_HEADERS
        if raw_headers:
            for pair in raw_headers.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    self._headers[k.strip()] = v.strip()

    def _ensure_queue(self) -> asyncio.Queue[Span]:
        """Lazy queue initialization bound to current event loop."""
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        return self._queue

    def record_span(self, span: Span) -> None:
        """Enqueues a completed span without blocking.
        
        If the queue is full, the oldest span is discarded to prevent latency or memory starvation.
        """
        if not settings.OTEL_ENABLED or not self.endpoint:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        queue = self._ensure_queue()
        try:
            queue.put_nowait(span)
        except asyncio.QueueFull:
            try:
                _ = queue.get_nowait()
                queue.task_done()
            except (asyncio.QueueEmpty, ValueError):
                pass
            try:
                queue.put_nowait(span)
            except asyncio.QueueFull:
                pass

        if self._worker_task is None or self._worker_task.done():
            self._worker_task = loop.create_task(self._drain_loop())

    async def _drain_loop(self) -> None:
        """Periodic background task draining and exporting queued spans."""
        while settings.OTEL_ENABLED and self.endpoint:
            spans_batch: List[Span] = []
            queue = self._ensure_queue()

            try:
                item = await asyncio.wait_for(queue.get(), timeout=self.flush_interval_sec)
                spans_batch.append(item)
                queue.task_done()

                while len(spans_batch) < self.batch_size:
                    try:
                        next_item = queue.get_nowait()
                        spans_batch.append(next_item)
                        queue.task_done()
                    except asyncio.QueueEmpty:
                        break
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break

            if spans_batch:
                await self._export_batch(spans_batch)

    async def _export_batch(self, spans: List[Span]) -> None:
        """Sends an OTLP/HTTP JSON payload to the collector."""
        if not self.endpoint:
            return

        payload = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {
                                "key": "service.name",
                                "value": {"stringValue": self.service_name},
                            }
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "deadhook", "version": "1.0.0"},
                            "spans": [span.to_otlp_dict() for span in spans],
                        }
                    ],
                }
            ]
        }

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.post(
                    self.endpoint,
                    headers=self._headers,
                    json=payload,
                )
                if res.status_code >= 400:
                    logger.warning(
                        f"OTLP span export failed with HTTP {res.status_code}: {res.text[:200]}"
                    )
        except Exception as exc:
            logger.debug(f"OTLP span export exception: {exc}")


# Global singleton exporter instance
otlp_exporter = OTLPExporter()
