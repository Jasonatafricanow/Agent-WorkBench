"""Read-only views for the dashboard and the Host: calendar, timeline, project pool.

Every query is scoped to the caller's workspace and checked against their membership role
(`SqliteTaskService._role`). Requesters only see their own requests and only the outward parts of
them (official due, state), never soft dues, reminders, executors or Agent runs. Filters
(`project_id`, `requester_id`) can only narrow what the caller may already see, never widen it.
Nothing here writes.
"""
from __future__ import annotations

import json
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation, NotFound
from .storage import connect
from .task_service import READ_ALL_ROLES, REQUESTER_EVENT_SCOPE, SqliteTaskService

_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _window(start: str, end: str) -> tuple[str, str]:
    if not (isinstance(start, str) and _UTC.match(start) and isinstance(end, str) and _UTC.match(end)) or start >= end:
        raise InvalidOperation("start/end must be UTC 'YYYY-MM-DDTHH:MM:SSZ' with start < end", field="start")
    return start, end


def _open(database, actor):
    conn = connect(database)
    role = SqliteTaskService._role(conn, actor)
    tz = ZoneInfo(conn.execute("SELECT timezone FROM workspaces WHERE id=?", (actor.workspace_id,)).fetchone()[0])
    return conn, role, tz


def _narrow(conn, actor, project_id, requester_id) -> tuple[str, list]:
    """Optional filters on alias `t`; they only ever add conditions to the caller's own visibility."""
    clause, args = "", []
    if project_id is not None:
        if not isinstance(project_id, str) or not conn.execute(
                "SELECT 1 FROM projects WHERE workspace_id=? AND id=?", (actor.workspace_id, project_id)).fetchone():
            raise NotFound("project not found")
        clause += " AND t.project_id=?"
        args.append(project_id)
    if requester_id is not None:
        if not isinstance(requester_id, str):
            raise InvalidOperation("requester_id must be a principal id", field="requester_id")
        clause += " AND t.requester_id=?"
        args.append(requester_id)
    return clause, args


def _task_filter(conn, actor, role, project_id, requester_id) -> tuple[str, list]:
    """Visibility (requesters: only their own requests) plus the narrowing filters, on alias `t`."""
    clause, args = _narrow(conn, actor, project_id, requester_id)
    if role in READ_ALL_ROLES:
        return clause, args
    return " AND t.requester_id=?" + clause, [actor.principal_id, *args]


def _day(ts: str, tz: ZoneInfo) -> str:
    return datetime.fromisoformat(ts[:-1] + "+00:00").astimezone(tz).date().isoformat()


def _hour(ts: str, tz: ZoneInfo) -> str:
    return datetime.fromisoformat(ts[:-1] + "+00:00").astimezone(tz).strftime("%Y-%m-%dT%H")


