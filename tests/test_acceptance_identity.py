"""Acceptance gate, write provenance, audit reads and owner-approved Agent batches (PR acceptance-identity-1).

- A task with deliverables closes only after every deliverable is accepted; the owner in person may waive it
  with a reason, nobody else may.
- Every event records the transport that wrote it (channel), so "the owner clicked it" is distinguishable.
- An executor with the owner's audit_read grant reads tasks/events through its own token, never the DB file.
- An Agent changes WorkBench data outside its own assignment only through a batch the owner approved, and the
  changes are written under the Agent's own identity with the approval as evidence.
"""
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import test_owner_console
from test_framework import Base
from workdesk import DelegationProfileAdmin
from workdesk.approvals import ApprovalService
from workdesk.audit_query import grant
from workdesk.contracts import ActorContext
from workdesk.errors import Forbidden, InvalidOperation
from workdesk.executors import REPORT_WORK_CLASS, register

NOW = "2026-11-18T08:00:00Z"


class AcceptanceGateTests(Base):
    def _task_with_submitted_deliverable(self, key="g"):
        t = self.task(key)
        self.apply(self.owner, key + "-reg", {"op": "register_deliverable", "task_id": t, "expected_version": 1,
                                              "title": "Report v1", "artifact_ref": "git:abc",
                                              "evidence_type": "explicit_user"})
        did, = self.q("SELECT id FROM deliverables WHERE task_id=?", t)[0]
        receipt = self.sent_delivery(t, key="d-" + key)
        self.apply(self.owner, key + "-sub", {"op": "update_deliverable", "deliverable_id": did, "task_id": t,
                                              "expected_version": 2, "status": "SUBMITTED",
                                              "receipt_ref": receipt, "evidence_type": "verified_tool"})
        version, = self.q("SELECT version FROM tasks WHERE id=?", t)[0]
        return t, did, version

    def done(self, actor, key, task, version, **extra):
        return self.apply(actor, key, {"op": "transition", "task_id": task, "expected_version": version, "to": "DONE",
                                       "evidence_type": "explicit_user", "source_ref": "owner-web:" + key,
                                       "reason": "finished", **extra})

    def test_task_without_deliverables_closes_as_before(self):
        t = self.task()
        self.done(self.owner, "close", t, 1)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DONE",)])

    def test_pending_deliverable_blocks_done(self):
        t, did, version = self._task_with_submitted_deliverable()
        with self.assertRaises(InvalidOperation) as err:
            self.done(self.owner, "close", t, version)
        self.assertEqual(err.exception.details["pending_deliverables"], [did])
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DOING",)])

    def test_owner_in_person_may_waive_with_reason_and_it_is_recorded(self):
        t, did, version = self._task_with_submitted_deliverable()
        owner_web = ActorContext("ws", "owner", "owner", "owner")
        self.done(owner_web, "close", t, version, waive_acceptance="no review needed for a typo fix")
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DONE",)])
        after, channel = self.q("SELECT after_json, channel FROM task_events WHERE task_id=? AND kind='state_changed' "
                                "ORDER BY rowid DESC LIMIT 1", t)[0]
        after = json.loads(after)
        self.assertEqual(after["acceptance_waived"]["reason"], "no review needed for a typo fix")
        self.assertEqual(after["acceptance_waived"]["deliverables"], [{"id": did, "status": "SUBMITTED"}])
        self.assertEqual(channel, "owner")

    def test_only_the_owner_in_person_may_waive(self):
        t, _, version = self._task_with_submitted_deliverable()
        ref = self.inbox_from("owner")
        via_chat = ActorContext("ws", "owner", "owner", "telegram")
        with self.assertRaises(Forbidden):
            self.apply(via_chat, "close", {"op": "transition", "task_id": t, "expected_version": version, "to": "DONE",
                                           "evidence_type": "explicit_user", "source_ref": ref, "reason": "done",
                                           "waive_acceptance": "trust me"})
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DOING",)])

    def test_accepted_deliverable_lets_the_task_close(self):
        t, did, version = self._task_with_submitted_deliverable()
        owner_web = ActorContext("ws", "owner", "owner", "owner")
        self.apply(owner_web, "accept",
                   {"op": "update_deliverable", "deliverable_id": did, "task_id": t, "expected_version": version,
                    "status": "ACCEPTED", "evidence_type": "explicit_user", "source_ref": "owner-web:a",
                    "reason": "ok"},
                   {"op": "transition", "task_id": t, "to": "DONE", "evidence_type": "explicit_user",
                    "source_ref": "owner-web:a", "reason": "ok"})
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DONE",)])

    def test_every_event_records_its_channel(self):
        t = self.task()
        self.assertEqual(self.q("SELECT DISTINCT channel FROM task_events WHERE task_id=?", t), [("cli",)])

    def test_waiver_must_be_a_reason_not_a_flag(self):
        t, _, version = self._task_with_submitted_deliverable()
        owner_web = ActorContext("ws", "owner", "owner", "owner")
        with self.assertRaises(InvalidOperation):
            self.done(owner_web, "close", t, version, waive_acceptance=True)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DOING",)])

    def test_owner_may_accept_their_own_draft_and_then_close(self):
        t = self.task()
        self.apply(self.owner, "reg", {"op": "register_deliverable", "task_id": t, "expected_version": 1,
                                       "title": "Notes", "artifact_ref": "doc:1", "evidence_type": "explicit_user"})
        did, = self.q("SELECT id FROM deliverables WHERE task_id=?", t)[0]
        owner_web = ActorContext("ws", "owner", "owner", "owner")
        self.apply(owner_web, "acc", {"op": "update_deliverable", "deliverable_id": did, "task_id": t,
                                      "expected_version": 2, "status": "ACCEPTED", "evidence_type": "explicit_user",
                                      "source_ref": "owner-web:acc", "reason": "ok"},
                   {"op": "transition", "task_id": t, "to": "DONE", "evidence_type": "explicit_user",
                    "source_ref": "owner-web:acc", "reason": "ok"})
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DONE",)])

    def test_owner_may_discard_own_draft_without_rework_or_waking_agent(self):
        t = self.task()
        self.apply(self.owner, "reg", {"op": "register_deliverable", "task_id": t, "expected_version": 1,
                                       "title": "Rough draft", "artifact_ref": "doc:1", "evidence_type": "explicit_user"})
        did, = self.q("SELECT id FROM deliverables WHERE task_id=?", t)[0]
        before_next, = self.q("SELECT next_action FROM tasks WHERE id=?", t)[0]
        owner_web = ActorContext("ws", "owner", "owner", "owner")
        res = self.apply(owner_web, "disc", {"op": "update_deliverable", "deliverable_id": did, "task_id": t,
                                             "expected_version": 2, "status": "REJECTED", "evidence_type": "explicit_user",
                                             "source_ref": "owner-web:disc", "reason": "no longer needed"})[0]
        self.assertNotIn("wake_event_id", res)
        self.assertEqual(self.q("SELECT next_action FROM tasks WHERE id=?", t)[0][0], before_next)
        self.assertEqual(self.q("SELECT COUNT(*) FROM work_checkpoints WHERE task_id=?", t)[0][0], 0)
        self.done(owner_web, "close-after-discard", t, 3)
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DONE",)])

    def test_a_chat_host_cannot_accept_a_draft(self):
        t = self.task()
        self.apply(self.owner, "reg", {"op": "register_deliverable", "task_id": t, "expected_version": 1,
                                       "title": "Notes", "artifact_ref": "doc:1", "evidence_type": "explicit_user"})
        did, = self.q("SELECT id FROM deliverables WHERE task_id=?", t)[0]
        with self.assertRaises(InvalidOperation):
            self.apply(ActorContext("ws", "owner", "owner", "telegram"), "acc",
                       {"op": "update_deliverable", "deliverable_id": did, "task_id": t, "expected_version": 2,
                        "status": "ACCEPTED", "evidence_type": "explicit_user",
                        "source_ref": self.inbox_from("owner"), "reason": "ok"})

    def test_merging_unaccepted_deliverables_into_a_done_task_is_refused(self):
        source, _, version = self._task_with_submitted_deliverable("src")
        target = self.task("tgt")
        self.done(self.owner, "close-tgt", target, 1)
        with self.assertRaises(InvalidOperation):
            self.apply(self.owner, "merge", {"op": "merge_tasks", "task_id": source, "expected_version": version,
                                             "target_task_id": target, "evidence_type": "explicit_user",
                                             "source_ref": "owner-web:m", "reason": "dup"})
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", source), [("DOING",)])


