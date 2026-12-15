"""Tests for boss-first WorkBench Web UI homepage layout, clickable stats, and unknown_outcomes hygiene."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.dashboard import render_dashboard
from workdesk.http_api import WorkbenchApp


NOW = "2026-12-15T12:00:00Z"


class BossHomepageUxTest(unittest.TestCase):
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
        self.svc = SqliteTaskService(self.db, clock=lambda: NOW)
        self.actor = ActorContext("ws", "owner", "owner", "cli")

    def test_boss_review_section_is_above_focus_and_unknown_and_stats_are_clickable(self):
        import re
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,goal,done_summary,state,priority,version,created_at,updated_at)
                   VALUES('t-cond','ws','owner','上线 MCP 徽章与上架','让公开 MCP 仓库能被官方目录和评级平台搜到',
                          '做了什么：已把四个公开仓库上架到官方目录并补齐开源协议与安全补丁（dlv-e2a1ffc0c42e49d1846c0509b040508c，git:0116636..b6f9df9，/srv/example/xiyue-home/pi/service/nano-banana-image.mjs）',
                          'DOING',1,1,?,?)""",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-next','ws','owner','整理下周计划','READY',2,1,?,?)""",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,status,revision,kind,review_status,created_at,updated_at)
                   VALUES('dlv-cond','ws','t-cond','4 个 MCP 仓库上架 (v1)','NAS nas.local:/srv/example/xiyue-home/pi/service/nano-banana-image.mjs | https://registry.example/mcp','SUBMITTED',1,'code','conditional',?,?)""",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                   VALUES('wake-u1','ws','t-cond','workbench.assignment','ev-u1','responsibility_changed','s','unknown',?,?)""",
                (NOW, NOW),
            )

        html = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        # 1. Top stat cards are clickable anchors
        self.assertIn("href='#sec-review'", html)
        self.assertIn("href='#sec-action'", html)
        self.assertIn("href='#sec-unknown'", html)
        # 2. Conditional deliverable appears BEFORE focus/next and BEFORE unknown_outcomes
        pos_review = html.index("交付物待验收")
        pos_next = html.index("接下来")
        pos_unknown = html.index("结果不明、需要核对")
        self.assertLess(pos_review, pos_next)
        self.assertLess(pos_next, pos_unknown)
        # 3. Un-briefed legacy card does NOT run fragile regex scraping; shows clean status + actions without path/hash clutter
        sec_start = html.index("id='sec-review-pending'")
        sec_end = html.index("</section>", sec_start)
        rev_html = html[sec_start:sec_end]
        self.assertIn("拍板签收并结案", rev_html)
        self.assertIn("打回返工", rev_html)
        self.assertIn("看详情", rev_html)
        self.assertIn("简报状态", rev_html)
        self.assertIn("打开线上链接", rev_html)
        self.assertNotIn("/srv/example/", rev_html)
        self.assertNotIn("0116636", rev_html)
        self.assertNotIn("dlv-e2a1ffc", rev_html)
        self.assertNotIn("最终交付任务", rev_html)
        # 4. Zero emoji in review badges/buttons
        for em in ("✅", "🔍", "🟡", "❌", "🔄", "📦", "⚙️"):
            self.assertNotIn(em, html)

    def test_unknown_outcomes_filters_done_standing_superseded_and_shows_rich_context(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            # Active business task with real unknown wake + delivery
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-live','ws','owner','修复溪月超时回路','DOING',1,1,?,?)""",
                (NOW, NOW),
            )
            # Already DONE task (should be auto-filtered out)
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-done','ws','owner','旧已完成任务','DONE',2,1,?,?)""",
                (NOW, NOW),
            )
            # Standing device progress card (should be auto-filtered out)
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-stand','ws','owner','Antigravity (agy) · ThinkPad 开发进度','READY',2,1,?,?)""",
                (NOW, NOW),
            )
            # Active task whose older unknown wake was superseded by a newer completed wake
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-super','ws','owner','已续跑成功任务','DOING',2,1,?,?)""",
                (NOW, NOW),
            )
            # Insert unknown events
            c.executemany(
                """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,attempts,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    ("w-live", "ws", "t-live", "workbench.review", "e1", "responsibility_changed", "s", "unknown", 2, NOW, "2026-12-15T11:50:00Z"),
                    ("w-done", "ws", "t-done", "workbench.assignment", "e2", "responsibility_changed", "s", "unknown", 1, NOW, "2026-12-15T11:40:00Z"),
                    ("w-stand", "ws", "t-stand", "workbench.assignment", "e3", "responsibility_changed", "s", "unknown", 1, NOW, "2026-12-15T11:30:00Z"),
                    ("w-old", "ws", "t-super", "workbench.assignment", "e4", "responsibility_changed", "s", "unknown", 1, NOW, "2026-12-15T10:00:00Z"),
                    ("w-new", "ws", "t-super", "workbench.assignment", "e5", "responsibility_changed", "s", "completed", 1, NOW, "2026-12-15T11:00:00Z"),
                ],
            )
            c.execute(
                """INSERT INTO delivery_outbox(id,workspace_id,task_id,recipient_principal_id,channel,payload_json,status,dedupe_key,created_at,updated_at)
                   VALUES('d-live','ws','t-live','owner','telegram',?,'unknown','dk-live',?,?)""",
                (json.dumps({"text": "[WorkBench]\n合规有条件通过：溪月超时整改"}, ensure_ascii=False), NOW, "2026-12-15T11:55:00Z"),
            )
            c.execute(
                """INSERT INTO delivery_outbox(id,workspace_id,task_id,recipient_principal_id,channel,payload_json,status,dedupe_key,created_at,updated_at)
                   VALUES('d-done','ws','t-done','owner','telegram',?,'unknown','dk-done',?,?)""",
                (json.dumps({"text": "旧任务消息"}, ensure_ascii=False), NOW, "2026-12-15T11:20:00Z"),
            )

        ov = self.svc.overview(actor=self.actor, limit=50)
        ids = [u["id"] for u in ov["unknown_outcomes"]]
        self.assertEqual(ids, ["d-live", "w-live"])

        html = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        sec_start = html.index("id='sec-unknown'")
        sec_end = html.index("</section>", sec_start)
        unk_html = html[sec_start:sec_end]
        self.assertIn("修复溪月超时回路", unk_html)
        self.assertIn("独立审核", unk_html)
        self.assertIn("尝试 2 次后超时/中断", unk_html)
        self.assertIn("合规有条件通过：溪月超时整改", unk_html)
        self.assertIn("一键清理全部（2 条）", unk_html)
        self.assertIn("忽略（无需补发）", unk_html)
        self.assertNotIn("旧已完成任务", unk_html)
        self.assertNotIn("ThinkPad 开发进度", unk_html)
        self.assertNotIn("已续跑成功任务", unk_html)

    def test_dismiss_unknown_bulk_clears_all_unknown_rows(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t1','ws','owner','任务一','DOING',2,1,?,?)""",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                   VALUES('w1','ws','t1','workbench.assignment','e1','responsibility_changed','s','unknown',?,?)""",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO delivery_outbox(id,workspace_id,task_id,recipient_principal_id,channel,payload_json,status,dedupe_key,created_at,updated_at)
                   VALUES('d1','ws','t1','owner','telegram','{"text":"hello"}','unknown','dk-1',?,?)""",
                (NOW, NOW),
            )
        app = WorkbenchApp(
            self.db,
            host_token="h" * 24,
            dashboard_token="d" * 24,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token="o" * 24,
            clock=lambda: NOW,
        )
        msg = app.owner_form({"action": "dismiss_unknown_bulk", "nonce": "n1"})
        self.assertIn("2 条", msg)
        ov = self.svc.overview(actor=self.actor, limit=50)
        self.assertEqual(ov["unknown_outcomes"], [])

    def test_no_regex_scraping_and_blocker_omitted_when_empty_and_owner_can_edit_brief(self):
        handin_block = (
            "做了什么：1) 调研现状：实测 google-ai-ultra OAuth 不支持 gemini-nano-banana-3。\n"
            "结果：技术实现细节..."
        )
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,goal,done_summary,state,priority,version,created_at,updated_at)
                   VALUES('t-nb','ws','owner','为溪月解锁轻量生图工具','在保留 xiyue-pi 瘦身后精简前缀的前提下接入生图',?,'DOING',1,1,?,?)""",
                (handin_block, NOW, NOW),
            )
            c.execute(
                """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,status,revision,kind,review_status,created_at,updated_at)
                   VALUES('dlv-nb','ws','t-nb','生图工具部署','/srv/example/xiyue-home/pi/service/nano-banana-image.mjs','SUBMITTED',1,'code','none',?,?)""",
                (NOW, NOW),
            )
        # Before brief is curated, raw done_summary/goal must NOT be scraped/chopped into homepage
        html = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        sec_start = html.index("id='sec-review-pending'")
        sec_end = html.index("</section>", sec_start)
        rev_html = html[sec_start:sec_end]
        self.assertNotIn("1) 调研现状", rev_html)
        self.assertNotIn("前提下", rev_html)
        self.assertIn("暂未生成简报", rev_html)

        # Owner updates the 4-item brief via official owner_form (with empty blocker -> 卡在什么点 omitted)
        app = WorkbenchApp(
            self.db,
            host_token="h" * 24,
            dashboard_token="d" * 24,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token="o" * 24,
            clock=lambda: NOW,
        )
        msg = app.owner_form({
            "action": "update_deliverable_brief",
            "nonce": "b1",
            "deliverable_id": "dlv-nb",
            "boss_why": "替代停用的旧生图，让溪月能直接画自拍和场景图。",
            "boss_what": "给溪月接入 Nano Banana 3 生图工具并上线 NAS。",
            "boss_blocker": "",
            "boss_verify": "已上线并实测出图正常；给溪月发一句“画一张海边自拍试试”即可验收。",
        })
        self.assertIn("已保存", msg)
        html2 = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        sec2 = html2[html2.index("id='sec-review-pending'"):html2.index("</section>", html2.index("id='sec-review-pending'"))]
        self.assertIn("为什么做", sec2)
        self.assertIn("做了什么", sec2)
        self.assertNotIn("卡在什么点", sec2)
        self.assertIn("完成与验收", sec2)
        self.assertIn("替代停用的旧生图，让溪月能直接画自拍和场景图。", sec2)

        # Now add a real blocker -> 卡在什么点 appears cleanly
        app.owner_form({
            "action": "update_deliverable_brief",
            "nonce": "b2",
            "deliverable_id": "dlv-nb",
            "boss_why": "替代停用的旧生图，让溪月能直接画自拍和场景图。",
            "boss_what": "给溪月接入 Nano Banana 3 生图工具并上线 NAS。",
            "boss_blocker": "需确认旧底图目录是否清理。",
            "boss_verify": "给溪月发一句“画一张海边自拍试试”即可验收。",
        })
        html3 = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        sec3 = html3[html3.index("id='sec-review-pending'"):html3.index("</section>", html3.index("id='sec-review-pending'"))]
        self.assertIn("卡在什么点", sec3)
        self.assertIn("需确认旧底图目录是否清理。", sec3)

    def test_explicit_boss_summary_and_verify_hint_render_directly(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES('t-exp','ws','owner','溪月生图能力','DOING',1,1,?,?)""",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,status,revision,kind,review_status,boss_summary,verify_hint,created_at,updated_at)
                   VALUES('dlv-exp','ws','t-exp','生图工具','nas:xiyue','SUBMITTED',1,'code','none',
                          '给溪月接上了生图功能，支持文生图和按底图画自拍。',
                          '给溪月发一句“画一张海边自拍试试”，出图正常即可点签收。',?,?)""",
                (NOW, NOW),
            )
        html = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        self.assertIn("给溪月接上了生图功能，支持文生图和按底图画自拍。", html)
        self.assertIn("给溪月发一句“画一张海边自拍试试”，出图正常即可点签收。", html)

    def test_autoreviewer_boss_brief_takes_priority_on_homepage_and_telegram(self):
        from workdesk import DelegationProfileAdmin
        from workdesk.executors import REPORT_WORK_CLASS, inbox, register
        from workdesk.reviews import format_review_notice

        register(self.db, "ws", "dev1", "Antigravity (dev1)", "a" * 40)
        register(self.db, "ws", "reviewer", "Auto-Reviewer", "r" * 40)
        DelegationProfileAdmin(self.db, clock=lambda: NOW).publish(
            owner=self.actor,
            work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised",
            allowed_actions=[],
        )
        created = self.svc.apply(
            actor=self.actor,
            idempotency_key="create-rev-test",
            operations=[
                {
                    "op": "create_task",
                    "ref": "t1",
                    "title": "为溪月解锁轻量生图工具",
                    "goal": "旧的复杂背景目标文本",
                    "state": "READY",
                    "priority": 1,
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "create",
                },
                {
                    "op": "assign_responsibility",
                    "task_id": "$t1",
                    "executor_id": "dev1",
                    "work_class": REPORT_WORK_CLASS,
                    "autonomy_level": "agent_supervised",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "assign",
                },
            ],
        )
        tid = created[0]["task_id"]
        dev_actor = ActorContext("ws", "dev1", "editor", "executor")
        aid = inbox(self.db, dev_actor, now=NOW)["assignments"][0]["assignment_id"]
        self.svc.apply(
            actor=dev_actor,
            idempotency_key="claim-rev-test",
            operations=[{"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"}],
        )
        sub = self.svc.apply(
            actor=dev_actor,
            idempotency_key="sub-rev-test",
            operations=[
                {
                    "op": "executor_submit_deliverable",
                    "assignment_id": aid,
                    "title": "生图工具部署",
                    "artifact_ref": "nas:xiyue",
                    "summary": "很长很长的旧技术交付描述",
                    "boss_summary": "旧的执行方摘要",
                    "verify_hint": "旧的验收提示",
                    "kind": "code",
                    "executor_model": "claude-opus-5-5-high",
                    "evidence_type": "reported_third_party",
                }
            ],
        )[0]
        rev_aid = sub["review_wake_event_id"]

        rev_actor = ActorContext("ws", "reviewer", "editor", "executor")
        _, rev_res = self.svc.apply(
            actor=rev_actor,
            idempotency_key="rev-boss-brief-1",
            operations=[
                {"op": "executor_receipt", "assignment_id": rev_aid, "action": "claim", "evidence_type": "system"},
                {
                    "op": "executor_submit_review",
                    "assignment_id": rev_aid,
                    "verdict": "passed",
                    "summary": "技术复核全部通过，容器健康且双模式生图实测成功。",
                    "checks": [{"item": "服务健康检查", "result": "pass", "evidence": "200 OK"}],
                    "issues": [],
                    "boss_why": "让溪月能在聊天里直接按你的要求画自拍和场景图。",
                    "boss_what": "给溪月接好了生图工具，支持文生图和按人像底图出图，已上线实测通过。",
                    "boss_blocker": "",
                    "boss_verify": "给溪月发一句“画一张海边自拍试试”，出图正常即可点签收。",
                    "evidence_type": "reported_third_party",
                },
            ],
        )
        self.assertEqual(rev_res["verdict"], "passed")
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            row = c.execute("SELECT * FROM deliverable_reviews WHERE deliverable_id=?", (sub["deliverable_id"],)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["boss_why"], "让溪月能在聊天里直接按你的要求画自拍和场景图。")
            self.assertEqual(row["boss_what"], "给溪月接好了生图工具，支持文生图和按人像底图出图，已上线实测通过。")
            self.assertEqual(row["boss_blocker"], "")
            self.assertEqual(row["boss_verify"], "给溪月发一句“画一张海边自拍试试”，出图正常即可点签收。")
            review_obj = dict(row)
            review_obj["checks"] = json.loads(review_obj["checks_json"])
            review_obj["issues"] = json.loads(review_obj["issues_json"])
            outbox_row = c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                (tid,),
            ).fetchone()
            self.assertIsNotNone(outbox_row)
            outbox_text = json.loads(outbox_row["payload_json"])["text"]

        html = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        sec_start = html.index("id='sec-review-passed'")
        sec_end = html.index("</section>", sec_start)
        rev_html = html[sec_start:sec_end]
        self.assertIn("为什么做", rev_html)
        self.assertIn("做了什么", rev_html)
        self.assertNotIn("卡在什么点", rev_html)
        self.assertIn("完成与验收", rev_html)
        self.assertIn("让溪月能在聊天里直接按你的要求画自拍和场景图。", rev_html)
        self.assertIn("给溪月接好了生图工具，支持文生图和按人像底图出图，已上线实测通过。", rev_html)
        self.assertIn("给溪月发一句“画一张海边自拍试试”，出图正常即可点签收。", rev_html)
        self.assertNotIn("旧的执行方摘要", rev_html)

        for notice in (
            outbox_text,
            format_review_notice(
                "为溪月解锁轻量生图工具",
                "生图工具部署",
                1,
                "Auto-Reviewer",
                review_obj,
                deliverable_summary="很长很长的旧技术交付描述",
                artifact_ref="nas:xiyue",
            ),
        ):
            self.assertIn("为什么做：\n让溪月能在聊天里直接按你的要求画自拍和场景图。", notice)
            self.assertIn("做了什么：\n给溪月接好了生图工具，支持文生图和按人像底图出图，已上线实测通过。", notice)
            self.assertNotIn("卡在什么点：", notice)
            self.assertIn("需要你检查：\n给溪月发一句“画一张海边自拍试试”，出图正常即可点签收。", notice)
            self.assertNotIn("很长很长的旧技术交付描述", notice)

    def test_zero_wake_supersede_and_merge_retire_deliverables_into_done_task(self):
        from workdesk.dashboard import render_task

        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,done_summary,state,priority,version,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                [
                    ("t-old-1", "ws", "owner", "放宽超时至 8000ms", "已放宽至 8000ms", "READY", 1, 1, NOW, NOW),
                    ("t-old-2", "ws", "owner", "v1.6.7 紧急画布修复", "已修画布循环", "READY", 1, 1, NOW, NOW),
                    ("t-new-done", "ws", "owner", "v1.6.9 奇遇重构上线", "v1.6.9 已全量上线", "DONE", 1, 1, NOW, NOW),
                ],
            )
            c.executemany(
                """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,status,revision,kind,review_status,created_at,updated_at)
                   VALUES(?,?,?,?,?,'SUBMITTED',1,'deploy','conditional',?,?)""",
                [
                    ("dlv-old-1", "ws", "t-old-1", "8000ms 放宽", "nas:xiyue", NOW, NOW),
                    ("dlv-old-2", "ws", "t-old-2", "v1.6.7 修复", "http://198.51.100.5/", NOW, NOW),
                ],
            )

        # Homepage shows the compact 合流 / 已覆盖 fold button on pending cards
        html0 = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        self.assertIn("合流 / 已覆盖", html0)
        self.assertIn("已由后续处理 · 归档（不拉起 Agent）", html0)
        self.assertIn("v1.6.9 奇遇重构上线", html0)

        app = WorkbenchApp(
            self.db,
            host_token="h" * 24,
            dashboard_token="d" * 24,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token="o" * 24,
            clock=lambda: NOW,
        )

        # 1. Zero-wake direct archive (supersede_task)
        msg1 = app.owner_form({
            "action": "supersede_task",
            "nonce": "sup1",
            "task_id": "t-old-1",
            "version": "1",
            "reason": "已在后续根治回路并升级为 15s/30s",
        })
        self.assertIn("未拉起 Agent", msg1)

        # 2. Zero-wake merge into an ALREADY DONE task with retire_deliverables=1
        msg2 = app.owner_form({
            "action": "merge_task",
            "nonce": "mrg1",
            "task_id": "t-old-2",
            "version": "1",
            "target_task_id": "t-new-done",
            "retire_deliverables": "1",
            "reason": "已由 v1.6.9 完整覆盖",
        })
        self.assertIn("未拉起 Agent", msg2)

        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            # Zero wake_events created (no Agent woken!)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM wake_events").fetchone()[0], 0)
            # Both old tasks cancelled, both old deliverables marked superseded
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id='t-old-1'").fetchone()[0], "CANCELLED")
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id='t-old-2'").fetchone()[0], "CANCELLED")
            d1 = c.execute("SELECT status, acceptance_source_ref FROM deliverables WHERE id='dlv-old-1'").fetchone()
            d2 = c.execute("SELECT status, acceptance_source_ref FROM deliverables WHERE id='dlv-old-2'").fetchone()
            self.assertEqual(d1["status"], "REJECTED")
            self.assertTrue(d1["acceptance_source_ref"].startswith("superseded:"))
            self.assertEqual(d2["status"], "REJECTED")
            self.assertEqual(d2["acceptance_source_ref"], "superseded:merged_into:t-new-done")
            # Target DONE task absorbed the merge note cleanly without receiving unaccepted deliverables
            tgt = c.execute("SELECT done_summary FROM tasks WHERE id='t-new-done'").fetchone()[0]
            self.assertIn("已合流归档旧交付物：v1.6.7 修复 (v1)", tgt)
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM deliverables WHERE task_id='t-new-done'").fetchone()[0], 0
            )

        # Pending queue is now empty, and detail page renders 已合流/覆盖 badge
        ov = self.svc.overview(actor=self.actor, limit=50)
        self.assertEqual(ov["deliverables_pending"], [])
        detail_html = render_task(self.svc, self.actor, str(self.db), "t-old-1", NOW, owner_csrf="csrf-1")
        self.assertIn("已合流/覆盖", detail_html)

    def test_delegated_sync_substep_auto_closes_in_solo_mode_without_boss_notice(self):
        from workdesk import DelegationProfileAdmin
        from workdesk.executors import REPORT_WORK_CLASS, inbox, register
        from workdesk.policy import set_workspace_policy

        set_workspace_policy(self.db, "ws", governance_mode="solo")
        register(self.db, "ws", "dev_tp", "ThinkPad", "a" * 40)
        register(self.db, "ws", "dev_pc", "JSCSR", "b" * 40)
        DelegationProfileAdmin(self.db, clock=lambda: NOW).publish(
            owner=self.actor, work_class=REPORT_WORK_CLASS, max_autonomy_level="agent_supervised", allowed_actions=[]
        )
        tp_actor = ActorContext("ws", "dev_tp", "editor", "executor")
        pc_actor = ActorContext("ws", "dev_pc", "editor", "executor")
        del_res = self.svc.apply(
            actor=tp_actor,
            idempotency_key="del-sync-1",
            operations=[{
                "op": "executor_delegate",
                "title": "JSCSR 同步最新交单脚本",
                "to_executor_id": "dev_pc",
                "next_action": "拉取 main 并同步脚本",
                "evidence_type": "reported_third_party",
            }],
        )[0]
        child_tid = del_res["task_id"]
        jobs = inbox(self.db, pc_actor, now=NOW)["assignments"]
        self.assertEqual(len(jobs), 1)
        aid = jobs[0]["assignment_id"]
        self.svc.apply(
            actor=pc_actor,
            idempotency_key="pc-run-1",
            operations=[
                {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
                {"op": "executor_receipt", "assignment_id": aid, "action": "report",
                 "text": "同步完成，脚本一致且单测全绿", "final": True, "evidence_type": "reported_third_party"},
            ],
        )
        with closing(sqlite3.connect(self.db)) as c:
            row = c.execute("SELECT state, step_kind FROM tasks WHERE id=?", (child_tid,)).fetchone()
            self.assertEqual(row[0], "DONE")
            self.assertEqual(row[1], "internal_step")
            notices = c.execute("SELECT COUNT(*) FROM delivery_outbox WHERE task_id=?", (child_tid,)).fetchone()[0]
            self.assertEqual(notices, 0)

    def test_bulk_deliverables_and_full_ai_triage_loop(self):
        from workdesk.executors import inbox, register

        register(self.db, "ws", "reviewer", "Auto-Reviewer", "r" * 40)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany(
                """INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                [
                    ("t-a", "ws", "owner", "旧版热修 v1.6.7", "READY", 1, 1, NOW, NOW),
                    ("t-b", "ws", "owner", "新版完整版 v1.6.9", "READY", 1, 1, NOW, NOW),
                    ("t-c", "ws", "owner", "早期同步单", "READY", 1, 1, NOW, NOW),
                    ("t-d", "ws", "owner", "手动批量测试单", "READY", 1, 1, NOW, NOW),
                ],
            )
            c.executemany(
                """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,status,revision,kind,review_status,created_at,updated_at)
                   VALUES(?,?,?,?,?,'SUBMITTED',1,'deploy','conditional',?,?)""",
                [
                    ("dlv-a", "ws", "t-a", "v1.6.7 热修", "http://198.51.100.5/", NOW, NOW),
                    ("dlv-b", "ws", "t-b", "v1.6.9 完整版", "http://198.51.100.5/", NOW, NOW),
                    ("dlv-c", "ws", "t-c", "同步脚本", "git:repo@1", NOW, NOW),
                    ("dlv-d", "ws", "t-d", "批量单", "git:repo@2", NOW, NOW),
                ],
            )

        app = WorkbenchApp(
            self.db,
            host_token="h" * 24,
            dashboard_token="d" * 24,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token="o" * 24,
            clock=lambda: NOW,
        )
        # 1. Manual bulk archive checkbox action
        msg_bulk = app.owner_form({
            "action": "bulk_deliverables",
            "nonce": "blk1",
            "bulk_mode": "supersede",
            "__multi__": {"deliverable_ids": ["dlv-d"]},
        })
        self.assertIn("1 条", msg_bulk)

        # 2. Owner clicks AI 体检过时/可合流单
        msg_req = app.owner_form({"action": "request_triage", "nonce": "trg1"})
        self.assertIn("体检 Agent", msg_req)
        html_wait = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        self.assertIn("AI 体检 Agent 排查中", html_wait)

        # 3. Reviewer polls inbox, claims triage job, submits structured recommendations
        rev_actor = ActorContext("ws", "reviewer", "editor", "executor")
        triage_jobs = [j for j in inbox(self.db, rev_actor, now=NOW)["assignments"] if j["origin"] == "workbench.triage"]
        self.assertEqual(len(triage_jobs), 1)
        t_aid = triage_jobs[0]["assignment_id"]
        self.assertEqual(len(triage_jobs[0]["triage_context"]["pending_deliverables"]), 3)
        rep_id = triage_jobs[0]["triage_context"]["report_id"]

        self.svc.apply(
            actor=rev_actor,
            idempotency_key="trg-run-1",
            operations=[
                {"op": "executor_receipt", "assignment_id": t_aid, "action": "claim", "evidence_type": "system"},
                {
                    "op": "executor_submit_triage",
                    "assignment_id": t_aid,
                    "summary": "共体检 3 条：1 条可合流、1 条过时归档、1 条推荐签收。",
                    "recommendations": [
                        {"deliverable_id": "dlv-a", "task_id": "t-a", "action": "merge", "target_task_id": "t-b", "reason": "已被 v1.6.9 覆盖"},
                        {"deliverable_id": "dlv-c", "task_id": "t-c", "action": "supersede", "reason": "早期同步单已过时"},
                        {"deliverable_id": "dlv-b", "task_id": "t-b", "action": "accept", "reason": "最新线上版本"},
                    ],
                    "reviewer_model": "gemini-4-neon-medium",
                    "evidence_type": "reported_third_party",
                },
            ],
        )

        # 4. Homepage renders AI triage card -> owner one-click applies all 3 recommendations
        html_ready = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        self.assertIn("AI 批量体检建议", html_ready)
        self.assertIn("一键执行已选清理", html_ready)
        self.assertIn("已被 v1.6.9 覆盖", html_ready)

        # Guard: unchecking ALL boxes must refuse to execute and leave every deliverable untouched!
        from workdesk.errors import InvalidOperation
        with self.assertRaises(InvalidOperation):
            app.owner_form({
                "action": "apply_triage_batch",
                "nonce": "app0",
                "report_id": rep_id,
                "__multi__": {},
            })
        self.assertEqual(len(self.svc.overview(actor=self.actor, limit=50)["deliverables_pending"]), 3)

        msg_apply = app.owner_form({
            "action": "apply_triage_batch",
            "nonce": "app1",
            "report_id": rep_id,
            "__multi__": {"triage_item": ["dlv-a", "dlv-c", "dlv-b"]},
        })
        self.assertIn("3 条", msg_apply)
        ov = self.svc.overview(actor=self.actor, limit=50)
        self.assertEqual(ov["deliverables_pending"], [])
        self.assertIsNone(ov["triage_report"])
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id='t-a'").fetchone()[0], "CANCELLED")
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id='t-c'").fetchone()[0], "CANCELLED")
            self.assertEqual(c.execute("SELECT state FROM tasks WHERE id='t-b'").fetchone()[0], "DONE")

    def test_unavailable_executor_auto_fallbacks_unless_pinned_and_avoids_ping_pong(self):
        from workdesk import DelegationProfileAdmin
        from workdesk.executors import REPORT_WORK_CLASS, inbox, record_heartbeat, register

        register(self.db, "ws", "claude", "Claude Code · ThinkPad", "c" * 40)
        register(self.db, "ws", "agy", "Antigravity (agy) · ThinkPad", "a" * 40)
        DelegationProfileAdmin(self.db, clock=lambda: NOW).publish(
            owner=self.actor, work_class=REPORT_WORK_CLASS, max_autonomy_level="agent_supervised", allowed_actions=[]
        )
        claude_actor = ActorContext("ws", "claude", "editor", "executor")
        agy_actor = ActorContext("ws", "agy", "editor", "executor")
        record_heartbeat(self.db, claude_actor, {"host_name": "ThinkPad", "runner_status": "idle"}, now=NOW)
        record_heartbeat(self.db, agy_actor, {"host_name": "ThinkPad", "runner_status": "idle"}, now=NOW)

        # Case 1: Normal unpinned task -> Claude billing past due -> auto-fallback to ThinkPad agy!
        t1 = self.svc.apply(
            actor=self.actor, idempotency_key="fb-create-1",
            operations=[
                {"op": "create_task", "ref": "t1", "title": "上线 Statebar 至 NAS", "state": "READY",
                 "priority": 1, "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "create"},
                {"op": "assign_responsibility", "task_id": "$t1", "executor_id": "claude",
                 "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_supervised", "allowed_actions": [],
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign"},
            ],
        )[0]["task_id"]
        c_aid = inbox(self.db, claude_actor, now=NOW)["assignments"][0]["assignment_id"]
        self.svc.apply(actor=claude_actor, idempotency_key="fb-claim-1", operations=[
            {"op": "executor_receipt", "assignment_id": c_aid, "action": "claim", "evidence_type": "system"}
        ])
        fail_res = self.svc.apply(actor=claude_actor, idempotency_key="fb-fail-1", operations=[
            {"op": "executor_receipt", "assignment_id": c_aid, "action": "report", "final": False, "failed": True,
             "exit_code": 1,
             "error_summary": "Claude Code can't use your Claude subscription, usually because a payment is past due",
             "text": "Claude Code can't use your Claude subscription", "evidence_type": "reported_third_party"}
        ])[0]
        self.assertEqual(fail_res["fallback_switched_to"], "agy")
        # ThinkPad agy immediately has the handoff job in its inbox!
        agy_jobs = [j for j in inbox(self.db, agy_actor, now=NOW)["assignments"] if j["task_id"] == t1]
        self.assertEqual(len(agy_jobs), 1)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT status FROM wake_events WHERE id=?", (c_aid,)).fetchone()[0], "failed")
            notice = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (t1,)
            ).fetchone()[0])["text"]
            self.assertIn("[自动切流]", notice)
            self.assertIn("Antigravity (agy)", notice)

        # Anti-ping-pong: if agy ALSO fails with quota error, it MUST NOT bounce back to claude!
        a_aid = agy_jobs[0]["assignment_id"]
        self.svc.apply(actor=agy_actor, idempotency_key="fb-claim-2", operations=[
            {"op": "executor_receipt", "assignment_id": a_aid, "action": "claim", "evidence_type": "system"}
        ])
        fail_res2 = self.svc.apply(actor=agy_actor, idempotency_key="fb-fail-2", operations=[
            {"op": "executor_receipt", "assignment_id": a_aid, "action": "report", "final": False, "failed": True,
             "exit_code": 1, "error_summary": "insufficient_quota: quota exceeded",
             "text": "quota exceeded", "evidence_type": "reported_third_party"}
        ])[0]
        self.assertNotIn("fallback_switched_to", fail_res2)

        # Case 2: Explicitly pinned task (pin_executor=True) -> NO fallback, alerts owner directly!
        t2 = self.svc.apply(
            actor=self.actor, idempotency_key="fb-create-2",
            operations=[
                {"op": "create_task", "ref": "t2", "title": "测试 Claude 专属能力", "state": "READY",
                 "priority": 1, "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "create"},
                {"op": "assign_responsibility", "task_id": "$t2", "executor_id": "claude", "pin_executor": True,
                 "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_supervised", "allowed_actions": [],
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "pin"},
            ],
        )[0]["task_id"]
        c_aid2 = [j for j in inbox(self.db, claude_actor, now=NOW)["assignments"] if j["task_id"] == t2][0]["assignment_id"]
        self.svc.apply(actor=claude_actor, idempotency_key="fb-claim-p", operations=[
            {"op": "executor_receipt", "assignment_id": c_aid2, "action": "claim", "evidence_type": "system"}
        ])
        pin_res = self.svc.apply(actor=claude_actor, idempotency_key="fb-fail-p", operations=[
            {"op": "executor_receipt", "assignment_id": c_aid2, "action": "report", "final": False, "failed": True,
             "exit_code": 1, "error_summary": "Claude Code can't use your Claude subscription, payment is past due",
             "text": "payment is past due", "evidence_type": "reported_third_party"}
        ])[0]
        self.assertNotIn("fallback_switched_to", pin_res)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(
                c.execute("SELECT current_executor_id FROM task_responsibilities WHERE task_id=?", (t2,)).fetchone()[0],
                "claude",
            )
            notice2 = json.loads(c.execute(
                "SELECT payload_json FROM delivery_outbox WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (t2,)
            ).fetchone()[0])["text"]
            self.assertIn("[执行异常]", notice2)
            self.assertIn("已明确指定该执行器，未自动切换", notice2)


if __name__ == "__main__":
    unittest.main()
