"""End-to-end tests for P0 Always-On upgrades:
1. Deferred approval & ask_human auto-resume (owner + requester)
2. Multi-machine heartbeat, repo awareness & Agent Command Center UI
3. Deliverables submission, acceptance, and auto-rework wake loop
"""
import base64
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.owner_ui import csrf_value
from workdesk.profiles import DelegationProfileAdmin
from workdesk.requester_ui import requester_csrf
from workdesk.storage import migrate, write_transaction


class AlwaysOnP0Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-03T01:00:00Z"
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
        self.tok_agy = "A" * 40
        self.tok_codex = "B" * 40
        executors.register(self.db, "work", "agy", "Antigravity (agy)", self.tok_agy)
        executors.register(self.db, "work", "codex", "Codex", self.tok_codex)
        self.owner_tok = "owner-secret-token-12345"
        self.dash_tok = "viewer-secret-token-12345"
        self.gao_tok = "gao-requester-secret-token-99999"
        self.host_tok = "host-secret-token-1234567890"
        self.comp_tok = "C" * 32
        from workdesk.identity import bind_identity
        bind_identity(self.db, provider="telegram", bot_id="companion", external_user_id="777001", principal_id="owner")
        self.app = WorkbenchApp(
            self.db, host_token=self.host_tok,
            dashboard_token=self.dash_tok, dashboard_workspace="work", dashboard_principal="owner",
            owner_token=self.owner_tok, requester_tokens={"gao": self.gao_tok},
            companion_token=self.comp_tok, companion_bot_id="companion",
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

    def _owner_post(self, fields):
        form = urlencode({"csrf": csrf_value(self.owner_tok), **fields}).encode()
        return self._req("POST", "/owner/ops", headers={
            "Authorization": self._basic("owner", self.owner_tok),
            "Content-Type": "application/x-www-form-urlencoded",
            "Host": f"127.0.0.1:{self.port}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }, body=form)

    def _gao_post(self, fields):
        form = urlencode({"csrf": requester_csrf(self.gao_tok), **fields}).encode()
        return self._req("POST", "/requester/ops", headers={
            "Authorization": self._basic("gao", self.gao_tok),
            "Content-Type": "application/x-www-form-urlencoded",
            "Host": f"127.0.0.1:{self.port}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }, body=form)

    def _assign_task_to_agy(self, title="测试任务", requester_id=None):
        ops = [
            {"op": "create_task", "ref": "t", "title": title, "state": "READY",
             "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "test",
             **({"requester_id": requester_id} if requester_id else {})},
            {"op": "assign_responsibility", "task_id": "$t", "executor_id": "agy",
             "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
             "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign"},
        ]
        res = self.app.tasks.apply(actor=self.owner, idempotency_key=f"mk-{title}", operations=ops)
        return res[0]["task_id"], res[1]["wake_event_id"]

    def test_deferred_approval_and_auto_resume(self):
        tid, aid = self._assign_task_to_agy("部署生产容器")
        st, _ = self._exec(self.tok_agy, "claim", {"idempotency_key": "c1", "assignment_id": aid})
        self.assertEqual(st, 200)

        # Agent requests approval -> pauses run
        st, body = self._exec(self.tok_agy, "request_approval", {
            "idempotency_key": "apr1",
            "assignment_id": aid,
            "summary": "重建 workbench 生产容器",
            "tool_name": "docker_deploy",
            "completed_steps": ["单元测试全部通过"],
        })
        self.assertEqual(st, 200)
        apr_id = body["result"]["approval_id"]
        self.assertEqual(body["result"]["status"], "deferred")

        # Assignment left agy's active inbox while waiting for human approval
        st, inbox = self._exec(self.tok_agy, "inbox")
        self.assertEqual(inbox["result"]["assignments"], [])

        # Owner dashboard & task page render the pending approval with auto-wake tag
        st, _, html = self._req("GET", f"/task/{tid}", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertEqual(st, 200)
        text = html.decode("utf-8")
        self.assertIn("重建 workbench 生产容器", text)
        self.assertIn("自动唤醒 Agent", text)

        # Owner approves via web form
        st, hdrs, _ = self._owner_post({"nonce": "n-apr", "back": f"/task/{tid}", "action": "approval",
                                        "approval_id": apr_id, "approve": "1"})
        self.assertEqual(st, 303)

        # Agent immediately gets a workbench.resume wake assignment with resume_context!
        st, inbox2 = self._exec(self.tok_agy, "inbox")
        self.assertEqual(len(inbox2["result"]["assignments"]), 1)
        job = inbox2["result"]["assignments"][0]
        self.assertEqual(job["origin"], "workbench.resume")
        self.assertEqual(job["state"], "READY")
        self.assertEqual(job["resume_context"]["latest_approval"]["status"], "approved")

    def test_ask_human_requester_and_auto_resume(self):
        tid, aid = self._assign_task_to_agy("核对请求人合同条款", requester_id="gao")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "c2", "assignment_id": aid})

        # Agent asks requester (gao) for clarification
        st, body = self._exec(self.tok_agy, "ask_human", {
            "idempotency_key": "ask1",
            "assignment_id": aid,
            "question": "付款周期按自然日还是工作日？",
            "details": "合同第三章未写明计日口径",
            "target": "requester",
            "request_kind": "decision",
        })
        self.assertEqual(st, 200)
        hid = body["result"]["human_action_id"]

        # Gao sees the pending question in her Requester Portal!
        st, _, html = self._req("GET", "/", headers={"Authorization": self._basic("gao", self.gao_tok)})
        self.assertEqual(st, 200)
        self.assertIn("付款周期按自然日还是工作日", html.decode("utf-8"))

        # Gao answers via /requester/ops
        st, _, _ = self._gao_post({"nonce": "g-rep1", "back": "/", "action": "respond_human_action",
                                   "human_action_id": hid, "reply": "按工作日计算，15个工作日内付款"})
        self.assertEqual(st, 303)

        # Agent automatically wakes with Gao's exact reply in resume_context!
        st, inbox = self._exec(self.tok_agy, "inbox")
        self.assertEqual(len(inbox["result"]["assignments"]), 1)
        job = inbox["result"]["assignments"][0]
        self.assertEqual(job["origin"], "workbench.resume")
        self.assertEqual(job["resume_context"]["latest_human_response"]["response"]["reply"],
                         "按工作日计算，15个工作日内付款")

    def test_heartbeat_repo_awareness_and_command_center_ui(self):
        st, hb = self._exec(self.tok_agy, "heartbeat", {
            "status": "idle",
            "wake_enabled": True,
            "hostname": "Workstation",
            "repos": [
                {"name": "Agent-WorkBench", "branch": "feat/p0", "dirty": True},
                {"name": "MR-Mem", "branch": "main", "dirty": False},
            ],
            "capabilities": {"mode": "accept-edits", "recent_run": {"status": "completed", "summary": "OK"}},
        })
        self.assertEqual(st, 200)
        self.assertEqual(hb["result"]["repo_count"], 2)

        # Roster exposes online status, wake_enabled, and repos
        st, roster = self._exec(self.tok_codex, "roster")
        self.assertEqual(st, 200)
        agy = next(a for a in roster["result"]["agents"] if a["principal_id"] == "agy")
        self.assertTrue(agy["online"])
        self.assertTrue(agy["wake_enabled"])
        self.assertEqual([r["name"] for r in agy["repos"]], ["Agent-WorkBench", "MR-Mem"])

        # Command Center (/devices) renders KPIs, online badge, repo pills, and wake test button
        st, _, html = self._req("GET", "/devices", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertEqual(st, 200)
        txt = html.decode("utf-8")
        self.assertIn("Agent 指挥中心", txt)
        self.assertIn("自动唤醒已开", txt)
        self.assertIn("Agent-WorkBench · feat/p0*", txt)

        # Owner homepage executor select shows live online badge
        st, _, home = self._req("GET", "/", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertIn("●在线·自动唤醒", home.decode("utf-8"))

        # One-click wake self-test from /devices creates an assignment in agy's inbox
        st, _, _ = self._owner_post({"nonce": "wt1", "back": "/devices", "action": "device_wake_test", "executor_id": "agy"})
        self.assertEqual(st, 303)
        st, inbox = self._exec(self.tok_agy, "inbox")
        self.assertTrue(any("自动唤醒自检" in j["title"] for j in inbox["result"]["assignments"]))

    def test_deliverable_submit_rework_resubmit_and_accept_loop(self):
        tid, aid = self._assign_task_to_agy("整理合同对比报告", requester_id="gao")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "c3", "assignment_id": aid})

        # Agent submits deliverable v1
        st, dlv = self._exec(self.tok_agy, "submit_deliverable", {
            "idempotency_key": "d1",
            "assignment_id": aid,
            "title": "合同第三章对比报告",
            "artifact_ref": "https://nas.local/reports/contract-v1.md",
            "summary": "已完成初稿",
        })
        self.assertEqual(st, 200)
        did = dlv["result"]["deliverable_id"]
        self.assertEqual(dlv["result"]["revision"], 1)

        # Agent marks initial run final -> owner receives Telegram outbox notice
        st, _ = self._exec(self.tok_agy, "report", {
            "idempotency_key": "rep-f1", "assignment_id": aid,
            "text": "已提交 v1 交付物待验收", "final": True,
        })
        self.assertEqual(st, 200)
        with closing(sqlite3.connect(self.db)) as c:
            outbox_count = c.execute("SELECT COUNT(*) FROM delivery_outbox WHERE task_id=?", (tid,)).fetchone()[0]
        self.assertGreaterEqual(outbox_count, 2)  # deliverable_submitted + executor_final

        # Gao sees deliverable on her portal and requests rework!
        st, _, gao_html = self._req("GET", f"/task/{tid}", headers={"Authorization": self._basic("gao", self.gao_tok)})
        self.assertIn("合同第三章对比报告", gao_html.decode("utf-8"))
        st, _, _ = self._gao_post({"nonce": "g-rev1", "back": f"/task/{tid}", "action": "review_deliverable",
                                   "deliverable_id": did, "decision": "REVIEW_REQUIRED",
                                   "reason": "请补充违约金比例对照"})
        self.assertEqual(st, 303)

        # Agent automatically wakes with rework feedback and deliverable_id in resume_context!
        st, inbox = self._exec(self.tok_agy, "inbox")
        self.assertEqual(len(inbox["result"]["assignments"]), 1)
        aid2 = inbox["result"]["assignments"][0]["assignment_id"]
        self.assertEqual(inbox["result"]["assignments"][0]["origin"], "workbench.resume")
        self.assertIn("违约金比例对照", inbox["result"]["assignments"][0]["resume_context"]["latest_rework"]["reason"])

        # Agent claims resumed job and resubmits v2 of same deliverable
        self._exec(self.tok_agy, "claim", {"idempotency_key": "c4", "assignment_id": aid2})
        st, dlv2 = self._exec(self.tok_agy, "submit_deliverable", {
            "idempotency_key": "d2",
            "assignment_id": aid2,
            "deliverable_id": did,
            "title": "合同第三章对比报告（含违约金）",
            "artifact_ref": "https://nas.local/reports/contract-v2.md",
            "summary": "已补充违约金比例对照",
        })
        self.assertEqual(st, 200)
        self.assertEqual(dlv2["result"]["revision"], 2)

        # Owner accepts and closes task in one click
        tver = self.app.tasks.read(actor=self.owner, task_id=tid)["task"]["version"]
        st, _, _ = self._owner_post({
            "nonce": "o-acc1", "back": f"/task/{tid}", "action": "deliverable_review",
            "deliverable_id": did, "task_id": tid, "version": str(tver), "accept_done": "1",
        })
        self.assertEqual(st, 303)
        final_view = self.app.tasks.read(actor=self.owner, task_id=tid)
        self.assertEqual(final_view["task"]["state"], "DONE")
        self.assertEqual(final_view["deliverables"][0]["status"], "ACCEPTED")

        # Owner can also trigger rework_task on a completed task -> reopens to READY and wakes Agent
        st, _, _ = self._owner_post({
            "nonce": "o-rwk1", "back": f"/task/{tid}", "action": "rework_task",
            "task_id": tid, "version": str(final_view["task"]["version"]),
            "feedback": "再补充一份英文摘要",
        })
        self.assertEqual(st, 303)
        reopened = self.app.tasks.read(actor=self.owner, task_id=tid)
        self.assertEqual(reopened["task"]["state"], "READY")
        st, inbox3 = self._exec(self.tok_agy, "inbox")
        self.assertEqual(len(inbox3["result"]["assignments"]), 1)
        self.assertEqual(inbox3["result"]["assignments"][0]["origin"], "workbench.resume")

    def test_frontend_ui_and_workflow_guards(self):
        # 1. Requester calendar (week & month) and timeline stay isolated and return 200 (never 403/404)
        for path in ("/calendar", "/calendar?range=month", "/timeline"):
            st, _, html = self._req("GET", path, headers={"Authorization": self._basic("gao", self.gao_tok)})
            self.assertEqual(st, 200, f"requester GET {path} failed with {st}")
            txt = html.decode("utf-8")
            self.assertIn("协作端", txt)
            self.assertIn("我的派单", txt)
            self.assertNotIn("设备与 Agent", txt)
            self.assertNotIn("项目池", txt)

        # 2. Requester mobile has-sel & details collapse when a task is selected
        tid_gao, _ = self._assign_task_to_agy("请求人协作核对单", requester_id="gao")
        st, _, g_home = self._req("GET", "/", headers={"Authorization": self._basic("gao", self.gao_tok)})
        self.assertEqual(st, 200)
        self.assertIn("<details open>", g_home.decode("utf-8"))
        st, _, g_task = self._req("GET", f"/task/{tid_gao}", headers={"Authorization": self._basic("gao", self.gao_tok)})
        self.assertEqual(st, 200)
        g_task_txt = g_task.decode("utf-8")
        self.assertIn("class='mail has-sel'", g_task_txt)
        self.assertNotIn("<details open>", g_task_txt)

        # 3. Standing progress card hides rework/DONE bar and rejects rework_task on backend
        tid_stand, _ = self._assign_task_to_agy("Antigravity (agy) 开发进度")
        st, _, s_html = self._req("GET", f"/task/{tid_stand}", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertEqual(st, 200)
        self.assertNotIn("class=review-bar", s_html.decode("utf-8"))
        self.assertNotIn("验收完结 (DONE)", s_html.decode("utf-8"))
        tver_s = self.app.tasks.read(actor=self.owner, task_id=tid_stand)["task"]["version"]
        st, hdrs, _ = self._owner_post({
            "nonce": "rwk-stand", "back": f"/task/{tid_stand}", "action": "rework_task",
            "task_id": tid_stand, "version": str(tver_s), "feedback": "不应该允许",
        })
        self.assertEqual(st, 303)
        self.assertIn("err=", hdrs.get("Location", ""))

        # 4. Agent final=True report surfaces on Owner '/' under 'Agent 已汇报待验收'
        tid_fin, aid_fin = self._assign_task_to_agy("自动巡检报告")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "cf1", "assignment_id": aid_fin})
        st, dlv_res = self._exec(self.tok_agy, "submit_deliverable", {
            "idempotency_key": "df1", "assignment_id": aid_fin,
            "title": "巡检报告", "artifact_ref": "reports/check.md",
        })
        self.assertEqual(st, 200)
        did_fin = dlv_res["result"]["deliverable_id"]
        self._exec(self.tok_agy, "report", {
            "idempotency_key": "rf1", "assignment_id": aid_fin,
            "text": "巡检完成，无异常", "final": True,
        })
        st, _, o_home = self._req("GET", "/", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertEqual(st, 200)
        o_home_txt = o_home.decode("utf-8")
        self.assertIn("Agent 已汇报待验收", o_home_txt)
        self.assertIn("自动巡检报告", o_home_txt)

        # 5. Close task first -> DONE task hides '验收完结 (DONE)' and deliverable accept_done=1 still succeeds.
        # The deliverable is still SUBMITTED, so closing first needs the owner's explicit waiver (ADR-0005).
        tver = self.app.tasks.read(actor=self.owner, task_id=tid_fin)["task"]["version"]
        self._owner_post({"nonce": "close1", "back": "/", "action": "move", "task_id": tid_fin,
                          "version": str(tver), "to": "DONE", "reason": "验收完成", "waive_acceptance": "1"})
        st, _, done_html = self._req("GET", f"/task/{tid_fin}", headers={"Authorization": self._basic("owner", self.owner_tok)})
        done_txt = done_html.decode("utf-8")
        self.assertNotIn("验收完结 (DONE)", done_txt)
        self.assertIn("重新打开并退回返工", done_txt)
        self.assertNotIn("验收并完结任务", done_txt)
        tver2 = self.app.tasks.read(actor=self.owner, task_id=tid_fin)["task"]["version"]
        st, hdrs2, _ = self._owner_post({
            "nonce": "acc-already-done", "back": f"/task/{tid_fin}", "action": "deliverable_review",
            "deliverable_id": did_fin, "task_id": tid_fin, "version": str(tver2), "accept_done": "1",
        })
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs2.get("Location", ""))
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=tid_fin)["deliverables"][0]["status"], "ACCEPTED")

        # 6. /devices page includes styled .device-form and .card button CSS
        st, _, dev_html = self._req("GET", "/devices", headers={"Authorization": self._basic("owner", self.owner_tok)})
        dev_txt = dev_html.decode("utf-8")
        self.assertIn("class=device-form", dev_txt)
        self.assertIn(".card button.primary", dev_txt)

    def test_executor_lease_expiry_doing_state_fallback_and_rewake(self):
        from workdesk.scheduler import fire_due

        # 1. Standing progress card claim keeps lease_until=NULL and stays READY
        tid_stand, aid_stand = self._assign_task_to_agy("Antigravity (agy) 开发进度")
        st, _ = self._exec(self.tok_agy, "claim", {"idempotency_key": "cs-1", "assignment_id": aid_stand})
        self.assertEqual(st, 200)
        with closing(sqlite3.connect(self.db)) as c:
            row_s = c.execute("SELECT status, lease_until FROM wake_events WHERE id=?", (aid_stand,)).fetchone()
        self.assertEqual(row_s, ("leased", None))
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=tid_stand)["task"]["state"], "READY")

        # 2. Real task claim sets bounded lease_until and moves READY -> DOING
        tid, aid = self._assign_task_to_agy("长耗时编译打包任务")
        st, _ = self._exec(self.tok_agy, "claim", {"idempotency_key": "cl-1", "assignment_id": aid, "lease_seconds": 120})
        self.assertEqual(st, 200)
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=tid)["task"]["state"], "DOING")
        with closing(sqlite3.connect(self.db)) as c:
            row_l = c.execute("SELECT status, lease_until FROM wake_events WHERE id=?", (aid,)).fetchone()
        self.assertEqual(row_l, ("leased", "2026-12-03T01:02:00Z"))

        # 3. Scheduler expires overdue executor lease -> unknown (standing card untouched!)
        self.now = "2026-12-03T01:03:00Z"
        fired = fire_due(self.db, now=self.now)
        self.assertIn(aid, fired["leases_expired"])
        self.assertNotIn(aid_stand, fired["leases_expired"])

        # Expired unknown assignment leaves active inbox (no auto-retry storm), but late report still succeeds
        _, inbox_exp = self._exec(self.tok_agy, "inbox")
        self.assertFalse(any(j["assignment_id"] == aid for j in inbox_exp["result"]["assignments"]))
        st, _ = self._exec(self.tok_agy, "report", {
            "idempotency_key": "late-rep-1", "assignment_id": aid,
            "text": "超时前的部分构建日志", "final": False,
        })
        self.assertEqual(st, 200)

        # 4. Owner sees '🔄 重新唤醒 Agent' on '/' and triggers rewake -> settles unknown & issues workbench.resume
        st, _, home = self._req("GET", "/", headers={"Authorization": self._basic("owner", self.owner_tok)})
        self.assertIn("重新唤醒 Agent", home.decode("utf-8"))
        st, hdrs, _ = self._owner_post({"nonce": "rwk-unk-1", "back": "/", "action": "reconcile_wake",
                                        "event_id": aid, "status": "rewake"})
        self.assertEqual(st, 303)
        self.assertIn("ok=", hdrs.get("Location", ""))
        with closing(sqlite3.connect(self.db)) as c:
            old_st = c.execute("SELECT status FROM wake_events WHERE id=?", (aid,)).fetchone()[0]
        self.assertEqual(old_st, "failed")

        # Dispatcher.claim() must NOT steal the executor's workbench.resume wake event!
        self.assertIsNone(self.app.dispatcher.claim("work"))

        _, inbox_res = self._exec(self.tok_agy, "inbox")
        resumed = [j for j in inbox_res["result"]["assignments"] if j["task_id"] == tid]
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["origin"], "workbench.resume")
        aid2 = resumed[0]["assignment_id"]

        # 5. Claim resumed job -> fallback report(failed=True) moves wake_event to unknown, DOING -> READY, alerts owner
        self._exec(self.tok_agy, "claim", {"idempotency_key": "cl-2", "assignment_id": aid2})
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=tid)["task"]["state"], "DOING")
        st, _ = self._exec(self.tok_agy, "report", {
            "idempotency_key": "fb-fail-1", "assignment_id": aid2,
            "text": "【自动唤醒 Run 结束】agy · exit=1", "final": False, "failed": True,
        })
        self.assertEqual(st, 200)
        self.assertEqual(self.app.tasks.read(actor=self.owner, task_id=tid)["task"]["state"], "READY")
        with closing(sqlite3.connect(self.db)) as c:
            st2 = c.execute("SELECT status, lease_until FROM wake_events WHERE id=?", (aid2,)).fetchone()
            unk_notice = c.execute("SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                                   (f"exec-unknown:{aid2}",)).fetchone()
        self.assertEqual(st2, ("unknown", None))
        self.assertIsNotNone(unk_notice)
        self.assertIn("未结单需核对", unk_notice[0])

    def test_companion_telegram_approve_reply_and_host_liveness(self):
        import os
        import shutil
        import subprocess

        # 1. Delivery outbox cron worker header does NOT spoof Host liveness!
        self.assertIsNone(self.app.host_seen_at)
        st, _, _ = self._req(
            "POST", "/v1/delivery/claim",
            headers={
                "Authorization": f"Bearer {self.host_tok}",
                "X-WorkBench-Worker": "delivery-outbox",
                "Content-Type": "application/json",
            },
            body=json.dumps({"workspace_id": "work", "limit": 5}).encode(),
        )
        self.assertEqual(st, 200)
        self.assertIsNone(self.app.host_seen_at)

        # Real Host call updates host_seen_at
        st, _, _ = self._req(
            "POST", "/v1/wake/claim",
            headers={"Authorization": f"Bearer {self.host_tok}", "Content-Type": "application/json"},
            body=json.dumps({"workspace_id": "work"}).encode(),
        )
        self.assertEqual(st, 200)
        self.assertIsNotNone(self.app.host_seen_at)

        # 2. Agent requests approval -> Telegram notice contains /approve & /deny commands
        tid, aid = self._assign_task_to_agy("线上数据库迁移审批")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "ca-1", "assignment_id": aid})
        _, apr_body = self._exec(self.tok_agy, "request_approval", {
            "idempotency_key": "apr-tg-1",
            "assignment_id": aid,
            "summary": "执行 0012 迁移",
            "tool_name": "db_migrate",
        })
        apr_id = apr_body["result"]["approval_id"]
        with closing(sqlite3.connect(self.db)) as c:
            apr_notice = c.execute("SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                                   (f"approval:{apr_id}",)).fetchone()[0]
        apr_payload = json.loads(apr_notice)
        self.assertEqual(apr_payload.get("approval_id"), apr_id)
        self.assertIn("待审批", apr_payload.get("text", ""))

        # Forged companion decide without recorded owner Telegram message fails with 422
        st_bad, _, _ = self._req(
            "POST", "/v1/approvals/decide",
            headers={"Authorization": f"Bearer {self.comp_tok}", "Content-Type": "application/json"},
            body=json.dumps({
                "workspace_id": "work",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "777001"},
                "approval_id": apr_id, "approve": True, "source_ref": "tg://companion/777001/999999",
            }).encode(),
        )
        self.assertEqual(st_bad, 422)

        # 3. Exercise Companion workbench.mjs directly via Node (or HTTP fallback if node unavailable)
        wb_mjs = Path(__file__).resolve().parents[1] / "host/mind-runtime-companion/workbench.mjs"
        node_bin = shutil.which("node")
        if node_bin and wb_mjs.is_file():
            env = os.environ.copy()
            env.update({
                "WORKBENCH_URL": f"http://127.0.0.1:{self.port}",
                "WORKBENCH_COMPANION_TOKEN": self.comp_tok,
                "WORKBENCH_WORKSPACE": "work",
                "WORKBENCH_COMPANION_BOT_ID": "companion",
            })
            DummyType = "const Type={Object:()=>({}),Optional:()=>({}),Integer:()=>({}),String:()=>({}),Array:()=>({}),Record:()=>({}),Any:()=>({})};"
            script = (
                f"import {{ createWorkbench }} from {json.dumps(wb_mjs.as_uri())};"
                f"{DummyType}"
                "const wb = createWorkbench({ Type, owner: '777001' });"
                "const boardTxt = await wb.board();"
                f"const aprTxt = await wb.decideApproval({{ update_id: 501, chat: {{ id: 777001 }}, message_id: 801 }}, {json.dumps(apr_id)}, true);"
                "console.log(JSON.stringify({ boardTxt, aprTxt }));"
            )
            proc = subprocess.run([node_bin, "--input-type=module", "-e", script], env=env, capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            js_out = json.loads(proc.stdout.strip())
            self.assertIn("【待审批】", js_out["boardTxt"])
            self.assertIn("已批准", js_out["aprTxt"])
        else:
            self._req("POST", "/v1/companion/message",
                      headers={"Authorization": f"Bearer {self.comp_tok}", "Content-Type": "application/json"},
                      body=json.dumps({
                          "workspace_id": "work", "platform": "telegram", "bot_id": "companion",
                          "update_id": "501", "chat_id": "777001", "message_id": "801",
                          "external_user_id": "777001", "raw_source_ref": "tg://companion/777001/801",
                      }).encode())
            self._req("POST", "/v1/approvals/decide",
                      headers={"Authorization": f"Bearer {self.comp_tok}", "Content-Type": "application/json"},
                      body=json.dumps({
                          "workspace_id": "work",
                          "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "777001"},
                          "approval_id": apr_id, "approve": True, "source_ref": "tg://companion/777001/801",
                      }).encode())

        # Agent immediately wakes with approved status!
        _, inbox_after_apr = self._exec(self.tok_agy, "inbox")
        resumed1 = [j for j in inbox_after_apr["result"]["assignments"] if j["task_id"] == tid]
        self.assertEqual(len(resumed1), 1)
        self.assertEqual(resumed1[0]["resume_context"]["latest_approval"]["status"], "approved")

        # 4. Agent claims resumed job, asks owner a question -> owner replies via /reply -> auto-wakes Agent!
        aid_r1 = resumed1[0]["assignment_id"]
        self._exec(self.tok_agy, "claim", {"idempotency_key": "ca-2", "assignment_id": aid_r1})
        _, ask_body = self._exec(self.tok_agy, "ask_human", {
            "idempotency_key": "ask-tg-1",
            "assignment_id": aid_r1,
            "question": "迁移前是否先停写 30 秒？",
            "target": "owner",
        })
        hum_id = ask_body["result"]["human_action_id"]
        with closing(sqlite3.connect(self.db)) as c:
            hum_notice = c.execute("SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                                   (f"human:{hum_id}",)).fetchone()[0]
        hum_payload = json.loads(hum_notice)
        self.assertEqual(hum_payload.get("human_action_id"), hum_id)
        self.assertIn("回复", hum_payload.get("text", ""))

        if node_bin and wb_mjs.is_file():
            script2 = (
                f"import {{ createWorkbench }} from {json.dumps(wb_mjs.as_uri())};"
                f"{DummyType}"
                "const wb = createWorkbench({ Type, owner: '777001' });"
                f"const repTxt = await wb.replyHuman({{ update_id: 502, chat: {{ id: 777001 }}, message_id: 802 }}, {json.dumps(hum_id)}, '同意，先停写30秒并备份');"
                "console.log(JSON.stringify({ repTxt }));"
            )
            proc2 = subprocess.run([node_bin, "--input-type=module", "-e", script2], env=env, capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertIn("已记录答复", json.loads(proc2.stdout.strip())["repTxt"])

        _, inbox_after_rep = self._exec(self.tok_agy, "inbox")
        resumed2 = [j for j in inbox_after_rep["result"]["assignments"] if j["task_id"] == tid]
        self.assertEqual(len(resumed2), 1)
        self.assertEqual(resumed2[0]["resume_context"]["latest_human_response"]["response"]["reply"],
                         "同意，先停写30秒并备份")

    def test_notices_keep_full_text_and_single_version_marker(self):
        """ask_human/submit_deliverable Telegram notices must carry the whole text
        the agent wrote, and a title already ending in "(vN)" must not double up
        when the system appends its own revision marker."""
        tid_ask, aid_ask = self._assign_task_to_agy("显示交互改进-ask")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "ntxt-c1", "assignment_id": aid_ask})

        long_details = "细节段落-" + "字" * 600  # well past the old 400-char cap
        _, ask = self._exec(self.tok_agy, "ask_human", {
            "idempotency_key": "ntxt-ask-1",
            "assignment_id": aid_ask,
            "question": "继续方向 A 还是方向 B？",
            "details": long_details,
        })
        hum_id = ask["result"]["human_action_id"]
        with closing(sqlite3.connect(self.db)) as c:
            payload = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"human:{hum_id}",)).fetchone()[0])
        self.assertIn(long_details, payload["text"])

        tid_dlv, aid_dlv = self._assign_task_to_agy("显示交互改进-dlv")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "ntxt-c2", "assignment_id": aid_dlv})
        long_summary = "交付说明-" + "字" * 500  # well past the old 240-char cap
        # The agent copied back the prior title with a "(v2)" marker already glued on.
        _, dlv = self._exec(self.tok_agy, "submit_deliverable", {
            "idempotency_key": "ntxt-dlv-1",
            "assignment_id": aid_dlv,
            "title": "工作台显示整改 (v2)",
            "artifact_ref": "repo@abc123",
            "summary": long_summary,
        })
        did = dlv["result"]["deliverable_id"]
        with closing(sqlite3.connect(self.db)) as c:
            dlv_payload = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"dlv-sub:{did}:v1",)).fetchone()[0])
            stored_title = c.execute(
                "SELECT title FROM deliverables WHERE id=?", (did,)).fetchone()[0]
        self.assertEqual(stored_title, "工作台显示整改")
        self.assertIn("工作台显示整改 (v1)", dlv_payload["text"])
        self.assertNotIn("(v2) (v", dlv_payload["text"])
        self.assertIn(long_summary, dlv_payload["text"])

    def test_executor_attachments_drop_host_paths_and_keep_inline_b64(self):
        tid, aid = self._assign_task_to_agy("附件安全测试")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "sec-c1", "assignment_id": aid})
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nFAKEPNG").decode("ascii")

        # 1. submit_deliverable: local image artifact_ref must NOT be lifted to path, and path attachments are dropped.
        st, dlv = self._exec(self.tok_agy, "submit_deliverable", {
            "idempotency_key": "sec-d1",
            "assignment_id": aid,
            "title": "截图报告",
            "artifact_ref": "/etc/passwd.png",
            "attachments": [
                "/etc/passwd",
                {"kind": "photo", "path": "/etc/shadow.png"},
                {"kind": "photo", "name": "ok.png", "bytes_b64": png_b64},
            ],
        })
        self.assertEqual(st, 200)
        did = dlv["result"]["deliverable_id"]
        with closing(sqlite3.connect(self.db)) as c:
            pl = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"dlv-sub:{did}:v1",)).fetchone()[0])
        self.assertEqual(len(pl.get("attachments", [])), 1)
        self.assertEqual(pl["attachments"][0]["bytes_b64"], png_b64)
        self.assertNotIn("path", pl["attachments"][0])

        # 2. submit_deliverable with only local image artifact_ref produces no attachments at all.
        st, dlv2 = self._exec(self.tok_agy, "submit_deliverable", {
            "idempotency_key": "sec-d2",
            "assignment_id": aid,
            "title": "仅路径产物",
            "artifact_ref": "/var/secret/leak.png",
        })
        self.assertEqual(st, 200)
        did2 = dlv2["result"]["deliverable_id"]
        with closing(sqlite3.connect(self.db)) as c:
            pl2 = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"dlv-sub:{did2}:v1",)).fetchone()[0])
        self.assertNotIn("attachments", pl2)

        # 3. ask_human drops path items and preserves bytes_b64.
        st, ask = self._exec(self.tok_agy, "ask_human", {
            "idempotency_key": "sec-ask1",
            "assignment_id": aid,
            "question": "请确认截图",
            "attachments": [{"kind": "document", "path": "/etc/hosts"}, {"kind": "photo", "bytes_b64": png_b64, "name": "q.png"}],
        })
        self.assertEqual(st, 200)
        hid = ask["result"]["human_action_id"]
        with closing(sqlite3.connect(self.db)) as c:
            pl3 = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"human:{hid}",)).fetchone()[0])
        self.assertEqual(len(pl3.get("attachments", [])), 1)
        self.assertEqual(pl3["attachments"][0]["name"], "q.png")
        self.assertNotIn("path", pl3["attachments"][0])

    def test_companion_message_resolves_reply_context_from_outbound_card(self):
        tid, aid = self._assign_task_to_agy("原生回复上下文测试")
        self._exec(self.tok_agy, "claim", {"idempotency_key": "rc-c1", "assignment_id": aid})
        _, ask = self._exec(self.tok_agy, "ask_human", {
            "idempotency_key": "rc-ask1", "assignment_id": aid, "question": "要选哪个方案？",
        })
        hid = ask["result"]["human_action_id"]

        # Register the sent Telegram card as outbox_dispatcher does
        st, _, _ = self._req(
            "POST", "/v1/intake/outbound_card",
            headers={"Authorization": f"Bearer {self.host_tok}", "Content-Type": "application/json"},
            body=json.dumps({
                "workspace_id": "work", "platform": "telegram", "bot_id": "companion",
                "chat_id": "777001", "message_id": "5501", "kind": "ask_human",
                "task_id": tid, "human_request_id": hid, "assignment_id": aid,
            }).encode(),
        )
        self.assertEqual(st, 200)

        # Companion forwards owner's native reply with reply_to_message_id -> receives reply_context
        st, _, raw = self._req(
            "POST", "/v1/companion/message",
            headers={"Authorization": f"Bearer {self.comp_tok}", "Content-Type": "application/json"},
            body=json.dumps({
                "workspace_id": "work", "platform": "telegram", "bot_id": "companion",
                "update_id": "9901", "chat_id": "777001", "message_id": "5502",
                "external_user_id": "777001", "raw_source_ref": "tg://companion/777001/5502",
                "reply_to_message_id": "5501",
            }).encode(),
        )
        self.assertEqual(st, 200)
        res = json.loads(raw.decode())["result"]
        self.assertTrue(res["accepted"])
        self.assertEqual(res["reply_context"]["kind"], "ask_human")
        self.assertEqual(res["reply_context"]["human_request_id"], hid)
        self.assertEqual(res["reply_context"]["task_id"], tid)


