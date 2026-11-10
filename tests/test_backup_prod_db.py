"""Unit tests for scripts/backup_prod_db.py (pure helpers, no network).

The DSN normalization mirrors the safety rules of the production schema
check: remote hosts only, credentials never reach printable output. The
FK-order helper must drop partition-FK clone edges and order parents
before children.
"""

import pytest
from graphlib import CycleError

from scripts.backup_prod_db import (
    base_tables_and_edges,
    dump_order,
    mask_dsn,
    normalize_dsn,
)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://u:p@localhost:5432/db",
        "postgresql://u:p@127.0.0.1:5432/db",
        "postgresql://u:p@[::1]:5432/db",
        "",
    ],
)
def test_normalize_dsn_refuses_local_hosts(dsn):
    with pytest.raises(ValueError):
        normalize_dsn(dsn)


def test_normalize_dsn_accepts_remote_and_rewrites_scheme():
    dsn = normalize_dsn('  "postgresql+asyncpg://u:p@db.example.com:5432/dh"  ')
    assert dsn == "postgresql://u:p@db.example.com:5432/dh"


def test_mask_dsn_hides_credentials():
    masked = mask_dsn("postgresql://u:s3cret@db.example.com:5432/dh")
    assert "s3cret" not in masked
    assert masked == "host=db.example.com db=dh"


def test_base_tables_and_edges_dedupes_and_drops_partition_clones():
    table_rows = [
        {"name": "webhook_events", "is_partition": False},
        {"name": "webhook_events_y2026m11", "is_partition": True},
        {"name": "delivery_attempts", "is_partition": False},
        {"name": "users", "is_partition": False},
        {"name": "alembic_version", "is_partition": False},
    ]
    fk_rows = [
        {"child": "delivery_attempts", "parent": "webhook_events"},
        # PostgreSQL writes one FK clone per partition; restore order only
        # needs the base-table edge.
        {"child": "delivery_attempts", "parent": "webhook_events_y2026m11"},
        {"child": "delivery_attempts", "parent": "webhook_events"},
    ]
    tables, edges = base_tables_and_edges(table_rows, fk_rows)
    assert "webhook_events_y2026m11" not in tables
    assert edges == [("delivery_attempts", "webhook_events")]


def test_dump_order_puts_parents_before_children():
    tables = ["delivery_attempts", "webhook_events", "users", "alembic_version"]
    order = dump_order(tables, [("delivery_attempts", "webhook_events")])
    assert order.index("webhook_events") < order.index("delivery_attempts")
    assert set(order) == set(tables)


def test_dump_order_raises_on_fk_cycle():
    with pytest.raises(CycleError):
        dump_order(["a", "b"], [("a", "b"), ("b", "a")])
