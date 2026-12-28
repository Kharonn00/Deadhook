"""Unit tests for Track 28 Structured JSON Audit Logging."""

import json
from pathlib import Path
import pytest

from app.config import settings
from app.services.audit import (
    AuditEventType,
    AuditRecord,
    flush_audit_file_queue,
    record_audit_event,
    redact_sensitive_data,
)


def test_redact_sensitive_data():
    """Verify sensitive fields in nested payloads are strictly redacted."""
    raw = {
        "user_id": "usr_123",
        "api_key": "dh_live_secretkey123",
        "password": "SuperSecretPassword123!",
        "signing_secret": "whsec_abc123",
        "nested": {
            "token": "tok_456",
            "normal_field": "visible",
            "totp_code": "123456",
        },
        "list_items": [
            {"access_token": "secret_abc"},
            {"safe": "ok"},
        ],
    }

    cleaned = redact_sensitive_data(raw)
    assert cleaned["user_id"] == "usr_123"
    assert cleaned["api_key"] == "[redacted]"
    assert cleaned["password"] == "[redacted]"
    assert cleaned["signing_secret"] == "[redacted]"
    assert cleaned["nested"]["token"] == "[redacted]"
    assert cleaned["nested"]["totp_code"] == "[redacted]"
    assert cleaned["nested"]["normal_field"] == "visible"
    assert cleaned["list_items"][0]["access_token"] == "[redacted]"
    assert cleaned["list_items"][1]["safe"] == "ok"


def test_record_audit_event_structure():
    """Verify generated audit records have correct fields and valid single-line JSON format."""
    record = record_audit_event(
        event_type=AuditEventType.API_KEY_CREATED,
        actor_user_id="usr_01",
        actor_email="alice@example.com",
        actor_ip="192.168.1.10",
        resource_type="api_key",
        resource_id="key_01",
        resource_name="Production CI",
        status="success",
        details={"key_prefix": "dh_live_ab12", "secret_key": "raw_secret_value"},
    )

    assert isinstance(record, AuditRecord)
    assert record.audit_id.startswith("aud_")
    assert record.event_type == "api_key.created"
    assert record.actor["user_id"] == "usr_01"
    assert record.actor["email"] == "alice@example.com"
    assert record.actor["ip_address"] == "192.168.1.10"
    assert record.resource["type"] == "api_key"
    assert record.resource["id"] == "key_01"
    assert record.status == "success"

    # Redaction verification
    assert record.details["key_prefix"] == "dh_live_ab12"
    assert record.details["secret_key"] == "[redacted]"

    # Verify JSON serialization
    json_str = record.to_json()
    assert "\n" not in json_str
    parsed = json.loads(json_str)
    assert parsed["audit_id"] == record.audit_id
    assert parsed["event_type"] == "api_key.created"


def test_record_audit_event_file_write(tmp_path, monkeypatch):
    """Verify audit records write to AUDIT_LOG_FILE when configured."""
    log_file = tmp_path / "audit" / "security_audit.jsonl"
    monkeypatch.setattr(settings, "AUDIT_LOG_FILE", str(log_file))
    monkeypatch.setattr(settings, "AUDIT_LOG_ENABLED", True)

    record1 = record_audit_event(
        event_type=AuditEventType.ENDPOINT_CREATED,
        actor_user_id="usr_02",
        resource_type="endpoint",
        resource_id="ep_01",
        resource_name="Stripe Ingest",
    )

    record2 = record_audit_event(
        event_type=AuditEventType.TWO_FACTOR_ENABLED,
        actor_user_id="usr_02",
        resource_type="user",
        resource_id="usr_02",
        details={"method": "totp"},
    )

    # The file write runs on a background writer thread; drain before reading.
    assert flush_audit_file_queue(timeout=2.0) is True
    assert log_file.exists()
    lines = log_file.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 2

    entry1 = json.loads(lines[0])
    assert entry1["audit_id"] == record1.audit_id
    assert entry1["event_type"] == "endpoint.created"

    entry2 = json.loads(lines[1])
    assert entry2["audit_id"] == record2.audit_id
    assert entry2["event_type"] == "auth.2fa_enabled"


def test_audit_event_disabled(tmp_path, monkeypatch):
    """Verify disabled audit logging does not write to file."""
    log_file = tmp_path / "audit_disabled.jsonl"
    monkeypatch.setattr(settings, "AUDIT_LOG_FILE", str(log_file))
    monkeypatch.setattr(settings, "AUDIT_LOG_ENABLED", False)

    record = record_audit_event(
        event_type=AuditEventType.API_KEY_REVOKED,
        actor_user_id="usr_03",
        resource_id="key_02",
    )

    assert not log_file.exists()
    assert record.audit_id.startswith("aud_")
