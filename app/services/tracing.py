"""Create W3C trace contexts and export OpenTelemetry spans.

This module does three tasks:
- Parse and create W3C ``traceparent`` and ``tracestate`` values.
- Carry span context across receive, queue, and outbound HTTP send steps.
- Export spans to an OTLP/HTTP JSON collector without blocking requests.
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
from urllib.parse import urlparse

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# W3C format: version (2 hex), trace_id (32 hex), parent_id (16 hex), flags (2 hex).
_TRACEPARENT_RE = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)


@dataclass(slots=True, frozen=True)
class TraceContext:
    """Hold an immutable W3C trace context."""

    trace_id: str
    span_id: str
    parent_id: Optional[str] = None
    sampled: bool = True
    tracestate: Optional[str] = None

    @property
    def trace_flags(self) -> str:
        """Return the trace flags as two hex characters."""
        return "01" if self.sampled else "00"

    def to_traceparent(self) -> str:
        """Return the context as a W3C ``traceparent`` string."""
        return f"00-{self.trace_id}-{self.span_id}-{self.trace_flags}"


def generate_trace_id() -> str:
    """Create a random 128-bit trace ID as 32 hex characters.

    The W3C specification rejects an all-zero trace ID, so the loop retries.
    """
    while True:
        tid = secrets.token_hex(16)
        if tid != "0" * 32:
            return tid


def generate_span_id() -> str:
    """Create a random 64-bit span ID as 16 hex characters.

    The W3C specification rejects an all-zero span ID, so the loop retries.
    """
    while True:
        sid = secrets.token_hex(8)
        if sid != "0" * 16:
            return sid


def parse_traceparent(header_val: Optional[str]) -> Optional[TraceContext]:
    """Parse and verify a W3C ``traceparent`` header value.

    Args:
        header_val: The raw header value, or None.

    Returns:
        A TraceContext, or None if the value is missing, malformed, or all zeros.
    """
    if not header_val or not isinstance(header_val, str):
        return None

    cleaned = header_val.strip().lower()
    match = _TRACEPARENT_RE.match(cleaned)
    if not match:
        return None

    version, trace_id, parent_id, flags = match.groups()

    # The specification reserves version "ff" as invalid.
    if version == "ff":
        return None

    # The specification rejects all-zero identifiers.
    if trace_id == "0" * 32 or parent_id == "0" * 16:
        return None

    # The lowest flag bit marks a sampled trace.
    sampled = (int(flags, 16) & 0x01) == 1

    return TraceContext(
        trace_id=trace_id,
        span_id=parent_id,
        parent_id=None,
        sampled=sampled,
    )


_MAX_TRACESTATE_LEN = 512


def _sanitize_tracestate(raw: Optional[str]) -> Optional[str]:
    """Keep printable ASCII characters and limit the value to 512 characters.

    Returns:
        The cleaned value, or None if nothing remains.
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = "".join(ch for ch in raw.strip() if 0x20 <= ord(ch) <= 0x7E)
    if not cleaned:
        return None
    return cleaned[:_MAX_TRACESTATE_LEN]


def extract_or_generate_trace_context(
    headers: Mapping[str, Any],
) -> Tuple[TraceContext, bool]:
    """Read a valid ``traceparent`` from headers, or create a new root context.

    Args:
        headers: The request headers.

    Returns:
        A tuple of the trace context and a flag. The flag is True for a new root.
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
    """Create a child context with the parent trace ID, flags, and a new span ID."""
    return TraceContext(
        trace_id=parent_ctx.trace_id,
        span_id=generate_span_id(),
        parent_id=parent_ctx.span_id,
        sampled=parent_ctx.sampled,
        tracestate=parent_ctx.tracestate,
    )


@dataclass
class Span:
    """Hold an in-memory OpenTelemetry trace span."""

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
        """Set one span attribute."""
        self.attributes[key] = value

    def set_status(self, code: str, message: Optional[str] = None) -> None:
        """Set the span status code and the optional message."""
        self.status_code = code
        if message:
            self.status_message = message

    def finish(self, end_time_ns: Optional[int] = None) -> None:
        """Mark the span as complete. Later calls do not change the end time."""
        if self.end_time_ns is None:
            self.end_time_ns = end_time_ns or time.time_ns()

    def to_otlp_dict(self) -> Dict[str, Any]:
        """Return the span in OTLP/HTTP JSON format."""
        status_code_map = {"UNSET": 0, "OK": 1, "ERROR": 2}

        otlp_attrs = []
        for k, v in self.attributes.items():
            attr_val: Dict[str, Any] = {}
            # Test bool first: bool is a subclass of int in Python.
            if isinstance(v, bool):
                attr_val = {"boolValue": v}
            elif isinstance(v, int):
                attr_val = {"intValue": str(v)}
            elif isinstance(v, float):
                attr_val = {"doubleValue": v}
            elif isinstance(v, (list, tuple)):
                attr_val = {
                    "arrayValue": {"values": [{"stringValue": str(item)} for item in v]}
                }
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


def _validate_otlp_endpoint(raw: Optional[str]) -> Optional[str]:
    """Return stripped OTLP endpoint if it uses HTTP(S) with a valid netloc."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        logger.warning("Ignoring invalid OTEL_EXPORTER_OTLP_ENDPOINT scheme or host.")
        return None
    return cleaned


