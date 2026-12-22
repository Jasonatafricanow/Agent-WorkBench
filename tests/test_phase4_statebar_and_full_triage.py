"""Phase 4 tests: WorkBench <-> Statebar bidirectional bridge (human-only outbound probe,
headless hard-block, inbound sleeping/meeting DND deferral + P0 breakthrough) and
Secretary / personal_triage_read Full-Domain AI Triage (role isolation + personal:* cross-check +
coding project grouping + collapsed owner notice).
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.audit_query import grant as grant_executor_cap
from workdesk.executors import register
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.identity import bind_identity
from workdesk.outbox_dispatcher import dispatch_once
from workdesk.pipeline_query import PERSONAL_TRIAGE_READ
from workdesk.statebar_bridge import StatebarBridge, should_defer_notice

NOW = "2026-12-17T08:00:00Z"


class _MockExternalServices(BaseHTTPRequestHandler):
    """Combined mock HTTP server for Statebar (/v1/signals, /v1/snapshot) & MR-Mem (/v1/memory/search)."""
    signals_received: list[dict] = []
    mrmem_searches: list[dict] = []
    statebar_items: list[dict] = []

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/v1/snapshot"):
            resp = json.dumps({
                "subject_id": "demo-user",
                "items": list(self.statebar_items),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/v1/signals":
            self.signals_received.append(body)
            resp = json.dumps({"ok": True, "ingested": len(body.get("signals") or [])}).encode("utf-8")
        elif self.path == "/v1/memory/search":
            self.mrmem_searches.append(body)
            uid = str(body.get("user_id") or "")
            query = str(body.get("query") or "")
            if uid.startswith("personal:") and "法院" in query:
                summaries = [
                    {"global_id": "sb-court-1", "z_score": 6.2, "text": "昨天下午去了法院窗口，执行线索材料已经提交完毕，人好多。"}
                ]
            elif uid.startswith("personal:"):
                summaries = []
            else:
                summaries = [{"global_id": "sb-w-1", "z_score": 4.0, "text": "WorkBench 部署前先跑单元测试。"}]
            resp = json.dumps({
                "mode": "v4.1_interactive",
                "summaries": summaries,
                "spans": [],
                "conflict_pairs": [],
            }).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class Phase4StatebarAndFullTriageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "wb.sqlite"
        init_database(self.db)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [
                    ("owner", "Owner", "human", NOW),
                    ("dev", "Coding Agent", "agent", NOW),
                    ("triage_bot", "差事专员", "agent", NOW),
                ],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                [("owner", "owner"), ("dev", "editor"), ("triage_bot", "editor")],
            )
            c.execute(
                "INSERT INTO projects(id,workspace_id,title,state,created_at,updated_at) VALUES('proj-wb','ws','WorkBench 主线','active',?,?)",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO delegation_profiles(
                     id,workspace_id,work_class,status,version,max_autonomy_level,
                     created_by_principal_id,approved_by_principal_id,
                     allowed_actions_json,reversible_actions_json,
                     review_actions_json,mandatory_approval_conditions_json,created_at,updated_at)
                   VALUES('prof-1','ws','agent-reports','active',1,'agent_supervised','owner','owner','[]','[]','[]','[]',?,?)""",
                (NOW, NOW),
            )
            for cap in ("memory.read", "memory.write"):
                c.execute(
                    """INSERT OR IGNORE INTO memory_context_grants(
                         workspace_id, actor_principal_id, memory_user_id, capability,
                         granted_by_principal_id, grant_source_ref, created_at
                       ) VALUES('ws','owner','workbench:ws',?,'owner','test-setup',?)""",
                    (cap, NOW),
                )
        bind_identity(
            self.db,
            provider="telegram",
            bot_id="companion",
            external_user_id="tg-owner-1",
            principal_id="owner",
        )
        self.owner = ActorContext("ws", "owner", "owner", "owner")
        self.dev_tok = "dev_tok_" + "d" * 32
        self.triage_tok = "trg_tok_" + "t" * 32
        register(self.db, "ws", "dev", "Coding Agent", self.dev_tok)
        register(self.db, "ws", "triage_bot", "差事专员", self.triage_tok)
        grant_executor_cap(
            self.db,
            workspace="ws",
            principal="triage_bot",
            capability=PERSONAL_TRIAGE_READ,
            granted_by="owner",
            source_ref="cli:grant",
            now=NOW,
        )
        self.svc = SqliteTaskService(self.db, clock=lambda: NOW)

        # Start mock external server (Statebar + MR-Mem)
        _MockExternalServices.signals_received = []
        _MockExternalServices.mrmem_searches = []
        _MockExternalServices.statebar_items = [
            {"category": "sleep", "key": "awake", "status": "active"},
        ]
        self._ext_srv = HTTPServer(("127.0.0.1", 0), _MockExternalServices)
        self._ext_port = self._ext_srv.server_address[1]
        self._ext_url = f"http://127.0.0.1:{self._ext_port}"
        threading.Thread(target=self._ext_srv.serve_forever, daemon=True).start()
        self.addCleanup(self._ext_srv.server_close)
        self.addCleanup(self._ext_srv.shutdown)

        # Start WorkBench HTTP server with truespan_v41 + statebar_url
        self._env_patch = mock.patch.dict(os.environ, {"WORKBENCH_MRMEM_API_MODE": "truespan_v41"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self.host_token = "host-secret-token-123456"
        self.companion_token = "companion-secret-token-1234567890"
        self.owner_token = "owner-secret-token-123456"
        self.app = WorkbenchApp(
            self.db,
            host_token=self.host_token,
            dashboard_token="dash-secret-token-123456",
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token=self.owner_token,
            companion_token=self.companion_token,
            companion_bot_id="companion",
            clock=lambda: NOW,
            mrmem_url=self._ext_url,
            mrmem_token="mrmem-p4",
            statebar_url=self._ext_url,
        )
        self._wb_srv = HTTPServer(("127.0.0.1", 0), make_handler(self.app, host_api=True))
        self._wb_port = self._wb_srv.server_address[1]
        self._wb_url = f"http://127.0.0.1:{self._wb_port}"
        threading.Thread(target=self._wb_srv.serve_forever, daemon=True).start()
        self.addCleanup(self._wb_srv.server_close)
        self.addCleanup(self._wb_srv.shutdown)

    def _post(self, path: str, body: dict, *, token: str) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{self._wb_url}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def _wait_for_signals(self, count: int, *, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while len(_MockExternalServices.signals_received) < count and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_01_outbound_human_activity_emits_only_for_interactive_never_headless(self):
        # 1. Direct headless / non-human unit invariant
        blocked = self.app.statebar_bridge.emit_human_activity(
            event_id="bg-1", actor_kind="agent", is_headless=False, activity="coding"
        )
        self.assertFalse(blocked["emitted"])
        blocked2 = self.app.statebar_bridge.emit_human_activity(
            event_id="bg-2", actor_kind="human", is_headless=True, activity="coding"
        )
        self.assertFalse(blocked2["emitted"])
        self.assertEqual(len(_MockExternalServices.signals_received), 0)

        # 2. Headless executor heartbeat MUST NOT emit human presence
        st, _ = self._post("/v1/executor/heartbeat", {"runner_status": "idle"}, token=self.dev_tok)
        self.assertEqual(st, 200)
        self.assertEqual(len(_MockExternalServices.signals_received), 0)

        # 3. Headless interactive_close is blocked by task_service AND emits zero Statebar signals
        st, _ = self._post(
            "/v1/executor/interactive_close",
            {
                "idempotency_key": "ic-headless-1",
                "title": "无人值守后台任务",
                "done": "后台跑完了",
                "is_headless": True,
            },
            token=self.dev_tok,
        )
        self.assertEqual(st, 403)
        self.assertEqual(len(_MockExternalServices.signals_received), 0)

        # 4. Genuine interactive promote_session_task DOES emit probe_kind='workbench_human'
        st, body = self._post(
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "prom-human-1",
                "title": "开发 Statebar 桥接",
                "goal": "打通人类活动上报",
                "project_id": "proj-wb",
            },
            token=self.dev_tok,
        )
        self.assertEqual(st, 200, body)
        self._wait_for_signals(1)
        self.assertEqual(len(_MockExternalServices.signals_received), 1)
        sig_payload = _MockExternalServices.signals_received[0]
        self.assertEqual(sig_payload["probe_kind"], "workbench_human")
        self.assertEqual(sig_payload["subject_id"], "default-user")
        keys = {(s["category"], s["key"]) for s in sig_payload["signals"]}
        self.assertIn(("sleep", "awake"), keys)
        self.assertIn(("activity", "coding"), keys)

        # 5. Companion owner Telegram reply emits awake-only presence (NO default activity=work)
        st, _ = self._post(
            "/v1/companion/message",
            {
                "workspace_id": "ws",
                "platform": "telegram",
                "bot_id": "companion",
                "update_id": "upd-1",
                "chat_id": "tg-owner-1",
                "message_id": "msg-1",
                "external_user_id": "tg-owner-1",
                "raw_source_ref": "tg://companion/tg-owner-1/msg-1",
            },
            token=self.companion_token,
        )
        self.assertEqual(st, 200)
        self._wait_for_signals(2)
        self.assertEqual(len(_MockExternalServices.signals_received), 2)
        comp_sig = _MockExternalServices.signals_received[1]
        self.assertEqual(comp_sig["probe_kind"], "workbench_human")
        comp_keys = {(s["category"], s["key"]) for s in comp_sig["signals"]}
        self.assertEqual(comp_keys, {("sleep", "awake")})

    def test_02_inbound_statebar_dnd_defers_routine_and_allows_p0_breakthrough(self):
        # Enqueue 1 routine multi-line notice + 1 P0/approval breakthrough notice
        self.app.delivery.enqueue(
            workspace_id="ws",
            recipient_id="owner",
            channel="telegram",
            dedupe_key="routine-dnd-1",
            payload={
                "kind": "triage_ready",
                "text": "待验收批量体检完成\n任务：整理文档\n结论：有 3 个低风险交付物可批量签收。\n打开 WorkBench 查看详情。",
            },
        )
        self.app.delivery.enqueue(
            workspace_id="ws",
            recipient_id="owner",
            channel="telegram",
            dedupe_key="p0-dnd-1",
            payload={
                "kind": "approval_request",
                "approval_id": "apr-urgent-1",
                "urgency": "p0",
                "text": "高危发布审批请求\n任务：主网发布\n原因：需要老板立即批准上线。",
            },
        )

        # Statebar reports sleeping
        _MockExternalServices.statebar_items = [
            {"category": "sleep", "key": "sleeping", "status": "active"},
        ]
        sb_bridge = StatebarBridge(statebar_url=self._ext_url, cache_ttl_seconds=0.0)
        sent_calls: list[dict] = []

        def _fake_tg_send(bot_token, chat_id, text, *, proxy="", reply_markup=None, sent_ids=None):
            sent_calls.append({"text": text, "reply_markup": reply_markup})
            if sent_ids is not None:
                sent_ids.append(f"m-{len(sent_calls)}")
            return f"m-{len(sent_calls)}"

        with mock.patch("workdesk.outbox_dispatcher.tg_send", new=_fake_tg_send):
            res1 = dispatch_once(
                wb_url=self._wb_url,
                wb_token=self.host_token,
                workspace="ws",
                bot_tokens={"companion": "tok-x", "default": "tok-d"},
                statebar_bridge=sb_bridge,
            )
        self.assertEqual(res1["deferred"], 1)
        self.assertEqual(res1["sent"], 1)
        self.assertEqual(len(sent_calls), 1)
        self.assertIn("高危发布审批请求", sent_calls[0]["text"])
        # Verify the P0 card was still default-collapsed with 展开详情!
        btn_texts = [b["text"] for row in sent_calls[0]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("展开详情", btn_texts)

        # Verify /v1/statebar/push overrides live cache & pipeline_explain reflects DND
        st, push_res = self._post(
            "/v1/statebar/push",
            {
                "workspace_id": "ws",
                "snapshot": {"items": [{"category": "activity", "key": "meeting", "status": "in_progress"}]},
                "ttl_seconds": 120,
            },
            token=self.host_token,
        )
        self.assertEqual(st, 200)
        self.assertTrue(push_res["result"]["dnd_active"])
        self.assertIn("meeting", push_res["result"]["active_dnd_keys"])

        st, exp_norm = self._post(
            "/v1/pipeline/explain",
            {
                "workspace_id": "ws",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "tg-owner-1"},
                "subject_kind": "notice",
                "urgency": "normal",
                "scope": "full",
            },
            token=self.companion_token,
        )
        self.assertEqual(st, 200, exp_norm)
        self.assertTrue(exp_norm["result"]["would_defer"])

        st, exp_p0 = self._post(
            "/v1/pipeline/explain",
            {
                "workspace_id": "ws",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "tg-owner-1"},
                "subject_kind": "notice",
                "urgency": "p0",
                "scope": "full",
            },
            token=self.companion_token,
        )
        self.assertEqual(st, 200)
        self.assertFalse(exp_p0["result"]["would_defer"])

        # Switch Statebar back to awake & reset retry next_attempt_at -> routine notice sends now!
        _MockExternalServices.statebar_items = [
            {"category": "sleep", "key": "awake", "status": "active"},
        ]
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE delivery_outbox SET not_before=NULL WHERE dedupe_key='routine-dnd-1'")
        with mock.patch("workdesk.outbox_dispatcher.tg_send", new=_fake_tg_send):
            res2 = dispatch_once(
                wb_url=self._wb_url,
                wb_token=self.host_token,
                workspace="ws",
                bot_tokens={"companion": "tok-x", "default": "tok-d"},
                statebar_bridge=sb_bridge,
            )
        self.assertEqual(res2["deferred"], 0)
        self.assertEqual(res2["sent"], 1)
        self.assertIn("待验收批量体检完成", sent_calls[1]["text"])

        # Also verify companion /v1/delivery/item works with companion_token + bot_id/identity!
        with closing(sqlite3.connect(self.db)) as c:
            oid = c.execute("SELECT id FROM delivery_outbox WHERE dedupe_key='routine-dnd-1'").fetchone()[0]
        st, item_res = self._post(
            "/v1/delivery/item",
            {
                "workspace_id": "ws",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "tg-owner-1"},
                "bot_id": "companion",
                "delivery_id": oid,
            },
            token=self.companion_token,
        )
        self.assertEqual(st, 200, item_res)
        self.assertIn("有 3 个低风险交付物可批量签收", item_res["result"]["full_text"])

    def test_03_full_domain_triage_role_isolation_personal_crosscheck_and_submit(self):
        # Create 1 real-life task ("去法院提交执行线索") + 2 fragmented coding tasks in proj-wb
        life_t = self.svc.apply(
            actor=self.owner,
            idempotency_key="mk-life-1",
            operations=[{"op": "create_task", "title": "去法院提交执行线索", "evidence_type": "explicit_user"}],
        )[0]["task_id"]
        c1 = self.svc.apply(
            actor=self.owner,
            idempotency_key="mk-code-1",
            operations=[{"op": "create_task", "title": "修复 WorkBench 折叠按钮", "project_id": "proj-wb", "evidence_type": "explicit_user"}],
        )[0]["task_id"]
        c2 = self.svc.apply(
            actor=self.owner,
            idempotency_key="mk-code-2",
            operations=[{"op": "create_task", "title": "补齐 WorkBench 桥接单测", "project_id": "proj-wb", "evidence_type": "explicit_user"}],
        )[0]["task_id"]

        # 1. Ordinary coding Agent MUST get 403 Forbidden on both packet and submit
        st, err1 = self._post("/v1/executor/full_triage_packet", {}, token=self.dev_tok)
        self.assertEqual(st, 403, err1)
        st, err2 = self._post(
            "/v1/executor/submit_full_triage",
            {"summary": "越权尝试", "recommendations": []},
            token=self.dev_tok,
        )
        self.assertEqual(st, 403, err2)

        # 2. Triage specialist with `personal_triage_read` succeeds and sees life cross-check + project merge group
        st, pkt_res = self._post("/v1/executor/full_triage_packet", {}, token=self.triage_tok)
        self.assertEqual(st, 200, pkt_res)
        pkt = pkt_res["result"]
        self.assertEqual(pkt["scope"], "full")
        self.assertEqual(pkt["stats"]["life_suggest_executed"], 1)
        life_entry = next(x for x in pkt["life_and_general_tasks"] if x["task_id"] == life_t)
        self.assertTrue(life_entry["evidence_suggests_executed"])
        self.assertEqual(life_entry["suggested_action"], "mark_executed_check_followup")
        self.assertIn("法院", life_entry["matched_keywords"])
        self.assertEqual(len(pkt["coding_merge_groups"]), 1)
        grp_ids = {t["task_id"] for t in pkt["coding_merge_groups"][0]["tasks"]}
        self.assertEqual(grp_ids, {c1, c2})

        # 3. Companion secretary can also read /v1/triage/full_packet
        st, comp_pkt = self._post(
            "/v1/triage/full_packet",
            {
                "workspace_id": "ws",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "tg-owner-1"},
            },
            token=self.companion_token,
        )
        self.assertEqual(st, 200, comp_pkt)
        self.assertEqual(comp_pkt["result"]["scope"], "full")

        # 4. Triage specialist submits full-domain report -> persisted with report_scope='full_domain' + collapsed notice
        st, sub_res = self._post(
            "/v1/executor/submit_full_triage",
            {
                "summary": "发现 1 项生活待办疑已办理，1 组开发子任务可合并",
                "reviewer_model": "gemini-3-pro",
                "recommendations": [
                    {
                        "action": "mark_executed_check_followup",
                        "task_id": life_t,
                        "followup_question": "昨天去法院递交执行线索后，是否拿到回执或有下一步开庭安排？",
                        "reason": "个人记忆显示已去法院窗口交材料",
                    },
                    {
                        "action": "merge_to_project",
                        "task_id": c2,
                        "target_task_id": c1,
                        "reason": "同属 WorkBench 主线的零散任务，建议合流",
                    },
                ],
            },
            token=self.triage_tok,
        )
        self.assertEqual(st, 200, sub_res)
        rep = sub_res["result"]
        self.assertEqual(rep["report_scope"], "full_domain")
        self.assertEqual(rep["recommendation_count"], 2)

        with closing(sqlite3.connect(self.db)) as c:
            row = c.execute(
                "SELECT report_scope, status, summary FROM deliverable_triage_reports WHERE id=?",
                (rep["report_id"],),
            ).fetchone()
            self.assertEqual(row[0], "full_domain")
            self.assertEqual(row[1], "open")
            out_row = c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE id=?",
                (rep["delivery_id"],),
            ).fetchone()
            out_payload = json.loads(out_row[0])
            self.assertEqual(out_payload["kind"], "full_triage_report")
            self.assertTrue(out_payload["default_collapsed"])
            self.assertIn("疑已办结需核后续", out_payload["text"])

    def test_04_emit_human_presence_is_async_non_blocking(self):
        started = threading.Event()
        release = threading.Event()

        def _slow_emit(**kwargs):
            started.set()
            release.wait(timeout=2.0)
            return {"emitted": True}

        with mock.patch.object(self.app.statebar_bridge, "emit_human_activity", side_effect=_slow_emit):
            t0 = time.monotonic()
            self.app._emit_human_presence(event_id="async-1", activity=None)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.25)
            self.assertTrue(started.wait(timeout=1.0))
            release.set()

    def test_05_pushed_statebar_snapshot_persists_in_sqlite_across_restart_and_reuses_bridge(self):
        # Push snapshot via HTTP (persisted into statebar_snapshot_cache)
        st, res = self._post(
            "/v1/statebar/push",
            {
                "workspace_id": "ws",
                "snapshot": {"items": [{"category": "activity", "key": "driving", "status": "active"}]},
                "ttl_seconds": 120,
            },
            token=self.host_token,
        )
        self.assertEqual(st, 200, res)
        self.assertTrue(res["result"]["dnd_active"])

        # Brand-new StatebarBridge pointing to same DB (simulating workbench restart) sees pushed snapshot
        restarted = StatebarBridge(database=self.db, statebar_url="")
        dnd = restarted.read_dnd_state()
        self.assertTrue(dnd["available"])
        self.assertTrue(dnd["dnd_active"])
        self.assertEqual(dnd["active_dnd_keys"], ["driving"])

        # Expired snapshot in SQLite is ignored
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE statebar_snapshot_cache SET expires_at=? WHERE subject_id='default-user'", (time.time() - 5,))
        restarted_expired = StatebarBridge(database=self.db, statebar_url="")
        self.assertFalse(restarted_expired.read_dnd_state()["available"])

        # outbox_dispatcher reuses a single shared StatebarBridge instance across fallback ticks
        import workdesk.outbox_dispatcher as od
        with mock.patch.dict(
            os.environ,
            {
                "WORKBENCH_STATEBAR_URL": self._ext_url,
                "WORKBENCH_STATEBAR_TOKEN": "tok-sb",
                "WORKBENCH_BUS_URL": "",
                "WORKBENCH_BUS_TOKEN": "",
            },
            clear=False,
        ):
            od._DEFAULT_STATEBAR_CACHE = None
            b1 = od._get_shared_statebar_bridge()
            b2 = od._get_shared_statebar_bridge()
            self.assertIsNotNone(b1)
            self.assertIs(b1, b2)

    def test_06_full_triage_requires_past_cue_and_excludes_future_plan_cues(self):
        from workdesk.full_triage import _check_personal_execution_evidence

        # Future plan with >=2 overlapping keywords must NOT trigger
        s1, _, _ = _check_personal_execution_evidence(
            "查看 HomeHub 代理组件",
            [{"text": "明天要看 HomeHub 代理组件的日志"}],
        )
        self.assertFalse(s1)

        # Future/plan wording combined with past cue on same hit must NOT trigger
        s2, _, _ = _check_personal_execution_evidence(
            "去法院提交执行线索",
            [{"text": "已经打算明天去法院提交执行线索"}],
        )
        self.assertFalse(s2)

        s3, _, _ = _check_personal_execution_evidence(
            "去法院提交执行线索",
            [{"text": "准备去法院提交执行线索材料"}],
        )
        self.assertFalse(s3)

        # Multiple keywords without any past cue must NOT trigger
        s4, _, _ = _check_personal_execution_evidence(
            "去法院提交执行线索",
            [{"text": "法院执行线索材料清单整理"}],
        )
        self.assertFalse(s4)

        # Mixed hits: future hit ignored, valid past hit still triggers
        s5, kws5, exc5 = _check_personal_execution_evidence(
            "去法院提交执行线索",
            [
                {"text": "明天计划去法院提交执行线索"},
                {"text": "昨天下午去了法院窗口，执行线索已经交了"},
            ],
        )
        self.assertTrue(s5)
        self.assertIn("法院", kws5)
        self.assertIn("昨天下午去了法院窗口", exc5)


if __name__ == "__main__":
    unittest.main()
