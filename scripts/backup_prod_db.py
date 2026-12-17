"""Data-only backup of the production PostgreSQL database.

Usage:
    ./.venv/Scripts/python.exe scripts/backup_prod_db.py <dsn-file> [--out-dir DIR] [--keep N]

The schema is reproduced exactly by `alembic upgrade head` (partitions are
re-created on boot), so the backup stores row data plus the alembic stamp
only. No pg_dump installation is required: rows are exported with asyncpg's
copy_from_table in PostgreSQL COPY text format, and manifest.json records
row counts, column lists, and the revision. Restore order in the manifest
is FK-safe.

Safety rules (mirrors the check_prod_schema.py conventions):
- The DSN is read from a file and is never printed; only the host and
  database name reach stdout.
- Local hosts are refused so a dev database cannot be dumped by mistake.
- The run is read-only: one READ ONLY REPEATABLE READ transaction
  snapshots every table, so the backup is internally consistent.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import pathlib
import shutil
import ssl
import urllib.parse as up
from graphlib import CycleError, TopologicalSorter

import asyncpg

BACKUP_FORMAT_VERSION = 1
DEFAULT_KEEP = 14


def normalize_dsn(raw: str) -> str:
    """Clean a raw DSN string and refuse anything not pointing at a remote host."""
    dsn = raw.strip().strip('"').strip("'")
    if not dsn:
        raise ValueError("empty DSN")
    dsn = dsn.replace("postgresql+asyncpg://", "postgresql://")
    dsn = dsn.replace("postgres+asyncpg://", "postgres://")
    host = up.urlparse(dsn).hostname
    if host in (None, "localhost", "127.0.0.1", "::1"):
        raise ValueError(f"refusing non-remote host: {host or '?'}")
    return dsn


def strip_sslmode(dsn: str) -> tuple[str, str]:
    """Remove sslmode from the DSN; return (clean_dsn, sslmode)."""
    parts = up.urlparse(dsn)
    query = up.parse_qs(parts.query)
    sslmode = (query.pop("sslmode", ["require"]) or ["require"])[0]
    cleaned = up.urlunparse(parts._replace(query=up.urlencode(query, doseq=True)))
    return cleaned, sslmode


INSECURE_SSLMODES = ("disable", "allow", "prefer")


def resolve_ssl_option(sslmode: str, *, allow_insecure_tls: bool = False):
    """Map PostgreSQL sslmode to an asyncpg ssl parameter with fail-closed defaults."""
    mode = (sslmode or "require").strip().lower()
    if mode in INSECURE_SSLMODES:
        if not allow_insecure_tls:
            raise ValueError(
                f"refusing insecure sslmode={mode!r} without --allow-insecure-tls"
            )
        print(f"WARNING: allowing insecure sslmode={mode!r} due to --allow-insecure-tls")
        return None if mode == "disable" else mode
    if mode == "require":
        print(
            "WARNING: sslmode='require' encrypts the connection without verifying "
            "the server certificate; prefer sslmode='verify-full'."
        )
        return "require"
    if mode == "verify-ca":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx
    if mode == "verify-full":
        ctx = ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx
    raise ValueError(f"unsupported sslmode={mode!r}")


def _chmod_best_effort(path: pathlib.Path, mode: int) -> None:
    """Apply restrictive POSIX permissions (best effort on Windows)."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def mask_dsn(dsn: str) -> str:
    """Return a printable form of the DSN that hides credentials."""
    parts = up.urlparse(dsn)
    return f"host={parts.hostname} db={(parts.path or '/').lstrip('/')}"


def base_tables_and_edges(
    table_rows: list, fk_rows: list
) -> tuple[list[str], list[tuple[str, str]]]:
    """Pick the dumpable base tables and deduplicate FK edges between them.

    table_rows: rows with `name` and `is_partition`. fk_rows: rows with
    `child` and `parent` as regclass text. Partitioned-table FK clones
    point at partition children or duplicate the base edge; both are
    dropped because only base-table order matters for restore.
    """
    base = {r["name"] for r in table_rows if not r["is_partition"]}
    edges = {
        (r["child"], r["parent"])
        for r in fk_rows
        if r["child"] in base and r["parent"] in base
    }
    return sorted(base), sorted(edges)


def dump_order(tables: list[str], edges: list[tuple[str, str]]) -> list[str]:
    """Order tables so FK parents come before their children."""
    sorter: TopologicalSorter = TopologicalSorter()
    for table in tables:
        sorter.add(table)
    for child, parent in edges:
        sorter.add(child, parent)
    return list(sorter.static_order())


