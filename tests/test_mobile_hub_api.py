"""Tests for WorkBench mobile hub API (/api/mobile/today, /api/mobile/hub, and extended mobile_action)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workdesk import ActorContext, init_database
from workdesk.errors import InvalidOperation
from workdesk.http_api import WorkbenchApp

NOW = "2026-12-16T01:00:00Z"


class MobileHubApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "wb.sqlite"
        init_database(self.db)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [("owner", "Owner", "human", NOW), ("agy", "Antigravity", "agent", NOW), ("reviewer", "Auto-Reviewer", "agent", NOW)],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                [("owner", "owner"), ("agy", "editor"), ("reviewer", "editor")],
            )
        from workdesk.executors import register
        register(self.db, "ws", "reviewer", "Auto-Reviewer", "rev_token_" + "x" * 32)
        self.app = WorkbenchApp(
            self.db,
            host_token="test-host-token-123456",
            dashboard_token="test-dash-token-123456",
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token="test-owner-token-1234567890",
            clock=lambda: NOW,
        )

    def _seed_deliverable(self, task_id: str, dlv_id: str, title: str, why: str = "背景原因", what: str = "具体做了啥", verify: str = "实测动作"):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES(?,'ws','owner',?,'DOING',1,1,?,?)""",
                (task_id, title, NOW, NOW),
            )
            c.execute(
                """INSERT INTO deliverables(
                     id,workspace_id,task_id,title,artifact_ref,status,revision,kind,review_status,
                     boss_why,boss_what,boss_blocker,boss_verify,created_at,updated_at)
                   VALUES(?,'ws',?,?,'https://example.com/demo | commit:abc','SUBMITTED',1,'code','conditional',
                          ?,?,'',?,?,?)""",
                (dlv_id, task_id, f"{title} 交付", why, what, verify, NOW, NOW),
            )

    def test_mobile_today_includes_boss_briefs_and_actions(self):
        self._seed_deliverable("t-1", "d-1", "任务一")
        self._seed_deliverable("t-2", "d-2", "任务二")
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO human_action_requests(
                     id,workspace_id,task_id,requested_by_principal_id,assignee_principal_id,
                     request_kind,title,request_json,urgency,status,created_at,updated_at)
                   VALUES('hum-1','ws','t-1','agy','owner','decision','请确认端口','{"question":"是否停掉3457？"}','notify','pending',?,?)""",
                (NOW, NOW),
            )

        snap = self.app.mobile_today()
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["counts"]["pending_deliverables"], 2)
        self.assertEqual(snap["counts"]["pending_human_actions"], 1)
        self.assertEqual(len(snap["pending_deliverables"]), 2)
        d1 = next(d for d in snap["pending_deliverables"] if d["id"] == "d-1")
        self.assertEqual(d1["boss_why"], "背景原因")
        self.assertEqual(d1["boss_what"], "具体做了啥")
        self.assertEqual(d1["boss_blocker"], "")
        self.assertEqual(d1["boss_verify"], "实测动作")
        self.assertEqual(d1["artifact_url"], "https://example.com/demo")
        self.assertEqual(snap["pending_human_actions"][0]["id"], "hum-1")
        self.assertEqual(snap["pending_human_actions"][0]["question"], "是否停掉3457？")

        # Supersede t-1 without waking agent
        res_sup = self.app.mobile_action({"action": "supersede_task", "task_id": "t-1", "reason": "已有新版替代"})
        self.assertTrue(res_sup["ok"])
        self.assertEqual(res_sup["today"]["counts"]["pending_deliverables"], 1)

        # Bulk accept d-2
        res_bulk = self.app.mobile_action({
            "action": "bulk_deliverables",
            "deliverable_ids": ["d-2"],
            "bulk_mode": "accept_done",
        })
        self.assertTrue(res_bulk["ok"])
        self.assertEqual(res_bulk["today"]["counts"]["pending_deliverables"], 0)

        # Empty selection guard
        with self.assertRaises(InvalidOperation):
            self.app.mobile_action({"action": "bulk_deliverables", "deliverable_ids": []})

    def test_mobile_merge_and_triage_actions(self):
        self._seed_deliverable("t-old", "d-old", "旧单")
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-main','ws','owner','主线单','DONE',1,1,?,?)""",
                (NOW, NOW),
            )
        res = self.app.mobile_action({
            "action": "merge_tasks",
            "task_id": "t-old",
            "target_task_id": "t-main",
            "reason": "合流归档",
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["today"]["counts"]["pending_deliverables"], 0)

        # Request triage -> pending -> dismiss
        self._seed_deliverable("t-3", "d-3", "待体检单")
        t_req = self.app.mobile_action({"action": "request_triage"})
        self.assertTrue(t_req["ok"])
        triage = t_req["today"]["triage"]
        self.assertIsNotNone(triage)
        self.assertEqual(triage["status"], "pending")

        t_dis = self.app.mobile_action({"action": "dismiss_triage", "report_id": triage["id"]})
        self.assertTrue(t_dis["ok"])
        self.assertIsNone(t_dis["today"]["triage"])


        # Owner direct confirm_deliverable_close MUST succeed on conditional / unreviewed deliverables
        self._seed_deliverable("t-cond", "d-cond", "有条件通过单")
        res_conf = self.app.mobile_action({"action": "confirm_deliverable_close", "deliverable_id": "d-cond"})
        self.assertTrue(res_conf["ok"])
        self.assertTrue(res_conf["closed"])
        self.assertEqual(res_conf["task_state"], "DONE")

        # Architecture snapshot returns 5 loop stages, devices, reviewer info
        arch = self.app.mobile_architecture()
        self.assertTrue(arch["ok"])
        self.assertEqual(len(arch["loop_stages"]), 5)
        self.assertIn("reviewer", arch)
        self.assertIn("devices", arch)


if __name__ == "__main__":
    unittest.main()
