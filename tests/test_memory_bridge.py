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
                    "role": msgs[0].get("role"),
                    "speaker": msgs[0].get("speaker"),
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
            c.execute("INSERT INTO principals VALUES('gao','请求人','human',1,?)", (self.now,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','工作','owner','Asia/Shanghai',?)", (self.now,))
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

    def test_workbot_role_speaker_presend_anchor_and_five_second_retry_drift_regression(self):
        """WB-4: role='assistant', speaker='WorkBot', pre-send pending row, zero 5s ts_ms drift on retry."""
        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge

        clock_box = {"now": "2026-12-09T10:00:00Z"}
        bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{self.mrmem_port}",
            mrmem_token=self.mrmem_tok,
            clock=lambda: clock_box["now"],
        )
        actor = ActorContext("work", "agy", "editor", "test")

        # Verify pre-send persistence: row is already in memory_write_retry(status='pending') DURING _post
        observed_presend = []
        orig_post = bridge._post

        def _spy_post(path, payload, **kwargs):
            if path == "/add":
                with closing(sqlite3.connect(self.db)) as c:
                    c.row_factory = sqlite3.Row
                    row = c.execute(
                        "SELECT status, payload_json FROM memory_write_retry WHERE id=?",
                        (payload["request_id"],),
                    ).fetchone()
                    observed_presend.append(dict(row) if row is not None else None)
            return orig_post(path, payload, **kwargs)

        bridge._post = _spy_post

        # 1. Initial attempt at t=0 fails with 503; anchors ts_ms in memory_write_retry(pending)
        self.mrmem_state.fail_mode = True
        r1 = bridge.write(actor, summary="锚定首次时间戳的回归记忆条目", idempotency_key="drift-k1")
        self.assertTrue(r1["queued"])
        self.assertEqual(len(observed_presend), 1)
        self.assertIsNotNone(observed_presend[0])
        self.assertEqual(observed_presend[0]["status"], "pending")
        anchored_payload = json.loads(observed_presend[0]["payload_json"])
        anchored_ts = anchored_payload["messages"][0]["timestamp"]
        self.assertEqual(anchored_payload["messages"][0]["role"], "assistant")
        self.assertEqual(anchored_payload["messages"][0]["speaker"], "WorkBot")

        # 2. Advance clock by 5 seconds and recover MR-Mem; direct retry via write() must reuse anchored ts_ms
        clock_box["now"] = "2026-12-09T10:00:05Z"
        self.mrmem_state.fail_mode = False
        r2 = bridge.write(actor, summary="锚定首次时间戳的回归记忆条目", idempotency_key="drift-k1")
        self.assertFalse(r2["queued"])
        entry = self.mrmem_state.entries[r1["id"]]
        self.assertEqual(entry["timestamp"], anchored_ts)
        self.assertEqual(entry["role"], "assistant")
        self.assertEqual(entry["speaker"], "WorkBot")

        # 3. Also verify replay_pending() after a 5s drift keeps the exact anchored ts_ms
        clock_box["now"] = "2026-12-09T10:01:00Z"
        self.mrmem_state.fail_mode = True
        r3 = bridge.write(actor, summary="队列重放5秒漂移回归", idempotency_key="drift-k2")
        self.assertTrue(r3["queued"])
        with closing(sqlite3.connect(self.db)) as c:
            row3 = c.execute(
                "SELECT payload_json FROM memory_write_retry WHERE id=?",
                (r3["id"],),
            ).fetchone()
        ts3 = json.loads(row3[0])["messages"][0]["timestamp"]

        clock_box["now"] = "2026-12-09T10:01:05Z"
        self.mrmem_state.fail_mode = False
        rep = bridge.replay_pending()
        self.assertEqual(rep["sent"], [r3["id"]])
        self.assertEqual(self.mrmem_state.entries[r3["id"]]["timestamp"], ts3)
        self.assertEqual(self.mrmem_state.entries[r3["id"]]["role"], "assistant")
        self.assertEqual(self.mrmem_state.entries[r3["id"]]["speaker"], "WorkBot")

    def test_legacy_vector_api_mode_uses_upsert_and_text_search(self):
        """WORKBENCH_MRMEM_API_MODE=legacy talks to legacy mrmem-vector (/upsert + text/limit/mode /search)."""
        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge

        seen = []
        bridge = MemoryBridge(
            self.db,
            mrmem_url="http://127.0.0.1:8880",
            mrmem_token="tok",
            api_mode="legacy",
            clock=lambda: "2026-12-10T18:00:00Z",
        )

        def fake_post(path, payload, **kwargs):
            seen.append((path, payload, kwargs))
            if path == "/upsert":
                return 200, {"vector_indexed": True}
            if path == "/search":
                return 200, {"mode": "hybrid", "items": [{"id": "m1", "text": "legacy hit"}]}
            return 404, {"error": "not_found"}

        bridge._post = fake_post
        actor = ActorContext("work", "agy", "editor", "test")
        w = bridge.write(actor, summary="NAS legacy vector test", idempotency_key="legacy-k1", source_ref="nas@1")
        self.assertFalse(w["queued"])
        self.assertTrue(w["vector_indexed"])
        self.assertEqual(seen[0][0], "/upsert")
        self.assertEqual(seen[0][1]["kind"], "aml-compiled-v1")
        self.assertEqual(seen[0][1]["text"], "NAS legacy vector test")

        s = bridge.search(actor, query="legacy", limit=3, mode="auto")
        self.assertEqual(seen[1][0], "/search")
        self.assertEqual(seen[1][1]["text"], "legacy")
        self.assertEqual(seen[1][1]["limit"], 3)
        self.assertEqual(seen[1][1]["scope"], "workbench")
        self.assertEqual(len(s["items"]), 1)
        # sleep() is a clean no-op in legacy mode
        sl = bridge.sleep(actor)
        self.assertTrue(sl["skipped"])

    def test_truespan_v41_adapter_add_search_sleep_scope_routing_and_sidecar_port(self):
        """WORKBENCH_MRMEM_API_MODE=truespan_v41 routes to /v1/memory/{add,search,sleep} with scope prefixes."""
        import os
        from unittest.mock import patch

        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge

        # Default sidecar port is :8882 when MRMEM_URL is unset (never hardcoding :8880)
        with patch.dict(os.environ, {"WORKBENCH_MRMEM_API_MODE": "truespan_v41"}, clear=False):
            env_without_url = {k: v for k, v in os.environ.items() if k not in ("MRMEM_URL", "MRMEM_TRUESPAN_URL")}
            with patch.dict(os.environ, env_without_url, clear=True):
                os.environ["WORKBENCH_MRMEM_API_MODE"] = "truespan_v41"
                default_bridge = MemoryBridge(self.db, mrmem_token="tok")
                self.assertEqual(default_bridge._url, "http://127.0.0.1:8882")

        seen = []
        fail_box = {"down": False}
        bridge = MemoryBridge(
            self.db,
            mrmem_url="http://127.0.0.1:8882",
            mrmem_token="tok",
            api_mode="truespan_v41",
            clock=lambda: "2026-12-12T18:00:00Z",
        )

        def fake_post(path, payload, **kwargs):
            seen.append((path, payload, kwargs))
            if fail_box["down"]:
                return 503, {"error": "sidecar_down"}
            if path == "/v1/memory/add":
                return 200, {
                    "status": "committed",
                    "window_sha256": payload["window_sha256"],
                    "compile_profile": payload.get("compile_profile") or (
                        "companion" if payload["user_id"].startswith("personal:") else "work"
                    ),
                    "touched_ids": ["N1"],
                }
            if path == "/v1/memory/search":
                return 200, {
                    "engine_mode": "truespan_v41",
                    "preset": payload["preset"],
                    "summaries": [{"global_id": "N1", "text": "工作台排查摘要"}],
                    "spans": [{"span_id": "M1.1", "full_text": "原始切片内容"}],
                    "conflict_pairs": [["N1", "N2"]],
                    "data": [{"id": "span:M1.1", "text": "WorkBot: 原始切片内容"}],
                }
            if path == "/v1/memory/sleep":
                return 200, {
                    "status": "ok",
                    "healthy": True,
                    "integrity": {"leaked_active_bindings": 0},
                }
            return 404, {"error": "not_found"}

        bridge._post = fake_post
        actor = ActorContext("work", "agy", "editor", "test")

        # 1. Executor / work session routes to work:* scope
        w_work = bridge.write(
            actor,
            summary="完成 TrueSpan v4.1.1 宿主双轨适配验证",
            idempotency_key="ts-k1",
            session_id="exec_sess_1",
            source_kind="user_authored",
        )
        self.assertFalse(w_work["queued"])
        self.assertEqual(w_work["engine_mode"], "truespan_v41")
        self.assertEqual(seen[0][0], "/v1/memory/add")
        self.assertEqual(seen[0][1]["user_id"], "work:work")
        self.assertEqual(seen[0][1]["session_id"], "exec_sess_1")
        self.assertEqual(seen[0][1]["source_kind"], "user_authored")
        self.assertTrue(seen[0][1]["window_sha256"])

        # 2. Personal conversation session routes to personal:* scope
        w_pers = bridge.write(
            actor,
            summary="周末采购咖啡豆与晚间散步记录",
            idempotency_key="ts-k2",
            session_id="life_sess_1",
            session_kind="personal",
        )
        self.assertFalse(w_pers["queued"])
        self.assertEqual(seen[1][0], "/v1/memory/add")
        self.assertEqual(seen[1][1]["user_id"], "personal:work")
        self.assertEqual(w_pers["compile_profile"], "companion")

        # 3. Search passes preset & as_of; default response is compact (omits spans & duplicated summary text)
        sr = bridge.search(
            actor,
            query="双轨适配",
            limit=5,
            preset="v4.1_benchmark",
            as_of="2026-12-12T20:00:00Z",
        )
        self.assertEqual(seen[2][0], "/v1/memory/search")
        self.assertEqual(seen[2][1]["preset"], "v4.1_benchmark")
        self.assertEqual(seen[2][1]["as_of"], "2026-12-12T20:00:00Z")
        self.assertEqual(sr["conflict_pairs"], [["N1", "N2"]])
        self.assertEqual(sr["spans"], [])
        self.assertEqual(sr["total_matched_spans"], 1)
        # Opt-in include_spans=True returns raw spans
        sr_full = bridge.search(
            actor,
            query="双轨适配",
            limit=5,
            preset="v4.1_benchmark",
            as_of="2026-12-12T20:00:00Z",
            include_spans=True,
        )
        self.assertEqual(len(sr_full["spans"]), 1)

        # 4. Sleep calls /v1/memory/sleep and resets pending write counter
        sl = bridge.sleep(actor)
        self.assertTrue(sl["ok"])
        self.assertTrue(sl["healthy"])
        self.assertEqual(seen[4][0], "/v1/memory/sleep")
        self.assertEqual(bridge._writes_since_sleep, 0)

        # 5. Durable offline queue replays to /v1/memory/add when sidecar recovers
        fail_box["down"] = True
        wq = bridge.write(actor, summary="离线排队条目待恢复重放", idempotency_key="ts-k3")
        self.assertTrue(wq["queued"])
        fail_box["down"] = False
        rep = bridge.replay_pending()
        self.assertEqual(rep["sent"], [wq["id"]])
        self.assertEqual(seen[-1][0], "/v1/memory/add")
        self.assertTrue(seen[-1][1]["window_sha256"])

    def test_truespan_env_precedence_allows_instant_rollback_to_legacy(self):
        """Keeping legacy MRMEM_URL/MRMEM_TOKEN alongside MRMEM_TRUESPAN_URL/TOKEN enables 1-line rollback."""
        import os
        from unittest.mock import patch
        from workdesk.memory_bridge import MemoryBridge

        env_both = {
            "MRMEM_URL": "http://127.0.0.1:8880",
            "MRMEM_TOKEN": "legacy-tok-8880",
            "MRMEM_TRUESPAN_URL": "http://mrmem-truespan-v41:8765",
            "MRMEM_TRUESPAN_TOKEN": "truespan-tok-8882",
        }
        with patch.dict(os.environ, {**env_both, "WORKBENCH_MRMEM_API_MODE": "truespan_v41"}, clear=False):
            b_ts = MemoryBridge(self.db)
            self.assertEqual(b_ts._api_mode, "truespan_v41")
            self.assertEqual(b_ts._url, "http://mrmem-truespan-v41:8765")
            self.assertEqual(b_ts._token, "truespan-tok-8882")
            self.assertEqual(b_ts._timeout, 30.0)

        with patch.dict(os.environ, {**env_both, "WORKBENCH_MRMEM_API_MODE": "legacy"}, clear=False):
            b_leg = MemoryBridge(self.db)
            self.assertEqual(b_leg._api_mode, "legacy")
            self.assertEqual(b_leg._url, "http://127.0.0.1:8880")
            self.assertEqual(b_leg._token, "legacy-tok-8880")
            self.assertEqual(b_leg._timeout, 8.0)

    def test_truespan_search_sorts_by_z_score_and_enforces_limit(self):
        """TrueSpan v4.1 search ranks summaries by z_score desc and caps summaries/spans/items to limit."""
        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge

        bridge = MemoryBridge(
            self.db,
            mrmem_url="http://127.0.0.1:8882",
            mrmem_token="tok",
            api_mode="truespan_v41",
        )

        def fake_post(path, payload, **kwargs):
            return 200, {
                "engine_mode": "truespan_v41",
                "mode": "v4.1_interactive",
                "summaries": [
                    {"global_id": "N1", "z_score": 2.5, "text": "低分块", "spans": ["M1.1"]},
                    {"global_id": "N2", "z_score": 6.7, "text": "最高分块", "spans": ["M2.1", "M2.2"]},
                    {"global_id": "N3", "z_score": 4.9, "text": "次高分块", "spans": ["M3.1"]},
                    {"global_id": "N4", "z_score": 3.1, "text": "第四块", "spans": ["M4.1"]},
                ],
                "spans": [
                    {"span_id": "M1.1", "full_text": "低分原文"},
                    {"span_id": "M2.1", "full_text": "最高分原文A"},
                    {"span_id": "M2.2", "full_text": "最高分原文B" + ("x" * 700)},
                    {"span_id": "M3.1", "full_text": "次高分原文"},
                    {"span_id": "M4.1", "full_text": "第四原文"},
                ],
                "conflict_pairs": [],
                "data": [{"id": f"span:M{i}.1", "text": "dup"} for i in range(1, 50)],
            }

        bridge._post = fake_post
        actor = ActorContext("work", "agy", "editor", "test")
        # Default compact mode: deduplicates summaries.text and omits spans
        sr_compact = bridge.search(actor, query="测试排序与截断", limit=2)
        self.assertEqual([s["global_id"] for s in sr_compact["summaries"]], ["N2", "N3"])
        self.assertTrue(all("text" not in s and "summary" not in s for s in sr_compact["summaries"]))
        self.assertEqual([it["id"] for it in sr_compact["items"]], ["sb:N2", "sb:N3"])
        self.assertEqual(sr_compact["items"][0]["text"], "最高分块")
        self.assertEqual(sr_compact["spans"], [])
        self.assertEqual(sr_compact["total_matched_summaries"], 4)
        self.assertEqual(sr_compact["total_matched_spans"], 5)

        # Explicit include_spans=True returns full summaries and trimmed bound spans
        sr = bridge.search(actor, query="测试排序与截断", limit=2, include_spans=True)
        self.assertEqual([s["global_id"] for s in sr["summaries"]], ["N2", "N3"])
        self.assertEqual(sr["summaries"][0]["text"], "最高分块")
        self.assertEqual([it["id"] for it in sr["items"]], ["sb:N2", "sb:N3"])
        self.assertEqual([sp["span_id"] for sp in sr["spans"]], ["M2.1", "M2.2", "M3.1"])
        self.assertLessEqual(len(sr["spans"][1]["full_text"]), 585)
        self.assertEqual(sr["total_matched_summaries"], 4)
        self.assertEqual(sr["total_matched_spans"], 5)
        self.assertLess(len(json.dumps(sr_compact, ensure_ascii=False)), len(json.dumps(sr, ensure_ascii=False)))

    def test_truespan_inline_proposal_zero_llm_source_kind_normalization_and_retry_upgrade(self):
        """TrueSpan v4.1 write wraps summary into compliant inline_proposal, normalizes engineering_note, and upgrades old retries."""
        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge, _to_truespan_add_payload

        seen = []
        bridge = MemoryBridge(
            self.db,
            mrmem_url="http://127.0.0.1:8882",
            mrmem_token="tok",
            api_mode="truespan_v41",
            clock=lambda: "2026-12-19T03:00:00Z",
        )

        def fake_post(path, payload, **kwargs):
            seen.append((path, payload))
            if path == "/v1/memory/add":
                return 200, {
                    "status": "committed",
                    "window_sha256": payload["window_sha256"],
                    "compile_profile": "work",
                    "touched_ids": ["N99"],
                    "admission_path": "body_inline_zero_llm",
                    "compiler_llm_calls": 0,
                }
            return 404, {"error": "not_found"}

        bridge._post = fake_post
        actor = ActorContext("work", "agy", "editor", "test")

        # 1. Legacy invalid source_kind="engineering_note" is normalized to "user_authored"
        # and summary containing dates/line numbers/SHAs/currency/percentages is sanitized in inline_proposal.text
        # while verbatim content is preserved in messages[0].content.
        raw_summary = "2026-12-19 修复 memory_bridge.py L589-601，实现 100% 零 LLM，提交 c286e49，耗时 250ms，费用 $118.82，版本 v4.1.1。"
        res = bridge.write(
            actor,
            summary=raw_summary,
            idempotency_key="inline-k1",
            session_id="sess-inline",
            source_kind="engineering_note",
            facets=["工程加固"],
            standing=True,
        )
        self.assertFalse(res["queued"])
        self.assertEqual(res["admission_path"], "body_inline_zero_llm")
        self.assertEqual(res["compiler_llm_calls"], 0)

        sent_path, sent_body = seen[0]
        self.assertEqual(sent_path, "/v1/memory/add")
        self.assertEqual(sent_body["source_kind"], "user_authored")
        self.assertEqual(sent_body["messages"][0]["role"], "user")
        self.assertEqual(sent_body["messages"][0]["source_kind"], "user_authored")
        self.assertEqual(sent_body["messages"][0]["content"], raw_summary)

        prop = sent_body["inline_proposal"]
        self.assertEqual(prop["v"], 1)
        self.assertEqual(len(prop["items"]), 1)
        item = prop["items"][0]
        self.assertEqual(item["action"], "new")
        self.assertEqual(item["anchors"], ["user"])
        self.assertEqual(item["facets"], ["工程加固"])
        self.assertTrue(item["standing"])
        self.assertEqual(item["occurred_at_hint"], "2026-12-19")
        self.assertNotIn("L589", item["text"])
        self.assertNotIn("100%", item["text"])
        self.assertNotIn("c286e49", item["text"])
        self.assertNotIn("$118.82", item["text"])
        self.assertIn("v4_1_1", item["text"])

        # 2. Long multi-paragraph summary chunks into linked B1..Bn items
        long_summary = "\n\n".join(
            f"条目 {i}：排查脚本并补齐预算锁保护与隔离配置说明。" for i in range(1, 15)
        )
        bridge.write(actor, summary=long_summary, idempotency_key="inline-long")
        long_body = seen[1][1]
        self.assertGreater(len(long_body["messages"]), 1)
        self.assertEqual(len(long_body["inline_proposal"]["items"]), len(long_body["messages"]))
        self.assertEqual(long_body["inline_proposal"]["items"][0]["id"], "B1")
        self.assertEqual(long_body["inline_proposal"]["items"][1]["after"], ["B1"])

        # 3. Pre-fix retry row without inline_proposal and with source_kind='engineering_note' auto-upgrades
        legacy_row_payload = {
            "request_id": "wb:work:agy:old",
            "window_sha256": "old-sha",
            "user_id": "work:work",
            "session_id": "s-old",
            "source_kind": "engineering_note",
            "messages": [
                {
                    "role": "assistant",
                    "speaker": "WorkBot",
                    "content": "旧队列里的工程笔记 2026-12-18 100% 复现",
                    "timestamp": "2026-12-18T00:00:00Z",
                    "source_kind": "engineering_note",
                }
            ],
        }
        upgraded = _to_truespan_add_payload(
            legacy_row_payload,
            entry_id="wb:work:agy:old",
            user_id="work:work",
            fallback_now="2026-12-18T00:00:00Z",
        )
        self.assertEqual(upgraded["source_kind"], "user_authored")
        self.assertEqual(upgraded["messages"][0]["role"], "user")
        self.assertEqual(upgraded["messages"][0]["source_kind"], "user_authored")
        self.assertIn("inline_proposal", upgraded)
        self.assertEqual(upgraded["inline_proposal"]["items"][0]["anchors"], ["user"])

    def test_http_agent_notes_invalid_operation_error_does_not_raise_attribute_error(self):
        """Regression: _store_agent_notes catches InvalidOperation cleanly via str(exc) without exc.message AttributeError."""
        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge

        seen_payloads = []
        ts_bridge = MemoryBridge(
            self.db,
            mrmem_url="http://127.0.0.1:8882",
            mrmem_token="tok",
            api_mode="truespan_v41",
            clock=lambda: self.now,
        )
        fail_400 = {"flag": False}

        def fake_post(path, payload, **kwargs):
            seen_payloads.append(payload)
            if fail_400["flag"]:
                return 400, {"error": "simulated_400_rejection"}
            return 200, {
                "status": "committed",
                "window_sha256": payload["window_sha256"],
                "touched_ids": ["N1"],
                "admission_path": "body_inline_zero_llm",
                "compiler_llm_calls": 0,
            }

        ts_bridge._post = fake_post
        self.app.memory_bridge = ts_bridge
        actor = ActorContext("work", "agy", "editor", "test")

        # Valid write uses source_kind="user_authored" (never "engineering_note") and includes inline_proposal
        ok_res = self.app.route_agent_notes_to_memory(
            actor,
            agent_notes="验证 agent_notes 自动走合法 source_kind 与零 LLM 内联提案。",
            action="interactive_close",
            idempotency_key="note-ok-1",
        )
        self.assertTrue(ok_res["stored"])
        self.assertEqual(seen_payloads[-1]["source_kind"], "user_authored")
        self.assertIn("inline_proposal", seen_payloads[-1])

        # Simulated 400 rejection raises InvalidOperation -> must return stored=False with error string (no AttributeError)
        fail_400["flag"] = True
        err_res = self.app.route_agent_notes_to_memory(
            actor,
            agent_notes="模拟 400 拒绝分支测试异常字段读取。",
            action="interactive_close",
            idempotency_key="note-err-1",
        )
        self.assertFalse(err_res["stored"])
        self.assertIn("simulated_400_rejection", err_res["error"])

    def test_p1_search_preserves_abstained_tombstones_standing_and_background_sleep_and_protocol(
        self,
    ):
        """P1: search preserves abstained/tombstones/standing/macro_overview; background sleep sends
        explicit user_id + discover_tree_sops; sleep_prepare/commit forward to MR-Mem."""
        from workdesk.contracts import ActorContext
        from workdesk.memory_bridge import MemoryBridge

        seen = []
        bridge = MemoryBridge(
            self.db,
            mrmem_url="http://127.0.0.1:8882",
            mrmem_token="tok",
            api_mode="truespan_v41",
            clock=lambda: "2026-12-23T01:00:00Z",
        )

        def fake_post(path, payload, **kwargs):
            seen.append((path, payload))
            if path == "/v1/memory/search":
                return 200, {
                    "engine_mode": "truespan_v41",
                    "abstained": True,
                    "summaries": [],
                    "spans": [],
                    "conflict_pairs": [],
                    "standing_blocks": [{"global_id": "N1", "text": "常驻约束"}],
                    "forget_tombstones": [{"global_id": "N9", "text": "[FORGET] 已遗忘旧口径"}],
                    "macro_overview": {
                        "rendered_text": "Project overview",
                        "sops": [{"sop_id": "SOP_1"}],
                    },
                }
            if path == "/v1/memory/sleep":
                return 200, {
                    "status": "ok",
                    "healthy": True,
                    "tree_sop_report": {"discovered_sops": 1},
                }
            if path == "/v1/memory/sleep/prepare":
                return 200, {"ok": True, "stage": "tree_scar_sop", "job_id": "j1", "tasks": []}
            if path == "/v1/memory/sleep/commit":
                return 200, {"ok": True, "stage": "tree_scar_sop", "committed_sops": 1}
            if path == "/v1/memory/add":
                return 200, {"status": "committed", "touched_ids": ["N1"]}
            return 404, {"error": "not_found"}

        bridge._post = fake_post
        actor = ActorContext("work", "agy", "editor", "test")

        # 1. Search preserves abstained, standing_blocks, forget_tombstones, macro_overview
        sr = bridge.search(actor, query="已遗忘旧口径")
        self.assertTrue(sr["abstained"])
        self.assertEqual(len(sr["standing_blocks"]), 1)
        self.assertEqual(len(sr["forget_tombstones"]), 1)
        self.assertEqual(sr["macro_overview"]["sops"][0]["sop_id"], "SOP_1")

        # 2. maybe_idle_sleep skips when no writes occurred; fires with explicit user_id after write
        self.assertTrue(bridge.maybe_idle_sleep()["skipped"])
        bridge._writes_since_sleep = 1
        sl = bridge.maybe_idle_sleep()
        self.assertTrue(sl["ok"])
        sleep_path, sleep_payload = seen[-1]
        self.assertEqual(sleep_path, "/v1/memory/sleep")
        self.assertEqual(sleep_payload["user_id"], "work:work")
        self.assertTrue(sleep_payload["discover_tree_sops"])
        self.assertEqual(bridge._writes_since_sleep, 0)

        # 3. sleep_prepare & sleep_commit forward cleanly
        prep = bridge.sleep_prepare(actor, max_tasks=2)
        self.assertTrue(prep["ok"])
        self.assertEqual(seen[-1][0], "/v1/memory/sleep/prepare")
        self.assertEqual(seen[-1][1]["user_id"], "work:work")
        comm = bridge.sleep_commit(
            actor, job_id="j1", results=[{"task_id": "t1", "output": "USE_DRAFT"}]
        )
        self.assertTrue(comm["ok"])
        self.assertEqual(seen[-1][0], "/v1/memory/sleep/commit")


if __name__ == "__main__":
    unittest.main()
