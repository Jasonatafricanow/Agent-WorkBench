"""Tests for interactive promote_session_task (session -> standalone business task + child linking + hand-in)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.errors import InvalidOperation
from workdesk.executors import register

NOW = "2026-12-16T02:00:00Z"


class PromoteSessionTaskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "wb.sqlite"
        init_database(self.db)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [("owner", "Owner", "human", NOW), ("agy", "Antigravity (agy)", "agent", NOW)],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                [("owner", "owner"), ("agy", "editor")],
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
            # Seed a completed verification subtask (e.g. Workstation subtask)
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('task-sub1','ws','owner','Workstation 实测验证子单','DONE',2,1,?,?)""",
                (NOW, NOW),
            )
        register(self.db, "ws", "agy", "Antigravity (agy)", "agy_tok_" + "x" * 32)
        self.svc = SqliteTaskService(self.db, clock=lambda: NOW)
        self.exec_actor = ActorContext("ws", "agy", "editor", "executor")

    def test_promote_creates_leased_business_task_links_child_and_allows_deliverable(self):
        res1 = self.svc.apply(
            actor=self.exec_actor,
            idempotency_key="prm-1",
            operations=[{
                "op": "executor_promote_session",
                "title": "新增受控交互接手能力并完成实测",
                "goal": "解决交互会话结束后无法直接交单的问题",
                "session_id": "sess-abc-123",
                "child_task_ids": ["task-sub1"],
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["reused"])
        tid = res1["task_id"]
        aid = res1["assignment_id"]
        self.assertEqual(len(res1["linked_children"]), 1)
        self.assertEqual(res1["linked_children"][0]["task_id"], "task-sub1")

        # Repeated call for same session_id MUST reuse the exact same task & assignment
        res2 = self.svc.apply(
            actor=self.exec_actor,
            idempotency_key="prm-2",
            operations=[{
                "op": "executor_promote_session",
                "title": "新增受控交互接手能力并完成实测",
                "session_id": "sess-abc-123",
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertTrue(res2["reused"])
        self.assertEqual(res2["task_id"], tid)
        self.assertEqual(res2["assignment_id"], aid)

        # Immediately submit a real deliverable on the promoted assignment (zero owner intervention!)
        dlv = self.svc.apply(
            actor=self.exec_actor,
            idempotency_key="dlv-1",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": aid,
                "title": "受控交互接手与会话升格交付",
                "artifact_ref": "git:9cbcf95",
                "boss_why": "解决聊天做完活还要老板手动建单的痛点",
                "boss_what": "新增会话升格成单与子单挂载能力",
                "boss_blocker": "",
                "boss_verify": "在会话里说交单即可自动出验收卡片",
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertEqual(dlv["task_id"], tid)

        # Dependency row exists and is resolved because task-sub1 is DONE
        with closing(sqlite3.connect(self.db)) as c:
            dep = c.execute(
                "SELECT status, related_task_id FROM dependencies WHERE workspace_id='ws' AND task_id=?",
                (tid,),
            ).fetchone()
            self.assertIsNotNone(dep)
            self.assertEqual(dep[0], "resolved")
            self.assertEqual(dep[1], "task-sub1")

    def test_rejects_standing_card_title_mimicry(self):
        with self.assertRaises(InvalidOperation):
            self.svc.apply(
                actor=self.exec_actor,
                idempotency_key="prm-bad",
                operations=[{
                    "op": "executor_promote_session",
                    "title": "Laptop 开发进度",
                    "session_id": "sess-bad",
                    "evidence_type": "explicit_user",
                }],
            )


if __name__ == "__main__":
    unittest.main()
