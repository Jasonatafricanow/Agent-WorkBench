"""Regression tests for:
1. Standalone self-delegation (agy -> agy queue) while still blocking cyclic self-child delegation.
2. Auto-fallback: model-unsupported error detection, workspace-wide 30m unavailability cooldown
   (cleared upon later checkpoint/deliverable), and agy-first preference over busy/idle non-agy.
3. Outbox DND deferral (consume_attempt=False) does not exhaust max_retries into 'failed'.
4. Cross-process Statebar push visibility: /v1/statebar/push -> /v1/statebar/dnd -> dispatch_once.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from contextlib import closing
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

from workdesk import ActorContext, DelegationProfileAdmin, SqliteTaskService, init_database
from workdesk.errors import InvalidOperation
from workdesk.executors import REPORT_WORK_CLASS, inbox, record_heartbeat, register
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.identity import bind_identity
from workdesk.outbox_dispatcher import dispatch_once
from workdesk.outboxes import DeliveryOutbox

NOW = "2026-12-17T10:00:00Z"


class DispatchConcurrencyAndP0Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "wb.sqlite"
        init_database(self.db)
        self.now = NOW
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES('owner','Owner','human',?)",
                (NOW,),
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws','owner','owner')")
        self.owner = ActorContext("ws", "owner", "owner", "owner")
        self.svc = SqliteTaskService(self.db, clock=lambda: self.now)
        DelegationProfileAdmin(self.db, clock=lambda: self.now).publish(
            owner=self.owner,
            work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised",
            allowed_actions=[],
        )
        register(self.db, "ws", "agy", "Antigravity (agy) · ThinkPad", "a" * 40)
        register(self.db, "ws", "claude", "Claude Code · ThinkPad", "c" * 40)
        register(self.db, "ws", "codex", "Codex · ThinkPad", "d" * 40)
        self.agy = ActorContext("ws", "agy", "editor", "executor")
        self.claude = ActorContext("ws", "claude", "editor", "executor")
        self.codex = ActorContext("ws", "codex", "editor", "executor")
        record_heartbeat(self.db, self.agy, {"host_name": "ThinkPad", "runner_status": "idle"}, now=NOW)
        record_heartbeat(self.db, self.claude, {"host_name": "ThinkPad", "runner_status": "idle"}, now=NOW)
        record_heartbeat(self.db, self.codex, {"host_name": "ThinkPad", "runner_status": "idle"}, now=NOW)

    def _create_and_assign(self, key: str, title: str, executor: str) -> str:
        return self.svc.apply(
            actor=self.owner,
            idempotency_key=f"mk-{key}",
            operations=[
                {
                    "op": "create_task", "ref": "t", "title": title, "state": "READY",
                    "priority": 1, "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "create",
                },
                {
                    "op": "assign_responsibility", "task_id": "$t", "executor_id": executor,
                    "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_supervised", "allowed_actions": [],
                    "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign",
                },
            ],
        )[0]["task_id"]

    def _claim_for(self, actor: ActorContext, task_id: str, key: str) -> str:
        aid = [j for j in inbox(self.db, actor, now=self.now)["assignments"] if j["task_id"] == task_id][0]["assignment_id"]
        self.svc.apply(
            actor=actor,
            idempotency_key=f"cl-{key}",
            operations=[{"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"}],
        )
        return aid

    def test_self_delegation_allowed_standalone_but_blocked_with_parent(self):
        # Standalone self-delegate into agy's own queue succeeds
        res = self.svc.apply(
            actor=self.agy,
            idempotency_key="sd-1",
            operations=[{
                "op": "executor_delegate",
                "title": "自派后台任务",
                "to_executor_id": "agy",
                "next_action": "执行后台排查",
                "step_kind": "deliverable",
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertEqual(res["to_executor_id"], "agy")
        self.assertTrue(res["task_id"])

        # Blocking child subtask self-delegate (with parent_assignment_id) must be rejected
        aid = self._claim_for(self.agy, res["task_id"], "sd-1")
        with self.assertRaises(InvalidOperation):
            self.svc.apply(
                actor=self.agy,
                idempotency_key="sd-2",
                operations=[{
                    "op": "executor_delegate",
                    "title": "会死锁的子任务",
                    "to_executor_id": "agy",
                    "parent_assignment_id": aid,
                    "next_action": "子任务",
                    "evidence_type": "explicit_user",
                }],
            )

    def test_model_unsupported_fallback_global_cooldown_and_agy_preference(self):
        # 1. codex fails with ChatGPT-account model-unsupported -> auto-fallback to agy
        t1 = self._create_and_assign("m1", "MR-Mem debug", "codex")
        aid1 = self._claim_for(self.codex, t1, "m1")
        r1 = self.svc.apply(
            actor=self.codex,
            idempotency_key="fl-m1",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid1, "action": "report",
                "final": False, "failed": True, "exit_code": 1,
                "error_summary": "ERROR: The 'gpt-6.2-astra' model is not supported when using Codex with a ChatGPT account.",
                "text": "model unsupported", "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(r1.get("fallback_switched_to"), "agy")

        # 2. agy is now busy; codex is idle (but in 30m workspace-wide cooldown from t1).
        #    When claude fails on a DIFFERENT task t2, fallback must skip codex and pick busy agy.
        self.now = "2026-12-17T10:05:00Z"
        record_heartbeat(self.db, self.agy, {"host_name": "ThinkPad", "runner_status": "busy"}, now=self.now)
        record_heartbeat(self.db, self.codex, {"host_name": "ThinkPad", "runner_status": "idle"}, now=self.now)
        t2 = self._create_and_assign("m2", "NAS Tailscale", "claude")
        aid2 = self._claim_for(self.claude, t2, "m2")
        r2 = self.svc.apply(
            actor=self.claude,
            idempotency_key="fl-m2",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid2, "action": "report",
                "final": False, "failed": True, "exit_code": 1,
                "error_summary": "Claude Code can't use your Claude subscription, usually because a payment is past due",
                "text": "billing past due", "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(r2.get("fallback_switched_to"), "agy")

        # 3. Once codex emits a later checkpoint_saved, its cooldown clears.
        #    With agy excluded (by failing t3) and claude in cooldown, t3 can fall back to recovered codex.
        self.now = "2026-12-17T10:10:00Z"
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,before_json,after_json,reason,evidence_type,occurred_at,recorded_at)
                   VALUES('ev-rec','ws',?,'codex','checkpoint_saved','{}','{}','recovered','verified_tool',?,?)""",
                (t1, self.now, self.now),
            )
        self.now = "2026-12-17T10:11:00Z"
        record_heartbeat(self.db, self.codex, {"host_name": "ThinkPad", "runner_status": "idle"}, now=self.now)
        t3 = self._create_and_assign("m3", "Recovery probe", "agy")
        aid3 = self._claim_for(self.agy, t3, "m3")
        r3 = self.svc.apply(
            actor=self.agy,
            idempotency_key="fl-m3",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid3, "action": "report",
                "final": False, "failed": True, "exit_code": 1,
                "error_summary": "insufficient_quota: quota exceeded",
                "text": "quota", "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(r3.get("fallback_switched_to"), "codex")

    def test_dnd_defer_does_not_exhaust_max_retries(self):
        outbox = DeliveryOutbox(self.db, clock=lambda: self.now)
        outbox.enqueue(
            workspace_id="ws",
            recipient_id="owner",
            channel="telegram",
            payload={"text": "routine notice", "urgency": "normal"},
            dedupe_key="dnd-no-exhaust",
        )
        for i in range(10):
            items = outbox.claim(workspace_id="ws", limit=5)
            self.assertEqual(len(items), 1, f"round {i}")
            outbox.settle(
                workspace_id="ws",
                delivery_id=items[0]["delivery_id"],
                status="retry",
                fail_reason="statebar_dnd_deferred:sleeping",
                retry_after_seconds=600,
                max_retries=5,
                consume_attempt=False,
            )
            with closing(sqlite3.connect(self.db)) as c, c:
                row = c.execute("SELECT status, attempts FROM delivery_outbox WHERE dedupe_key='dnd-no-exhaust'").fetchone()
                self.assertEqual(row[0], "pending")
                self.assertEqual(row[1], 0)
                c.execute("UPDATE delivery_outbox SET not_before=NULL WHERE dedupe_key='dnd-no-exhaust'")

    def test_statebar_push_visible_across_process_via_dnd_endpoint(self):
        bind_identity(self.db, provider="telegram", bot_id="xiyue", external_user_id="tg-1", principal_id="owner")
        host_token = "host-secret-token-123456"
        app = WorkbenchApp(self.db, host_token=host_token, clock=lambda: self.now)
        srv = HTTPServer(("127.0.0.1", 0), make_handler(app))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        wb_url = f"http://127.0.0.1:{port}"

        # Push DND snapshot directly to WorkBench server (no WORKBENCH_STATEBAR_URL configured)
        req = urllib.request.Request(
            f"{wb_url}/v1/statebar/push",
            data=json.dumps({
                "workspace_id": "ws",
                "snapshot": {"items": [{"category": "activity", "key": "meeting", "status": "in_progress"}]},
                "ttl_seconds": 180,
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {host_token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)

        app.delivery.enqueue(
            workspace_id="ws",
            recipient_id="owner",
            channel="telegram",
            payload={"text": "普通汇总通知", "urgency": "normal"},
            dedupe_key="cross-proc-dnd",
        )
        sent = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WORKBENCH_STATEBAR_URL", None)
            os.environ.pop("WORKBENCH_BUS_URL", None)
            with mock.patch("workdesk.outbox_dispatcher.tg_send", side_effect=lambda *a, **k: sent.append(a) or "m1"):
                res = dispatch_once(
                    wb_url=wb_url,
                    wb_token=host_token,
                    workspace="ws",
                    bot_tokens={"xiyue": "tok-x", "default": "tok-d"},
                    statebar_bridge=None,
                )
        self.assertEqual(res["deferred"], 1)
        self.assertEqual(res["sent"], 0)
        self.assertEqual(len(sent), 0)
        with closing(sqlite3.connect(self.db)) as c:
            row = c.execute("SELECT status, attempts FROM delivery_outbox WHERE dedupe_key='cross-proc-dnd'").fetchone()
            self.assertEqual(row[0], "pending")
            self.assertEqual(row[1], 0)


if __name__ == "__main__":
    unittest.main()
