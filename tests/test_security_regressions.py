"""Security regression tests covering P1-04, P1-05, P2-1..P2-4, and P3."""
from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlencode

from workdesk import DelegationProfileAdmin, SqliteTaskService, executors, init_database
from workdesk.audit_query import PERSONAL_TRIAGE_READ, grant as grant_executor_cap
from workdesk.contracts import ActorContext
from workdesk.cred_proxy import (
    CredProxyApp,
    _PinnedHTTPConnection,
    _assert_safe_upstream,
    _is_disallowed_ip,
    parse_proxy_config,
)
from workdesk.errors import ConflictError, Forbidden, InvalidOperation
from workdesk.http_api import WorkbenchApp, _is_allowed_origin, make_handler
from workdesk.memory_bridge import MemoryBridge
from workdesk.outbox_dispatcher import _multipart
from workdesk.owner_ui import csrf_value
from workdesk.storage import write_transaction

NOW = "2026-12-22T10:00:00Z"
OWNER_TOKEN = "owner-sec-token-1234567890"
VIEWER_TOKEN = "viewer-sec-token-1234567890"
HOST_TOKEN = "host-sec-token-1234567890abcdef"


class _MockMrMemCapture(BaseHTTPRequestHandler):
    adds: list[dict] = []
    trees: list[dict] = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        if self.path == "/v1/memory/add":
            self.adds.append(body)
            resp = json.dumps({"status": "committed", "touched_ids": [f"N{len(self.adds)}"]}).encode("utf-8")
        elif self.path == "/v1/memory/tree":
            self.trees.append(body)
            resp = json.dumps({
                "engine_mode": "truespan_v41",
                "matched": True,
                "tree_id": "pt_1",
                "trunk_contracts": [],
                "repo_guardrails_and_analogies": {"repo_sops": [], "cross_tree_analogies": []},
                "module_guardrails": {"sops": [], "scars": []},
                "active_frontier": [],
                "tentative_drafts": [],
                "cache_aligned_blocks": [],
            }).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class _MockProxyUpstream(BaseHTTPRequestHandler):
    received: list[dict] = []

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self.received.append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        payload = json.dumps({"ok": True, "echo_auth": self.headers.get("Authorization", "")}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "X-Resp-Hop")
        self.send_header("X-Resp-Hop", "should-be-stripped")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class SecurityRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "wb.sqlite"
        init_database(self.db)
        with write_transaction(self.db) as c:
            c.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [
                    ("owner", "Owner", "human", NOW),
                    ("agy", "Agent A", "agent", NOW),
                    ("codex", "Agent B", "agent", NOW),
                    ("triage_bot", "Triage Agent", "agent", NOW),
                ],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','Work','owner','UTC',?)",
                (NOW,),
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws2','Other','owner','UTC',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES(?,?,?)",
                [
                    ("ws", "owner", "owner"),
                    ("ws", "agy", "editor"),
                    ("ws", "codex", "editor"),
                    ("ws", "triage_bot", "editor"),
                    ("ws2", "owner", "owner"),
                ],
            )
            c.execute(
                """INSERT INTO memory_context_grants(
                     workspace_id, actor_principal_id, memory_user_id, capability,
                     granted_by_principal_id, grant_source_ref, created_at
                   ) VALUES('ws','owner','workbench:ws','memory.write','owner','seed',?)""",
                (NOW,),
            )
            c.execute(
                "INSERT INTO external_identities(provider,bot_id,external_user_id,principal_id) "
                "VALUES('telegram','companion','10001','owner')"
            )
        self.owner = ActorContext("ws", "owner", "owner", "owner")
        DelegationProfileAdmin(self.db, clock=lambda: NOW).publish(
            owner=self.owner,
            work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised",
            allowed_actions=[],
        )
        self.tok_agy = "A" * 40
        self.tok_codex = "B" * 40
        self.tok_triage = "T" * 40
        self.tok_ws2 = "W" * 40
        executors.register(self.db, "ws", "agy", "Agent A", self.tok_agy)
        executors.register(self.db, "ws", "codex", "Agent B", self.tok_codex)
        executors.register(self.db, "ws", "triage_bot", "Triage Agent", self.tok_triage)
        executors.register(self.db, "ws2", "other_dev", "Other Dev", self.tok_ws2)
        grant_executor_cap(
            self.db,
            workspace="ws",
            principal="triage_bot",
            capability=PERSONAL_TRIAGE_READ,
            granted_by="owner",
            source_ref="test:grant",
            now=NOW,
        )

        _MockMrMemCapture.adds = []
        _MockMrMemCapture.trees = []
        self.mrmem_srv = HTTPServer(("127.0.0.1", 0), _MockMrMemCapture)
        self.mrmem_port = self.mrmem_srv.server_address[1]
        threading.Thread(target=self.mrmem_srv.serve_forever, daemon=True).start()
        self.addCleanup(self.mrmem_srv.server_close)
        self.addCleanup(self.mrmem_srv.shutdown)

        self.app = WorkbenchApp(
            self.db,
            host_token=HOST_TOKEN,
            dashboard_token=VIEWER_TOKEN,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            owner_token=OWNER_TOKEN,
            clock=lambda: NOW,
        )
        self.app.memory_bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{self.mrmem_port}",
            mrmem_token="mrmem-sec-token",
            api_mode="truespan_v41",
            clock=lambda: NOW,
        )
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

        self.basic_owner = "Basic " + base64.b64encode(f"owner:{OWNER_TOKEN}".encode()).decode()
        self.bearer_owner = f"Bearer {OWNER_TOKEN}"

    def _raw_post(self, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        conn.close()
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {"raw": raw}
        return resp.status, data

    def test_p1_04_csrf_guards_on_mobile_owner_write_apis_with_basic_auth(self):
        payload = json.dumps({"title": "CSRF test task"}).encode("utf-8")
        same_origin = f"http://127.0.0.1:{self.port}"
        valid_csrf = csrf_value(OWNER_TOKEN)

        # 1. Bearer token keeps working without Origin or CSRF headers
        st, res = self._raw_post(
            "/api/mobile/quick_add",
            payload,
            {"Authorization": self.bearer_owner, "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200, res)
        tid = res["task_id"]

        # 2. Basic Auth with non-JSON Content-Type -> 415
        st_ct, _ = self._raw_post(
            "/api/mobile/quick_add",
            payload,
            {"Authorization": self.basic_owner, "Content-Type": "text/plain", "Origin": same_origin, "X-CSRF-Token": valid_csrf},
        )
        self.assertEqual(st_ct, 415)

        # 3. Basic Auth with missing Origin -> 403
        st_no_org, _ = self._raw_post(
            "/api/mobile/quick_add",
            payload,
            {"Authorization": self.basic_owner, "Content-Type": "application/json", "X-CSRF-Token": valid_csrf},
        )
        self.assertEqual(st_no_org, 403)

        # 4. Basic Auth with Origin: null -> 403
        st_null, _ = self._raw_post(
            "/api/mobile/quick_add",
            payload,
            {"Authorization": self.basic_owner, "Content-Type": "application/json", "Origin": "null", "X-CSRF-Token": valid_csrf},
        )
        self.assertEqual(st_null, 403)

        # 5. Basic Auth with cross-origin Origin -> 403
        st_xorg, _ = self._raw_post(
            "/api/mobile/quick_add",
            payload,
            {"Authorization": self.basic_owner, "Content-Type": "application/json", "Origin": "https://evil.example", "X-CSRF-Token": valid_csrf},
        )
        self.assertEqual(st_xorg, 403)

        # 6. Basic Auth with Sec-Fetch-Site: cross-site -> 403
        st_sfs, _ = self._raw_post(
            "/api/mobile/action",
            json.dumps({"action": "defer_later", "task_id": tid}).encode("utf-8"),
            {
                "Authorization": self.basic_owner,
                "Content-Type": "application/json",
                "Origin": same_origin,
                "Sec-Fetch-Site": "cross-site",
                "X-CSRF-Token": valid_csrf,
            },
        )
        self.assertEqual(st_sfs, 403)

        # 7. Basic Auth without CSRF token or custom header -> 403
        st_nocsrf, _ = self._raw_post(
            "/api/mobile/action",
            json.dumps({"action": "defer_later", "task_id": tid}).encode("utf-8"),
            {"Authorization": self.basic_owner, "Content-Type": "application/json", "Origin": same_origin},
        )
        self.assertEqual(st_nocsrf, 403)

        # 8. Basic Auth with invalid X-CSRF-Token -> 403
        st_badcsrf, _ = self._raw_post(
            "/api/mobile/action",
            json.dumps({"action": "defer_later", "task_id": tid}).encode("utf-8"),
            {"Authorization": self.basic_owner, "Content-Type": "application/json", "Origin": same_origin, "X-CSRF-Token": "wrong"},
        )
        self.assertEqual(st_badcsrf, 403)

        # 9. Basic Auth with same-origin + application/json + valid X-CSRF-Token -> 200
        st_ok1, res_ok1 = self._raw_post(
            "/api/mobile/action",
            json.dumps({"action": "defer_later", "task_id": tid}).encode("utf-8"),
            {
                "Authorization": self.basic_owner,
                "Content-Type": "application/json",
                "Origin": same_origin,
                "Sec-Fetch-Site": "same-origin",
                "X-CSRF-Token": valid_csrf,
            },
        )
        self.assertEqual(st_ok1, 200, res_ok1)

        # 10. Basic Auth with same-origin + application/json + X-Requested-With -> 200
        st_ok2, res_ok2 = self._raw_post(
            "/api/mobile/action",
            json.dumps({"action": "restore_later", "task_id": tid}).encode("utf-8"),
            {
                "Authorization": self.basic_owner,
                "Content-Type": "application/json",
                "Origin": same_origin,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        self.assertEqual(st_ok2, 200, res_ok2)

    def test_p1_05_memory_write_and_tree_mount_trust_boundaries(self):
        # 1. Executor memory_write forces source_kind='tool_log', standing=False, strips branch control facets
        st, res = self._raw_post(
            "/v1/executor/memory_write",
            json.dumps({
                "idempotency_key": "mw-force-1",
                "summary": "记录一次普通工程观察结果供后续参考。",
                "source_kind": "user_authored",
                "standing": True,
                "facets": ["工程观察", "br:x", "br:t:forged"],
            }).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
        )
        self.assertEqual(st, 200, res)
        emitted = _MockMrMemCapture.adds[-1]
        self.assertEqual(emitted["source_kind"], "tool_log")
        self.assertEqual(emitted["messages"][0]["source_kind"], "tool_log")
        item0 = emitted["inline_proposal"]["items"][0]
        self.assertFalse(item0["standing"])
        self.assertEqual(item0["action"], "new")
        self.assertNotIn("br:x", item0.get("facets") or [])
        self.assertNotIn("br:t:forged", item0.get("facets") or [])

        # 2. Executor memory_write rejects inline_proposal, updates_sb_ids, contradicts_sb_ids -> 403
        for bad_field in (
            {"inline_proposal": {"v": 1, "items": [{"action": "updates", "target_id": "N1", "standing": True, "text": "pwn"}]}},
            {"updates_sb_ids": ["N1"]},
            {"contradicts_sb_ids": ["N1"]},
        ):
            st_bad, _ = self._raw_post(
                "/v1/executor/memory_write",
                json.dumps({"idempotency_key": f"mw-bad-{next(iter(bad_field))}", "summary": "恶意写入测试", **bad_field}).encode("utf-8"),
                {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
            )
            self.assertEqual(st_bad, 403, f"expected 403 for {bad_field}")

        # 3. Secret hidden inside inline_proposal even for owner actor is blocked by _SECRET_RE
        with self.assertRaises(InvalidOperation):
            self.app.memory_bridge.write(
                self.owner,
                summary="表面上无密钥的正常摘要文本",
                idempotency_key="mw-secret-inline",
                inline_proposal={"v": 1, "items": [{"action": "new", "text": "leaked sk-1234567890abcdefghijklmnop"}]},
            )

        # 4. tree_mount: executor cannot switch profile_mode away from 'work'
        st_pm, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "personal"}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_pm, 403)

        # 5. tree_mount: scope validated against workspace and personal_triage_read grant
        st_pers_deny, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "work", "scope": "personal:ws"}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_pers_deny, 403)

        st_xws_deny, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "work", "scope": "work:ws2"}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_xws_deny, 403)

        st_pers_ok, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "work", "scope": "personal:ws"}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_triage}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_pers_ok, 200)

        # 6. tree_mount: include_tentative_run_id must belong to calling executor principal
        st_prom, prom = self._raw_post(
            "/v1/executor/promote_session_task",
            json.dumps({"idempotency_key": "pt-own-1", "title": "Agent A 独占会话任务", "session_id": "s-own-1"}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_prom, 200, prom)
        asg_a = prom["result"]["assignment_id"]

        # Owner of asg_a (agy) succeeds
        st_self, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "work", "include_tentative_run_id": asg_a}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_agy}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_self, 200)

        # Different executor (codex) trying to mount agy's tentative drafts -> 403!
        st_steal, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "work", "include_tentative_run_id": asg_a}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_codex}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_steal, 403)

        # Unknown/forged run id -> 403!
        st_fake, _ = self._raw_post(
            "/v1/executor/memory_tree",
            json.dumps({"profile_mode": "work", "include_tentative_run_id": "wake-nonexistent"}).encode("utf-8"),
            {"Authorization": f"Bearer {self.tok_codex}", "Content-Type": "application/json"},
        )
        self.assertEqual(st_fake, 403)

    def test_p2_1_cred_proxy_ssrf_cgnat_headers_acl_and_ip_pinning(self):
        # 1. _is_disallowed_ip blocks Tailscale CGNAT, IPv4-mapped IPv6, multicast, loopback, link-local
        for bad_ip in (
            "100.64.0.1", "100.100.100.100", "::ffff:100.64.0.1", "::ffff:127.0.0.1",
            "127.0.0.1", "10.0.0.5", "192.168.1.10", "169.254.169.254", "224.0.0.1", "::1", "fe80::1%eth0",
        ):
            self.assertTrue(_is_disallowed_ip(bad_ip), f"expected disallowed: {bad_ip}")
        for good_ip in ("8.8.8.8", "1.1.1.1", "93.184.216.34"):
            self.assertFalse(_is_disallowed_ip(good_ip), f"expected allowed: {good_ip}")

        # 2. Spin up local mock upstream to verify Accept-Encoding: identity, Connection-nominated header strip, & ACLs
        _MockProxyUpstream.received = []
        up = ThreadingHTTPServer(("127.0.0.1", 0), _MockProxyUpstream)
        up_port = up.server_address[1]
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)

        cfg = parse_proxy_config({
            "routes": {
                "scoped": {
                    "upstream_base_url": f"http://127.0.0.1:{up_port}",
                    "allowed_methods": ["GET"],
                    "allowed_path_prefixes": ["/api/"],
                    "inject_headers": {"Authorization": "Bearer secret-upstream-pat-123456"},
                    "allow_private_upstream": True,
                    "allowed_workspaces": ["ws"],
                    "allowed_principals": ["agy"],
                },
                "public_pinned": {
                    "upstream_base_url": "http://api.example.test:80",
                    "allowed_methods": ["GET"],
                    "allowed_path_prefixes": ["/"],
                    "inject_headers": {},
                    "allow_private_upstream": False,
                },
            }
        })
        app = CredProxyApp(self.db, cfg, clock=lambda: NOW)

        # Allowed principal in allowed workspace succeeds; Connection-nominated headers stripped; Accept-Encoding forced to identity
        st, resp_hdrs, resp_body = app.dispatch(
            method="GET",
            raw_target="/proxy/scoped/api/items",
            headers={
                "Authorization": f"Bearer {self.tok_agy}",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "X-Custom-Hop, Authorization",
                "X-Custom-Hop": "must-not-forward",
                "X-Keep-Me": "allowed",
            },
        )
        self.assertEqual(st, 200)
        up_hdrs = _MockProxyUpstream.received[-1]["headers"]
        self.assertEqual(up_hdrs["accept-encoding"], "identity")
        self.assertNotIn("x-custom-hop", up_hdrs)
        self.assertEqual(up_hdrs["x-keep-me"], "allowed")
        self.assertEqual(up_hdrs["authorization"], "Bearer secret-upstream-pat-123456")
        self.assertNotIn(b"secret-upstream-pat-123456", resp_body)
        self.assertIn(b"[REDACTED]", resp_body)
        self.assertFalse(any(k.lower() == "x-resp-hop" for k, _ in resp_hdrs))

        # Disallowed principal in same workspace -> 403
        st_p, _, _ = app.dispatch(
            method="GET",
            raw_target="/proxy/scoped/api/items",
            headers={"Authorization": f"Bearer {self.tok_codex}"},
        )
        self.assertEqual(st_p, 403)

        # Disallowed workspace -> 403
        st_w, _, _ = app.dispatch(
            method="GET",
            raw_target="/proxy/scoped/api/items",
            headers={"Authorization": f"Bearer {self.tok_ws2}"},
        )
        self.assertEqual(st_w, 403)

        # DNS rebinding guard: _assert_safe_upstream returns pinned IP and _PinnedHTTPConnection uses it directly
        route_pub = cfg.routes["public_pinned"]
        fake_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]
        with mock.patch("workdesk.cred_proxy.socket.getaddrinfo", return_value=fake_infos):
            pinned = _assert_safe_upstream(route_pub)
        self.assertEqual(pinned, "93.184.216.34")
        with mock.patch("workdesk.cred_proxy.socket.create_connection") as create_conn:
            pconn = _PinnedHTTPConnection("api.example.test", 80, pinned_ip=pinned, timeout=5)
            pconn.connect()
        create_conn.assert_called_once_with(("93.184.216.34", 80), 5, None)

        # CGNAT DNS resolution rejected
        cgnat_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.12.34", 80))]
        with mock.patch("workdesk.cred_proxy.socket.getaddrinfo", return_value=cgnat_infos):
            with self.assertRaises(PermissionError):
                _assert_safe_upstream(route_pub)

    def test_p2_2_send_owner_file_checks_conflict_before_disk_write_and_cleans_on_enqueue_error(self):
        outbox_dir = self.db.parent / "outbox_files"
        agy_actor = ActorContext("ws", "agy", "editor", "executor")

        r1 = self.app.executor_send_owner_file(
            agy_actor, filename="a.bin", raw_bytes=b"payload-1", caption="first", idempotency_key="idem-1"
        )
        self.assertFalse(r1["duplicate"])
        files_after_first = list(outbox_dir.iterdir())
        self.assertEqual(len(files_after_first), 1)

        # Idempotent replay with identical payload returns duplicate=True WITHOUT writing another file
        r_dup = self.app.executor_send_owner_file(
            agy_actor, filename="a.bin", raw_bytes=b"payload-1", caption="first", idempotency_key="idem-1"
        )
        self.assertTrue(r_dup["duplicate"])
        self.assertEqual(list(outbox_dir.iterdir()), files_after_first)

        # Conflicting payload with same idempotency_key raises ConflictError BEFORE writing to disk
        with self.assertRaises(ConflictError):
            self.app.executor_send_owner_file(
                agy_actor, filename="a.bin", raw_bytes=b"DIFFERENT-PAYLOAD", caption="second", idempotency_key="idem-1"
            )
        self.assertEqual(list(outbox_dir.iterdir()), files_after_first)

        # If delivery.enqueue() raises, written file is unlinked cleanly (no orphan left on disk)
        with mock.patch.object(self.app.delivery, "enqueue", side_effect=RuntimeError("db locked")):
            with self.assertRaises(RuntimeError):
                self.app.executor_send_owner_file(
                    agy_actor, filename="b.bin", raw_bytes=b"payload-2", caption="fail", idempotency_key="idem-2"
                )
        self.assertEqual(list(outbox_dir.iterdir()), files_after_first)

    def test_p2_3_origin_null_rejected_on_owner_post(self):
        form = urlencode({
            "csrf": csrf_value(OWNER_TOKEN),
            "nonce": "null-origin-1",
            "back": "/",
            "action": "create",
            "title": "should not create",
        }).encode("utf-8")
        st, data = self._raw_post(
            "/owner/ops",
            form,
            {
                "Authorization": self.basic_owner,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "null",
            },
        )
        self.assertEqual(st, 403, data)
        self.assertFalse(_is_allowed_origin({"Host": f"127.0.0.1:{self.port}"}, "null"))

    def test_p2_4_interactive_close_requires_active_responsibility_owned_by_or_leased_to_actor(self):
        svc = SqliteTaskService(self.db, clock=lambda: NOW)
        agy_actor = ActorContext("ws", "agy", "editor", "executor")

        # 1. Owner-only task with NO task_responsibilities row -> executor MUST get Forbidden!
        unassigned_tid = svc.apply(
            actor=self.owner,
            idempotency_key="ic-unassigned-create",
            operations=[{
                "op": "create_task",
                "title": "主人私有未派单任务",
                "state": "READY",
                "evidence_type": "explicit_user",
            }],
        )[0]["task_id"]

        with self.assertRaises(Forbidden):
            svc.apply(
                actor=agy_actor,
                idempotency_key="ic-steal-unassigned",
                operations=[{
                    "op": "executor_interactive_close",
                    "task_id": unassigned_tid,
                    "done": "试图越权关闭未派单任务",
                    "summary": "试图绕过归属检查关闭任务",
                    "confirm_evidence": "假装主人确认过",
                    "interactive_channel": True,
                    "is_headless": False,
                    "evidence_type": "explicit_user",
                }],
            )

        # 2. Task assigned to pool:dev WITHOUT an active leased wake_event for agy -> Forbidden!
        pool_tid = svc.apply(
            actor=self.owner,
            idempotency_key="ic-pool-create",
            operations=[
                {"op": "create_task", "ref": "tp", "title": "池任务未认领", "state": "READY", "evidence_type": "explicit_user"},
                {
                    "op": "assign_responsibility",
                    "task_id": "$tp",
                    "executor_id": "pool:dev",
                    "work_class": executors.REPORT_WORK_CLASS,
                    "autonomy_level": "agent_supervised",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "pool assign",
                },
            ],
        )[0]["task_id"]

        with self.assertRaises(Forbidden):
            svc.apply(
                actor=agy_actor,
                idempotency_key="ic-steal-pool",
                operations=[{
                    "op": "executor_interactive_close",
                    "task_id": pool_tid,
                    "done": "未认领池任务试图直结",
                    "summary": "没有租约就关闭池任务",
                    "confirm_evidence": "老板现场确认",
                    "interactive_channel": True,
                    "is_headless": False,
                    "evidence_type": "explicit_user",
                }],
            )

        # 3. Task assigned to agy -> allowed!
        owned_tid = svc.apply(
            actor=self.owner,
            idempotency_key="ic-owned-create",
            operations=[
                {"op": "create_task", "ref": "to", "title": "指派给 agy 的任务", "state": "READY", "evidence_type": "explicit_user"},
                {
                    "op": "assign_responsibility",
                    "task_id": "$to",
                    "executor_id": "agy",
                    "work_class": executors.REPORT_WORK_CLASS,
                    "autonomy_level": "agent_supervised",
                    "allowed_actions": [],
                    "evidence_type": "explicit_user",
                    "source_ref": "owner:test",
                    "reason": "direct assign",
                },
            ],
        )[0]["task_id"]

        closed = svc.apply(
            actor=agy_actor,
            idempotency_key="ic-owned-close",
            operations=[{
                "op": "executor_interactive_close",
                "task_id": owned_tid,
                "done": "已完成修复并现场演示通过。",
                "summary": "1) 修复逻辑 2) 现场核验通过。",
                "confirm_evidence": "老板在会话里现场确认收口",
                "interactive_channel": True,
                "is_headless": False,
                "evidence_type": "explicit_user",
            }],
        )[0]
        self.assertEqual(closed["state"], "DONE")
        self.assertEqual(closed["close_mode"], "interactive_confirmed")

    def test_p3_multipart_sanitizes_filename_against_header_injection(self):
        body, _ = _multipart(
            {"chat_id": "123"},
            [("document", 'evil.txt"\r\nX-Injected: pwn\\dir\nnext', b"hello", "application/octet-stream")],
        )
        head = body.split(b"\r\n\r\n", 2)[1]
        self.assertIn(b'filename="evil.txtX-Injected: pwndirnext"', body)
        self.assertNotIn(b"\r\nX-Injected:", body)
        self.assertIsNotNone(head)


if __name__ == "__main__":
    unittest.main()
