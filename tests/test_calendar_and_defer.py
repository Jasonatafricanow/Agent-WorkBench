"""Tests for Today-pane '之后做' defer/restore and interactive Calendar month/day + future/fixed scheduling."""
import base64
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from test_framework import Base

from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.owner_ui import csrf_value

OWNER_TOKEN = "o" * 24
VIEWER_TOKEN = "d" * 20


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class CalendarAndDeferTests(Base):
    def setUp(self):
        super().setUp()
        self.app = WorkbenchApp(
            self.db,
            host_token="t" * 32,
            dashboard_token=VIEWER_TOKEN,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            clock=self.clock,
            owner_token=OWNER_TOKEN,
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.owner_auth = "Basic " + base64.b64encode(b"me:" + OWNER_TOKEN.encode()).decode()
        self.viewer_auth = "Basic " + base64.b64encode(b"me:" + VIEWER_TOKEN.encode()).decode()
        self.opener = urllib.request.build_opener(NoRedirect)

    def get(self, path: str, auth: str | None = None) -> str:
        req = urllib.request.Request(self.base + path, headers={"Authorization": auth or self.owner_auth})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode("utf-8")

    def post_form(self, fields: dict, auth: str | None = None) -> tuple[int, str | None]:
        data = urllib.parse.urlencode({"csrf": csrf_value(OWNER_TOKEN), **fields}).encode()
        req = urllib.request.Request(
            f"{self.base}/owner/ops",
            data=data,
            headers={
                "Authorization": auth or self.owner_auth,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            r = self.opener.open(req, timeout=10)
            return r.status, r.headers.get("Location")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Location")

    def test_defer_later_folds_item_out_of_next_and_restore_brings_it_back(self):
        tid = self.task("noisy", title="不太急的旧任务", state="DOING", priority=2, soft_due_at="2026-11-16T10:00:00Z")
        home_before = self.get("/")
        self.assertIn("不太急的旧任务", home_before)
        self.assertIn("之后做", home_before)
        self.assertNotIn("之后再做 / 未来排期", home_before)

        (ver,), = self.q("SELECT version FROM tasks WHERE id=?", tid)
        status, loc = self.post_form({
            "nonce": "defer-1", "back": "/", "action": "defer_later",
            "task_id": tid, "version": str(ver), "state": "DOING", "has_soft_due": "1",
        })
        self.assertEqual(status, 303)
        self.assertIn("ok=", loc or "")

        (st, pri, soft, ver2), = self.q("SELECT state, priority, soft_due_at, version FROM tasks WHERE id=?", tid)
        self.assertEqual((st, pri, soft), ("READY", 4, None))

        home_after = self.get("/")
        self.assertIn("之后再做 / 未来排期（1 项，已收起不干扰）", home_after)
        self.assertIn("恢复待办", home_after)

        # Restore back into active Next queue
        status2, loc2 = self.post_form({
            "nonce": "restore-1", "back": "/", "action": "restore_later",
            "task_id": tid, "version": str(ver2),
        })
        self.assertEqual(status2, 303)
        self.assertIn("ok=", loc2 or "")
        (pri3,), = self.q("SELECT priority FROM tasks WHERE id=?", tid)
        self.assertEqual(pri3, 2)
        home_restored = self.get("/")
        self.assertNotIn("之后再做 / 未来排期", home_restored)
        self.assertIn("不太急的旧任务", home_restored)

    def test_calendar_month_day_navigation_future_event_and_fixed_schedule_projection(self):
        # 1) Future month navigation & selected day prefill
        feb = self.get("/calendar?range=month&month=2027-02&day=2027-02-14")
        self.assertIn("2027 年 2 月", feb)
        self.assertIn("2027-02-14", feb)
        self.assertIn("设定未来日程", feb)
        self.assertIn("设定固定日程", feb)
        self.assertIn('name=month', feb)

        # Viewer must NOT see write forms on calendar
        feb_viewer = self.get("/calendar?range=month&month=2027-02&day=2027-02-14", auth=self.viewer_auth)
        self.assertIn("2027 年 2 月", feb_viewer)
        self.assertIsNone(re.search(r"method\s*=\s*['\"]?post", feb_viewer, re.I))

        # 2) Create a future event on 2027-02-14 with reminder
        st1, loc1 = self.post_form({
            "nonce": "cal-ev-1", "back": "/calendar?range=month&month=2027-02&day=2027-02-14",
            "action": "create_calendar_event",
            "title": "情人节晚餐预订",
            "event_date": "2027-02-14",
            "event_time": "18:30",
            "event_kind": "planned",
            "priority": "1",
            "with_reminder": "1",
        })
        self.assertEqual(st1, 303)
        self.assertIn("/calendar?range=month&month=2027-02&day=2027-02-14", loc1 or "")
        self.assertIn("ok=", loc1 or "")

        feb_after_ev = self.get("/calendar?range=month&month=2027-02&day=2027-02-14")
        self.assertIn("情人节晚餐预订", feb_after_ev)
        # Future-dated task should NOT clutter today's front Next queue (tucked in deferred drawer)
        home_now = self.get("/")
        self.assertIn("之后再做 / 未来排期", home_now)

        # 3) Create a fixed recurring weekly schedule starting 2027-02-01 and confirm multi-month projection
        st2, loc2 = self.post_form({
            "nonce": "cal-sched-1", "back": "/calendar?range=month&month=2027-02&day=2027-02-01",
            "action": "create_schedule",
            "title": "周一例会复盘",
            "frequency": "weekly",
            "interval": "1",
            "start_local_date": "2027-02-01",
            "local_time": "09:30",
            "priority": "2",
            "due_at_occurrence": "1",
        })
        self.assertEqual(st2, 303)
        self.assertIn("/calendar?range=month&month=2027-02&day=2027-02-01", loc2 or "")

        feb_sched = self.get("/calendar?range=month&month=2027-02&day=2027-02-01")
        self.assertIn("固定日程", feb_sched)
        self.assertGreaterEqual(feb_sched.count("周一例会复盘"), 4)  # 4 Mondays in Feb 2027 + rules drawer

        # Also projects into March 2027!
        mar_sched = self.get("/calendar?range=month&month=2027-03&day=2027-03-01")
        self.assertIn("2027 年 3 月", mar_sched)
        self.assertIn("周一例会复盘", mar_sched)

    def test_projects_pool_hides_done_tasks_and_caps_visible_rows_uniformly(self):
        proj = self.apply(self.owner, "p-pool", {
            "op": "create_project", "title": "大需求池", "evidence_type": "explicit_user",
        })[0]["project_id"]
        # 8 open tasks + 2 done tasks in the same project
        for i in range(8):
            self.task(f"open-{i}", title=f"活跃任务-{i}", state="READY", project_id=proj)
        for j in range(2):
            tid = self.task(f"done-{j}", title=f"已完结任务-{j}", state="READY", project_id=proj)
            self.apply(self.owner, f"close-{j}", {
                "op": "transition", "task_id": tid, "expected_version": 1, "to": "DONE",
                "evidence_type": "explicit_user", "source_ref": "cli://done", "reason": "done",
            })

        html = self.get("/projects")
        self.assertIn("proj-grid", html)
        self.assertIn("align-items:start", html)
        self.assertIn("展开其余 2 条未完成任务", html)
        self.assertIn("显示已完成 / 已取消项（2）", html)
        self.assertIn("显示全部已完成项", html)
        # Main table before the first <details class=proj-fold> must NOT contain DONE tasks
        before_fold = html.split("显示已完成 / 已取消项（2）", 1)[0]
        self.assertNotIn("已完结任务-0", before_fold)
        self.assertNotIn("已完结任务-1", before_fold)

        # ?show_done=1 expands completed details automatically
        html_shown = self.get("/projects?show_done=1")
        self.assertIn("<details class=proj-fold open><summary>显示已完成 / 已取消项（2）</summary>", html_shown)
        self.assertIn("隐藏已完成任务", html_shown)

    def test_calendar_month_cells_use_clamped_event_pills_and_overflow_link(self):
        for idx in range(3):
            self.task(
                f"cal-pill-{idx}",
                title=f"长日程条目-{idx}：用于检验月历单元格双行截断与折叠窗口",
                state="READY",
                soft_due_at=f"2027-02-20T0{idx + 1}:00:00Z",
            )
        done_tid = self.task(
            "cal-pill-done",
            title="已完成日程条目：应当在日历上有已完成标识",
            state="READY",
            soft_due_at="2027-02-20T06:00:00Z",
        )
        self.apply(self.owner, "cal-pill-close", {
            "op": "transition", "task_id": done_tid, "expected_version": 1, "to": "DONE",
            "evidence_type": "explicit_user", "source_ref": "cli://done", "reason": "done",
        })
        html = self.get("/calendar?range=month&month=2027-02&day=2027-02-20")
        self.assertIn("grid-template-rows:auto;grid-auto-rows:118px", html)
        self.assertIn("class='cal-ev soft compact'", html)
        self.assertIn("class=cal-ev-t", html)
        self.assertIn("<details class=cal-day-fold>", html)
        self.assertIn("+2 项 · 全部 4 项", html)
        self.assertIn("class=cal-pop", html)
        self.assertIn("✓ 已完成", html)
        self.assertIn("含已完成 1", html)
        self.assertIn("已完成日程条目：应当在日历上有已完成标识", html)
        # All 3 open + 1 done events appear inside the quick-view popover and agenda card
        for idx in range(3):
            self.assertIn(f"长日程条目-{idx}", html)

    def test_projects_balanced_columns_compact_list_and_standing_fold(self):
        p_s1 = self.apply(self.owner, "p-s1", {
            "op": "create_project", "title": "项目甲", "evidence_type": "explicit_user",
        })[0]["project_id"]
        p_s2 = self.apply(self.owner, "p-s2", {
            "op": "create_project", "title": "项目乙", "evidence_type": "explicit_user",
        })[0]["project_id"]
        p_s3 = self.apply(self.owner, "p-s3", {
            "op": "create_project", "title": "项目丙", "evidence_type": "explicit_user",
        })[0]["project_id"]
        p_tall = self.apply(self.owner, "p-tall", {
            "op": "create_project", "title": "项目戊", "evidence_type": "explicit_user",
        })[0]["project_id"]
        p_dev = self.apply(self.owner, "p-dev", {
            "op": "create_project", "title": "开发进度", "evidence_type": "explicit_user",
        })[0]["project_id"]

        self.task("s1-0", title="甲任务-0", state="INBOX", project_id=p_s1, official_due_at="2027-03-10T10:00:00Z")
        self.task(
            "s2-0",
            title="乙任务-0",
            state="WAITING",
            project_id=p_s2,
            waiting_on={"awaited_outcome": "等待确认"},
        )
        self.task("s3-0", title="丙任务-0", state="READY", project_id=p_s3)
        for i in range(6):
            self.task(f"tall-{i}", title=f"戊任务-{i}", state="READY", project_id=p_tall)
        self.task("dev-0", title="DemoAgent · HostA 开发进度", state="DOING", project_id=p_dev)

        html = self.get("/projects")
        self.assertEqual(html.count("<div class=proj-col>"), 2)
        self.assertIn("<div class=proj-list>", html)
        self.assertIn("<div class=proj-item>", html)
        self.assertNotIn("<th>官方期限</th>", html)
        self.assertNotIn("最近官方期限 —", html)
        self.assertIn("官方 03-10", html)
        self.assertIn("开发进度卡（1 个项目，已折叠）", html)
        before_dev = html.split("开发进度卡（1 个项目，已折叠）", 1)[0]
        self.assertIn("项目戊", before_dev)
        self.assertNotIn("DemoAgent · HostA 开发进度", before_dev)
        # LPT places the tallest project alone in col 1 while packing the 3 short projects into col 2
        cols = before_dev.split("<div class=proj-col>")[1:]
        self.assertEqual(len(cols), 2)
        self.assertIn("项目戊", cols[0])
        self.assertIn("项目甲", cols[1])
        self.assertIn("项目乙", cols[1])
