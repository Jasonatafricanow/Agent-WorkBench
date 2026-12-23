"""End-to-end tests for ADR-0008 Phase C:
patrol worktree governance, Telegram cards, /devices & Mobile Hub controls.
"""

from __future__ import annotations

import json
import re
import secrets
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import test_owner_console
from workdesk import DelegationProfileAdmin, patrol, worktrees
from workdesk.executors import REPORT_WORK_CLASS, register
from workdesk.outbox_dispatcher import build_telegram_reply_markup
from workdesk.policy import set_workspace_policy
from workdesk.status import build_status
from workdesk.storage import write_transaction

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


class WorktreeGovernancePhaseCTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = test_owner_console.OwnerConsoleTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.now = "2026-12-23T12:00:00Z"
        self.f.app.clock = lambda: self.now
        self.f.app.tasks._clock = lambda: self.now

        self.tok_a = secrets.token_urlsafe(40)
        self.tok_b = secrets.token_urlsafe(40)
        self.tok_rev = secrets.token_urlsafe(40)
        register(self.f.db, "ws", "dev-a", "Dev A", self.tok_a)
        register(self.f.db, "ws", "dev-b", "Dev B", self.tok_b)
        register(self.f.db, "ws", "rev-a", "Reviewer A", self.tok_rev)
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

    def _mobile_get(self, path: str) -> dict:
        req = Request(self.f.base + path, headers={"Authorization": self.f.owner_auth})
        with urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _mobile_post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            self.f.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {test_owner_console.OWNER_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def _create_task(
        self, title: str, key: str, *, state: str = "READY", assign: bool = True
    ) -> tuple[str, str | None]:
        owner = self.f.app.owner_actor
        ops: list[dict] = [
            {
                "op": "create_task",
                "ref": "t",
                "title": title,
                "state": state,
                "evidence_type": "explicit_user",
                "source_ref": "owner:test",
                "reason": "test",
            },
        ]
        if assign:
            ops.append(
                {
                    "op": "assign_responsibility",
                    "task_id": "$t",
                    "executor_id": "dev-a",
                    "work_class": REPORT_WORK_CLASS,
                    "autonomy_level": "agent_bounded",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "assign",
                }
            )
        res = self.f.app.tasks.apply(actor=owner, idempotency_key=key, operations=ops)
        return res[0]["task_id"], (res[1]["wake_event_id"] if assign else None)

    def test_patrol_auto_prunes_overdue_protects_unknown_and_raises_status_attention(self) -> None:
        t_old_merged, _ = self._create_task("Old merged feature", "pc-1")
        t_fresh_merged, _ = self._create_task("Fresh merged feature", "pc-2")
        t_cancelled_old, _ = self._create_task("Old cancelled task", "pc-3", assign=False)
        t_unknown, w_unk = self._create_task("Expired unknown lease task", "pc-4")
        t_conflict, _ = self._create_task("Conflicted HEAD task", "pc-5")

        # Cancel t_cancelled_old and backdate timestamps
        self.f.app.tasks.apply(
            actor=self.f.app.owner_actor,
            idempotency_key="pc-cancel-3",
            operations=[
                {
                    "op": "transition",
                    "task_id": t_cancelled_old,
                    "expected_version": 1,
                    "to": "CANCELLED",
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "no longer needed",
                }
            ],
        )

        # Register worktrees via API
        for tid, st_val, err in (
            (t_old_merged, "merged", ""),
            (t_fresh_merged, "merged", ""),
            (t_cancelled_old, "active", ""),
            (t_unknown, "active", ""),
            (t_conflict, "conflict", "HEAD mismatch: expected aaaa, found bbbb"),
        ):
            code, _ = self._exec_post(
                self.tok_a,
                "/v1/executor/worktree_sync",
                {
                    "task_id": tid,
                    "host_id": "Host-Alpha",
                    "repo_key": "Agent-WorkBench",
                    "branch_name": f"wb/t-{tid}",
                    "worktree_path": f"/repos/.wb-worktrees/Agent-WorkBench/t-{tid}",
                    "head_sha": "a" * 40,
                    "dirty_count": 1 if tid == t_unknown else 0,
                    "diff_summary": "+12/-3 · 2 files",
                    "state": st_val,
                    "last_error": err,
                },
            )
            self.assertEqual(code, 200)

        old_ts = "2026-12-22T00:00:00Z"  # 36h before self.now (past 24h grace)
        fresh_ts = "2026-12-23T10:30:00Z"  # 1.5h before self.now (within 24h grace)
        with write_transaction(self.f.db) as conn:
            conn.execute(
                "UPDATE task_worktrees SET updated_at=? WHERE task_id IN (?,?)",
                (old_ts, t_old_merged, t_cancelled_old),
            )
            conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (old_ts, t_cancelled_old))
            conn.execute(
                "UPDATE task_worktrees SET updated_at=? WHERE task_id=?", (fresh_ts, t_fresh_merged)
            )
            conn.execute(
                "UPDATE wake_events SET status='unknown', updated_at=? WHERE id=?",
                (fresh_ts, w_unk),
            )

        # Run patrol_workspace -> enforces all 3 Phase C rules
        res = patrol.patrol_workspace(self.f.db, "ws", now=self.now, auto_intervene=True)
        wt_res = res["worktrees"]
        pruned_tids = {x["task_id"] for x in wt_res["prune_scheduled"]}
        orphan_tids = {x["task_id"] for x in wt_res["orphans_flagged"]}
        conf_tids = {x["task_id"] for x in wt_res["conflicts_notified"]}

        self.assertEqual(pruned_tids, {t_old_merged, t_cancelled_old})
        self.assertEqual(orphan_tids, {t_unknown})
        self.assertEqual(conf_tids, {t_conflict})

        by_tid = {w["task_id"]: w for w in worktrees.list_task_worktrees(self.f.db, "ws")}
        self.assertEqual(by_tid[t_old_merged]["state"], "prune_requested")
        self.assertEqual(by_tid[t_old_merged]["requested_action"], "prune")
        self.assertEqual(by_tid[t_cancelled_old]["state"], "prune_requested")
        self.assertEqual(by_tid[t_fresh_merged]["state"], "merged")
        self.assertEqual(by_tid[t_unknown]["state"], "orphan_unknown")
        self.assertEqual(by_tid[t_unknown]["requested_action"], "")  # NEVER auto-pruned!
        self.assertEqual(by_tid[t_conflict]["state"], "conflict")

        # Outbox received deduped orphan & conflict Telegram decision cards
        ob_rows = self.f.q(
            "SELECT task_id, payload_json FROM delivery_outbox WHERE task_id IN (?,?)",
            t_unknown,
            t_conflict,
        )
        kinds_by_tid = {r[0]: json.loads(r[1])["kind"] for r in ob_rows}
        self.assertEqual(kinds_by_tid[t_unknown], "worktree_orphan")
        self.assertEqual(kinds_by_tid[t_conflict], "worktree_conflict")

        # Second patrol run is strictly idempotent (no duplicate conflict/orphan notices)
        res2 = patrol.patrol_workspace(self.f.db, "ws", now=self.now, auto_intervene=True)
        self.assertEqual(res2["worktrees"]["orphans_flagged"], [])
        self.assertEqual(res2["worktrees"]["conflicts_notified"], [])
        self.assertEqual(res2["worktrees"]["prune_scheduled"], [])

        # /status/v1 raises attention=1 and surfaces worktree alerts for LiteMonitor
        st_v1 = build_status(
            self.f.app.tasks,
            self.f.app.owner_actor,
            generated_at=self.now,
            host_seen_at=1000.0,
            now=1005.0,
            database=self.f.db,
        )
        self.assertEqual(st_v1["orphan_worktrees"], 1)
        self.assertEqual(st_v1["conflict_worktrees"], 1)
        self.assertEqual(st_v1["attention"], 1)
        self.assertIn("工作树异常2", st_v1["brief"])

    def test_telegram_worktree_markup_zero_emoji_and_review_enrichment(self) -> None:
        # 1. Orphan & conflict decision card buttons (zero emoji, <=64B, includes wb:fold)
        for kind in ("worktree_orphan", "worktree_conflict"):
            m = build_telegram_reply_markup({"kind": kind, "task_id": "task-99"})
            self.assertIsNotNone(m)
            cbs = [btn["callback_data"] for row in m["inline_keyboard"] for btn in row]
            self.assertIn("wb:wt:rs:task-99", cbs)
            self.assertIn("wb:wt:dc:task-99", cbs)
            self.assertIn("wb:t:task-99", cbs)
            self.assertIn("wb:fold", cbs)
            for row in m["inline_keyboard"]:
                for btn in row:
                    self.assertLessEqual(len(btn["callback_data"]), 64)
                    self.assertIsNone(_EMOJI_RE.search(btn["text"]))

        # 2. Deliverable review card with worktree_branch gets Accept & Merge + Discard Worktree row
        m_dlv = build_telegram_reply_markup(
            {
                "deliverable_id": "dlv-88",
                "task_id": "task-88",
                "verdict": "passed",
                "one_click_accept": True,
                "worktree_branch": "wb/t-task-88",
            }
        )
        cbs_dlv = [btn["callback_data"] for row in m_dlv["inline_keyboard"] for btn in row]
        self.assertIn("accept:dlv-88", cbs_dlv)
        self.assertIn("wb:wt:am:dlv-88", cbs_dlv)
        self.assertIn("wb:wt:dc:task-88", cbs_dlv)
        self.assertIn("wb:fold", cbs_dlv)
        # Escalated card (REVIEW_REQUIRED) omits wb:wt:am:* so user cannot hit invalid flow
        m_esc = build_telegram_reply_markup({
            "deliverable_id": "dlv-88",
            "task_id": "task-88",
            "verdict": "failed",
            "escalated": True,
            "worktree_branch": "wb/t-task-88",
        })
        cbs_esc = [btn["callback_data"] for row in m_esc["inline_keyboard"] for btn in row]
        self.assertNotIn("wb:wt:am:dlv-88", cbs_esc)
        self.assertIn("wb:wt:dc:task-88", cbs_esc)
        for row in m_dlv["inline_keyboard"]:
            for btn in row:
                self.assertIsNone(_EMOJI_RE.search(btn["text"]))

        # 3. submit_deliverable + submit_review enriches outbox payload with worktree_branch
        set_workspace_policy(
            self.f.db,
            "ws",
            governance_mode="solo",
            review_policy={
                "enabled": True,
                "auto_review_kinds": ["code"],
                "batch_low_risk_passed": False,
                "project_device_priorities": {"pool:review": ["rev-a"]},
            },
        )
        self._exec_post(
            self.tok_rev,
            "/v1/executor/heartbeat",
            {
                "status": "idle",
                "wake_enabled": True,
                "hostname": "Host-Alpha",
                "capabilities": {"review_only": True, "roles": ["review"]},
            },
        )
        tid, aid = self._create_task("Review enriched worktree card", "pc-rev-1")
        self._exec_post(
            self.tok_a, "/v1/executor/claim", {"assignment_id": aid, "idempotency_key": "c-rev-1"}
        )
        self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid}",
                "head_sha": "b" * 40,
                "diff_summary": "+55/-4 · 3 files",
                "state": "active",
            },
        )
        st_s, sub_res = self._exec_post(
            self.tok_a,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "sub-rev-1",
                "assignment_id": aid,
                "title": "Core patch",
                "artifact_ref": f"wb/t-{tid}",
                "kind": "code",
                "worktree_evidence": {
                    "branch_name": f"wb/t-{tid}",
                    "dirty_count": 0,
                    "diff_summary": "+55/-4 · 3 files",
                },
            },
        )
        self.assertEqual(st_s, 200)
        rev_aid = sub_res["result"]["review_wake_event_id"]
        self._exec_post(
            self.tok_rev,
            "/v1/executor/claim",
            {"assignment_id": rev_aid, "idempotency_key": "cr-1"},
        )
        st_rv, _ = self._exec_post(
            self.tok_rev,
            "/v1/executor/submit_review",
            {
                "idempotency_key": "sr-1",
                "assignment_id": rev_aid,
                "verdict": "passed",
                "summary": "全部单测通过，改动干净",
                "evidence_cmds": [{"cmd": "py -m unittest", "result": "pass", "excerpt": "OK"}],
            },
        )
        self.assertEqual(st_rv, 200)
        ob = self.f.q(
            "SELECT payload_json FROM delivery_outbox WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
            tid,
        )
        payload = json.loads(ob[0][0])
        self.assertEqual(payload["worktree_branch"], f"wb/t-{tid}")
        self.assertEqual(payload["worktree_host"], "Host-Alpha")
        self.assertIn(f"wb/t-{tid}", payload["text"])

    def test_web_devices_mobile_hub_accept_merge_switch_host_and_discard(self) -> None:
        # Register heartbeats so dev-a belongs to Host-Alpha and dev-b to Host-Beta
        self._exec_post(
            self.tok_a,
            "/v1/executor/heartbeat",
            {
                "status": "idle",
                "wake_enabled": True,
                "hostname": "Host-Alpha",
            },
        )
        self._exec_post(
            self.tok_b,
            "/v1/executor/heartbeat",
            {
                "status": "idle",
                "wake_enabled": True,
                "hostname": "Host-Beta",
            },
        )
        tid1, aid1 = self._create_task("Mobile accept and merge feature", "pc-ui-1")
        tid2, _ = self._create_task("Orphan switch host feature", "pc-ui-2")

        self._exec_post(
            self.tok_a, "/v1/executor/claim", {"assignment_id": aid1, "idempotency_key": "c-ui-1"}
        )
        self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid1,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid1}",
                "head_sha": "c" * 40,
                "remote_pushed_sha": "c" * 40,
                "dirty_count": 0,
                "diff_summary": "+88/-10 · 2 files",
                "diff_stat": {
                    "files_changed": 2,
                    "insertions": 88,
                    "deletions": 10,
                    "files": ["src/workdesk/worktrees.py", "src/workdesk/patrol.py"],
                    "stat_text": (
                        " src/workdesk/worktrees.py | 68 +++++++++++++++++++\n"
                        " src/workdesk/patrol.py    | 30 ++++---"
                    ),
                },
                "state": "awaiting_review",
            },
        )
        self._exec_post(
            self.tok_a,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "dlv-ui-1",
                "assignment_id": aid1,
                "title": "Feature deliverable",
                "artifact_ref": f"wb/t-{tid1}",
                "kind": "general",
            },
        )
        self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid2,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid2}",
                "head_sha": "d" * 40,
                "state": "orphan_unknown",
                "last_error": "租约失联",
            },
        )

        # 1. Web /devices renders worktree board + Diff summary drawer + actions
        html = self.f.get("/devices", self.f.owner_auth)
        self.assertIn("wb-live-worktrees", html)
        self.assertIn("任务 Worktree 隔离与合并看板", html)
        self.assertIn("Diff 摘要抽屉", html)
        self.assertIn("src/workdesk/worktrees.py", html)
        self.assertIn("签收并合并", html)
        self.assertIn("切换设备续跑", html)
        self.assertIn("丢弃工作树", html)

        # 2. Mobile /api/mobile/hub exposes worktrees, diff_stat & pending_deliverables[i].worktree
        hub = self._mobile_get("/api/mobile/hub")
        self.assertEqual(hub["counts"]["active_worktrees"], 1)
        self.assertEqual(hub["counts"]["orphan_worktrees"], 1)
        self.assertEqual(len(hub["worktrees"]), 2)
        dlv_item = next(d for d in hub["pending_deliverables"] if d["task_id"] == tid1)
        self.assertEqual(dlv_item["worktree"]["branch_name"], f"wb/t-{tid1}")
        self.assertEqual(dlv_item["worktree"]["diff_stat"]["files_changed"], 2)

        # 3. Mobile accept_and_merge accepts deliverable & sets merge_requested,
        #    deferring DONE until Host confirms state='merged' via worktree_sync.
        st_am, am_res = self._mobile_post(
            "/api/mobile/action",
            {
                "action": "worktree_action",
                "wt_action": "accept_and_merge",
                "task_id": tid1,
                "deliverable_id": dlv_item["id"],
                "merge_mode": "merge_ff",
            },
        )
        self.assertEqual(st_am, 200)
        self.assertEqual(am_res["worktree"]["state"], "merge_requested")
        self.assertEqual(am_res["worktree"]["requested_action"], "merge_ff")
        self.assertNotEqual(self.f.q("SELECT state FROM tasks WHERE id=?", tid1)[0][0], "DONE")
        self.assertEqual(
            self.f.q("SELECT status FROM deliverables WHERE id=?", dlv_item["id"])[0][0],
            "ACCEPTED",
        )
        # Host executes merge and syncs state='merged' -> task auto-closes to DONE
        st_mg, _ = self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid1,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid1}",
                "head_sha": "e" * 40,
                "state": "merged",
            },
        )
        self.assertEqual(st_mg, 200)
        self.assertEqual(self.f.q("SELECT state FROM tasks WHERE id=?", tid1)[0][0], "DONE")

        # 3b. Conflict reported even on a DONE/accepted task MUST still surface patrol alert
        st_cf, _ = self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid1,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid1}",
                "head_sha": "e" * 40,
                "state": "conflict",
                "last_error": "post-accept merge conflict",
            },
        )
        self.assertEqual(st_cf, 200)
        p_cf = patrol.patrol_workspace(self.f.db, "ws", now=self.now, auto_intervene=True)
        self.assertIn(tid1, {x["task_id"] for x in p_cf["worktrees"]["conflicts_notified"]})

        # 3c. Resuming a DONE+conflict worktree reopens task to READY and enqueues a wake_event
        req_reopen = Request(
            self.f.base + "/v1/worktrees/request",
            data=json.dumps({
                "workspace_id": "ws",
                "action": "resume",
                "task_id": tid1,
                "reason": "reopen DONE conflict",
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {'t' * 32}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(req_reopen, timeout=10) as resp:
            reopen_res = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(reopen_res["result"]["target_executor_id"], "dev-a")
        self.assertEqual(self.f.q("SELECT state FROM tasks WHERE id=?", tid1)[0][0], "READY")
        self.assertGreater(
            self.f.q(
                "SELECT COUNT(*) FROM wake_events WHERE task_id=? AND status='pending'", tid1
            )[0][0],
            0,
        )

        # 3d. Host-API-only app (owner_actor=None) resolves owner from SQL without 500
        prev_owner = self.f.app.owner_actor
        try:
            self.f.app.owner_actor = None
            st_no_own, _ = self._exec_post(self.tok_a, "/v1/executor/worktree_sync", {
                "task_id": tid1,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid1}",
                "head_sha": "e" * 40,
                "state": "merged",
            })
            self.assertEqual(st_no_own, 200)
        finally:
            self.f.app.owner_actor = prev_owner

        # 4. Cross-host switch_host without remote_pushed_sha MUST be blocked (P1-2)
        st_blk, blk_res = self._mobile_post(
            "/api/mobile/action",
            {
                "action": "worktree_action",
                "wt_action": "switch_host",
                "task_id": tid2,
                "host_id": "Host-Alpha",
                "target_executor_id": "dev-b",
            },
        )
        self.assertEqual(st_blk, 400)
        self.assertEqual(blk_res["code"], "INVALID")
        self.assertIn("remote_pushed_sha", blk_res["message"])

        # 4b. /v1/worktrees/request handles Telegram `resume` and resets orphan -> active
        req_rs = Request(
            self.f.base + "/v1/worktrees/request",
            data=json.dumps(
                {
                    "workspace_id": "ws",
                    "action": "resume",
                    "task_id": tid2,
                    "reason": "Telegram wb:wt:rs",
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {'t' * 32}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(req_rs, timeout=10) as resp:
            rs_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(rs_body["result"]["target_executor_id"], "dev-a")
        self.assertEqual(
            worktrees.list_task_worktrees(self.f.db, "ws", task_id=tid2)[0]["state"],
            "active",
        )

        # 4c. Stale remote_pushed_sha (head != pushed) STILL blocks cross-host switch_host
        self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid2,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid2}",
                "head_sha": "d" * 40,
                "remote_pushed_sha": "1" * 40,
                "dirty_count": 0,
                "state": "orphan_unknown",
                "last_error": "租约失联",
            },
        )
        st_stale, _ = self._mobile_post(
            "/api/mobile/action",
            {
                "action": "worktree_action",
                "wt_action": "switch_host",
                "task_id": tid2,
                "host_id": "Host-Alpha",
                "target_executor_id": "dev-b",
            },
        )
        self.assertEqual(st_stale, 400)

        # Once remote_pushed_sha matches head_sha and tree is clean, cross-host switch succeeds
        self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid2,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid2}",
                "head_sha": "d" * 40,
                "remote_pushed_sha": "d" * 40,
                "dirty_count": 0,
                "state": "orphan_unknown",
                "last_error": "租约失联",
            },
        )
        st_sw, loc_sw = self.f.post_form(
            self.f.form(
                back="/devices",
                action="worktree_action",
                task_id=tid2,
                host_id="Host-Alpha",
                wt_action="switch_host",
                target_executor_id="dev-b",
            )
        )
        self.assertEqual(st_sw, 303)
        self.assertIn("ok=", loc_sw)
        resp_row = self.f.q(
            "SELECT current_executor_id FROM task_responsibilities "
            "WHERE task_id=? AND status='active'",
            tid2,
        )
        self.assertEqual(resp_row[0][0], "dev-b")

        # 4d. /v1/worktrees/request supports deliverable_id-only accept_and_merge (wb:wt:am:<did>)
        tid3, aid3 = self._create_task("Telegram accept merge via deliverable_id", "pc-ui-3")
        self._exec_post(
            self.tok_a, "/v1/executor/claim", {"assignment_id": aid3, "idempotency_key": "c-ui-3"}
        )
        self._exec_post(
            self.tok_a,
            "/v1/executor/worktree_sync",
            {
                "task_id": tid3,
                "host_id": "Host-Alpha",
                "repo_key": "Agent-WorkBench",
                "branch_name": f"wb/t-{tid3}",
                "head_sha": "f" * 40,
                "state": "awaiting_review",
            },
        )
        _, sub3 = self._exec_post(
            self.tok_a,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "dlv-ui-3",
                "assignment_id": aid3,
                "title": "TG deliverable",
                "artifact_ref": f"wb/t-{tid3}",
                "kind": "general",
            },
        )
        did3 = sub3["result"]["deliverable_id"]
        req_am = Request(
            self.f.base + "/v1/worktrees/request",
            data=json.dumps(
                {
                    "workspace_id": "ws",
                    "action": "accept_and_merge",
                    "deliverable_id": did3,
                    "reason": "Telegram wb:wt:am",
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {'t' * 32}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(req_am, timeout=10) as resp:
            am3 = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(am3["result"]["task_id"], tid3)
        self.assertEqual(am3["result"]["worktree"]["state"], "merge_requested")

        # 4e. /api/owner/live-fleet?fragments=1 returns unified SSR fragments including worktrees
        live_frag = json.loads(self.f.get("/api/owner/live-fleet?fragments=1", self.f.owner_auth))
        self.assertIn("fragments", live_frag)
        self.assertIn(f"wb/t-{tid2}", live_frag["fragments"]["worktrees"])

        # 5. Web /owner/ops discard sets prune_requested with action='discard'
        st_dc, loc_dc = self.f.post_form(
            self.f.form(
                back="/devices",
                action="worktree_action",
                task_id=tid2,
                host_id="Host-Alpha",
                wt_action="discard",
            )
        )
        self.assertEqual(st_dc, 303)
        self.assertIn("ok=", loc_dc)
        wt2 = worktrees.list_task_worktrees(self.f.db, "ws", task_id=tid2)[0]
        self.assertEqual(wt2["state"], "prune_requested")
        self.assertEqual(wt2["requested_action"], "discard")


if __name__ == "__main__":
    unittest.main()
