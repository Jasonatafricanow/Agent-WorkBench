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
        # 3. Homepage card shows <=120-char jargon-free 1-2 line boss brief (no broken 为什么 / paths / hashes / code ids)
        sec_start = html.index("id='sec-review-pending'")
        sec_end = html.index("</section>", sec_start)
        rev_html = html[sec_start:sec_end]
        self.assertIn("拍板签收并结案", rev_html)
        self.assertIn("打回返工", rev_html)
        self.assertIn("看详情", rev_html)
        self.assertNotIn("为什么", rev_html)
        self.assertIn("做了啥", rev_html)
        self.assertIn("怎么验", rev_html)
        self.assertIn("线上链接", rev_html)
        self.assertNotIn("/srv/example/", rev_html)
        self.assertNotIn("0116636", rev_html)
        self.assertNotIn("dlv-e2a1ffc", rev_html)
        self.assertNotIn("最终交付任务", rev_html)
        m_brief = re.search(r"<div class=boss-brief>(.*?)</div></div><div class=wd-r>", rev_html, re.S)
        self.assertIsNotNone(m_brief)
        plain_brief = re.sub(r"<[^>]+>", "", m_brief.group(1))
        self.assertLessEqual(len(plain_brief), 120, f"brief too long ({len(plain_brief)}): {plain_brief}")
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

    def test_boss_brief_prefers_parse_handin_done_over_step_lines(self):
        handin_block = (
            "做了什么：1) 调研现状：实测 google-ai-ultra OAuth 不支持 gemini-nano-banana-3。\n"
            "结果：已为溪月（xiyue-pi）解锁并上线轻量生图工具 xiyue_image_gen（接入 Nano Banana 3），支持纯文生图与读取人像参考图生成一致自拍，已实测跑通。"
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
        html = render_dashboard(self.svc, self.actor, str(self.db), NOW, owner_csrf="csrf-1")
        sec_start = html.index("id='sec-review-pending'")
        sec_end = html.index("</section>", sec_start)
        rev_html = html[sec_start:sec_end]
        self.assertIn("已为溪月解锁并上线轻量生图工具", rev_html)
        self.assertNotIn("1) 调研现状", rev_html)
        self.assertNotIn("xiyue_image_gen", rev_html)
        self.assertNotIn("xiyue-pi", rev_html)
        self.assertNotIn("前提下", rev_html)
        self.assertNotIn("尚未自动审核", rev_html)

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


if __name__ == "__main__":
    unittest.main()
