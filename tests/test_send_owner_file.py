import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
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


if __name__ == "__main__":
    unittest.main()
