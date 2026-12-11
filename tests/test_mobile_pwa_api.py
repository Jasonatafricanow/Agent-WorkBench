"""Tests for WorkBench PWA assets, mobile layout markers (zero-JS), and Owner Mobile JSON API."""
import base64
import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from test_framework import Base

from workdesk.http_api import WorkbenchApp, make_handler

OWNER_TOKEN = "o" * 24
VIEWER_TOKEN = "d" * 20


class MobilePwaAndApiTests(Base):
    def setUp(self):
        super().setUp()
        self._prev_forms = os.environ.get("WORKBENCH_LAN_ALLOW_FORMS")
        os.environ["WORKBENCH_LAN_ALLOW_FORMS"] = "1"
        self.addCleanup(self._restore_env)
        self.app = WorkbenchApp(
            self.db,
            host_token="t" * 32,
            dashboard_token=VIEWER_TOKEN,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            clock=self.clock,
            owner_token=OWNER_TOKEN,
        )
        # Simulate LAN listener (host_api=False, WORKBENCH_LAN_ALLOW_FORMS=1) exactly like NAS :8791!
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app, host_api=False))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.owner_bearer = f"Bearer {OWNER_TOKEN}"
        self.owner_basic = "Basic " + base64.b64encode(b"owner:" + OWNER_TOKEN.encode()).decode()
        self.viewer_bearer = f"Bearer {VIEWER_TOKEN}"

    def _restore_env(self):
        if self._prev_forms is None:
            os.environ.pop("WORKBENCH_LAN_ALLOW_FORMS", None)
        else:
            os.environ["WORKBENCH_LAN_ALLOW_FORMS"] = self._prev_forms

    def _req(self, method: str, path: str, body: dict | None = None, auth: str | None = None):
        headers = {}
        if auth:
            headers["Authorization"] = auth
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def test_pwa_manifest_icons_and_zero_js_mobile_chrome(self):
        st, ct, raw = self._req("GET", "/manifest.webmanifest")
        self.assertEqual(st, 200)
        self.assertIn("manifest+json", ct)
        m = json.loads(raw.decode("utf-8"))
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["short_name"], "工作台")

        st_svg, ct_svg, svg = self._req("GET", "/icon.svg")
        self.assertEqual(st_svg, 200)
        self.assertIn("image/svg+xml", ct_svg)
        self.assertIn(b"<svg", svg)

        st_png, ct_png, png = self._req("GET", "/icon-192.png")
        self.assertEqual(st_png, 200)
        self.assertIn("image/png", ct_png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        st_home, _, html_bytes = self._req("GET", "/", auth=self.owner_basic)
        self.assertEqual(st_home, 200)
        html = html_bytes.decode("utf-8")
        self.assertIn("manifest.webmanifest", html)
        self.assertIn("wb-mob-nav", html)
        self.assertIn("mob-quick-add", html)
        self.assertNotIn("<script", html)

    def test_mobile_json_api_auth_and_end_to_end_flows(self):
        # Unauthenticated & viewer tokens MUST be rejected with 401
        self.assertEqual(self._req("GET", "/api/mobile/today")[0], 401)
        self.assertEqual(self._req("GET", "/api/mobile/today", auth=self.viewer_bearer)[0], 401)
        self.assertEqual(self._req("POST", "/api/mobile/quick_add", {"title": "x"}, auth=self.viewer_bearer)[0], 401)

        # Quick add with focus_now=True
        st, _, raw = self._req("POST", "/api/mobile/quick_add", {
            "title": "手机端测试焦点任务", "focus_now": True, "priority": 1,
        }, auth=self.owner_bearer)
        self.assertEqual(st, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertTrue(res["ok"])
        tid1 = res["task_id"]
        self.assertEqual(res["today"]["now_slot"]["id"], tid1)

        # Quick add regular task -> lands in next_items
        st2, _, raw2 = self._req("POST", "/api/mobile/quick_add", {
            "title": "稍后处理的手机任务", "priority": 2,
        }, auth=self.owner_bearer)
        self.assertEqual(st2, 200)
        tid2 = json.loads(raw2.decode("utf-8"))["task_id"]

        # Defer later -> moves from next_items to deferred_items
        st3, _, raw3 = self._req("POST", "/api/mobile/action", {
            "action": "defer_later", "task_id": tid2,
        }, auth=self.owner_bearer)
        self.assertEqual(st3, 200)
        res3 = json.loads(raw3.decode("utf-8"))
        self.assertIn(tid2, [x["id"] for x in res3["today"]["deferred_items"]])
        self.assertNotIn(tid2, [x["id"] for x in res3["today"]["next_items"]])

        # Restore later -> back in next_items
        st4, _, raw4 = self._req("POST", "/api/mobile/action", {
            "action": "restore_later", "task_id": tid2,
        }, auth=self.owner_bearer)
        self.assertEqual(st4, 200)
        res4 = json.loads(raw4.decode("utf-8"))
        self.assertIn(tid2, [x["id"] for x in res4["today"]["next_items"]])

        # Done -> closes NOW task and clears now_slot
        st5, _, raw5 = self._req("POST", "/api/mobile/action", {
            "action": "done", "task_id": tid1,
        }, auth=self.owner_bearer)
        self.assertEqual(st5, 200)
        res5 = json.loads(raw5.decode("utf-8"))
        self.assertIsNone(res5["today"]["now_slot"])

        # Timeline default chronological feed renders day grouping, merges bursts, and keeps view=tasks option
        st_tl, _, tl_bytes = self._req("GET", "/timeline", auth=self.owner_basic)
        self.assertEqual(st_tl, 200)
        tl_html = tl_bytes.decode("utf-8")
        self.assertIn("tl-day-head", tl_html)
        self.assertIn("按时间流", tl_html)
        self.assertIn("按任务串线", tl_html)
        self.assertIn("手机端测试焦点任务", tl_html)
        self.assertNotIn("<script", tl_html)

        st_tl2, _, tl2_bytes = self._req("GET", "/timeline?view=tasks", auth=self.owner_basic)
        self.assertEqual(st_tl2, 200)
        self.assertIn("按任务归档回顾", tl2_bytes.decode("utf-8"))
