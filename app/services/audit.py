"""Structured JSON Audit Logging Service (Track 28).

Provides immutable, structured JSON records for security-relevant actions:
- API key generation and revocation
- Endpoint creation, mutation, and deletion
- Outbound signing secret rotation
- Two-factor authentication (2FA) status changes
- Cold storage archive payload access

Guarantees:
1. Strict credential and secret redaction.
2. Single-line JSON format for log forwarders and SIEM systems.
3. Thread-safe, non-blocking file append and standard Python logging.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from app.config import settings
from app.services.redaction import redact_url_query

logger = logging.getLogger("deadhook.audit")

# Redaction patterns for security-sensitive fields
_SENSITIVE_FIELD_PATTERNS = {
    "key",
    "secret",
    "token",
    "password",
    "hash",
    "code",
    "totp",
    "backup_codes",
    "private_key",
    "authorization",
    "cookie",
    "credential",
    "bearer",
    "proxy_url",
    "egress_proxy",
}


class AuditEventType(str, Enum):
    """Enumeration of security audit event types."""
    API_KEY_CREATED = "api_key.created"
    API_KEY_REVOKED = "api_key.revoked"
    ENDPOINT_CREATED = "endpoint.created"
    ENDPOINT_UPDATED = "endpoint.updated"
    ENDPOINT_DELETED = "endpoint.deleted"
    DESTINATION_CREATED = "destination.created"
    DESTINATION_UPDATED = "destination.updated"
    DESTINATION_DELETED = "destination.deleted"
    SIGNING_SECRET_ROTATED = "endpoint.signing_secret_rotated"
    ENDPOINT_SECRETS_UPDATED = "endpoint.secrets_updated"
    SCHEMA_BASELINE_RESET = "endpoint.schema_baseline_reset"
    TWO_FACTOR_ENABLED = "auth.2fa_enabled"
    TWO_FACTOR_DISABLED = "auth.2fa_disabled"
    TWO_FACTOR_VERIFIED = "auth.2fa_verified"
    TWO_FACTOR_FAILED = "auth.2fa_failed"
    EMAIL_VERIFIED = "auth.email_verified"
    PASSWORD_RESET_REQUESTED = "auth.password_reset_requested"
    PASSWORD_RESET_COMPLETED = "auth.password_reset_completed"
    OAUTH_LINKED = "auth.oauth_linked"
    OAUTH_UNLINKED = "auth.oauth_unlinked"
    SESSIONS_REVOKED = "auth.sessions_revoked"
    ACCOUNT_DELETED = "auth.account_deleted"
    PAYLOAD_ARCHIVE_ACCESSED = "payload.archive_accessed"


def redact_sensitive_data(val: Any) -> Any:
    """Recursively redacts dictionary keys containing sensitive names.

    Redaction runs before every sink, so no logger or file can receive a
    secret. Keys that end in _prefix stay visible, because a key prefix helps
    support without exposing the key itself.
    """
    if isinstance(val, dict):
        redacted = {}
        for k, v in val.items():
            k_lower = str(k).lower()
            if k_lower.endswith("_prefix") or k_lower == "prefix":
                redacted[k] = redact_sensitive_data(v)
            elif any(p in k_lower for p in _SENSITIVE_FIELD_PATTERNS):
                redacted[k] = "[redacted]"
            elif (k_lower == "url" or k_lower.endswith("_url")) and isinstance(v, str):
                redacted[k] = redact_url_query(v)
            else:
                redacted[k] = redact_sensitive_data(v)
        return redacted
    if isinstance(val, (list, tuple)):
        return [redact_sensitive_data(item) for item in val]
    return val


@dataclass(slots=True, frozen=True)
class AuditRecord:
    """Immutable audit log record schema."""
    audit_id: str
    timestamp: str
    event_type: str
    actor: Dict[str, Optional[str]]
    resource: Dict[str, Optional[str]]
    status: str
    details: Dict[str, Any]

    def to_json(self) -> str:
        """Formats the record as a compact single-line JSON string."""
        return json.dumps(asdict(self), separators=(",", ":"), ensure_ascii=False)


def record_audit_event(
    event_type: AuditEventType | str,
    actor_user_id: Optional[str] = None,
    actor_email: Optional[str] = None,
    actor_ip: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    resource_name: Optional[str] = None,
    status: str = "success",
    details: Optional[Mapping[str, Any]] = None,
) -> AuditRecord:
    """Generates and writes an immutable structured audit log entry.
    
    Logs to the 'deadhook.audit' logger and appends to AUDIT_LOG_FILE if configured.
    Timestamps use UTC, so aggregation across server time zones stays ordered.
    """
    # Audit off: return a shell record so callers always receive an AuditRecord.
    if not settings.AUDIT_LOG_ENABLED:
        return AuditRecord(
            audit_id=f"aud_{secrets.token_hex(12)}",
            timestamp=datetime.now(timezone.utc).isoformat(),
            event_type=str(event_type),
            actor={},
            resource={},
            status=status,
            details={},
        )

    clean_details = redact_sensitive_data(dict(details or {}))
    event_str = event_type.value if isinstance(event_type, AuditEventType) else str(event_type)

    record = AuditRecord(
        audit_id=f"aud_{secrets.token_hex(12)}",
        timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        event_type=event_str,
        actor={
            "user_id": actor_user_id,
            "email": actor_email,
            "ip_address": actor_ip,
        },
        resource={
            "type": resource_type,
            "id": resource_id,
            "name": resource_name,
        },
        status=status,
        details=clean_details,
    )

    json_line = record.to_json()

    # Log to dedicated logger
    logger.info(json_line)

    # Append to dedicated audit file if configured. The write runs on one
    # background writer thread so file syscalls never block the event loop.
    # The append never raises; a broken audit sink must not fail the user
    # action that produced the record.
    if settings.AUDIT_LOG_FILE:
        _enqueue_audit_line(Path(settings.AUDIT_LOG_FILE), json_line)

    return record


# Single background writer for the audit file. The queue is bounded; a full
# queue drops the file copy and keeps the JSON log line already emitted.
_AUDIT_FILE_QUEUE_MAX = 1000
_audit_file_queue: "queue.Queue[tuple[Path, str]]" = queue.Queue(
    maxsize=_AUDIT_FILE_QUEUE_MAX
)
_audit_writer_started = False
_audit_writer_lock = threading.Lock()


def _write_audit_line(log_path: Path, json_line: str) -> None:
    """Append one audit line with owner-only permissions."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            str(log_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        with os.fdopen(fd, mode="a", encoding="utf-8") as f:
            f.write(json_line + "\n")
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass
    except Exception as exc:
        logger.error(f"Failed writing audit record to {log_path}: {exc}")


def _audit_file_writer() -> None:
    """Drain the audit file queue until the process exits."""
    while True:
        log_path, json_line = _audit_file_queue.get()
        try:
            _write_audit_line(log_path, json_line)
        finally:
            _audit_file_queue.task_done()


def _enqueue_audit_line(log_path: Path, json_line: str) -> None:
    """Queue one audit line for the background writer thread."""
    global _audit_writer_started
    if not _audit_writer_started:
        with _audit_writer_lock:
            if not _audit_writer_started:
                threading.Thread(
                    target=_audit_file_writer,
                    name="audit-file-writer",
                    daemon=True,
                ).start()
                _audit_writer_started = True
    try:
        _audit_file_queue.put_nowait((log_path, json_line))
    except queue.Full:
        logger.error("Audit file queue is full; dropping one audit file record.")


def flush_audit_file_queue(timeout: float = 2.0) -> bool:
    """Wait until the background writer drains the queue.

    Args:
        timeout: Seconds to wait.

    Returns:
        True when the queue drained within the timeout.
    """
    if not _audit_writer_started:
        return True
    deadline = time.monotonic() + timeout
    while not _audit_file_queue.empty():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True