def calendar(database: str | Path, *, actor: ActorContext, start: str, end: str,
             project_id: str | None = None, requester_id: str | None = None,
             include_done: bool = False) -> dict:
    """Official dues, soft dues, planned starts, follow-ups and human requests in [start, end), each its
    own item. Requesters only get their own requests' official dues and the human requests addressed to them.
    When include_done=True, completed (DONE) tasks with scheduled dates are included so the calendar can
    mark them as done instead of silently hiding them."""
    start, end = _window(start, end)
    conn, role, tz = _open(database, actor)
    with closing(conn):
        where, args = _task_filter(conn, actor, role, project_id, requester_id)
        ws, member = actor.workspace_id, role in READ_ALL_ROLES
        items = []
        state_clause = "t.state != 'CANCELLED'" if include_done else "t.state NOT IN ('DONE','CANCELLED')"
        for r in conn.execute(
                f"""SELECT t.id, t.title, t.state, t.official_due_at, t.official_due_local, t.soft_due_at,
                           t.planned_start_at FROM tasks t
                    WHERE t.workspace_id=? AND {state_clause} {where}
                    AND (t.official_due_at >= ? AND t.official_due_at < ? OR t.soft_due_at >= ? AND t.soft_due_at < ?
                         OR t.planned_start_at >= ? AND t.planned_start_at < ?)""",
                (ws, *args, start, end, start, end, start, end)):
            if r["official_due_at"] and start <= r["official_due_at"] < end:
                items.append({"type": "official_due", "at": r["official_due_at"], "local_date": r["official_due_local"]
                              or _day(r["official_due_at"], tz), "task_id": r["id"], "title": r["title"], "state": r["state"]})
            if member and r["planned_start_at"] and start <= r["planned_start_at"] < end:
                items.append({"type": "planned", "at": r["planned_start_at"], "local_date": _day(r["planned_start_at"], tz),
                              "task_id": r["id"], "title": r["title"], "state": r["state"]})
            if member and r["soft_due_at"] and start <= r["soft_due_at"] < end:
                items.append({"type": "soft_due", "at": r["soft_due_at"], "local_date": _day(r["soft_due_at"], tz),
                              "task_id": r["id"], "title": r["title"], "state": r["state"]})
        if member:
            for r in conn.execute(
                    f"""SELECT r.id, r.due_at, r.kind, r.recipient_principal_id, t.id AS task_id, t.title FROM reminders r
                        JOIN tasks t ON t.workspace_id=r.workspace_id AND t.id=r.task_id
                        WHERE r.workspace_id=? AND r.status='scheduled' AND r.due_at >= ? AND r.due_at < ? {where}""",
                    (ws, start, end, *args)):
                items.append({"type": "follow_up", "at": r["due_at"], "local_date": _day(r["due_at"], tz),
                              "task_id": r["task_id"], "title": r["title"], "reminder_id": r["id"],
                              "recipient_id": r["recipient_principal_id"]})
        # Human requests: members see all of them; anyone else only the ones addressed to them.
        narrow, narrow_args = _narrow(conn, actor, project_id, requester_id)
        mine, mine_args = ("", []) if member else (" AND h.assignee_principal_id=?", [actor.principal_id])
        for r in conn.execute(
                f"""SELECT h.id, h.title, h.due_at, h.assignee_principal_id, h.task_id FROM human_action_requests h
                    LEFT JOIN tasks t ON t.workspace_id=h.workspace_id AND t.id=h.task_id
                    WHERE h.workspace_id=? AND h.status IN ('pending','in_progress') AND h.due_at >= ? AND h.due_at < ?
                    {mine} {narrow}""", (ws, start, end, *mine_args, *narrow_args)):
            items.append({"type": "human_action", "at": r["due_at"], "local_date": _day(r["due_at"], tz),
                          "task_id": r["task_id"], "title": r["title"], "human_action_id": r["id"],
                          "assignee_id": r["assignee_principal_id"]})
        # Active recurring schedule rules projected into [start, end) (members only, skipped when filtering by requester).
        if member and not requester_id:
            from .scheduler import advance as _advance_sched, local_to_utc as _sched_utc
            materialized = {
                (row["rule_id"], row["occurrence_local"])
                for row in conn.execute(
                    """SELECT o.rule_id, o.occurrence_local FROM schedule_occurrences o
                       JOIN schedule_rules s ON s.id=o.rule_id WHERE s.workspace_id=?""",
                    (ws,),
                )
            }
            for s in conn.execute(
                    """SELECT id, title, template_json, timezone, frequency, interval_n,
                              next_fire_local, next_fire_at, occurrences, max_occurrences,
                              until_at, anchor_day
                       FROM schedule_rules WHERE workspace_id=? AND active=1""",
                    (ws,)):
                tpl = json.loads(s["template_json"] or "{}")
                if project_id and tpl.get("project_id") != project_id:
                    continue
                cur_local = s["next_fire_local"]
                cur_at = s["next_fire_at"]
                seen = int(s["occurrences"] or 0)
                max_occ = s["max_occurrences"]
                until_at = s["until_at"]
                anchor = s["anchor_day"]
                for _ in range(400):
                    if cur_at >= end:
                        break
                    if max_occ is not None and seen >= max_occ:
                        break
                    if until_at is not None and cur_at > until_at:
                        break
                    if cur_at >= start and (s["id"], cur_local) not in materialized:
                        items.append({
                            "type": "schedule",
                            "at": cur_at,
                            "local_date": _day(cur_at, tz),
                            "schedule_id": s["id"],
                            "title": s["title"],
                            "frequency": s["frequency"],
                            "interval_n": s["interval_n"],
                        })
                    nxt_local = _advance_sched(cur_local, s["frequency"], s["interval_n"], anchor)
                    if nxt_local <= cur_local:
                        break
                    cur_local = nxt_local
                    cur_at = _sched_utc(cur_local, s["timezone"])
                    seen += 1
    items.sort(key=lambda i: (i["at"], i["type"]))
    days: dict[str, list] = {}
    for item in items:
        days.setdefault(item["local_date"], []).append(item)
    return {"start": start, "end": end, "items": items, "days": [{"date": d, "items": v} for d, v in sorted(days.items())]}


