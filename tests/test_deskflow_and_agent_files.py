import hashlib
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from workdesk import executors, init_database
from workdesk.http_api import WorkbenchApp, make_handler

NOW = "2026-12-16T03:00:00Z"


class DeskflowAndAgentFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "wb.sqlite"
        init_database(self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [
                    ("owner", "Boss", "human", NOW),
                    ("agy", "Antigravity (agy) · Laptop", "agent", NOW),
                    ("exec-ws1", "Antigravity (agy) · Workstation", "agent", NOW),
                ],
            )
            conn.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','Asia/Shanghai',?)",
                (NOW,),
            )
            conn.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('work',?,?)",
                [("owner", "owner"), ("agy", "editor"), ("exec-ws1", "editor")],
            )
        self.tp_token = "tp_tok_" + "a" * 32
        self.js_token = "ws_tok_" + "b" * 32
        executors.register(self.db, "work", "agy", "Antigravity (agy) · Laptop", self.tp_token)
        executors.register(self.db, "work", "exec-ws1", "Antigravity (agy) · Workstation", self.js_token)
        self.app = WorkbenchApp(
            self.db,
            host_token="host-secret-token-123456",
            owner_token="owner-secret-token-123456",
            dashboard_token="dash-secret-token-123456",
            dashboard_workspace="work",
            dashboard_principal="owner",
            clock=lambda: NOW,
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post_json(self, path, token, payload):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = json.dumps(payload).encode("utf-8")
        conn.request("POST", path, body=body, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_deskflow_heartbeat_and_disconnect_alert(self):
        st1, _ = self._post_json("/v1/executor/heartbeat", self.tp_token, {
            "status": "idle", "wake_enabled": True, "hostname": "Laptop", "repos": [],
            "capabilities": {"deskflow": {"core_up": True, "daemon_up": True, "bridge_up": False, "peer_connected": True, "role": "client", "peer_ip": "192.0.2.100", "version": "v1.27.0.4"}},
        })
        st2, _ = self._post_json("/v1/executor/heartbeat", self.js_token, {
            "status": "idle", "wake_enabled": True, "hostname": "Workstation", "repos": [],
            "capabilities": {"deskflow": {"core_up": True, "daemon_up": True, "bridge_up": True, "peer_connected": True, "role": "server", "peer_ip": "192.0.2.42", "version": "v1.27.0.4"}},
        })
        self.assertEqual((st1, st2), (200, 200))
        arch = self.app.mobile_architecture()
        self.assertTrue(arch["deskflow"]["available"])
        self.assertTrue(arch["deskflow"]["linked"])
        self.assertEqual(arch["deskflow"]["status"], "ok")
        self.assertEqual(len(arch["deskflow"]["nodes"]), 2)
        self.assertFalse(any(b["kind"] == "deskflow" for b in arch["blockers"]))

        # Now simulate disconnect when both machines are online -> blocker alert fires
        self._post_json("/v1/executor/heartbeat", self.tp_token, {
            "status": "idle", "wake_enabled": True, "hostname": "Laptop", "repos": [],
            "capabilities": {"deskflow": {"core_up": False, "daemon_up": True, "bridge_up": False, "peer_connected": False, "role": "client", "peer_ip": "", "version": "v1.27.0.4"}},
        })
        self._post_json("/v1/executor/heartbeat", self.js_token, {
            "status": "idle", "wake_enabled": True, "hostname": "Workstation", "repos": [],
            "capabilities": {"deskflow": {"core_up": True, "daemon_up": True, "bridge_up": False, "peer_connected": False, "role": "server", "peer_ip": "", "version": "v1.27.0.4"}},
        })
        arch2 = self.app.mobile_architecture()
        self.assertFalse(arch2["deskflow"]["linked"])
        self.assertEqual(arch2["deskflow"]["status"], "error")
        self.assertTrue(any(b["kind"] == "deskflow" for b in arch2["blockers"]))

    def test_agent_to_agent_file_transfer_and_sha_verify(self):
        blob = b"MSI-BUILD-" + (b"Z" * (400 * 1024))
        expected_sha = hashlib.sha256(blob).hexdigest()

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/v1/executor/send_agent_file",
            body=blob,
            headers={
                "Authorization": f"Bearer {self.js_token}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(blob)),
                "X-To-Executor": "agy",
                "X-File-Name": quote("deskflow-opt5.msi"),
                "X-Note": quote("Workstation 编好的新版安装包"),
            },
        )
        resp = conn.getresponse()
        up = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 200)
        fid = up["result"]["file_id"]
        self.assertEqual(up["result"]["sha256"], expected_sha)

        # Receiver (Laptop agy) lists inbox
        st, listed = self._post_json("/v1/executor/list_agent_files", self.tp_token, {"direction": "inbox"})
        self.assertEqual(st, 200)
        self.assertEqual(len(listed["result"]["files"]), 1)
        self.assertEqual(listed["result"]["files"][0]["file_id"], fid)

        # Receiver downloads binary & checks headers
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/v1/executor/download_agent_file",
            body=json.dumps({"file_id": fid}).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.tp_token}", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        got = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("X-File-Sha256"), expected_sha)
        self.assertEqual(got, blob)
        conn.close()

        # After download, default inbox listing excludes already-downloaded file
        st, listed2 = self._post_json("/v1/executor/list_agent_files", self.tp_token, {"direction": "inbox"})
        self.assertEqual(st, 200)
        self.assertEqual(len(listed2["result"]["files"]), 0)


if __name__ == "__main__":
    unittest.main()
