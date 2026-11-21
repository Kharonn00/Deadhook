"""Schema-drift smoke test.

``Base.metadata.create_all()`` creates missing tables only. It never adds a
column to an existing table. A database that was created once, then outlived
a model change, therefore looks healthy but lacks the new columns. The
development database failed exactly this way: ``delivery_attempts`` had no
``event_created_at`` column because migration 0012 was never applied.

This test builds a second database from the migration chain and compares that
result to the current model metadata. A model column with no matching
migration fails the test.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database import Base
import app.models  # noqa: F401  (registers every model on Base.metadata)

ROOT = Path(__file__).resolve().parents[1]


def _alembic_config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory) -> Path:
    """Run the full migration chain against a temporary SQLite database."""
    db_path = tmp_path_factory.mktemp("schema_drift") / "migrated.db"
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    env = {**os.environ, "DEBUG": "true", "DATABASE_URL": url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(
            "alembic upgrade head failed against a fresh database:\n"
            + (result.stdout or "")
            + (result.stderr or "")
        )
    return db_path


@pytest.fixture(scope="module")
def migrated_inspector(migrated_db):
    engine = sa.create_engine(f"sqlite:///{migrated_db.as_posix()}")
    try:
        yield sa.inspect(engine)
    finally:
        engine.dispose()


def test_migration_chain_reaches_head(migrated_db) -> None:
    """The database revision must equal the newest migration script."""
    head = ScriptDirectory.from_config(_alembic_config()).get_current_head()
    assert head is not None, "No alembic head revision found."

    engine = sa.create_engine(f"sqlite:///{migrated_db.as_posix()}")
    try:
        with engine.connect() as conn:
            current = conn.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
    finally:
        engine.dispose()

    assert current == head, (
        f"Database is at revision {current!r}, but the newest migration is "
        f"{head!r}. Run 'alembic upgrade head'."
    )


def test_revision_ids_fit_alembic_version_column() -> None:
    """Alembic stores revision IDs in VARCHAR(32). PostgreSQL enforces the limit.

    SQLite ignores VARCHAR length, so a long revision passes the SQLite chain
    and fails only on the production database. Keep every revision ID short.
    """
    too_long: list[tuple[str, str, int]] = []
    for path in sorted((ROOT / "alembic" / "versions").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        match = re.search(
            r"^revision(?:\s*:\s*str)?\s*=\s*[\"']([^\"']+)[\"']",
            text,
            re.MULTILINE,
        )
        assert match, f"No revision ID in {path.name}"
        revision = match.group(1)
        if len(revision) > 32:
            too_long.append((path.name, revision, len(revision)))

    assert not too_long, (
        "Revision IDs exceed alembic_version.version_num VARCHAR(32); "
        f"PostgreSQL rejects them: {too_long}"
    )


def test_migrated_schema_has_every_model_table(migrated_inspector) -> None:
    """Every mapped table must exist after the migration chain runs."""
    missing = [
        table.name
        for table in Base.metadata.sorted_tables
        if not migrated_inspector.has_table(table.name)
    ]
    assert not missing, f"Tables defined in the models but missing from migrations: {missing}"


def test_migrated_schema_has_every_model_column(migrated_inspector) -> None:
    """Every mapped column must exist after the migration chain runs.

    This is the check that catches a model change with no migration. The ORM
    would select the missing column and the query would fail at runtime.
    """
    missing: dict[str, list[str]] = {}
    for table in Base.metadata.sorted_tables:
        live = {column["name"] for column in migrated_inspector.get_columns(table.name)}
        expected = {column.name for column in table.columns}
        gap = sorted(expected - live)
        if gap:
            missing[table.name] = gap

    assert not missing, (
        "Model columns with no migration (run 'alembic revision --autogenerate'): "
        f"{missing}"
    )


def test_no_model_not_null_column_is_nullable_in_database(migrated_inspector) -> None:
    """A model NOT NULL column must not accept NULL in the database.

    The database must be at least as strict as the model. The reverse is
    harmless. A nullable key column is dangerous: PostgreSQL checks a composite
    foreign key only when every key part is non-NULL.
    """
    loose: dict[str, list[str]] = {}
    for table in Base.metadata.sorted_tables:
        live = {column["name"]: column for column in migrated_inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name not in live:
                continue  # reported by the column test
            if not column.nullable and live[column.name]["nullable"]:
                loose.setdefault(table.name, []).append(column.name)

    assert not loose, f"Model NOT NULL columns that accept NULL in the database: {loose}"


def test_migrated_schema_primary_keys_match_models(migrated_inspector) -> None:
    """Primary keys must match. A wrong key breaks claim and upsert logic.

    One exemption is intentional. ``webhook_events`` gets a composite key of
    (id, created_at) only on PostgreSQL: a partitioned table must include the
    partition key in its primary key, and migration 0012 partitions the table
    there. SQLite cannot partition, so the migration chain keeps PRIMARY KEY
    (id). Production runs PostgreSQL and ``app/config.py`` refuses SQLite when
    DEBUG is off, so the production schema has the composite key.
    """
    dialect = migrated_inspector.bind.dialect.name
    mismatches: dict[str, dict[str, list[str]]] = {}
    for table in Base.metadata.sorted_tables:
        if table.name == "webhook_events" and dialect != "postgresql":
            continue  # PostgreSQL-only composite key, see the docstring
        live = set(
            migrated_inspector
            .get_pk_constraint(table.name)
            .get("constrained_columns")
            or []
        )
        expected = {column.name for column in table.primary_key.columns}
        if live != expected:
            mismatches[table.name] = {
                "database": sorted(live),
                "model": sorted(expected),
            }

    assert not mismatches, f"Primary key drift: {mismatches}"


@pytest.mark.skipif(
    not os.environ.get("DEADHOOK_PG_TEST_URL"),
    reason="Set DEADHOOK_PG_TEST_URL to inspect a PostgreSQL database.",
)
def test_postgres_webhook_events_has_composite_primary_key() -> None:
    """Production guarantee: the partitioned table keeps (id, created_at).

    PostgreSQL requires the partition key inside the primary key. This check
    runs only when DEADHOOK_PG_TEST_URL points at a migrated PostgreSQL
    database, so the default SQLite run stays independent of any server.
    """
    url = os.environ["DEADHOOK_PG_TEST_URL"].replace("+asyncpg", "")
    engine = sa.create_engine(url)
    try:
        columns = sa.inspect(engine).get_pk_constraint("webhook_events")[
            "constrained_columns"
        ]
    finally:
        engine.dispose()

    assert set(columns) == {"id", "created_at"}, (
        f"PostgreSQL webhook_events primary key is {columns!r}, expected "
        "['id', 'created_at']."
    )


def test_migrated_schema_indexes_match_models(migrated_inspector) -> None:
    """Every model index (name + columns) must exist in the migrated SQLite schema.

    Exemption: ``delivery_attempts.ix_delivery_attempts_event_created_at`` is
    restored on PostgreSQL only by migration 0016; SQLite keeps the composite
    ``idx_delivery_attempts_event`` index from migration 0012.
    """
    dialect = migrated_inspector.bind.dialect.name
    missing: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for table in Base.metadata.sorted_tables:
        live = {
            (idx["name"], tuple(idx["column_names"]))
            for idx in migrated_inspector.get_indexes(table.name)
            if idx.get("name") and not idx["name"].startswith("sqlite_autoindex_")
        }
        expected = {
            (idx.name, tuple(col.name for col in idx.columns))
            for idx in table.indexes
            if idx.name
        }
        if dialect != "postgresql" and table.name == "delivery_attempts":
            expected.discard(("ix_delivery_attempts_event_created_at", ("event_created_at",)))
        gap = sorted(expected - live)
        if gap:
            missing[table.name] = gap

    assert not missing, f"Model indexes missing from migrated SQLite schema: {missing}"


def test_migrated_schema_foreign_keys_match_models(migrated_inspector) -> None:
    """Every model foreign key must exist in the migrated SQLite schema.

    Exemption: on SQLite, ``webhook_events`` keeps single-column ``PRIMARY KEY (id)``,
    so ``delivery_attempts`` keeps ``(event_id) -> webhook_events(id)`` instead of
    the PostgreSQL composite FK ``(event_id, event_created_at) -> (id, created_at)``.
    """
    dialect = migrated_inspector.bind.dialect.name
    missing: dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]] = {}
    for table in Base.metadata.sorted_tables:
        live = {
            (
                fk["referred_table"],
                tuple(fk["constrained_columns"]),
                tuple(fk["referred_columns"]),
            )
            for fk in migrated_inspector.get_foreign_keys(table.name)
        }
        expected = {
            (
                fk.referred_table.name,
                tuple(fk.column_keys),
                tuple(el.column.name for el in fk.elements),
            )
            for fk in table.foreign_key_constraints
        }
        if dialect != "postgresql" and table.name == "delivery_attempts":
            expected.discard(
                ("webhook_events", ("event_id", "event_created_at"), ("id", "created_at"))
            )
            expected.add(("webhook_events", ("event_id",), ("id",)))
        gap = sorted(expected - live)
        if gap:
            missing[table.name] = gap

    assert not missing, f"Model foreign keys missing from migrated SQLite schema: {missing}"
