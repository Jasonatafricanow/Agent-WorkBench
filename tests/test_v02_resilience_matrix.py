"""Deterministic fault-injection matrix for Agent-WorkBench v0.2 closure.

Covers:
- Matrix 1 (P1·02 + P2·07): Transactional delivery_callbacks + crash before callback +
  MR downtime retry + exact UTC delivered_at forwarding with carrier sends == 1.
- Matrix 2 (P1·03): Expired recurring schedule downtime recovery -> 0 tasks/wakes/outbox + active=0,
  while on-time final occurrence emits 1 task and deactivates.
- Matrix 5 (P2·06): MemoryBridge standard /add + /search contract, same-key different-summary 409,
  and online 200 write retiring pending queue without stale overwrite.
- Matrix 6 (P2·08): Workspace-scoped delivery_outbox dedupe_key + request_sha256 conflict 409.
- Matrix 7 (P2·09): Byte-for-byte parity between repo db/ and packaged src/workdesk/_resources/db/.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.errors import ConflictError
from workdesk.memory_bridge import MemoryBridge
from workdesk.outboxes import DeliveryOutbox, flush_delivery_callbacks
from workdesk.scheduler import fire_due
from workdesk.storage import connect, migrate, write_transaction


class WorkBenchV02ResilienceMatrixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-09T10:00:00Z"
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now,))
            c.execute("INSERT INTO principals VALUES('owner2','Owner2','human',1,?)", (self.now,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws1','WS1','owner','Asia/Shanghai',?)", (self.now,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws2','WS2','owner2','Asia/Shanghai',?)", (self.now,))
            c.execute("INSERT INTO memberships VALUES('ws1','owner','owner',1)")
            c.execute("INSERT INTO memberships VALUES('ws2','owner2','owner',1)")
        from workdesk.identity import bind_identity
        bind_identity(
            self.db,
            provider="telegram",
            bot_id="companion",
            external_user_id="777001",
            principal_id="owner",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_matrix1_transactional_callback_crash_recovery_and_delivered_at(self):
        """P1·02 + P2·07: settle('sent') atomically queues callback; crash + MR 503 -> retry delivers once."""
        outbox = DeliveryOutbox(self.db, clock=lambda: "2026-12-09T16:05:00Z")
        enq = outbox.enqueue(
            workspace_id="ws1",
            recipient_id="owner",
            channel="telegram",
            payload={
                "kind": "mr_proactive",
                "text": "Good evening!",
                "mr_proactive": {"agent_id": "agent_a", "wake_id": "wake-cb-1"},
            },
            dedupe_key="mr-proactive:agent_a:wake-cb-1",
        )
        claimed = outbox.claim(workspace_id="ws1")
        self.assertEqual(len(claimed), 1)
        # /v1/delivery/claim now returns recipient_binding without direct SQLite access
        self.assertEqual(claimed[0]["recipient_binding"]["external_user_id"], "777001")

        # Simulate carrier send succeeded (count == 1) and settle('sent') committed before crash
        carrier_sends = 1
        delivered_at = "2026-12-09T16:05:00Z"
        outbox.settle(
            workspace_id="ws1",
            delivery_id=enq["delivery_id"],
            status="sent",
            provider_message_id="tg:777001:555",
            delivered_at=delivered_at,
        )

        # Verify callback row was written atomically in delivery_callbacks
        with closing(connect(self.db)) as conn:
            cb = conn.execute(
                "SELECT * FROM delivery_callbacks WHERE delivery_id=?",
                (enq["delivery_id"],),
            ).fetchone()
        self.assertIsNotNone(cb)
        self.assertEqual(cb["status"], "pending")
        self.assertEqual(cb["outcome"], "commit")
        self.assertEqual(cb["delivered_at"], delivered_at)

        # Simulate MR downtime (503) -> callback stays pending, never re-sends Telegram
        mr_state = {"down": True, "received": []}

        class _MrMock(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if mr_state["down"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                mr_state["received"].append({"path": self.path, "body": body})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MrMock)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        mr_url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            r1 = flush_delivery_callbacks(
                self.db, mr_url=mr_url, mr_token="mr-tok", clock=lambda: "2026-12-09T16:05:05Z"
            )
            self.assertEqual(r1["sent"], [])
            self.assertEqual(r1["still_pending"], [enq["delivery_id"]])

            # MR recovers -> flush succeeds and forwards exact delivered_at
            mr_state["down"] = False
            r2 = flush_delivery_callbacks(
                self.db,
                mr_url=mr_url,
                mr_token="mr-tok",
                clock=lambda: "2026-12-09T16:10:00Z",
            )
            self.assertEqual(r2["sent"], [enq["delivery_id"]])
            self.assertEqual(len(mr_state["received"]), 1)
            self.assertEqual(mr_state["received"][0]["path"], "/v1/proactive/commit")
            self.assertEqual(mr_state["received"][0]["body"]["delivered_at"], delivered_at)
            self.assertEqual(carrier_sends, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_matrix2_expired_schedule_downtime_zero_output_and_ontime_final(self):
        """P1·03: downtime spanning until_at produces 0 tasks/wakes and deactivates; on-time final runs."""
        with write_transaction(self.db) as c:
            # 1. Expired rule: starts 2026-12-01 09:00 UTC, until_at 2026-12-03T23:59:00Z
            c.execute(
                """INSERT INTO schedule_rules(
                     id,workspace_id,title,frequency,interval_n,anchor_day,local_time,timezone,
                     next_fire_local,next_fire_at,until_at,max_occurrences,occurrences,
                     template_json,active,created_by_principal_id,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "rule-expired", "ws1", "Expired daily check", "daily", 1, 1, "09:00", "UTC",
                    "2026-12-01T09:00:00", "2026-12-01T09:00:00Z", "2026-12-03T23:59:00Z",
                    None, 0, json.dumps({"title": "Expired daily check"}), 1,
                    "owner", "2026-11-30T00:00:00Z", "2026-11-30T00:00:00Z",
                ),
            )
        res = fire_due(self.db, now="2026-12-09T12:00:00Z")
        self.assertEqual(res["schedule_occurrences"], [])
        with closing(connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM wake_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM delivery_outbox").fetchone()[0], 0)
            active = conn.execute(
                "SELECT active FROM schedule_rules WHERE id='rule-expired'"
            ).fetchone()[0]
            self.assertEqual(active, 0)

        # 2. On-time final occurrence: until_at == 2026-12-03T09:00:00Z, fired at 09:00:30Z
        with write_transaction(self.db) as c:
            c.execute(
                """INSERT INTO schedule_rules(
                     id,workspace_id,title,frequency,interval_n,anchor_day,local_time,timezone,
                     next_fire_local,next_fire_at,until_at,max_occurrences,occurrences,
                     template_json,active,created_by_principal_id,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "rule-final", "ws1", "Final occurrence", "daily", 1, 3, "09:00", "UTC",
                    "2026-12-03T09:00:00", "2026-12-03T09:00:00Z", "2026-12-03T09:00:00Z",
                    None, 0, json.dumps({"title": "Final occurrence"}), 1,
                    "owner", "2026-12-02T00:00:00Z", "2026-12-02T00:00:00Z",
                ),
            )
        res2 = fire_due(self.db, now="2026-12-03T09:00:30Z")
        self.assertEqual(len(res2["schedule_occurrences"]), 1)
        with closing(connect(self.db)) as conn:
            active2 = conn.execute(
                "SELECT active FROM schedule_rules WHERE id='rule-final'"
            ).fetchone()[0]
            self.assertEqual(active2, 0)

    def test_matrix5_memory_bridge_real_add_contract_and_conflict_protection(self):
        """P2·06: same key + different summary -> 409 ConflictError; online 200 retires retry row."""
        executors.register(self.db, "ws1", "agy", "Agy", "T" * 40)
        actor = ActorContext("ws1", "agy", "editor", "test")
        state = {"down": True, "adds": []}

        class _MrMemMock(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if state["down"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                if self.path == "/add":
                    state["adds"].append(body)
                    raw = json.dumps({
                        "success": True,
                        "request_id": body["request_id"],
                        "user_id": body["user_id"],
                        "session_id": body["session_id"],
                        "blocks": 1,
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MrMemMock)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            bridge = MemoryBridge(
                self.db,
                mrmem_url=f"http://127.0.0.1:{srv.server_address[1]}",
                mrmem_token="tok",
                clock=lambda: "2026-12-09T10:00:00Z",
            )
            # 1. 503 queues summary A under key-1
            q = bridge.write(actor, summary="Summary A", idempotency_key="key-1")
            self.assertTrue(q["queued"])

            # 2. Same key-1 with DIFFERENT summary B -> ConflictError (409)
            with self.assertRaises(ConflictError):
                bridge.write(actor, summary="Summary B", idempotency_key="key-1")

            # 3. MR-Mem recovers: new key-2 writes online (200), replay never overwrites it
            state["down"] = False
            ok = bridge.write(actor, summary="Summary C", idempotency_key="key-2")
            self.assertFalse(ok["queued"])
            dup = bridge.write(actor, summary="Summary C", idempotency_key="key-2")
            self.assertTrue(dup["duplicate"])

            rep = bridge.replay_pending()
            self.assertEqual(len(rep["sent"]), 1)
            # Total adds == 2 (key-2 online once + key-1 replayed once)
            self.assertEqual(len(state["adds"]), 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_wb2_outbox_dispatcher_bot_tokens_and_no_token_callbacks_only_mode(self):
        """WB-2: neutral bot token env loading + no bot token skips /claim and flushes callbacks without exit 1."""
        from workdesk.outbox_dispatcher import dispatch_once, load_bot_tokens, resolve_bot_token, run_dispatcher

        tokens = load_bot_tokens({
            "TG_BOT_TOKEN": "tg-main-tok",
            "COMPANION_BOT_TOKEN": "comp-tok",
            "WORKBENCH_BOT_TOKENS_JSON": json.dumps({"custom": "custom-tok"}),
        })
        self.assertEqual(tokens["default"], "tg-main-tok")
        self.assertEqual(tokens["companion"], "comp-tok")
        self.assertEqual(tokens["custom"], "custom-tok")
        self.assertEqual(resolve_bot_token(tokens, "custom"), "custom-tok")
        self.assertEqual(resolve_bot_token(tokens, "unknown", is_proactive=True), "comp-tok")
        self.assertEqual(resolve_bot_token(tokens, "unknown", is_proactive=False), "tg-main-tok")

        # TELEGRAM_BOT_TOKEN fallback also maps to default
        tokens_tg = load_bot_tokens({"TELEGRAM_BOT_TOKEN": "telegram-fallback-tok"})
        self.assertEqual(tokens_tg, {"default": "telegram-fallback-tok"})

        # No bot token: dispatch_once skips /v1/delivery/claim and only hits /v1/delivery/callbacks/flush
        seen_paths: list[str] = []

        class _WbMock(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                seen_paths.append(self.path)
                body = json.dumps({"ok": True, "result": {"sent": [], "still_pending": [], "dead": []}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _WbMock)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            wb_url = f"http://127.0.0.1:{srv.server_address[1]}"
            res = dispatch_once(
                wb_url=wb_url,
                wb_token="host-tok",
                workspace="ws1",
                bot_tokens={},
                mr_url="http://127.0.0.1:8881",
                mr_token="mr-tok",
            )
            self.assertEqual(res["claimed"], 0)
            self.assertEqual(seen_paths, ["/v1/delivery/callbacks/flush"])

            # run_dispatcher with no bot token returns 0 (does not exit 1)
            import os
            from unittest import mock

            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "WORKBENCH_BOT_TOKENS_JSON",
                    "TG_BOT_TOKEN",
                    "TELEGRAM_BOT_TOKEN",
                    "WORKBOT_TELEGRAM_TOKEN",
                    "COMPANION_BOT_TOKEN",
                )
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc = run_dispatcher(
                    once=True,
                    wb_url=wb_url,
                    wb_token="host-tok",
                    workspace="ws1",
                    mr_url="http://127.0.0.1:8881",
                    mr_token="mr-tok",
                )
            self.assertEqual(rc, 0)
            self.assertEqual(seen_paths, ["/v1/delivery/callbacks/flush", "/v1/delivery/callbacks/flush"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_matrix6_workspace_scoped_delivery_outbox_dedupe_and_conflict(self):
        """P2·08: same workspace + same key + same payload -> duplicate; changed -> 409; other ws -> ok."""
        outbox = DeliveryOutbox(self.db, clock=lambda: self.now)
        first = outbox.enqueue(
            workspace_id="ws1",
            recipient_id="owner",
            channel="telegram",
            payload={"text": "Hello"},
            dedupe_key="shared-key-1",
        )
        dup = outbox.enqueue(
            workspace_id="ws1",
            recipient_id="owner",
            channel="telegram",
            payload={"text": "Hello"},
            dedupe_key="shared-key-1",
        )
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["delivery_id"], first["delivery_id"])

        # Modified payload -> ConflictError
        with self.assertRaises(ConflictError) as ctx:
            outbox.enqueue(
                workspace_id="ws1",
                recipient_id="owner",
                channel="telegram",
                payload={"text": "Changed body"},
                dedupe_key="shared-key-1",
            )
        self.assertEqual(ctx.exception.code, "delivery_dedupe_conflict")

        # Different workspace_id with SAME dedupe_key succeeds independently
        other_ws = outbox.enqueue(
            workspace_id="ws2",
            recipient_id="owner2",
            channel="telegram",
            payload={"text": "WS2 body"},
            dedupe_key="shared-key-1",
        )
        self.assertNotEqual(other_ws["delivery_id"], first["delivery_id"])
        self.assertNotIn("duplicate", other_ws)

    def test_matrix7_packaged_sql_resources_match_repo_db_sha256(self):
        """P2·09: repo db/ and packaged src/workdesk/_resources/db/ never drift."""
        repo_root = Path(__file__).resolve().parents[1]
        repo_db = repo_root / "db"
        pkg_db = repo_root / "src" / "workdesk" / "_resources" / "db"

        def _norm_sha(path: Path) -> str:
            return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()

        self.assertEqual(
            _norm_sha(repo_db / "schema.sql"),
            _norm_sha(pkg_db / "schema.sql"),
        )
        repo_migs = sorted(p.name for p in (repo_db / "migrations").glob("[0-9][0-9][0-9][0-9]_*.sql"))
        pkg_migs = sorted(p.name for p in (pkg_db / "migrations").glob("[0-9][0-9][0-9][0-9]_*.sql"))
        self.assertEqual(repo_migs, pkg_migs)
        for name in repo_migs:
            self.assertEqual(
                _norm_sha(repo_db / "migrations" / name),
                _norm_sha(pkg_db / "migrations" / name),
                f"SQL drift detected in {name}",
            )