class ExecutorAuditAndProposalTests(Base):
    def setUp(self):
        self.fixture = test_owner_console.OwnerConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db, self.q = self.fixture.db, self.fixture.q
        self.tokens = {"agent": "a" * 40, "helper": "b" * 40}
        for principal, token in self.tokens.items():
            register(self.fixture.db, "ws", principal, principal.title(), token)
        DelegationProfileAdmin(self.fixture.db, clock=self.fixture.clock).publish(
            owner=self.fixture.owner, work_class=REPORT_WORK_CLASS, max_autonomy_level="agent_supervised",
            allowed_actions=[])

    def call(self, principal, action, **fields):
        req = Request(self.fixture.base + "/v1/executor/" + action, data=json.dumps(fields).encode(),
                      headers={"Authorization": "Bearer " + self.tokens[principal], "Content-Type": "application/json"})
        with urlopen(req, timeout=5) as response:
            return json.load(response)["result"]

    def call_status(self, principal, action, **fields):
        try:
            self.call(principal, action, **fields)
        except HTTPError as exc:
            return exc.code, json.load(exc)["error"]
        return 200, None

    def owner_task(self, title, state="DOING"):
        return self.fixture.apply(self.fixture.owner, "mk-" + title,
                                  {"op": "create_task", "title": title, "state": state,
                                   "evidence_type": "explicit_user"})[0]["task_id"]

    def assignment(self):
        status, location = self.fixture.post_form(self.fixture.form(action="create", nonce="job", title="Clean up",
                                                                    executor_id="agent", ask="tidy old tasks"))
        self.assertEqual(status, 303)
        item, = self.call("agent", "inbox")["assignments"]
        self.call("agent", "claim", assignment_id=item["assignment_id"], idempotency_key="take")
        return item

    # ------------------------------------------------------------- audit_read
    def test_task_query_needs_the_owner_grant(self):
        t = self.owner_task("Audit me")
        status, error = self.call_status("agent", "task_query", kind="get_task", task_id=t)
        self.assertEqual(status, 403)
        grant(self.db, workspace="ws", principal="agent", capability="audit_read", granted_by="owner",
              source_ref="test", now=NOW)
        got = self.call("agent", "task_query", kind="get_task", task_id=t)
        self.assertEqual(got["result"]["task"]["id"], t)
        self.assertEqual([e["kind"] for e in got["result"]["events"]], ["created"])
        listed = self.call("agent", "task_query", kind="list_tasks", states=["DOING"])
        self.assertIn(t, [row["id"] for row in listed["result"]])
        events = self.call("agent", "task_query", kind="events", task_id=t, channel="cli")
        self.assertEqual(len(events["result"]), 1)
        # Another executor without the grant still sees nothing, and a revoke takes effect at once.
        self.assertEqual(self.call_status("helper", "task_query", kind="list_tasks")[0], 403)
        grant(self.db, workspace="ws", principal="agent", capability="audit_read", granted_by="owner",
              source_ref="test", now=NOW, revoke=True)
        self.assertEqual(self.call_status("agent", "task_query", kind="list_tasks")[0], 403)

    def test_only_the_owner_may_grant(self):
        with self.assertRaises(Forbidden):
            grant(self.db, workspace="ws", principal="agent", capability="audit_read", granted_by="agent",
                  source_ref="test", now=NOW)
        with self.assertRaises(InvalidOperation):  # a typo / a human is not an executor
            grant(self.db, workspace="ws", principal="gao", capability="audit_read", granted_by="owner",
                  source_ref="test", now=NOW)

    # ---------------------------------------------------------- propose / apply
    def _propose(self, item, ops, key="p1"):
        return self.call("agent", "request_approval", assignment_id=item["assignment_id"], idempotency_key=key,
                         summary="Move stale task back to READY", tool_name="workbench.apply_ops",
                         action_details={"operations": ops})

    def _approve(self, approval_id):
        ApprovalService(self.db, clock=self.fixture.clock).decide(
            approver=ActorContext("ws", "owner", "owner", "owner"), approval_id=approval_id, approve=True,
            source_ref="owner-web:approve-" + approval_id)

    def test_approved_batch_runs_as_the_agent_once(self):
        stale = self.owner_task("Stale")
        item = self.assignment()
        ops = [{"op": "transition", "task_id": stale, "expected_version": 1, "to": "READY",
                "reason": "stalled 10+ days"}]
        proposal = self._propose(item, ops)
        # Not approved yet: nothing runs.
        self.assertEqual(self.call_status("agent", "apply_approved_ops", idempotency_key="a0",
                                          approval_id=proposal["approval_id"], operations=ops)[0], 403)
        self._approve(proposal["approval_id"])
        # Different operations than approved are refused.
        tampered = [dict(ops[0], to="CANCELLED")]
        self.assertEqual(self.call_status("agent", "apply_approved_ops", idempotency_key="a1",
                                          approval_id=proposal["approval_id"], operations=tampered)[0], 403)
        result = self.call("agent", "apply_approved_ops", idempotency_key="a2",
                           approval_id=proposal["approval_id"], operations=ops)
        self.assertEqual(result["results"][0]["op"], "transition")
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", stale), [("READY",)])
        self.assertEqual(self.q("SELECT actor_id, evidence_type, source_ref, channel FROM task_events "
                                "WHERE task_id=? AND kind='state_changed'", stale),
                         [("agent", "verified_tool", proposal["approval_id"], "executor")])
        # The approval is single-use.
        self.assertEqual(self.call_status("agent", "apply_approved_ops", idempotency_key="a3",
                                          approval_id=proposal["approval_id"], operations=ops)[0], 403)

    def test_approved_batch_cannot_close_a_task_past_the_acceptance_gate_or_waive_it(self):
        item = self.assignment()
        # Waiving acceptance or changing responsibility cannot even be proposed.
        status, error = self.call_status("agent", "request_approval", assignment_id=item["assignment_id"],
                                         idempotency_key="bad", summary="x", tool_name="workbench.apply_ops",
                                         action_details={"operations": [{"op": "assign_responsibility",
                                                                         "task_id": item["task_id"]}]})
        self.assertEqual(status, 422)
        status, error = self.call_status("agent", "request_approval", assignment_id=item["assignment_id"],
                                         idempotency_key="bad2", summary="x", tool_name="workbench.apply_ops",
                                         action_details={"operations": [{"op": "transition", "to": "DONE",
                                                                         "task_id": item["task_id"],
                                                                         "waive_acceptance": "pls"}]})
        self.assertEqual(status, 422)

    def test_another_agent_cannot_use_someone_elses_approval(self):
        stale = self.owner_task("Stale2")
        item = self.assignment()
        ops = [{"op": "transition", "task_id": stale, "expected_version": 1, "to": "READY", "reason": "x"}]
        proposal = self._propose(item, ops, key="p2")
        self._approve(proposal["approval_id"])
        self.assertEqual(self.call_status("helper", "apply_approved_ops", idempotency_key="h1",
                                          approval_id=proposal["approval_id"], operations=ops)[0], 404)

    def test_owner_sees_every_proposed_operation_and_hidden_tail_ops_are_refused(self):
        tasks = [self.owner_task(f"Old {i}") for i in range(13)]
        item = self.assignment()
        ops = [{"op": "transition", "task_id": t, "expected_version": 1, "to": "READY", "reason": "stale"}
               for t in tasks]
        sneaky = ops[:12] + [{"op": "assign_responsibility", "task_id": tasks[12]}]
        self.assertEqual(self.call_status("agent", "request_approval", assignment_id=item["assignment_id"],
                                          idempotency_key="sneak", summary="tidy", tool_name="workbench.apply_ops",
                                          action_details={"operations": sneaky})[0], 422)
        too_many = ops * 4  # 52 > 40
        self.assertEqual(self.call_status("agent", "request_approval", assignment_id=item["assignment_id"],
                                          idempotency_key="many", summary="tidy", tool_name="workbench.apply_ops",
                                          action_details={"operations": too_many})[0], 422)
        proposal = self._propose(item, ops, key="all13")
        details, = self.q("SELECT details_text FROM approval_requests WHERE id=?", proposal["approval_id"])[0]
        self.assertIn("共 13 条", details)
        self.assertIn("13. transition 「Old 12」 to=READY", details)
        home = self.fixture.get("/", self.fixture.owner_auth)
        self.assertIn("13. transition 「Old 12」 to=READY", home)

    def test_proposed_patch_fields_are_expanded_per_key_so_long_values_do_not_hide_other_fields(self):
        t = self.owner_task("Target")
        item = self.assignment()
        ops = [{"op": "patch_task", "task_id": t, "expected_version": 1,
                "fields": {"goal": "很长的目标说明" * 20, "priority": 0, "title": "新标题"}, "reason": "adjust"}]
        proposal = self._propose(item, ops, key="patch-fields")
        details, = self.q("SELECT details_text FROM approval_requests WHERE id=?", proposal["approval_id"])[0]
        self.assertIn("fields.goal=", details)
        self.assertIn("fields.priority=0", details)
        self.assertIn("fields.title=新标题", details)

    def test_approved_done_is_still_stopped_by_the_acceptance_gate(self):
        t = self.owner_task("Has deliverable")
        self.fixture.apply(self.fixture.owner, "reg", {"op": "register_deliverable", "task_id": t,
                                                     "expected_version": 1, "title": "R", "artifact_ref": "x",
                                                     "evidence_type": "explicit_user"})
        item = self.assignment()
        ops = [{"op": "transition", "task_id": t, "expected_version": 2, "to": "DONE", "reason": "looks done"}]
        proposal = self._propose(item, ops, key="done")
        self._approve(proposal["approval_id"])
        status, error = self.call_status("agent", "apply_approved_ops", idempotency_key="d1",
                                         approval_id=proposal["approval_id"], operations=ops)
        self.assertEqual(status, 422)
        self.assertEqual(error["field"], "waive_acceptance")
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", t), [("DOING",)])

    def test_expired_approval_cannot_be_applied(self):
        stale = self.owner_task("Stale3")
        item = self.assignment()
        ops = [{"op": "transition", "task_id": stale, "expected_version": 1, "to": "READY", "reason": "x"}]
        proposal = self.call("agent", "request_approval", assignment_id=item["assignment_id"], idempotency_key="exp",
                             summary="x", tool_name="workbench.apply_ops", action_details={"operations": ops},
                             expires_hours=1)
        self._approve(proposal["approval_id"])
        self.fixture.clock.now = "2026-11-18T09:30:00Z"  # 90 minutes later
        self.assertEqual(self.call_status("agent", "apply_approved_ops", idempotency_key="e1",
                                          approval_id=proposal["approval_id"], operations=ops)[0], 403)

    def test_approval_decision_records_the_owner_channel(self):
        stale = self.owner_task("Stale4")
        item = self.assignment()
        ops = [{"op": "transition", "task_id": stale, "expected_version": 1, "to": "READY", "reason": "x"}]
        proposal = self._propose(item, ops, key="ch")
        self._approve(proposal["approval_id"])
        self.assertEqual(self.q("SELECT channel FROM task_events WHERE kind='approval_decided'"), [("owner",)])
