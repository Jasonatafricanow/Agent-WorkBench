"""End-to-end tests for WorkBench <-> MR-Mem semantic memory bridge, ACL grants, and durable retry queue."""
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from workdesk import executors
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.storage import migrate, write_transaction


class _MockMrMemState:
    def __init__(self, expected_token: str):
        self.expected_token = expected_token
        self.fail_mode = False
        self.entries: dict[str, dict] = {}


def _make_mrmem_handler(state: _MockMrMemState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _reply(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if self.headers.get("Authorization") != f"Bearer {state.expected_token}":
                return self._reply(401, {"error": "unauthorized"})
            if state.fail_mode:
                return self._reply(503, {"error": "mrmem_down"})
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/add":
                req_id = body.get("request_id")
                msgs = body.get("messages") or []
                if not req_id or not msgs or not isinstance(msgs[0].get("timestamp"), int):
                    return self._reply(400, {"error": "bad_add_payload"})
                state.entries[req_id] = {
                    "id": req_id,
                    "user_id": body.get("user_id"),
                    "session_id": body.get("session_id"),
                    "text": msgs[0]["content"],
                    "timestamp": msgs[0]["timestamp"],
                }
                return self._reply(
                    200,
                    {
                        "success": True,
                        "request_id": req_id,
                        "user_id": body.get("user_id"),
                        "session_id": body.get("session_id"),
                        "blocks": 1,
                    },
                )
            if self.path == "/search":
                q = (body.get("query") or "").lower()
                if body.get("profile") != "elastic":
                    return self._reply(400, {"error": "missing_elastic_profile"})
                hits = [
                    {"id": v["id"], "content": v["text"], "text": v["text"], "score": 0.95}
                    for v in state.entries.values()
                    if q in v["text"].lower()
                ]
                hits.append({"id": "meta:no_recorded_evidence", "content": "empty", "score": 0.0})
                return self._reply(200, {"data": hits[: body.get("top_k", 5) + 1]})
            return self._reply(404, {"error": "not_found"})

    return Handler


class MemoryBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-04T02:00:00Z"
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','主人','human',1,?)", (self.now,))
            c.execute("INSERT INTO principals VALUES('gao','高老师','human',1,?)", (self.now,))
            c.execute("INSERT INTO workspaces VALUES('work','工作','owner','Asia/Shanghai',?)", (self.now,))
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
            c.execute("INSERT INTO memberships VALUES('work','gao','requester',1)")
        self.tok_agy = "A" * 40
        self.tok_codex = "B" * 40
        executors.register(self.db, "work", "agy", "Antigravity (agy)", self.tok_agy)
        executors.register(self.db, "work", "codex", "Codex", self.tok_codex)

        self.mrmem_tok = "mrmem-vector-secret-token-987654"
        self.mrmem_state = _MockMrMemState(self.mrmem_tok)
        self.mrmem_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_mrmem_handler(self.mrmem_state))
        self.mrmem_port = self.mrmem_srv.server_address[1]
        threading.Thread(target=self.mrmem_srv.serve_forever, daemon=True).start()

        self.host_tok = "host-secret-token-1234567890"
        self.app = WorkbenchApp(
            self.db,
            host_token=self.host_tok,
            mrmem_url=f"http://127.0.0.1:{self.mrmem_port}",
            mrmem_token=self.mrmem_tok,
            clock=lambda: self.now,
        )
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.mrmem_srv.shutdown()
        self.mrmem_srv.server_close()
        self.tmp.cleanup()

    def _exec(self, token: str, action: str, payload: dict):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            f"/v1/executor/{action}",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_executor_memory_write_search_secret_guard_offline_queue_and_revocation(self):
        # 1. Online wrap-up write + cross-agent semantic search
        st, wr = self._exec(self.tok_agy, "memory_write", {
            "idempotency_key": "m1",
            "summary": "2026-12-04 架构约定：执行器租约默认 1800 秒，超时由 scheduler 转入 unknown。",
            "task_id": "task-demo-1",
            "assignment_id": "wake-demo-1",
        })
        self.assertEqual(st, 200, wr)
        self.assertFalse(wr["result"]["queued"])
        self.assertEqual(wr["result"]["blocks"], 1)

        st, sr = self._exec(self.tok_codex, "memory_search", {"query": "执行器租约", "limit": 5})
        self.assertEqual(st, 200, sr)
        self.assertEqual(len(sr["result"]["items"]), 1)
        self.assertIn("1800 秒", sr["result"]["items"][0]["text"])

        # 2. Secret guard blocks credential strings from entering MR-Mem
        st_sec, _ = self._exec(self.tok_agy, "memory_write", {
            "idempotency_key": "m-sec",
            "summary": "不小心贴了密钥 sk-abcdefghijklmnopqrstuvwxyz123456",
        })
        self.assertEqual(st_sec, 422)

        # 3. Offline MR-Mem -> durable queue -> automatic replay when back online
        self.mrmem_state.fail_mode = True
        st_q, q_res = self._exec(self.tok_agy, "memory_write", {
            "idempotency_key": "m-offline-1",
            "summary": "离线期间记录：Requester Portal 已修复 recipient_id 参数。",
        })
        self.assertEqual(st_q, 200)
        self.assertTrue(q_res["result"]["queued"])

        st_s_off, s_off = self._exec(self.tok_codex, "memory_search", {"query": "Requester"})
        self.assertEqual(st_s_off, 200)
        self.assertTrue(s_off["result"]["unavailable"])

        self.mrmem_state.fail_mode = False
        replayed = self.app.memory_bridge.replay_pending()
        self.assertEqual(len(replayed["sent"]), 1)

        st_s_on, s_on = self._exec(self.tok_codex, "memory_search", {"query": "Requester"})
        self.assertEqual(st_s_on, 200)
        self.assertEqual(len(s_on["result"]["items"]), 1)

        # 4. Revoking memory grant blocks live calls AND prevents queued items from replaying!
        self.mrmem_state.fail_mode = True
        self._exec(self.tok_codex, "memory_write", {
            "idempotency_key": "m-revoked-later",
            "summary": "撤权前排队的写入不应在撤权后重放。",
        })
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                "UPDATE memory_context_grants SET revoked_at=? WHERE workspace_id='work' AND actor_principal_id='codex'",
                (self.now,),
            )
        self.mrmem_state.fail_mode = False
        replayed2 = self.app.memory_bridge.replay_pending()
        self.assertEqual(replayed2["sent"], [])
        self.assertEqual(len(replayed2["dead"]), 1)

        st_forb, _ = self._exec(self.tok_codex, "memory_search", {"query": "架构约定"})
        self.assertEqual(st_forb, 403)


if __name__ == "__main__":
    unittest.main()
