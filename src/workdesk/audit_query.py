"""Read-only WorkBench queries for executors the owner granted `audit_read`.

This replaces reading the SQLite file over a shell: an auditing Agent sees tasks,
events and deliverables through its own executor token, and every query it makes
is limited in size and never writes anything.
"""
from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation
from .storage import connect

AUDIT_READ = "audit_read"
PERSONAL_TRIAGE_READ = "personal_triage_read"
VALID_EXECUTOR_CAPABILITIES = (AUDIT_READ, PERSONAL_TRIAGE_READ)
MAX_ROWS = 200
TASK_STATES = ("INBOX", "READY", "DOING", "WAITING", "BLOCKED", "DONE", "CANCELLED")
DELIVERABLE_STATUSES = ("DRAFT", "SUBMITTED", "ACKNOWLEDGED", "REVIEW_REQUIRED", "ACCEPTED", "REJECTED")


def has_grant(conn, actor: ActorContext, capability: str) -> bool:
    return conn.execute(
        """SELECT 1 FROM executor_grants WHERE workspace_id=? AND principal_id=? AND capability=?
           AND revoked_at IS NULL""", (actor.workspace_id, actor.principal_id, capability)).fetchone() is not None


def grant(database: str | Path, *, workspace: str, principal: str, capability: str, granted_by: str,
          source_ref: str, now: str, revoke: bool = False) -> dict:
    """Owner/operator side (CLI). Granting again after a revoke re-activates the grant."""
    if capability not in VALID_EXECUTOR_CAPABILITIES:
        raise InvalidOperation(f"unknown capability {capability!r}", field="capability")
    with closing(connect(database)) as conn:
        with conn:
            role = conn.execute("SELECT role FROM memberships WHERE workspace_id=? AND principal_id=? AND active=1",
                                (workspace, granted_by)).fetchone()
            if role is None or role["role"] != "owner":
                raise Forbidden("only the workspace owner may grant executor capabilities")
            if revoke:
                conn.execute("""UPDATE executor_grants SET revoked_at=? WHERE workspace_id=? AND principal_id=?
                                AND capability=? AND revoked_at IS NULL""", (now, workspace, principal, capability))
            else:
                member = conn.execute(
                    """SELECT 1 FROM memberships m JOIN executor_bindings b
                         ON b.workspace_id=m.workspace_id AND b.principal_id=m.principal_id
                       WHERE m.workspace_id=? AND m.principal_id=? AND m.active=1""", (workspace, principal)).fetchone()
                if member is None:
                    raise InvalidOperation(f"{principal!r} is not a registered executor of this workspace",
                                           field="principal")
                conn.execute(
                    """INSERT INTO executor_grants(workspace_id,principal_id,capability,granted_by,grant_source_ref,
                         created_at,revoked_at) VALUES(?,?,?,?,?,?,NULL)
                       ON CONFLICT(workspace_id,principal_id,capability) DO UPDATE SET
                         granted_by=excluded.granted_by, grant_source_ref=excluded.grant_source_ref,
                         created_at=excluded.created_at, revoked_at=NULL""",
                    (workspace, principal, capability, granted_by, source_ref, now))
    return {"principal_id": principal, "capability": capability, "active": not revoke}


