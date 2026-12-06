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
    def test_list_of_paths_assigns_kinds_by_suffix(self):
        got = _normalize_attachments(["/tmp/a.png", "/tmp/b.pdf", "/tmp/c.JPG"])
        self.assertEqual(got, [
            {"kind": "photo", "path": "/tmp/a.png"},
            {"kind": "document", "path": "/tmp/b.pdf"},
            {"kind": "photo", "path": "/tmp/c.JPG"},
        ])

    def test_explicit_kind_wins(self):
        got = _normalize_attachments([{"kind": "document", "path": "/tmp/x.png", "name": "x.png"}])
        self.assertEqual(got, [{"kind": "document", "path": "/tmp/x.png", "name": "x.png"}])

    def test_lifts_local_image_from_artifact_ref_when_no_attachments(self):
        got = _normalize_attachments(None, artifact_ref="/tmp/screenshot.PNG")
        self.assertEqual(got, [{"kind": "photo", "path": "/tmp/screenshot.PNG"}])

    def test_http_artifact_ref_is_not_an_attachment(self):
        self.assertEqual(_normalize_attachments(None, artifact_ref="https://example.com/x.png"), [])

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


if __name__ == "__main__":
    unittest.main()
