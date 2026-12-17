"""Phase 2 tests: active task attach, same-slot deliverable coalescing + review superseding,
controlled self-owned merge_my_tasks, interactive on-the-spot confirmation (+ owner undo/reopen),
and working memory <-> MR-Mem human/agent split (agent_notes auto-routing + claim pre-warm).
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

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.errors import Forbidden, InvalidOperation
from workdesk.executors import find_active_tasks, register
from workdesk.http_api import WorkbenchApp, make_handler

NOW = "2026-12-17T04:00:00Z"


class _MockMrMemHandler(BaseHTTPRequestHandler):
    added: list[dict] = []
    search_queries: list[dict] = []
    search_items: list[dict] = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/v1/memory/add":
            self.added.append(body)
            resp = json.dumps({"success": True, "touched_ids": ["sb-1"]}).encode("utf-8")
        elif self.path == "/v1/memory/search":
            self.search_queries.append(body)
            resp = json.dumps({
                "mode": "v4.1_interactive",
                "summaries": self.search_items,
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


class Phase2HandinMergeMemoryTest(unittest.TestCase):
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
                    ("agy", "Antigravity (agy)", "agent", NOW),
                    ("codex", "Codex", "agent", NOW),
                    ("reviewer", "Auto-Reviewer", "agent", NOW),
                ],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                [("owner", "owner"), ("agy", "editor"), ("codex", "editor"), ("reviewer", "editor")],
            )
            c.executemany(
                "INSERT INTO projects(id,workspace_id,title,state,created_at,updated_at) VALUES(?,?,?,'active',?,?)",
                [
                    ("proj-wb", "ws", "WorkBench 升级", NOW, NOW),
                    ("proj-other", "ws", "其他项目", NOW, NOW),
                ],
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
        self.agy_token = "agy_tok_" + "a" * 32
        self.codex_token = "cdx_tok_" + "c" * 32
        register(self.db, "ws", "agy", "Antigravity (agy)", self.agy_token)
        register(self.db, "ws", "codex", "Codex", self.codex_token)
        register(self.db, "ws", "reviewer", "Auto-Reviewer", "rev_tok_" + "r" * 32)
        self.svc = SqliteTaskService(self.db, clock=lambda: NOW)
        self.owner_actor = ActorContext("ws", "owner", "owner", "owner")
        self.agy_actor = ActorContext("ws", "agy", "editor", "executor")
        self.codex_actor = ActorContext("ws", "codex", "editor", "executor")

    def test_find_active_attach_and_same_slot_deliverable_supersedes_old_review(self):
        # 1. Promote initial task in proj-wb and submit v1 code deliverable (triggers auto-review)
        p1 = self.svc.apply(
            actor=self.agy_actor,
            idempotency_key="p1",
            operations=[{
                "op": "executor_promote_session",
                "title": "WorkBench Phase 2 交单与合单改造",
                "project_id": "proj-wb",
                "session_id": "sess-1",
                "evidence_type": "explicit_user",
            }],
        )[0]
        tid = p1["task_id"]
        aid1 = p1["assignment_id"]

        d1 = self.svc.apply(
            actor=self.agy_actor,
            idempotency_key="d1",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": aid1,
                "title": "WorkBench 后端改造",
                "artifact_ref": "git:commit1",
                "artifact_slot": "backend",
                "kind": "code",
                "risk_tier": "low",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(d1["revision"], 1)
        self.assertFalse(d1["auto_revised"])
        did1 = d1["deliverable_id"]

        # 2. New session discovers active task via find_active_tasks and attaches to it
        found = find_active_tasks(self.db, self.agy_actor, project_id="proj-wb", query="合单")
        self.assertTrue(any(t["task_id"] == tid for t in found["tasks"]))

        p2 = self.svc.apply(
            actor=self.agy_actor,
            idempotency_key="p2",
            operations=[{
                "op": "executor_promote_session",
                "attach_task_id": tid,
                "session_id": "sess-2",
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertTrue(p2["attached"])
        self.assertEqual(p2["task_id"], tid)

        # 3. Submitting same artifact_slot='backend' auto-revises into v2 & supersedes old review wake!
        d2 = self.svc.apply(
            actor=self.agy_actor,
            idempotency_key="d2",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": p2["assignment_id"],
                "title": "WorkBench 后端改造（补测试）",
                "artifact_ref": "git:commit2",
                "artifact_slot": "backend",
                "kind": "code",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(d2["deliverable_id"], did1)
        self.assertEqual(d2["revision"], 2)
        self.assertTrue(d2["auto_revised"])

        # Only ONE open workbench.review wake exists (v1's review was superseded!)
        with closing(sqlite3.connect(self.db)) as c:
            open_revs = c.execute(
                "SELECT status, origin_event_id FROM wake_events WHERE workspace_id='ws' AND origin='workbench.review' AND status IN ('pending','leased')"
            ).fetchall()
            self.assertEqual(len(open_revs), 1)
            self.assertIn(":v2:", open_revs[0][1])

        # 4. Different artifact_slot='doc' creates a sibling deliverable side-by-side
        d3 = self.svc.apply(
            actor=self.agy_actor,
            idempotency_key="d3",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": p2["assignment_id"],
                "title": "接口说明文档",
                "artifact_ref": "docs/api.md",
                "artifact_slot": "doc",
                "kind": "general",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertNotEqual(d3["deliverable_id"], did1)
        self.assertEqual(d3["revision"], 1)

    def test_controlled_merge_my_tasks_and_guardrails(self):
        # Create two self-owned tasks in same project with matching-slot deliverables
        t1 = self.svc.apply(
            actor=self.agy_actor, idempotency_key="m-p1",
            operations=[{"op": "executor_promote_session", "title": "主任务 A", "project_id": "proj-wb",
                         "session_id": "ms1", "evidence_type": "explicit_user"}],
        )[0]
        t2 = self.svc.apply(
            actor=self.agy_actor, idempotency_key="m-p2",
            operations=[{"op": "executor_promote_session", "title": "重复草稿 B", "project_id": "proj-wb",
                         "session_id": "ms2", "evidence_type": "explicit_user"}],
        )[0]
        # Submit same-slot deliverable on both
        d_a = self.svc.apply(
            actor=self.agy_actor, idempotency_key="m-da",
            operations=[{"op": "executor_submit_deliverable", "assignment_id": t1["assignment_id"],
                         "title": "后端代码", "artifact_ref": "git:aaa", "artifact_slot": "backend",
                         "kind": "code", "evidence_type": "reported_third_party"}],
        )[0]
        self.svc.apply(
            actor=self.agy_actor, idempotency_key="m-db",
            operations=[{"op": "executor_submit_deliverable", "assignment_id": t2["assignment_id"],
                         "title": "后端代码新版", "artifact_ref": "git:bbb", "artifact_slot": "backend",
                         "kind": "code", "evidence_type": "reported_third_party"}],
        )

        # Merge self-owned duplicate t2 -> t1 succeeds and coalesces deliverable to v2
        mres = self.svc.apply(
            actor=self.agy_actor, idempotency_key="m-do",
            operations=[{"op": "executor_merge_tasks", "source_task_id": t2["task_id"],
                         "target_task_id": t1["task_id"], "reason": "合流重复单",
                         "evidence_type": "reported_third_party"}],
        )[0]
        self.assertTrue(mres["merged"])
        self.assertEqual(len(mres["coalesced_deliverables"]), 1)
        self.assertEqual(mres["coalesced_deliverables"][0]["into_deliverable_id"], d_a["deliverable_id"])
        self.assertEqual(mres["coalesced_deliverables"][0]["new_revision"], 2)

        # Guardrail 1: Cross-project merge is refused
        t_other = self.svc.apply(
            actor=self.agy_actor, idempotency_key="m-p3",
            operations=[{"op": "executor_promote_session", "title": "别的项目单", "project_id": "proj-other",
                         "session_id": "ms3", "evidence_type": "explicit_user"}],
        )[0]
        with self.assertRaises(Forbidden):
            self.svc.apply(
                actor=self.agy_actor, idempotency_key="m-cross",
                operations=[{"op": "executor_merge_tasks", "source_task_id": t_other["task_id"],
                             "target_task_id": t1["task_id"], "evidence_type": "reported_third_party"}],
            )

        # Guardrail 2: Merging another executor's task is refused
        t_codex = self.svc.apply(
            actor=self.codex_actor, idempotency_key="m-pc",
            operations=[{"op": "executor_promote_session", "title": "Codex 名下单", "project_id": "proj-wb",
                         "session_id": "msc", "evidence_type": "explicit_user"}],
        )[0]
        with self.assertRaises(Forbidden):
            self.svc.apply(
                actor=self.agy_actor, idempotency_key="m-steal",
                operations=[{"op": "executor_merge_tasks", "source_task_id": t_codex["task_id"],
                             "target_task_id": t1["task_id"], "evidence_type": "reported_third_party"}],
            )

    def test_interactive_close_blocks_headless_and_allows_owner_reopen(self):
        # 1. Headless run MUST be forbidden
        with self.assertRaises(Forbidden):
            self.svc.apply(
                actor=self.agy_actor, idempotency_key="ic-headless",
                operations=[{
                    "op": "executor_interactive_close",
                    "title": "无头尝试自结案",
                    "done": "完成了某些改动",
                    "summary": "无头跑完了测试",
                    "confirm_evidence": "假装确认",
                    "interactive_channel": True,
                    "is_headless": True,
                    "evidence_type": "explicit_user",
                }],
            )

        # 2. Interactive confirmed close creates timeline DONE record with zero deliverables/notices
        res = self.svc.apply(
            actor=self.agy_actor, idempotency_key="ic-ok",
            operations=[{
                "op": "executor_interactive_close",
                "title": "修复 Statebar 历史假数据并上线",
                "project_id": "proj-wb",
                "done": "已部署 Statebar Phase 1 并清干净 4 个测试 subject。",
                "summary": "1) 备份库 2) 部署新代码 3) 清理假数据并验证健康。",
                "confirm_evidence": "老板在会话中指示先同步部署清理完继续下一批",
                "session_id": "sess-live-1",
                "interactive_channel": True,
                "is_headless": False,
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertEqual(res["state"], "DONE")
        self.assertEqual(res["close_mode"], "interactive_confirmed")
        self.assertTrue(res["no_signoff_card"])
        tid = res["task_id"]

        with closing(sqlite3.connect(self.db)) as c:
            dlv_cnt = c.execute("SELECT COUNT(*) FROM deliverables WHERE task_id=?", (tid,)).fetchone()[0]
            out_cnt = c.execute("SELECT COUNT(*) FROM delivery_outbox WHERE task_id=?", (tid,)).fetchone()[0]
            self.assertEqual(dlv_cnt, 0)
            self.assertEqual(out_cnt, 0)

        # 3. Owner 1-click undo/reopen works cleanly
        reopened = self.svc.apply(
            actor=self.owner_actor, idempotency_key="ic-reopen",
            operations=[{
                "op": "reopen_interactive_close",
                "task_id": tid,
                "to_state": "READY",
                "reason": "再补查一下边界情况",
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertEqual(reopened["state"], "READY")
        self.assertEqual(reopened["close_mode"], "standard")

    def test_http_agent_notes_split_and_claim_prewarm_with_mock_mrmem(self):
        _MockMrMemHandler.added = []
        _MockMrMemHandler.search_queries = []
        _MockMrMemHandler.search_items = [
            {"global_id": "sb-42", "z_score": 4.2, "text": "PowerShell 5.1 禁止用管道传二进制 tar，改用 scp 临时压缩包。"},
        ]
        mrmem_srv = HTTPServer(("127.0.0.1", 0), _MockMrMemHandler)
        mrmem_port = mrmem_srv.server_address[1]
        threading.Thread(target=mrmem_srv.serve_forever, daemon=True).start()
        self.addCleanup(mrmem_srv.server_close)
        self.addCleanup(mrmem_srv.shutdown)

        from workdesk.memory_bridge import MemoryBridge
        app = WorkbenchApp(
            self.db,
            host_token="h" * 32,
            clock=lambda: NOW,
        )
        app.memory_bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{mrmem_port}",
            mrmem_token="mrmem-test-token",
            api_mode="truespan_v41",
            clock=lambda: NOW,
        )
        wb_srv = HTTPServer(("127.0.0.1", 0), make_handler(app))
        wb_port = wb_srv.server_address[1]
        threading.Thread(target=wb_srv.serve_forever, daemon=True).start()
        self.addCleanup(wb_srv.server_close)
        self.addCleanup(wb_srv.shutdown)

        def _call(path: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{wb_port}{path}",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.agy_token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # 1. promote_session_task returns pre-warmed memory_hints from MR-Mem work:*!
        prom = _call("/v1/executor/promote_session_task", {
            "idempotency_key": "http-prm-1",
            "title": "NAS 部署脚本优化",
            "project_id": "proj-wb",
            "session_id": "http-sess-1",
        })
        self.assertTrue(prom["ok"])
        hints = prom["result"]["memory_hints"]
        self.assertEqual(len(hints), 1)
        self.assertIn("PowerShell 5.1", hints[0]["text"])
        # Confirm MR-Mem query targeted work:* scope
        self.assertTrue(_MockMrMemHandler.search_queries[-1]["user_id"].startswith("work:"))

        # 2. interactive_close with agent_notes routes engineering note to MR-Mem work:*, NOT task_events/title!
        ic = _call("/v1/executor/interactive_close", {
            "idempotency_key": "http-ic-1",
            "task_id": prom["result"]["task_id"],
            "done": "已改用 scp 压缩包部署，现网重启通过。",
            "summary": "1) 改写打包脚本 2) 实测部署正常。",
            "confirm_evidence": "老板现场确认部署完成",
            "interactive_channel": True,
            "is_headless": False,
            "agent_notes": "踩坑：Win PS 5.1 的 tar | ssh 会按文本行破坏二进制流，必须落盘 .tar.gz 后 scp。",
        })
        self.assertTrue(ic["ok"])
        self.assertTrue(ic["result"]["agent_notes_memory"]["stored"])
        self.assertEqual(len(_MockMrMemHandler.added), 1)
        self.assertTrue(_MockMrMemHandler.added[0]["user_id"].startswith("work:"))
        self.assertIn("踩坑：Win PS 5.1", _MockMrMemHandler.added[0]["messages"][0]["content"])
        # Confirm agent_notes did NOT leak into human task_events reason
        with closing(sqlite3.connect(self.db)) as c:
            reasons = [r[0] for r in c.execute("SELECT reason FROM task_events WHERE task_id=?", (prom["result"]["task_id"],))]
            self.assertFalse(any("踩坑：Win PS 5.1" in (r or "") for r in reasons))


if __name__ == "__main__":
    unittest.main()
