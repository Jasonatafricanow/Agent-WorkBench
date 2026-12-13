"""End-to-end tests for readable timeline/progress, executor handoff/delegate/roster, and Requester Portal."""
import base64
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode

from workdesk import executors, views
from workdesk.contracts import ActorContext
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.profiles import DelegationProfileAdmin
from workdesk.requester_ui import requester_csrf
from workdesk.storage import migrate, write_transaction
from http.server import ThreadingHTTPServer


class SemanticHandoffAndRequesterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-02T12:00:00Z"
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','主人','human',1,?)", (self.now,))
            c.execute("INSERT INTO principals VALUES('gao','请求人','human',1,?)", (self.now,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','工作','owner','Asia/Shanghai',?)", (self.now,))
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
            c.execute("INSERT INTO memberships VALUES('work','gao','requester',1)")
        self.owner = ActorContext("work", "owner", "owner", "owner")
        DelegationProfileAdmin(self.db).publish(
            owner=self.owner, work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised", allowed_actions=[])
        self.tok_a = "A" * 40
        self.tok_b = "B" * 40
        executors.register(self.db, "work", "codex", "Codex", self.tok_a)
        executors.register(self.db, "work", "agy", "Antigravity (agy)", self.tok_b)
        self.owner_tok = "owner-secret-token-12345"
        self.dash_tok = "viewer-secret-token-12345"
        self.gao_tok = "gao-requester-secret-token-99999"
        self.app = WorkbenchApp(
            self.db, host_token="host-secret-token-1234567890",
            dashboard_token=self.dash_tok, dashboard_workspace="work", dashboard_principal="owner",
            owner_token=self.owner_tok, requester_tokens={"gao": self.gao_tok},
            clock=lambda: self.now,
        )
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, *, headers=None, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = dict(resp.getheaders())
        conn.close()
        return resp.status, hdrs, data

    def _exec(self, token, action, payload=None):
        status, _, data = self._req(
            "POST", f"/v1/executor/{action}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            body=json.dumps(payload or {}).encode(),
        )
        return status, json.loads(data.decode())

    def _basic(self, user, pwd):
        return "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()

    def test_executor_roster_delegate_checkpoint_handoff_and_timeline(self):
        # 1. Roster shows both agents
        st, body = self._exec(self.tok_a, "roster")
        self.assertEqual(st, 200)
        ids = {a["principal_id"] for a in body["result"]["agents"]}
        self.assertEqual(ids, {"codex", "agy"})

        # 2. Codex delegates a new task to agy
        st, body = self._exec(self.tok_a, "delegate", {
            "idempotency_key": "del-1",
            "title": "修复前端时间线显示",
            "goal": "把进展摘要展示出来",
            "to_executor_id": "agy",
            "next_action": "修改 views.py 和 dashboard.py",
            "completed_steps": ["已定位原因"],
            "reason": "由 Codex 派发给 agy",
        })
        self.assertEqual(st, 200)
        task_id = body["result"]["task_id"]
        agy_assign = body["result"]["assignment_id"]

        # 3. agy sees task in inbox WITH latest_checkpoint
        st, inbox = self._exec(self.tok_b, "inbox")
        self.assertEqual(st, 200)
        job = next(j for j in inbox["result"]["assignments"] if j["assignment_id"] == agy_assign)
        self.assertEqual(job["task_id"], task_id)
        self.assertIsNotNone(job["latest_checkpoint"])
        self.assertEqual(job["latest_checkpoint"]["next_action"], "修改 views.py 和 dashboard.py")

        # 4. agy claims, reports twice at different minutes, saves checkpoint, then hands off back to codex
        st, _ = self._exec(self.tok_b, "claim", {"idempotency_key": "c1", "assignment_id": agy_assign})
        self.assertEqual(st, 200)
        st, _ = self._exec(self.tok_b, "report", {
            "idempotency_key": "r1", "assignment_id": agy_assign,
            "text": "【Agent-WorkBench】会话 abc12345\n主题：修复时间线\n完成步骤（1）：更新 views.py",
        })
        self.assertEqual(st, 200)
        self.now = "2026-12-02T12:05:00Z"
        st, _ = self._exec(self.tok_b, "report", {
            "idempotency_key": "r2", "assignment_id": agy_assign,
            "text": "【Agent-WorkBench】会话 abc12345\n主题：修复时间线\n检查通过（1）：unittest",
        })
        self.assertEqual(st, 200)
        st, chk = self._exec(self.tok_b, "checkpoint", {
            "idempotency_key": "chk1", "assignment_id": agy_assign,
            "next_action": "请 Codex 做代码复核",
            "completed_steps": ["修改 views.py", "跑通单元测试"],
            "unverified": ["容器重建验证"],
        })
        self.assertEqual(st, 200)
        self.now = "2026-12-02T12:08:00Z"
        st, hoff = self._exec(self.tok_b, "handoff", {
            "idempotency_key": "h1", "assignment_id": agy_assign,
            "to_executor_id": "codex",
            "next_action": "复核并合并提交",
            "completed_steps": ["已完成开发与测试"],
            "reason": "开发完成，交接给 Codex 验收",
        })
        self.assertEqual(st, 200)
        self.assertEqual(hoff["result"]["to_executor_id"], "codex")

        # 5. Codex now sees the handed-off task in its inbox with updated checkpoint; agy inbox is empty
        st, agy_inbox = self._exec(self.tok_b, "inbox")
        self.assertEqual(agy_inbox["result"]["assignments"], [])
        st, codex_inbox = self._exec(self.tok_a, "inbox")
        self.assertEqual(len(codex_inbox["result"]["assignments"]), 1)
        self.assertEqual(codex_inbox["result"]["assignments"][0]["latest_checkpoint"]["next_action"], "复核并合并提交")

        # 6. Timeline renders summaries instead of "进展 → 进展" chain
        st, _, html = self._req("GET", "/timeline?range=today", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertEqual(st, 200)
        text = html.decode("utf-8")
        self.assertIn("【Agent-WorkBench】会话 abc12345", text)
        self.assertNotIn("进展 → 进展", text)
        self.assertIn("交接：Antigravity (agy) → Codex", text)

    def test_delegate_with_parent_waits_and_child_final_resumes_delegator(self):
        # A parent task owned by agy (delegated by codex without waiting), claimed by agy.
        st, body = self._exec(self.tok_a, "delegate", {
            "idempotency_key": "p-1", "title": "跨机实测父任务", "to_executor_id": "agy",
            "next_action": "让 codex 先跑子任务再继续"})
        self.assertEqual(st, 200)
        parent_id, parent_aid = body["result"]["task_id"], body["result"]["assignment_id"]
        self.assertNotIn("parent_task_id", body["result"])  # no parent -> nobody waits
        st, _ = self._exec(self.tok_b, "claim", {"idempotency_key": "pc", "assignment_id": parent_aid})
        self.assertEqual(st, 200)

        # agy delegates a child to codex and needs the result back.
        st, body = self._exec(self.tok_b, "delegate", {
            "idempotency_key": "c-1", "title": "子任务：在另一台机器跑测试", "to_executor_id": "codex",
            "next_action": "跑测试并回报", "parent_assignment_id": parent_aid})
        self.assertEqual(st, 200, body)
        child_id, child_aid = body["result"]["task_id"], body["result"]["assignment_id"]
        self.assertEqual(body["result"]["parent_status"], "deferred")
        st, agy_inbox = self._exec(self.tok_b, "inbox")
        self.assertEqual(agy_inbox["result"]["assignments"], [])  # parent Run ended cleanly, not "unknown"
        with write_transaction(self.db) as c:
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id=?", (parent_id,)).fetchone()[0], "WAITING")

        # codex finishes the child: that final report IS the reply.
        self.now = "2026-12-02T12:10:00Z"
        st, b = self._exec(self.tok_a, "claim", {"idempotency_key": "cc", "assignment_id": child_aid})
        self.assertEqual(st, 200, b)
        st, b = self._exec(self.tok_a, "report", {"idempotency_key": "cf", "assignment_id": child_aid,
                                                   "text": "测试 14 项全部通过", "final": True})
        self.assertEqual(st, 200, b)

        # agy is woken again on the parent with the child's result.
        st, agy_inbox = self._exec(self.tok_b, "inbox")
        jobs = agy_inbox["result"]["assignments"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["task_id"], parent_id)
        self.assertEqual((jobs[0]["wake_kind"], jobs[0]["origin"]), ("agent_handoff", "workbench.resume"))
        self.assertEqual(jobs[0]["state"], "READY")
        res = jobs[0]["resume_context"]["delegated_results"][0]
        self.assertEqual(res["task_id"], child_id)
        self.assertFalse(res["waiting"])
        self.assertIn("测试 14 项全部通过", res["result"])

    def test_expired_executor_lease_hands_task_back_and_tells_owner(self):
        from workdesk.scheduler import fire_due
        st, body = self._exec(self.tok_a, "delegate", {
            "idempotency_key": "x-1", "title": "会超时的任务", "to_executor_id": "agy", "next_action": "做事"})
        aid, tid = body["result"]["assignment_id"], body["result"]["task_id"]
        st, _ = self._exec(self.tok_b, "claim", {"idempotency_key": "xc", "assignment_id": aid, "lease_seconds": 60})
        self.assertEqual(st, 200)
        fire_due(self.db, now="2026-12-02T13:00:00Z")
        with write_transaction(self.db) as c:
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0], "READY")
            self.assertEqual(c.execute("SELECT status FROM wake_events WHERE id=?", (aid,)).fetchone()[0], "unknown")
            notes = [json.loads(r[0]) for r in c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE task_id=? AND recipient_principal_id='owner'", (tid,))]
        self.assertTrue(any(n["kind"] == "executor_unknown" and "超时" in n["text"] for n in notes))
        fire_due(self.db, now="2026-12-02T14:00:00Z")  # idempotent: no second notice
        with write_transaction(self.db) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM delivery_outbox WHERE dedupe_key=?",
                                       (f"exec-unknown:{aid}",)).fetchone()[0], 1)

    def test_requester_portal_isolation_and_dispatch(self):
        # Owner creates a private task (gao must never see it)
        priv = self.app.tasks.apply(actor=self.owner, idempotency_key="priv-1", operations=[{
            "op": "create_task", "title": "主人私密财务任务", "state": "DOING",
            "evidence_type": "explicit_user", "source_ref": "owner:test",
        }])[0]["task_id"]

        gao_auth = self._basic("gao", self.gao_tok)
        # Gao cannot open owner-only pages
        for forbidden in ("/devices", "/governance", "/projects", "/schedules", "/life"):
            st, _, _ = self._req("GET", forbidden, headers={"Authorization": gao_auth})
            self.assertEqual(st, 403, f"expected 403 on {forbidden}")
        # Gao cannot read owner's private task
        st, _, _ = self._req("GET", f"/task/{priv}", headers={"Authorization": gao_auth})
        self.assertEqual(st, 404)

        # Gao opens portal and creates a request via POST /requester/ops
        st, _, body = self._req("GET", "/", headers={"Authorization": gao_auth})
        self.assertEqual(st, 200)
        html = body.decode("utf-8")
        self.assertIn("协作工作台", html)
        self.assertNotIn("主人私密财务任务", html)
        self.assertNotIn("设备与 Agent", html)

        csrf = requester_csrf(self.gao_tok)
        form = urlencode({
            "csrf": csrf, "nonce": "n1", "back": "/", "action": "create_request",
            "title": "请帮我核对本月合同条款", "goal": "重点看第三章付款周期", "official_due": "2026-12-10",
        }).encode()
        st, hdrs, _ = self._req("POST", "/requester/ops", headers={
            "Authorization": gao_auth, "Content-Type": "application/x-www-form-urlencoded",
            "Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
        }, body=form)
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs.get("Location", ""), hdrs.get("Location", ""))

        # Verify task exists for gao AND owner, plus wake_event + outbox notice
        st, _, body2 = self._req("GET", "/", headers={"Authorization": gao_auth})
        self.assertIn("请帮我核对本月合同条款", body2.decode("utf-8"))
        st, _, owner_html = self._req("GET", "/", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertIn("请帮我核对本月合同条款", owner_html.decode("utf-8"))

        # Gao posts a follow-up note on her task
        ov = self.app.tasks.overview(actor=ActorContext("work", "gao", "requester", "requester"), limit=10)
        req_tid = ov["tasks"][0]["id"]
        note_form = urlencode({
            "csrf": csrf, "nonce": "n2", "back": f"/task/{req_tid}",
            "action": "requester_note", "task_id": req_tid, "text": "补充：已上传扫描件到网盘",
        }).encode()
        st, hdrs2, _ = self._req("POST", "/requester/ops", headers={
            "Authorization": gao_auth, "Content-Type": "application/x-www-form-urlencoded",
            "Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
        }, body=note_form)
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs2.get("Location", ""), hdrs2.get("Location", ""))
        st, _, detail = self._req("GET", f"/task/{req_tid}", headers={"Authorization": gao_auth})
        self.assertIn("补充：已上传扫描件到网盘", detail.decode("utf-8"))

        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as c:
            notices = [r[0] for r in c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE task_id=? AND recipient_principal_id='owner'",
                (req_tid,)).fetchall()]
        self.assertEqual(len(notices), 2)
        self.assertTrue(any("新派单" in n for n in notices))
        self.assertTrue(any("留言" in n for n in notices))

    def test_owner_governance_csv_import_and_delegation_profile_admin(self):
        import sqlite3
        from contextlib import closing
        from workdesk.owner_ui import csrf_value

        owner_auth = self._basic("owner", self.owner_tok)
        viewer_auth = self._basic("viewer", self.dash_tok)
        self.assertEqual(self._req("GET", "/governance", headers={"Authorization": viewer_auth})[0], 403)
        st, _, gov_html = self._req("GET", "/governance", headers={"Authorization": owner_auth})
        self.assertEqual(st, 200)
        self.assertIn("业务表 CSV 批量导入与差异对账", gov_html.decode("utf-8"))
        self.assertIn("渐进式委托策略管理", gov_html.decode("utf-8"))

        def owner_post(fields):
            body = urlencode({"csrf": csrf_value(self.owner_tok), **fields}).encode()
            return self._req("POST", "/owner/ops", headers={
                "Authorization": owner_auth,
                "Content-Type": "application/x-www-form-urlencoded",
                "Host": f"127.0.0.1:{self.port}",
                "Origin": f"http://127.0.0.1:{self.port}",
            }, body=body)

        # 1. Import initial CSV batch -> 2 tasks created
        st, hdrs, _ = owner_post({
            "nonce": "imp-1", "back": "/governance", "action": "import_csv",
            "source_name": "专利官文表", "period": "2026-12",
            "mapping": "案号=external_key,名称=title,官方期限=official_due_local,目标=goal",
            "csv_text": "案号,名称,官方期限,目标\nCN-01,一通答复,2026-12-15,核对权利要求\nCN-02,年费缴纳,2026-12-20,确认费减备案\n",
        })
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs.get("Location", ""))

        # 2. Import updated CSV batch -> CN-01 due moved, CN-02 missing -> owner applies both in 1 click!
        st, hdrs, _ = owner_post({
            "nonce": "imp-2", "back": "/governance", "action": "import_csv",
            "source_name": "专利官文表", "period": "2026-12-B",
            "csv_text": "案号,名称,官方期限,目标\nCN-01,一通答复,2026-12-25,核对权利要求\n",
        })
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs.get("Location", ""))

        ov = self.app.tasks.overview(actor=self.owner, limit=50)
        due_req = next(h for h in ov["my_human_actions"] if "官方截止日变了" in h["title"])
        miss_req = next(h for h in ov["my_human_actions"] if "新表里没有了" in h["title"])

        st, hdrs, _ = owner_post({"nonce": "ap-due", "back": "/", "action": "human_apply",
                                  "human_action_id": due_req["id"], "delay_kind": "external_wait"})
        self.assertIn("ok=", hdrs.get("Location", ""))
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=due_req["task_id"])["task"]["official_due_local"], "2026-12-25")

        st, hdrs, _ = owner_post({"nonce": "ap-miss", "back": "/", "action": "human_apply",
                                  "human_action_id": miss_req["id"]})
        self.assertIn("ok=", hdrs.get("Location", ""))
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=miss_req["task_id"])["task"]["state"], "DONE")

        # 3. Publish delegation profile via web UI + run promotion review + 1-click approve promotion
        st, hdrs, _ = owner_post({
            "nonce": "prof-1", "back": "/governance", "action": "publish_profile",
            "work_class": "code-delivery", "max_autonomy_level": "agent_bounded",
            "allowed_actions": "run_tests,open_pr", "reversible_actions": "run_tests",
            "review_actions": "open_pr", "approval_conditions": "prod_deploy",
            "min_verified_successes": "1", "min_acceptance_ratio": "1.0",
            "max_rework_ratio": "0.0", "max_policy_violations": "0",
        })
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs.get("Location", ""))

        # Delegate task under code-delivery at agent_supervised, submit & accept deliverable
        res = self.app.tasks.apply(actor=self.owner, idempotency_key="del-code-1", operations=[
            {"op": "create_task", "ref": "tc", "title": "构建自动检查流", "state": "READY",
             "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "test"},
            {"op": "assign_responsibility", "task_id": "$tc", "executor_id": "agy",
             "work_class": "code-delivery", "autonomy_level": "agent_supervised",
             "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign"},
        ])
        tc_id, tc_aid = res[0]["task_id"], res[1]["wake_event_id"]
        self._exec(self.tok_b, "claim", {"idempotency_key": "cc-1", "assignment_id": tc_aid})
        _, dlv = self._exec(self.tok_b, "submit_deliverable", {
            "idempotency_key": "dc-1", "assignment_id": tc_aid,
            "title": "CI 脚本", "artifact_ref": "ci.yml",
        })
        tver = self.app.tasks.read(actor=self.owner, task_id=tc_id)["task"]["version"]
        owner_post({"nonce": "acc-c1", "back": "/", "action": "deliverable_review",
                    "deliverable_id": dlv["result"]["deliverable_id"], "task_id": tc_id,
                    "version": str(tver), "status": "ACCEPTED"})

        # Trigger promotion review via UI -> generates promotion_review -> owner applies in 1 click!
        st, hdrs, _ = owner_post({"nonce": "promo-scan", "back": "/governance", "action": "run_promotion_review"})
        self.assertIn("ok=", hdrs.get("Location", ""))
        ov2 = self.app.tasks.overview(actor=self.owner, limit=50)
        promo_req = next(h for h in ov2["my_human_actions"] if "委托升级建议" in h["title"])
        st, hdrs, _ = owner_post({"nonce": "promo-apply", "back": "/", "action": "human_apply",
                                  "human_action_id": promo_req["id"]})
        self.assertIn("ok=", hdrs.get("Location", ""))
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=tc_id)["responsibility"]["autonomy_level"],
                         "agent_bounded")


if __name__ == "__main__":
    unittest.main()
