"""Owner forms dispatch to real executor inbox routes, with receipts attributed to each member."""
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import unittest

import test_owner_console
from workdesk import DelegationProfileAdmin
from workdesk.executors import register, REPORT_WORK_CLASS


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_owner_console.OwnerConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.tokens = {"agent": "a" * 40, "helper": "b" * 40}
        for principal, token in self.tokens.items():
            register(self.fixture.db, "ws", principal, principal.title(), token)
        DelegationProfileAdmin(self.fixture.db, clock=self.fixture.clock).publish(
            owner=self.fixture.owner, work_class=REPORT_WORK_CLASS, max_autonomy_level="agent_supervised", allowed_actions=[])

    def call(self, principal, action, **fields):
        req = Request(self.fixture.base + "/v1/executor/" + action, data=json.dumps(fields).encode(),
                      headers={"Authorization": "Bearer " + self.tokens[principal], "Content-Type": "application/json"})
        with urlopen(req, timeout=5) as response:
            return json.load(response)["result"]

    def submit(self, **fields):
        status, location = self.fixture.post_form(self.fixture.form(**fields))
        self.assertEqual(status, 303)
        self.assertIn("ok=", location, location)

    def test_owner_assigns_agents_accept_report_and_reassign(self):
        page = self.fixture.get("/", self.fixture.owner_auth)
        self.assertIn("选择执行 Agent", page)
        self.assertIn("value='helper'", page)
        self.submit(action="create", nonce="first", title="核对两步", executor_id="agent", ask="核对第一步")
        item, = self.call("agent", "inbox")["assignments"]
        self.assertEqual(item["next_action"], "核对第一步")
        self.assertEqual(self.call("helper", "inbox")["assignments"], [])
        self.assertIsNone(self.fixture.app.handle("/v1/wake/claim", {"workspace_id": "ws"}))
        take = dict(assignment_id=item["assignment_id"], idempotency_key="receive-1")
        accepted = self.call("agent", "claim", **take)
        self.assertEqual(accepted, self.call("agent", "claim", **take))
        self.call("agent", "report", assignment_id=item["assignment_id"], idempotency_key="progress-A", text="第一步已核对")
        tid = item["task_id"]
        (version,), = self.fixture.q("SELECT version FROM tasks WHERE id=?", tid)
        self.submit(action="handoff", nonce="second", task_id=tid, state="READY", version=str(version),
                    executor_id="helper", ask="核对第二步", from_executor="1")
        self.assertEqual(self.call("agent", "inbox")["assignments"], [])
        second, = self.call("helper", "inbox")["assignments"]
        self.call("helper", "claim", assignment_id=second["assignment_id"], idempotency_key="receive-2")
        result = dict(assignment_id=second["assignment_id"], idempotency_key="result-B", text="第二步已核对", final=True)
        self.assertEqual(self.call("helper", "report", **result), self.call("helper", "report", **result))
        self.assertEqual(self.call("helper", "inbox")["assignments"], [])
        self.assertEqual(self.fixture.q("SELECT kind,actor_id FROM task_events WHERE task_id=? AND kind IN "
                                       "('executor_accepted','progress') ORDER BY rowid", tid),
                         [("executor_accepted", "agent"), ("progress", "agent"),
                          ("executor_accepted", "helper"), ("progress", "helper")])
        html = self.fixture.get("/task/" + tid, self.fixture.owner_auth)
        for visible in ("第一步已核对", "第二步已核对", "已接单", "Helper"):
            self.assertIn(visible, html)

    def test_owner_takes_back_a_claimed_assignment(self):
        self.submit(action="create", nonce="taken", title="复核", holder="Helper")
        item, = self.call("helper", "inbox")["assignments"]
        receipt = self.call("helper", "claim", assignment_id=item["assignment_id"], idempotency_key="take")
        self.submit(action="takeback", nonce="recall", task_id=item["task_id"], version=str(receipt["version"]),
                    state="READY", from_executor="1")
        self.assertEqual(self.call("helper", "inbox")["assignments"], [])
        with self.assertRaises(HTTPError) as late:
            self.call("helper", "report", assignment_id=item["assignment_id"], idempotency_key="late", text="late")
        self.assertEqual(late.exception.code, 404)
        self.assertEqual(self.fixture.q("SELECT kind FROM task_events WHERE task_id=? AND kind='progress'", item["task_id"]), [])