TIMELINE_KIND_GROUPS = {
    "progress": ("progress", "checkpoint_saved", "requester_note"),
    "state": ("state_changed", "created", "delayed"),
    "handoff": ("handoff", "responsibility_changed", "executor_accepted", "executor_resumed",
                "human_action_requested", "human_action_responded"),
    "deliverable": ("deliverable_submitted", "deliverable_acknowledged", "deliverable_accepted",
                    "deliverable_rejected", "deliverable_review_required", "deliverable_registered",
                    "deliverable_review_requested", "deliverable_reviewed", "deliverable_review_escalated"),
    "waiting": ("dependency_added", "dependency_resolved", "approval_requested", "approval_decided",
                "approved_ops_applied", "reminder_set", "reminder_cancelled"),
    "run": (),  # agent runs are a separate table; handled below
}


_NON_STANDING_SQL = (
    " AND t.title NOT LIKE '% 开发进度'"
    " AND NOT EXISTS (SELECT 1 FROM coding_device_clients c"
    " WHERE c.workspace_id=t.workspace_id AND c.card_id=t.id)"
)


def timeline(database: str | Path, *, actor: ActorContext, start: str, end: str,
             project_id: str | None = None, requester_id: str | None = None,
             kind_group: str | None = None, limit: int = 300,
             exclude_standing: bool = False) -> dict:
    """Task history (created, changed, delayed, delivered, done...) plus Agent runs, newest first.

    kind_group narrows to a broad bucket (progress/state/handoff/deliverable/waiting/run). "run" means
    only Agent execution records; the other groups suppress the agent_runs section.
    When exclude_standing=True, standing coding-progress cards are excluded at the SQL layer so they
    cannot crowd out business task changes. Even when exclude_standing=False, standing-card events are
    capped separately so high-frequency coding heartbeats never starve real task history.
    """
    start, end = _window(start, end)
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise InvalidOperation("limit must be 1-1000", field="limit")
    if kind_group is not None and kind_group not in TIMELINE_KIND_GROUPS:
        raise InvalidOperation("kind_group must be one of " + ",".join(TIMELINE_KIND_GROUPS),
                               field="kind_group", allowed=list(TIMELINE_KIND_GROUPS))
    conn, role, tz = _open(database, actor)
    with closing(conn):
        where, args = _task_filter(conn, actor, role, project_id, requester_id)
        narrow, narrow_args = _narrow(conn, actor, project_id, requester_id)
        member = role in READ_ALL_ROLES
        # A requester sees the shared requester rule (their own events + outward milestones).
        scope, scope_args = ("", []) if member else (REQUESTER_EVENT_SCOPE, [actor.principal_id, actor.principal_id])
        kind_clause, kind_args = "", []
        if kind_group and kind_group != "run":
            kinds = TIMELINE_KIND_GROUPS[kind_group]
            kind_clause = f" AND e.kind IN ({','.join('?' for _ in kinds)})"
            kind_args = list(kinds)
        if kind_group == "run":  # skip the task_events query entirely
            rows = []
        else:
            base_select = (
                "SELECT e.id, e.task_id, t.title, t.state AS task_state, t.created_at AS task_created_at, e.kind,"
                " t.goal AS task_goal, t.next_action AS task_next,"
                " e.actor_id, e.reason, e.evidence_type, e.source_ref, e.after_json,"
                " e.occurred_at, e.rowid AS _rowid"
                " FROM task_events e JOIN tasks t ON t.workspace_id=e.workspace_id AND t.id=e.task_id"
                f" WHERE e.workspace_id=? AND e.redacted_at IS NULL AND e.occurred_at >= ? AND e.occurred_at < ? {scope} {narrow} {kind_clause}"
            )
            base_args = (actor.workspace_id, start, end, *scope_args, *narrow_args, *kind_args)
            rows = list(conn.execute(
                base_select + _NON_STANDING_SQL + " ORDER BY e.occurred_at DESC, e.rowid DESC LIMIT ?",
                (*base_args, limit)).fetchall())
            if not exclude_standing:
                standing_sql = (
                    " AND (t.title LIKE '% 开发进度' OR EXISTS ("
                    "SELECT 1 FROM coding_device_clients c"
                    " WHERE c.workspace_id=t.workspace_id AND c.card_id=t.id))"
                )
                standing_cap = min(limit, 80)
                standing_rows = list(conn.execute(
                    base_select + standing_sql + " ORDER BY e.occurred_at DESC, e.rowid DESC LIMIT ?",
                    (*base_args, standing_cap)).fetchall())
                if standing_rows:
                    rows.extend(standing_rows)
                    rows.sort(key=lambda r: (r["occurred_at"], r["_rowid"]), reverse=True)
                    rows = rows[:limit]
        items = []
        for r in rows:
            after = json.loads(r["after_json"] or "{}") if r["after_json"] else {}
            item = {"type": "task_event", "at": r["occurred_at"], "local_date": _day(r["occurred_at"], tz),
                    "event_id": r["id"], "task_id": r["task_id"], "title": r["title"], "kind": r["kind"],
                    "actor_id": r["actor_id"], "reason": r["reason"], "task_state": r["task_state"],
                    "task_created_at": r["task_created_at"], "task_goal": r["task_goal"] or "",
                    "task_next": r["task_next"] or ""}
            if r["kind"] == "state_changed":
                item["to_state"] = after.get("state")
            elif r["kind"] == "handoff":
                item["from_actor"] = after.get("from")
                item["to_actor"] = after.get("to")
            elif r["kind"] == "responsibility_changed":
                item["to_actor"] = after.get("executor_id")
            elif r["kind"] == "dependency_added":
                item["awaited"] = after.get("awaited_outcome")
            elif r["kind"] in ("deliverable_submitted", "deliverable_registered"):
                item["awaited"] = after.get("title")
            if member:
                item["evidence_type"] = r["evidence_type"]
                item["source_ref"] = r["source_ref"]
                if r["kind"] == "progress" and isinstance(after.get("progress"), str):
                    item["progress"] = parse_progress(after["progress"])
                    handin = parse_handin(after["progress"])
                    if handin:
                        item["handin"] = handin
                    item["summary"] = _progress_headline(after["progress"])
                    item["local_hour"] = _hour(r["occurred_at"], tz)
            items.append(item)
        skip_runs = kind_group is not None and kind_group != "run"
        if member and not skip_runs:  # Agent execution record: background Runs that touched a task
            run_standing = _NON_STANDING_SQL if exclude_standing else ""
            for r in conn.execute(
                    f"""SELECT w.id, w.kind, w.status, w.host_run_ref, w.updated_at, t.id AS task_id, t.title,
                               t.state AS task_state, t.created_at AS task_created_at
                        FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
                        WHERE w.workspace_id=? AND w.status IN ('completed','failed','unknown')
                        AND COALESCE(w.host_run_ref,'') NOT IN ('inline','approval-command')
                        AND w.updated_at >= ? AND w.updated_at < ? {where} {run_standing} LIMIT ?""",
                    (actor.workspace_id, start, end, *args, limit)):
                items.append({"type": "agent_run", "at": r["updated_at"], "local_date": _day(r["updated_at"], tz),
                              "wake_event_id": r["id"], "task_id": r["task_id"], "title": r["title"],
                              "task_state": r["task_state"], "task_created_at": r["task_created_at"],
                              "kind": r["kind"], "status": r["status"], "run_ref": r["host_run_ref"]})
        templates = _template_topics_db(conn, actor.workspace_id) if member else set()
    items.sort(key=lambda i: i["at"], reverse=True)
    items = items[:limit]
    return {"start": start, "end": end, "items": items, "lines": task_lines(items, start, templates)}


