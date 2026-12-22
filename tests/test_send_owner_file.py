import http.client
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from workdesk import init_database
from workdesk import executors
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.outbox_dispatcher import (
    build_telegram_reply_markup,
    cleanup_outbox_files,
    dispatch_once,
    format_telegram_text,
    tg_send_with_attachments,
)

NOW = "2026-12-16T00:00:00Z"


class SendOwnerFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "wb.sqlite"
        init_database(self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [("owner", "Boss", "human", NOW), ("exec-ws1", "Workstation agy", "agent", NOW)],
            )
            conn.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            conn.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('work',?,?)",
                [("owner", "owner"), ("exec-ws1", "editor")],
            )
            conn.execute(
                "INSERT INTO external_identities(provider,bot_id,external_user_id,principal_id) "
                "VALUES('telegram','companion','123456','owner')"
            )
        self.exec_token = "ws1_tok_" + "x" * 32
        executors.register(self.db, "work", "exec-ws1", "Workstation agy", self.exec_token)
        self.app = WorkbenchApp(self.db, host_token="host-secret-token-123456")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.server.server_address[1]
        self.t = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_upload_and_outbox_delivery_and_cleanup(self):
        payload_bytes = b"PK\x03\x04" + (b"A" * (600 * 1024))  # 600 KB > old 260 KB limit
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/v1/executor/send_owner_file",
            body=payload_bytes,
            headers={
                "Authorization": f"Bearer {self.exec_token}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(payload_bytes)),
                "X-File-Name": quote("../../DemoApp-v1.7.5.apk"),
                "X-Caption": quote("示例应用 v1.7.5 测试包"),
                "X-File-Kind": "document",
                "X-Idempotency-Key": "apk-175",
            },
        )
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertTrue(body["ok"])
        res = body["result"]
        self.assertEqual(res["executor_id"], "exec-ws1")
        self.assertEqual(res["filename"], "DemoApp-v1.7.5.apk")
        self.assertEqual(res["size_bytes"], len(payload_bytes))

        claimed = self.app.delivery.claim(workspace_id="work", limit=5)
        self.assertEqual(len(claimed), 1)
        item = claimed[0]
        payload = item["payload"]
        self.assertEqual(payload["kind"], "owner_file")
        self.assertEqual(format_telegram_text(payload, payload["text"]), "示例应用 v1.7.5 测试包")
        self.assertIsNone(build_telegram_reply_markup(payload))

        outbox_dir = self.db.parent / "outbox_files"
        rel = payload["attachments"][0]["disk_relpath"]
        self.assertTrue((outbox_dir / rel).is_file())

        captured = {}

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"ok": True, "result": {"message_id": 9999}}).encode("utf-8")

        class FakeOpener:
            def open(self, req, timeout=30):
                captured["url"] = req.full_url
                captured["size"] = len(req.data)
                captured["timeout"] = timeout
                return FakeResp()

        with patch("workdesk.outbox_dispatcher._tg_opener", return_value=FakeOpener()):
            mid = tg_send_with_attachments(
                "bot-tok", "123456", payload["text"], payload["attachments"],
                outbox_files_dir=outbox_dir,
            )
        self.assertEqual(mid, "9999")
        self.assertIn("/sendDocument", captured["url"])
        self.assertGreater(captured["size"], len(payload_bytes))
        self.assertEqual(captured["timeout"], 120)

        removed = cleanup_outbox_files(payload["attachments"], outbox_dir)
        self.assertEqual(removed, 1)
        self.assertFalse((outbox_dir / rel).exists())

    def test_rejects_unauthorized_and_oversized(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/v1/executor/send_owner_file", body=b"abc", headers={"Content-Length": "3"})
        self.assertEqual(conn.getresponse().status, 401)
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            "/v1/executor/send_owner_file",
            body=b"",
            headers={
                "Authorization": f"Bearer {self.exec_token}",
                "Content-Length": str(60 * 1024 * 1024),
            },
        )
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_dispatch_once_sweeps_expired_outbox_files_and_keeps_fresh(self):
        outbox_dir = self.db.parent / "outbox_files"
        outbox_dir.mkdir(parents=True, exist_ok=True)
        expired_file = outbox_dir / "expired_orphan.bin"
        fresh_file = outbox_dir / "fresh_pending.bin"
        expired_file.write_bytes(b"old-payload")
        fresh_file.write_bytes(b"new-payload")
        old_mtime = time.time() - 90_000  # > 86400s default retention
        os.utime(expired_file, (old_mtime, old_mtime))

        # Also enqueue a real disk-backed owner file and deliver it through dispatch_once()
        payload_bytes = b"PK\x03\x04" + (b"B" * 2048)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/v1/executor/send_owner_file",
            body=payload_bytes,
            headers={
                "Authorization": f"Bearer {self.exec_token}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(payload_bytes)),
                "X-File-Name": quote("report.bin"),
                "X-Caption": quote("测试附件"),
                "X-File-Kind": "document",
                "X-Idempotency-Key": "gc-contract-1",
            },
        )
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertTrue(body["ok"])

        uploaded_files = [p for p in outbox_dir.iterdir() if p.name.endswith("_report.bin")]
        self.assertEqual(len(uploaded_files), 1)
        delivered_file = uploaded_files[0]

        uploaded_urls: list[str] = []

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"ok": True, "result": {"message_id": 4321}}).encode("utf-8")

        class FakeOpener:
            def open(self, req, timeout=30):
                uploaded_urls.append(req.full_url)
                return FakeResp()

        with patch.dict(os.environ, {"WORKBENCH_DB": str(self.db)}), \
             patch("workdesk.outbox_dispatcher._tg_opener", return_value=FakeOpener()):
            res = dispatch_once(
                wb_url=f"http://127.0.0.1:{self.port}",
                wb_token="host-secret-token-123456",
                workspace="work",
                bot_tokens={"companion": "bot-tok"},
            )

        self.assertEqual(res["sent"], 1)
        self.assertEqual(res["cleaned_files"], 2)
        self.assertFalse(expired_file.exists(), "expired outbox file must be swept by dispatch_once")
        self.assertFalse(delivered_file.exists(), "delivered attachment file must be cleaned up by dispatch_once")
        self.assertTrue(fresh_file.exists(), "fresh outbox file within retention must be preserved")
        self.assertTrue(any("/sendDocument" in u for u in uploaded_urls))

    def test_dispatch_once_custom_retention_and_gc_error_does_not_break_delivery(self):
        outbox_dir = self.db.parent / "outbox_files"
        outbox_dir.mkdir(parents=True, exist_ok=True)
        expired_custom = outbox_dir / "expired_120s.bin"
        fresh_custom = outbox_dir / "fresh_10s.bin"
        expired_custom.write_bytes(b"stale-custom")
        fresh_custom.write_bytes(b"fresh-custom")
        os.utime(expired_custom, (time.time() - 120, time.time() - 120))

        # Idle tick (0 claimed) with explicit retention=60s still sweeps expired_120s and keeps fresh_10s
        res_idle = dispatch_once(
            wb_url=f"http://127.0.0.1:{self.port}",
            wb_token="host-secret-token-123456",
            workspace="work",
            bot_tokens={"companion": "bot-tok"},
            outbox_files_dir=outbox_dir,
            outbox_max_age_seconds=60,
        )
        self.assertEqual(res_idle["claimed"], 0)
        self.assertEqual(res_idle["cleaned_files"], 1)
        self.assertFalse(expired_custom.exists())
        self.assertTrue(fresh_custom.exists())

        # GC error must NOT break delivery and must log to stderr instead of failing silently
        self.app.delivery.enqueue(
            workspace_id="work",
            recipient_id="owner",
            channel="telegram",
            payload={"kind": "notice", "text": "交付完成通知"},
            dedupe_key="gc-err-resilience-1",
        )
        stderr_buf = io.StringIO()
        with patch("workdesk.outbox_dispatcher.tg_send", return_value="777"), \
             patch("workdesk.outbox_dispatcher.cleanup_outbox_files", side_effect=OSError("disk busy")), \
             redirect_stderr(stderr_buf):
            res_err = dispatch_once(
                wb_url=f"http://127.0.0.1:{self.port}",
                wb_token="host-secret-token-123456",
                workspace="work",
                bot_tokens={"companion": "bot-tok"},
                outbox_files_dir=outbox_dir,
            )
        self.assertEqual(res_err["sent"], 1)
        self.assertEqual(res_err["cleaned_files"], 0)
        self.assertIn("disk busy", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
