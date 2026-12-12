"""WB-LIFE-01 P2: calendar / timeline / project views stay inside the caller's workspace and role."""
import json
import sqlite3
import unittest
from contextlib import closing

from test_framework import NOW, SRC, Base

from workdesk import ActorContext
from workdesk.errors import Forbidden, InvalidOperation, NotFound
from workdesk import views


class ViewFixture(Base):
    def setUp(self):
        super().setUp()
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO principals(id,display_name,kind,created_at) VALUES('li','Li','human',?)", (NOW,))
            c.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws','li','requester')")
            # A second workspace with its own owner and task: must never show up for ws callers.
            c.execute("INSERT INTO principals(id,display_name,kind,created_at) VALUES('other','Other','human',?)", (NOW,))
            c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws2','W2','other','Asia/Shanghai',?)", (NOW,))
            c.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws2','other','owner')")
            c.execute("INSERT INTO projects(id,workspace_id,title,created_at,updated_at) VALUES('p-ws2','ws2','Secret',?,?)", (NOW, NOW))
            c.execute("""INSERT INTO tasks(id,workspace_id,title,state,official_due_at,version,created_at,updated_at)
                         VALUES('t-ws2','ws2','Other workspace task','READY','2026-11-20T09:00:00Z',1,?,?)""", (NOW, NOW))
            c.execute("""INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,evidence_type,occurred_at,recorded_at)
                         VALUES('e-ws2','ws2','t-ws2','other','created','explicit_user',?,?)""", (NOW, NOW))
        self.gao = ActorContext("ws", "gao", "requester", "telegram")
        self.li = ActorContext("ws", "li", "requester", "telegram")
        self.project = self.apply(self.owner, "p", {"op": "create_project", "title": "Q4", "evidence_type": "explicit_user"})[0]["project_id"]
        self.mine = self.task("g", requester_id="gao", project_id=self.project, official_due_at="2026-11-20T09:00:00Z",
                              soft_due_at="2026-11-19T09:00:00Z")
        self.theirs = self.task("l", requester_id="li", official_due_at="2026-11-21T09:00:00Z")
        self.internal = self.task("i", soft_due_at="2026-11-22T09:00:00Z")
        self.apply(self.owner, "rem", {"op": "set_reminder", "task_id": self.internal, "expected_version": 1,
                                       "local_at": "2026-11-18T09:00", "kind": "followup", "recipient_id": "owner",
                                       "evidence_type": "explicit_user"})

    def ids(self, result, key="task_id"):
        return {i[key] for i in result["items"]}


class CalendarAndIsolation(ViewFixture):
    WEEK = dict(start="2026-11-17T00:00:00Z", end="2026-11-24T00:00:00Z")

    def test_owner_sees_both_due_kinds_follow_ups_and_nothing_from_another_workspace(self):
        cal = views.calendar(self.db, actor=self.owner, **self.WEEK)
        kinds = {(i["task_id"], i["type"]) for i in cal["items"]}
        self.assertIn((self.mine, "official_due"), kinds)
        self.assertIn((self.mine, "soft_due"), kinds)
        self.assertIn((self.internal, "follow_up"), kinds)
        self.assertNotIn("t-ws2", self.ids(cal))
        with self.assertRaises(NotFound):  # another workspace's project id is not a valid filter
            views.calendar(self.db, actor=self.owner, project_id="p-ws2", **self.WEEK)

    def test_requester_sees_only_own_official_dues(self):
        cal = views.calendar(self.db, actor=self.gao, **self.WEEK)
        self.assertEqual({(i["task_id"], i["type"]) for i in cal["items"]}, {(self.mine, "official_due")})
        # A filter naming someone else's requests cannot widen a requester's view.
        self.assertEqual(views.calendar(self.db, actor=self.gao, requester_id="li", **self.WEEK)["items"], [])

    def test_actor_from_another_workspace_or_role_is_refused(self):
        with self.assertRaises(Forbidden):
            views.calendar(self.db, actor=ActorContext("ws2", "owner", "owner", "dashboard"), **self.WEEK)
        with self.assertRaises(Forbidden):  # claimed role must match the membership
            views.projects(self.db, actor=ActorContext("ws", "gao", "owner", "dashboard"))