class OutboxDispatcherChunkTests(unittest.TestCase):
    """The dispatcher must split oversized Telegram sends, not truncate silently."""

    def test_split_under_limit_single_chunk(self):
        from workdesk.outbox_dispatcher import _split_for_telegram
        self.assertEqual(_split_for_telegram("hello"), ["hello"])

    def test_split_long_breaks_on_paragraph(self):
        from workdesk.outbox_dispatcher import _split_for_telegram, TG_CHUNK
        part_a = "A" * (TG_CHUNK - 100)
        part_b = "B" * 500
        text = part_a + "\n\n" + part_b
        chunks = _split_for_telegram(text)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[0].startswith("A"))
        self.assertTrue(chunks[1].startswith("B"))
        self.assertEqual("".join(c.replace("\n", "") for c in chunks).count("A"), TG_CHUNK - 100)
        self.assertEqual(chunks[1].count("B"), 500)

    def test_tg_send_with_attachments_blocks_paths_outside_root(self):
        import os
        from unittest import mock
        import workdesk.outbox_dispatcher as od

        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "allowed"
            root.mkdir()
            inside = root / "ok.png"
            inside.write_bytes(b"\x89PNG\r\n\x1a\n1234")
            outside = Path(d) / "secret.txt"
            outside.write_text("TOP_SECRET_DATA", encoding="utf-8")

            uploaded: list[bytes] = []
            sent_texts: list[str] = []

            class _FakeResp:
                def __init__(self, mid):
                    self._body = json.dumps({"ok": True, "result": {"message_id": mid}}).encode()
                def read(self):
                    return self._body
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            class _FakeOpener:
                def open(self, req, timeout=30):
                    uploaded.append(req.data)
                    return _FakeResp(101)

            def _fake_tg_send(tok, cid, txt):
                sent_texts.append(txt)
                return "102"

            # 1. Without WORKBENCH_ATTACHMENT_ROOT, even existing local paths are NOT read; inline b64 still uploads.
            b64_ok = base64.b64encode(b"\x89PNG\r\n\x1a\nINLINE").decode("ascii")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WORKBENCH_ATTACHMENT_ROOT", None)
                with mock.patch.object(od, "_tg_opener", return_value=_FakeOpener()), \
                     mock.patch.object(od, "tg_send", side_effect=_fake_tg_send):
                    mid = od.tg_send_with_attachments("tok", "chat", "hi", [
                        {"kind": "document", "path": str(outside), "name": "secret.txt"},
                        {"kind": "photo", "bytes_b64": b64_ok, "name": "shot.png"},
                    ])
            self.assertEqual(mid, "101")
            self.assertEqual(len(uploaded), 1)
            self.assertIn(b"INLINE", uploaded[0])
            self.assertNotIn(b"TOP_SECRET_DATA", uploaded[0])
            self.assertTrue(any("附件未能上传" in t for t in sent_texts))

            # 2. With WORKBENCH_ATTACHMENT_ROOT set, inside file uploads, outside/traversal path is blocked.
            uploaded.clear()
            sent_texts.clear()
            with mock.patch.dict(os.environ, {"WORKBENCH_ATTACHMENT_ROOT": str(root)}):
                with mock.patch.object(od, "_tg_opener", return_value=_FakeOpener()), \
                     mock.patch.object(od, "tg_send", side_effect=_fake_tg_send):
                    od.tg_send_with_attachments("tok", "chat", "hi", [
                        {"kind": "photo", "path": str(inside)},
                        {"kind": "document", "path": str(root / ".." / "secret.txt")},
                    ])
            self.assertEqual(len(uploaded), 1)
            self.assertIn(b"1234", uploaded[0])
            self.assertNotIn(b"TOP_SECRET_DATA", uploaded[0])
            self.assertTrue(any("附件未能上传" in t for t in sent_texts))

    def test_build_outbound_card_payload_maps_kinds(self):
        from workdesk.outbox_dispatcher import build_outbound_card_payload
        c1 = build_outbound_card_payload(
            "work", {"delivery_id": "d1", "task_id": "t1"},
            {"human_action_id": "hum-1", "assignment_id": "wk-1"}, "companion", "777", "900")
        self.assertEqual(c1["kind"], "ask_human")
        self.assertEqual(c1["human_request_id"], "hum-1")
        c2 = build_outbound_card_payload(
            "work", {"delivery_id": "d2", "task_id": "t1"},
            {"approval_id": "apr-1"}, "companion", "777", "901")
        self.assertEqual(c2["kind"], "approval")
        self.assertEqual(c2["approval_id"], "apr-1")
        c3 = build_outbound_card_payload(
            "work", {"delivery_id": "d3", "task_id": "t1"},
            {"kind": "deliverable_submitted"}, "companion", "777", "902")
        self.assertEqual(c3["kind"], "report")

    def test_format_telegram_text_omits_prefix_for_mr_proactive(self):
        from workdesk.outbox_dispatcher import format_telegram_text
        self.assertEqual(
            format_telegram_text({"kind": "mr_proactive", "text": "晚风挺舒服的"}, "晚风挺舒服的"),
            "晚风挺舒服的",
        )
        self.assertEqual(
            format_telegram_text({"kind": "deliverable_submitted"}, "已提交报告"),
            "[WorkBench]\n已提交报告",
        )
        self.assertEqual(
            format_telegram_text({}, "常规通知"),
            "[WorkBench]\n常规通知",
        )

    def test_notify_mind_runtime_receipt_commit_abort_and_bypass_proxy(self):
        import io
        import os
        import urllib.error
        from http.server import BaseHTTPRequestHandler
        from unittest import mock
        import workdesk.outbox_dispatcher as od

        received: list[dict] = []

        class _MrHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                })
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format, *args):  # noqa: A002
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MrHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        mr_url = f"http://127.0.0.1:{port}/"
        try:
            # Force broken HTTP_PROXY/HTTPS_PROXY to prove notify_mind_runtime_receipt uses ProxyHandler({}).
            with mock.patch.dict(os.environ, {
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "http_proxy": "http://127.0.0.1:1",
                "https_proxy": "http://127.0.0.1:1",
            }):
                # Missing url / missing keys are silent no-ops
                od.notify_mind_runtime_receipt("", "tok", {"agent_id": "companion", "wake_id": "w0"}, ok=True, receipt_id="r0")
                od.notify_mind_runtime_receipt(mr_url, "tok", {"agent_id": "companion"}, ok=True, receipt_id="r0")
                self.assertEqual(len(received), 0)

                # Commit on successful delivery
                od.notify_mind_runtime_receipt(
                    mr_url, "mr-secret", {"agent_id": "companion", "wake_id": "wake-42"},
                    ok=True, receipt_id="wb:dlv-9:tg:777001:321",
                )
                # Abort on permanent failure
                od.notify_mind_runtime_receipt(
                    mr_url, "mr-secret", {"agent_id": "companion", "wake_id": "wake-43"},
                    ok=False, fail_reason="telegram_http_403",
                )

            self.assertEqual(len(received), 2)
            self.assertEqual(received[0]["path"], "/v1/proactive/commit")
            self.assertEqual(received[0]["auth"], "Bearer mr-secret")
            self.assertEqual(received[0]["body"]["agent_id"], "companion")
            self.assertEqual(received[0]["body"]["wake_id"], "wake-42")
            self.assertEqual(received[0]["body"]["delivery_receipt_id"], "wb:dlv-9:tg:777001:321")
            self.assertEqual(received[0]["body"]["channel"], "telegram")
            self.assertTrue(received[0]["body"]["delivered_at"].endswith("Z"))
            self.assertEqual(received[1]["path"], "/v1/proactive/abort")
            self.assertEqual(received[1]["auth"], "Bearer mr-secret")
            self.assertEqual(received[1]["body"], {
                "agent_id": "companion",
                "wake_id": "wake-43",
                "reason": "telegram_http_403",
            })

            # End-to-end dispatch_once for mr_proactive: uses server-provided recipient_binding (zero SQLite),
            # passes delivered_at to /v1/delivery/settle, and triggers /v1/delivery/callbacks/flush.
            import workdesk.outbox_dispatcher as wd_disp

            wb_calls: list[tuple[str, dict]] = []
            tg_calls: list[tuple[str, str, str]] = []

            def _fake_wb_post(wb_url, token, path, payload):
                wb_calls.append((path, payload))
                if path == "/v1/delivery/claim":
                    binding = {"provider": "telegram", "bot_id": "companion", "external_user_id": "777001"}
                    return {
                        "result": [
                            {
                                "delivery_id": "dlv-ok",
                                "channel": "telegram",
                                "recipient_id": "owner",
                                "recipient_binding": binding,
                                "payload": {
                                    "kind": "mr_proactive",
                                    "text": "雨停了，记得早点休息呀",
                                    "mr_proactive": {"agent_id": "companion", "wake_id": "wk-ok"},
                                },
                            },
                            {
                                "delivery_id": "dlv-403",
                                "channel": "telegram",
                                "recipient_id": "owner",
                                "recipient_binding": binding,
                                "payload": {
                                    "kind": "mr_proactive",
                                    "text": "会被 403 拦截",
                                    "mr_proactive": {"agent_id": "companion", "wake_id": "wk-403"},
                                },
                            },
                            {
                                "delivery_id": "dlv-empty",
                                "channel": "telegram",
                                "recipient_id": "owner",
                                "recipient_binding": binding,
                                "payload": {
                                    "kind": "mr_proactive",
                                    "text": "   ",
                                    "mr_proactive": {"agent_id": "companion", "wake_id": "wk-empty"},
                                },
                            },
                        ]
                    }
                return {"ok": True, "result": {"sent": ["dlv-ok"], "still_pending": [], "dead": []}}

            def _fake_tg_send(bot_token, chat_id, text, *, proxy=""):
                tg_calls.append((bot_token, chat_id, text))
                if "403" in text:
                    raise urllib.error.HTTPError(
                        "https://api.telegram.org/sendMessage", 403, "Forbidden", {}, io.BytesIO(b"")
                    )
                return "888"

            with mock.patch.object(wd_disp, "_wb_post", side_effect=_fake_wb_post), \
                 mock.patch.object(wd_disp, "tg_send", side_effect=_fake_tg_send):
                res = wd_disp.dispatch_once(
                    wb_url="http://127.0.0.1:8790",
                    wb_token="wb-host-tok",
                    workspace="work",
                    bot_tokens={"companion": "companion-tg-tok", "default": "workbot-tg-tok"},
                    mr_url=mr_url,
                    mr_token="mr-secret",
                )
            self.assertEqual(res["sent"], 1)
            self.assertEqual(res["failed"], 2)
            # Sent via companion token without [WorkBench] header
            self.assertEqual(tg_calls[0], ("companion-tg-tok", "777001", "雨停了，记得早点休息呀"))
            self.assertFalse(any(p == "/v1/intake/outbound_card" for p, _ in wb_calls))
            settle_calls = [pl for p, pl in wb_calls if p == "/v1/delivery/settle"]
            self.assertEqual(len(settle_calls), 3)
            self.assertEqual(settle_calls[0]["status"], "sent")
            self.assertEqual(settle_calls[0]["provider_message_id"], "tg:777001:888")
            self.assertTrue(settle_calls[0]["delivered_at"].endswith("Z"))
            self.assertEqual(settle_calls[1]["status"], "failed")
            self.assertEqual(settle_calls[1]["fail_reason"], "telegram_http_403")
            self.assertEqual(settle_calls[2]["status"], "failed")
            self.assertEqual(settle_calls[2]["fail_reason"], "empty_text")
            flush_calls = [pl for p, pl in wb_calls if p == "/v1/delivery/callbacks/flush"]
            self.assertEqual(len(flush_calls), 1)
            self.assertEqual(flush_calls[0]["mr_url"], mr_url)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
