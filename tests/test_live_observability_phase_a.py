"""Phase A tests (ADR-0008): Schema v32, review lane concurrency, multi-concurrent Run telemetry,
three-tier freshness, five-state derivation, /api/owner/live-fleet, /devices UI,
/api/mobile/hub, and /status/v1.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.dispatcher import Dispatcher
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.owner_ui import csrf_value
from workdesk.profiles import DelegationProfileAdmin
from workdesk.storage import migrate, schema_version, write_transaction
from workdesk.task_service import SqliteTaskService

NOW = "2026-12-23T08:00:00Z"


class _DummyHost:
    def submit_event(self, event):
        raise AssertionError("not used")

    def lookup_event(self, event_id):
        return None


class LiveObservabilityPhaseATests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = [NOW]
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (NOW,))
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) "
                "VALUES('ws','Work','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.execute("INSERT INTO memberships VALUES('ws','owner','owner',1)")
        self.owner = ActorContext("ws", "owner", "owner", "owner")
        DelegationProfileAdmin(self.db, clock=lambda: self.now[0]).publish(
            owner=self.owner,
            work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised",
            allowed_actions=[],
        )
        executors.register(self.db, "ws", "agy", "Antigravity (agy)", "A" * 40)
        executors.register(self.db, "ws", "reviewer", "Auto-Reviewer", "R" * 40)
        self.agy = ActorContext("ws", "agy", "editor", "executor")
        self.rev = ActorContext("ws", "reviewer", "editor", "executor")
        self.svc = SqliteTaskService(self.db, clock=lambda: self.now[0])

    def _create_and_claim(self, title: str, key: str) -> tuple[str, str]:
        res = self.svc.apply(
            actor=self.owner,
            idempotency_key=f"create-{key}",
            operations=[
                {
                    "op": "create_task",
                    "ref": "t",
                    "title": title,
                    "state": "READY",
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "test",
                },
                {
                    "op": "assign_responsibility",
                    "task_id": "$t",
                    "executor_id": "agy",
                    "work_class": executors.REPORT_WORK_CLASS,
                    "autonomy_level": "agent_supervised",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "assign",
                },
            ],
        )
        tid = res[0]["task_id"]
        jobs = executors.inbox(self.db, self.agy, now=self.now[0])["assignments"]
        aid = next(j["assignment_id"] for j in jobs if j["task_id"] == tid)
        self.svc.apply(
            actor=self.agy,
            idempotency_key=f"claim-{key}",
            operations=[
                {
                    "op": "executor_receipt",
                    "assignment_id": aid,
                    "action": "claim",
                    "lease_seconds": 900,
                    "evidence_type": "system",
                }
            ],
        )
        return tid, aid

    def test_v32_migration_allows_concurrent_review_executor_and_background_leases(self):
        self.assertGreaterEqual(schema_version(self.db), 32)
        with closing(sqlite3.connect(self.db)) as c, c:
            later = "2026-12-23T08:30:00Z"
            c.executemany(
                """INSERT INTO wake_events(
                     id,workspace_id,origin,origin_event_id,kind,source_ref,status,
                     host_run_ref,lease_until,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        "ex1",
                        "ws",
                        "test",
                        "ex1",
                        "timer_fired",
                        "s",
                        "leased",
                        "executor:agy:1",
                        later,
                        NOW,
                        NOW,
                    ),
                    (
                        "rv1",
                        "ws",
                        "workbench.review",
                        "rv1",
                        "timer_fired",
                        "s",
                        "leased",
                        "review:reviewer:v1",
                        later,
                        NOW,
                        NOW,
                    ),
                    (
                        "bg1",
                        "ws",
                        "test",
                        "bg1",
                        "timer_fired",
                        "s",
                        "pending",
                        None,
                        None,
                        NOW,
                        NOW,
                    ),
                    (
                        "bg2",
                        "ws",
                        "test",
                        "bg2",
                        "timer_fired",
                        "s",
                        "pending",
                        None,
                        None,
                        NOW,
                        NOW,
                    ),
                ],
            )
        ev = Dispatcher(self.db, _DummyHost(), clock=lambda: self.now[0]).claim("ws")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.event_id, "bg1")
        # Second background lease is still refused by the DB unique index
        self.assertIsNone(Dispatcher(self.db, _DummyHost(), clock=lambda: self.now[0]).claim("ws"))
        with closing(sqlite3.connect(self.db)) as c:
            with self.assertRaises(sqlite3.IntegrityError):
                with c:
                    c.execute("UPDATE wake_events SET status='leased' WHERE id='bg2'")

    def test_multi_concurrent_runs_keep_independent_telemetry_five_states_and_secret_redaction(
        self,
    ):
        t1, a1 = self._create_and_claim("并发任务 Alpha", "c1")
        t2, a2 = self._create_and_claim("并发任务 Beta", "c2")

        # Worker 1 reports subproc running pytest with git diff and a token in live_tail
        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": a1,
                "active_task_id": t1,
                "active_slots": 2,
                "max_concurrent_runs": 2,
                "hostname": "workstation-a",
                "run_telemetry": {
                    "worker_pid": 11001,
                    "child_pid": 11099,
                    "child_cmdline": "pytest -q tests/",
                    "pid_alive": True,
                    "subproc_active": True,
                    "has_real_activity": True,
                    "elapsed_seconds": 95,
                    "idle_seconds": 8,
                    "step_count": 7,
                    "context_percent": 42.5,
                    "focus": "Running test suite",
                    "last_action": "run_command:pytest",
                    "branch_name": "wb/t-alpha",
                    "head_sha": "abc123456789",
                    "dirty_count": 3,
                    "diff_summary": "+120/-14 · 3 files",
                    "live_tail": (
                        "pytest running...\n"
                        "Authorization: Bearer supersecretvalue12345\n42 passed"
                    ),
                },
            },
            now="2026-12-23T08:00:00Z",
        )
        # Worker 2 on the SAME executor reports a dead PID run -> must NOT clobber Worker 1!
        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": a2,
                "active_task_id": t2,
                "active_slots": 2,
                "max_concurrent_runs": 2,
                "hostname": "workstation-a",
                "run_telemetry": {
                    "worker_pid": 12002,
                    "pid_alive": False,
                    "subproc_active": False,
                    "elapsed_seconds": 210,
                    "idle_seconds": 180,
                    "step_count": 2,
                    "focus": "Stuck step",
                    "branch_name": "wb/t-beta",
                },
            },
            now="2026-12-23T08:00:05Z",
        )

        runs = {
            r["assignment_id"]: r
            for r in executors.list_active_runs(self.db, "ws", now="2026-12-23T08:00:20Z")
        }
        self.assertEqual(set(runs.keys()), {a1, a2})

        r1, r2 = runs[a1], runs[a2]
        self.assertEqual(r1["live_state"], "subproc")
        self.assertEqual(r1["worker_pid"], 11001)
        self.assertEqual(r1["child_cmdline"], "pytest -q tests/")
        self.assertEqual(r1["branch_name"], "wb/t-alpha")
        self.assertEqual(r1["diff_summary"], "+120/-14 · 3 files")
        self.assertIn("[REDACTED]", r1["live_tail"])
        self.assertNotIn("supersecretvalue12345", r1["live_tail"])

        self.assertEqual(r2["live_state"], "stalled")
        self.assertEqual(r2["health_signal"], "stalled")
        self.assertIn("pid_dead", r2["signals"])
        self.assertFalse(r2["pid_alive"])

        # Settling a1 removes only a1 from executor_active_runs while keeping a2 intact
        self.svc.apply(
            actor=self.agy,
            idempotency_key="finish-c1",
            operations=[
                {
                    "op": "executor_receipt",
                    "assignment_id": a1,
                    "action": "report",
                    "text": "完成 Alpha",
                    "final": True,
                    "evidence_type": "reported_third_party",
                }
            ],
        )
        remaining = executors.list_active_runs(self.db, "ws", now="2026-12-23T08:00:25Z")
        self.assertEqual([r["assignment_id"] for r in remaining], [a2])

    def test_three_tier_freshness_live_fleet_api_devices_ui_mobile_and_status(self):
        t1, a1 = self._create_and_claim("多端实时可视验证", "viz1")
        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": a1,
                "active_task_id": t1,
                "active_slots": 1,
                "max_concurrent_runs": 2,
                "hostname": "dev-host-1",
                "repos": [{"name": "Agent-WorkBench", "branch": "main", "dirty": True}],
                "run_telemetry": {
                    "worker_pid": 22334,
                    "pid_alive": True,
                    "subproc_active": True,
                    "child_cmdline": "python -m unittest",
                    "elapsed_seconds": 75,
                    "idle_seconds": 5,
                    "step_count": 4,
                    "context_percent": 61.0,
                    "focus": "Verify Phase A endpoints",
                    "branch_name": "wb/t-viz1",
                    "diff_summary": "+88/-10 · 2 files",
                    "live_tail": "running live observability checks...",
                },
            },
            now="2026-12-23T08:00:00Z",
        )
        # Reviewer heartbeat 300s ago -> idle delayed
        executors.record_heartbeat(
            self.db,
            self.rev,
            {"status": "idle", "wake_enabled": True, "hostname": "nas-node"},
            now="2026-12-23T07:55:00Z",
        )

        # Freshness tiers at 08:00:20Z: agy busy (20s -> fresh), reviewer idle (320s -> delayed)
        self.now[0] = "2026-12-23T08:00:20Z"
        snap = executors.fleet_snapshot(self.db, "ws", now=self.now[0])
        self.assertEqual(snap["summary"]["fresh_agents"], 1)
        self.assertEqual(snap["summary"]["delayed_agents"], 1)
        self.assertEqual(snap["summary"]["active_runs"], 1)
        self.assertEqual(snap["summary"]["subproc_runs"], 1)
        self.assertEqual(snap["summary"]["stalled_runs"], 0)

        owner_tok = "o" * 32
        status_tok = "s" * 32
        app = WorkbenchApp(
            self.db,
            host_token="h" * 32,
            dashboard_token="v" * 32,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token=owner_tok,
            status_token=status_tok,
            clock=lambda: self.now[0],
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        owner_auth = "Basic " + base64.b64encode(f"owner:{owner_tok}".encode()).decode()
        viewer_auth = "Basic " + base64.b64encode(("viewer:" + "v" * 32).encode()).decode()

        # 1. /api/owner/live-fleet auth + payload
        with self.assertRaises(urllib.error.HTTPError) as ctx_unauth:
            urllib.request.urlopen(urllib.request.Request(base + "/api/owner/live-fleet"))
        self.assertEqual(ctx_unauth.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as ctx_viewer:
            urllib.request.urlopen(
                urllib.request.Request(
                    base + "/api/owner/live-fleet", headers={"Authorization": viewer_auth}
                )
            )
        self.assertEqual(ctx_viewer.exception.code, 403)
        with urllib.request.urlopen(
            urllib.request.Request(
                base + "/api/owner/live-fleet", headers={"Authorization": owner_auth}
            )
        ) as r:
            live_json = json.loads(r.read())
        self.assertTrue(live_json["ok"])
        self.assertEqual(live_json["summary"]["active_runs"], 1)
        self.assertEqual(live_json["active_runs"][0]["live_state"], "subproc")

        # 2. /devices HTML renders live fleet strip + 5-state card + PID + diff + controls
        with urllib.request.urlopen(
            urllib.request.Request(base + "/devices", headers={"Authorization": owner_auth})
        ) as r:
            html = r.read().decode("utf-8")
        self.assertIn("实时进程与活跃 Run 看板", html)
        self.assertIn("子命令运行中", html)
        self.assertIn("PID 22334 · 存活", html)
        self.assertIn("wb/t-viz1", html)
        self.assertIn("+88/-10 · 2 files", html)
        self.assertIn("running live observability checks...", html)
        self.assertIn("优雅收尾", html)
        self.assertIn("/api/owner/live-fleet", html)

        # 3. /api/mobile/hub exposes fleet + active_runs and control_run queues wrap_up
        mob = app.mobile_today()
        self.assertEqual(mob["counts"]["active_runs"], 1)
        self.assertEqual(mob["counts"]["online_hosts"], 2)
        self.assertEqual(mob["active_runs"][0]["live_state"], "subproc")
        self.assertEqual(mob["active_runs"][0]["worker_pid"], 22334)
        ctrl_res = app.mobile_action(
            {
                "action": "control_run",
                "assignment_id": a1,
                "control_action": "wrap_up",
                "reason": "手机端测试收尾",
            }
        )
        self.assertTrue(ctrl_res["ok"])
        self.assertEqual(ctrl_res["control"]["action"], "wrap_up")
        self.assertEqual(
            ctrl_res["today"]["active_runs"][0]["pending_control"]["action"], "wrap_up"
        )

        # 4. /owner/ops form action=run_control (kill) works via CSRF-protected web form
        form_body = urlencode(
            {
                "csrf": csrf_value(owner_tok),
                "nonce": "ctrl-web-1",
                "back": "/devices",
                "action": "run_control",
                "assignment_id": a1,
                "control_action": "kill",
            }
        ).encode("utf-8")
        req_ctrl = urllib.request.Request(
            base + "/owner/ops",
            data=form_body,
            method="POST",
            headers={
                "Authorization": owner_auth,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": base,
            },
        )

        class _NoRedir(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedir())
        try:
            opener.open(req_ctrl, timeout=5)
            self.fail("expected 303 redirect")
        except urllib.error.HTTPError as redir:
            self.assertEqual(redir.code, 303)
        after_runs = executors.list_active_runs(self.db, "ws", now=self.now[0])
        self.assertEqual(after_runs[0]["pending_control"]["action"], "kill")

        # 5. /status/v1 reports active_runs & flags stalled_runs on stale heartbeat (>180s)
        self.now[0] = "2026-12-23T08:04:00Z"  # 240s since last busy heartbeat -> stalled!
        with urllib.request.urlopen(
            urllib.request.Request(
                base + "/status/v1", headers={"Authorization": f"Bearer {status_tok}"}
            )
        ) as r:
            st = json.loads(r.read())
        self.assertEqual(st["active_runs"], 1)
        self.assertEqual(st["stalled_runs"], 1)
        self.assertEqual(st["attention"], 1)
        self.assertIn("卡滞1", st["brief"])


if __name__ == "__main__":
    unittest.main()