class OTLPExporter:
    """Export spans to an OTLP/HTTP JSON collector in a background task.

    The exporter never blocks the caller. It queues spans and sends them in batches.
    """

    def __init__(
        self,
        endpoint: Optional[str] = None,
        service_name: str = "deadhook",
        headers_str: Optional[str] = None,
        max_queue_size: int = 1000,
        batch_size: int = 50,
        flush_interval_sec: float = 2.0,
    ):
        self.endpoint = _validate_otlp_endpoint(
            endpoint if endpoint is not None else settings.OTEL_EXPORTER_OTLP_ENDPOINT
        )
        self.service_name = service_name or settings.OTEL_SERVICE_NAME
        self.batch_size = batch_size
        self.flush_interval_sec = flush_interval_sec
        self._max_queue_size = max_queue_size
        self._queue: Optional[asyncio.Queue[Span]] = None
        self._queue_loop_id: Optional[int] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._headers: Dict[str, str] = {"Content-Type": "application/json"}

        raw_headers = headers_str or settings.OTEL_EXPORTER_OTLP_HEADERS
        if raw_headers:
            for pair in raw_headers.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    self._headers[k.strip()] = v.strip()

    def _ensure_queue(self) -> asyncio.Queue[Span]:
        """Create the queue on first use so it binds to the running event loop."""
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = None
        if self._queue is None or (loop_id is not None and self._queue_loop_id != loop_id):
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
            self._queue_loop_id = loop_id
        return self._queue

    async def stop(self, timeout: float = 3.0) -> None:
        """Flush any queued spans and cancel the background exporter task."""
        task = self._worker_task
        self._worker_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        if self._queue is not None and not self._queue.empty():
            remaining: List[Span] = []
            while not self._queue.empty() and len(remaining) < self.batch_size:
                try:
                    remaining.append(self._queue.get_nowait())
                    self._queue.task_done()
                except (asyncio.QueueEmpty, ValueError):
                    break
            if remaining:
                try:
                    await asyncio.wait_for(self._export_batch(remaining), timeout=timeout)
                except Exception:
                    pass

    def record_span(self, span: Span) -> None:
        """Queue a finished span without blocking.

        If the queue is full, delete the oldest span. This keeps latency and
        memory use bounded.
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
        """Read queued spans in batches and export them until OTEL is disabled."""
        while settings.OTEL_ENABLED and self.endpoint:
            spans_batch: List[Span] = []
            queue = self._ensure_queue()

            try:
                item = await asyncio.wait_for(
                    queue.get(), timeout=self.flush_interval_sec
                )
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
        """Send one OTLP/HTTP JSON payload to the collector.

        Export errors are logged and never raised. Tracing must not break delivery.
        """
        validated_endpoint = _validate_otlp_endpoint(self.endpoint)
        if not validated_endpoint:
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
            from app.services.http_pool import get_saas_http_client

            async with get_saas_http_client(
                "tracing",
                timeout=5.0,
                follow_redirects=False,
            ) as client:
                async with client.stream(
                    "POST",
                    validated_endpoint,
                    headers=self._headers,
                    json=payload,
                ) as res:
                    if res.status_code >= 400:
                        chunks: List[bytes] = []
                        read_bytes = 0
                        async for chunk in res.aiter_bytes():
                            if read_bytes >= 4096:
                                break
                            remaining = 4096 - read_bytes
                            part = chunk[:remaining]
                            chunks.append(part)
                            read_bytes += len(part)
                            if read_bytes >= 4096:
                                break
                        err_preview = b"".join(chunks).decode("utf-8", errors="replace")[:200]
                        logger.warning(
                            f"OTLP span export failed with HTTP {res.status_code}: "
                            f"{err_preview}"
                        )
        except Exception as exc:
            logger.debug(f"OTLP span export exception: {exc}")


# Global singleton exporter instance.
otlp_exporter = OTLPExporter()