def _template_topics_db(conn, workspace_id: str, scan: int = 3000) -> set[str]:
    """Session openers seen word for word in 3+ different sessions across recent history are templates."""
    seen: dict[str, set] = {}
    for (after_json,) in conn.execute(
            """SELECT after_json FROM task_events WHERE workspace_id=? AND kind='progress'
               AND after_json LIKE '%主题：%' ORDER BY recorded_at DESC LIMIT ?""", (workspace_id, scan)):
        try:
            text = json.loads(after_json or "{}").get("progress") or ""
        except ValueError:
            continue
        pr = parse_progress(text) if isinstance(text, str) else {}
        if pr.get("topic") and pr.get("session"):
            seen.setdefault(pr["topic"][:40], set()).add(pr["session"])
    return {k for k, sessions in seen.items() if len(sessions) >= 3}


def _progress_headline(raw: str) -> str:
    """Turn a multi-line progress report into a crisp single-line timeline summary."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip() and not ln.strip().startswith("来源时间")]
    if not lines:
        return ""
    if len(lines) == 1:
        return lines[0][:180]
    first, second = lines[0], lines[1]
    if first.startswith("【") or "· 会话" in first:
        return f"{first} — {second}"[:180]
    return f"{first} · {second}"[:180]


_FACT = re.compile(r"^(完成步骤|检查通过|检查失败|已修改|发起文件编辑|当前焦点|摘要)(?:（\d+）)?(?:：|\s+)(.*)$")
_OLD_HEAD = re.compile(r"^(\S+) · 会话 (\S+)\s*(.*)$")  # older single-line reports: "repo · 会话 id <fact>"
_LATEST_ONLY = ("当前焦点", "摘要")  # a state, not a list: the newest report replaces it
_RUN_END = re.compile(r"^【自动唤醒 Run 结束】(\S+) · exit=(-?\d+)")
_RUN_CAUSES = (
    ("headless mode cannot prompt", "无头模式没有执行命令的权限，Agent 没干活就退出了"),
    ("Not logged in", "命令行没有登录"),
    ("timed out", "运行超时"),
    ("Failed to launch", "启动 Agent 程序失败"),
)


_HANDIN = {"做了什么": "did", "为什么": "why", "完成了什么": "done", "结果": "done",
           "遇到的困难": "trouble", "遇到问题": "trouble", "卡在": "stuck", "阻塞": "stuck",
           "下一步": "next"}
_HANDIN_LINE = re.compile(r"^(做了什么|为什么|完成了什么|结果|遇到的困难|遇到问题|卡在|阻塞|下一步)：(.*)$")


def parse_handin(raw: str) -> dict:
    """An Agent's hand-in report (report_progress at 交单 or before pausing): labelled parts it wrote itself.
    Empty unless the report opens with 做了什么. Unlabelled lines continue the part above them."""
    lines = [ln.rstrip() for ln in (raw or "").splitlines() if ln.strip() and not ln.strip().startswith("来源时间")]
    if not lines or not lines[0].startswith("做了什么："):
        return {}
    out, key = {}, None
    for ln in lines:
        m = _HANDIN_LINE.match(ln.strip())
        if m:
            key = _HANDIN[m.group(1)]
            out[key] = (out.get(key, "") + " " + m.group(2).strip()).strip()
        elif key:
            out[key] = (out[key] + " " + ln.strip()).strip()
    return out


def parse_progress(raw: str) -> dict:
    """Split a coding-progress report into the parts a reader needs: which session (head), what it is about
    (topic, shown once per session), and what actually happened (facts: files changed, checks run).
    A wake-runner end note becomes a plain-Chinese conclusion; the raw output stays as detail."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip() and not ln.strip().startswith("来源时间")]
    out: dict = {"head": "", "session": "", "topic": "", "facts": [], "commit": "", "text": "", "detail": ""}
    if not lines:
        return out
    m = _RUN_END.match(lines[0])
    if m:
        body = " ".join(lines[1:])
        cause = next((zh for key, zh in _RUN_CAUSES if key in body), "")
        open_ = "尚未结单" in body
        verdict = "自动执行结束，任务没有结单" if open_ else "自动执行结束"
        if cause:
            verdict += f"：{cause}"
        elif m.group(2) != "0":
            verdict += f"：异常退出（退出码 {m.group(2)}）"
        out.update(text=verdict, detail=body[:600])
        return out
    om = _OLD_HEAD.match(lines[0]) if not lines[0].startswith("【") else None
    if om:
        lines = [f"【{om.group(1)}】 · 会话 {om.group(2)}".replace("】 · ", "】"), *( [om.group(3)] if om.group(3) else []), *lines[1:]]
    if lines[0].startswith("【") and "会话" in lines[0]:
        out["head"] = lines[0]
        sm = re.search(r"会话 (\S+)", lines[0])
        out["session"] = sm.group(1) if sm else lines[0]
        rest = lines[1:]
    else:
        rest = lines
    free = []
    for ln in rest:
        if ln.startswith("主题："):
            out["topic"] = ln[3:].strip()
        elif ln.startswith("最近提交："):
            out["commit"] = ln[5:].strip()
        else:
            fm = _FACT.match(ln)
            if fm:
                val = fm.group(2).strip()
                whole = "（如" in val or fm.group(1) in _LATEST_ONLY
                out["facts"].append([fm.group(1), [val] if whole else [x for x in val.split("、") if x]])
            else:
                free.append(ln)
    out["text"] = " ".join(free)[:400]
    return out


