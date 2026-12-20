"""End-to-end regression tests for timeline milestone hand-in (`keep_open` / `keep_ready`) and `next_action` sync."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.http_api import WorkbenchApp
from workdesk.outbox_dispatcher import build_telegram_reply_markup
from workdesk.policy import set_workspace_policy
from workdesk.profiles import DelegationProfileAdmin
from workdesk.storage import connect, migrate, write_transaction
from workdesk.task_service import SqliteTaskService

ROOT = Path(__file__).resolve().parent.parent


def _load_bridge():
    mod_path = ROOT / "host" / "coding-progress" / "bridge.py"
    host_dir = str(mod_path.parent)
    if host_dir not in sys.path:
        sys.path.insert(0, host_dir)
    spec = importlib.util.spec_from_file_location("bridge_milestone_test_mod", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class MilestoneHandinKeepReadyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now_dt = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
        self.now = lambda: self.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now(),))
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','Asia/Shanghai',?)",
                (self.now(),),
            )
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
        self.owner = ActorContext("work", "owner", "owner", "owner")
        executors.register(self.db, "work", "dev1", "Dev 1", "A" * 40)
        executors.register(self.db, "work", "reviewer", "Reviewer", "R" * 40)
        DelegationProfileAdmin(self.db, clock=self.now).publish(
            owner=self.owner,
            work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_bounded",
            allowed_actions=[],
        )
        set_workspace_policy(
            self.db,
            "work",
            governance_mode="solo",
            review_policy={"enabled": True, "auto_review_kinds": ["deploy", "code"], "require_evidence_on_deep_pass": False},
        )
        self.dev1 = ActorContext("work", "dev1", "editor", "executor")
        self.reviewer = ActorContext("work", "reviewer", "editor", "executor")
        self.svc = SqliteTaskService(self.db, clock=self.now)
        self.app = WorkbenchApp(
            self.db,
            host_token="test-host-token-123456",
            dashboard_token="test-dash-token-123456",
            dashboard_workspace="work",
            dashboard_principal="owner",
            owner_token="test-owner-token-1234567890",
            clock=self.now,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _tick(self, seconds: int = 10):
        self.now_dt += timedelta(seconds=seconds)

    def _promote_task(self, title: str, session_id: str) -> tuple[str, str]:
        res = self.svc.apply(
            actor=self.dev1,
            idempotency_key=f"prom-{session_id}",
            operations=[{
                "op": "executor_promote_session",
                "title": title,
                "goal": "长线迭代任务",
                "session_id": session_id,
                "reason": "升格建单",
                "evidence_type": "explicit_user",
            }],
        )[0]
        return res["task_id"], res["assignment_id"]

    def test_milestone_handin_keeps_ready_updates_next_action_and_mobile_confirm_does_not_close(self):
        tid, aid = self._promote_task("健康检视台一体化重构", "sess-m1")

        # 1) Submit milestone deliverable with keep_open=True and next_action
        next_dir = "下一步：结合手机端实机反馈，对健康检视台前端交互做二次重构"
        sub = self.svc.apply(
            actor=self.dev1,
            idempotency_key="sub-m1",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": aid,
                "title": "后端隔离与中枢 App v1.5.17 阶段交付",
                "artifact_ref": "repo@abc123",
                "kind": "deploy",
                "keep_open": True,
                "next_action": next_dir,
                "boss_why": "统一健康入口并保障家庭隐私隔离",
                "boss_what": "完成后端隔离上线并无线安装新版中枢 App",
                "boss_verify": "打开中枢 App 健康检视台核对四栏与切换成员",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        did = sub["deliverable_id"]
        self.assertTrue(sub["keep_open"])

        # Task stays READY immediately and next_action is updated
        t_after_sub = self.svc.read(actor=self.owner, task_id=tid)["task"]
        self.assertEqual(t_after_sub["state"], "READY")
        self.assertEqual(t_after_sub["next_action"], next_dir)

        # 2) Final report with keep_ready=True pauses agent responsibility -> enters next_for_owner & mobile_today
        next_dir_v2 = "下一步：健康检视台前端交互与移动端录入动线二次重构"
        self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-m1",
            operations=[{
                "op": "executor_receipt",
                "assignment_id": aid,
                "action": "report",
                "text": f"做了什么：阶段上线完成\n完成了什么：验证全通\n下一步：{next_dir_v2}",
                "next_action": next_dir_v2,
                "keep_ready": True,
                "final": True,
                "evidence_type": "reported_third_party",
            }],
        )

        ov = self.svc.overview(actor=self.owner, limit=50)
        self.assertIn(tid, [t["id"] for t in ov["ready"]])
        self.assertIn(tid, [t["id"] for t in ov["next_for_owner"]])
        self.assertNotIn(tid, [t["id"] for t in ov["waiting"]])
        dlv_pending = [d for d in ov["deliverables_pending"] if d["id"] == did]
        self.assertEqual(len(dlv_pending), 1)
        self.assertEqual(dlv_pending[0]["keep_open"], 1)

        mob = self.app.mobile_today()
        mob_next = [x for x in mob["next_items"] if x["id"] == tid]
        self.assertEqual(len(mob_next), 1)
        self.assertEqual(mob_next[0]["next_action"], next_dir_v2)
        mob_dlv = [x for x in mob["pending_deliverables"] if x["id"] == did]
        self.assertEqual(len(mob_dlv), 1)
        self.assertTrue(mob_dlv[0]["keep_open"])

        # 3) Reviewer approves -> Telegram button reads 签收本阶段（保留待办）
        rev_aid = sub["review_wake_event_id"]
        self.svc.apply(actor=self.reviewer, idempotency_key="rc-m1", operations=[
            {"op": "executor_receipt", "assignment_id": rev_aid, "action": "claim", "evidence_type": "system"},
        ])
        self.svc.apply(actor=self.reviewer, idempotency_key="rs-m1", operations=[{
            "op": "executor_submit_review",
            "assignment_id": rev_aid,
            "verdict": "passed",
            "summary": "已核验阶段产物与隔离矩阵通过",
            "evidence_type": "reported_third_party",
        }])
        markup = build_telegram_reply_markup(
            {"deliverable_id": did, "task_id": tid, "verdict": "passed", "one_click_accept": True, "keep_open": True}
        )
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "签收本阶段（保留待办）")

        # 4) Unmodified Android App calls confirm_deliverable_close -> deliverable ACCEPTED, task STAYS READY (not DONE!)
        conf = self.app.mobile_action({"action": "confirm_deliverable_close", "deliverable_id": did})
        self.assertFalse(conf["closed"])
        self.assertTrue(conf["kept_ready"])
        self.assertEqual(conf["task_state"], "READY")

        view_after = self.svc.read(actor=self.owner, task_id=tid)
        self.assertEqual(view_after["task"]["state"], "READY")
        self.assertEqual(view_after["task"]["next_action"], next_dir_v2)
        self.assertEqual(view_after["deliverables"][0]["status"], "ACCEPTED")
        # Still visible in mobile_today next_items as 待办!
        self.assertIn(tid, [x["id"] for x in conf["today"]["next_items"]])

        # 5) Next phase: attaching onto the same timeline task reactivates paused responsibility without PK collision
        self._tick(60)
        reatt = self.svc.apply(
            actor=self.dev1,
            idempotency_key="reatt-m1",
            operations=[{
                "op": "executor_promote_session",
                "attach_task_id": tid,
                "session_id": "sess-m2",
                "reason": "启动下一阶段：前端交互二次重构",
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertEqual(reatt["task_id"], tid)
        self.assertTrue(reatt["attached"])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "DOING")

    def test_report_keep_ready_upgrades_prior_open_deliverable_and_direct_mobile_signoff_keeps_ready(self):
        # Simulates the exact recovery flow: deliverable was submitted earlier without keep_open,
        # then agent attaches and calls report_progress(final=True, keep_ready=True, next_step=...).
        tid, aid = self._promote_task("先交单后标阶段保留", "sess-m-upg")
        sub = self.svc.apply(
            actor=self.dev1,
            idempotency_key="sub-upg",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": aid,
                "title": "第一阶段交付",
                "artifact_ref": "repo@v1",
                "kind": "general",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        did = sub["deliverable_id"]
        self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-upg",
            operations=[{
                "op": "executor_receipt",
                "assignment_id": aid,
                "action": "report",
                "text": "做了什么：阶段一上线\n下一步：阶段二优化交互",
                "keep_ready": True,
                "final": True,
                "evidence_type": "reported_third_party",
            }],
        )
        # Fallback text parser synced next_action, and keep_open upgraded to 1
        t = self.svc.read(actor=self.owner, task_id=tid)["task"]
        self.assertEqual(t["state"], "READY")
        self.assertEqual(t["next_action"], "阶段二优化交互")

        # Direct mobile sign-off (unreviewed deliverable, Branch B) keeps READY!
        conf = self.app.mobile_action({"action": "confirm_deliverable_close", "deliverable_id": did})
        self.assertFalse(conf["closed"])
        self.assertTrue(conf["kept_ready"])
        self.assertEqual(conf["task_state"], "READY")
        self.assertIn(tid, [x["id"] for x in conf["today"]["next_items"]])

    def test_paused_milestone_task_reactivates_executor_on_rework(self):
        tid, aid = self._promote_task("阶段交付返工唤醒", "sess-m-rw")
        sub = self.svc.apply(
            actor=self.dev1,
            idempotency_key="sub-rw",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": aid,
                "title": "阶段产物",
                "artifact_ref": "repo@rw1",
                "kind": "deploy",
                "keep_open": True,
                "next_action": "下一步：待阶段二",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        did = sub["deliverable_id"]
        self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-rw",
            operations=[{
                "op": "executor_receipt",
                "assignment_id": aid,
                "action": "report",
                "text": "做了什么：完成阶段一\n下一步：阶段二",
                "keep_ready": True,
                "final": True,
                "evidence_type": "reported_third_party",
            }],
        )
        # Confirm responsibility is paused
        with closing(connect(self.db)) as c:
            st_before = c.execute(
                "SELECT status FROM task_responsibilities WHERE workspace_id='work' AND task_id=?", (tid,)
            ).fetchone()["status"]
        self.assertEqual(st_before, "paused")

        # Reviewer fails -> must reactivate dev1 and enqueue rework wake!
        rev_aid = sub["review_wake_event_id"]
        self.svc.apply(actor=self.reviewer, idempotency_key="rc-rw", operations=[
            {"op": "executor_receipt", "assignment_id": rev_aid, "action": "claim", "evidence_type": "system"},
        ])
        rev_res = self.svc.apply(actor=self.reviewer, idempotency_key="rs-rw", operations=[{
            "op": "executor_submit_review",
            "assignment_id": rev_aid,
            "verdict": "failed",
            "summary": "缺少边界校验",
            "issues": [{"severity": "high", "title": "边界测试未覆盖"}],
            "evidence_type": "reported_third_party",
        }])[0]
        self.assertTrue(rev_res["rework_wake_event_id"])
        with closing(connect(self.db)) as c:
            st_after = c.execute(
                "SELECT status FROM task_responsibilities WHERE workspace_id='work' AND task_id=?", (tid,)
            ).fetchone()["status"]
        self.assertEqual(st_after, "active")

    def test_bulk_deliverables_respects_keep_open(self):
        tid, aid = self._promote_task("批量签收不误结案", "sess-m-bulk")
        sub = self.svc.apply(
            actor=self.dev1,
            idempotency_key="sub-bulk",
            operations=[{
                "op": "executor_submit_deliverable",
                "assignment_id": aid,
                "title": "阶段一",
                "artifact_ref": "repo@b1",
                "keep_open": True,
                "next_action": "阶段二继续",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        did = sub["deliverable_id"]
        self.svc.apply(
            actor=self.dev1,
            idempotency_key="rep-bulk",
            operations=[{
                "op": "executor_receipt",
                "assignment_id": aid,
                "action": "report",
                "text": "阶段一完成",
                "next_action": "阶段二继续",
                "keep_ready": True,
                "final": True,
                "evidence_type": "reported_third_party",
            }],
        )
        self.app.owner_form({
            "action": "bulk_deliverables",
            "nonce": "bulk-1",
            "bulk_mode": "accept_done",
            "__multi__": {"deliverable_ids": [did]},
        })
        view = self.svc.read(actor=self.owner, task_id=tid)
        self.assertEqual(view["deliverables"][0]["status"], "ACCEPTED")
        self.assertEqual(view["task"]["state"], "READY")

    def test_bridge_outbox_forwards_next_action_and_keep_ready(self):
        bridge = _load_bridge()
        outbox_path = Path(self.tmp.name) / "outbox.sqlite"
        sent_calls = []

        def fake_call(cfg, agent, action, payload):
            if action == "inbox":
                return {"assignments": [{"assignment_id": "wake-1", "status": "leased"}]}
            sent_calls.append((agent, action, payload))
            return {"assignment_id": payload["assignment_id"], "event_id": "evt-1"}

        with bridge.database(outbox_path) as db:
            db.execute(
                "INSERT INTO outbox(id,agent,session,assignment,body,final,next_action,keep_ready) VALUES(?,?,?,?,?,?,?,?)",
                ("id1", "agy", "s1", "wake-1", "做了什么：阶段一", 1, "下一步：重做交互", 1),
            )
            res = bridge.flush(db, {"principals": {"agy": "agy"}, "assignments": {}}, call=fake_call)
        self.assertEqual(res, {"sent": 1, "errors": {}})
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][2]["next_action"], "下一步：重做交互")
        self.assertTrue(sent_calls[0][2]["keep_ready"])


if __name__ == "__main__":
    unittest.main()
