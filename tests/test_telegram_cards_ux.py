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
        # Owner decision: zero emoji in Telegram button labels
        import re
        emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
        for m in (m_pass, m_cond, m_esc, m_hum, m_apr, m_gen):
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


if __name__ == "__main__":
    unittest.main()
