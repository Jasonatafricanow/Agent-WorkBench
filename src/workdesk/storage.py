"""SQLite connection discipline shared by WorkBench services.

One writer transaction at a time (`BEGIN IMMEDIATE`), foreign keys always on,
WAL for file databases. The database must live on a local filesystem, never on
SMB/NFS shared by several writers.
"""
from __future__ import annotations

import importlib.resources as importlib_resources
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

_DB_RESOURCES = importlib_resources.files("workdesk").joinpath("_resources", "db")
SCHEMA = Path(__file__).resolve().parents[2] / "db" / "schema.sql"
MIGRATIONS = SCHEMA.parent / "migrations"


def _schema_text() -> str:
    res = _DB_RESOURCES.joinpath("schema.sql")
    if res.is_file():
        return res.read_text(encoding="utf-8")
    return SCHEMA.read_text(encoding="utf-8")


def _migration_entries() -> list[tuple[int, str, str]]:
    mig_dir = _DB_RESOURCES.joinpath("migrations")
    if mig_dir.is_dir():
        items = []
        for entry in sorted(mig_dir.iterdir(), key=lambda p: p.name):
            name = entry.name
            if len(name) >= 6 and name[:4].isdigit() and name[4] == "_" and name.endswith(".sql"):
                items.append((int(name[:4]), name, entry.read_text(encoding="utf-8")))
        return items
    items = []
    for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        items.append((int(path.name[:4]), path.name, path.read_text(encoding="utf-8")))
    return items


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(database: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(database), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _migration_files() -> list[tuple[int, Path]]:
    res_dir = _DB_RESOURCES.joinpath("migrations")
    target = Path(str(res_dir)) if res_dir.is_dir() else MIGRATIONS
    files = []
    if target.is_dir():
        for path in sorted(target.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            files.append((int(path.name[:4]), path))
    return files


def schema_version(database: str | Path) -> int:
    with closing(connect(database)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone():
            return 1 if conn.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone() else 0
        return conn.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0]


def migrate(database: str | Path, *, backup_to: str | Path | None = None) -> list[int]:
    """Bring a database to the latest version; each migration is one transaction.

    Version 1 is the bootstrap `schema.sql`. A file database is backed up with
    SQLite's online backup API before any pending migration runs.
    """
    if sqlite3.sqlite_version_info < (3, 24, 0):  # ON CONFLICT upserts (ADR-0004)
        raise RuntimeError(f"SQLite >= 3.24 required, found {sqlite3.sqlite_version}")
    applied: list[int] = []
    current = schema_version(database)
    pending = [(v, name, sql) for v, name, sql in _migration_entries() if v > max(current, 1)]
    if current >= 1 and pending and backup_to is not None:
        with closing(connect(database)) as src, closing(sqlite3.connect(str(backup_to))) as dst:
            src.backup(dst)
    with closing(connect(database)) as conn:
        if current == 0:
            if str(database) != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_schema_text())
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations(
                          version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)""")
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES(1,'schema.sql',?)", (utc_now(),))
        if current == 0:
            applied.append(1)
        for version, name, sql in pending:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in _statements(sql):
                    conn.execute(statement)
                conn.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (version, name, utc_now()))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            applied.append(version)
        problems = conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"foreign key check failed after migration: {problems[:5]}")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("integrity_check failed after migration")
    return applied


def backup(database: str | Path, target_dir: str | Path, *, keep: int = 14) -> Path:
    """Online backup (consistent while the service runs) to target_dir; keeps the newest `keep`."""
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"workbench-{utc_now().replace(':', '').replace('-', '')}.sqlite"
    with closing(connect(database)) as src, closing(sqlite3.connect(str(target))) as dst:
        src.backup(dst)
    for old in sorted(target_dir.glob("workbench-*.sqlite"))[:-keep]:
        old.unlink(missing_ok=True)
    return target


def verify(database: str | Path) -> dict:
    """Restore check: integrity, foreign keys, schema version and what a restored copy still knows."""
    with closing(connect(database)) as conn:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("tasks", "task_events", "reminders", "delivery_outbox", "wake_events")}
        return {
            "integrity": conn.execute("PRAGMA integrity_check").fetchone()[0],
            "foreign_key_problems": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
            "schema_version": conn.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0],
            "counts": counts,
            "future_reminders": conn.execute("SELECT COUNT(*) FROM reminders WHERE status='scheduled'").fetchone()[0],
            # Already-sent messages stay `sent`; a restored copy must not re-send them.
            "sent_messages": conn.execute("SELECT COUNT(*) FROM delivery_outbox WHERE status='sent'").fetchone()[0],
        }


def _statements(script: str) -> list[str]:
    """Split a migration file into statements (no triggers with inner ';' here)."""
    lines = [line for line in script.splitlines() if not line.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def init_database(database: str | Path, schema: Path = SCHEMA) -> None:
    """Create a fresh database at the latest schema version."""
    migrate(database)


@contextmanager
def write_transaction(database: str | Path):
    conn = connect(database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def read_snapshot(database: str | Path):
    conn = connect(database)
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
