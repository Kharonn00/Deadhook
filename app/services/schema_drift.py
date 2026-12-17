"""Payload schema drift detection service.

Analyzes structural changes in webhook payloads over time.
Identifies added fields, removed fields, re-added fields, and data type changes.

The retry worker calls this module after a claim transaction marks a batch.
The analysis compares each webhook payload against the schema baseline of the
endpoint. This module does not commit and does not send alerts. The caller
commits the rows and delivers the drifts to the alert webhook.
"""

import logging
from datetime import timedelta
from typing import Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    PayloadSchemaField,
    PayloadSchemaDrift,
    WebhookEvent,
    utcnow,
)
from app.services.schema_extractor import extract_payload_schema

logger = logging.getLogger(__name__)


def _types_to_str(types: set[str]) -> str:
    """Serializes a set of type names to a sorted comma-separated string."""
    return ",".join(sorted(types))


def _str_to_types(raw: str | None) -> set[str]:
    """Deserializes a comma-separated type string to a set, dropping empty values."""
    if not raw:
        return set()
    return {t.strip() for t in raw.split(",") if t.strip()}


async def analyze_event_schema(
    session: AsyncSession,
    event: WebhookEvent,
    pre_extracted: Optional[dict[str, set[str]]] = None,
) -> list[PayloadSchemaDrift]:
    """Analyzes an event payload against the stored endpoint schema baseline.

    Identifies structural drifts: field_added, field_removed, field_readded, type_changed.
    Does not commit or notify; returns the newly created drift rows.

    The add and drop thresholds suppress noise from one-off fields and from
    sparse payloads. The cooldown window suppresses a repeat drift for the
    same field and change type.

    Args:
        session: Open database session.
        event: Claimed webhook event row.
        pre_extracted: Path-to-types mapping produced by a lock-free parse
            pass. When omitted, the payload is extracted inline.
    """
    now = utcnow()

    # 1. Load all stored fields for this endpoint
    stmt = select(PayloadSchemaField).where(
        PayloadSchemaField.endpoint_id == event.endpoint_id
    )
    res = await session.execute(stmt)
    existing_fields: dict[str, PayloadSchemaField] = {
        f.field_path: f for f in res.scalars().all()
    }

    # 2. Extract fields from current payload
    # Prefer the caller's pre-extracted schema: the expensive decrypt and
    # JSON parse already ran outside this transaction and outside the
    # endpoint row lock.
    extracted = (
        pre_extracted
        if pre_extracted is not None
        else extract_payload_schema(
            event.decrypted_payload,
            event.content_type,
            max_fields=settings.SCHEMA_DRIFT_MAX_FIELDS,
            max_depth=settings.SCHEMA_DRIFT_MAX_DEPTH,
            max_payload_bytes=settings.SCHEMA_DRIFT_MAX_PAYLOAD_BYTES,
        )
    )

    # 3. Unsupported or invalid payload
    if extracted is None:
        return []

    max_total_fields = max(
        1,
        int(getattr(settings, "SCHEMA_DRIFT_MAX_TOTAL_FIELDS", 2000) or 2000),
    )

    # 4. Empty baseline: initialize schema fields
    # The first webhook payload defines the baseline and produces no drifts.
    if not existing_fields:
        inserted = 0
        skipped_baseline = 0
        for path, types_set in extracted.items():
            if inserted >= max_total_fields:
                skipped_baseline += 1
                continue
            new_field = PayloadSchemaField(
                endpoint_id=event.endpoint_id,
                field_path=path,
                types=_types_to_str(types_set),
                is_baseline=True,
                first_seen=now,
                last_seen=now,
                seen_count=1,
                missing_streak=0,
                is_active=True,
            )
            session.add(new_field)
            inserted += 1
        if skipped_baseline:
            logger.warning(
                "Endpoint %s reached SCHEMA_DRIFT_MAX_TOTAL_FIELDS (%d) during baseline init; "
                "skipped %d new field(s).",
                event.endpoint_id,
                max_total_fields,
                skipped_baseline,
            )
        return []

    # 5. Query recent drifts for cooldown filtering
    # The set blocks a second drift row for the same field and change type
    # inside the cooldown window. This protects the alert webhook from spam.
    cooldown_cutoff = now - timedelta(seconds=settings.SCHEMA_DRIFT_COOLDOWN_SEC)
    drift_stmt = select(PayloadSchemaDrift.field_path, PayloadSchemaDrift.change_type).where(
        PayloadSchemaDrift.endpoint_id == event.endpoint_id,
        PayloadSchemaDrift.detected_at >= cooldown_cutoff,
    )
    drift_res = await session.execute(drift_stmt)
    recent_drifts = {(row[0], row[1]) for row in drift_res.all()}

    new_drifts: list[PayloadSchemaDrift] = []

    def _record_drift(
        change_type: str,
        field_path: str,
        previous_types: Optional[str],
        current_types: Optional[str],
    ) -> None:
        key = (field_path, change_type)
        if key in recent_drifts:
            return
        recent_drifts.add(key)
        drift = PayloadSchemaDrift(
            endpoint_id=event.endpoint_id,
            event_id=event.id,
            change_type=change_type,
            field_path=field_path,
            previous_types=previous_types,
            current_types=current_types,
            detected_at=now,
            notified_at=None,
        )
        session.add(drift)
        new_drifts.append(drift)

    # 6. Process current payload paths
    skipped_new_fields = 0
    for path, current_types_set in extracted.items():
        if path not in existing_fields:
            if len(existing_fields) >= max_total_fields:
                skipped_new_fields += 1
                continue
            # New path observed
            new_field = PayloadSchemaField(
                endpoint_id=event.endpoint_id,
                field_path=path,
                types=_types_to_str(current_types_set),
                is_baseline=False,
                first_seen=now,
                last_seen=now,
                seen_count=1,
                missing_streak=0,
                is_active=True,
            )
            session.add(new_field)
            existing_fields[path] = new_field
            if settings.SCHEMA_DRIFT_ADD_THRESHOLD <= 1:
                _record_drift(
                    change_type="field_added",
                    field_path=path,
                    previous_types=None,
                    current_types=_types_to_str(current_types_set),
                )
        else:
            field = existing_fields[path]
            field.seen_count += 1
            field.last_seen = now
            field.missing_streak = 0

            # Check if reactivated
            if not field.is_active:
                field.is_active = True
                _record_drift(
                    change_type="field_readded",
                    field_path=path,
                    previous_types=field.types,
                    current_types=_types_to_str(current_types_set),
                )

            # Check for type additions
            # The types column stores a type-name set, never a value.
            # The set grows slowly, so the row stays small.
            stored_types_set = _str_to_types(field.types)
            new_types = current_types_set - stored_types_set
            if new_types:
                prev_types_str = _types_to_str(stored_types_set)
                field.types = _types_to_str(stored_types_set | current_types_set)
                _record_drift(
                    change_type="type_changed",
                    field_path=path,
                    previous_types=prev_types_str,
                    current_types=_types_to_str(current_types_set),
                )

            # Check if field reached addition threshold
            if (
                not field.is_baseline
                and field.seen_count == settings.SCHEMA_DRIFT_ADD_THRESHOLD
            ):
                _record_drift(
                    change_type="field_added",
                    field_path=path,
                    previous_types=None,
                    current_types=_types_to_str(current_types_set),
                )

    if skipped_new_fields:
        logger.warning(
            "Endpoint %s reached SCHEMA_DRIFT_MAX_TOTAL_FIELDS (%d); "
            "skipped inserting %d new field(s).",
            event.endpoint_id,
            max_total_fields,
            skipped_new_fields,
        )

    # 7. Process missing fields
    # A field stays active until the missing streak passes the drop threshold.
    # This delay stops false removals from sparse webhook payloads.
    for path, field in existing_fields.items():
        if path not in extracted:
            if not field.is_active:
                continue
            field.missing_streak += 1
            if field.missing_streak >= settings.SCHEMA_DRIFT_DROP_THRESHOLD:
                field.is_active = False
                if field.seen_count >= settings.SCHEMA_DRIFT_DROP_MIN_SEEN:
                    _record_drift(
                        change_type="field_removed",
                        field_path=path,
                        previous_types=field.types,
                        current_types=None,
                    )

    return new_drifts
