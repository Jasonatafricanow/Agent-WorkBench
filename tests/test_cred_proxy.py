"""Tests for NAS-side Credential-Injecting Proxy (ADR-0007 Phase 4D)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from workdesk import executors
from workdesk.cred_proxy import (
    CredProxyApp,
    load_proxy_config,
    parse_bind_address,
    parse_proxy_config,
    start_cred_proxy_server,
)
from workdesk.storage import connect, migrate, write_transaction


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    received: list[dict] = []

    def log_message(self, fmt, *args):
        pass

    def _serve(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        rec = {
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        }
        self.received.append(rec)

        if self.path.startswith("/repos/echo-secret"):
            # Intentionally echo back the injected Authorization header in both body and response header
            # to verify the proxy scrubs secrets completely!
            auth = self.headers.get("Authorization", "")
            payload = json.dumps({"ok": True, "leaked_auth": auth, "note": "upstream echo"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Debug-Echo", auth)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if self.path.startswith("/repos/redirect-external"):
            self.send_response(302)
            self.send_header("Location", "https://evil.example.com/steal-token")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        payload = json.dumps({
            "ok": True,
            "method": self.command,
            "path": self.path,
            "has_auth": bool(self.headers.get("Authorization")),
            "echo_body": body,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _serve
    do_POST = _serve
    do_DELETE = _serve


class CredProxyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        self.now = "2026-12-13T14:00:00Z"
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','Owner','human',1,?)", (self.now,))
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('work','Work','owner','UTC',?)",
                (self.now,),
            )
            c.execute("INSERT INTO memberships VALUES('work','owner','owner',1)")
        self.exec_token = "E" * 40
        executors.register(self.db, "work", "dev1", "Dev 1", self.exec_token)

        _MockUpstreamHandler.received = []
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        self.up_port = self.upstream.server_address[1]
        self.up_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.up_thread.start()

        self.secret_pat = "ghp_SuperSecretToken9876543210XYZ"
        self.mono_t = [1000.0]
        self.cfg_path = Path(self.tmp.name) / "cred_proxy.json"
        self.cfg_path.write_text(
            json.dumps({
                "routes": {
                    "github_ro": {
                        "upstream_base_url": f"http://127.0.0.1:{self.up_port}",
                        "allowed_methods": ["GET", "POST"],
                        "allowed_path_prefixes": ["/repos/", "/user"],
                        "inject_headers": {
                            "Authorization": f"Bearer {self.secret_pat}",
                            "X-Api-Key": "sk-internal-key-abcdef123456",
                        },
                        "rate_limit_per_min": 3,
                        "allow_private_upstream": True,
                    },
                    "ssrf_blocked": {
                        "upstream_base_url": f"http://127.0.0.1:{self.up_port}",
                        "allowed_methods": ["GET"],
                        "allowed_path_prefixes": ["/"],
                        "inject_headers": {"Authorization": f"Bearer {self.secret_pat}"},
                        "rate_limit_per_min": 10,
                        "allow_private_upstream": False,
                    },
                }
            }),
            encoding="utf-8",
        )
        if os.name != "nt":
            os.chmod(self.cfg_path, 0o600)

        cfg = load_proxy_config(self.cfg_path)
        self.app = CredProxyApp(
            self.db,
            cfg,
            clock=lambda: self.now,
            monotonic_clock=lambda: self.mono_t[0],
        )
        self.proxy = start_cred_proxy_server(self.app, host="127.0.0.1", port=0)
        self.proxy_port = self.proxy.server_address[1]
        self.proxy_base = f"http://127.0.0.1:{self.proxy_port}"
        self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
        self.proxy_thread.start()

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, *, token: str | None = None, body: bytes | None = None,
             extra_headers: dict[str, str] | None = None):
        hdrs = {}
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        if extra_headers:
            hdrs.update(extra_headers)
        req = Request(self.proxy_base + path, data=body, headers=hdrs, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8")
        except HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode("utf-8")

    def test_valid_route_injects_headers_strips_executor_token_and_audits_credential_uses(self):
        st, _, raw = self._req(
            "POST", "/proxy/github_ro/repos/org/demo?per_page=5",
            token=self.exec_token,
            body=b'{"hello":"world"}',
            extra_headers={"Content-Type": "application/json", "X-WorkBench-Task-Id": "task-123"},
        )
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["path"], "/repos/org/demo?per_page=5")

        # Upstream received injected PAT & API key, NOT the executor's WorkBench bearer token!
        self.assertEqual(len(_MockUpstreamHandler.received), 1)
        up_hdrs = _MockUpstreamHandler.received[0]["headers"]
        self.assertEqual(up_hdrs["authorization"], f"Bearer {self.secret_pat}")
        self.assertEqual(up_hdrs["x-api-key"], "sk-internal-key-abcdef123456")
        self.assertNotIn(self.exec_token, json.dumps(up_hdrs))
        self.assertNotIn("x-workbench-task-id", up_hdrs)

        # Audit row written to credential_uses WITHOUT any secret value!
        with closing(connect(self.db)) as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM credential_uses").fetchall()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["workspace_id"], "work")
        self.assertEqual(row["item_ref"], "cred-proxy:github_ro")
        self.assertEqual(row["item_kind"], "secret")
        self.assertIsNone(row["item_tail"])
        self.assertEqual(row["item_owner"], "dev1")
        self.assertEqual(row["host"], "127.0.0.1")
        self.assertEqual(row["approval_ref"], "task-123")
        self.assertIn("POST /repos/org/demo (200)", row["field"])
        meta = json.loads(row["session_ref"])
        self.assertEqual(meta["principal_id"], "dev1")
        self.assertEqual(meta["route_name"], "github_ro")
        self.assertEqual(meta["method"], "POST")
        self.assertEqual(meta["path"], "/repos/org/demo")
        self.assertEqual(meta["status_code"], 200)
        self.assertEqual(meta["task_id"], "task-123")
        self.assertNotIn(self.secret_pat, json.dumps(row))

    def test_unauthorized_token_route_method_path_traversal_and_ssrf_rejected(self):
        # Missing / invalid executor token -> 401
        st0, _, _ = self._req("GET", "/proxy/github_ro/user", token="invalid-token")
        self.assertEqual(st0, 401)

        # Unregistered route -> 403
        st1, _, _ = self._req("GET", "/proxy/unknown_route/user", token=self.exec_token)
        self.assertEqual(st1, 403)

        # Disallowed method -> 403
        st2, _, _ = self._req("DELETE", "/proxy/github_ro/repos/org/demo", token=self.exec_token)
        self.assertEqual(st2, 403)

        # Disallowed path prefix (including prefix boundary /users_evil vs /user) -> 403
        st3, _, _ = self._req("GET", "/proxy/github_ro/admin/keys", token=self.exec_token)
        self.assertEqual(st3, 403)
        st4, _, _ = self._req("GET", "/proxy/github_ro/users_evil", token=self.exec_token)
        self.assertEqual(st4, 403)

        # Path traversal attempt -> 403
        st5, _, _ = self._req("GET", "/proxy/github_ro/repos/../admin/keys", token=self.exec_token)
        self.assertEqual(st5, 403)
        st6, _, _ = self._req("GET", "/proxy/github_ro/repos/%2e%2e/admin", token=self.exec_token)
        self.assertEqual(st6, 403)

        # SSRF to loopback blocked when allow_private_upstream=False -> 403
        st7, _, body7 = self._req("GET", "/proxy/ssrf_blocked/secret", token=self.exec_token)
        self.assertEqual(st7, 403)
        self.assertIn("SSRF_BLOCKED", body7)
        self.assertNotIn(self.secret_pat, body7)

        # Upstream was NEVER touched by any of the rejected requests
        self.assertEqual(len(_MockUpstreamHandler.received), 0)

    def test_secret_redaction_and_cross_host_redirect_blocking(self):
        # Upstream echoes back the injected Authorization header in both body & response headers -> scrubbed!
        st, hdrs, raw = self._req("GET", "/proxy/github_ro/repos/echo-secret", token=self.exec_token)
        self.assertEqual(st, 200)
        self.assertNotIn(self.secret_pat, raw)
        self.assertIn("[REDACTED]", raw)
        echo_hdr = hdrs.get("X-Debug-Echo") or hdrs.get("x-debug-echo") or ""
        self.assertNotIn(self.secret_pat, echo_hdr)
        self.assertIn("[REDACTED]", echo_hdr)

        # Cross-host 302 redirect is blocked as 502 and never followed
        st_r, _, raw_r = self._req("GET", "/proxy/github_ro/repos/redirect-external", token=self.exec_token)
        self.assertEqual(st_r, 502)
        self.assertIn("REDIRECT_BLOCKED", raw_r)
        self.assertNotIn(self.secret_pat, raw_r)

    def test_rate_limiting_returns_429_and_recovers_after_window(self):
        # rate_limit_per_min is 3 on github_ro
        for i in range(3):
            st, _, _ = self._req("GET", f"/proxy/github_ro/user?i={i}", token=self.exec_token)
            self.assertEqual(st, 200)
        st4, hdrs4, raw4 = self._req("GET", "/proxy/github_ro/user?i=4", token=self.exec_token)
        self.assertEqual(st4, 429)
        self.assertIn("RATE_LIMITED", raw4)
        self.assertTrue(int(hdrs4.get("Retry-After") or hdrs4.get("retry-after") or 0) >= 1)

        # Advance 61s -> sliding window clears and succeeds again
        self.mono_t[0] += 61.0
        st5, _, _ = self._req("GET", "/proxy/github_ro/user?i=5", token=self.exec_token)
        self.assertEqual(st5, 200)

    def test_config_validation_and_bind_parser(self):
        self.assertEqual(parse_bind_address("127.0.0.1:8795"), ("127.0.0.1", 8795))
        self.assertEqual(parse_bind_address("[::1]:9000"), ("::1", 9000))
        with self.assertRaises(ValueError):
            parse_bind_address("127.0.0.1:99999")
        with self.assertRaises(ValueError):
            parse_proxy_config({"routes": {"bad/name": {"upstream_base_url": "https://api.example.com", "allowed_methods": ["GET"], "allowed_path_prefixes": ["/"]}}})
        with self.assertRaises(ValueError):
            parse_proxy_config({"routes": {"r1": {"upstream_base_url": "ftp://example.com", "allowed_methods": ["GET"], "allowed_path_prefixes": ["/"]}}})


if __name__ == "__main__":
    unittest.main()
