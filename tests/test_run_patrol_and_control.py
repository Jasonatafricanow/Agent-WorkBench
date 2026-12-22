"""Tests for executor run telemetry, heartbeat control delivery (wrap_up / kill), lease renewal, and coordinator patrol."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.profiles import DelegationProfileAdmin
from workdesk.patrol import patrol_all_workspaces, patrol_workspace
from workdesk.storage import connect, migrate, write_transaction
from workdesk.task_service import SqliteTaskService


class RunControlAndPatrolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-10T10:00:00Z"
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','Asia/Shanghai',?)", (self.now,))
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
        self.tok = "A" * 40
        executors.register(self.db, "work", "agy", "Antigravity (agy)", self.tok)
        self.owner = ActorContext("work", "owner", "owner", "owner")
        DelegationProfileAdmin(self.db).publish(
            owner=self.owner,
            work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised",
            allowed_actions=[],
        )
        self.agy = ActorContext("work", "agy", "editor", "executor")
        self.svc = SqliteTaskService(self.db, clock=lambda: self.now)

        res = self.svc.apply(
            actor=self.owner,
            idempotency_key="create-1",
            operations=[
                {"op": "create_task", "ref": "t1", "title": "Build and verify 7-repo stack", "state": "READY",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "test"},
                {"op": "assign_responsibility", "task_id": "$t1", "executor_id": "agy",
                 "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
                 "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign"},
            ],
        )
        self.task_id = res[0]["task_id"]
        jobs = executors.inbox(self.db, self.agy)["assignments"]
        self.assignment_id = jobs[0]["assignment_id"]
        self.svc.apply(
            actor=self.agy,
            idempotency_key="claim-1",
            operations=[{
                "op": "executor_receipt",
                "assignment_id": self.assignment_id,
                "action": "claim",
                "lease_seconds": 600,
                "evidence_type": "system",
            }],
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_heartbeat_telemetry_lease_renewal_control_delivery_and_ack(self):
        hb1 = executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
                "renew_lease_seconds": 1200,
                "run_telemetry": {
                    "elapsed_seconds": 120,
                    "step_count": 4,
                    "idle_seconds": 10,
                    "repeat_count": 0,
                    "subproc_active": False,
                    "phase": "main",
                    "focus": "Running unit tests",
                },
            },
            now="2026-12-10T10:02:00Z",
        )
        self.assertEqual(hb1["control"]["action"], "continue")
        self.assertEqual(hb1["lease_until"], "2026-12-10T10:22:00Z")

        # Coordinator issues wrap_up control command
        ctrl = executors.issue_run_control(
            self.db,
            "work",
            assignment_id=self.assignment_id,
            action="wrap_up",
            reason="looping on docker check",
            requested_by="owner",
            now="2026-12-10T10:03:00Z",
        )
        self.assertEqual(ctrl["status"], "pending")
        self.assertEqual(ctrl["executor_id"], "agy")

        # Next heartbeat delivers the pending control command
        hb2 = executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
            },
            now="2026-12-10T10:03:30Z",
        )
        self.assertEqual(hb2["control"]["action"], "wrap_up")
        self.assertEqual(hb2["control"]["reason"], "looping on docker check")

        # Runner acknowledges control command -> subsequent heartbeats return continue
        hb3 = executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
                "ack_control_assignment_id": self.assignment_id,
            },
            now="2026-12-10T10:03:45Z",
        )
        self.assertEqual(hb3["control"]["action"], "continue")

    def test_patrol_protects_slow_builds_and_intervenes_on_loop_and_stalled_wrapup(self):
        # 1. Slow command (subproc_active=True, idle=360s < 2*900s) -> healthy/slow_command, NO intervention
        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
                "run_telemetry": {
                    "elapsed_seconds": 400,
                    "step_count": 3,
                    "idle_seconds": 360,
                    "repeat_count": 0,
                    "subproc_active": True,
                    "phase": "main",
                    "focus": "Running docker compose build",
                },
            },
            now="2026-12-10T10:06:00Z",
        )
        p_slow = patrol_workspace(self.db, "work", now="2026-12-10T10:06:05Z", llm_judge=lambda _: {"action": "continue"})
        self.assertEqual(p_slow["checked"], 1)
        self.assertEqual(p_slow["intervened"], [])

        # 2. Mechanical loop (repeat_count=5) -> issues wrap_up + queues owner Telegram notice
        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
                "run_telemetry": {
                    "elapsed_seconds": 500,
                    "step_count": 10,
                    "idle_seconds": 20,
                    "repeat_count": 5,
                    "subproc_active": False,
                    "phase": "main",
                    "last_action": "run_command:pytest:exit=1",
                },
            },
            now="2026-12-10T10:08:00Z",
        )
        p_loop = patrol_workspace(self.db, "work", now="2026-12-10T10:08:05Z")
        self.assertEqual(len(p_loop["intervened"]), 1)
        self.assertEqual(p_loop["intervened"][0]["action"], "wrap_up")

        # Verify owner notice queued
        with closing(connect(self.db)) as conn:
            notices = conn.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"patrol:{self.assignment_id}:wrap_up",),
            ).fetchall()
        self.assertEqual(len(notices), 1)
        self.assertIn("主脑巡检", json.loads(notices[0]["payload_json"])["text"])

        # 3. If wrap_up itself stalls beyond wrap_up_max_s -> escalates to kill!
        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
                "ack_control_assignment_id": self.assignment_id,
                "run_telemetry": {
                    "elapsed_seconds": 950,
                    "step_count": 10,
                    "idle_seconds": 400,
                    "repeat_count": 0,
                    "subproc_active": False,
                    "phase": "wrap_up",
                },
            },
            now="2026-12-10T10:15:00Z",
        )
        p_esc = patrol_all_workspaces(self.db, now="2026-12-10T10:15:05Z")
        self.assertEqual(p_esc["intervened"], 1)
        hb_kill = executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
            },
            now="2026-12-10T10:15:10Z",
        )
        self.assertEqual(hb_kill["control"]["action"], "kill")

    def test_semantic_patrol_invoked_only_on_suspicious_long_run(self):
        called = []

        def fake_judge(run):
            called.append(run["assignment_id"])
            return {"action": "wrap_up", "reason": "oscillating edits with no net progress"}

        executors.record_heartbeat(
            self.db,
            self.agy,
            {
                "status": "busy",
                "wake_enabled": True,
                "active_assignment_id": self.assignment_id,
                "active_task_id": self.task_id,
                "run_telemetry": {
                    "elapsed_seconds": 720,
                    "step_count": 12,
                    "idle_seconds": 30,
                    "repeat_count": 3,
                    "subproc_active": False,
                    "phase": "main",
                    "focus": "Re-trying edit A/B",
                },
            },
            now="2026-12-10T10:12:00Z",
        )
        res = patrol_workspace(self.db, "work", now="2026-12-10T10:12:05Z", llm_judge=fake_judge)
        self.assertEqual(called, [self.assignment_id])
        self.assertEqual(len(res["intervened"]), 1)
        self.assertEqual(res["intervened"][0]["source"], "semantic_patrol")
        self.assertEqual(res["intervened"][0]["action"], "wrap_up")

    def test_companion_owner_can_list_and_control_runs_while_non_owner_is_forbidden(self):
        from workdesk.errors import Forbidden
        from workdesk.http_api import WorkbenchApp
        from workdesk.identity import bind_identity

        now = "2026-12-10T10:00:00Z"
        bind_identity(self.db, provider="telegram", bot_id="companion", external_user_id="owner-tg-1", principal_id="owner")
        with closing(connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO principals(id,display_name,kind,created_at) VALUES('req1','Req','human',?)", (now,))
            conn.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('work','req1','requester')")
        bind_identity(self.db, provider="telegram", bot_id="companion", external_user_id="req-tg-1", principal_id="req1")

        app = WorkbenchApp(
            self.db,
            host_token="h" * 32,
            companion_token="c" * 32,
            companion_bot_id="companion",
            clock=lambda: now,
        )
        owner_ident = {"provider": "telegram", "bot_id": "companion", "external_user_id": "owner-tg-1"}
        req_ident = {"provider": "telegram", "bot_id": "companion", "external_user_id": "req-tg-1"}

        self.assertTrue(app.check_companion("Bearer " + "c" * 32, "/v1/executor/runs", {"identity": owner_ident}))
        self.assertTrue(app.check_companion("Bearer " + "c" * 32, "/v1/executor/control", {"identity": owner_ident}))
        self.assertFalse(app.check_companion("Bearer " + "c" * 32, "/v1/executor/control", {"identity": {"bot_id": "other"}}))
        self.assertFalse(app.check_companion("Bearer " + "c" * 32, "/v1/executor/patrol", {"identity": owner_ident}))

        runs = app.handle("/v1/executor/runs", {"workspace_id": "work", "identity": owner_ident})
        self.assertEqual(len(runs["runs"]), 1)
        self.assertTrue(any(e["executor_id"] == "agy" for e in runs.get("executors") or []))

        # Companion owner can also formally delegate a task via assign_responsibility with verified owner message
        msg_ref = app.handle("/v1/companion/message", {
            "workspace_id": "work",
            "platform": "telegram",
            "bot_id": "companion",
            "update_id": "upd-delegate-1",
            "chat_id": "owner-tg-1",
            "message_id": "m-del-1",
            "external_user_id": "owner-tg-1",
            "raw_source_ref": "tg://companion/owner-tg-1/m-del-1",
        })["source_ref"]
        delegated = app.handle("/v1/tools/change_tasks", {
            "workspace_id": "work",
            "identity": owner_ident,
            "idempotency_key": "companion:delegate-test-1",
            "operations": [
                {
                    "op": "create_task",
                    "ref": "t",
                    "title": "Companion delegated task",
                    "state": "READY",
                    "priority": 1,
                    "evidence_type": "explicit_user",
                    "source_ref": msg_ref,
                    "reason": "owner asked companion to delegate to agy",
                },
                {
                    "op": "assign_responsibility",
                    "task_id": "$t",
                    "executor_id": "agy",
                    "work_class": executors.REPORT_WORK_CLASS,
                    "autonomy_level": "agent_supervised",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": msg_ref,
                    "reason": "owner explicitly delegated to agy",
                },
            ],
        })
        self.assertTrue(delegated[1].get("wake_event_id", "").startswith("wake-"))

        ctrl = app.handle("/v1/executor/control", {
            "workspace_id": "work",
            "identity": owner_ident,
            "assignment_id": self.assignment_id,
            "action": "wrap_up",
            "reason": "companion companion patrol",
        })
        self.assertEqual(ctrl["action"], "wrap_up")
        self.assertEqual(ctrl["requested_by"], "companion:companion:owner")

        with self.assertRaises(Forbidden):
            app.handle("/v1/executor/runs", {"workspace_id": "work", "identity": req_ident})
        with self.assertRaises(Forbidden):
            app.handle("/v1/executor/control", {
                "workspace_id": "work",
                "identity": req_ident,
                "assignment_id": self.assignment_id,
                "action": "kill",
            })

    def test_origin_check_handles_multihop_forwarded_host_and_allowed_origins(self):
        import os
        from workdesk.http_api import _is_allowed_origin

        old_trust = os.environ.get("WORKBENCH_TRUST_PROXY")
        old_allowed = os.environ.get("WORKBENCH_ALLOWED_ORIGINS")
        try:
            os.environ.pop("WORKBENCH_TRUST_PROXY", None)
            os.environ.pop("WORKBENCH_ALLOWED_ORIGINS", None)

            # Origin: null MUST always be rejected on state-changing requests
            self.assertFalse(_is_allowed_origin({"Host": "127.0.0.1:8791"}, "null"))
            self.assertFalse(_is_allowed_origin({"Host": "127.0.0.1:8791"}, "NULL"))

            # By default (WORKBENCH_TRUST_PROXY != 1), spoofed X-Forwarded-Host / Forwarded MUST NOT be trusted
            self.assertFalse(_is_allowed_origin(
                {"Host": "127.0.0.1:8791", "X-Forwarded-Host": "nas.example.ts.net:8443, 10.0.0.2:8001"},
                "https://nas.example.ts.net:8443",
            ))
            self.assertFalse(_is_allowed_origin(
                {"Host": "127.0.0.1:8791", "Forwarded": 'for=10.0.0.5;proto=https;host="portal.example.org:8443"'},
                "https://portal.example.org:8443",
            ))

            # When explicitly behind a trusted reverse proxy (WORKBENCH_TRUST_PROXY=1), forwarded headers are honored
            os.environ["WORKBENCH_TRUST_PROXY"] = "1"
            self.assertTrue(_is_allowed_origin(
                {"Host": "127.0.0.1:8791", "X-Forwarded-Host": "nas.example.ts.net:8443, 10.0.0.2:8001"},
                "https://nas.example.ts.net:8443",
            ))
            self.assertTrue(_is_allowed_origin(
                {"Host": "127.0.0.1:8791", "Forwarded": 'for=10.0.0.5;proto=https;host="portal.example.org:8443"'},
                "https://portal.example.org:8443",
            ))
            # True cross-origin and Origin: null still rejected even with WORKBENCH_TRUST_PROXY=1
            self.assertFalse(_is_allowed_origin(
                {"Host": "127.0.0.1:8791", "X-Forwarded-Host": "nas.example.ts.net:8443"},
                "https://evil.example.com",
            ))
            self.assertFalse(_is_allowed_origin(
                {"Host": "127.0.0.1:8791", "X-Forwarded-Host": "nas.example.ts.net:8443"},
                "null",
            ))

            # Explicit WORKBENCH_ALLOWED_ORIGINS allowlist works without WORKBENCH_TRUST_PROXY
            os.environ.pop("WORKBENCH_TRUST_PROXY", None)
            os.environ["WORKBENCH_ALLOWED_ORIGINS"] = "https://portal.example.org:8443, home.local"
            self.assertTrue(_is_allowed_origin({"Host": "127.0.0.1:8791"}, "https://portal.example.org:8443"))
            self.assertTrue(_is_allowed_origin({"Host": "127.0.0.1:8791"}, "http://home.local:8001"))
            self.assertFalse(_is_allowed_origin({"Host": "127.0.0.1:8791"}, "https://attacker.org"))
        finally:
            if old_trust is None:
                os.environ.pop("WORKBENCH_TRUST_PROXY", None)
            else:
                os.environ["WORKBENCH_TRUST_PROXY"] = old_trust
            if old_allowed is None:
                os.environ.pop("WORKBENCH_ALLOWED_ORIGINS", None)
            else:
                os.environ["WORKBENCH_ALLOWED_ORIGINS"] = old_allowed

    def test_context_near_limit_and_queue_timeout_trigger_patrol_wrap_up(self):
        # 1. Queue timeout (no real activity after queue_timeout_s) triggers Tier-1 stalled -> wrap_up
        executors.record_heartbeat(
            self.db, self.agy,
            {
                "status": "busy", "wake_enabled": True,
                "active_assignment_id": self.assignment_id, "active_task_id": self.task_id,
                "run_telemetry": {
                    "elapsed_seconds": 210, "step_count": 0, "idle_seconds": 210,
                    "queue_timeout_s": 180, "has_real_activity": False, "phase": "main",
                },
            },
            now="2026-12-10T10:03:30Z",
        )
        res_q = patrol_workspace(self.db, "work", now="2026-12-10T10:03:35Z", auto_intervene=False)
        self.assertEqual(len(res_q["flagged"]), 1)
        self.assertEqual(res_q["flagged"][0]["action"], "wrap_up")
        self.assertIn("queue_timeout", res_q["flagged"][0]["reason"])

        # 2. Context usage >= 95% triggers graceful wrap_up (never kill)
        executors.record_heartbeat(
            self.db, self.agy,
            {
                "status": "busy", "wake_enabled": True,
                "active_assignment_id": self.assignment_id, "active_task_id": self.task_id,
                "run_telemetry": {
                    "elapsed_seconds": 300, "step_count": 12, "idle_seconds": 15,
                    "has_real_activity": True, "context_tokens": 192000,
                    "context_window": 200000, "context_percent": 96.0, "phase": "main",
                },
            },
            now="2026-12-10T10:05:00Z",
        )
        res_ctx = patrol_workspace(self.db, "work", now="2026-12-10T10:05:05Z", auto_intervene=True)
        self.assertEqual(len(res_ctx["intervened"]), 1)
        self.assertEqual(res_ctx["intervened"][0]["action"], "wrap_up")
        self.assertEqual(res_ctx["intervened"][0]["health_signal"], "context_near_limit")

    def test_heartbeat_catalog_repo_bindings_and_project_priority_offline_fallback(self):
        from workdesk.http_api import WorkbenchApp
        from workdesk.policy import set_workspace_policy

        tok_laptop = "L" * 40
        tok_nas = "N" * 40
        executors.register(self.db, "work", "laptop-agy", "Laptop AGY", tok_laptop)
        executors.register(self.db, "work", "nas-agy", "NAS AGY", tok_nas)
        laptop = ActorContext("work", "laptop-agy", "editor", "executor")
        nas = ActorContext("work", "nas-agy", "editor", "executor")

        set_workspace_policy(
            self.db, "work",
            governance_mode="solo",
            review_policy={
                "project_device_priorities": {
                    "Agent-WorkBench": ["agy", "laptop-agy", "nas-agy"],
                    "__reviewer__": ["nas-agy", "laptop-agy"],
                }
            },
        )

        # Primary (agy) is offline (stale heartbeat), laptop-agy is online+idle with repo, nas-agy is online without repo
        executors.record_heartbeat(
            self.db, self.agy,
            {"status": "idle", "wake_enabled": True, "models_catalog": ["gemini-4-neon-high"],
             "repo_bindings": [{"name": "Agent-WorkBench", "path_ok": True, "git_branch": "main", "dirty": False}]},
            now="2026-12-10T09:00:00Z",  # > 600s stale -> offline
        )
        executors.record_heartbeat(
            self.db, laptop,
            {"status": "idle", "wake_enabled": True, "models_catalog": ["claude-opus-5-5-high"],
             "repo_bindings": [{"name": "Agent-WorkBench", "path_ok": True, "git_branch": "main", "dirty": True}]},
            now="2026-12-10T10:00:00Z",
        )
        executors.record_heartbeat(
            self.db, nas,
            {"status": "idle", "wake_enabled": True, "models_catalog": ["gemini-4-carbon-medium"],
             "repo_bindings": [{"name": "OtherRepo", "path_ok": True, "git_branch": "main", "dirty": False}]},
            now="2026-12-10T10:00:00Z",
        )

        # Roster exposes models_catalog and repo_bindings
        roster_info = {a["principal_id"]: a for a in executors.roster_details(self.db, laptop, now="2026-12-10T10:01:00Z")["agents"]}
        self.assertEqual(roster_info["laptop-agy"]["models_catalog"], ["claude-opus-5-5-high"])
        self.assertEqual(roster_info["laptop-agy"]["repo_bindings"][0]["git_branch"], "main")
        self.assertTrue(roster_info["laptop-agy"]["repo_bindings"][0]["dirty"])

        # Route via HTTP app /v1/executor/route -> primary offline -> falls back to laptop-agy!
        app = WorkbenchApp(self.db, host_token="H" * 32, clock=lambda: "2026-12-10T10:01:00Z")
        routed = app.handle("/v1/executor/route", {
            "workspace_id": "work",
            "project_title": "Agent-WorkBench",
            "require_repo": "Agent-WorkBench",
        })
        self.assertEqual(routed["executor_id"], "laptop-agy")
        self.assertTrue(routed["fallback_used"])
        self.assertEqual(routed["primary_executor_id"], "agy")
        self.assertEqual(routed["reason"], "online_idle_fallback")

        # Reviewer routing via __reviewer__ picks online nas-agy (excluding producer laptop-agy)
        rev_route = app.handle("/v1/executor/route", {
            "workspace_id": "work",
            "project_title": "__reviewer__",
            "exclude_principal": "laptop-agy",
        })
        self.assertEqual(rev_route["executor_id"], "nas-agy")
        self.assertFalse(rev_route["fallback_used"])


if __name__ == "__main__":
    unittest.main()
