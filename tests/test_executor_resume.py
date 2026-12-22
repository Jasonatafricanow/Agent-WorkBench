"""Tests for scoped interactive /v1/executor/resume_task guardrails, cross-device rules, and ADR-0007 loop safety."""
import json
from datetime import datetime, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import unittest

import test_owner_console
from workdesk import DelegationProfileAdmin
from workdesk.executors import POOL_DEV, POOL_REVIEW, ensure_pool_principal, register, REPORT_WORK_CLASS
from workdesk.storage import write_transaction


class MutableClock:
    def __init__(self, start: str = "2026-12-16T00:00:00Z"):
        self.dt = datetime.fromisoformat(start[:-1])

    def __call__(self) -> str:
        return self.dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, seconds: int) -> str:
        self.dt += timedelta(seconds=seconds)
        return self()


class ExecutorResumeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_owner_console.OwnerConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.clock = MutableClock("2026-12-16T00:00:00Z")
        self.fixture.app.clock = self.clock
        self.fixture.app.tasks._clock = self.clock
        self.tokens = {
            "agent": "a" * 40,
            "helper": "b" * 40,
            "reviewer": "r" * 40,
        }
        for principal, token in self.tokens.items():
            register(self.fixture.db, "ws", principal, principal.title(), token)
        DelegationProfileAdmin(self.fixture.db, clock=self.clock).publish(
            owner=self.fixture.owner, work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised", allowed_actions=[],
        )

    def call(self, principal, action, **fields):
        req = Request(
            self.fixture.base + "/v1/executor/" + action,
            data=json.dumps(fields).encode(),
            headers={"Authorization": "Bearer " + self.tokens[principal], "Content-Type": "application/json"},
        )
        with urlopen(req, timeout=5) as response:
            return json.load(response)["result"]

    def call_status(self, principal, action, **fields):
        req = Request(
            self.fixture.base + "/v1/executor/" + action,
            data=json.dumps(fields).encode(),
            headers={"Authorization": "Bearer " + self.tokens[principal], "Content-Type": "application/json"},
        )
        try:
            with urlopen(req, timeout=5) as response:
                return response.status, json.load(response)["result"]
        except HTTPError as exc:
            body = json.loads(exc.read().decode("utf-8"))
            return exc.code, body.get("error") or body

    def submit(self, **fields):
        status, location = self.fixture.post_form(self.fixture.form(**fields))
        self.assertEqual(status, 303)
        self.assertIn("ok=", location, location)

    def _create_assigned_task(self, title="修复无头权限问题", executor_id="agent", ask="排查并修复"):
        self.submit(action="create", nonce=f"n-{title}-{self.clock()}", title=title, executor_id=executor_id, ask=ask)
        item, = [a for a in self.call(executor_id, "inbox")["assignments"] if a["title"] == title]
        return item

    def _fail_assignment(self, principal, assignment_id, key="fail-1", summary="read_file auto-denied"):
        self.call(principal, "claim", assignment_id=assignment_id, idempotency_key="clm-" + key)
        self.call(
            principal, "report",
            assignment_id=assignment_id, idempotency_key="rpt-" + key,
            text=f"【自动执行被无头权限拦截】{summary}", final=False, failed=True,
            exit_code=0, error_summary=summary,
        )

    def test_self_resume_after_unknown_failure_direct_leased_and_no_audit_read(self):
        item = self._create_assigned_task(title="Workstation 失败救场测试", executor_id="agent", ask="补齐配置并验证")
        tid = item["task_id"]
        aid = item["assignment_id"]

        self.call("agent", "claim", assignment_id=aid, idempotency_key="c1")
        self.call(
            "agent", "checkpoint",
            assignment_id=aid, idempotency_key="chk1",
            next_action="修改 settings.json 并重启",
            completed_steps=["已定位 read_file 拦截原因"],
            unverified=["远端回归测试"],
        )
        self.call(
            "agent", "report",
            assignment_id=aid, idempotency_key="f1",
            text="【自动执行被无头权限拦截】缺少 read_file 预授权", final=False, failed=True,
            exit_code=0, error_summary="read_file auto-denied",
        )

        # Inbox is now empty and task_query is still 403 (no audit_read grant needed).
        self.assertEqual(self.call("agent", "inbox")["assignments"], [])
        st_q, _ = self.call_status("agent", "task_query", kind="get_task", task_id=tid)
        self.assertEqual(st_q, 403)

        # Interactive resume claims directly as leased (never pending) and returns task + checkpoint context.
        resumed = self.call("agent", "resume_task", task_id=tid, idempotency_key="rsm-1", reason="交互接手续跑")
        self.assertEqual(resumed["task_id"], tid)
        self.assertEqual(resumed["executor_id"], "agent")
        self.assertEqual(resumed["takeover_mode"], "self")
        self.assertEqual(resumed["state"], "DOING")
        self.assertFalse(resumed["owner_notified"])
        self.assertFalse(resumed["resumed_after_loop_halt"])
        self.assertEqual(resumed["resumed_from_wake_id"], aid)
        self.assertEqual(resumed["latest_checkpoint"]["next_action"], "修改 settings.json 并重启")
        new_aid = resumed["assignment_id"]
        self.assertNotEqual(new_aid, aid)

        # Verify wake statuses: old unknown -> failed; new -> leased (never pending).
        rows = dict(self.fixture.q("SELECT id, status FROM wake_events WHERE task_id=?", tid))
        self.assertEqual(rows[aid], "failed")
        self.assertEqual(rows[new_aid], "leased")

        # Idempotent retry returns the same assignment without error.
        self.assertEqual(
            self.call("agent", "resume_task", task_id=tid, idempotency_key="rsm-1", reason="交互接手续跑"),
            resumed,
        )

        # Lease is NOT shortened when reporting progress or checkpointing.
        orig_lease, = self.fixture.q("SELECT lease_until FROM wake_events WHERE id=?", new_aid)[0]
        self.call("agent", "report", assignment_id=new_aid, idempotency_key="p1", text="正在修改", final=False)
        after_lease, = self.fixture.q("SELECT lease_until FROM wake_events WHERE id=?", new_aid)[0]
        self.assertEqual(after_lease, orig_lease)

        # Can complete normally via final=True.
        self.call("agent", "report", assignment_id=new_aid, idempotency_key="done1", text="已完成并验证", final=True)
        self.assertEqual(self.call("agent", "inbox")["assignments"], [])

    def test_rejects_active_wake_non_ready_reviewer_human_executes_and_pending_acceptance(self):
        item = self._create_assigned_task(title="状态门禁测试", executor_id="agent")
        tid = item["task_id"]
        aid = item["assignment_id"]

        # Active pending wake -> 409.
        st, _ = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="r-pending")
        self.assertEqual(st, 409)

        # Reviewer identity -> 403.
        st_rev, _ = self.call_status("reviewer", "resume_task", task_id=tid, idempotency_key="r-rev")
        self.assertEqual(st_rev, 403)

        # Claim -> state is DOING -> 422.
        self.call("agent", "claim", assignment_id=aid, idempotency_key="c-door")
        st_doing, _ = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="r-doing")
        self.assertEqual(st_doing, 422)

        # Submit deliverable + final=True -> task WAITING awaiting boss acceptance -> must reject!
        self.call(
            "agent", "submit_deliverable",
            assignment_id=aid, idempotency_key="dlv-1",
            title="交付物 v1", artifact_ref="commit:abc1234",
            boss_why="修复问题", boss_what="完成修复", boss_verify="点击验证即可",
        )
        self.call("agent", "report", assignment_id=aid, idempotency_key="fin-1", text="已提交交付物待验收", final=True)
        self.assertEqual(self.fixture.app.tasks.read(actor=self.fixture.owner, task_id=tid)["task"]["state"], "WAITING")
        st_acc, err_acc = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="r-acc")
        self.assertEqual(st_acc, 422)
        self.assertIn("待老板验收", err_acc["message"])

        # Human-executes task -> 403.
        with write_transaction(self.fixture.db) as conn:
            conn.execute("UPDATE tasks SET state='READY' WHERE workspace_id='ws' AND id=?", (tid,))
            conn.execute(
                "UPDATE task_responsibilities SET autonomy_level='human_executes' WHERE workspace_id='ws' AND task_id=?",
                (tid,),
            )
            conn.execute("DELETE FROM deliverables WHERE workspace_id='ws' AND task_id=?", (tid,))
        st_hum, _ = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="r-hum")
        self.assertEqual(st_hum, 403)

    def test_cross_device_guard_and_fallback_with_owner_notice(self):
        # Both agent and helper are online.
        self.call("agent", "heartbeat", status="idle", wake_enabled=True, hostname="Workstation")
        self.call("helper", "heartbeat", status="idle", wake_enabled=True, hostname="Laptop")

        item = self._create_assigned_task(title="跨机权限边界测试", executor_id="agent")
        tid = item["task_id"]
        aid = item["assignment_id"]

        # Simulate completed wake (no unknown failure) while agent is online -> helper MUST be refused!
        with write_transaction(self.fixture.db) as conn:
            conn.execute("UPDATE wake_events SET status='failed' WHERE id=?", (aid,))
        st_deny, err_deny = self.call_status(
            "helper", "resume_task", task_id=tid, idempotency_key="x-deny", reason="我想抢单"
        )
        self.assertEqual(st_deny, 403)
        self.assertIn("不能跨机抢单", err_deny["message"])

        # Now mark wake as unknown (simulating agent run failed/stranded) -> helper needs explicit reason.
        with write_transaction(self.fixture.db) as conn:
            conn.execute("UPDATE wake_events SET status='unknown' WHERE id=?", (aid,))
        st_noreason, _ = self.call_status("helper", "resume_task", task_id=tid, idempotency_key="x-nr", reason="")
        self.assertEqual(st_noreason, 422)

        res = self.call(
            "helper", "resume_task", task_id=tid, idempotency_key="x-ok",
            reason="Workstation 无头权限失败，改由 Laptop 交互接手",
        )
        self.assertEqual(res["takeover_mode"], "cross_device_fallback")
        self.assertTrue(res["cross_device_handoff"])
        self.assertTrue(res["owner_notified"])
        self.assertEqual(res["previous_executor_id"], "agent")
        # Responsibility transferred to helper.
        (cur_exec,), = self.fixture.q("SELECT current_executor_id FROM task_responsibilities WHERE task_id=?", tid)
        self.assertEqual(cur_exec, "helper")
        # Owner notice enqueued.
        notices = self.fixture.q(
            "SELECT payload_json FROM delivery_outbox WHERE task_id=? AND dedupe_key LIKE 'exec-resume:%'", tid
        )
        self.assertEqual(len(notices), 1)
        self.assertIn("跨设备备机接手", notices[0][0])

    def test_pool_dev_allowed_and_pool_review_rejected(self):
        item = self._create_assigned_task(title="公共池任务测试", executor_id="agent")
        tid = item["task_id"]
        aid = item["assignment_id"]
        with write_transaction(self.fixture.db) as conn:
            ensure_pool_principal(conn, "ws", POOL_REVIEW, self.clock())
            ensure_pool_principal(conn, "ws", POOL_DEV, self.clock())
            conn.execute("UPDATE wake_events SET status='unknown' WHERE id=?", (aid,))
            conn.execute(
                "UPDATE task_responsibilities SET current_executor_id=? WHERE task_id=?",
                (POOL_REVIEW, tid),
            )
        st_rev_pool, _ = self.call_status("helper", "resume_task", task_id=tid, idempotency_key="p-rev")
        self.assertEqual(st_rev_pool, 403)

        with write_transaction(self.fixture.db) as conn:
            conn.execute(
                "UPDATE task_responsibilities SET current_executor_id=? WHERE task_id=?",
                (POOL_DEV, tid),
            )
        res = self.call("helper", "resume_task", task_id=tid, idempotency_key="p-dev")
        self.assertEqual(res["takeover_mode"], "pool")
        self.assertEqual(res["executor_id"], "helper")

    def test_loop_halted_allows_once_with_reason_notifies_owner_and_preserves_counters(self):
        item = self._create_assigned_task(title="熔断保护测试", executor_id="agent")
        tid = item["task_id"]
        aid = item["assignment_id"]
        self._fail_assignment("agent", aid, key="lh1")

        # Simulate ADR-0007 loop_halted state.
        with write_transaction(self.fixture.db) as conn:
            conn.execute(
                "UPDATE tasks SET auto_continue_count=5, stuck_repeat_count=2 WHERE id=?",
                (tid,),
            )
            conn.execute(
                """INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,before_json,after_json,
                     reason,evidence_type,source_ref,occurred_at,recorded_at,channel)
                   VALUES('evt-halt-1','ws',?,'agent','loop_halted','{}','{"reason":"budget"}',
                          '达到续棒上限','system',?,?,?,'system')""",
                (tid, aid, self.clock(), self.clock()),
            )

        # Without explicit reason -> 422.
        st_nr, _ = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="lh-nr", reason="")
        self.assertEqual(st_nr, 422)

        # First rescue after loop_halted succeeds, notifies owner, and preserves counters.
        res1 = self.call(
            "agent", "resume_task", task_id=tid, idempotency_key="lh-ok-1",
            reason="已手工修复依赖冲突，交互验证最后一轮",
        )
        self.assertTrue(res1["resumed_after_loop_halt"])
        self.assertTrue(res1["owner_notified"])
        (cnt, stuck), = self.fixture.q(
            "SELECT auto_continue_count, stuck_repeat_count FROM tasks WHERE id=?", tid
        )
        self.assertEqual((cnt, stuck), (5, 2))
        notices = self.fixture.q(
            "SELECT payload_json FROM delivery_outbox WHERE task_id=? AND dedupe_key LIKE 'exec-resume:%'", tid
        )
        self.assertEqual(len(notices), 1)
        self.assertIn("自 Loop 熔断后单次救场", notices[0][0])

        # Fail that rescue run too -> a 2nd interactive resume after the same loop_halted MUST be refused!
        self.call(
            "agent", "report",
            assignment_id=res1["assignment_id"], idempotency_key="lh-fail-2",
            text="还是失败了", final=False, failed=True, exit_code=1, error_summary="still broken",
        )
        self.clock.advance(120)
        st_2nd, err_2nd = self.call_status(
            "agent", "resume_task", task_id=tid, idempotency_key="lh-deny-2",
            reason="想再试一次绕过熔断",
        )
        self.assertEqual(st_2nd, 403)
        self.assertIn("显式解锁重派", err_2nd["message"])

        # After owner explicitly intervenes (channel='owner'), the previous halt lock clears.
        (ver,), = self.fixture.q("SELECT version FROM tasks WHERE id=?", tid)
        self.fixture.app.tasks.apply(
            actor=self.fixture.owner,
            idempotency_key="owner-unlock-1",
            operations=[{
                "op": "append_progress", "task_id": tid, "expected_version": ver,
                "text": "老板确认依赖已修，允许继续执行", "evidence_type": "explicit_user",
            }],
        )
        self.clock.advance(65)
        res_after_owner = self.call(
            "agent", "resume_task", task_id=tid, idempotency_key="lh-after-owner",
            reason="老板确认后继续验证",
        )
        self.assertFalse(res_after_owner["resumed_after_loop_halt"])
        self.assertEqual(res_after_owner["state"], "DOING")

    def test_anti_spam_cooldown_and_max_two_resumes_without_owner_intervention(self):
        item = self._create_assigned_task(title="频控防刷测试", executor_id="agent")
        tid = item["task_id"]
        self._fail_assignment("agent", item["assignment_id"], key="sp0")

        r1 = self.call("agent", "resume_task", task_id=tid, idempotency_key="sp-1")
        self.call(
            "agent", "report", assignment_id=r1["assignment_id"], idempotency_key="sp-f1",
            text="失败1", final=False, failed=True, exit_code=1, error_summary="err1",
        )

        # Within 60s cooldown -> 403.
        self.clock.advance(15)
        st_cd, err_cd = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="sp-cd")
        self.assertEqual(st_cd, 403)
        self.assertIn("60 秒", err_cd["message"])

        # After 60s -> 2nd resume allowed.
        self.clock.advance(60)
        r2 = self.call("agent", "resume_task", task_id=tid, idempotency_key="sp-2")
        self.call(
            "agent", "report", assignment_id=r2["assignment_id"], idempotency_key="sp-f2",
            text="失败2", final=False, failed=True, exit_code=1, error_summary="err2",
        )

        # 3rd resume without owner intervention -> 403 even after cooldown.
        self.clock.advance(120)
        st_cap, err_cap = self.call_status("agent", "resume_task", task_id=tid, idempotency_key="sp-cap")
        self.assertEqual(st_cap, 403)
        self.assertIn("2 次", err_cap["message"])


if __name__ == "__main__":
    unittest.main()
