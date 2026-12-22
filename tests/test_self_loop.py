"""Tests for ADR-0007 Always-On self-loop engine: LoopPolicy, auto-continue, cooldown, and dual circuit breakers."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from workdesk import LoopPolicy, executors
from workdesk.contracts import ActorContext
from workdesk.dispatcher import Dispatcher
from workdesk.errors import Forbidden, InvalidOperation
from workdesk.patrol import patrol_workspace
from workdesk.policy import load_workspace_policy, policy_for_mode, set_workspace_policy
from workdesk.profiles import DelegationProfileAdmin
from workdesk.storage import connect, migrate, read_snapshot, schema_version, write_transaction
from workdesk.task_service import SqliteTaskService, compute_progress_fingerprint


class SelfLoopEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now_dt = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
        self.now = lambda: self.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now(),))
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','UTC',?)",
                (self.now(),),
            )
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
        self.owner = ActorContext("work", "owner", "owner", "owner")
        executors.register(self.db, "work", "dev1", "Dev 1", "A" * 40)
        executors.register(self.db, "work", "reviewer", "Reviewer", "R" * 40)
        DelegationProfileAdmin(self.db, clock=self.now).publish(
            owner=self.owner,
            work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_bounded",
            allowed_actions=[],
        )
        self.dev1 = ActorContext("work", "dev1", "editor", "executor")
        self.svc = SqliteTaskService(self.db, clock=self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def advance(self, seconds: int) -> None:
        self.now_dt += timedelta(seconds=seconds)

    def create_and_claim(self, title: str = "Long task", *, executor_id: str = "dev1", key: str = "k1"):
        res = self.svc.apply(
            actor=self.owner,
            idempotency_key=f"create-{key}",
            operations=[
                {
                    "op": "create_task", "ref": "t", "title": title, "state": "READY",
                    "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "create",
                },
                {
                    "op": "assign_responsibility", "task_id": "$t", "executor_id": executor_id,
                    "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_bounded",
                    "allowed_actions": [], "evidence_type": "explicit_user",
                    "source_ref": "owner:test", "reason": "assign",
                },
            ],
        )
        tid = res[0]["task_id"]
        actor = ActorContext("work", executor_id, "editor", "executor")
        job = next(j for j in executors.inbox(self.db, actor, now=self.now())["assignments"] if j["task_id"] == tid)
        self.svc.apply(
            actor=actor,
            idempotency_key=f"claim-{job['assignment_id']}",
            operations=[{
                "op": "executor_receipt", "assignment_id": job["assignment_id"],
                "action": "claim", "evidence_type": "system",
            }],
        )
        return tid, job["assignment_id"]

    def save_chk(self, actor: ActorContext, aid: str, next_action: str, *, blockers=None, key: str = "chk"):
        return self.svc.apply(
            actor=actor,
            idempotency_key=key,
            operations=[{
                "op": "executor_checkpoint",
                "assignment_id": aid,
                "next_action": next_action,
                "completed_steps": ["step done"],
                "blockers": blockers or [],
                "evidence_type": "reported_third_party",
            }],
        )[0]

    def test_loop_policy_presets_and_persistence(self):
        self.assertGreaterEqual(schema_version(self.db), 21)
        org_pol = policy_for_mode("org", workspace_id="work")
        self.assertFalse(org_pol.loop_policy.auto_continue_enabled)
        self.assertEqual(org_pol.loop_policy.max_auto_continues, 3)
        self.assertEqual(org_pol.loop_policy.continue_cooldown_seconds, 30)
        self.assertEqual(org_pol.loop_policy.max_task_elapsed_seconds, 3600)
        self.assertFalse(org_pol.loop_policy.fallback_executor_on_stuck)

        solo_pol = policy_for_mode("solo", workspace_id="work")
        self.assertTrue(solo_pol.loop_policy.auto_continue_enabled)
        self.assertEqual(solo_pol.loop_policy.max_auto_continues, 5)
        self.assertEqual(solo_pol.loop_policy.continue_cooldown_seconds, 15)
        self.assertEqual(solo_pol.loop_policy.max_task_elapsed_seconds, 5400)
        self.assertTrue(solo_pol.loop_policy.fallback_executor_on_stuck)

        updated = set_workspace_policy(
            self.db, "work", governance_mode="solo",
            loop_policy={"max_auto_continues": 4, "continue_cooldown_seconds": 20},
        )
        self.assertEqual(updated.loop_policy.max_auto_continues, 4)
        self.assertEqual(updated.loop_policy.continue_cooldown_seconds, 20)
        self.assertTrue(updated.loop_policy.auto_continue_enabled)
        with read_snapshot(self.db) as conn:
            reloaded = load_workspace_policy(conn, "work")
        self.assertEqual(reloaded.loop_policy, updated.loop_policy)

        with self.assertRaises(InvalidOperation):
            LoopPolicy.for_mode("solo", {"max_stuck_repeats": 0})
        with self.assertRaises(InvalidOperation):
            LoopPolicy.for_mode("solo", {"auto_continue_enabled": "yes"})

    def test_org_mode_disables_auto_continue_by_default(self):
        tid, aid = self.create_and_claim("Org task", key="org1")
        self.save_chk(self.dev1, aid, "continue next step", key="chk-org1")
        res = self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-org1",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid, "action": "report",
                "text": "wrapped up on time_budget", "final": False, "failed": False,
                "stop_reason": "time_budget", "git_head": "aaa111", "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(res["auto_continue"]["status"], "disabled")
        self.assertEqual(executors.inbox(self.db, self.dev1, now=self.now())["assignments"], [])
        with closing(connect(self.db)) as c:
            cnt = c.execute("SELECT auto_continue_count FROM tasks WHERE id=?", (tid,)).fetchone()[0]
        self.assertEqual(cnt, 0)

    def test_time_budget_and_context_near_limit_auto_continue_with_cooldown_and_host_lane_isolation(self):
        set_workspace_policy(self.db, "work", governance_mode="solo")
        tid, aid1 = self.create_and_claim("Solo multi-baton task", key="solo1")
        self.save_chk(self.dev1, aid1, "finish phase 2", key="chk-s1")

        # Baton 1 wraps up on time_budget -> schedules workbench.continue with 15s cooldown
        r1 = self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-s1",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid1, "action": "report",
                "text": "part 1 complete", "final": False, "failed": False,
                "stop_reason": "time_budget", "git_head": "commit-1", "changed_files_digest": "d1",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        ac1 = r1["auto_continue"]
        self.assertEqual(ac1["status"], "scheduled")
        self.assertEqual(ac1["auto_continue_count"], 1)
        self.assertEqual(ac1["stop_reason"], "time_budget")
        aid2 = ac1["wake_event_id"]

        # During 15s cooldown: hidden from inbox and claiming directly fails
        self.assertEqual(executors.inbox(self.db, self.dev1, now=self.now())["assignments"], [])
        with self.assertRaises(InvalidOperation):
            self.svc.apply(
                actor=self.dev1,
                idempotency_key="early-claim",
                operations=[{
                    "op": "executor_receipt", "assignment_id": aid2, "action": "claim", "evidence_type": "system",
                }],
            )

        # Advance past cooldown: appears in executor inbox as workbench.continue, NEVER claimed by Host Dispatcher
        self.advance(16)
        disp = Dispatcher(self.db, host=None, clock=self.now)
        self.assertIsNone(disp.claim("work"))

        jobs = executors.inbox(self.db, self.dev1, now=self.now())["assignments"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["assignment_id"], aid2)
        self.assertEqual(jobs[0]["origin"], "workbench.continue")

        # Baton 2 claims and wraps up on context_near_limit -> schedules baton 3
        self.svc.apply(
            actor=self.dev1,
            idempotency_key="claim-2",
            operations=[{"op": "executor_receipt", "assignment_id": aid2, "action": "claim", "evidence_type": "system"}],
        )
        self.save_chk(self.dev1, aid2, "finish phase 3", key="chk-s2")
        r2 = self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-s2",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid2, "action": "report",
                "text": "part 2 complete", "final": False, "failed": False,
                "stop_reason": "coordinator_wrap_up:context_near_limit:96.2%",
                "git_head": "commit-2", "changed_files_digest": "d2",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(r2["auto_continue"]["status"], "scheduled")
        self.assertEqual(r2["auto_continue"]["stop_reason"], "context_near_limit")
        self.assertEqual(r2["auto_continue"]["auto_continue_count"], 2)
        self.assertEqual(r2["auto_continue"]["stuck_repeat_count"], 0)

    def test_blockers_prevent_auto_continue(self):
        set_workspace_policy(self.db, "work", governance_mode="solo")
        tid, aid = self.create_and_claim("Blocked task", key="blk1")
        self.save_chk(self.dev1, aid, "waiting on external key", blockers=["missing API key"], key="chk-blk")
        res = self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-blk",
            operations=[{
                "op": "executor_receipt", "assignment_id": aid, "action": "report",
                "text": "blocked on key", "final": False, "failed": False,
                "stop_reason": "time_budget", "git_head": "h1", "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(res["auto_continue"]["status"], "skipped")
        self.assertEqual(res["auto_continue"]["reason"], "has_blockers")
        self.advance(60)
        self.assertEqual(executors.inbox(self.db, self.dev1, now=self.now())["assignments"], [])

    def test_budget_circuit_breaker_halts_at_max_auto_continues_and_notifies_owner(self):
        set_workspace_policy(
            self.db, "work", governance_mode="solo",
            loop_policy={"max_auto_continues": 2, "continue_cooldown_seconds": 10},
        )
        tid, aid = self.create_and_claim("Budget cap task", key="cap1")
        for idx in range(1, 4):
            self.save_chk(self.dev1, aid, f"step {idx + 1}", key=f"chk-cap-{idx}")
            res = self.svc.apply(
                actor=self.dev1,
                idempotency_key=f"rep-cap-{idx}",
                operations=[{
                    "op": "executor_receipt", "assignment_id": aid, "action": "report",
                    "text": f"done step {idx}", "final": False, "failed": False,
                    "stop_reason": "time_budget", "git_head": f"head-{idx}",
                    "evidence_type": "reported_third_party",
                }],
            )[0]
            ac = res["auto_continue"]
            if idx <= 2:
                self.assertEqual(ac["status"], "scheduled")
                aid = ac["wake_event_id"]
                self.advance(15)
                self.svc.apply(
                    actor=self.dev1,
                    idempotency_key=f"claim-cap-{idx}",
                    operations=[{"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"}],
                )
            else:
                self.assertEqual(ac["status"], "halted")
                self.assertEqual(ac["halt_reason"], "max_auto_continues")

        self.advance(30)
        self.assertEqual(executors.inbox(self.db, self.dev1, now=self.now())["assignments"], [])
        with closing(connect(self.db)) as c:
            ev = c.execute(
                "SELECT kind, after_json FROM task_events WHERE task_id=? AND kind='loop_halted'", (tid,)
            ).fetchone()
            ob = c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE task_id=? AND dedupe_key LIKE 'loop-halt:%'", (tid,)
            ).fetchone()
        self.assertIsNotNone(ev)
        self.assertEqual(json.loads(ev["after_json"])["halt_reason"], "max_auto_continues")
        self.assertIsNotNone(ob)
        self.assertIn("预算熔断", json.loads(ob["payload_json"])["text"])

    def test_zero_progress_circuit_breaker_and_single_fallback_executor_switch(self):
        set_workspace_policy(
            self.db, "work", governance_mode="solo",
            loop_policy={"max_auto_continues": 10, "max_stuck_repeats": 2, "continue_cooldown_seconds": 5},
        )
        # Part A: Single coding executor (reviewer excluded from coding fallback) -> halts on 2nd repeat (3rd identical fp)
        tid, aid = self.create_and_claim("Stuck single exec", key="stk1")
        same_fp = compute_progress_fingerprint("deadbeef", "same-diff", "AssertionError")
        for idx in range(1, 4):
            self.save_chk(self.dev1, aid, "retry fix", key=f"chk-stk-{idx}")
            res = self.svc.apply(
                actor=self.dev1,
                idempotency_key=f"rep-stk-{idx}",
                operations=[{
                    "op": "executor_receipt", "assignment_id": aid, "action": "report",
                    "text": f"attempt {idx}", "final": False, "failed": False,
                    "stop_reason": "time_budget", "progress_fingerprint": same_fp,
                    "evidence_type": "reported_third_party",
                }],
            )[0]
            ac = res["auto_continue"]
            if idx < 3:
                self.assertEqual(ac["status"], "scheduled")
                aid = ac["wake_event_id"]
                self.advance(10)
                self.svc.apply(
                    actor=self.dev1,
                    idempotency_key=f"claim-stk-{idx}",
                    operations=[{"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"}],
                )
            else:
                self.assertEqual(ac["status"], "halted")
                self.assertEqual(ac["halt_reason"], "stuck_no_progress")
                self.assertEqual(ac["stuck_repeat_count"], 2)

        # Part B: With a second coding executor registered -> allows ONE fallback switch, then halts if still stuck
        executors.register(self.db, "work", "dev2", "Dev 2", "B" * 40)
        dev2 = ActorContext("work", "dev2", "editor", "executor")
        tid2, aid2 = self.create_and_claim("Stuck with fallback", key="stk2")
        for idx in range(1, 5):
            cur_actor = dev2 if idx == 4 else self.dev1
            self.save_chk(cur_actor, aid2, "retry fix", key=f"chk-fb-{idx}")
            res = self.svc.apply(
                actor=cur_actor,
                idempotency_key=f"rep-fb-{idx}",
                operations=[{
                    "op": "executor_receipt", "assignment_id": aid2, "action": "report",
                    "text": f"attempt {idx}", "final": False, "failed": False,
                    "stop_reason": "time_budget", "progress_fingerprint": same_fp,
                    "evidence_type": "reported_third_party",
                }],
            )[0]
            ac = res["auto_continue"]
            if idx in (1, 2):
                self.assertEqual(ac["status"], "scheduled")
                self.assertIsNone(ac["fallback_switched_to"])
                aid2 = ac["wake_event_id"]
                self.advance(10)
                self.svc.apply(
                    actor=self.dev1,
                    idempotency_key=f"claim-fb-{idx}",
                    operations=[{"op": "executor_receipt", "assignment_id": aid2, "action": "claim", "evidence_type": "system"}],
                )
            elif idx == 3:
                # 2nd stuck repeat triggers ONE fallback switch to dev2 with cross_device_handoff=True
                self.assertEqual(ac["status"], "scheduled")
                self.assertEqual(ac["fallback_switched_to"], "dev2")
                aid2 = ac["wake_event_id"]
                self.advance(10)
                jobs2 = executors.inbox(self.db, dev2, now=self.now())["assignments"]
                self.assertEqual(len(jobs2), 1)
                self.assertTrue(jobs2[0]["cross_device_handoff"])
                self.svc.apply(
                    actor=dev2,
                    idempotency_key="claim-fb-dev2",
                    operations=[{"op": "executor_receipt", "assignment_id": aid2, "action": "claim", "evidence_type": "system"}],
                )
            else:
                # dev2 also made zero progress -> immediate halt!
                self.assertEqual(ac["status"], "halted")
                self.assertEqual(ac["halt_reason"], "stuck_no_progress")

    def test_patrol_reconciles_graceful_context_near_limit_wrap_up(self):
        set_workspace_policy(self.db, "work", governance_mode="solo")
        tid, aid = self.create_and_claim("Patrol wrap_up continue", key="pat1")
        # 1. Context reaches 96% -> patrol issues wrap_up
        executors.record_heartbeat(
            self.db, self.dev1,
            {
                "status": "busy", "wake_enabled": True,
                "active_assignment_id": aid, "active_task_id": tid,
                "run_telemetry": {
                    "elapsed_seconds": 200, "step_count": 8, "idle_seconds": 10,
                    "has_real_activity": True, "context_tokens": 192000,
                    "context_window": 200000, "context_percent": 96.0, "phase": "main",
                },
            },
            now=self.now(),
        )
        p1 = patrol_workspace(self.db, "work", now=self.now())
        self.assertEqual(len(p1["intervened"]), 1)
        self.assertEqual(p1["intervened"][0]["action"], "wrap_up")

        # 2. Executor acks wrap_up, saves checkpoint, returns idle without calling report(stop_reason=...)
        self.advance(30)
        self.save_chk(self.dev1, aid, "continue after context reset", key="chk-pat1")
        executors.record_heartbeat(
            self.db, self.dev1,
            {"status": "idle", "wake_enabled": True, "ack_control_assignment_id": aid},
            now=self.now(),
        )
        p2 = patrol_workspace(self.db, "work", now=self.now())
        self.assertEqual(len(p2["continued"]), 1)
        self.assertEqual(p2["continued"][0]["status"], "scheduled")
        self.assertEqual(p2["continued"][0]["stop_reason"], "context_near_limit")

        # Idempotent: running patrol again does NOT schedule a second continue
        self.advance(5)
        p3 = patrol_workspace(self.db, "work", now=self.now())
        self.assertEqual(p3["continued"], [])

    def test_dependency_auto_unlock_chain_and_parent_deliverable_requires_owner_accept(self):
        set_workspace_policy(self.db, "work", governance_mode="solo")
        reviewer = ActorContext("work", "reviewer", "editor", "executor")

        # Create project + A(internal_step, READY) -> B(internal_step, BLOCKED) -> Parent(deliverable, BLOCKED)
        created = self.svc.apply(
            actor=self.owner,
            idempotency_key="chain-setup",
            operations=[
                {"op": "create_project", "ref": "prj", "title": "SelfLoopProj", "evidence_type": "explicit_user",
                 "source_ref": "owner:test", "reason": "proj"},
                {"op": "create_task", "ref": "stepA", "title": "Step A: schema", "state": "READY",
                 "step_kind": "internal_step", "project_id": "$prj",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "step A"},
                {"op": "create_task", "ref": "stepB", "title": "Step B: service", "state": "BLOCKED",
                 "step_kind": "internal_step", "project_id": "$prj",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "waits on A"},
                {"op": "create_task", "ref": "parent", "title": "Parent: Release Feature", "state": "BLOCKED",
                 "step_kind": "deliverable", "project_id": "$prj",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "waits on B"},
                {"op": "add_dependency", "task_id": "$stepB", "kind": "prerequisite_task",
                 "related_task_id": "$stepA", "awaited_outcome": "Step A verified",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "A before B"},
                {"op": "add_dependency", "task_id": "$parent", "kind": "prerequisite_task",
                 "related_task_id": "$stepB", "awaited_outcome": "Step B verified",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "B before Parent"},
                {"op": "assign_responsibility", "task_id": "$stepA", "executor_id": "dev1",
                 "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_bounded",
                 "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "a"},
                {"op": "assign_responsibility", "task_id": "$stepB", "executor_id": "dev1",
                 "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_bounded",
                 "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "b"},
                {"op": "assign_responsibility", "task_id": "$parent", "executor_id": "dev1",
                 "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_bounded",
                 "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "p"},
            ],
        )
        tid_a = created[1]["task_id"]
        tid_b = created[2]["task_id"]
        tid_p = created[3]["task_id"]

        # Only Step A is in dev1 inbox initially (Step B and Parent are BLOCKED)
        inbox0 = executors.inbox(self.db, self.dev1, now=self.now())["assignments"]
        self.assertEqual([j["task_id"] for j in inbox0], [tid_a])
        aid_a = inbox0[0]["assignment_id"]

        # Step A claims, submits code deliverable, finishes report -> Auto-Reviewer passes A
        self.svc.apply(actor=self.dev1, idempotency_key="claim-a", operations=[
            {"op": "executor_receipt", "assignment_id": aid_a, "action": "claim", "evidence_type": "system"},
        ])
        sub_a = self.svc.apply(actor=self.dev1, idempotency_key="sub-a", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid_a, "title": "Schema migration",
             "artifact_ref": "git:repo@a1", "kind": "code", "executor_model": "claude-opus-5-5-high",
             "evidence_type": "reported_third_party"},
        ])[0]
        self.svc.apply(actor=self.dev1, idempotency_key="rep-a", operations=[
            {"op": "executor_receipt", "assignment_id": aid_a, "action": "report",
             "text": "Step A done", "final": True, "evidence_type": "reported_third_party"},
        ])
        # While A is still in_review, Step B MUST remain BLOCKED
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid_b)["task"]["state"], "BLOCKED")

        # Reviewer passes Step A -> step_verified + unlocks Step B -> READY + wakes dev1 (Parent still BLOCKED)
        rev_a = self.svc.apply(actor=reviewer, idempotency_key="rev-a", operations=[
            {"op": "executor_receipt", "assignment_id": sub_a["review_wake_event_id"], "action": "claim", "evidence_type": "system"},
            {"op": "executor_submit_review", "assignment_id": sub_a["review_wake_event_id"],
             "verdict": "passed", "summary": "Schema looks clean",
             "checks": [{"item": "sql", "result": "pass", "evidence": "sqlite3 pragma ok"}],
             "issues": [], "reviewer_model": "gemini-4-carbon-medium", "evidence_type": "reported_third_party"},
        ])[1]
        self.assertTrue(rev_a["step_verified"])
        self.assertFalse(rev_a["owner_notified"])
        self.assertEqual([u["task_id"] for u in rev_a["unlocked_tasks"]], [tid_b])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid_b)["task"]["state"], "READY")
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid_p)["task"]["state"], "BLOCKED")

        # Step B is now in dev1 inbox with origin='workbench.assignment'
        inbox1 = executors.inbox(self.db, self.dev1, now=self.now())["assignments"]
        self.assertEqual([j["task_id"] for j in inbox1], [tid_b])
        self.assertEqual(inbox1[0]["origin"], "workbench.assignment")
        aid_b = inbox1[0]["assignment_id"]

        # Step B claims, submits code deliverable, finishes report -> Auto-Reviewer passes B -> unlocks Parent!
        self.svc.apply(actor=self.dev1, idempotency_key="claim-b", operations=[
            {"op": "executor_receipt", "assignment_id": aid_b, "action": "claim", "evidence_type": "system"},
        ])
        sub_b = self.svc.apply(actor=self.dev1, idempotency_key="sub-b", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid_b, "title": "Service layer",
             "artifact_ref": "git:repo@b2", "kind": "code", "executor_model": "claude-opus-5-5-high",
             "evidence_type": "reported_third_party"},
        ])[0]
        self.svc.apply(actor=self.dev1, idempotency_key="rep-b", operations=[
            {"op": "executor_receipt", "assignment_id": aid_b, "action": "report",
             "text": "Step B done", "final": True, "evidence_type": "reported_third_party"},
        ])
        rev_b = self.svc.apply(actor=reviewer, idempotency_key="rev-b", operations=[
            {"op": "executor_receipt", "assignment_id": sub_b["review_wake_event_id"], "action": "claim", "evidence_type": "system"},
            {"op": "executor_submit_review", "assignment_id": sub_b["review_wake_event_id"],
             "verdict": "passed", "summary": "Service tests pass",
             "checks": [{"item": "pytest", "result": "pass", "evidence": "all service tests ok"}],
             "issues": [], "reviewer_model": "gemini-4-carbon-medium", "evidence_type": "reported_third_party"},
        ])[1]
        self.assertTrue(rev_b["step_verified"])
        self.assertEqual([u["task_id"] for u in rev_b["unlocked_tasks"]], [tid_p])

        parent_view = self.svc.read(actor=self.owner, task_id=tid_p)
        self.assertEqual(parent_view["task"]["state"], "READY")
        self.assertIn("Step B: service", parent_view["task"]["done_summary"])

        # Parent (deliverable) claims, submits final deliverable -> Auto-Reviewer passes Parent
        inbox2 = executors.inbox(self.db, self.dev1, now=self.now())["assignments"]
        self.assertEqual([j["task_id"] for j in inbox2], [tid_p])
        aid_p = inbox2[0]["assignment_id"]
        self.svc.apply(actor=self.dev1, idempotency_key="claim-p", operations=[
            {"op": "executor_receipt", "assignment_id": aid_p, "action": "claim", "evidence_type": "system"},
        ])
        sub_p = self.svc.apply(actor=self.dev1, idempotency_key="sub-p", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid_p, "title": "Final Feature Release",
             "artifact_ref": "git:repo@p3", "kind": "code", "executor_model": "claude-opus-5-5-high",
             "evidence_type": "reported_third_party"},
        ])[0]
        did_p = sub_p["deliverable_id"]
        self.svc.apply(actor=self.dev1, idempotency_key="rep-p", operations=[
            {"op": "executor_receipt", "assignment_id": aid_p, "action": "report",
             "text": "Release ready", "final": True, "evidence_type": "reported_third_party"},
        ])
        rev_p = self.svc.apply(actor=reviewer, idempotency_key="rev-p", operations=[
            {"op": "executor_receipt", "assignment_id": sub_p["review_wake_event_id"], "action": "claim", "evidence_type": "system"},
            {"op": "executor_submit_review", "assignment_id": sub_p["review_wake_event_id"],
             "verdict": "passed", "summary": "Release fully verified",
             "checks": [{"item": "e2e", "result": "pass", "evidence": "e2e suite ok"}],
             "issues": [], "reviewer_model": "gemini-4-carbon-medium", "evidence_type": "reported_third_party"},
        ])[1]

        # CORE RED LINE: Parent (deliverable) MUST NOT auto-verify or auto-close;
        # in solo mode batch_low_risk_passed=True routes clean passed items into batch_bucket without per-item ping.
        self.assertFalse(rev_p["step_verified"])
        self.assertEqual(rev_p["acceptance_bucket"], "batch_bucket")
        self.assertFalse(rev_p["owner_notified"])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid_p)["task"]["state"], "WAITING")

        # Executors (dev1 or reviewer) attempting to self-sign ACCEPTED MUST raise Forbidden!
        for rogue in (self.dev1, reviewer):
            with self.assertRaises(Forbidden):
                self.svc.apply(actor=rogue, idempotency_key=f"rogue-confirm-{rogue.principal_id}", operations=[
                    {"op": "owner_confirm_and_close", "deliverable_id": did_p,
                     "evidence_type": "explicit_user", "source_ref": "fake"},
                ])
            with self.assertRaises(Forbidden):
                self.svc.apply(actor=rogue, idempotency_key=f"rogue-upd-{rogue.principal_id}", operations=[
                    {"op": "update_deliverable", "deliverable_id": did_p, "status": "ACCEPTED",
                     "expected_version": self.svc.read(actor=self.owner, task_id=tid_p)["task"]["version"],
                     "evidence_type": "explicit_user", "source_ref": "fake", "reason": "self sign"},
                ])

        # Owner performs final one-click sign-off -> ACCEPTED + DONE
        closed = self.svc.apply(actor=self.owner, idempotency_key="owner-sign-p", operations=[
            {"op": "owner_confirm_and_close", "deliverable_id": did_p, "evidence_type": "explicit_user"},
        ])[0]
        self.assertEqual(closed["status"], "ACCEPTED")
        self.assertTrue(closed["closed"])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid_p)["task"]["state"], "DONE")

    def test_internal_step_with_high_issue_or_org_mode_does_not_auto_verify(self):
        reviewer = ActorContext("work", "reviewer", "editor", "executor")
        # 1. In org mode: internal_step passing review still requires owner notice & does NOT auto-verify
        res = self.svc.apply(actor=self.owner, idempotency_key="org-step", operations=[
            {"op": "create_project", "ref": "prj", "title": "OrgProj", "evidence_type": "explicit_user",
             "source_ref": "owner:test", "reason": "p"},
            {"op": "create_task", "ref": "s1", "title": "Org internal step", "state": "READY",
             "step_kind": "internal_step", "project_id": "$prj",
             "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "s1"},
            {"op": "assign_responsibility", "task_id": "$s1", "executor_id": "dev1",
             "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_bounded",
             "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "a"},
        ])
        tid_s1 = res[1]["task_id"]
        aid_s1 = next(j["assignment_id"] for j in executors.inbox(self.db, self.dev1, now=self.now())["assignments"] if j["task_id"] == tid_s1)
        self.svc.apply(actor=self.dev1, idempotency_key="claim-org-s1", operations=[
            {"op": "executor_receipt", "assignment_id": aid_s1, "action": "claim", "evidence_type": "system"},
        ])
        sub = self.svc.apply(actor=self.dev1, idempotency_key="sub-org-s1", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid_s1, "title": "Org step",
             "artifact_ref": "git:x@1", "kind": "code", "evidence_type": "reported_third_party"},
        ])[0]
        rev = self.svc.apply(actor=reviewer, idempotency_key="rev-org-s1", operations=[
            {"op": "executor_receipt", "assignment_id": sub["review_wake_event_id"], "action": "claim", "evidence_type": "system"},
            {"op": "executor_submit_review", "assignment_id": sub["review_wake_event_id"],
             "verdict": "passed", "summary": "ok", "issues": [], "evidence_type": "reported_third_party"},
        ])[1]
        self.assertFalse(rev["step_verified"])
        self.assertTrue(rev["owner_notified"])

        # 2. In solo mode, if a high-severity issue is attached -> does NOT auto-verify!
        set_workspace_policy(self.db, "work", governance_mode="solo")
        res2 = self.svc.apply(actor=self.owner, idempotency_key="solo-high", operations=[
            {"op": "create_task", "ref": "s2", "title": "Solo step with high issue", "state": "READY",
             "step_kind": "internal_step", "project_id": res[0]["project_id"],
             "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "s2"},
            {"op": "assign_responsibility", "task_id": "$s2", "executor_id": "dev1",
             "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_bounded",
             "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "a"},
        ])
        tid_s2 = res2[0]["task_id"]
        aid_s2 = next(j["assignment_id"] for j in executors.inbox(self.db, self.dev1, now=self.now())["assignments"] if j["task_id"] == tid_s2)
        self.svc.apply(actor=self.dev1, idempotency_key="claim-s2", operations=[
            {"op": "executor_receipt", "assignment_id": aid_s2, "action": "claim", "evidence_type": "system"},
        ])
        sub2 = self.svc.apply(actor=self.dev1, idempotency_key="sub-s2", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid_s2, "title": "High risk step",
             "artifact_ref": "git:x@2", "kind": "code", "evidence_type": "reported_third_party"},
        ])[0]
        rev2 = self.svc.apply(actor=reviewer, idempotency_key="rev-s2", operations=[
            {"op": "executor_receipt", "assignment_id": sub2["review_wake_event_id"], "action": "claim", "evidence_type": "system"},
            {"op": "executor_submit_review", "assignment_id": sub2["review_wake_event_id"],
             "verdict": "passed", "summary": "has high risk",
             "checks": [{"item": "tests", "result": "pass", "evidence": "unit tests ok"}],
             "issues": [{"severity": "high", "title": "Potential race"}],
             "evidence_type": "reported_third_party"},
        ])[1]
        self.assertFalse(rev2["step_verified"])
        self.assertTrue(rev2["owner_notified"])


if __name__ == "__main__":
    unittest.main()
