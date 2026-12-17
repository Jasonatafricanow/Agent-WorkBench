"""Two-stage deliverable acceptance: independent reviewer Agent flow before owner confirmation (PR 2)."""
import json
import urllib.parse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import test_owner_console
from test_framework import Base
from workdesk import DelegationProfileAdmin
from workdesk.executors import REPORT_WORK_CLASS, register
from workdesk.reviews import (
    REVIEW_MODEL_DEFAULT,
    REVIEW_MODEL_WHEN_CARBON,
    REVIEW_MODEL_WHEN_UNKNOWN,
    select_review_model,
)


class ReviewModelRoutingTests(Base):
    def test_select_review_model_follows_owner_policy(self):
        self.assertEqual(select_review_model("claude-opus-5-5-high"), REVIEW_MODEL_DEFAULT)
        self.assertEqual(select_review_model("gemini-4-neon-high"), REVIEW_MODEL_DEFAULT)
        self.assertEqual(select_review_model("gemini-4-carbon-medium"), REVIEW_MODEL_WHEN_CARBON)
        self.assertEqual(select_review_model("Gemini 4 Carbon (High)"), REVIEW_MODEL_WHEN_CARBON)
        self.assertEqual(select_review_model(""), REVIEW_MODEL_WHEN_UNKNOWN)
        self.assertEqual(select_review_model(None), REVIEW_MODEL_WHEN_UNKNOWN)