def _merge_facts(into: list, facts: list) -> None:
    for action, values in facts:
        slot = next((f for f in into if f[0] == action), None)
        if action in _LATEST_ONLY:
            if slot is None:
                into.append([action, values[-1:]])
            else:
                slot[1] = values[-1:]
            continue
        if slot is None:
            into.append([action, list(dict.fromkeys(values))])
        else:
            slot[1].extend(v for v in values if v not in slot[1])


def template_topics(items: list[dict]) -> set[str]:
    """Openers that recur word for word across several sessions are system templates ("This session is
    being continued…"), not what the session is about: found by frequency, not by a hand-kept list."""
    seen: dict[str, set] = {}
    for it in items:
        pr = it.get("progress") or {}
        if pr.get("topic") and pr.get("session"):
            seen.setdefault(pr["topic"][:40], set()).add(pr["session"])
    return {k for k, sessions in seen.items() if len(sessions) >= 3}


def task_lines(items: list[dict], start: str, templates: set[str] | None = None) -> list[dict]:
    """One task = one line (the shape MR-Mem uses for one thing moving forward): its stages in time order,
    grouped by local day; changes made together (same day, same person, same action/minute) are one step.
    Coding-progress reports of one session within the same local hour fold into one step whose facts
    (files changed, checks) are merged; the session topic is shown on that session's first step only."""
    templates = (templates or set()) | template_topics(items)
    lines: dict[str, dict] = {}
    for item in sorted(reversed(items), key=lambda i: i["at"]):  # oldest first, ties in recorded order
        line = lines.setdefault(item["task_id"], {
            "task_id": item["task_id"], "title": item["title"], "state": item.get("task_state"),
            "first_at": item["at"], "last_at": item["at"], "earlier": (item.get("task_created_at") or start) < start,
            "goal": item.get("task_goal") or "", "next_action": item.get("task_next") or "", "days": []})
        line["goal"] = line["goal"] or item.get("task_goal") or ""
        line["next_action"] = line["next_action"] or item.get("task_next") or ""
        line["last_at"] = item["at"]
        if not line["days"] or line["days"][-1]["date"] != item["local_date"]:
            line["days"].append({"date": item["local_date"], "steps": []})
        steps = line["days"][-1]["steps"]
        who = item.get("actor_id") or "agent-run"
        pr = item.get("progress") or {}
        session_key = (pr.get("session"), item.get("local_hour")) if pr.get("session") else None
        same_minute = bool(steps and steps[-1]["at"][:16] == item["at"][:16])
        is_standing_wake = bool(item.get("source_ref") and str(item["source_ref"]).startswith("wake-"))
        same_source = bool(steps and item.get("source_ref") and steps[-1]["source_ref"] == item.get("source_ref")
                           and (not is_standing_wake or same_minute))
        same_session = bool(session_key and steps and steps[-1].get("session_key") == session_key)
        same = bool(steps and steps[-1]["actor_id"] == who and (
            same_session if session_key or steps[-1].get("session_key") else (same_source or same_minute)))
        if not same:
            steps.append({"at": item["at"], "actor_id": who, "source_ref": item.get("source_ref"),
                          "stages": [], "reasons": [], "summaries": [], "reports": [], "session_key": session_key})
        step = steps[-1]
        if item.get("handin"):  # the newest hand-in of the day is what the day's summary shows
            line["days"][-1]["handin"] = dict(item["handin"], at=item["at"], who=who)
        if session_key:
            step["until"] = item["at"]
        stage = {k: item[k] for k in ("type", "kind", "to_state", "status", "from_actor", "to_actor", "awaited",
                                      "reason", "at") if item.get(k) is not None}
        stage["who"] = who
        if pr.get("text") and not pr.get("head"):
            stage["said"] = pr["text"]
        elif item.get("kind") == "progress" and not pr.get("head") and item.get("summary"):
            stage["said"] = item["summary"]
        step["stages"].append(stage)
        if item.get("reason") and item["reason"] not in step["reasons"]:
            step["reasons"].append(item["reason"])
        if pr and (pr.get("head") or pr.get("facts") or pr.get("text")):
            rep = next((r for r in step["reports"] if pr.get("head") and r["head"] == pr["head"]), None)
            if rep is None:
                rep = {"head": pr.get("head", ""), "session": pr.get("session"), "topic": "", "facts": [],
                       "commit": "", "text": "", "detail": ""}
                step["reports"].append(rep)
            topic = pr.get("topic") or ""
            if topic and topic[:40] not in templates:
                rep["topic"] = topic
            _merge_facts(rep["facts"], pr.get("facts") or [])
            rep["commit"] = pr.get("commit") or rep["commit"]
            if pr.get("text"):
                rep["text"], rep["detail"] = pr["text"], pr.get("detail", "")
        elif item.get("summary") and item["summary"] not in step["summaries"]:
            step["summaries"].append(item["summary"])
    for line in lines.values():  # the page reads newest first: a session's topic sits on its newest step only
        reps = [rep for day in line["days"] for st in day["steps"] for rep in st.get("reports") or []]
        topics = {rep["session"]: rep["topic"] for rep in reps if rep.get("session") and rep.get("topic")}
        placed = set()
        for rep in reversed(reps):  # newest first
            sid = rep.get("session")
            rep["topic"] = topics.get(sid, "") if sid not in placed else ""
            placed.add(sid)
    return sorted(lines.values(), key=lambda line: line["last_at"], reverse=True)