class PlannedStarts(ViewFixture):
    def test_planned_start_is_a_calendar_item_for_members_only(self):
        t = self.task("plan", requester_id="gao", planned_start_at="2026-11-20T07:00:00Z")
        week = dict(start="2026-11-17T00:00:00Z", end="2026-11-24T00:00:00Z")
        owner = {(i["task_id"], i["type"]) for i in views.calendar(self.db, actor=self.owner, **week)["items"]}
        self.assertIn((t, "planned"), owner)
        gao = {(i["task_id"], i["type"]) for i in views.calendar(self.db, actor=self.gao, **week)["items"]}
        self.assertNotIn((t, "planned"), gao)  # an internal plan, not an outward date


class TimelineFilters(ViewFixture):
    def test_date_window_is_exact(self):
        self.clock.now = "2026-11-18T03:00:00Z"
        self.apply(self.owner, "late", {"op": "append_progress", "task_id": self.internal, "expected_version": 2,
                                        "text": "next day", "evidence_type": "explicit_user"})
        day1 = views.timeline(self.db, actor=self.owner, start="2026-11-17T00:00:00Z", end="2026-11-18T00:00:00Z")
        day2 = views.timeline(self.db, actor=self.owner, start="2026-11-18T00:00:00Z", end="2026-11-19T00:00:00Z")
        self.assertTrue(all("2026-11-17" <= i["at"] < "2026-11-18" for i in day1["items"]))
        self.assertEqual([(i["task_id"], i["kind"]) for i in day2["items"]], [(self.internal, "progress")])
        self.assertNotIn("t-ws2", self.ids(day1))

    def test_requester_timeline_is_own_milestones_without_sources(self):
        tl = views.timeline(self.db, actor=self.gao, start="2026-11-01T00:00:00Z", end="2026-12-01T00:00:00Z")
        self.assertEqual(self.ids(tl), {self.mine})
        self.assertTrue(all("source_ref" not in i and "evidence_type" not in i for i in tl["items"]))
        self.assertFalse(any(i["kind"] == "reminder_set" for i in tl["items"]))

    def test_project_filter_narrows(self):
        tl = views.timeline(self.db, actor=self.owner, start="2026-11-01T00:00:00Z", end="2026-12-01T00:00:00Z",
                            project_id=self.project)
        self.assertEqual(self.ids(tl), {self.mine})

    def test_kind_group_filter_keeps_only_matching_events(self):
        self.clock.now = "2026-11-18T03:00:00Z"
        self.apply(self.owner, "prog", {"op": "append_progress", "task_id": self.internal, "expected_version": 2,
                                        "text": "step one", "evidence_type": "explicit_user"})
        win = dict(start="2026-11-01T00:00:00Z", end="2026-12-01T00:00:00Z")
        progress = views.timeline(self.db, actor=self.owner, kind_group="progress", **win)
        self.assertTrue(progress["items"] and all(i["kind"] == "progress" for i in progress["items"]))
        state = views.timeline(self.db, actor=self.owner, kind_group="state", **win)
        self.assertTrue(state["items"] and all(i["kind"] in ("state_changed", "created", "delayed") for i in state["items"]))
        waiting = views.timeline(self.db, actor=self.owner, kind_group="waiting", **win)
        self.assertTrue(all(i["kind"] in ("dependency_added", "dependency_resolved", "approval_requested",
                                          "approval_decided", "reminder_set", "reminder_cancelled")
                            for i in waiting["items"]))
        # Agent-run bucket drops task_events entirely.
        runs = views.timeline(self.db, actor=self.owner, kind_group="run", **win)
        self.assertTrue(all(i["type"] == "agent_run" for i in runs["items"]))

    def test_kind_group_invalid_raises(self):
        from workdesk.errors import InvalidOperation
        with self.assertRaises(InvalidOperation):
            views.timeline(self.db, actor=self.owner, start="2026-11-01T00:00:00Z", end="2026-12-01T00:00:00Z",
                           kind_group="nope")


