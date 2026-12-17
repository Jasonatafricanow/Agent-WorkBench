"""Invariants that must not depend on SQLite's whole-database write lock.

The lease tests bypass the application-level check and assert the database itself refuses
the bad state; they fail on the pre-ADR-0004 code. The parallel and receipt tests are
regression guards only: SQLite's global lock hides those races, so they also pass on the
old code. `scripts/pg_write_skew_repro.py` shows the races on PostgreSQL READ COMMITTED.
"""
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

from workdesk import dispatcher as dispatcher_mod
from workdesk.dispatcher import Dispatcher
from workdesk.runtime_bridge import WakeEvent, WakeEventStore
from workdesk.storage import SCHEMA, migrate

from test_framework import NOW, Base

LATER = "2026-11-17T02:10:00Z"


class FakeHost:
    def submit_event(self, event):  # pragma: no cover - not used
        raise AssertionError

    def lookup_event(self, event_id):  # pragma: no cover - not used
        return None


def _wake(c, wid, status="pending", host_run_ref=None, updated_at=NOW):
    c.execute("""INSERT INTO wake_events(id,workspace_id,origin,origin_event_id,kind,source_ref,status,
                   host_run_ref,lease_until,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
              (wid, "ws", "test", wid, "timer_fired", "s", status, host_run_ref,
               LATER if status == "leased" else None, NOW, updated_at))


class OneBackgroundLeaseTests(Base):
    def test_database_refuses_a_second_background_lease_even_if_the_check_is_skipped(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            _wake(c, "a", "leased")
            _wake(c, "b")
        with closing(sqlite3.connect(self.db)) as c:
            with self.assertRaises(sqlite3.IntegrityError):
                with c:  # what a second claimer would do after wrongly seeing "no live lease"
                    c.execute("UPDATE wake_events SET status='leased' WHERE id='b'")
        self.assertEqual(self.q("SELECT id FROM wake_events WHERE status='leased'"), [("a",)])

    def test_inline_chat_leases_do_not_count(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            _wake(c, "chat1", "leased", "inline")
            _wake(c, "chat2", "leased", "inline")
            _wake(c, "bg")
        event = Dispatcher(self.db, FakeHost(), clock=self.clock).claim("ws")
        self.assertEqual(event.event_id, "bg")

    def test_concurrent_executor_leases_do_not_block_each_other_or_background_lane(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            _wake(c, "ex1", "leased", "executor:exec-claude:1")
            _wake(c, "ex2", "leased", "executor:exec-agy:1")
            _wake(c, "bg1")
            _wake(c, "bg2")
        # Both dedicated executors remain leased simultaneously while the Host background lane
        # can still claim one run, and a second background lease is still refused by the DB.
        first = Dispatcher(self.db, FakeHost(), clock=self.clock).claim("ws")
        self.assertEqual(first.event_id, "bg1")
        self.assertIsNone(Dispatcher(self.db, FakeHost(), clock=self.clock).claim("ws"))
        with closing(sqlite3.connect(self.db)) as c:
            with self.assertRaises(sqlite3.IntegrityError):
                with c:
                    c.execute("UPDATE wake_events SET status='leased' WHERE id='bg2'")
        self.assertEqual(dict(self.q("SELECT id,status FROM wake_events")),
                         {"ex1": "leased", "ex2": "leased", "bg1": "leased", "bg2": "pending"})

    def test_store_claim_without_lane_check_yields_instead_of_double_leasing(self):
        # WakeEventStore.claim has no "is the lane busy?" check; the index now stops it.
        store = WakeEventStore(self.db)
        for n in ("1", "2"):
            store.enqueue(WakeEvent(workspace_id="ws", event_id=f"e{n}", origin="o", origin_event_id=n,
                                    kind="timer_fired", source_ref="s", created_at=NOW))
        self.assertEqual(store.claim(workspace_id="ws", now=NOW, lease_until=LATER).event_id, "e1")
        self.assertIsNone(store.claim(workspace_id="ws", now=NOW, lease_until=LATER))
        self.assertEqual(self.q("SELECT id,status FROM wake_events ORDER BY id"),
                         [("e1", "leased"), ("e2", "pending")])

    def test_parallel_dispatchers_never_hold_two_background_runs(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            for n in range(6):
                _wake(c, f"e{n}")
        got, start = [], threading.Barrier(6)

        def run():
            start.wait()
            event = Dispatcher(self.db, FakeHost(), clock=self.clock).claim("ws")
            got.append(event and event.event_id)

        threads = [threading.Thread(target=run) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len([g for g in got if g]), 1)
        self.assertEqual(len(self.q("SELECT 1 FROM wake_events WHERE status='leased'")), 1)


class _SkipFastPath:
    """Connection proxy that hides live leases from Dispatcher.claim's fast-path check, as a second
    claimer under PostgreSQL READ COMMITTED might, so the lease UPDATE itself meets the index."""
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if sql.lstrip().startswith("SELECT 1 FROM wake_events") and "status='leased'" in sql:
            return self._conn.execute("SELECT 1 WHERE 0")
        return self._conn.execute(sql, *args)


class ClaimSavepointTests(Base):
    def _patch_fast_path(self):
        real = dispatcher_mod.write_transaction

        @contextmanager
        def wrapped(db):
            with real(db) as conn:
                yield _SkipFastPath(conn)
        dispatcher_mod.write_transaction = wrapped
        self.addCleanup(setattr, dispatcher_mod, "write_transaction", real)

    def test_lane_conflict_yields_and_keeps_the_expiry_update(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            _wake(c, "live", "leased")
            c.execute("""INSERT INTO wake_events(id,workspace_id,origin,origin_event_id,kind,source_ref,status,
                           host_run_ref,lease_until,created_at,updated_at)
                         VALUES('expired','ws','test','expired','timer_fired','s','leased','inline',?,?,?)""",
                      ("2026-11-17T00:00:00Z", NOW, NOW))
            _wake(c, "next")
        self._patch_fast_path()
        self.assertIsNone(Dispatcher(self.db, FakeHost(), clock=self.clock).claim("ws"))
        self.assertEqual(dict(self.q("SELECT id,status FROM wake_events")),
                         {"live": "leased", "expired": "unknown", "next": "pending"})

    def test_other_integrity_errors_are_not_swallowed(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            _wake(c, "next")
            c.execute("""CREATE TRIGGER boom BEFORE UPDATE OF status ON wake_events WHEN NEW.status='leased'
                         BEGIN SELECT RAISE(ABORT, 'some other constraint'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            Dispatcher(self.db, FakeHost(), clock=self.clock).claim("ws")
        self.assertEqual(self.q("SELECT status FROM wake_events"), [("pending",)])


class MigrationPreStepTests(unittest.TestCase):
    def test_legacy_double_lease_keeps_oldest_and_marks_rest_unknown(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            db = Path(d) / "legacy.sqlite"
            with closing(sqlite3.connect(db)) as c, c:
                c.executescript(SCHEMA.read_text(encoding="utf-8"))
                c.execute("INSERT INTO principals VALUES('o','O','human',1,?)", (NOW,))
                c.execute("INSERT INTO workspaces VALUES('ws','W','o','UTC',?)", (NOW,))
                _wake(c, "old", "leased", updated_at="2026-11-17T01:00:00Z")
                _wake(c, "new", "leased", updated_at="2026-11-17T01:30:00Z")
                _wake(c, "chat", "leased", "inline")
                _wake(c, "ex1", "leased", "executor:exec-claude:1")
                _wake(c, "ex2", "leased", "executor:exec-agy:1")
            migrate(db)
            with closing(sqlite3.connect(db)) as c:
                rows = dict(c.execute("SELECT id,status FROM wake_events").fetchall())
            self.assertEqual(rows, {"old": "leased", "new": "unknown", "chat": "leased",
                                    "ex1": "leased", "ex2": "leased"})


    def test_ties_other_workspaces_and_empty_run_ref(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            db = Path(d) / "legacy.sqlite"
            with closing(sqlite3.connect(db)) as c, c:
                c.executescript(SCHEMA.read_text(encoding="utf-8"))
                c.execute("INSERT INTO principals VALUES('o','O','human',1,?)", (NOW,))
                c.executemany("INSERT INTO workspaces VALUES(?,?,'o','UTC',?)", [("ws", "W", NOW), ("ws2", "W2", NOW)])
                _wake(c, "b", "leased", updated_at=NOW)
                _wake(c, "a", "leased", "", updated_at=NOW)  # same time: smaller id wins; '' is background
                c.execute("""INSERT INTO wake_events(id,workspace_id,origin,origin_event_id,kind,source_ref,status,
                               lease_until,created_at,updated_at) VALUES('x','ws2','test','x','timer_fired','s','leased',?,?,?)""",
                          (LATER, NOW, NOW))
            migrate(db)
            with closing(sqlite3.connect(db)) as c:
                rows = dict(c.execute("SELECT id,status FROM wake_events").fetchall())
            self.assertEqual(rows, {"a": "leased", "b": "unknown", "x": "leased"})

    def test_upgrade_from_main_v8_adds_credential_uses_and_rebuilds_executor_safe_index(self):
        from workdesk.storage import _migration_files, _statements, schema_version
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            db = Path(d) / "main_v8.sqlite"
            with closing(sqlite3.connect(db)) as c:
                c.execute("PRAGMA foreign_keys=ON")
                c.executescript(SCHEMA.read_text(encoding="utf-8"))
                c.execute("DROP TABLE IF EXISTS credential_uses")
                c.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
                c.execute("INSERT INTO schema_migrations VALUES(1,'schema.sql',?)", (NOW,))
                for ver, path in _migration_files():
                    if 2 <= ver <= 7:
                        for stmt in _statements(path.read_text(encoding="utf-8")):
                            c.execute(stmt)
                        c.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (ver, path.name, NOW))
                # Recreate main's v8 partial unique index (missing executor:% exclusion).
                c.execute("""CREATE UNIQUE INDEX uq_wake_one_background_lease ON wake_events(workspace_id)
                             WHERE status='leased' AND COALESCE(host_run_ref,'')<>'inline'""")
                c.execute("INSERT INTO schema_migrations VALUES(8,'0008_one_background_lease_per_workspace.sql',?)", (NOW,))
                c.execute("INSERT INTO principals VALUES('o','O','human',1,?)", (NOW,))
                c.execute("INSERT INTO workspaces VALUES('ws','W','o','UTC',?)", (NOW,))
                _wake(c, "ex1", "leased", "executor:exec-claude:1")
                # Under main v8 index, a second executor lease fails.
                with self.assertRaises(sqlite3.IntegrityError):
                    _wake(c, "ex2", "leased", "executor:exec-agy:1")
                c.commit()
            self.assertEqual(schema_version(db), 8)
            latest = max(v for v, _ in _migration_files())
            applied = migrate(db)
            self.assertEqual(applied, list(range(9, latest + 1)))
            self.assertEqual(schema_version(db), latest)
            with closing(sqlite3.connect(db)) as c, c:
                tbl = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='credential_uses'").fetchone()
                self.assertIsNotNone(tbl)
                # After v15 rebuild, two executors can hold leases simultaneously while background lane stays single.
                _wake(c, "ex2", "leased", "executor:exec-agy:1")
                _wake(c, "bg1", "leased")
                with self.assertRaises(sqlite3.IntegrityError):
                    _wake(c, "bg2", "leased")

    def test_upgrade_from_feat_v14_preserves_existing_data_and_enforces_index(self):
        from workdesk.storage import _migration_files, _statements, schema_version
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            db = Path(d) / "feat_v14.sqlite"
            with closing(sqlite3.connect(db)) as c:
                c.execute("PRAGMA foreign_keys=ON")
                c.executescript(SCHEMA.read_text(encoding="utf-8"))
                c.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
                c.execute("INSERT INTO schema_migrations VALUES(1,'schema.sql',?)", (NOW,))
                for ver, path in _migration_files():
                    if 2 <= ver <= 14:
                        for stmt in _statements(path.read_text(encoding="utf-8")):
                            c.execute(stmt)
                        c.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (ver, path.name, NOW))
                c.execute("INSERT INTO principals VALUES('o','O','human',1,?)", (NOW,))
                c.execute("INSERT INTO workspaces VALUES('ws','W','o','UTC',?)", (NOW,))
                c.execute("INSERT INTO tasks(id,workspace_id,title,created_at,updated_at) VALUES('t-keep','ws','Keep Me',?,?)", (NOW, NOW))
                c.execute("""INSERT INTO credential_uses(id,workspace_id,item_ref,item_kind,host,field,recorded_by,used_at)
                             VALUES('cu1','ws','ref1','login','example.com','user','companion',?)""", (NOW,))
                _wake(c, "ex1", "leased", "executor:exec-claude:1")
                _wake(c, "ex2", "leased", "executor:exec-agy:1")
                _wake(c, "bg-old", "leased", updated_at="2026-11-17T01:00:00Z")
                _wake(c, "bg-new", "leased", updated_at="2026-11-17T01:30:00Z")
                c.commit()
            self.assertEqual(schema_version(db), 14)
            latest = max(v for v, _ in _migration_files())
            self.assertEqual(migrate(db), list(range(15, latest + 1)))
            self.assertEqual(schema_version(db), latest)
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT title FROM tasks WHERE id='t-keep'").fetchone(), ("Keep Me",))
                self.assertEqual(c.execute("SELECT COUNT(*) FROM credential_uses").fetchone(), (1,))
                self.assertEqual(dict(c.execute("SELECT id,status FROM wake_events").fetchall()),
                                 {"ex1": "leased", "ex2": "leased", "bg-old": "leased", "bg-new": "unknown"})
                with self.assertRaises(sqlite3.IntegrityError):
                    with c:
                        _wake(c, "bg-third", "leased")


class IdempotencyReceiptTests(Base):
    def test_unknown_workspace_is_forbidden_not_a_crash(self):
        from workdesk import ActorContext
        from workdesk.errors import Forbidden
        with self.assertRaises(Forbidden):
            self.svc.apply(actor=ActorContext("nope", "owner", "owner", "cli"), idempotency_key="k",
                           operations=[dict(self.OP)])

    OP = {"op": "create_task", "title": "Demo", "state": "DOING", "evidence_type": "explicit_user"}

    def test_same_key_in_parallel_runs_the_batch_once_and_both_get_the_result(self):
        results, errors, start = [], [], threading.Barrier(4)

        def run():
            start.wait()
            try:
                results.append(self.apply(self.owner, "same-key", dict(self.OP)))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len({r[0]["task_id"] for r in results}), 1)
        self.assertEqual(self.q("SELECT COUNT(*) FROM tasks")[0][0], 1)

    def test_replay_returns_the_filled_receipt(self):
        first = self.apply(self.owner, "k", dict(self.OP))
        self.assertEqual(self.q("SELECT result_json FROM command_receipts")[0][0] != "null", True)
        self.assertEqual(self.apply(self.owner, "k", dict(self.OP)), first)

    def test_failed_batch_releases_the_key(self):
        bad = {"op": "transition", "task_id": "missing", "to": "DONE", "evidence_type": "explicit_user"}
        with self.assertRaises(Exception):
            self.apply(self.owner, "k2", bad)
        self.assertEqual(self.q("SELECT COUNT(*) FROM command_receipts"), [(0,)])
        self.assertEqual(len(self.apply(self.owner, "k2", dict(self.OP))), 1)


if __name__ == "__main__":
    unittest.main()