def projects(database: str | Path, *, actor: ActorContext, project_id: str | None = None,
             requester_id: str | None = None) -> dict:
    """Project pool: each project with its visible open tasks, executor, progress, dues and blocks."""
    conn, role, tz = _open(database, actor)
    with closing(conn):
        where, args = _task_filter(conn, actor, role, project_id, requester_id)
        member = role in READ_ALL_ROLES
        tasks = conn.execute(
            f"""SELECT t.id, t.title, t.state, t.project_id, t.requester_id, t.assignee_id, t.next_action,
                       t.official_due_at, t.official_due_local, t.soft_due_at, t.updated_at,
                       r.current_executor_id, r.status AS responsibility_status
                FROM tasks t LEFT JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id
                WHERE t.workspace_id=? AND t.state NOT IN ('CANCELLED') {where}
                ORDER BY COALESCE(t.official_due_at, t.soft_due_at, '9999'), t.updated_at DESC""",
            (actor.workspace_id, *args)).fetchall()
        titles = {r["id"]: dict(r) for r in conn.execute(
            "SELECT id, title, goal, state FROM projects WHERE workspace_id=?", (actor.workspace_id,))}
    pool: dict[str | None, dict] = {}
    for t in tasks:
        key = t["project_id"]
        if key not in pool:
            meta = titles.get(key, {"id": None, "title": "未归入项目", "goal": "", "state": "active"})
            pool[key] = {**meta, "tasks": [], "counts": {}, "blocked": 0, "next_official_due": None}
        p = pool[key]
        task = {"id": t["id"], "title": t["title"], "state": t["state"], "official_due_at": t["official_due_at"],
                "official_due_local": t["official_due_local"]}
        if member:
            active = t["responsibility_status"] == "active"
            task.update(next_action=t["next_action"], soft_due_at=t["soft_due_at"], requester_id=t["requester_id"],
                        executor_id=t["current_executor_id"] if active else t["assignee_id"])
        p["tasks"].append(task)
        p["counts"][t["state"]] = p["counts"].get(t["state"], 0) + 1
        p["blocked"] += t["state"] == "BLOCKED"
        if t["state"] != "DONE" and t["official_due_at"] and (
                p["next_official_due"] is None or t["official_due_at"] < p["next_official_due"]):
            p["next_official_due"] = t["official_due_at"]
    for p in pool.values():
        total = sum(p["counts"].values())
        p["progress"] = {"done": p["counts"].get("DONE", 0), "total": total}
    if member and project_id is None and requester_id is None:  # empty active projects still belong in the pool
        for pid, meta in titles.items():
            if pid not in pool and meta["state"] in ("active", "paused"):
                pool[pid] = {**meta, "tasks": [], "counts": {}, "blocked": 0, "next_official_due": None,
                             "progress": {"done": 0, "total": 0}}
    ordered = sorted(pool.values(), key=lambda p: (p["id"] is None, p["next_official_due"] or "9999", p["title"]))
    return {"projects": ordered}


