"""Regression tests for hand-in task state transitions and newest-first done_summary formatting."""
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
from workdesk.dashboard import _bucket, _sentence, _split_progress_blocks, render_dashboard
from workdesk.http_api import WorkbenchApp
from workdesk.policy import set_workspace_policy
from workdesk.profiles import DelegationProfileAdmin
from workdesk.storage import connect, migrate, write_transaction
from workdesk.task_service import (
    DONE_SUMMARY_HISTORY_HEADER,
    DONE_SUMMARY_HISTORY_SEP,
    SqliteTaskService,
    format_done_summary,
    latest_done_summary,
    prepend_done_summary,
    split_done_summary,
)

ROOT = Path(__file__).resolve().parent.parent


def _load_wake_runner():
    mod_path = ROOT / "host" / "coding-progress" / "wake_runner.py"
    host_dir = str(mod_path.parent)
    if host_dir not in sys.path:
        sys.path.insert(0, host_dir)
    spec = importlib.util.spec_from_file_location("wake_runner_test_mod", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class DoneSummaryHelperTests(unittest.TestCase):
    def test_prepend_puts_latest_first_with_single_history_marker(self):
        fail = "【自动执行异常退出】本机 agy 无头进程异常终止（exit=1），已退回待办队列。\n下一步：查看日志后重派。"
        ok = "做了什么：1) 修复状态流转 2) 置顶最新摘要\n完成了什么：全部单测通过。"
        ok2 = "做了什么：补充边界回归测试\n完成了什么：新增 8 条用例全绿。"

        s1 = prepend_done_summary("", fail)
        self.assertEqual(s1, fail)
        self.assertNotIn(DONE_SUMMARY_HISTORY_HEADER, s1)

        s2 = prepend_done_summary(s1, ok)
        self.assertTrue(s2.startswith(ok))
        self.assertEqual(s2.count(DONE_SUMMARY_HISTORY_HEADER), 1)
        self.assertIn(fail, s2)
        self.assertNotIn("【自动执行异常退出】", s2[: len(ok)])

        s3 = prepend_done_summary(s2, ok2)
        self.assertTrue(s3.startswith(ok2))
        self.assertEqual(s3.count(DONE_SUMMARY_HISTORY_HEADER), 1)
        self.assertLess(s3.index(ok), s3.index(fail))

        latest, hist = split_done_summary(s3)
        self.assertEqual(latest, ok2)
        self.assertIn(ok, hist)
        self.assertIn(fail, hist)

    def test_truncation_keeps_latest_intact_and_drops_oldest_history(self):
        latest = "完成了什么：最新交付摘要"
        mid = "中段记录：" + ("M" * 60)
        old = "【自动执行异常退出】" + ("X" * 200)
        out = format_done_summary([latest, mid, old], max_len=len(latest) + len(DONE_SUMMARY_HISTORY_SEP) + len(mid) + 10)
        self.assertTrue(out.startswith(latest))
        self.assertIn(mid, out)
        self.assertNotIn("【自动执行异常退出】", out)
        self.assertLessEqual(len(out), len(latest) + len(DONE_SUMMARY_HISTORY_SEP) + len(mid) + 10)

        # When latest alone fills budget, no orphan history header is appended.
        tight = format_done_summary([latest, old], max_len=len(latest) + 5)
        self.assertEqual(tight, latest)
        self.assertNotIn(DONE_SUMMARY_HISTORY_HEADER, tight)

    def test_legacy_oldest_first_summary_reads_newest_first(self):
        legacy = "【自动执行异常退出】旧报错\n下一步：重派\n\n做了什么：最新成功交付\n完成了什么：已验证通过"
        latest, hist = split_done_summary(legacy)
        self.assertTrue(latest.startswith("做了什么：最新成功交付"))
        self.assertIn("【自动执行异常退出】旧报错", hist)
        self.assertEqual(latest_done_summary(legacy), latest)

        blocks = _split_progress_blocks(legacy)
        self.assertEqual(blocks[0], latest)
        self.assertIn("【自动执行异常退出】旧报错", blocks[1])

    def test_new_format_split_progress_blocks_preserves_multiparagraph_latest(self):
        latest = "第一段摘要\n\n第二段摘要"
        old = "【自动执行异常退出】旧报错"
        combined = prepend_done_summary(old, latest)
        blocks = _split_progress_blocks(combined)
        self.assertEqual(blocks[0], latest)
        self.assertEqual(blocks[1], old)


class HandinStateAndSummaryServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now_dt = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)
        self.now = lambda: self.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now(),))
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','UTC',?)",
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
        self.dev1 = ActorContext("work", "dev1", "editor", "executor")
        self.reviewer = ActorContext("work", "reviewer", "editor", "executor")
        self.svc = SqliteTaskService(self.db, clock=self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def _tick(self, seconds: int = 10):
        self.now_dt += timedelta(seconds=seconds)

    def _create_assigned(self, title: str, *, key: str, step_kind: str = "deliverable", state: str = "READY") -> tuple[str, str]:
        res = self.svc.apply(
            actor=self.owner,
            idempotency_key=f"create-{key}",
            operations=[
                {"op": "create_task", "ref": "t", "title": title, "state": state,
                 "step_kind": step_kind, "evidence_type": "explicit_user"},
                {"op": "assign_responsibility", "task_id": "$t", "executor_id": "dev1",
                 "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
                 "source_ref": f"owner-web:assign:{key}", "reason": "assign task for test",
                 "evidence_type": "explicit_user"},
            ],
        )
        return res[0]["task_id"], res[1]["wake_event_id"]

    def test_report_final_transitions_deliverable_task_to_waiting_not_ready(self):
        tid, aid = self._create_assigned("修复状态流转", key="f1")
        self.svc.apply(actor=self.dev1, idempotency_key="c1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "DOING")

        self.svc.apply(actor=self.dev1, idempotency_key="r1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "report",
             "text": "做了什么：完成修复\n完成了什么：验证通过", "final": True,
             "evidence_type": "reported_third_party"},
        ])
        view = self.svc.read(actor=self.owner, task_id=tid)
        self.assertEqual(view["task"]["state"], "WAITING")

        ov = self.svc.overview(actor=self.owner, limit=50)
        self.assertIn(tid, [t["id"] for t in ov["waiting"]])
        self.assertNotIn(tid, [t["id"] for t in ov["ready"]])

        # Timeline sentence & bucket classify WAITING hand-in as result.
        st = {"kind": "state_changed", "to_state": "WAITING", "reason": "Agent 已完成汇报，待主人验收"}
        self.assertEqual(_sentence(st, {}), "Agent 说做完了，等你验收")
        self.assertEqual(_bucket(st, ""), "result")

    def test_submit_deliverable_on_unclaimed_ready_task_moves_to_waiting(self):
        tid, aid = self._create_assigned("直接交交付物", key="sub-ready")
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "READY")
        self.svc.apply(actor=self.dev1, idempotency_key="sr1", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid,
             "title": "补丁包", "artifact_ref": "git:repo@abc123", "kind": "general",
             "evidence_type": "reported_third_party"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "WAITING")

    def test_report_final_on_ready_unknown_wake_moves_to_waiting(self):
        tid, aid = self._create_assigned("异常后补交单", key="unk-fin")
        self.svc.apply(actor=self.dev1, idempotency_key="cu1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
        ])
        self._tick()
        self.svc.apply(actor=self.dev1, idempotency_key="fu1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "report",
             "text": "【自动执行异常退出】进程退出", "final": False, "failed": True,
             "evidence_type": "reported_third_party"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "READY")
        self._tick()
        self.svc.apply(actor=self.dev1, idempotency_key="finu1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "report",
             "text": "做了什么：补齐验收\n完成了什么：全部通过", "final": True,
             "evidence_type": "reported_third_party"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "WAITING")

    def test_solo_internal_step_without_deliverable_auto_closes_to_done(self):
        set_workspace_policy(self.db, "work", governance_mode="solo")
        tid, aid = self._create_assigned("同步本地配置", key="sync", step_kind="internal_step")
        self.svc.apply(actor=self.dev1, idempotency_key="cs1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
            {"op": "executor_receipt", "assignment_id": aid, "action": "report",
             "text": "已同步完成并核验一致", "final": True, "evidence_type": "reported_third_party"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "DONE")

    def test_auto_rework_moves_waiting_back_to_ready_and_reclaim_to_doing(self):
        tid, aid = self._create_assigned("自动打回返工流转", key="rw1")
        self.svc.apply(actor=self.dev1, idempotency_key="crw1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
        ])
        sub = self.svc.apply(actor=self.dev1, idempotency_key="srw1", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid,
             "title": "PR v1", "artifact_ref": "git:repo@111", "kind": "code",
             "evidence_type": "reported_third_party"},
        ])[0]
        # Still DOING while holding lease before report(final=True)
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "DOING")

        self.svc.apply(actor=self.dev1, idempotency_key="frw1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "report",
             "text": "已提交 v1", "final": True, "evidence_type": "reported_third_party"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "WAITING")

        rev_aid = sub["review_wake_event_id"]
        self.svc.apply(actor=self.reviewer, idempotency_key="rev-claim", operations=[
            {"op": "executor_receipt", "assignment_id": rev_aid, "action": "claim", "evidence_type": "system"},
            {"op": "executor_submit_review", "assignment_id": rev_aid, "verdict": "failed",
             "summary": "缺少边界校验", "checks": [{"item": "edge", "result": "fail"}],
             "issues": [{"severity": "high", "title": "边界未处理", "detail": "补齐"}],
             "evidence_type": "reported_third_party"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "READY")

        # Claiming the rework wake transitions READY -> DOING again.
        rework_job, = executors.inbox(self.db, self.dev1, now=self.now())["assignments"]
        self.svc.apply(actor=self.dev1, idempotency_key="crw2", operations=[
            {"op": "executor_receipt", "assignment_id": rework_job["assignment_id"],
             "action": "claim", "evidence_type": "system"},
        ])
        self.assertEqual(self.svc.read(actor=self.owner, task_id=tid)["task"]["state"], "DOING")

    def test_fail_then_retry_success_puts_latest_delivery_at_top_and_in_views(self):
        tid, aid = self._create_assigned("先失败后成功交付", key="fs1")
        fail_text = (
            "【自动执行异常退出】本机 agy 无头进程异常终止（exit=1），已退回待办队列。\n"
            "下一步：查看本机日志确认原因后重派，或直接人工处理。\n"
            "技术参考：stale-error-line"
        )
        ok_text = (
            "做了什么：1) 修复交单状态流转 2) 修复摘要置顶\n"
            "完成了什么：所有回归测试通过，交付物已提交。\n"
            "下一步：请主人验收。"
        )
        self.svc.apply(actor=self.dev1, idempotency_key="cfs1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
        ])
        self._tick()
        self.svc.apply(actor=self.dev1, idempotency_key="ffs1", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "report",
             "text": fail_text, "final": False, "failed": True,
             "evidence_type": "reported_third_party"},
        ])
        self._tick()
        # Re-dispatch and succeed
        res = self.svc.apply(actor=self.owner, idempotency_key="reassign-fs1", operations=[
            {"op": "assign_responsibility", "task_id": tid, "executor_id": "dev1",
             "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
             "source_ref": "owner-web:reassign:fs1", "reason": "retry after failure",
             "expected_version": self.svc.read(actor=self.owner, task_id=tid)["task"]["version"],
             "evidence_type": "explicit_user"},
        ])
        aid2 = res[0]["wake_event_id"]
        self._tick()
        self.svc.apply(actor=self.dev1, idempotency_key="cfs2", operations=[
            {"op": "executor_receipt", "assignment_id": aid2, "action": "claim", "evidence_type": "system"},
            {"op": "executor_receipt", "assignment_id": aid2, "action": "report",
             "text": ok_text, "final": True, "evidence_type": "reported_third_party"},
        ])

        task = self.svc.read(actor=self.owner, task_id=tid)["task"]
        self.assertEqual(task["state"], "WAITING")
        self.assertTrue(task["done_summary"].startswith("做了什么：1) 修复交单状态流转"))
        self.assertNotIn("【自动执行异常退出】", task["done_summary"][: len(ok_text)])
        self.assertIn("【自动执行异常退出】", task["done_summary"])
        self.assertEqual(task["latest_summary"], ok_text)
        self.assertIn("【自动执行异常退出】", task["history_log"])

        # Rebuilding via revise_event preserves newest-first order.
        prog_events = [e for e in self.svc.read(actor=self.owner, task_id=tid)["events"] if e["kind"] == "progress"]
        self.svc.apply(actor=self.owner, idempotency_key="rev-ok", operations=[
            {"op": "revise_event", "event_id": prog_events[-1]["id"],
             "text": "做了什么：修订后成功交付", "reason": "润色", "evidence_type": "explicit_user"},
        ])
        rebuilt = self.svc.read(actor=self.owner, task_id=tid)["task"]
        self.assertTrue(rebuilt["done_summary"].startswith("做了什么：修订后成功交付"))
        self.assertEqual(rebuilt["latest_summary"], "做了什么：修订后成功交付")
        self.assertIn("【自动执行异常退出】", rebuilt["history_log"])

        # Overview + mobile_today last_note + dashboard next_item show latest, not stale error.
        owner_tid = self.svc.apply(actor=self.owner, idempotency_key="own-t", operations=[
            {"op": "create_task", "title": "主人自建单", "state": "READY", "evidence_type": "explicit_user"},
        ])[0]["task_id"]
        self._tick()
        self.svc.apply(actor=self.owner, idempotency_key="op1", operations=[
            {"op": "append_progress", "task_id": owner_tid, "expected_version": 1,
             "text": fail_text, "evidence_type": "explicit_user"},
        ])
        self._tick()
        self.svc.apply(actor=self.owner, idempotency_key="op2", operations=[
            {"op": "append_progress", "task_id": owner_tid, "expected_version": 2,
             "text": "最新进展首行\n补充细节行", "evidence_type": "explicit_user"},
        ])
        html = render_dashboard(self.svc, self.owner, self.db, self.now())
        self.assertIn("上次记下：最新进展首行", html)
        self.assertNotIn("上次记下：技术参考：stale-error-line", html)

        app = WorkbenchApp(
            self.db,
            host_token="H" * 32,
            dashboard_token="D" * 32,
            owner_token="O" * 32,
            dashboard_workspace="work",
            dashboard_principal="owner",
            clock=self.now,
        )
        today = app.mobile_today()
        card = next(c for c in today["next_items"] if c["id"] == owner_tid)
        self.assertEqual(card["last_note"], "最新进展首行")

        # Delegated child result in build_dev_resume_payload puts latest summary first.
        with closing(connect(self.db)) as conn:
            child_tid = self.svc.apply(actor=self.owner, idempotency_key="child-p", operations=[
                {"op": "create_task", "title": "父单", "state": "READY", "evidence_type": "explicit_user"},
            ])[0]["task_id"]
        with write_transaction(self.db) as conn:
            conn.execute(
                """INSERT INTO dependencies(id,workspace_id,task_id,kind,awaited_outcome,
                     responsible_principal_id,related_task_id,holder_name,status,created_at)
                   VALUES('dep-c','work',?,'prerequisite_task','wait','dev1',?,'Dev 1','resolved',?)""",
                (child_tid, tid, self.now()),
            )
        with closing(connect(self.db)) as conn:
            _, rctx = executors.build_dev_resume_payload(conn, "work", child_tid)
        assert rctx is not None
        self.assertTrue(rctx["delegated_results"][0]["result"].startswith("做了什么：修订后成功交付"))

    def test_wake_runner_prompt_reads_head_for_newest_first_done_summary(self):
        wr = _load_wake_runner()
        latest = "做了什么：最新成功结果"
        old = "【自动执行异常退出】" + ("Z" * 1500)
        ds = prepend_done_summary(old, latest)
        prompt = wr.build_prompt(
            "agy",
            {
                "assignment_id": "wake-1",
                "task_id": "task-1",
                "title": "测试任务",
                "done_summary": ds,
            },
            {"roots": ["C:/projects"]},
        )
        self.assertIn(latest, prompt)


if __name__ == "__main__":
    unittest.main()
