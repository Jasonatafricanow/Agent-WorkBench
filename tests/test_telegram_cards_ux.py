"""Tests for targeted Telegram push cards, conditional/override sign-off, and cross-bot outbound_card lookup."""
from __future__ import annotations

import base64
import json
import unittest
from unittest import mock

from test_framework import Base
from workdesk.errors import InvalidOperation
from workdesk.identity import bind_identity, record_inbound, record_outbound_card
from workdesk.outbox_dispatcher import build_telegram_reply_markup, tg_send, tg_send_with_attachments
from workdesk.storage import write_transaction


class _FakeResponse:
    def __init__(self, body: dict):
        self._bytes = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TelegramCardsUxTest(Base):
    def test_build_telegram_reply_markup_targets_every_notice_kind(self):
        m_pass = build_telegram_reply_markup({
            "deliverable_id": "dlv-1", "task_id": "task-1",
            "verdict": "passed", "one_click_accept": True,
        })
        self.assertIsNotNone(m_pass)
        self.assertEqual(m_pass["inline_keyboard"][0][0]["callback_data"], "accept:dlv-1")
        self.assertEqual(m_pass["inline_keyboard"][0][1]["callback_data"], "wb:tr:task-1")
        self.assertEqual(m_pass["inline_keyboard"][1][0]["callback_data"], "wb:tn:task-1")
        self.assertEqual(m_pass["inline_keyboard"][1][1]["callback_data"], "wb:t:task-1")

        m_cond = build_telegram_reply_markup({
            "deliverable_id": "dlv-2", "task_id": "task-2",
            "verdict": "conditional", "one_click_accept": False,
        })
        self.assertEqual(m_cond["inline_keyboard"][0][0]["callback_data"], "accept:dlv-2")
        self.assertIn("拍板签收", m_cond["inline_keyboard"][0][0]["text"])
        self.assertEqual(m_cond["inline_keyboard"][0][1]["callback_data"], "wb:tr:task-2")

        m_esc = build_telegram_reply_markup({
            "deliverable_id": "dlv-3", "task_id": "task-3",
            "verdict": "failed", "escalated": True,
        })
        self.assertEqual(m_esc["inline_keyboard"][0][0]["callback_data"], "wb:do:dlv-3")
        self.assertEqual(m_esc["inline_keyboard"][0][1]["callback_data"], "wb:tr:task-3")

        m_hum = build_telegram_reply_markup({
            "human_action_id": "hum-abc", "task_id": "task-4",
        })
        self.assertEqual(m_hum["inline_keyboard"][0][0]["callback_data"], "wb:hr:hum-abc")
        self.assertEqual(m_hum["inline_keyboard"][0][1]["callback_data"], "wb:t:task-4")

        m_apr = build_telegram_reply_markup({
            "approval_id": "apr-xyz", "task_id": "task-5",
        })
        self.assertEqual(m_apr["inline_keyboard"][0][0]["callback_data"], "wb:apr:1:apr-xyz")
        self.assertEqual(m_apr["inline_keyboard"][0][1]["callback_data"], "wb:apr:0:apr-xyz")
        self.assertEqual(m_apr["inline_keyboard"][1][0]["callback_data"], "wb:t:task-5")

        m_gen = build_telegram_reply_markup({"kind": "notice"}, task_id="task-6")
        self.assertEqual(m_gen["inline_keyboard"][0][0]["callback_data"], "wb:tn:task-6")
        self.assertEqual(m_gen["inline_keyboard"][0][1]["callback_data"], "wb:t:task-6")

        self.assertIsNone(build_telegram_reply_markup({"kind": "mr_proactive", "task_id": "task-7"}))
        # Owner decision: zero emoji in Telegram button labels, and every WorkBench card includes a fold button
        import re
        emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
        for m in (m_pass, m_cond, m_esc, m_hum, m_apr, m_gen):
            all_cbs = [btn["callback_data"] for row in m["inline_keyboard"] for btn in row]
            self.assertIn("wb:fold", all_cbs, f"missing wb:fold button in {m!r}")
            for row in m["inline_keyboard"]:
                for btn in row:
                    self.assertIsNone(emoji_re.search(btn["text"]), f"unexpected emoji in {btn['text']!r}")

    def test_tg_send_disables_link_preview_and_collects_all_chunk_ids(self):
        captured: list[dict] = []
        seq = iter([101, 102])

        class _FakeOpener:
            def open(self, req, timeout=20):
                captured.append(json.loads(req.data.decode("utf-8")))
                return _FakeResponse({"ok": True, "result": {"message_id": next(seq)}})

        markup = {"inline_keyboard": [[{"text": "详情", "callback_data": "wb:t:task-1"}]]}
        sent_ids: list[str] = []
        with mock.patch("workdesk.outbox_dispatcher._tg_opener", return_value=_FakeOpener()):
            first = tg_send("tok", "777", "A" * 4200, reply_markup=markup, sent_ids=sent_ids)

        self.assertEqual(first, "101")
        self.assertEqual(sent_ids, ["101", "102"])
        self.assertEqual(len(captured), 2)
        self.assertTrue(captured[0]["disable_web_page_preview"])
        self.assertNotIn("reply_markup", captured[0])
        self.assertEqual(captured[1]["reply_markup"], markup)

    def test_tg_send_with_attachments_forwards_reply_markup(self):
        captured_bodies: list[bytes] = []

        class _FakeOpener:
            def open(self, req, timeout=30):
                captured_bodies.append(req.data)
                return _FakeResponse({"ok": True, "result": {"message_id": 201}})

        markup = {"inline_keyboard": [[{"text": "回复这条", "callback_data": "wb:hr:hum-1"}]]}
        sent_ids: list[str] = []
        att = [{"kind": "photo", "name": "shot.png", "bytes_b64": base64.b64encode(b"PNGDATA").decode("ascii")}]
        with mock.patch("workdesk.outbox_dispatcher._tg_opener", return_value=_FakeOpener()):
            mid = tg_send_with_attachments("tok", "777", "请看截图", att, reply_markup=markup, sent_ids=sent_ids)

        self.assertEqual(mid, "201")
        self.assertEqual(sent_ids, ["201"])
        self.assertIn(b"reply_markup", captured_bodies[0])
        self.assertIn(b"wb:hr:hum-1", captured_bodies[0])

    def test_conditional_and_override_confirm_and_cross_bot_outbound_lookup(self):
        res = self.apply(
            self.owner, "mk-1",
            {"op": "create_task", "ref": "t1", "title": "MCP 上架", "state": "DOING", "evidence_type": "explicit_user"},
            {"op": "register_deliverable", "ref": "d1", "task_id": "$t1", "title": "上架包 v1", "artifact_ref": "git:mcp@1", "evidence_type": "explicit_user"},
        )
        tid = res[0]["task_id"]
        did = res[1]["deliverable_id"]

        with write_transaction(self.db) as conn:
            conn.execute(
                "UPDATE deliverables SET status='SUBMITTED', review_status='conditional' WHERE id=?",
                (did,),
            )

        ov = self.svc.overview(actor=self.owner, limit=20)
        self.assertEqual(ov["deliverables_pending"][0]["task_title"], "MCP 上架")

        out = self.apply(
            self.owner, "acc-cond",
            {"op": "owner_confirm_and_close", "deliverable_id": did, "evidence_type": "explicit_user"},
        )[0]
        self.assertEqual(out["status"], "ACCEPTED")
        self.assertTrue(out["closed"])

        res2 = self.apply(
            self.owner, "mk-2",
            {"op": "create_task", "ref": "t2", "title": "升级拍板任务", "state": "DOING", "evidence_type": "explicit_user"},
            {"op": "register_deliverable", "ref": "d2", "task_id": "$t2", "title": "补丁 v2", "artifact_ref": "git:mcp@2", "evidence_type": "explicit_user"},
        )
        did2 = res2[1]["deliverable_id"]
        with write_transaction(self.db) as conn:
            conn.execute(
                "UPDATE deliverables SET status='REVIEW_REQUIRED', review_status='failed' WHERE id=?",
                (did2,),
            )
        with self.assertRaises(InvalidOperation):
            self.apply(
                self.owner, "acc-fail-no-ov",
                {"op": "owner_confirm_and_close", "deliverable_id": did2, "evidence_type": "explicit_user"},
            )
        out2 = self.apply(
            self.owner, "acc-fail-ov",
            {"op": "owner_confirm_and_close", "deliverable_id": did2,
             "override_review": True, "evidence_type": "explicit_user"},
        )[0]
        self.assertEqual(out2["status"], "ACCEPTED")
        self.assertTrue(out2["closed"])

        bind_identity(self.db, provider="telegram", bot_id="xiyue", external_user_id="9001", principal_id="owner")
        record_outbound_card(
            self.db, workspace_id="ws", platform="telegram", bot_id="default",
            chat_id="9001", message_id="777", kind="ask_human",
            task_id=tid, human_request_id="hum-999",
        )
        intake = record_inbound(
            self.db, workspace_id="ws", platform="telegram", bot_id="xiyue",
            update_id="u-1", chat_id="9001", message_id="778", external_user_id="9001",
            raw_source_ref="tg://xiyue/9001/778", handled_inline=True, reply_to_message_id="777",
        )
        self.assertEqual(intake["reply_context"]["human_request_id"], "hum-999")
        self.assertEqual(intake["reply_context"]["task_id"], tid)

    def test_manual_wrap_up_receipt_uses_clean_notice_without_emoji_or_file_uri(self):
        import re
        from workdesk import DelegationProfileAdmin
        from workdesk.contracts import ActorContext
        from workdesk.executors import REPORT_WORK_CLASS, inbox, register
        from workdesk.storage import write_transaction

        register(self.db, "ws", "agy", "Antigravity (agy)", "t" * 40)
        DelegationProfileAdmin(self.db, clock=self.clock).publish(
            owner=self.owner, work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised", allowed_actions=[],
        )
        self.apply(
            self.owner, "mk-wrap",
            {"op": "create_task", "ref": "t1", "title": "主动触发任务", "state": "READY", "evidence_type": "explicit_user"},
            {"op": "assign_responsibility", "task_id": "$t1", "executor_id": "agy",
             "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
             "reason": "派单测试", "evidence_type": "explicit_user", "source_ref": "cli:1"},
        )
        exec_actor = ActorContext("ws", "agy", "editor", "executor")
        jobs = inbox(self.db, exec_actor, now=self.clock())
        aid = jobs["assignments"][0]["assignment_id"]
        self.apply(
            exec_actor, "claim-wrap-1",
            {"op": "executor_receipt", "action": "claim", "assignment_id": aid, "evidence_type": "system"},
        )
        self.apply(
            exec_actor, "rcpt-wrap-1",
            {
                "op": "executor_receipt",
                "action": "report",
                "assignment_id": aid,
                "final": False,
                "failed": True,
                "exit_code": 124,
                "stop_reason": "coordinator_wrap_up:主人在 Telegram 交互卡片点击操作",
                "error_summary": "已定位 [mind-runtime.mjs](file:///C:/projects/xiyue-service-work/mind-runtime.mjs#L602) 并保存断点",
                "text": "wrap up done",
                "evidence_type": "system",
            },
        )
        with write_transaction(self.db) as conn:
            row = conn.execute(
                "SELECT payload_json FROM delivery_outbox WHERE dedupe_key=?",
                (f"exec-unknown:{aid}",),
            ).fetchone()
        self.assertIsNotNone(row)
        notice_text = json.loads(row[0])["text"]
        self.assertIn("[已按指令收尾]", notice_text)
        self.assertIn("收尾说明：已定位 mind-runtime.mjs 并保存断点", notice_text)
        self.assertNotIn("file:///", notice_text)
        self.assertNotIn("报错摘要", notice_text)
        self.assertIsNone(re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", notice_text))

    def test_format_review_notice_is_boss_first_three_sections_without_clutter(self):
        import re
        from workdesk.reviews import format_review_notice

        txt = format_review_notice(
            "WorkBench Telegram 推送卡片重构",
            "WorkBench Telegram 推送卡片重构（含 NAS 上线）",
            1,
            "Auto-Reviewer (agy) · ThinkPad",
            {
                "verdict": "conditional",
                "summary": "已完成部分复核，单测尚未实跑。",
                "counts": {"pass": 1, "warn": 0, "fail": 0, "unknown": 2},
                "issues": [{"severity": "medium", "title": "本地单测尚未完成独立复跑"}],
                "checks": [
                    {"item": "本地单测复跑", "result": "unknown"},
                    {"item": "NAS 容器健康检查", "result": "unknown"},
                ],
            },
            deliverable_id="dlv-abc",
            deliverable_summary="重构推送按钮、清除 emoji、落地方案 A 零信任确认并完成 NAS 上线。",
            artifact_ref="git:Agent-WorkBench@6fe7676 + git:xiyue-service-work@f472dc0",
            submitter_name="Antigravity (agy) · ThinkPad",
        )
        self.assertIn("[待拍板 · 有条件通过] WorkBench Telegram 推送卡片重构 (v1)", txt)
        self.assertIn("做了什么：\n重构推送按钮、清除 emoji、落地方案 A 零信任确认并完成 NAS 上线。", txt)
        self.assertIn("交付了什么：\ngit:Agent-WorkBench@6fe7676 + git:xiyue-service-work@f472dc0", txt)
        self.assertIn("需要你检查：\n1. [需核对] 本地单测尚未完成独立复跑", txt)
        self.assertIn("2. 待核：本地单测复跑", txt)
        self.assertNotIn("执行：", txt)
        self.assertNotIn("合规：", txt)
        self.assertNotIn("核验：", txt)
        self.assertNotIn("任务：", txt)
        self.assertNotIn("/accept", txt)
        self.assertIsNone(re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", txt))


if __name__ == "__main__":
    unittest.main()