class DeliverableReviewFlowTests(Base):
    def setUp(self):
        self.fixture = test_owner_console.OwnerConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db, self.q = self.fixture.db, self.fixture.q
        self.tokens = {"agent": "a" * 40, "helper": "b" * 40, "reviewer": "r" * 40}
        for principal, token in self.tokens.items():
            register(self.db, "ws", principal, principal.title(), token)
        DelegationProfileAdmin(self.db, clock=self.fixture.clock).publish(
            owner=self.fixture.owner, work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised", allowed_actions=[])

    def call(self, principal, action, **fields):
        req = Request(self.fixture.base + "/v1/executor/" + action, data=json.dumps(fields).encode(),
                      headers={"Authorization": "Bearer " + self.tokens[principal], "Content-Type": "application/json"})
        with urlopen(req, timeout=5) as response:
            return json.load(response)["result"]

    def call_status(self, principal, action, **fields):
        try:
            return 200, self.call(principal, action, **fields)
        except HTTPError as exc:
            return exc.code, json.load(exc)["error"]

    def assign_to_agent(self, title="Implement feature", nonce="n-job"):
        st, loc = self.fixture.post_form(self.fixture.form(
            action="create", nonce=nonce, title=title, executor_id="agent", ask="write code and tests"))
        self.assertEqual(st, 303, loc)
        job, = [a for a in self.call("agent", "inbox")["assignments"] if a["title"] == title]
        self.call("agent", "claim", assignment_id=job["assignment_id"], idempotency_key="claim-" + nonce)
        return job

    def test_code_deliverable_auto_dispatches_review_renders_card_and_still_requires_owner_accept(self):
        job = self.assign_to_agent("Add acceptance gate", nonce="j1")
        sub = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="sub1",
                        title="PR1 acceptance gate", artifact_ref="git:Agent-WorkBench@a9e0e4b",
                        summary="Implemented gate + tests", kind="code", executor_model="claude-opus-5-5-high")
        did = sub["deliverable_id"]
        self.assertEqual(sub["review_status"], "in_review")
        self.assertEqual(sub["reviewer_id"], "reviewer")
        self.assertEqual(sub["recommended_model"], "gemini-4-carbon-medium")

        # Submitter does NOT see the review job; reviewer DOES see it with full review_context.
        self.assertEqual([a for a in self.call("agent", "inbox")["assignments"] if a["origin"] == "workbench.review"], [])
        rev_jobs = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(len(rev_jobs), 1)
        rj = rev_jobs[0]
        self.assertEqual(rj["origin"], "workbench.review")
        self.assertEqual(rj["review_context"]["deliverable_id"], did)
        self.assertEqual(rj["review_context"]["recommended_model"], "gemini-4-carbon-medium")
        self.assertEqual(rj["review_context"]["submitter_id"], "agent")

        # Agent finishes its own hand-in report (task moves DOING -> WAITING awaiting review/acceptance).
        self.call("agent", "report", assignment_id=job["assignment_id"], idempotency_key="rep1",
                  text="done, awaiting review", final=True)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("WAITING",)])

        # Reviewer claims review assignment: task stays WAITING (not forced back to DOING).
        self.call("reviewer", "claim", assignment_id=rj["assignment_id"], idempotency_key="rclaim1")
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("WAITING",)])

        # Reviewer cannot finish a review via report(final=True); must use submit_review.
        st_rep, _ = self.call_status("reviewer", "report", assignment_id=rj["assignment_id"],
                                     idempotency_key="badrep", text="lgtm", final=True)
        self.assertEqual(st_rep, 422)

        # Unassigned helper cannot submit review for reviewer's assignment.
        st_hlp, _ = self.call_status("helper", "submit_review", assignment_id=rj["assignment_id"],
                                     idempotency_key="hlp1", verdict="passed", summary="hijack")
        self.assertEqual(st_hlp, 404)

        # Reviewer submits structured verdict (with HTML chars to verify escaping).
        rev = self.call("reviewer", "submit_review", assignment_id=rj["assignment_id"], idempotency_key="rsub1",
                        verdict="conditional", summary="核心功能通过，<script>alert(1)</script> 仅 1 处小建议",
                        checks=[
                            {"item": "commit 存在", "result": "pass", "evidence": "a9e0e4b"},
                            {"item": "测试通过", "result": "pass", "evidence": "19/19"},
                            {"item": "边界文案", "result": "warn", "evidence": "小优化"},
                        ],
                        issues=[{"severity": "low", "title": "文案可微调", "detail": "非阻塞"}],
                        report_ref="review/review_a9e0e4b.md", reviewer_model="gemini-4-carbon-medium")
        self.assertEqual(rev["verdict"], "conditional")
        self.assertEqual(rev["deliverable_status"], "SUBMITTED")
        self.assertEqual(rev["counts"], {"pass": 2, "warn": 1, "fail": 0, "unknown": 0})
        self.assertEqual(self.call("reviewer", "inbox")["assignments"], [])

        # Owner web homepage shows concise boss brief; full technical review details live on task page.
        home_html = self.fixture.get("/", self.fixture.owner_auth)
        self.assertIn("Agent 有条件通过", home_html)
        self.assertIn("文案可微调", home_html)
        self.assertNotIn("<script>alert(1)</script>", home_html)
        task_html = self.fixture.get(f"/task/{job['task_id']}", self.fixture.owner_auth)
        self.assertIn("gemini-4-carbon-medium", task_html)
        self.assertIn("通过 2 / 警示 1 / 失败 0 / 待核 0", task_html)
        self.assertNotIn("<script>alert(1)</script>", task_html)

        # DONE gate still requires owner acceptance even after reviewer passed/conditional.
        ver, = self.q("SELECT version FROM tasks WHERE id=?", job["task_id"])[0]
        st_close, loc_close = self.fixture.post_form(self.fixture.form(
            action="move", nonce="early-close", task_id=job["task_id"], version=str(ver), to="DONE", reason="done"))
        self.assertEqual(st_close, 303)
        self.assertIn("err=", loc_close)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("WAITING",)])

        # Owner confirms accept_done=1 -> ACCEPTED + DONE.
        st_acc, loc_acc = self.fixture.post_form(self.fixture.form(
            action="deliverable_review", nonce="acc1", task_id=job["task_id"], deliverable_id=did,
            version=str(ver), accept_done="1", reason="已看审核摘要，同意合入"))
        self.assertEqual(st_acc, 303)
        self.assertIn("ok=", loc_acc, urllib.parse.unquote(loc_acc or ""))
        self.assertEqual(self.q("SELECT status FROM deliverables WHERE id=?", did), [("ACCEPTED",)])
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("DONE",)])

    def test_failed_review_auto_returns_rework_wakes_submitter_and_carbon_resubmit_routes_to_opus(self):
        job = self.assign_to_agent("Fix auth bug", nonce="j2")
        sub = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="sub2",
                        title="Auth patch", artifact_ref="git:repo@1111111", kind="deploy")
        did = sub["deliverable_id"]
        # Unknown executor_model -> recommended_model is neon-medium
        self.assertEqual(sub["recommended_model"], "gemini-4-neon-medium")
        self.call("agent", "report", assignment_id=job["assignment_id"], idempotency_key="rep2",
                  text="submitted v1", final=True)

        rj, = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(rj["review_context"]["recommended_model"], "gemini-4-neon-medium")
        rev = self.call("reviewer", "submit_review", assignment_id=rj["assignment_id"], idempotency_key="fail1",
                        verdict="failed", summary="发现盲批安全漏洞",
                        checks=[{"item": "安全校验", "result": "fail", "evidence": "未校验尾项"}],
                        issues=[{"severity": "high", "title": "尾项跳过白名单校验", "detail": "line 1977"}],
                        reviewer_model="gemini-4-neon-medium")
        self.assertEqual(rev["deliverable_status"], "REVIEW_REQUIRED")
        self.assertTrue(rev["rework_wake_event_id"])
        self.assertEqual(self.q("SELECT status, review_status FROM deliverables WHERE id=?", did),
                         [("REVIEW_REQUIRED", "failed")])

        # Original executor gets a resume wake event with rework context, resubmits v2 produced on carbon -> routes to Opus!
        agent_jobs = [a for a in self.call("agent", "inbox")["assignments"] if a["task_id"] == job["task_id"]]
        self.assertEqual(len(agent_jobs), 1)
        rj_agent = agent_jobs[0]
        self.call("agent", "claim", assignment_id=rj_agent["assignment_id"], idempotency_key="claim-rework")
        sub2 = self.call("agent", "submit_deliverable", assignment_id=rj_agent["assignment_id"], idempotency_key="sub2v2",
                         deliverable_id=did, title="Auth patch", artifact_ref="git:repo@2222222",
                         executor_model="gemini-4-carbon-medium")
        self.assertEqual(sub2["revision"], 2)
        self.assertEqual(sub2["kind"], "deploy")  # preserved from v1
        self.assertEqual(sub2["recommended_model"], "claude-opus-5-5-high")
        rj2, = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(rj2["review_context"]["deliverable_revision"], 2)
        self.assertEqual(rj2["review_context"]["recommended_model"], "claude-opus-5-5-high")
        self.assertEqual(len(rj2["review_context"]["previous_reviews"]), 1)

    def test_general_deliverable_waits_for_manual_trigger_and_blocks_self_review(self):
        job = self.assign_to_agent("Mi Band setup", nonce="j3")
        sub = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="sub3",
                        title="Setup notes", artifact_ref="notes.md", kind="device")
        did = sub["deliverable_id"]
        self.assertNotIn("review_wake_event_id", sub)
        self.assertEqual(self.call("reviewer", "inbox")["assignments"], [])

        # Owner cannot assign the submitter itself as reviewer (separation of duties).
        ver, = self.q("SELECT version FROM tasks WHERE id=?", job["task_id"])[0]
        st_self, loc_self = self.fixture.post_form(self.fixture.form(
            action="request_review", nonce="req-self", task_id=job["task_id"], deliverable_id=did,
            version=str(ver), reviewer_id="agent"))
        self.assertEqual(st_self, 303)
        self.assertIn("err=", loc_self)

        # Owner clicks "请 Agent 审核" -> dispatches to reviewer.
        st_ok, loc_ok = self.fixture.post_form(self.fixture.form(
            action="request_review", nonce="req-ok", task_id=job["task_id"], deliverable_id=did, version=str(ver)))
        self.assertEqual(st_ok, 303)
        self.assertIn("ok=", loc_ok, urllib.parse.unquote(loc_ok or ""))
        self.assertEqual(len(self.call("reviewer", "inbox")["assignments"]), 1)

        # If owner accepts directly while in_review, the review wake event is superseded AND review_status clears.
        ver2, = self.q("SELECT version FROM tasks WHERE id=?", job["task_id"])[0]
        st_acc, loc_acc = self.fixture.post_form(self.fixture.form(
            action="deliverable_review", nonce="acc-direct", task_id=job["task_id"], deliverable_id=did,
            version=str(ver2), status="ACCEPTED", reason="直接确认"))
        self.assertEqual(st_acc, 303)
        self.assertIn("ok=", loc_acc)
        self.assertEqual(self.call("reviewer", "inbox")["assignments"], [])
        self.assertEqual(self.q("SELECT review_status FROM deliverables WHERE id=?", did), [("none",)])
        task_html = self.fixture.get(f"/task/{job['task_id']}", self.fixture.owner_auth)
        self.assertNotIn("Agent 审核中", task_html)

    def test_dispatcher_ignores_review_wakes_and_concurrent_review_leases_do_not_collide(self):
        job1 = self.assign_to_agent("Feature A", nonce="ca")
        job2 = self.assign_to_agent("Feature B", nonce="cb")
        self.call("agent", "submit_deliverable", assignment_id=job1["assignment_id"], idempotency_key="sa",
                  title="PR A", artifact_ref="git:a", kind="code", executor_model="claude-opus-5-5-high")
        self.call("agent", "submit_deliverable", assignment_id=job2["assignment_id"], idempotency_key="sb",
                  title="PR B", artifact_ref="git:b", kind="code", executor_model="claude-opus-5-5-high")
        # Background Dispatcher must NEVER steal workbench.review wake events.
        self.assertIsNone(self.fixture.app.handle("/v1/wake/claim", {"workspace_id": "ws"}))
        # Two concurrent review leases in the same workspace must NOT violate uq_wake_one_background_lease.
        rjobs = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(len(rjobs), 2)
        self.call("reviewer", "claim", assignment_id=rjobs[0]["assignment_id"], idempotency_key="rc-a")
        self.call("reviewer", "claim", assignment_id=rjobs[1]["assignment_id"], idempotency_key="rc-b")
        # Heartbeat lease renewal works for review:% runs too.
        hb = self.call("reviewer", "heartbeat", status="busy", active_assignment_id=rjobs[0]["assignment_id"],
                       renew_lease_seconds=1200)
        self.assertTrue(hb.get("lease_until"))

    def test_failed_or_expired_review_resets_status_preserves_task_and_supports_rewake(self):
        from workdesk.scheduler import fire_due
        job = self.assign_to_agent("Crash review test", nonce="j-crash")
        sub = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="sc1",
                        title="Patch", artifact_ref="git:c", kind="code")
        did = sub["deliverable_id"]
        # Task is currently DOING while review starts; reviewer crashes and sends report(failed=True).
        before_summary, = self.q("SELECT done_summary FROM tasks WHERE id=?", job["task_id"])[0]
        rj, = self.call("reviewer", "inbox")["assignments"]
        self.call("reviewer", "claim", assignment_id=rj["assignment_id"], idempotency_key="rc-crash")
        self.call("reviewer", "report", assignment_id=rj["assignment_id"], idempotency_key="rf-crash",
                  text="reviewer crashed exit=124", final=False, failed=True, exit_code=124,
                  stop_reason="local_idle_timeout", error_summary="EOF")
        # Task state stays DOING, done_summary is NOT polluted, review_status resets to 'none' so retry button returns.
        self.assertEqual(self.q("SELECT state, done_summary FROM tasks WHERE id=?", job["task_id"]),
                         [("DOING", before_summary)])
        self.assertEqual(self.q("SELECT review_status FROM deliverables WHERE id=?", did), [("none",)])
        task_html = self.fixture.get(f"/task/{job['task_id']}", self.fixture.owner_auth)
        self.assertIn("请 Agent 审核", task_html)
        # Reconciling the unknown review wake with 'rewake' re-dispatches review (NOT rework_task to agent).
        st_rw, loc_rw = self.fixture.post_form(self.fixture.form(
            action="reconcile_wake", nonce="rw1", event_id=rj["assignment_id"], status="rewake", reason="重审"))
        self.assertEqual(st_rw, 303)
        self.assertIn("ok=", loc_rw, urllib.parse.unquote(loc_rw or ""))
        rj2, = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(rj2["review_context"]["deliverable_id"], did)
        # Lease expiration via fire_due (after reviewer's 60s lease expires, while agent's 30m lease is still active)
        # resets review_status without mutating the task's DOING state.
        self.call("reviewer", "claim", assignment_id=rj2["assignment_id"], idempotency_key="rc-exp", lease_seconds=60)
        fire_due(self.db, now="2026-11-17T02:05:00Z")
        self.assertEqual(self.q("SELECT review_status FROM deliverables WHERE id=?", did), [("none",)])
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("DOING",)])

    def test_unregistered_reviewer_degrades_gracefully_for_code_deliverable(self):
        # Deactivate reviewer so no distinct reviewer is registered
        with __import__("contextlib").closing(__import__("sqlite3").connect(self.db)) as c, c:
            c.execute("UPDATE memberships SET active=0 WHERE workspace_id='ws' AND principal_id='reviewer'")
        job = self.assign_to_agent("No reviewer yet", nonce="j-norev")
        sub = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="snr1",
                        title="Standalone PR", artifact_ref="git:d", kind="code")
        self.assertEqual(sub["status"], "SUBMITTED")
        self.assertNotIn("review_wake_event_id", sub)
        self.assertEqual(self.q("SELECT review_status FROM deliverables WHERE id=?", sub["deliverable_id"]), [("none",)])

    def test_auto_rework_two_rounds_quiet_then_passed_single_owner_notice_and_one_click_close(self):
        from workdesk.outbox_dispatcher import build_outbound_card_payload, build_telegram_reply_markup
        job = self.assign_to_agent("Implement ADR-0006 loop", nonce="j-loop")
        tid = job["task_id"]

        # Round 1: submit v1 -> auto review -> fail (rework 1/2, quiet, workbench.rework wake)
        sub1 = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="lp-sub1",
                         title="ADR-0006 PR", artifact_ref="git:repo@111", kind="code",
                         executor_model="claude-opus-5-5-high")
        did = sub1["deliverable_id"]
        self.call("agent", "report", assignment_id=job["assignment_id"], idempotency_key="lp-rep1",
                  text="v1 submitted", final=True)
        rj1, = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(rj1["review_context"]["review_budget"]["idle_timeout_s"], 180)
        self.assertEqual(rj1["review_context"]["review_budget"]["total_timeout_s"], 480)
        rev1 = self.call("reviewer", "submit_review", assignment_id=rj1["assignment_id"], idempotency_key="lp-rev1",
                         verdict="failed", summary="缺少边界校验",
                         checks=[{"item": "边界测试", "result": "fail", "evidence": "缺空输入用例"}],
                         issues=[{"severity": "high", "title": "补空输入边界校验"}],
                         reviewer_model="gemini-4-carbon-medium")
        self.assertEqual(rev1["rework_count"], 1)
        self.assertFalse(rev1["escalated"])
        self.assertFalse(rev1["owner_notified"])
        self.assertTrue(rev1["rework_wake_event_id"])
        # ZERO owner notices so far!
        self.assertEqual(self.q("SELECT COUNT(*) FROM delivery_outbox WHERE task_id=?", tid)[0][0], 0)

        # Executor wakes with origin='workbench.rework' and submits v2
        aj1, = [a for a in self.call("agent", "inbox")["assignments"] if a["task_id"] == tid]
        self.assertEqual(aj1["origin"], "workbench.rework")
        self.call("agent", "claim", assignment_id=aj1["assignment_id"], idempotency_key="lp-cl2")
        self.call("agent", "submit_deliverable", assignment_id=aj1["assignment_id"], idempotency_key="lp-sub2",
                  deliverable_id=did, title="ADR-0006 PR", artifact_ref="git:repo@222",
                  executor_model="claude-opus-5-5-high")
        self.call("agent", "report", assignment_id=aj1["assignment_id"], idempotency_key="lp-rep2",
                  text="v2 submitted", final=True)

        # Round 2: fail again (rework 2/2, still quiet, second workbench.rework wake)
        rj2, = self.call("reviewer", "inbox")["assignments"]
        self.assertEqual(rj2["review_context"]["rework_count"], 1)
        rev2 = self.call("reviewer", "submit_review", assignment_id=rj2["assignment_id"], idempotency_key="lp-rev2",
                         verdict="failed", summary="仍有 1 处测试漏覆盖",
                         issues=[{"severity": "medium", "title": "补充并发单测"}],
                         reviewer_model="gemini-4-carbon-medium")
        self.assertEqual(rev2["rework_count"], 2)
        self.assertFalse(rev2["escalated"])
        self.assertFalse(rev2["owner_notified"])
        self.assertTrue(rev2["rework_wake_event_id"])
        self.assertEqual(self.q("SELECT COUNT(*) FROM delivery_outbox WHERE task_id=?", tid)[0][0], 0)

        # Round 3: executor submits v3 -> reviewer passes -> EXACTLY 1 final owner notice!
        aj2, = [a for a in self.call("agent", "inbox")["assignments"] if a["task_id"] == tid]
        self.assertEqual(aj2["origin"], "workbench.rework")
        self.call("agent", "claim", assignment_id=aj2["assignment_id"], idempotency_key="lp-cl3")
        self.call("agent", "submit_deliverable", assignment_id=aj2["assignment_id"], idempotency_key="lp-sub3",
                  deliverable_id=did, title="ADR-0006 PR", artifact_ref="git:repo@333",
                  executor_model="claude-opus-5-5-high")
        self.call("agent", "report", assignment_id=aj2["assignment_id"], idempotency_key="lp-rep3",
                  text="v3 submitted", final=True)
        rj3, = self.call("reviewer", "inbox")["assignments"]
        rev3 = self.call("reviewer", "submit_review", assignment_id=rj3["assignment_id"], idempotency_key="lp-rev3",
                         verdict="passed", summary="全部检查项与测试通过",
                         checks=[{"item": "测试通过", "result": "pass", "evidence": "all green"}],
                         reviewer_model="gemini-4-carbon-medium")
        self.assertEqual(rev3["verdict"], "passed")
        self.assertTrue(rev3["owner_notified"])

        # Exactly 1 notice sent to owner across the entire 3-round cycle
        notices = self.q("SELECT payload_json FROM delivery_outbox WHERE task_id=?", tid)
        self.assertEqual(len(notices), 1)
        payload = json.loads(notices[0][0])
        self.assertTrue(payload.get("one_click_accept"))
        self.assertEqual(payload.get("deliverable_id"), did)
        self.assertIn("做了什么：", payload["text"])
        self.assertIn("交付了什么：", payload["text"])
        self.assertIn("需要你检查：", payload["text"])
        self.assertNotIn("执行：", payload["text"])
        self.assertNotIn("合规：", payload["text"])
        markup = build_telegram_reply_markup(payload)
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], f"accept:{did}")
        card = build_outbound_card_payload("ws", {"delivery_id": "del-1", "task_id": tid}, payload, "bot", "100", "99")
        self.assertEqual(card["deliverable_id"], did)

        # Owner dashboard shows top-pinned "合规已过 · 待最终确认" section with one-click button
        home_html = self.fixture.get("/", self.fixture.owner_auth)
        self.assertIn("合规已过 · 待最终确认", home_html)
        self.assertIn("确认收货并结案", home_html)
        self.assertIn("已自动返工 2 轮", home_html)
        self.assertLess(home_html.index("合规已过 · 待最终确认"), home_html.index("待审批"))

        # Owner clicks one-click "确认收货并结案" -> ACCEPTED + DONE in one transaction
        ver, = self.q("SELECT version FROM tasks WHERE id=?", tid)[0]
        st_ok, loc_ok = self.fixture.post_form(self.fixture.form(
            action="confirm_deliverable_close", nonce="confirm-1", task_id=tid,
            deliverable_id=did, version=str(ver),
        ))
        self.assertEqual(st_ok, 303, loc_ok)
        self.assertIn("ok=", loc_ok, urllib.parse.unquote(loc_ok or ""))
        self.assertEqual(self.q("SELECT status FROM deliverables WHERE id=?", did), [("ACCEPTED",)])
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", tid), [("DONE",)])
        ev_ch, = self.q(
            "SELECT channel FROM task_events WHERE task_id=? AND kind='deliverable_accepted' ORDER BY rowid DESC LIMIT 1",
            tid,
        )[0]
        self.assertEqual(ev_ch, "owner")

    def test_rework_cap_exceeded_stops_auto_rework_and_escalates_to_owner(self):
        from workdesk.policy import set_workspace_policy
        set_workspace_policy(self.db, "ws", review_policy={"max_rework_rounds": 1})
        job = self.assign_to_agent("Cap escalation test", nonce="j-cap")
        tid = job["task_id"]

        # Fail #1: auto-rework (0 < 1 -> rework_count becomes 1, quiet)
        sub1 = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="cap-s1",
                         title="Patch", artifact_ref="git:r@1", kind="code", executor_model="claude-opus-5-5-high")
        did = sub1["deliverable_id"]
        self.call("agent", "report", assignment_id=job["assignment_id"], idempotency_key="cap-r1", text="v1", final=True)
        rj1, = self.call("reviewer", "inbox")["assignments"]
        rev1 = self.call("reviewer", "submit_review", assignment_id=rj1["assignment_id"], idempotency_key="cap-v1",
                         verdict="failed", summary="第一次失败", issues=[{"severity": "high", "title": "bug 1"}])
        self.assertEqual(rev1["rework_count"], 1)
        self.assertFalse(rev1["escalated"])
        self.assertEqual(self.q("SELECT COUNT(*) FROM delivery_outbox WHERE task_id=?", tid)[0][0], 0)

        # Resubmit v2 -> Fail #2: rework_count == 1 == max_rework_rounds -> escalate, DO NOT wake executor!
        aj1, = [a for a in self.call("agent", "inbox")["assignments"] if a["task_id"] == tid]
        self.call("agent", "claim", assignment_id=aj1["assignment_id"], idempotency_key="cap-cl2")
        self.call("agent", "submit_deliverable", assignment_id=aj1["assignment_id"], idempotency_key="cap-s2",
                  deliverable_id=did, title="Patch", artifact_ref="git:r@2", executor_model="claude-opus-5-5-high")
        self.call("agent", "report", assignment_id=aj1["assignment_id"], idempotency_key="cap-r2", text="v2", final=True)
        rj2, = self.call("reviewer", "inbox")["assignments"]
        rev2 = self.call("reviewer", "submit_review", assignment_id=rj2["assignment_id"], idempotency_key="cap-v2",
                         verdict="failed", summary="返工后仍失败", issues=[{"severity": "high", "title": "bug 2"}])
        self.assertTrue(rev2["escalated"])
        self.assertIsNone(rev2["rework_wake_event_id"])
        self.assertTrue(rev2["owner_notified"])
        # Agent inbox has NO new wake event
        self.assertEqual([a for a in self.call("agent", "inbox")["assignments"] if a["task_id"] == tid], [])
        # Owner received exactly 1 escalation notice
        notices = self.q("SELECT payload_json FROM delivery_outbox WHERE task_id=?", tid)
        self.assertEqual(len(notices), 1)
        pl = json.loads(notices[0][0])
        self.assertEqual(pl["kind"], "deliverable_review_escalated")
        self.assertIn("已达上限", pl["text"])
        self.assertIn("历次审核", pl["text"])

    def test_owner_confirm_and_close_blocks_executors_enforces_telegram_provenance_and_partial_deliverables(self):
        from workdesk.contracts import ActorContext
        from workdesk.errors import EvidenceRequired, Forbidden, InvalidOperation
        from workdesk.identity import bind_identity, record_inbound, record_outbound_card

        job = self.assign_to_agent("Provenance & security test", nonce="j-sec")
        tid = job["task_id"]
        sub1 = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="sec-s1",
                         title="Code A", artifact_ref="git:r@a", kind="code", executor_model="claude-opus-5-5-high")
        did1 = sub1["deliverable_id"]
        sub2 = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="sec-s2",
                         title="Notes B", artifact_ref="doc:b", kind="general")
        did2 = sub2["deliverable_id"]

        # Cannot confirm before compliance review passes
        with self.assertRaises(InvalidOperation):
            self.fixture.app.tasks.apply(
                actor=self.fixture.owner, idempotency_key="early-confirm",
                operations=[{"op": "owner_confirm_and_close", "deliverable_id": did1, "evidence_type": "explicit_user"}],
            )

        # Reviewer passes did1
        rj, = self.call("reviewer", "inbox")["assignments"]
        self.call("reviewer", "submit_review", assignment_id=rj["assignment_id"], idempotency_key="sec-pass",
                  verdict="passed", summary="LGTM", reviewer_model="gemini-4-carbon-medium")

        # Any executor attempting to self-sign ACCEPTED via owner_confirm_and_close MUST be Forbidden
        agent_actor = ActorContext("ws", "agent", "editor", "executor")
        reviewer_actor = ActorContext("ws", "reviewer", "editor", "executor")
        for bad_actor, key in ((agent_actor, "forged-1"), (reviewer_actor, "forged-2")):
            with self.assertRaises(Forbidden):
                self.fixture.app.tasks.apply(
                    actor=bad_actor, idempotency_key=key,
                    operations=[{"op": "owner_confirm_and_close", "deliverable_id": did1, "evidence_type": "explicit_user"}],
                )
        self.assertEqual(self.q("SELECT status FROM deliverables WHERE id=?", did1), [("SUBMITTED",)])

        # Telegram channel without a cited real owner inbox message is refused
        tg_owner = ActorContext("ws", "owner", "owner", "telegram")
        with self.assertRaises(EvidenceRequired):
            self.fixture.app.tasks.apply(
                actor=tg_owner, idempotency_key="tg-fake",
                operations=[{"op": "owner_confirm_and_close", "deliverable_id": did1,
                             "evidence_type": "explicit_user", "source_ref": "tg://workbot/1/999"}],
            )

        # Register outbound card with deliverable_id and simulate owner replying /accept on Telegram
        bind_identity(self.db, provider="telegram", bot_id="workbot", external_user_id="888", principal_id="owner")
        record_outbound_card(
            self.db, workspace_id="ws", platform="telegram", bot_id="workbot",
            chat_id="888", message_id="501", kind="report", task_id=tid, deliverable_id=did1,
        )
        intake = record_inbound(
            self.db, workspace_id="ws", platform="telegram", bot_id="workbot",
            update_id="u-acc-1", chat_id="888", message_id="502", external_user_id="888",
            raw_source_ref="tg://workbot/888/502", handled_inline=True, reply_to_message_id="501",
        )
        self.assertEqual(intake["reply_context"]["deliverable_id"], did1)

        # Confirm did1 via Telegram -> did1 ACCEPTED (channel='telegram'), task NOT closed yet because did2 is pending!
        res = self.fixture.app.tasks.apply(
            actor=tg_owner, idempotency_key="tg-acc-1",
            operations=[{"op": "owner_confirm_and_close", "deliverable_id": did1,
                         "evidence_type": "explicit_user", "source_ref": "tg://workbot/888/502"}],
        )[0]
        self.assertEqual(res["status"], "ACCEPTED")
        self.assertFalse(res["closed"])
        self.assertEqual(res["remaining_pending"], [did2])
        self.assertEqual(res["channel"], "telegram")
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", tid), [("DOING",)])
        ev_ch, = self.q(
            "SELECT channel FROM task_events WHERE task_id=? AND kind='deliverable_accepted' ORDER BY rowid DESC LIMIT 1",
            tid,
        )[0]
        self.assertEqual(ev_ch, "telegram")

    def test_workspace_review_policy_overrides_auto_kinds_and_model_routing(self):
        from workdesk.policy import set_workspace_policy
        set_workspace_policy(
            self.db, "ws",
            governance_mode="solo",
            review_policy={
                "default_model": "gemini-4-carbon-fast",
                "fallback_when_same_family": "claude-opus-5-5-max",
                "auto_review_kinds": ["device"],
                "review_budget": {"idle_timeout_s": 90, "total_timeout_s": 240},
            },
        )
        job = self.assign_to_agent("Policy routing test", nonce="j-pol")
        # code is NO LONGER in auto_review_kinds -> no auto review
        s_code = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="pr-c",
                           title="Code", artifact_ref="git:x", kind="code", executor_model="claude-opus-5-5-high")
        self.assertNotIn("review_wake_event_id", s_code)
        # device IS in auto_review_kinds -> dispatches with custom default_model and budget
        s_dev = self.call("agent", "submit_deliverable", assignment_id=job["assignment_id"], idempotency_key="pr-d",
                          title="Watchface", artifact_ref="band:v4", kind="device", executor_model="claude-opus-5-5-high")
        self.assertEqual(s_dev["recommended_model"], "gemini-4-carbon-fast")
        self.assertEqual(s_dev["review_budget"]["idle_timeout_s"], 90)
        self.assertEqual(s_dev["review_budget"]["total_timeout_s"], 240)

    def test_dashboard_distinguishes_internal_step_and_final_deliverable_task_cards(self):
        from workdesk.policy import set_workspace_policy
        set_workspace_policy(self.db, "ws", governance_mode="solo")

        st1, _ = self.fixture.post_form(self.fixture.form(
            action="create", nonce="n-int", title="Internal Substep Card",
            executor_id="agent", step_kind="internal_step", ask="do substep",
        ))
        self.assertEqual(st1, 303)
        st2, _ = self.fixture.post_form(self.fixture.form(
            action="create", nonce="n-fin", title="Final Deliverable Card",
            executor_id="agent", step_kind="deliverable", ask="do release",
        ))
        self.assertEqual(st2, 303)
        jobs = self.call("agent", "inbox")["assignments"]
        tid_int = next(j["task_id"] for j in jobs if j["title"] == "Internal Substep Card")
        tid_fin = next(j["task_id"] for j in jobs if j["title"] == "Final Deliverable Card")

        int_html = self.fixture.get(f"/task/{tid_int}", self.fixture.owner_auth)
        fin_html = self.fixture.get(f"/task/{tid_fin}", self.fixture.owner_auth)
        self.assertIn("内部子步骤", int_html)
        self.assertIn("最终交付任务", fin_html)
        self.assertIn("内部子步骤（合规通过后自动解锁下游）", int_html)