def companion_pending(database: str | Path, *, actor: ActorContext, bot_id: str, now: str | None = None,
                      since_days: int = 7, limit: int = 20) -> list[dict]:
    """Owner's own messages that the companion recorded but did not link to a task.

    The companion answers inline, so when it should have written a change and didn't, the trail
    stops at the inbox: the message is on record, and no task_link ties it to anything. This view
    surfaces those strays so the owner can create the missing task or link the message to an
    existing one by hand. The gap is diagnostic, not a safety hole — the message itself was not
    lost, only the task-side update that was expected to follow it."""
    conn, role, tz = _open(database, actor)
    with closing(conn):
        if role not in READ_ALL_ROLES:
            raise Forbidden("companion pending is for workspace members")
        if not isinstance(bot_id, str) or not bot_id.strip():
            return []
        base = datetime.fromisoformat(now[:-1] + "+00:00") if (now and now.endswith("Z")) else datetime.now(timezone.utc)
        cutoff = (base - timedelta(days=since_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = conn.execute(
            """SELECT i.id, i.raw_source_ref, i.received_at, i.chat_id, i.message_id, i.revision,
                      i.sender_principal_id, p.display_name AS sender_name
               FROM inbox_messages i
               LEFT JOIN principals p ON p.id = i.sender_principal_id
               WHERE i.workspace_id=? AND i.bot_id=? AND i.received_at >= ?
                 AND i.sender_principal_id IS NOT NULL AND i.retracted_at IS NULL
                 AND NOT EXISTS (
                   SELECT 1 FROM message_links ml
                   WHERE ml.workspace_id=i.workspace_id AND ml.inbox_id=i.id
                 )
                 AND NOT EXISTS (
                   SELECT 1 FROM task_events te
                   WHERE te.workspace_id=i.workspace_id
                     AND (te.source_ref = i.raw_source_ref
                          OR EXISTS (SELECT 1 FROM inbox_revisions ir
                                     WHERE ir.inbox_id=i.id AND ir.raw_source_ref=te.source_ref))
                 )
               ORDER BY i.received_at DESC LIMIT ?""",
            (actor.workspace_id, bot_id, cutoff, limit)).fetchall()
    out: list[dict] = []
    for r in rows:
        out.append({"inbox_id": r["id"], "received_at": r["received_at"], "chat_id": r["chat_id"],
                    "message_id": r["message_id"], "revision": r["revision"],
                    "sender_id": r["sender_principal_id"], "sender_name": r["sender_name"] or "",
                    "raw_source_ref": r["raw_source_ref"]})
    return out


def schedules(database: str | Path, *, actor: ActorContext, project_id: str | None = None) -> dict:
    """Recurring schedules and external watches for workspace team members (never requesters)."""
    conn, role, _ = _open(database, actor)
    with closing(conn):
        if role not in READ_ALL_ROLES:
            raise Forbidden("schedules and watches are for workspace members, not requesters")
        _narrow(conn, actor, project_id, None)
        ws = actor.workspace_id
        sched_rows = [dict(r) for r in conn.execute(
            """SELECT id, title, template_json, timezone, frequency, interval_n, local_time,
                      next_fire_local, next_fire_at, occurrences, max_occurrences, until_at,
                      active, anchor_day, created_at, updated_at
               FROM schedule_rules WHERE workspace_id=?
               ORDER BY active DESC, next_fire_at, title""", (ws,))]
        scheds = []
        for s in sched_rows:
            tpl = json.loads(s.get("template_json") or "{}")
            if project_id and tpl.get("project_id") != project_id:
                continue
            s["template"] = tpl
            scheds.append(s)
        clause, w_args = (" AND t.project_id=?", [project_id]) if project_id else ("", [])
        watches = [dict(r) for r in conn.execute(
            f"""SELECT w.id, w.task_id, w.dependency_id, w.source_kind, w.target_ref, w.expected_value,
                       w.last_observed_value, w.status, w.created_at, w.updated_at,
                       t.title AS task_title, t.version AS task_version, t.project_id
                FROM external_watches w
                LEFT JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
                WHERE w.workspace_id=? {clause}
                ORDER BY w.status='watching' DESC, w.updated_at DESC, w.id""", (ws, *w_args))]
    return {"schedules": scheds, "watches": watches}