def _utc_arg(body: dict, key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.endswith("Z"):
        raise InvalidOperation(f"{key} must be canonical UTC ending in Z", field=key)
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise InvalidOperation(f"{key} is not a valid UTC timestamp", field=key) from exc
    return value


def _limit(body: dict) -> int:
    limit = body.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise InvalidOperation(f"limit must be an integer 1..{MAX_ROWS}", field="limit")
    return limit


def _event(row) -> dict:
    out = dict(row)
    for key in ("before_json", "after_json"):
        try:
            out[key[:-5]] = json.loads(out.pop(key) or "{}")
        except ValueError:
            out[key[:-5]] = {}
    if out.get("redacted_at"):
        # The owner deleted this record's content; an auditor sees that it existed, not what it said.
        out["before"], out["after"], out["reason"] = {}, {}, ""
    return out


def query(database: str | Path, tasks, actor: ActorContext, body: dict) -> dict:
    """kind = get_task | list_tasks | events | deliverables. Read-only; needs the audit_read grant."""
    with closing(connect(database)) as conn:
        if not has_grant(conn, actor, AUDIT_READ):
            raise Forbidden("audit_read has not been granted to this executor")
        kind = body.get("kind")
        ws = actor.workspace_id
        if kind == "get_task":
            task_id = body.get("task_id")
            detail = tasks.read(actor=actor, task_id=task_id)
            detail["events"] = [_event(r) for r in conn.execute(
                """SELECT id,actor_id,kind,evidence_type,source_ref,channel,reason,before_json,after_json,
                          occurred_at,recorded_at,redacted_at FROM task_events
                   WHERE workspace_id=? AND task_id=? ORDER BY occurred_at,recorded_at,id LIMIT 500""",
                (ws, task_id))]
            detail["deliverables_all"] = [dict(r) for r in conn.execute(
                "SELECT * FROM deliverables WHERE workspace_id=? AND task_id=? ORDER BY created_at,id", (ws, task_id))]
            return {"kind": kind, "result": detail}
        limit = _limit(body)
        since, until = _utc_arg(body, "since"), _utc_arg(body, "until")
        if kind == "list_tasks":
            where, args = ["workspace_id=?"], [ws]
            states = body.get("states")
            if states is not None:
                if not isinstance(states, list) or not states or any(s not in TASK_STATES for s in states):
                    raise InvalidOperation(f"states must be a list of {', '.join(TASK_STATES)}", field="states")
                where.append(f"state IN ({','.join('?' * len(states))})")
                args += states
            field = body.get("time_field", "updated_at")
            if field not in ("updated_at", "completed_at", "created_at"):
                raise InvalidOperation("time_field must be updated_at, completed_at or created_at", field="time_field")
            if since:
                where.append(f"{field}>=?")
                args.append(since)
            if until:
                where.append(f"{field}<?")
                args.append(until)
            rows = conn.execute(
                f"""SELECT id,title,state,priority,project_id,assignee_id,requester_id,created_at,updated_at,
                           completed_at,version FROM tasks WHERE {' AND '.join(where)}
                    ORDER BY {field} DESC, id LIMIT ?""", (*args, limit)).fetchall()
            return {"kind": kind, "result": [dict(r) for r in rows]}
        if kind == "events":
            where, args = ["workspace_id=?"], [ws]
            for key, column in (("task_id", "task_id"), ("actor_id", "actor_id"), ("channel", "channel")):
                if body.get(key) is not None:
                    where.append(f"{column}=?")
                    args.append(str(body[key]))
            kinds = body.get("kinds")
            if kinds is not None:
                if not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) for k in kinds):
                    raise InvalidOperation("kinds must be a list of event kinds", field="kinds")
                where.append(f"kind IN ({','.join('?' * len(kinds))})")
                args += kinds
            if since:
                where.append("occurred_at>=?")
                args.append(since)
            if until:
                where.append("occurred_at<?")
                args.append(until)
            rows = conn.execute(
                f"""SELECT id,task_id,actor_id,kind,evidence_type,source_ref,channel,reason,before_json,after_json,
                           occurred_at,recorded_at,redacted_at FROM task_events WHERE {' AND '.join(where)}
                    ORDER BY occurred_at DESC, id LIMIT ?""", (*args, limit)).fetchall()
            return {"kind": kind, "result": [_event(r) for r in rows]}
        if kind == "deliverables":
            where, args = ["d.workspace_id=?"], [ws]
            statuses = body.get("statuses")
            if statuses is not None:
                if not isinstance(statuses, list) or not statuses or any(s not in DELIVERABLE_STATUSES for s in statuses):
                    raise InvalidOperation(f"statuses must be a list of {', '.join(DELIVERABLE_STATUSES)}",
                                           field="statuses")
                where.append(f"d.status IN ({','.join('?' * len(statuses))})")
                args += statuses
            if since:
                where.append("d.updated_at>=?")
                args.append(since)
            rows = conn.execute(
                f"""SELECT d.*, t.title AS task_title, t.state AS task_state FROM deliverables d
                    JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                    WHERE {' AND '.join(where)} ORDER BY d.updated_at DESC, d.id LIMIT ?""",
                (*args, limit)).fetchall()
            return {"kind": kind, "result": [dict(r) for r in rows]}
        raise InvalidOperation("kind must be get_task, list_tasks, events or deliverables", field="kind")
