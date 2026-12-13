"""Regression tests for WorkBench auto-wake Run failure alerting, deduplication, and transient outbox retry."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.identity import bind_identity
from workdesk.outbox_dispatcher import classify_telegram_error, dispatch_once
from workdesk.outboxes import DeliveryOutbox
from workdesk.profiles import DelegationProfileAdmin
from workdesk.storage import migrate, write_transaction


class RunFailureAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-11T16:00:00Z"
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','Asia/Shanghai',?)", (self.now,))
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
        bind_identity(
            self.db,
            provider="telegram",
            bot_id="companion",
            external_user_id="100001",
            principal_id="owner",
        )
        self.tok_agy = "A" * 40
        self.host_tok = "H" * 40
        self.comp_tok = "C" * 40
        executors.register(self.db, "work", "agy", "Antigravity (agy)", self.tok_agy)
        self.owner = ActorContext("work", "owner", "owner", "owner")
        DelegationProfileAdmin(self.db).publish(
            owner=self.owner,
            work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised",
            allowed_actions=[],
        )
        self.app = WorkbenchApp(
            self.db,
            host_token=self.host_tok,
            companion_token=self.comp_tok,
            companion_bot_id="companion",
            clock=lambda: self.now,
        )
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def _post(self, path: str, body: dict, token: str) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.base + path,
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

    def _assign_and_claim(self, title: str) -> tuple[str, str]:
        res = self.app.tasks.apply(
            actor=self.owner,
            idempotency_key=f"create-{title}",
            operations=[
                {
                    "op": "create_task", "ref": "t", "title": title, "state": "READY",
                    "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "test",
                },
                {
                    "op": "assign_responsibility", "task_id": "$t", "executor_id": "agy",
                    "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
                    "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign",
                },
            ],
        )
        tid = res[0]["task_id"]
        _, inbox_resp = self._post("/v1/executor/inbox", {}, self.tok_agy)
        aid = [j for j in inbox_resp["result"]["assignments"] if j["task_id"] == tid][0]["assignment_id"]
        st, _ = self._post(
            "/v1/executor/claim",
            {"assignment_id": aid, "idempotency_key": f"claim-{aid}"},
            self.tok_agy,
        )
        self.assertEqual(st, 200)
        return tid, aid

    def test_abnormal_exit_enqueues_structured_alert_once_and_exposes_recent_failures(self):
        tid, aid = self._assign_and_claim("修复 Statebar 引用误提取")
        err_msg = 'error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF'
        st, _ = self._post(
            "/v1/executor/report",
            {
                "assignment_id": aid,
                "idempotency_key": "wakerun-fail-1",
                "text": f"【自动唤醒 Run 结束】agy · exit=124 · reason=local_loop_detected:repeat=9\n输出摘要：{err_msg}",
                "final": False,
                "failed": True,
                "exit_code": 124,
                "stop_reason": "local_loop_detected:repeat=9",
                "error_summary": err_msg,
            },
            self.tok_agy,
        )
        self.assertEqual(st, 200)

        # Duplicate report for the SAME assignment_id (even with a new idempotency_key) must NOT create a second alert!
        st2, _ = self._post(
            "/v1/executor/report",
            {
                "assignment_id": aid,
                "idempotency_key": "wakerun-fail-2",
                "text": "retry report",
                "final": False,
                "failed": True,
                "exit_code": 124,
                "stop_reason": "local_loop_detected:repeat=9",
                "error_summary": err_msg,
            },
            self.tok_agy,
        )
        self.assertEqual(st2, 200)

        with closing(sqlite3.connect(self.db)) as c:
            rows = c.execute(
                "SELECT id, status, dedupe_key, payload_json FROM delivery_outbox WHERE task_id=?", (tid,)
            ).fetchall()
        self.assertEqual(len(rows), 1)
        did, status, dedupe_key, payload_json = rows[0]
        self.assertEqual(status, "pending")
        self.assertEqual(dedupe_key, f"exec-unknown:{aid}")
        payload = json.loads(payload_json)
        self.assertEqual(payload["assignment_id"], aid)
        self.assertEqual(payload["executor_id"], "agy")
        self.assertEqual(payload["exit_code"], 124)
        self.assertEqual(payload["stop_reason"], "local_loop_detected:repeat=9")
        text = payload["text"]
        self.assertIn("修复 Statebar 引用误提取", text)
        self.assertIn(tid, text)
        self.assertIn("Antigravity (agy)", text)
        self.assertIn("124", text)
        self.assertIn("local_loop_detected:repeat=9", text)
        self.assertIn("loadCodeAssist", text)

        # Companion /v1/executor/runs exposes recent_failures with delivery_status='pending'
        st_runs, runs_body = self._post(
            "/v1/executor/runs",
            {
                "workspace_id": "work",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "100001"},
            },
            self.comp_tok,
        )
        self.assertEqual(st_runs, 200)
        failures = runs_body["result"]["recent_failures"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["assignment_id"], aid)
        self.assertEqual(failures[0]["task_id"], tid)
        self.assertEqual(failures[0]["exit_code"], 124)
        self.assertEqual(failures[0]["delivery_id"], did)
        self.assertEqual(failures[0]["delivery_status"], "pending")

    def test_legacy_report_without_structured_fields_extracts_exit_code_and_reason(self):
        tid, aid = self._assign_and_claim("旧版 runner 鉴权报错测试")
        st, _ = self._post(
            "/v1/executor/report",
            {
                "assignment_id": aid,
                "idempotency_key": "legacy-fail-1",
                "text": "【自动唤醒 Run 结束】agy · exit=1 · reason=auth_error\n输出摘要：HTTP 401 Unauthorized\n状态：执行异常退出",
                "final": False,
                "failed": True,
            },
            self.tok_agy,
        )
        self.assertEqual(st, 200)
        with closing(sqlite3.connect(self.db)) as c:
            payload = json.loads(
                c.execute("SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?", (f"exec-unknown:{aid}",)).fetchone()[0]
            )
        self.assertEqual(payload["exit_code"], 1)
        self.assertEqual(payload["stop_reason"], "auth_error")
        self.assertIn("HTTP 401 Unauthorized", payload["error_summary"])
        self.assertIn(tid, payload["text"])
        self.assertIn("退出码：1 · auth_error", payload["text"])

    def test_transient_telegram_proxy_error_retries_instead_of_stranding_in_unknown(self):
        tid, aid = self._assign_and_claim("代理瞬断告警重试测试")
        self._post(
            "/v1/executor/report",
            {
                "assignment_id": aid,
                "idempotency_key": "proxy-retry-1",
                "text": "【自动唤醒 Run 结束】agy · exit=124",
                "final": False,
                "failed": True,
                "exit_code": 124,
                "stop_reason": "soft_timeout",
                "error_summary": "Wake Runner timed out after 900s",
            },
            self.tok_agy,
        )

        # Classify helper check
        self.assertEqual(classify_telegram_error(urllib.error.URLError(ConnectionRefusedError("refused")))[0], "retry")
        self.assertEqual(classify_telegram_error(TimeoutError("read timed out"))[0], "unknown")

        # 1st dispatch attempt: proxy connection refused -> settles as 'retry' (pending with not_before = +30s)
        with mock.patch("workdesk.outbox_dispatcher.tg_send", side_effect=urllib.error.URLError(ConnectionRefusedError("proxy down"))):
            res1 = dispatch_once(
                wb_url=self.base,
                wb_token=self.host_tok,
                workspace="work",
                bot_tokens={"companion": "bot-tok"},
            )
        self.assertEqual(res1["claimed"], 1)
        self.assertEqual(res1["failed"], 1)
        with closing(sqlite3.connect(self.db)) as c:
            row = c.execute(
                "SELECT status, attempts, not_before FROM delivery_outbox WHERE dedupe_key=?",
                (f"exec-unknown:{aid}",),
            ).fetchone()
        self.assertEqual(row[0], "pending")
        self.assertEqual(row[1], 1)
        self.assertEqual(row[2], "2026-12-11T16:00:30Z")

        # Immediately before not_before: not claimed yet
        self.now = "2026-12-11T16:00:15Z"
        res_early = dispatch_once(
            wb_url=self.base, wb_token=self.host_tok, workspace="work", bot_tokens={"companion": "bot-tok"}
        )
        self.assertEqual(res_early["claimed"], 0)

        # After backoff expires: proxy recovers -> delivered and settled as 'sent'
        self.now = "2026-12-11T16:01:00Z"
        sent_texts = []
        with mock.patch("workdesk.outbox_dispatcher.tg_send", side_effect=lambda tok, cid, txt, **kw: (sent_texts.append(txt), "msg-99")[1]):
            res2 = dispatch_once(
                wb_url=self.base, wb_token=self.host_tok, workspace="work", bot_tokens={"companion": "bot-tok"}
            )
        self.assertEqual(res2["sent"], 1)
        self.assertEqual(len(sent_texts), 1)
        self.assertIn(tid, sent_texts[0])
        self.assertIn("124", sent_texts[0])

        # Outbox status is now 'sent' in /v1/executor/runs recent_failures
        _, runs_body = self._post(
            "/v1/executor/runs",
            {
                "workspace_id": "work",
                "identity": {"provider": "telegram", "bot_id": "companion", "external_user_id": "100001"},
            },
            self.comp_tok,
        )
        self.assertEqual(runs_body["result"]["recent_failures"][0]["delivery_status"], "sent")

    def test_retry_caps_at_max_retries_and_normal_final_does_not_alert_failure(self):
        out = DeliveryOutbox(self.db, clock=lambda: self.now)
        enq = out.enqueue(
            workspace_id="work",
            recipient_id="owner",
            channel="telegram",
            payload={"text": "test retry cap"},
            dedupe_key="retry-cap-test",
        )
        for i in range(5):
            claimed = out.claim(workspace_id="work")
            self.assertEqual(len(claimed), 1)
            out.settle(
                workspace_id="work",
                delivery_id=enq["delivery_id"],
                status="retry",
                fail_reason="telegram_http_502",
                retry_after_seconds=10,
                max_retries=5,
            )
            self.now = f"2026-12-11T16:0{i + 1}:00Z"
        with closing(sqlite3.connect(self.db)) as c:
            st = c.execute("SELECT status, attempts FROM delivery_outbox WHERE id=?", (enq["delivery_id"],)).fetchone()
        self.assertEqual(st, ("failed", 5))

        # Normal final completion produces NO failure record
        tid, aid = self._assign_and_claim("正常完成任务")
        st_ok, _ = self._post(
            "/v1/executor/report",
            {"assignment_id": aid, "idempotency_key": "ok-final-1", "text": "全部完成", "final": True},
            self.tok_agy,
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(executors.list_recent_failures(self.db, "work", now=self.now), [])


if __name__ == "__main__":
    unittest.main()
