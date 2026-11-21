"""PostgreSQL table partitioning service for high-volume webhook events.

Provides monthly range partition creation and automated cleanup of expired partitions.
Falls back safely to a no-op when running on SQLite.
"""
from datetime import datetime, timezone, timedelta
import logging
import re
from typing import List, Tuple, Dict, Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings

logger = logging.getLogger(__name__)

PARTITION_NAME_PATTERN = re.compile(r"^webhook_events_y(\d{4})m(\d{2})$")
_PARTITION_ADVISORY_LOCK_KEY = 421087349102348102


def is_partitioning_supported(session: AsyncSession) -> bool:
    """Returns True if the active database dialect is PostgreSQL."""
    bind = session.bind
    if bind is None:
        return False
    return bind.dialect.name == "postgresql"


def get_month_bounds(year: int, month: int) -> Tuple[datetime, datetime]:
    """Calculates UTC start (inclusive) and end (exclusive) timestamps for a given calendar month."""
    start_dt = datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc)
    if month == 12:
        end_dt = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    else:
        end_dt = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    return start_dt, end_dt


def get_partition_name(year: int, month: int) -> str:
    """Returns the standardized partition table name for a month."""
    return f"webhook_events_y{year}m{month:02d}"


async def ensure_monthly_partitions(
    session: AsyncSession,
    months_ahead: Optional[int] = None,
) -> List[str]:
    """Pre-creates range partitions for current and upcoming months in PostgreSQL.

    Returns a list of partition names ensured.
    """
    if not is_partitioning_supported(session):
        return []

    ahead = months_ahead if months_ahead is not None else settings.PARTITION_PRECREATE_MONTHS
    now = datetime.now(timezone.utc)
    ensured: List[str] = []

    year = now.year
    month = now.month

    await session.execute(text(f"SELECT pg_advisory_lock({_PARTITION_ADVISORY_LOCK_KEY})"))
    try:
        for _ in range(ahead + 1):
            partition_name = get_partition_name(year, month)
            start_dt, end_dt = get_month_bounds(year, month)
            start_iso = start_dt.isoformat()
            end_iso = end_dt.isoformat()

            ddl = (
                f"CREATE TABLE IF NOT EXISTS {partition_name} "
                f"PARTITION OF webhook_events "
                f"FOR VALUES FROM ('{start_iso}') TO ('{end_iso}');"
            )
            try:
                await session.execute(text(ddl))
                await session.commit()
                ensured.append(partition_name)
            except Exception as exc:
                # A failed DDL statement aborts the PostgreSQL transaction, so
                # roll back before the next partition is attempted.
                await session.rollback()
                logger.error(f"Failed to create partition {partition_name}: {exc}")

            # Advance to next month
            if month == 12:
                year += 1
                month = 1
            else:
                month += 1
    finally:
        try:
            await session.execute(text(f"SELECT pg_advisory_unlock({_PARTITION_ADVISORY_LOCK_KEY})"))
        except Exception:
            logger.warning("Failed to release PostgreSQL partition advisory lock.", exc_info=True)

    return ensured


async def drop_expired_partitions(
    session: AsyncSession,
    retention_months: Optional[int] = None,
) -> List[str]:
    """Detaches and drops partitions older than the maximum retention horizon in PostgreSQL.

    Returns a list of dropped partition names.
    """
    if not is_partitioning_supported(session):
        return []

    months = retention_months if retention_months is not None else settings.PARTITION_RETENTION_MONTHS
    now = datetime.now(timezone.utc)
    cutoff_dt = now - timedelta(days=months * 30)

    # Query all partition tables matching the naming pattern
    query = text(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' AND tablename LIKE 'webhook_events_y%m%';"
    )
    result = await session.execute(query)
    rows = result.fetchall()

    dropped: List[str] = []
    for (tbl_name,) in rows:
        match = PARTITION_NAME_PATTERN.match(tbl_name)
        if not match:
            continue

        year = int(match.group(1))
        month = int(match.group(2))
        start_dt, end_dt = get_month_bounds(year, month)

        if end_dt < cutoff_dt:
            logger.info(f"Partition {tbl_name} is older than retention cutoff ({cutoff_dt.isoformat()}). Purging.")
            try:
                # 1. Delete matching delivery attempts bounded to this partition's month
                await session.execute(
                    text(
                        "DELETE FROM delivery_attempts "
                        "WHERE event_created_at >= :start_dt AND event_created_at < :end_dt"
                    ),
                    {"start_dt": start_dt, "end_dt": end_dt},
                )
                # 2. Detach partition
                await session.execute(
                    text(f"ALTER TABLE webhook_events DETACH PARTITION {tbl_name};")
                )
                # 3. Drop table
                await session.execute(text(f"DROP TABLE IF EXISTS {tbl_name};"))
                await session.commit()
                dropped.append(tbl_name)
                logger.info(f"Successfully dropped expired partition: {tbl_name}")
            except Exception as exc:
                await session.rollback()
                logger.error(f"Error dropping expired partition {tbl_name}: {exc}", exc_info=True)

    return dropped


async def run_partition_maintenance(session: AsyncSession) -> Dict[str, Any]:
    """Executes full partition maintenance (pre-creation and cleanup)."""
    if not is_partitioning_supported(session):
        return {"supported": False, "ensured": [], "dropped": []}

    ensured = await ensure_monthly_partitions(session)
    dropped = await drop_expired_partitions(session)
    return {
        "supported": True,
        "ensured": ensured,
        "dropped": dropped,
    }
