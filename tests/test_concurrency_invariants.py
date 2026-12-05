"""Invariants that must not depend on SQLite's whole-database write lock.

Each test bypasses the application-level check (or races it) and asserts the database
itself still refuses the bad state. `scripts/pg_write_skew_repro.py` shows the same two
races on a real PostgreSQL READ COMMITTED server.
"""
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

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
            migrate(db)
            with closing(sqlite3.connect(db)) as c:
                rows = dict(c.execute("SELECT id,status FROM wake_events").fetchall())
            self.assertEqual(rows, {"old": "leased", "new": "unknown", "chat": "leased"})


class IdempotencyReceiptTests(Base):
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

    def test_receipt_never_exposes_the_placeholder(self):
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
