"""Regression tests for inbox auto-linking, Today feed noise filtering, and deliverable lifecycle."""
import sqlite3
from contextlib import closing

from test_framework import NOW
import test_owner_console

from workdesk import views


class FeedAndInboxHygieneTests(test_owner_console.OwnerConsoleTests):
    def _insert_inbox(self, inbox_id: str, raw_ref: str, *, bot_id: str = "companion"):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO inbox_messages(id,workspace_id,platform,bot_id,update_id,chat_id,message_id,
                     sender_principal_id,raw_source_ref,status,received_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (inbox_id, "ws", "telegram", bot_id, f"u-{inbox_id}", "10001", f"m-{inbox_id}",
                 "owner", raw_ref, "done", NOW, NOW))

    def test_event_with_inbox_source_ref_auto_links_and_clears_companion_pending(self):
        self._insert_inbox("in-linked-by-event", "tg://companion/10001/9001")
        self._insert_inbox("in-truly-stray", "tg://companion/10001/9002")

        # Creating a task citing the inbox raw_source_ref must auto-create message_links.
        res = self.apply(self.owner, "create-from-chat", {
            "op": "create_task", "title": "跟进聊天任务", "state": "READY",
            "evidence_type": "explicit_user", "source_ref": "tg://companion/10001/9001",
            "reason": "主人在聊天中提出",
        })
        tid = res[0]["task_id"]
        links = self.q("SELECT inbox_id, task_id, relation FROM message_links WHERE inbox_id=?", "in-linked-by-event")
        self.assertEqual(links, [("in-linked-by-event", tid, "request")])

        pending = views.companion_pending(self.db, actor=self.owner, bot_id="companion", now=NOW)
        self.assertEqual([p["inbox_id"] for p in pending], ["in-truly-stray"])

        # Even if message_links was absent historically, task_events.source_ref still excludes it.
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DELETE FROM message_links WHERE inbox_id='in-linked-by-event'")
        pending2 = views.companion_pending(self.db, actor=self.owner, bot_id="companion", now=NOW)
        self.assertEqual([p["inbox_id"] for p in pending2], ["in-truly-stray"])

    def test_deliverables_pending_excludes_done_and_cancelled_tasks(self):
        tid_open = self.task("open-dlv-task", title="开放任务交付")
        tid_done = self.task("done-dlv-task", title="已完结任务交付")
        for tid, key in ((tid_open, "dlv-open"), (tid_done, "dlv-done")):
            with closing(sqlite3.connect(self.db)) as c, c:
                c.execute(
                    """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,status,revision,created_at,updated_at)
                       VALUES(?,?,?,?,?,'SUBMITTED',1,?,?)""",
                    (key, "ws", tid, f"产物-{key}", "https://example.com/a", NOW, NOW))
        self.apply(self.owner, "close-done-dlv", {
            "op": "transition", "task_id": tid_done, "expected_version": 1, "to": "DONE",
            "evidence_type": "explicit_user", "source_ref": "owner-web:done", "reason": "验收完成",
            "waive_acceptance": "历史数据：交付物未走验收即结案",  # the acceptance gate (ADR-0005) needs an explicit waiver
        })
        ov = self.app.tasks.overview(actor=self.owner, limit=50)
        pending_ids = [d["id"] for d in ov["deliverables_pending"]]
        self.assertIn("dlv-open", pending_ids)
        self.assertNotIn("dlv-done", pending_ids)

    def test_companion_pending_stray_message_can_be_dismissed_from_owner_web(self):
        self._insert_inbox("in-chat-noise", "tg://companion/10001/9099")
        home = self.get("/", self.owner_auth)
        self.assertIn("同伴收到但没写进任务的消息", home)
        self.assertIn("忽略（非任务）", home)
        status, loc = self.post_form(self.form(
            nonce="dismiss-1", back="/", action="retract_source", inbox_id="in-chat-noise",
        ))
        self.assertEqual(status, 303)
        self.assertIn("ok=", loc)
        self.assertEqual(views.companion_pending(self.db, actor=self.owner, bot_id="companion", now=NOW), [])

    def test_today_recent_changes_excludes_standing_cards_dedupes_tasks_and_renders_progress_summary(self):
        standing = self.task("stand-agy", title="Antigravity (agy) 开发进度")
        real_task = self.task("real-biz", title="上线示例站支付修复")
        # Flood standing card with 15 progress heartbeats.
        for i in range(15):
            self.apply(self.owner, f"stand-p-{i}", {
                "op": "append_progress", "task_id": standing, "expected_version": i + 1,
                "text": f"【demo-web】会话 abc12345\n当前焦点：Step {i}\n来源时间 {NOW}",
                "evidence_type": "explicit_user", "source_ref": f"wake-stand-{i}",
            })
        # Real business task has progress + state update.
        self.apply(self.owner, "biz-p-1", {
            "op": "append_progress", "task_id": real_task, "expected_version": 1,
            "text": "已完成 Stripe 退款幂等修复并通过单测",
            "evidence_type": "explicit_user", "source_ref": "owner-web:p1",
        })
        home = self.get("/", self.owner_auth)
        recent_sec = home.split("<h3>最近三天的变化</h3>", 1)[1]
        self.assertIn("上线示例站支付修复", recent_sec)
        self.assertIn("已完成 Stripe 退款幂等修复并通过单测", recent_sec)
        self.assertNotIn("Antigravity (agy) 开发进度", recent_sec)
        # Left rail folds standing progress cards separately from 待开工.
        self.assertIn("开发进度卡", home)

    def test_timeline_caps_standing_events_so_business_events_are_never_starved(self):
        real_task = self.task("biz-early", title="重要业务事项")
        standing = self.task("stand-flood", title="Codex 开发进度")
        for i in range(10):
            self.apply(self.owner, f"sf-{i}", {
                "op": "append_progress", "task_id": standing, "expected_version": i + 1,
                "text": f"【repo】会话 s1\n当前焦点：loop {i}\n来源时间 {NOW}",
                "evidence_type": "explicit_user", "source_ref": f"wake-sf-{i}",
            })
        tl_no_stand = views.timeline(
            self.db, actor=self.owner, start="2026-11-01T00:00:00Z", end="2026-11-30T00:00:00Z",
            limit=5, exclude_standing=True,
        )
        self.assertTrue(all(it["task_id"] != standing for it in tl_no_stand["items"]))
        self.assertTrue(any(it["task_id"] == real_task for it in tl_no_stand["items"]))

    def test_long_human_action_markdown_is_folded_and_rendered_safely(self):
        tid = self.task("srv-ports", title="网关反代与监听端口收敛")
        long_md = (
            "### 1. 端口实测表\n"
            "| 服务 | 端口 | 状态 |\n"
            "|---|---|---|\n"
            "| `workbench` | `8791` | **未收回** |\n"
            "| `demo-api` | `3456` | <script>alert(1)</script> |\n\n"
            "### 2. 请您拍板以下 2 项\n"
            "1. **8791 端口**怎么处理？A（推荐）：保留；B：收回。\n"
            "2. **3456 端口**怎么处理？仅移除 3456。\n"
        )
        self.apply(self.agent, "hum-md-1", {
            "op": "request_human_action", "task_id": tid, "expected_version": 1,
            "request_kind": "decision", "title": "确认 8791 和 3456 端口收回策略",
            "request": {"ask": long_md}, "urgency": "notify",
            "evidence_type": "reported_third_party", "source_ref": "wake-test-hum",
        })
        home = self.get("/", self.owner_auth)
        self.assertIn("展开完整说明与排查详情", home)
        self.assertIn("<table class=md-tbl>", home)
        self.assertIn("wd-row  stacked", home.replace("class='wd-row stacked'", "wd-row  stacked"))
        self.assertNotIn("<script>alert(1)</script>", home)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", home)

    def test_agent_review_card_renders_structured_handin_without_source_stamp(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT OR IGNORE INTO principals(id,display_name,kind,created_at) VALUES('agy','Antigravity (agy)','agent',?)", (NOW,))
            c.execute("INSERT OR IGNORE INTO memberships(workspace_id,principal_id,role,active) VALUES('ws','agy','editor',1)")
        tid = self.task("client-fix", title="排查并恢复客户端连接异常")
        handin = (
            "来源时间 2026-12-12T21:02:12+00:00\n"
            "做了什么：1) 排查进程与日志；2) 发现旧 DLL 冲突；3) 重新安装并测试端口连通性。\n"
            "完成了什么：已恢复客户端自动重连，实测跨机通信正常。\n"
            "下一步：请主人验收确认后结案。"
        )
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE tasks SET done_summary=? WHERE id=?", (handin, tid))
            c.execute(
                """INSERT INTO task_responsibilities(workspace_id,task_id,current_executor_id,
                     work_class,autonomy_level,status,updated_by_principal_id,updated_at)
                   VALUES('ws',?,'agy','general','human_executes','active','owner',?)""",
                (tid, NOW),
            )
            c.execute(
                """INSERT INTO wake_events(id,workspace_id,task_id,origin,kind,origin_event_id,source_ref,
                     status,created_at,updated_at) VALUES('wake-done-1','ws',?,'workbench.assignment',
                     'responsibility_changed','evt-0','owner-web:assign','completed',?,?)""",
                (tid, NOW, NOW),
            )
        home = self.get("/", self.owner_auth)
        self.assertIn("Agent 已汇报待验收", home)
        self.assertIn("handin-digest", home)
        self.assertIn("已恢复客户端自动重连", home)
        self.assertNotIn("来源时间 2026-12-12T21:02:12+00:00", home.split("Agent 已汇报待验收", 1)[1].split("review-bar", 1)[0])

    def test_redacted_progress_excluded_from_timeline_and_revised_original_folded_on_task_page(self):
        tid = self.task("hist-clean", title="历史任务清洗验证")
        ev_bad = self.apply(self.owner, "p-bad", {
            "op": "append_progress", "task_id": tid, "expected_version": 1,
            "text": "【自动唤醒 Run 结束】exit=124 垃圾日志",
            "evidence_type": "explicit_user", "source_ref": "owner-web:bad",
        })[0]["event_id"]
        ev_good = self.apply(self.owner, "p-good", {
            "op": "append_progress", "task_id": tid, "expected_version": 2,
            "text": "来源时间 2026-12-12T01:00:00Z\n做了什么：原版超长流水账\n完成了什么：已完成基础功能",
            "evidence_type": "explicit_user", "source_ref": "owner-web:good",
        })[0]["event_id"]
        self.apply(self.owner, "redact-bad", {
            "op": "redact_event", "task_id": tid, "event_id": ev_bad,
            "evidence_type": "explicit_user", "source_ref": "owner-web:redact", "reason": "清理历史报错噪声",
        })
        self.apply(self.owner, "revise-good", {
            "op": "revise_event", "task_id": tid, "event_id": ev_good,
            "text": "做了什么：1) 排查；2) 修复。\n完成了什么：已验证上线。",
            "evidence_type": "explicit_user", "source_ref": "owner-web:revise", "reason": "按分步规范整理历史交单",
        })
        tl = views.timeline(self.db, actor=self.owner, start="2026-11-01T00:00:00Z", end="2026-11-30T00:00:00Z")
        ev_ids = {it.get("event_id") for it in tl["items"] if it.get("type") == "task_event"}
        self.assertNotIn(ev_bad, ev_ids)
        self.assertIn(ev_good, ev_ids)
        page = self.get(f"/task/{tid}", self.owner_auth)
        self.assertIn("handin-digest", page)
        self.assertIn("查看编辑前原稿", page)
        self.assertIn("已清理的旧记录", page)

    def test_timeline_feed_folds_standing_dev_progress_fixes_ready_review_badge_and_strips_session_noise(self):
        from datetime import date
        from zoneinfo import ZoneInfo
        from workdesk.dashboard import _timeline_feed_html
        from workdesk.views import parse_progress

        tz = ZoneInfo("Asia/Shanghai")
        today = date(2026, 12, 13)
        names = {"agy": "Antigravity (agy) · LaptopB", "dev-agy": "Antigravity (agy) · WorkstationA [a1b2c3d4]", "owner": "主人"}
        raw_stand = "【demo-web】分支 main · 会话 deadbeef\n当前焦点：Fix checkout\n已修改（2）：a.ts、b.ts"
        raw_biz_scrape = "【Agent-WorkBench】分支 main · 会话 cafe0123\n完成步骤（1）：Internal step"
        items = [
            {
                "type": "task_event", "at": "2026-12-12T21:32:00Z", "local_date": "2026-12-13",
                "task_id": "t-biz", "title": "工作台卡片升级", "kind": "state_changed", "to_state": "READY",
                "actor_id": "agy", "reason": "Agent 已完成汇报，待主人验收", "task_state": "READY",
            },
            {
                "type": "task_event", "at": "2026-12-12T21:32:00Z", "local_date": "2026-12-13",
                "task_id": "t-biz", "title": "工作台卡片升级", "kind": "progress",
                "actor_id": "agy", "reason": "", "task_state": "READY",
                "handin": {"done": "已上线并压缩 **-84.2%**，开关 `FLAG=0`"},
            },
            {
                "type": "task_event", "at": "2026-12-12T21:29:00Z", "local_date": "2026-12-13",
                "task_id": "t-biz", "title": "工作台卡片升级", "kind": "progress",
                "actor_id": "agy", "reason": "", "task_state": "READY",
                "progress": parse_progress(raw_biz_scrape), "summary": raw_biz_scrape.splitlines()[0],
            },
            {
                "type": "task_event", "at": "2026-12-12T21:28:00Z", "local_date": "2026-12-13",
                "task_id": "t-biz", "title": "工作台卡片升级", "kind": "handoff",
                "actor_id": "dev-agy", "from_actor": "dev-agy", "to_actor": "agy",
                "reason": "接手安装", "task_state": "READY",
            },
            {
                "type": "task_event", "at": "2026-12-12T21:17:00Z", "local_date": "2026-12-13",
                "task_id": "t-stand", "title": "Antigravity (agy) · WorkstationA [a1b2c3d4] 开发进度", "kind": "progress",
                "actor_id": "dev-agy", "reason": "", "task_state": "READY",
                "progress": parse_progress(raw_stand), "summary": raw_stand.splitlines()[0],
            },
        ]
        html = _timeline_feed_html(items, tz, names, "owner", today)
        self.assertIn("待验收", html)
        self.assertIn("<strong>-84.2%</strong>", html)
        self.assertIn("<code>FLAG=0</code>", html)
        self.assertIn("本地代码开发进度摘要", html)
        self.assertIn("交接：WorkstationA 的 agy → LaptopB 的 agy", html)
        self.assertNotIn("[a1b2c3d4]", html)
        self.assertNotIn("会话 deadbeef", html)
        # Auto-scraped session heartbeat on business task moved out of the business task card into noise fold.
        biz_card = html.split("本地代码开发进度摘要", 1)[0]
        self.assertNotIn("Internal step", biz_card)

        # Device label without trailing hex fingerprint also formats cleanly as "<Device> 的 <client>".
        from workdesk.dashboard import _clean_display_name
        self.assertEqual(_clean_display_name("Antigravity (agy) · LaptopB"), "LaptopB 的 agy")
        self.assertEqual(_clean_display_name("Claude Code · LaptopB"), "LaptopB 的 Claude Code")
        self.assertEqual(_clean_display_name("Codex · LaptopB"), "LaptopB 的 Codex")