def _prune_old_backups(out_dir: pathlib.Path, keep: int) -> None:
    """Delete the oldest prod-* backup directories beyond the keep count.

    Directory names carry UTC timestamps, so name order matches age order.
    The prune runs after the new manifest is written. A failed prune then
    leaves disk usage high but never damages a complete backup.
    """
    if keep < 1:
        raise ValueError("keep must be at least 1")
    backups = sorted(
        (p for p in out_dir.iterdir() if p.is_dir() and p.name.startswith("prod-")),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in backups[keep:]:
        shutil.rmtree(stale, ignore_errors=True)
        print("pruned:", stale.name)


async def run_backup(
    dsn_path: pathlib.Path,
    out_dir: pathlib.Path,
    keep: int,
    *,
    allow_insecure_tls: bool = False,
) -> int:
    """Dump the row data of every public base table into one backup directory.

    The DSN is read from a file and the run fails closed. The script refuses
    a local host, an insecure sslmode, or a target directory that already
    exists. Exit code 2 marks a refused or failed run; 0 marks a completed
    backup.

    Args:
        dsn_path: File that holds the connection string.
        out_dir: Parent directory for the timestamped backup directories.
        keep: Number of backup directories to retain after the run.
        allow_insecure_tls: Permit non-verifying sslmode values when true.

    Returns:
        0 when the backup completes, otherwise 2.
    """
    if keep < 1:
        print("REFUSED: --keep must be at least 1")
        return 2

    if not dsn_path.exists():
        print("MISSING_FILE", dsn_path)
        return 2

    try:
        dsn = normalize_dsn(dsn_path.read_text(encoding="utf-8"))
        dsn, sslmode = strip_sslmode(dsn)
        ssl_option = resolve_ssl_option(sslmode, allow_insecure_tls=allow_insecure_tls)
    except ValueError as exc:
        print("REFUSED:", exc)
        return 2
    print("target:", mask_dsn(dsn))

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"prod-{stamp}"
    try:
        # Create parent and target directories with restrictive 0o700 mode.
        # exist_ok=False stops a second run in the same second. It prevents a
        # second backup from writing into a partially filled directory.
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _chmod_best_effort(out_dir, 0o700)
        target.mkdir(parents=False, exist_ok=False, mode=0o700)
        _chmod_best_effort(target, 0o700)
    except FileExistsError:
        print("REFUSED: backup directory already exists:", target.name)
        return 2

    # The connect timeout stops a bad network path from hanging the run.
    conn = await asyncpg.connect(dsn, ssl=ssl_option, timeout=30)
    manifest_tables: dict[str, dict] = {}
    revision = None
    try:
        # One READ ONLY REPEATABLE READ transaction snapshots all tables, so
        # concurrent writes during the dump cannot split the backup.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            table_rows = await conn.fetch(
                "SELECT c.relname AS name, "
                "(c.relkind = 'r' AND c.relispartition) AS is_partition "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') ORDER BY 1"
            )
            fk_rows = await conn.fetch(
                "SELECT conrelid::regclass::text AS child, "
                "confrelid::regclass::text AS parent "
                "FROM pg_constraint WHERE contype = 'f' "
                "AND connamespace = 'public'::regnamespace"
            )
            tables, edges = base_tables_and_edges(table_rows, fk_rows)
            try:
                order = dump_order(tables, edges)
            except CycleError as exc:
                print("REFUSED: FK cycle between tables:", exc)
                return 2

            revision = await conn.fetchval(
                "SELECT version_num FROM alembic_version"
            )

            for table in order:
                cols = [
                    r["column_name"]
                    for r in await conn.fetch(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = $1 "
                        "ORDER BY ordinal_position",
                        table,
                    )
                ]
                dest = target / f"{table}.copy"
                copy_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_BINARY", 0)
                )
                copy_fd = os.open(str(dest), copy_flags, 0o600)
                with os.fdopen(copy_fd, "wb") as fh:
                    # COPY (SELECT ...) TO also covers partitioned parents,
                    # which refuse the plain COPY <table> TO form.
                    await conn.copy_from_query(
                        f'SELECT * FROM "{table}"', output=fh, format="text"
                    )
                _chmod_best_effort(dest, 0o600)
                # Identifier comes from pg_catalog, not user input; quoting is safe.
                rows = await conn.fetchval(f'SELECT count(*) FROM "{table}"')
                manifest_tables[table] = {
                    "rows": rows,
                    "columns": cols,
                    "file": dest.name,
                }
                print(f"  {table}: {rows} rows -> {dest.name}")
    finally:
        await conn.close()

    manifest = {
        "format_version": BACKUP_FORMAT_VERSION,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "target": mask_dsn(dsn),
        "alembic_revision": revision,
        "restore": [
            "1. Create an empty database, then run: alembic upgrade head",
            "2. Confirm alembic_version matches alembic_revision below.",
            "3. For each table in `tables` except `alembic_version` (the listed order is FK-safe):",
            "   asyncpg copy_to_table(name, columns=[...], source=file, format='text')",
            "COPY text format was exported via asyncpg copy_from_query.",
        ],
        "tables": manifest_tables,
    }
    manifest_path = target / "manifest.json"
    manifest_fd = os.open(
        str(manifest_path),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    with os.fdopen(manifest_fd, "w", encoding="utf-8") as mfh:
        mfh.write(json.dumps(manifest, indent=2) + "\n")
    _chmod_best_effort(manifest_path, 0o600)
    print("backup complete:", target)
    _prune_old_backups(out_dir, keep)
    return 0


def main() -> int:
    """Parse command line arguments and run one backup."""
    parser = argparse.ArgumentParser(
        description="Data-only backup of the production PostgreSQL database."
    )
    parser.add_argument("dsn_file", type=pathlib.Path, help="File holding the DSN.")
    parser.add_argument(
        "--out-dir",
        type=pathlib.Path,
        default=pathlib.Path.home() / "Documents" / "deadhook-db-backups" / "prod",
        help="Backup parent directory (default: ~/Documents/deadhook-db-backups/prod).",
    )
    parser.add_argument(
        "--keep", type=int, default=DEFAULT_KEEP, help="Backups to retain."
    )
    parser.add_argument(
        "--allow-insecure-tls",
        action="store_true",
        help="Allow insecure sslmode values (disable, allow, prefer).",
    )
    args = parser.parse_args()
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return asyncio.run(
        run_backup(
            args.dsn_file,
            args.out_dir,
            args.keep,
            allow_insecure_tls=args.allow_insecure_tls,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