class DoingStagnation(Base):
    """insights.doing_stagnation flags DOING tasks that have not moved in N days, and skips focused ones."""
    def setUp(self):
        super().setUp()
        from datetime import datetime, timedelta
        # Three DOING tasks; move their last activity to known past points so the test is deterministic.
        self.fresh = self.task("fresh")         # DOING, updated just now
        self.stale = self.task("stale")         # DOING, no activity for 5 days
        self.focused = self.task("focused")     # DOING, no activity for 5 days, but pinned to NOW
        five_days_ago = (datetime.fromisoformat(NOW[:-1]) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE tasks SET updated_at=? WHERE id IN (?,?)", (five_days_ago, self.stale, self.focused))
            c.execute("UPDATE task_events SET occurred_at=?, recorded_at=? WHERE task_id IN (?,?)",
                      (five_days_ago, five_days_ago, self.stale, self.focused))
        self.apply(self.owner, "f", {"op": "set_focus", "slot": "NOW", "task_id": self.focused,
                                     "evidence_type": "explicit_user"})

    def test_lists_only_stale_doing_tasks_and_omits_focused(self):
        from workdesk.insights import doing_stagnation
        out = doing_stagnation(self.db, actor=self.owner, now=NOW, days=3)
        ids = {r["task_id"] for r in out}
        self.assertIn(self.stale, ids)
        self.assertNotIn(self.fresh, ids)
        self.assertNotIn(self.focused, ids)
        row = next(r for r in out if r["task_id"] == self.stale)
        self.assertGreaterEqual(row["stagnant_days"], 3)
        self.assertTrue(row["title"])

    def test_requester_is_refused(self):
        from workdesk.errors import Forbidden
        from workdesk.insights import doing_stagnation
        gao = ActorContext("ws", "gao", "requester", "telegram")
        with self.assertRaises(Forbidden):
            doing_stagnation(self.db, actor=gao, now=NOW)


class RailLayout(Base):
    """The work page rail groups DOING and READY into their own folding sections."""
    def test_rail_groups_use_details_so_the_owner_can_fold_crowded_lists(self):
        from workdesk.dashboard import render_dashboard
        self.task("in-doing", state="DOING")
        self.apply(self.owner, "r2", {"op": "create_task", "title": "to-pick", "state": "READY",
                                      "evidence_type": "explicit_user"})
        page = render_dashboard(self.svc, self.owner, str(self.db), NOW)
        self.assertIn("details class='grp", page)
        self.assertIn("进行中", page)
        self.assertIn("待开工（挑一个起点）", page)
        self.assertNotIn(">可做<", page)  # old label is gone from the owner view


class EventRedactionAndRevision(Base):
    """Owner-side edit/delete for task events, and consecutive-duplicate merge."""
    def test_redact_a_progress_note_updates_the_rolled_up_summary_and_keeps_the_row(self):
        t = self.task()
        prog = self.apply(self.owner, "p1", {"op": "append_progress", "task_id": t, "expected_version": 1,
                                             "text": "first note", "evidence_type": "explicit_user"})[0]["event_id"]
        self.apply(self.owner, "p2", {"op": "append_progress", "task_id": t, "expected_version": 2,
                                      "text": "second note", "evidence_type": "explicit_user"})
        summary_before = self.svc.read(actor=self.owner, task_id=t)["task"]["done_summary"]
        self.assertIn("first note", summary_before)
        self.assertIn("second note", summary_before)
        self.apply(self.owner, "rm1", {"op": "redact_event", "event_id": prog, "reason": "typo",
                                       "evidence_type": "explicit_user"})
        view = self.svc.read(actor=self.owner, task_id=t)
        self.assertNotIn("first note", view["task"]["done_summary"])
        self.assertIn("second note", view["task"]["done_summary"])
        redacted_row = next(e for e in view["events"] if e["id"] == prog)
        self.assertIsNotNone(redacted_row["redacted_at"])
        self.assertEqual(redacted_row["redaction_reason"], "typo")
        self.assertTrue(any(e["kind"] == "event_redacted" for e in view["events"]))

    def test_revise_a_progress_note_updates_after_json_and_keeps_the_previous_payload(self):
        t = self.task()
        prog = self.apply(self.owner, "p", {"op": "append_progress", "task_id": t, "expected_version": 1,
                                            "text": "wrong text", "evidence_type": "explicit_user"})[0]["event_id"]
        self.apply(self.owner, "rv", {"op": "revise_event", "event_id": prog, "text": "right text",
                                      "reason": "typo fix", "evidence_type": "explicit_user"})
        view = self.svc.read(actor=self.owner, task_id=t)
        self.assertIn("right text", view["task"]["done_summary"])
        self.assertNotIn("wrong text", view["task"]["done_summary"])
        row = next(e for e in view["events"] if e["id"] == prog)
        self.assertEqual(json.loads(row["after_json"]).get("progress"), "right text")
        prev = json.loads(row["revised_from_json"] or "{}")
        self.assertEqual(prev.get("progress"), "wrong text")
        self.assertEqual(row["revision_reason"], "typo fix")

    def test_revise_refuses_non_progress_events(self):
        t = self.task()
        self.apply(self.owner, "mv", {"op": "transition", "task_id": t, "expected_version": 1, "to": "READY",
                                      "evidence_type": "explicit_user", "source_ref": SRC, "reason": "park"})
        view = self.svc.read(actor=self.owner, task_id=t)
        state_ev = next(e for e in view["events"] if e["kind"] == "state_changed")
        with self.assertRaises(InvalidOperation):
            self.apply(self.owner, "rv", {"op": "revise_event", "event_id": state_ev["id"], "text": "new",
                                          "reason": "nope", "evidence_type": "explicit_user"})

    def test_merge_consecutive_duplicate_progress_notes(self):
        t = self.task()
        self.apply(self.owner, "a", {"op": "append_progress", "task_id": t, "expected_version": 1,
                                     "text": "same note", "evidence_type": "explicit_user"})
        self.apply(self.owner, "b", {"op": "append_progress", "task_id": t, "expected_version": 2,
                                     "text": "same note", "evidence_type": "explicit_user"})
        self.apply(self.owner, "c", {"op": "append_progress", "task_id": t, "expected_version": 3,
                                     "text": "same note", "evidence_type": "explicit_user"})
        self.apply(self.owner, "d", {"op": "append_progress", "task_id": t, "expected_version": 4,
                                     "text": "different", "evidence_type": "explicit_user"})
        out = self.apply(self.owner, "mg", {"op": "merge_duplicate_progress", "task_id": t,
                                            "evidence_type": "explicit_user"})[0]
        self.assertEqual(out["merged_count"], 2)
        view = self.svc.read(actor=self.owner, task_id=t)
        progress_rows = [e for e in view["events"] if e["kind"] == "progress"]
        kept = [e for e in progress_rows if not e["redacted_at"]]
        self.assertEqual(len(kept), 2)  # one copy of "same note" + the "different" one
        self.assertIn("same note", view["task"]["done_summary"])
        self.assertIn("different", view["task"]["done_summary"])


class CompanionPending(Base):
    """Owner messages the companion recorded but never linked to a task show up for triage."""
    def _record(self, inbox_id: str, bot: str = "companion", linked_task: str | None = None):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                """INSERT INTO inbox_messages(id,workspace_id,platform,bot_id,update_id,chat_id,message_id,
                     sender_principal_id,raw_source_ref,status,received_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (inbox_id, "ws", "telegram", bot, f"u-{inbox_id}", "c", f"m-{inbox_id}",
                 "owner", f"tg://{bot}/{inbox_id}", "done", NOW, NOW))
            if linked_task:
                c.execute(
                    "INSERT INTO message_links(workspace_id,inbox_id,task_id,relation) VALUES(?,?,?,?)",
                    ("ws", inbox_id, linked_task, "context"))

    def test_lists_only_unlinked_companion_messages(self):
        t = self.task()
        self._record("linked", linked_task=t)
        self._record("orphan")
        self._record("work-bot", bot="workbot")  # from the work bot, not the companion
        out = views.companion_pending(self.db, actor=self.owner, bot_id="companion", now=NOW)
        ids = {r["inbox_id"] for r in out}
        self.assertEqual(ids, {"orphan"})

    def test_bot_id_blank_returns_nothing(self):
        self._record("orphan")
        self.assertEqual(views.companion_pending(self.db, actor=self.owner, bot_id="", now=NOW), [])

    def test_requester_cannot_see_companion_pending(self):
        from workdesk.errors import Forbidden
        gao = ActorContext("ws", "gao", "requester", "telegram")
        with self.assertRaises(Forbidden):
            views.companion_pending(self.db, actor=gao, bot_id="companion", now=NOW)


class ProjectPool(ViewFixture):
    def test_owner_pool_groups_tasks_with_executor_and_progress(self):
        pool = {p["id"]: p for p in views.projects(self.db, actor=self.owner)["projects"]}
        q4 = pool[self.project]
        self.assertEqual([t["id"] for t in q4["tasks"]], [self.mine])
        self.assertEqual(q4["tasks"][0]["executor_id"], "owner")
        self.assertEqual(q4["progress"], {"done": 0, "total": 1})
        self.assertEqual({t["id"] for t in pool[None]["tasks"]}, {self.theirs, self.internal})
        self.assertNotIn("p-ws2", pool)

    def test_requester_pool_has_only_own_tasks_and_no_internal_fields(self):
        pool = views.projects(self.db, actor=self.gao)["projects"]
        self.assertEqual([t["id"] for p in pool for t in p["tasks"]], [self.mine])
        task = pool[0]["tasks"][0]
        self.assertNotIn("soft_due_at", task)
        self.assertNotIn("executor_id", task)

    def test_requester_filter(self):
        pool = views.projects(self.db, actor=self.owner, requester_id="li")["projects"]
        self.assertEqual([t["id"] for p in pool for t in p["tasks"]], [self.theirs])


if __name__ == "__main__":
    unittest.main()
