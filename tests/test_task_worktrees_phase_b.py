"""Server integration tests for ADR-0008 Phase B
(Schema v33 task_worktrees, APIs, dirty gate & review affinity).
"""

from __future__ import annotations

import io
import json
import secrets
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

import test_owner_console
from workdesk import DelegationProfileAdmin, worktrees
from workdesk.contracts import ActorContext
from workdesk.errors import Forbidden, InvalidOperation
from workdesk.executors import REPORT_WORK_CLASS, register
from workdesk.policy import set_workspace_policy
from workdesk.storage import schema_version


class TaskWorktreesPhaseBTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = test_owner_console.OwnerConsoleTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.now = "2026-12-23T08:00:00Z"
        self.f.app.clock = lambda: self.now
        self.f.app.tasks._clock = lambda: self.now

        self.tok_dev = secrets.token_urlsafe(40)
        self.tok_rev_ws = secrets.token_urlsafe(40)
        self.tok_rev_nas = secrets.token_urlsafe(40)
        register(self.f.db, "ws", "dev-ws", "WS Dev", self.tok_dev)
        register(self.f.db, "ws", "rev-ws", "WS Reviewer", self.tok_rev_ws)
        register(self.f.db, "ws", "rev-nas", "NAS Reviewer", self.tok_rev_nas)
        DelegationProfileAdmin(self.f.db, clock=lambda: self.now).publish(
            owner=self.f.app.owner_actor,
            work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_bounded",
            allowed_actions=[],
        )

    def _exec_post(self, token: str, route: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            self.f.base + route,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def _host_post(self, route: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            self.f.base + route,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.f.app.host_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def _create_assigned_task(self, title: str, key: str) -> tuple[str, str]:
        owner = self.f.app.owner_actor
        res = self.f.app.tasks.apply(
            actor=owner,
            idempotency_key=key,
            operations=[
                {
                    "op": "create_project",
                    "ref": "p",
                    "title": "Agent-WorkBench",
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "p",
                },
                {
                    "op": "create_task",
                    "ref": "t",
                    "title": title,
                    "state": "READY",
                    "project_id": "$p",
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "t",
                },
                {
                    "op": "assign_responsibility",
                    "task_id": "$t",
                    "executor_id": "dev-ws",
                    "work_class": REPORT_WORK_CLASS,
                    "autonomy_level": "agent_bounded",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "assign",
                },
            ],
        )
        return res[1]["task_id"], res[2]["wake_event_id"]

    def test_schema_v33_sync_intent_ops_and_client_kit_packaging(self) -> None:
        self.assertGreaterEqual(schema_version(self.f.db), 33)
        tid, aid = self._create_assigned_task("Phase B Worktree Sync", "wt-sync-1")

        # Heartbeat establishes host label for dev-ws
        st, _ = self._exec_post(
            self.tok_dev,
            "/v1/executor/heartbeat",
            {
                "status": "busy",
                "wake_enabled": True,
                "hostname": "Workstation-A",
                "active_assignment_id": aid,
                "active_task_id": tid,
            },
        )
        self.assertEqual(st, 200)

        # Executor cannot self-issue merge_requested or prune_requested (ADR-0003)
        st_forb, _ = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "state": "merge_requested",
            },
        )
        self.assertEqual(st_forb, 403)

        # Executor syncs active worktree metadata
        base_sha = "a" * 40
        head_sha = "b" * 40
        st, synced = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "host_id": "Workstation-A",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "worktree_path": f"/repos/.wb-worktrees/Agent-WorkBench/t-{tid}",
                "base_ref": "main",
                "base_sha": base_sha,
                "head_sha": head_sha,
                "dirty_count": 0,
                "diff_summary": "+42/-5 · 2 files",
                "diff_stat": {"files_changed": 2, "insertions": 42, "deletions": 5},
                "state": "active",
            },
        )
        self.assertEqual(st, 200)
        wt = synced["result"]["worktree"]
        self.assertEqual(wt["state"], "active")
        self.assertEqual(wt["host_id"], "Workstation-A")
        self.assertEqual(wt["head_sha"], head_sha)

        # Inbox surfaces worktree metadata on the task assignment
        st_inb, inb = self._exec_post(self.tok_dev, "/v1/executor/inbox", {})
        self.assertEqual(st_inb, 200)
        job = next(j for j in inb["result"]["assignments"] if j["assignment_id"] == aid)
        self.assertEqual(job["worktree"]["branch_name"], f"wb/t-{tid}")
        self.assertEqual(job["worktree"]["head_sha"], head_sha)

        # /api/owner/live-fleet exposes worktrees & summary counts
        fleet = json.loads(self.f.get("/api/owner/live-fleet", self.f.owner_auth))
        self.assertEqual(fleet["summary"]["active_worktrees"], 1)
        self.assertEqual(fleet["worktrees"][0]["branch_name"], f"wb/t-{tid}")

        # Host/owner issues merge_requested intent via /v1/worktrees/request
        st_req, req_res = self._host_post(
            "/v1/worktrees/request",
            {
                "workspace_id": "ws",
                "task_id": tid,
                "host_id": "Workstation-A",
                "action": "merge_ff",
                "reason": "owner approved merge",
            },
        )
        self.assertEqual(st_req, 200)
        self.assertEqual(req_res["result"]["worktree"]["state"], "merge_requested")
        self.assertEqual(req_res["result"]["worktree"]["requested_action"], "merge_ff")

        # Routine active sync from executor MUST NOT clobber pending merge_requested intent
        st_keep, kept = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "host_id": "Workstation-A",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "state": "active",
            },
        )
        self.assertEqual(st_keep, 200)
        self.assertEqual(kept["result"]["worktree"]["state"], "merge_requested")

        # Executor polls /v1/executor/worktree_ops and gets the pending merge op
        st_ops, ops_res = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_ops",
            {
                "host_id": "Workstation-A",
            },
        )
        self.assertEqual(st_ops, 200)
        self.assertEqual(len(ops_res["result"]["ops"]), 1)
        self.assertEqual(ops_res["result"]["ops"][0]["requested_action"], "merge_ff")

        # Executor acknowledges merged completion with clear_request=True
        st_done, done_res = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "host_id": "Workstation-A",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "head_sha": "c" * 40,
                "state": "merged",
                "clear_request": True,
            },
        )
        self.assertEqual(st_done, 200)
        self.assertEqual(done_res["result"]["worktree"]["state"], "merged")
        self.assertEqual(done_res["result"]["worktree"]["requested_action"], "")

        # Pending ops queue is now empty and worktree_merged audit event exists
        st_ops2, ops_res2 = self._exec_post(
            self.tok_dev, "/v1/executor/worktree_ops", {"host_id": "Workstation-A"}
        )
        self.assertEqual(st_ops2, 200)
        self.assertEqual(ops_res2["result"]["ops"], [])
        evs = self.f.q(
            "SELECT kind FROM task_events WHERE task_id=? AND kind LIKE 'worktree_%'", tid
        )
        self.assertIn(("worktree_merge_requested",), evs)
        self.assertIn(("worktree_merged",), evs)

        # Client kit zip must bundle worktree.py
        with urlopen(
            Request(
                self.f.base + "/devices/client.zip", headers={"Authorization": self.f.owner_auth}
            )
        ) as resp:
            names = ZipFile(io.BytesIO(resp.read())).namelist()
        self.assertIn("worktree.py", names)
        self.assertIn("wake_probes.py", names)

    def test_submit_deliverable_dirty_gate_and_review_host_affinity(self) -> None:
        set_workspace_policy(
            self.f.db,
            "ws",
            governance_mode="solo",
            review_policy={
                "enabled": True,
                "auto_review_kinds": ["code", "deploy"],
                "project_device_priorities": {
                    "pool:review": ["rev-nas", "rev-ws"],
                },
            },
        )
        # All three online: dev-ws & rev-ws share Workstation-A; rev-nas is on NAS-Box
        for tok, host, caps in (
            (self.tok_dev, "Workstation-A", {}),
            (self.tok_rev_ws, "Workstation-A", {"review_only": True, "roles": ["review"]}),
            (self.tok_rev_nas, "NAS-Box", {"review_only": True, "roles": ["review"]}),
        ):
            st, _ = self._exec_post(
                tok,
                "/v1/executor/heartbeat",
                {
                    "status": "idle",
                    "wake_enabled": True,
                    "hostname": host,
                    "capabilities": caps,
                },
            )
            self.assertEqual(st, 200)

        tid, aid = self._create_assigned_task("Implement parser", "wt-rev-1")
        st_c, _ = self._exec_post(
            self.tok_dev,
            "/v1/executor/claim",
            {
                "assignment_id": aid,
                "idempotency_key": "claim-wt-rev-1",
            },
        )
        self.assertEqual(st_c, 200)

        # Sync active UNPUSHED worktree on Workstation-A
        head_sha = "d" * 40
        st_s, _ = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "host_id": "Workstation-A",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "worktree_path": f"/repos/.wb-worktrees/Agent-WorkBench/t-{tid}",
                "base_sha": "a" * 40,
                "head_sha": head_sha,
                "remote_pushed_sha": "",
                "dirty_count": 0,
                "state": "active",
            },
        )
        self.assertEqual(st_s, 200)

        # Dirty worktree_evidence MUST be rejected by server defense-in-depth gate
        st_dirty, dirty_body = self._exec_post(
            self.tok_dev,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "dlv-dirty-1",
                "assignment_id": aid,
                "title": "Parser patch",
                "artifact_ref": f"wb/t-{tid}",
                "kind": "code",
                "worktree_evidence": {"branch_name": f"wb/t-{tid}", "dirty_count": 3},
            },
        )
        self.assertEqual(st_dirty, 422)
        self.assertIn("脏文件", json.dumps(dirty_body, ensure_ascii=False))

        # Clean worktree_evidence advances worktree to awaiting_review and dispatches review
        st_ok, ok_body = self._exec_post(
            self.tok_dev,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "dlv-clean-1",
                "assignment_id": aid,
                "title": "Parser patch",
                "artifact_ref": f"wb/t-{tid}",
                "kind": "code",
                "worktree_evidence": {
                    "repo_key": "Agent-WorkBench",
                    "branch_name": f"wb/t-{tid}",
                    "base_sha": "a" * 40,
                    "head_sha": head_sha,
                    "remote_pushed_sha": "",
                    "dirty_count": 0,
                    "diff_summary": "+30/-2 · 1 files",
                    "test_exit_code": 0,
                },
            },
        )
        self.assertEqual(st_ok, 200)
        wts = worktrees.list_task_worktrees(self.f.db, "ws", task_id=tid)
        self.assertEqual(wts[0]["state"], "awaiting_review")
        self.assertEqual(wts[0]["diff_summary"], "+30/-2 · 1 files")

        # Unpushed branch -> host affinity prefers same-host rev-ws over remote rev-nas!
        _, inb_ws = self._exec_post(self.tok_rev_ws, "/v1/executor/inbox", {})
        _, inb_nas = self._exec_post(self.tok_rev_nas, "/v1/executor/inbox", {})
        ws_revs = [
            j for j in inb_ws["result"]["assignments"] if j.get("origin") == "workbench.review"
        ]
        nas_revs = [
            j for j in inb_nas["result"]["assignments"] if j.get("origin") == "workbench.review"
        ]
        self.assertEqual(len(ws_revs), 1)
        self.assertEqual(
            ws_revs[0]["worktree"]["worktree_path"], f"/repos/.wb-worktrees/Agent-WorkBench/t-{tid}"
        )
        self.assertEqual(len(nas_revs), 0)

        # Once branch IS pushed (remote_pushed_sha set), top-priority rev-nas takes over!
        st_push, _ = self._exec_post(
            self.tok_dev,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "host_id": "Workstation-A",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "head_sha": head_sha,
                "remote_pushed_sha": head_sha,
                "state": "awaiting_review",
            },
        )
        self.assertEqual(st_push, 200)
        _, inb_nas2 = self._exec_post(self.tok_rev_nas, "/v1/executor/inbox", {})
        _, inb_ws2 = self._exec_post(self.tok_rev_ws, "/v1/executor/inbox", {})
        nas_revs2 = [
            j for j in inb_nas2["result"]["assignments"] if j.get("origin") == "workbench.review"
        ]
        ws_revs2 = [
            j for j in inb_ws2["result"]["assignments"] if j.get("origin") == "workbench.review"
        ]
        self.assertEqual(len(nas_revs2), 1)
        self.assertEqual(nas_revs2[0]["worktree"]["remote_pushed_sha"], head_sha)
        self.assertEqual(len(ws_revs2), 0)

    def test_worktrees_list_host_endpoint_and_errors(self) -> None:
        tid, _ = self._create_assigned_task("Error checks", "wt-err-1")
        st_list, listed = self._host_post(
            "/v1/worktrees/list", {"workspace_id": "ws", "task_id": tid}
        )
        self.assertEqual(st_list, 200)
        self.assertEqual(listed["result"]["worktrees"], [])

        # Requesting action on non-existent worktree -> 404
        st_nf, _ = self._host_post(
            "/v1/worktrees/request",
            {
                "workspace_id": "ws",
                "task_id": tid,
                "action": "merge_ff",
            },
        )
        self.assertEqual(st_nf, 404)

        # Non-executor actor calling sync_worktree directly -> Forbidden
        with self.assertRaises(Forbidden):
            worktrees.sync_worktree(
                self.f.db,
                ActorContext("ws", "owner", "owner", "dashboard"),
                {"task_id": tid, "repo_key": "r", "branch_name": "wb/t-1"},
            )
        with self.assertRaises(InvalidOperation):
            worktrees.request_worktree_action(
                self.f.db, "ws", task_id=tid, action="force_push_main"
            )


if __name__ == "__main__":
    unittest.main()
