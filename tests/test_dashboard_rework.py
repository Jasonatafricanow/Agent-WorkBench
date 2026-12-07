"""Dashboard rework (2026-12-06) regression tests.
- unknown_outcomes shows humanized labels, not raw 'human_action_completed · wake-xxx'
- _normalize_attachments picks sendPhoto vs sendDocument from path suffix
- the four public pages (/, /calendar, /timeline, /projects) all carry the shared masthead + tabs
- narrow-screen CSS switches `.mail` to single column at ≤1000px so the rail stops being squeezed
"""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.dashboard import render_calendar, render_dashboard, render_projects, render_timeline
from workdesk.task_service import _normalize_attachments

NOW = "2026-12-06T13:00:00Z"


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "wb.sqlite"
        init_database(self.db)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany("INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                          [("owner", "Owner", "human", NOW), ("agent", "Agent", "agent", NOW)])
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','W','owner','Asia/Shanghai',?)", (NOW,))
            c.executemany("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                          [("owner", "owner"), ("agent", "editor")])
            c.execute("""INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,version,created_at,updated_at)
                         VALUES('t1','ws','owner','Task One','DOING',2,1,?,?)""", (NOW, NOW))
            c.execute("""INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                         VALUES('wake-abc','ws','t1','workbench.resume','ev1','human_action_completed',
                                'workdesk://ws/humans/hum-1','unknown',?,?)""", (NOW, NOW))
            c.execute("""INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                         VALUES('wake-def','ws','t1','workbench.approval','ev2','approval_decided',
                                'workdesk://ws/apr/apr-1','unknown',?,?)""", (NOW, NOW))
        self.svc = SqliteTaskService(self.db, clock=lambda: NOW)
        self.actor = ActorContext("ws", "owner", "owner", "cli")


class UnknownOutcomesHumanizeTests(Fixture):
    def test_wake_xxx_id_is_not_shown_to_the_owner(self):
        html = render_dashboard(self.svc, self.actor, str(self.db), NOW)
        # The raw event id used to appear as "human_action_completed · wake-abc" — never again.
        self.assertNotIn("wake-abc", html)
        self.assertNotIn("wake-def", html)
        self.assertNotIn("human_action_completed", html)
        self.assertNotIn("approval_decided", html)

    def test_shows_plain_chinese_label_and_hint(self):
        html = render_dashboard(self.svc, self.actor, str(self.db), NOW)
        self.assertIn("结果不明、需要核对", html)
        self.assertIn("你答复过后的自动续跑", html)
        self.assertIn("审批有结论后的自动续跑", html)
        self.assertIn("没有确认是否结单", html)


class AttachmentNormalizationTests(unittest.TestCase):
    def test_bare_paths_are_rejected_by_default_and_allowed_only_explicitly(self):
        self.assertEqual(_normalize_attachments(["/tmp/a.png", "/tmp/b.pdf", {"kind": "photo", "path": "/etc/passwd"}]), [])
        got = _normalize_attachments(["/tmp/a.png", "/tmp/b.pdf", "/tmp/c.JPG"], allow_paths=True)
        self.assertEqual(got, [
            {"kind": "photo", "path": "/tmp/a.png"},
            {"kind": "document", "path": "/tmp/b.pdf"},
            {"kind": "photo", "path": "/tmp/c.JPG"},
        ])

    def test_explicit_kind_wins_when_paths_allowed(self):
        got = _normalize_attachments([{"kind": "document", "path": "/tmp/x.png", "name": "x.png"}], allow_paths=True)
        self.assertEqual(got, [{"kind": "document", "path": "/tmp/x.png", "name": "x.png"}])

    def test_inline_bytes_b64_passes_through_without_a_path(self):
        got = _normalize_attachments([{"kind": "photo", "bytes_b64": "ZmFrZQ==", "name": "work.png"}])
        self.assertEqual(got, [{"kind": "photo", "bytes_b64": "ZmFrZQ==", "name": "work.png"}])

    def test_inline_bytes_name_suffix_infers_kind_when_unset(self):
        got = _normalize_attachments([{"bytes_b64": "ZmFrZQ==", "name": "x.pdf"}])
        self.assertEqual(got[0]["kind"], "document")

    def test_oversize_inline_bytes_is_dropped_not_truncated(self):
        # A screenshot bigger than the per-item cap is dropped rather than silently truncated;
        # the dispatcher would then fall back to a plain-text notice.
        huge = "A" * 500_000
        self.assertEqual(_normalize_attachments([{"kind": "photo", "bytes_b64": huge}]), [])


class PublicPagesCarryMastheadTests(Fixture):
    def test_four_pages_all_render_the_shared_sheet(self):
        pages = {
            "/": render_dashboard(self.svc, self.actor, str(self.db), NOW),
            "/calendar": render_calendar(self.svc, self.actor, str(self.db), NOW),
            "/timeline": render_timeline(self.svc, self.actor, str(self.db), NOW),
            "/projects": render_projects(self.svc, self.actor, str(self.db), NOW),
        }
        for path, html in pages.items():
            # Every page has the family hub bar and a tabbed nav inside it
            self.assertIn("pb-hub", html, path)
            self.assertIn("<nav", html, path)
        # /, /calendar, /timeline, /projects should carry the WORKBENCH eyebrow + big date masthead;
        # the work pane uses the inner variant .wd-mast-inner, the others the shared .wd-mast class.
        self.assertIn("wd-mast", pages["/calendar"])
        self.assertIn("2026/12/06", pages["/calendar"])
        self.assertIn("wd-mast-inner", pages["/"])
        self.assertIn("WORKBENCH", pages["/projects"])
        self.assertIn("wd-mast", pages["/timeline"])

    def test_narrow_screen_breakpoint_raised_to_1000px(self):
        # The rail used to get squeezed to one char at ~800px because the breakpoint sat at 860px.
        # Raising it to 1000px makes `.mail` stack earlier so the left column never crowds the group label.
        html = render_dashboard(self.svc, self.actor, str(self.db), NOW)
        self.assertIn("@media (max-width:1000px)", html)
        # And the rail itself keeps the group label on one line.
        self.assertIn("word-break:keep-all", html)

    def test_all_owner_pages_unified_onto_sheet_page_and_fixes_applied(self):
        from workdesk.dashboard import render_life, render_schedules, render_task
        from workdesk.device_ui import render as render_devices
        from workdesk.governance_ui import render as render_governance
        from workdesk.owner_ui import quick_add_form, task_panel
        from zoneinfo import ZoneInfo

        pages = {
            "/schedules": render_schedules(self.svc, self.actor, str(self.db), NOW, owner=True, owner_csrf="tok"),
            "/life": render_life(self.actor, str(self.db), NOW, None, owner=True),
            "/devices": render_devices(str(self.db), self.actor, NOW, "tok", ""),
            "/governance": render_governance(str(self.db), self.actor, NOW, "tok", ""),
        }
        for path, html in pages.items():
            self.assertIn("wd-sheet", html, path)
            self.assertIn("wd-spine", html, path)
            self.assertIn("wd-mast", html, path)
            self.assertIn("input[type=hidden]{display:none!important}", html, path)

        # Inline <script> DOM bindings on /devices and /governance remain intact under _sheet_page.
        self.assertIn("id=device-request", pages["/devices"])
        self.assertIn("id=device-clients", pages["/devices"])
        self.assertIn("id=device-choose", pages["/devices"])
        self.assertIn("getElementById('device-request')", pages["/devices"])
        self.assertIn("id=wb-csv-box", pages["/governance"])
        self.assertIn("wbLoadCsv(this)", pages["/governance"])
        self.assertIn("getElementById('wb-csv-box')", pages["/governance"])

        # Task page has mobile-rail-fold, wd-cols has-sel, no dead .mail.has-sel, and unique datalists.
        task_html = render_task(
            self.svc, self.actor, str(self.db), "t1", NOW,
            owner_html=quick_add_form("tok", people=[("p1", "Alice")]),
            owner_panel=lambda t, slot, tz: task_panel("tok", dict(t, people=[("p1", "Alice")]), slot, tz),
            owner_csrf="tok",
        )
        self.assertIn("wd-cols has-sel", task_html)
        self.assertIn("mobile-rail-fold", task_html)
        self.assertNotIn(".mail.has-sel", task_html)
        self.assertIn("id=wb-holders-quick", task_html)
        self.assertIn("id=wb-holders-hand", task_html)
        self.assertEqual(task_html.count("id=wb-holders-quick"), 1)
        self.assertEqual(task_html.count("id=wb-holders-hand"), 1)

        # Calendar supports 'today' pill
        cal_today = render_calendar(self.svc, self.actor, str(self.db), NOW, range_kind="today")
        self.assertIn("range=today", cal_today)
        self.assertIn(">今天<", cal_today)

    def test_base_path_subpath_routing_links_and_redirects(self):
        import base64
        import json
        import os
        import threading
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from urllib.parse import urlencode
        from workdesk.http_api import WorkbenchApp, make_handler
        from workdesk.identity import bind_identity
        from workdesk.owner_ui import csrf_value

        bind_identity(self.db, provider="telegram", bot_id="workbot", external_user_id="1001", principal_id="owner")
        owner_tok = "owner-subpath-token-12345"
        status_tok = "status-subpath-token-12345"
        app = WorkbenchApp(self.db, host_token="h" * 32, dashboard_token="v" * 20,
                           dashboard_workspace="ws", dashboard_principal="owner",
                           owner_token=owner_tok, status_token=status_tok, clock=lambda: NOW)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        auth = "Basic " + base64.b64encode(f"owner:{owner_tok}".encode()).decode()

        with mock.patch.dict(os.environ, {"WORKBENCH_BASE_PATH": "/app/workbench/"}):
            # 1. Unprefixed loopback calls continue working alongside WORKBENCH_BASE_PATH.
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/healthz")
            r_h = conn.getresponse()
            self.assertEqual((r_h.status, json.loads(r_h.read())["ok"]), (200, True))
            conn.request("GET", "/status/v1", headers={"Authorization": f"Bearer {status_tok}"})
            r_s = conn.getresponse()
            self.assertEqual(r_s.status, 200)
            r_s.read()
            conn.request("POST", "/v1/tools/list_tasks",
                         body=json.dumps({"workspace_id": "ws", "identity": {"provider": "telegram", "bot_id": "workbot", "external_user_id": "1001"}}).encode(),
                         headers={"Authorization": "Bearer " + "h" * 32, "Content-Type": "application/json"})
            r_api = conn.getresponse()
            self.assertEqual((r_api.status, json.loads(r_api.read())["ok"]), (200, True))
            conn.close()

            # 2. Prefixed Web routes & form POST -> 303 Location stay inside /app/workbench.
            for subpath in ("/app/workbench/", "/app/workbench/calendar", "/app/workbench/devices",
                            "/app/workbench/governance", "/app/workbench/schedules", "/app/workbench/task/t1"):
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", subpath, headers={"Authorization": auth})
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                conn.close()
                self.assertEqual(resp.status, 200, subpath)
                self.assertIn("href='/app/workbench/calendar'", body, subpath)
                if subpath == "/app/workbench/calendar":
                    self.assertIn("action='/app/workbench/calendar'", body, subpath)
                else:
                    self.assertIn("action='/app/workbench/owner/ops'", body, subpath)

            form = urlencode({"csrf": csrf_value(owner_tok), "nonce": "bp1", "back": "/task/t1",
                              "action": "focus", "slot": "NOW", "task_id": "t1"}).encode()
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/app/workbench/owner/ops", body=form, headers={
                "Authorization": auth, "Content-Type": "application/x-www-form-urlencoded",
                "Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
            })
            resp = conn.getresponse()
            loc = resp.getheader("Location") or ""
            conn.close()
            self.assertEqual(resp.status, 303)
            self.assertTrue(loc.startswith("/app/workbench/task/t1?"), loc)

    def test_web_renders_inline_b64_attachments_on_owner_and_requester_views(self):
        import base64
        import json
        from workdesk import executors, views
        from workdesk.dashboard import render_inline_attachments, render_task
        from workdesk.profiles import DelegationProfileAdmin
        from workdesk.requester_ui import render_requester_dashboard

        # Strict raster MIME whitelist: reject SVG and HTML even if disguised as kind='photo' / '.png'.
        svg_b64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>").decode("ascii")
        html_b64 = base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii")
        bad_render = render_inline_attachments([
            {"kind": "photo", "name": "evil.svg", "bytes_b64": svg_b64},
            {"kind": "photo", "name": "evil.html", "bytes_b64": html_b64},
            {"kind": "photo", "name": "disguised.png", "bytes_b64": svg_b64},
        ])
        self.assertEqual(bad_render, "")
        self.assertNotIn("image/svg+xml", bad_render)
        self.assertNotIn("text/html", bad_render)

        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO principals(id,display_name,kind,created_at) VALUES('gao','高老师','human',?)", (NOW,))
            c.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws','gao','requester')")
        DelegationProfileAdmin(self.db).publish(
            owner=self.actor, work_class=executors.REPORT_WORK_CLASS,
            max_autonomy_level="agent_supervised", allowed_actions=[])
        executors.register(self.db, "ws", "agy", "Antigravity (agy)", "T" * 40)
        res = self.svc.apply(actor=self.actor, idempotency_key="att-web-mk", operations=[
            {"op": "create_task", "ref": "t", "title": "截图验收单", "state": "READY", "requester_id": "gao",
             "evidence_type": "explicit_user", "source_ref": "owner:t", "reason": "r"},
            {"op": "assign_responsibility", "task_id": "$t", "executor_id": "agy",
             "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
             "allowed_actions": [], "evidence_type": "explicit_user", "source_ref": "owner:t", "reason": "a"},
        ])
        tid, aid = res[0]["task_id"], res[1]["wake_event_id"]
        exec_actor = ActorContext("ws", "agy", "editor", "executor")
        self.svc.apply(actor=exec_actor, idempotency_key="att-web-c", operations=[
            {"op": "executor_receipt", "assignment_id": aid, "action": "claim", "evidence_type": "system"},
        ])
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nPREVIEW").decode("ascii")
        self.svc.apply(actor=exec_actor, idempotency_key="att-web-dlv", operations=[
            {"op": "executor_submit_deliverable", "assignment_id": aid, "title": "首页截图",
             "artifact_ref": "https://nas.local/shot.png", "evidence_type": "reported_third_party",
             "attachments": [{"kind": "photo", "name": "shot.png", "bytes_b64": png_b64}]},
            {"op": "executor_ask_human", "assignment_id": aid, "question": "请看图确认", "target": "requester",
             "evidence_type": "reported_third_party",
             "attachments": [{"kind": "photo", "name": "qshot.png", "bytes_b64": png_b64}]},
        ])
        # overview() and timeline() must NEVER pull base64 blobs from request_json / after_json!
        ov_json = json.dumps(self.svc.overview(actor=self.actor, limit=50))
        tl_json = json.dumps(views.timeline(str(self.db), actor=self.actor, start="2026-12-01T00:00:00Z", end="2026-12-10T00:00:00Z"))
        self.assertNotIn(png_b64, ov_json)
        self.assertNotIn(png_b64, tl_json)

        owner_html = render_task(self.svc, self.actor, str(self.db), tid, NOW, owner_csrf="tok")
        self.assertIn(f"data:image/png;base64,{png_b64}", owner_html)
        self.assertIn("class=att-thumb", owner_html)

        gao = ActorContext("ws", "gao", "requester", "requester")
        gao_html = render_requester_dashboard(self.svc, gao, str(self.db), NOW, selected=tid, csrf="rc")
        self.assertIn(f"data:image/png;base64,{png_b64}", gao_html)
        self.assertIn("qshot.png", gao_html)
        self.assertIn("shot.png", gao_html)


if __name__ == "__main__":
    unittest.main()
