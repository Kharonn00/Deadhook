"""Create and delete PostgreSQL monthly partitions of the webhook event table.

Create range partitions ahead of time and delete expired partitions.
Return empty results without error when the database is SQLite.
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
    """Return True when the active database dialect is PostgreSQL."""
    bind = session.bind
    if bind is None:
        return False
    return bind.dialect.name == "postgresql"


def get_month_bounds(year: int, month: int) -> Tuple[datetime, datetime]:
    """Compute the UTC start and end timestamps of a calendar month.

    Args:
        year: Four-digit calendar year.
        month: Month number from 1 to 12.

    Returns:
        A tuple of the inclusive start and the exclusive end timestamp.
    """
    start_dt = datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc)
    if month == 12:
        end_dt = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    else:
        end_dt = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    return start_dt, end_dt


def get_partition_name(year: int, month: int) -> str:
    """Return the partition table name for a calendar month."""
    return f"webhook_events_y{year}m{month:02d}"


async def ensure_monthly_partitions(
    session: AsyncSession,
    months_ahead: Optional[int] = None,
) -> List[str]:
    """Create range partitions for the current and upcoming months.

    Args:
        session: Database session. Other dialects than PostgreSQL do nothing.
        months_ahead: Number of future months. Defaults to the setting value.

    Returns:
        The names of the partitions that exist after the call.
    """
    if not is_partitioning_supported(session):
        return []

    ahead = months_ahead if months_ahead is not None else settings.PARTITION_PRECREATE_MONTHS
    now = datetime.now(timezone.utc)
    ensured: List[str] = []

    year = now.year
    month = now.month

    # The session advisory lock stops concurrent processes from running
    # the same DDL at the same time.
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
                # A failed DDL statement aborts the PostgreSQL transaction.
                # Roll back before the next partition.
                await session.rollback()
                logger.error(f"Failed to create partition {partition_name}: {exc}")

            if month == 12:
                year += 1
                month = 1
            else:
                month += 1
    finally:
        try:
            await session.execute(text(f"SELECT pg_advisory_unlock({_PARTITION_ADVISORY_LOCK_KEY})"))
            in_tx = getattr(session, "in_transaction", None)
            if callable(in_tx) and in_tx():
                await session.commit()
        except Exception:
            logger.warning("Failed to release PostgreSQL partition advisory lock.", exc_info=True)
            try:
                await session.rollback()
                conn = await session.connection()
                await conn.invalidate()
            except Exception:
                pass

    return ensured


async def drop_expired_partitions(
    session: AsyncSession,
    retention_months: Optional[int] = None,
) -> List[str]:
    """Detach and delete partitions older than the retention limit.

    Args:
        session: Database session. Other dialects than PostgreSQL do nothing.
        retention_months: Months to keep. Defaults to the setting value.

    Returns:
        The names of the deleted partitions.
    """
    if not is_partitioning_supported(session):
        return []

    months = retention_months if retention_months is not None else settings.PARTITION_RETENTION_MONTHS
    now = datetime.now(timezone.utc)
    cutoff_dt = now - timedelta(days=months * 30)

    query = text(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' AND tablename LIKE 'webhook_events_y%m%';"
    )
    result = await session.execute(query)
    rows = result.fetchall()

    dropped: List[str] = []
    await session.execute(text(f"SELECT pg_advisory_lock({_PARTITION_ADVISORY_LOCK_KEY})"))
    try:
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
                    # Bound the wait for table locks on the shared parent table.
                    await session.execute(text("SET LOCAL lock_timeout = '5s'"))
                    # Lock the partition first, then re-check for active rows
                    # and delete attempts under the same lock. This keeps the
                    # lock order aligned with dispatch (webhook_events, then
                    # delivery_attempts) and closes the check-then-drop race.
                    await session.execute(
                        text(f"LOCK TABLE {tbl_name} IN ACCESS EXCLUSIVE MODE")
                    )
                    inflight_res = await session.execute(
                        text(
                            f"SELECT 1 FROM {tbl_name} "
                            "WHERE status IN ('pending', 'retrying') LIMIT 1;"
                        )
                    )
                    if inflight_res.scalar_one_or_none() is not None:
                        await session.rollback()
                        logger.warning(
                            f"Skipping drop of expired partition {tbl_name}: "
                            "active pending or retrying events remain."
                        )
                        continue

                    await session.execute(
                        text(
                            "DELETE FROM delivery_attempts "
                            "WHERE event_created_at >= :start_dt AND event_created_at < :end_dt"
                        ),
                        {"start_dt": start_dt, "end_dt": end_dt},
                    )
                    await session.execute(
                        text(f"ALTER TABLE webhook_events DETACH PARTITION {tbl_name};")
                    )
                    await session.execute(text(f"DROP TABLE IF EXISTS {tbl_name};"))
                    await session.commit()
                    dropped.append(tbl_name)
                    logger.info(f"Successfully dropped expired partition: {tbl_name}")
                except Exception as exc:
                    await session.rollback()
                    logger.error(f"Error dropping expired partition {tbl_name}: {exc}", exc_info=True)
    finally:
        try:
            await session.rollback()
            await session.execute(text(f"SELECT pg_advisory_unlock({_PARTITION_ADVISORY_LOCK_KEY})"))
            await session.rollback()
        except Exception:
            logger.warning("Failed to release PostgreSQL partition advisory lock.", exc_info=True)
            try:
                conn = await session.connection()
                await conn.invalidate()
            except Exception:
                pass

    return dropped


async def run_partition_maintenance(session: AsyncSession) -> Dict[str, Any]:
    """Create upcoming partitions and delete expired partitions.

    Args:
        session: Database session.

    Returns:
        A dict with the keys "supported", "ensured", and "dropped".
    """
    if not is_partitioning_supported(session):
        return {"supported": False, "ensured": [], "dropped": []}

    ensured = await ensure_monthly_partitions(session)
    dropped = await drop_expired_partitions(session)
    return {
        "supported": True,
        "ensured": ensured,
        "dropped": dropped,
    }
