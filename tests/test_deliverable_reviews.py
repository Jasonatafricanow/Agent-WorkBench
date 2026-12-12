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

        # Agent finishes its own hand-in report (task moves DOING -> READY).
        self.call("agent", "report", assignment_id=job["assignment_id"], idempotency_key="rep1",
                  text="done, awaiting review", final=True)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("READY",)])

        # Reviewer claims review assignment: task stays READY (not forced back to DOING).
        self.call("reviewer", "claim", assignment_id=rj["assignment_id"], idempotency_key="rclaim1")
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("READY",)])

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

        # Owner web console shows the structured confirmation summary card (XSS-escaped).
        home_html = self.fixture.get("/", self.fixture.owner_auth)
        self.assertIn("Agent 有条件通过", home_html)
        self.assertIn("gemini-4-carbon-medium", home_html)
        self.assertIn("✅ 2 / ⚠️ 1 / ❌ 0 / ❓ 0", home_html)
        self.assertIn("文案可微调", home_html)
        self.assertNotIn("<script>alert(1)</script>", home_html)

        # DONE gate still requires owner acceptance even after reviewer passed/conditional.
        ver, = self.q("SELECT version FROM tasks WHERE id=?", job["task_id"])[0]
        st_close, loc_close = self.fixture.post_form(self.fixture.form(
            action="move", nonce="early-close", task_id=job["task_id"], version=str(ver), to="DONE", reason="done"))
        self.assertEqual(st_close, 303)
        self.assertIn("err=", loc_close)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", job["task_id"]), [("READY",)])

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

        # If owner accepts directly while in_review, the review wake event is superseded cleanly.
        ver2, = self.q("SELECT version FROM tasks WHERE id=?", job["task_id"])[0]
        st_acc, loc_acc = self.fixture.post_form(self.fixture.form(
            action="deliverable_review", nonce="acc-direct", task_id=job["task_id"], deliverable_id=did,
            version=str(ver2), status="ACCEPTED", reason="直接确认"))
        self.assertEqual(st_acc, 303)
        self.assertIn("ok=", loc_acc)
        self.assertEqual(self.call("reviewer", "inbox")["assignments"], [])
