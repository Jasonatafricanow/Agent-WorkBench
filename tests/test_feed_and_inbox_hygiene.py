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
                (inbox_id, "ws", "telegram", bot_id, f"u-{inbox_id}", "5293819064", f"m-{inbox_id}",
                 "owner", raw_ref, "done", NOW, NOW))

    def test_event_with_inbox_source_ref_auto_links_and_clears_companion_pending(self):
        self._insert_inbox("in-linked-by-event", "tg://companion/5293819064/9001")
        self._insert_inbox("in-truly-stray", "tg://companion/5293819064/9002")

        # Creating a task citing the inbox raw_source_ref must auto-create message_links.
        res = self.apply(self.owner, "create-from-chat", {
            "op": "create_task", "title": "跟进聊天任务", "state": "READY",
            "evidence_type": "explicit_user", "source_ref": "tg://companion/5293819064/9001",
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
        })
        ov = self.app.tasks.overview(actor=self.owner, limit=50)
        pending_ids = [d["id"] for d in ov["deliverables_pending"]]
        self.assertIn("dlv-open", pending_ids)
        self.assertNotIn("dlv-done", pending_ids)

    def test_companion_pending_stray_message_can_be_dismissed_from_owner_web(self):
        self._insert_inbox("in-chat-noise", "tg://companion/5293819064/9099")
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
        real_task = self.task("real-biz", title="上线独立站支付修复")
        # Flood standing card with 15 progress heartbeats.
        for i in range(15):
            self.apply(self.owner, f"stand-p-{i}", {
                "op": "append_progress", "task_id": standing, "expected_version": i + 1,
                "text": f"【tradingWEB】会话 abc12345\n当前焦点：Step {i}\n来源时间 {NOW}",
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
        self.assertIn("上线独立站支付修复", recent_sec)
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
