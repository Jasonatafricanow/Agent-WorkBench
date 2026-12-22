"""Phase 3 tests: Auto-Reviewer upgrades (evidence gate, blocking-only rework, MR-Mem lessons,
P0 vs batch bucketing, degraded fallback), Telegram default-collapsed notifications + /v1/delivery/item
expand, and two-tier role-isolated Logic Pipeline Query (trace + explain).
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.audit_query import grant as grant_executor_cap
from workdesk.errors import Forbidden, InvalidOperation
from workdesk.executors import register
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.identity import bind_identity
from workdesk.memory_bridge import MemoryBridge
from workdesk.outbox_dispatcher import (
    build_collapsed_telegram_text,
    build_telegram_reply_markup,
    dispatch_once,
    should_collapse_telegram_notice,
)
from workdesk.pipeline_query import PERSONAL_TRIAGE_READ, pipeline_explain, pipeline_trace
from workdesk.policy import set_workspace_policy

NOW = "2026-12-17T06:00:00Z"


class _MockMrMemP3(BaseHTTPRequestHandler):
    added: list[dict] = []
    searches: list[dict] = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/v1/memory/add":
            self.added.append(body)
            resp = json.dumps({"success": True, "touched_ids": ["sb-rev-1"]}).encode("utf-8")
        elif self.path == "/v1/memory/search":
            self.searches.append(body)
            uid = str(body.get("user_id") or "")
            if uid.startswith("personal:"):
                summaries = [{"global_id": "sb-p1", "z_score": 5.0, "text": "昨天去了法院人好多，材料已经递交窗口。"}]
            else:
                summaries = [{"global_id": "sb-w1", "z_score": 4.5, "text": "部署 WorkBench 前先跑 pytest 避坑。"}]
            resp = json.dumps({"mode": "v4.1_interactive", "summaries": summaries, "spans": [], "conflict_pairs": []}).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class Phase3ReviewTelegramPipelineTest(unittest.TestCase):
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
                    ("dev", "Dev Agent", "agent", NOW),
                    ("reviewer", "Auto-Reviewer", "agent", NOW),
                    ("triage_bot", "差事专员", "agent", NOW),
                ],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                [("owner", "owner"), ("dev", "editor"), ("reviewer", "editor"), ("triage_bot", "editor")],
            )
            c.execute(
                "INSERT INTO projects(id,workspace_id,title,state,created_at,updated_at) VALUES('proj-1','ws','核心项目','active',?,?)",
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
        self.host_token = "host_tok_" + "h" * 32
        self.dev_token = "dev_tok_" + "d" * 32
        self.rev_token = "rev_tok_" + "r" * 32
        self.triage_token = "trg_tok_" + "t" * 32
        register(self.db, "ws", "dev", "Dev Agent", self.dev_token)
        register(self.db, "ws", "reviewer", "Auto-Reviewer", self.rev_token)
        register(self.db, "ws", "triage_bot", "差事专员", self.triage_token)
        bind_identity(self.db, provider="telegram", bot_id="companion",
                      external_user_id="999001", principal_id="owner")
        # Grant personal_triage_read ONLY to triage_bot (NOT dev!)
        grant_executor_cap(self.db, workspace="ws", principal="triage_bot",
                           capability=PERSONAL_TRIAGE_READ, granted_by="owner",
                           source_ref="cli:grant", now=NOW)

        _MockMrMemP3.added = []
        _MockMrMemP3.searches = []
        self.mrmem_srv = HTTPServer(("127.0.0.1", 0), _MockMrMemP3)
        self.mrmem_port = self.mrmem_srv.server_address[1]
        threading.Thread(target=self.mrmem_srv.serve_forever, daemon=True).start()
        self.addCleanup(self.mrmem_srv.server_close)
        self.addCleanup(self.mrmem_srv.shutdown)

        self.app = WorkbenchApp(self.db, host_token=self.host_token, clock=lambda: NOW)
        self.app.memory_bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{self.mrmem_port}",
            mrmem_token="mrmem-p3",
            api_mode="truespan_v41",
            clock=lambda: NOW,
        )
        self.wb_srv = HTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.wb_port = self.wb_srv.server_address[1]
        self.wb_url = f"http://127.0.0.1:{self.wb_port}"
        threading.Thread(target=self.wb_srv.serve_forever, daemon=True).start()
        self.addCleanup(self.wb_srv.server_close)
        self.addCleanup(self.wb_srv.shutdown)

    def _post(self, path: str, token: str, payload: dict):
        req = urllib.request.Request(
            self.wb_url + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def test_auto_reviewer_evidence_gate_blocking_rework_mrmem_lesson_and_buckets(self):
        set_workspace_policy(
            self.db, "ws",
            governance_mode="solo",
            review_policy={
                "require_evidence_on_deep_pass": True,
                "rework_only_on_blocking": True,
                "batch_low_risk_passed": True,
            },
        )
        # Dev promotes task and submits standard (deep tier) code deliverable
        _, prom = self._post("/v1/executor/promote_session_task", self.dev_token, {
            "idempotency_key": "p3-prm-1", "title": "实现自动审核升级", "project_id": "proj-1", "session_id": "s1",
        })
        aid = prom["result"]["assignment_id"]
        _, dlv = self._post("/v1/executor/submit_deliverable", self.dev_token, {
            "idempotency_key": "p3-dlv-1", "assignment_id": aid,
            "title": "自动审核核心模块", "artifact_ref": "git:abc123",
            "kind": "code", "risk_tier": "standard",
        })
        self.assertEqual(dlv["result"]["review_tier"], "deep")
        did = dlv["result"]["deliverable_id"]

        # Reviewer gets inbox and tries deep `passed` WITHOUT evidence -> 422 rejected!
        _, rinbox = self._post("/v1/executor/inbox", self.rev_token, {})
        rev_aid = rinbox["result"]["assignments"][0]["assignment_id"]
        self._post("/v1/executor/claim", self.rev_token, {"assignment_id": rev_aid, "idempotency_key": "rc-1"})

        st_no_ev, err_no_ev = self._post("/v1/executor/submit_review", self.rev_token, {
            "idempotency_key": "r-noev", "assignment_id": rev_aid,
            "verdict": "passed", "summary": "看起来不错",
        })
        self.assertEqual(st_no_ev, 422)
        self.assertIn("实证", err_no_ev["error"]["message"])

        # Reviewer submits `failed` with ONLY non-blocking medium/low suggestions -> downgraded to `passed`
        # into `batch_bucket` (quiet, owner_notified=False) AND writes lesson to MR-Mem work:*!
        st_ok, rev_res = self._post("/v1/executor/submit_review", self.rev_token, {
            "idempotency_key": "r-downgrade", "assignment_id": rev_aid,
            "verdict": "failed", "summary": "主逻辑通过，有 1 处命名建议",
            "evidence_cmds": [{"cmd": "pytest -q tests/test_deliverable_reviews.py", "result": "pass", "excerpt": "12 passed"}],
            "issues": [{"severity": "low", "title": "变量命名可更清晰", "detail": "非阻断建议"}],
        })
        self.assertEqual(st_ok, 200)
        r = rev_res["result"]
        self.assertEqual(r["verdict"], "passed")
        self.assertTrue(r["non_blocking_downgraded"])
        self.assertEqual(r["acceptance_bucket"], "batch_bucket")
        self.assertFalse(r["owner_notified"])
        self.assertTrue(r["review_lesson_memory"]["stored"])
        self.assertTrue(any("变量命名可更清晰" in m["messages"][0]["content"] for m in _MockMrMemP3.added))

        # Now submit a high-risk deploy deliverable -> conditional lands in `p0_pinned` + notifies owner!
        _, dlv2 = self._post("/v1/executor/submit_deliverable", self.dev_token, {
            "idempotency_key": "p3-dlv-2", "assignment_id": aid,
            "title": "NAS 生产部署", "artifact_ref": "docker:workbench:v3",
            "artifact_slot": "deploy", "kind": "deploy", "risk_tier": "high",
        })
        _, rinbox2 = self._post("/v1/executor/inbox", self.rev_token, {})
        rev_aid2 = rinbox2["result"]["assignments"][0]["assignment_id"]
        self._post("/v1/executor/claim", self.rev_token, {"assignment_id": rev_aid2, "idempotency_key": "rc-2"})
        st2, rev2 = self._post("/v1/executor/submit_review", self.rev_token, {
            "idempotency_key": "r-cond", "assignment_id": rev_aid2,
            "verdict": "conditional", "summary": "镜像构建通过但需确认维护窗口",
            "issues": [{"severity": "high", "title": "重启会短暂中断 3 秒"}],
        })
        self.assertEqual(st2, 200)
        self.assertEqual(rev2["result"]["acceptance_bucket"], "p0_pinned")
        self.assertTrue(rev2["result"]["owner_notified"])

        # Pipeline explain confirms deliverable bucket and review tier
        _, exp = self._post("/v1/executor/pipeline_explain", self.dev_token, {
            "subject_kind": "deliverable", "subject_id": did,
        })
        self.assertEqual(exp["result"]["scope"], "engineering")
        self.assertIn("batch_bucket", exp["result"]["conclusion"])

    def test_telegram_default_collapsed_and_delivery_item_expand(self):
        long_text = (
            "合规已过待最终确认：核心模块 (v1)\n"
            "任务：Phase 3 自动审核升级\n"
            "做了什么：补齐风险分级、实证门禁与批量验收桶。\n"
            "待你验证：打开看板看 P0 置顶与批量桶分区是否清晰。\n"
            "产物：git:abc123456\n"
            "审核：Auto-Reviewer 通过 5/5 项检查"
        )
        payload = {
            "text": long_text,
            "kind": "deliverable_reviewed",
            "deliverable_id": "dlv-tg-1",
            "task_id": "task-tg-1",
            "verdict": "passed",
            "one_click_accept": True,
        }
        self.assertTrue(should_collapse_telegram_notice(payload, long_text))
        collapsed = build_collapsed_telegram_text(payload, long_text)
        self.assertLessEqual(len(collapsed.splitlines()), 3)
        self.assertIn("[WorkBench]", collapsed)

        # Enqueue and dispatch_once -> sends collapsed text + `展开详情` (`wb:u:<delivery_id>`)
        enq = self.app.delivery.enqueue(
            workspace_id="ws", recipient_id="owner", channel="telegram",
            payload=payload, dedupe_key="tg-p3-collapse-1", task_id=None,
        )
        delivery_id = enq["delivery_id"]

        captured: list[dict] = []

        def _fake_tg_send(bot_token, chat_id, text, *, proxy="", reply_markup=None, sent_ids=None, **kw):
            captured.append({"text": text, "reply_markup": reply_markup})
            if sent_ids is not None:
                sent_ids.append("501")
            return "501"

        with mock.patch("workdesk.outbox_dispatcher.tg_send", new=_fake_tg_send):
            stat = dispatch_once(
                wb_url=self.wb_url, wb_token=self.host_token, workspace="ws",
                bot_tokens={"companion": "bot-tok-1"},
            )
        self.assertEqual(stat["sent"], 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["text"], collapsed)
        cbs = [btn["callback_data"] for row in captured[0]["reply_markup"]["inline_keyboard"] for btn in row]
        self.assertIn(f"wb:u:{delivery_id}", cbs)
        self.assertNotIn("wb:fold", cbs)
        # Primary action button still directly clickable on collapsed card!
        self.assertIn("accept:dlv-tg-1", cbs)

        # Fetch full item via /v1/delivery/item (simulating gateway expand after restart)
        st, item_resp = self._post("/v1/delivery/item", self.host_token, {
            "workspace_id": "ws", "delivery_id": delivery_id,
        })
        self.assertEqual(st, 200)
        item = item_resp["result"]
        self.assertIn("审核：Auto-Reviewer 通过 5/5 项检查", item["full_text"])
        exp_cbs = [btn["callback_data"] for row in item["expanded_markup"]["inline_keyboard"] for btn in row]
        self.assertIn("wb:fold", exp_cbs)

    def test_pipeline_trace_and_explain_strict_two_tier_role_isolation(self):
        # Create a real-life task "去法院提交执行线索"
        svc = SqliteTaskService(self.db, clock=lambda: NOW)
        owner = ActorContext("ws", "owner", "owner", "owner")
        created = svc.apply(
            actor=owner, idempotency_key="life-court-1",
            operations=[{
                "op": "create_task", "title": "去法院提交执行线索",
                "state": "READY", "priority": 1, "evidence_type": "explicit_user",
            }],
        )[0]
        tid = created["task_id"]

        # 1. Ordinary coding executor requesting scope="full" -> 403 FORBIDDEN!
        st_forb, err_forb = self._post("/v1/executor/pipeline_trace", self.dev_token, {
            "task_id": tid, "scope": "full",
        })
        self.assertEqual(st_forb, 403)
        self.assertIn("personal_triage_read", err_forb["error"]["message"])

        # 2. Ordinary coding executor requesting scope="auto" -> isolated to "engineering" (NO personal, NO statebar)
        st_eng, eng = self._post("/v1/executor/pipeline_trace", self.dev_token, {
            "task_id": tid, "scope": "auto",
        })
        self.assertEqual(st_eng, 200)
        self.assertEqual(eng["result"]["scope"], "engineering")
        self.assertIn("work", eng["result"]["memory_evidence"])
        self.assertNotIn("personal", eng["result"]["memory_evidence"])
        self.assertNotIn("statebar_context", eng["result"])

        # 3. Triage specialist (granted personal_triage_read) calling scope="full" -> sees BOTH work + personal + statebar!
        triage_actor = ActorContext("ws", "triage_bot", "editor", "executor")
        full = pipeline_trace(
            self.db,
            self.app.memory_bridge,
            triage_actor,
            {"task_id": tid, "scope": "full"},
            statebar_fetcher=lambda q: {"subject_id": "demo-user", "items": [{"key": "awake", "status": "active"}]},
            now=NOW,
        )
        self.assertEqual(full["scope"], "full")
        self.assertTrue(any("去了法院人好多" in it["text"] for it in full["memory_evidence"]["personal"]))
        self.assertEqual(full["statebar_context"]["subject_id"], "demo-user")

        # 4. Explain notice under sleeping Statebar: normal deferred, P0 breaks through!
        exp_norm = pipeline_explain(
            self.db, owner,
            {"subject_kind": "notice", "urgency": "normal", "scope": "full"},
            statebar_snapshot={"items": [{"key": "sleeping", "status": "active"}]},
            now=NOW,
        )
        self.assertTrue(exp_norm["would_defer"])
        exp_p0 = pipeline_explain(
            self.db, owner,
            {"subject_kind": "notice", "urgency": "p0", "scope": "full"},
            statebar_snapshot={"items": [{"key": "sleeping", "status": "active"}]},
            now=NOW,
        )
        self.assertFalse(exp_p0["would_defer"])


if __name__ == "__main__":
    unittest.main()
