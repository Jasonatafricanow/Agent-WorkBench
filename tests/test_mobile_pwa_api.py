"""Tests for WorkBench PWA assets, mobile layout markers (zero-JS), and Owner Mobile JSON API."""
import base64
import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from test_framework import Base

from workdesk.http_api import WorkbenchApp, make_handler

OWNER_TOKEN = "o" * 24
VIEWER_TOKEN = "d" * 20


class MobilePwaAndApiTests(Base):
    def setUp(self):
        super().setUp()
        self._prev_forms = os.environ.get("WORKBENCH_LAN_ALLOW_FORMS")
        os.environ["WORKBENCH_LAN_ALLOW_FORMS"] = "1"
        self.addCleanup(self._restore_env)
        self.app = WorkbenchApp(
            self.db,
            host_token="t" * 32,
            dashboard_token=VIEWER_TOKEN,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            clock=self.clock,
            owner_token=OWNER_TOKEN,
        )
        # Simulate LAN listener (host_api=False, WORKBENCH_LAN_ALLOW_FORMS=1) exactly like NAS :8791!
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app, host_api=False))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.owner_bearer = f"Bearer {OWNER_TOKEN}"
        self.owner_basic = "Basic " + base64.b64encode(b"owner:" + OWNER_TOKEN.encode()).decode()
        self.viewer_bearer = f"Bearer {VIEWER_TOKEN}"

    def _restore_env(self):
        if self._prev_forms is None:
            os.environ.pop("WORKBENCH_LAN_ALLOW_FORMS", None)
        else:
            os.environ["WORKBENCH_LAN_ALLOW_FORMS"] = self._prev_forms

    def _req(self, method: str, path: str, body: dict | None = None, auth: str | None = None):
        headers = {}
        if auth:
            headers["Authorization"] = auth
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def test_pwa_manifest_icons_and_zero_js_mobile_chrome(self):
        st, ct, raw = self._req("GET", "/manifest.webmanifest")
        self.assertEqual(st, 200)
        self.assertIn("manifest+json", ct)
        m = json.loads(raw.decode("utf-8"))
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["short_name"], "工作台")

        st_svg, ct_svg, svg = self._req("GET", "/icon.svg")
        self.assertEqual(st_svg, 200)
        self.assertIn("image/svg+xml", ct_svg)
        self.assertIn(b"<svg", svg)

        st_png, ct_png, png = self._req("GET", "/icon-192.png")
        self.assertEqual(st_png, 200)
        self.assertIn("image/png", ct_png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        st_home, _, html_bytes = self._req("GET", "/", auth=self.owner_basic)
        self.assertEqual(st_home, 200)
        html = html_bytes.decode("utf-8")
        self.assertIn("manifest.webmanifest", html)
        self.assertIn("wb-mob-nav", html)
        self.assertIn("mob-quick-add", html)
        self.assertNotIn("<script", html)

    def test_mobile_json_api_auth_and_end_to_end_flows(self):
        # Unauthenticated & viewer tokens MUST be rejected with 401
        self.assertEqual(self._req("GET", "/api/mobile/today")[0], 401)
        self.assertEqual(self._req("GET", "/api/mobile/today", auth=self.viewer_bearer)[0], 401)
        self.assertEqual(self._req("POST", "/api/mobile/quick_add", {"title": "x"}, auth=self.viewer_bearer)[0], 401)

        # Quick add with focus_now=True
        st, _, raw = self._req("POST", "/api/mobile/quick_add", {
            "title": "手机端测试焦点任务", "focus_now": True, "priority": 1,
        }, auth=self.owner_bearer)
        self.assertEqual(st, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertTrue(res["ok"])
        tid1 = res["task_id"]
        self.assertEqual(res["today"]["now_slot"]["id"], tid1)

        # Quick add regular task -> lands in next_items
        st2, _, raw2 = self._req("POST", "/api/mobile/quick_add", {
            "title": "稍后处理的手机任务", "priority": 2,
        }, auth=self.owner_bearer)
        self.assertEqual(st2, 200)
        tid2 = json.loads(raw2.decode("utf-8"))["task_id"]

        # Defer later -> moves from next_items to deferred_items
        st3, _, raw3 = self._req("POST", "/api/mobile/action", {
            "action": "defer_later", "task_id": tid2,
        }, auth=self.owner_bearer)
        self.assertEqual(st3, 200)
        res3 = json.loads(raw3.decode("utf-8"))
        self.assertIn(tid2, [x["id"] for x in res3["today"]["deferred_items"]])
        self.assertNotIn(tid2, [x["id"] for x in res3["today"]["next_items"]])

        # Restore later -> back in next_items
        st4, _, raw4 = self._req("POST", "/api/mobile/action", {
            "action": "restore_later", "task_id": tid2,
        }, auth=self.owner_bearer)
        self.assertEqual(st4, 200)
        res4 = json.loads(raw4.decode("utf-8"))
        self.assertIn(tid2, [x["id"] for x in res4["today"]["next_items"]])

        # Done -> closes NOW task and clears now_slot
        st5, _, raw5 = self._req("POST", "/api/mobile/action", {
            "action": "done", "task_id": tid1,
        }, auth=self.owner_bearer)
        self.assertEqual(st5, 200)
        res5 = json.loads(raw5.decode("utf-8"))
        self.assertIsNone(res5["today"]["now_slot"])

        # Timeline default chronological feed renders day grouping, merges bursts, and keeps view=tasks option
        st_tl, _, tl_bytes = self._req("GET", "/timeline", auth=self.owner_basic)
        self.assertEqual(st_tl, 200)
        tl_html = tl_bytes.decode("utf-8")
        self.assertIn("tl-day-head", tl_html)
        self.assertIn("按时间流", tl_html)
        self.assertIn("按任务串线", tl_html)
        self.assertIn("手机端测试焦点任务", tl_html)
        self.assertNotIn("<script", tl_html)

        st_tl2, _, tl2_bytes = self._req("GET", "/timeline?view=tasks", auth=self.owner_basic)
        self.assertEqual(st_tl2, 200)
        self.assertIn("按任务归档回顾", tl2_bytes.decode("utf-8"))

    def test_timeline_folds_large_multirepo_and_multiupdate_tasks(self):
        from datetime import datetime, timezone
        from workdesk.dashboard import _line_card, _timeline_feed_html
        from workdesk.views import parse_progress, task_lines
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Asia/Shanghai")
        today = datetime(2026, 12, 11, tzinfo=tz).date()
        names = {"agy": "Antigravity (agy)", "owner": "主人"}
        repos = ["Agent-WorkBench", "WorkBench-Android", "MR-Mem", "Mind-Runtime", "Atlas"]
        items = []
        for idx, repo in enumerate(repos):
            raw = f"【{repo}】分支 main · 会话 sess{idx}\n主题：推进 {repo}\n已修改（1）：file_{idx}.py\n当前焦点：验证 {repo}"
            at = f"2026-12-11T0{idx + 1}:10:00Z"
            items.append({
                "type": "task_event", "at": at, "local_date": "2026-12-11",
                "local_hour": f"2026-12-11T{idx + 9:02d}",
                "task_id": "task-agy-mega", "title": "Antigravity (agy) 开发进度",
                "kind": "progress", "actor_id": "agy", "reason": "",
                "task_state": "READY", "task_created_at": "2026-12-09T00:00:00Z",
                "source_ref": "coding-progress",
                "progress": parse_progress(raw), "summary": raw.splitlines()[0],
            })
        # Feed view: 5 repos under 1 task collapse into 1 compact card with inline repo-grouped fold
        feed_html = _timeline_feed_html(list(reversed(items)), tz, names, "owner", today)
        self.assertEqual(feed_html.count("class='tl-item"), 1)
        self.assertIn("5 个项目 · 5 次", feed_html)
        self.assertIn("<details class=tl-task-fold>", feed_html)
        self.assertNotIn("<script", feed_html)

        # Tasks view: mega-card collapses by default (<details class=line-fold> without open)
        # and extra sub-projects (>2) inside the day digest fold cleanly too
        line = task_lines(items, "2026-12-11T00:00:00Z")[0]
        card_html = _line_card(line, tz, names)
        self.assertIn("<details class=line-fold>", card_html)
        self.assertNotIn("<details class=line-fold open>", card_html)
        self.assertIn("5 个子项目", card_html)
        self.assertIn("展开当日其余 3 个子项目", card_html)
        self.assertNotIn("<script", card_html)

    def test_devices_command_center_renders_svg_charts_and_error_diagnostics(self):
        # Create a task + wake_events (completed + failed) and verify /devices renders SVG charts & diagnostics
        st, _, raw = self._req("POST", "/api/mobile/quick_add", {"title": "Agent 图表测试单"}, auth=self.owner_bearer)
        self.assertEqual(st, 200)
        tid = json.loads(raw.decode("utf-8"))["task_id"]
        from contextlib import closing
        from workdesk.storage import connect
        with closing(connect(self.db)) as conn:
            ws = self.app.owner_actor.workspace_id
            conn.execute(
                """INSERT INTO wake_events(id, workspace_id, task_id, origin, origin_event_id, kind, source_ref,
                                           status, attempts, host_run_ref, created_at, updated_at)
                   VALUES ('wk-ok-1', ?, ?, 'task_event', 'ev-1', 'responsibility_changed', 'test:1',
                           'completed', 1, 'executor:agy:1', '2026-12-11T05:00:00Z', '2026-12-11T05:03:00Z')""",
                (ws, tid),
            )
            conn.execute(
                """INSERT INTO wake_events(id, workspace_id, task_id, origin, origin_event_id, kind, source_ref,
                                           status, attempts, host_run_ref, created_at, updated_at)
                   VALUES ('wk-err-1', ?, ?, 'task_event', 'ev-2', 'agent_handoff', 'test:2',
                           'failed', 2, 'executor:agy:2', '2026-12-11T06:00:00Z', '2026-12-11T06:05:00Z')""",
                (ws, tid),
            )
            conn.commit()
        st_d, _, dev_bytes = self._req("GET", "/devices?days=14&status=all", auth=self.owner_basic)
        self.assertEqual(st_d, 200)
        html = dev_bytes.decode("utf-8")
        self.assertIn("每日执行趋势", html)
        self.assertIn("状态与触发分布", html)
        self.assertIn("报错与异常诊断", html)
        self.assertIn("执行历史明细", html)
        self.assertIn("每日执行趋势柱状图", html)
        self.assertIn("执行状态分布环形图", html)
        self.assertIn("Agent 图表测试单", html)
        self.assertIn("href='/timeline'", html)
        self.assertIn("href='/devices'", html)

    def test_mobile_action_decide_approval_and_respond_human_action_wake_agent(self):
        from workdesk import DelegationProfileAdmin
        from workdesk.executors import REPORT_WORK_CLASS, inbox, register
        from workdesk.contracts import ActorContext

        register(self.db, "ws", "agy", "Antigravity", "x" * 40)
        DelegationProfileAdmin(self.db, clock=self.clock).publish(
            owner=self.owner, work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised", allowed_actions=[])
        agy_actor = ActorContext("ws", "agy", "editor", "executor")

        # 1. Agent asks a human decision question -> task WAITING -> Mi Band / mobile answers -> auto-wakes Agent
        tid1 = self.apply(self.owner, "m-t1",
                          {"op": "create_task", "ref": "t1", "title": "手环拍板测试", "state": "READY",
                           "evidence_type": "explicit_user"},
                          {"op": "assign_responsibility", "task_id": "$t1", "executor_id": "agy",
                           "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
                           "evidence_type": "explicit_user", "source_ref": "owner-web:a1", "reason": "assign"})[0]["task_id"]
        job1, = inbox(self.db, agy_actor)["assignments"]
        self.apply(agy_actor, "c1", {"op": "executor_receipt", "assignment_id": job1["assignment_id"],
                                     "action": "claim", "evidence_type": "system"})
        hum = self.apply(agy_actor, "ask1", {
            "op": "executor_ask_human", "assignment_id": job1["assignment_id"],
            "question": "选方案 A 还是 B？", "request_kind": "decision", "evidence_type": "reported_third_party",
        })[0]
        hid = hum["human_action_id"]
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", tid1), [("WAITING",)])

        # Viewer token rejected; bad status rejected
        self.assertEqual(self._req("POST", "/api/mobile/action", {"action": "respond_human_action", "request_id": hid},
                                   auth=self.viewer_bearer)[0], 401)
        self.assertEqual(self._req("POST", "/api/mobile/action", {"action": "respond_human_action", "request_id": hid,
                                                                  "status": "bogus"}, auth=self.owner_bearer)[0], 400)

        payload_hum = {
            "action": "respond_human_action", "request_id": hid, "approve": True,
            "status": "completed", "decision": "approve_rec", "answer": "按推荐方案 A",
            "idempotency_key": "miband11:dec:hum1", "reason": "小米手环拍板：按推荐方案 A",
        }
        st, _, raw = self._req("POST", "/api/mobile/action", payload_hum, auth=self.owner_bearer)
        self.assertEqual(st, 200, raw.decode("utf-8"))
        res = json.loads(raw.decode("utf-8"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["human_action_id"], hid)
        self.assertTrue(res["wake_event_id"])
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", tid1), [("READY",)])
        h_status, h_resp = self.q("SELECT status, response_json FROM human_action_requests WHERE id=?", hid)[0]
        self.assertEqual(h_status, "completed")
        self.assertEqual(json.loads(h_resp), {"text": "按推荐方案 A", "decision": "approve_rec"})
        self.assertEqual(self.q("SELECT channel, source_ref FROM task_events WHERE task_id=? AND kind='human_action_responded'", tid1),
                         [("owner", "owner-mobile:miband11:dec:hum1")])
        # Idempotent replay succeeds without error
        st_rep, _, raw_rep = self._req("POST", "/api/mobile/action", payload_hum, auth=self.owner_bearer)
        self.assertEqual(st_rep, 200)
        self.assertTrue(json.loads(raw_rep.decode("utf-8"))["ok"])
        # Agent gets a resume wake assignment
        resumed = [a for a in inbox(self.db, agy_actor)["assignments"] if a["task_id"] == tid1]
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["resume_context"]["latest_human_response"]["response"]["text"], "按推荐方案 A")

        # 2. Agent requests approval -> task WAITING -> Mi Band / mobile decides approval -> auto-wakes Agent
        tid2 = self.apply(self.owner, "m-t2",
                          {"op": "create_task", "ref": "t2", "title": "手环审批测试", "state": "READY",
                           "evidence_type": "explicit_user"},
                          {"op": "assign_responsibility", "task_id": "$t2", "executor_id": "agy",
                           "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
                           "evidence_type": "explicit_user", "source_ref": "owner-web:a2", "reason": "assign"})[0]["task_id"]
        job2 = [a for a in inbox(self.db, agy_actor)["assignments"] if a["task_id"] == tid2][0]
        self.apply(agy_actor, "c2", {"op": "executor_receipt", "assignment_id": job2["assignment_id"],
                                     "action": "claim", "evidence_type": "system"})
        apr = self.apply(agy_actor, "apr1", {
            "op": "executor_request_approval", "assignment_id": job2["assignment_id"],
            "summary": "部署到 NAS", "tool_name": "deploy", "evidence_type": "reported_third_party",
        })[0]
        aid = apr["approval_id"]
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", tid2), [("WAITING",)])

        # Non-bool approve rejected
        self.assertEqual(self._req("POST", "/api/mobile/action", {"action": "decide_approval", "request_id": aid,
                                                                  "approve": "yes"}, auth=self.owner_bearer)[0], 400)
        payload_apr = {
            "action": "decide_approval", "request_id": aid, "approve": True,
            "decision": "approve", "answer": "批准",
            "idempotency_key": "miband11:dec:apr1", "reason": "小米手环拍板：批准",
        }
        st2, _, raw2 = self._req("POST", "/api/mobile/action", payload_apr, auth=self.owner_bearer)
        self.assertEqual(st2, 200, raw2.decode("utf-8"))
        res2 = json.loads(raw2.decode("utf-8"))
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["status"], "approved")
        self.assertEqual(res2["approval_id"], aid)
        self.assertTrue(res2["wake_event_id"])
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", tid2), [("READY",)])
        self.assertEqual(self.q("SELECT status, decision_source_ref FROM approval_requests WHERE id=?", aid),
                         [("approved", "owner-mobile:miband11:dec:apr1")])
        self.assertEqual(self.q("SELECT channel FROM task_events WHERE task_id=? AND kind='approval_decided'", tid2),
                         [("owner",)])
        # Idempotent replay with same key returns 200 ok; different decision/key returns 400
        st2_rep, _, raw2_rep = self._req("POST", "/api/mobile/action", payload_apr, auth=self.owner_bearer)
        self.assertEqual(st2_rep, 200)
        self.assertTrue(json.loads(raw2_rep.decode("utf-8")).get("idempotent"))
        self.assertEqual(self._req("POST", "/api/mobile/action",
                                   dict(payload_apr, approve=False, idempotency_key="miband11:dec:apr2"),
                                   auth=self.owner_bearer)[0], 400)
        resumed2 = [a for a in inbox(self.db, agy_actor)["assignments"] if a["task_id"] == tid2]
        self.assertEqual(len(resumed2), 1)
        self.assertEqual(resumed2[0]["resume_context"]["latest_approval"]["status"], "approved")
