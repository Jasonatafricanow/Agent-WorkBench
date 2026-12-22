"""Transactional SQLite implementation of the WorkBench TaskService.

One `apply` batch is all-or-nothing: task snapshots, append-only task events,
responsibility changes, human action requests, wake events and the command
receipt commit in a single `BEGIN IMMEDIATE` transaction.

Authority rules enforced here (not in the model or the tool facade):
- the caller's role is re-read from `memberships` on every call; a stale or
  forged ActorContext fails closed;
- a `requester` (e.g. an external collaborator on Telegram) only sees tasks they
  requested, gets a reduced view, and can only file requests/notes; a task that
  is not visible is reported exactly like a missing one;
- DONE / CANCELLED / reopen and changing an existing official due need strong
  evidence (`explicit_user` or `verified_tool`) plus a source_ref and reason;
- moving a due date later needs a delay kind and reason;
- delegation can only narrow an owner-approved, versioned work-class profile,
  and only the human owner may change responsibility or autonomy.

The Host owns Runs, tool permissions and side effects; nothing here calls a model,
sends a message or grants a tool.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import ActorContext
from .delegation import AutonomyLevel, DelegationEnvelope, route_action
from .errors import (
    EvidenceRequired, Forbidden, IdempotencyConflict, InvalidOperation,
    NotFound, VersionConflict, WorkbenchError,
)
from .storage import read_snapshot, utc_now, write_transaction

EVIDENCE = frozenset({"explicit_user", "verified_tool", "reported_third_party", "inferred", "system"})
STRONG_EVIDENCE = frozenset({"explicit_user", "verified_tool"})
READ_ALL_ROLES = frozenset({"owner", "editor", "viewer", "scheduler"})
# What a requester may see of their own request's history: their own events, and the outward
# milestones (creation, state, official due). Internal work (soft dues, progress notes) stays hidden.
REQUESTER_EVENT_SCOPE = (
    "AND t.requester_id=? AND (e.actor_id=? OR e.kind IN ('created','state_changed','official_due_set')"
    " OR (e.kind IN ('patched','delayed') AND json_extract(e.after_json,'$.official_due_at') IS NOT NULL))")
WRITE_ROLES = frozenset({"owner", "editor"})
STATES = ("INBOX", "READY", "DOING", "WAITING", "BLOCKED", "DONE", "CANCELLED")
OPEN_STATES = frozenset(STATES[:5])
TRANSITIONS = {
    "INBOX": {"READY", "DOING", "DONE", "CANCELLED"},  # "that one is done" straight from the inbox (11-20); closing still needs evidence
    "READY": {"DOING", "WAITING", "BLOCKED", "DONE", "CANCELLED"},
    "DOING": {"READY", "WAITING", "BLOCKED", "DONE", "CANCELLED"},
    "WAITING": {"READY", "DOING", "BLOCKED", "DONE", "CANCELLED"},
    "BLOCKED": {"READY", "DOING", "WAITING", "DONE", "CANCELLED"},
    "DONE": {"READY"},
    "CANCELLED": {"READY"},
}
DELAY_KINDS = frozenset({
    "external_wait", "reprioritized", "underestimated", "blocked",
    "unavailable", "scope_changed", "other",
})
LEVELS = tuple(level.name.lower() for level in AutonomyLevel)
STEP_KINDS = ("deliverable", "internal_step")
PATCHABLE = ("title", "goal", "next_action", "priority", "soft_due_at",
             "planned_start_at", "official_due_at", "project_id", "assignee_id", "step_kind")
DUE_FIELDS = ("soft_due_at", "official_due_at")
# respond_human_action / update_deliverable: a requester answers what was asked of them or reviews deliverables on their own request.
REQUESTER_OPS = frozenset({"create_task", "append_progress", "request_human_action", "link_inbox",
                           "respond_human_action", "update_deliverable"})
# Ops that only append related records; they bump the task version but do not
# overwrite task fields, so the caller need not hold the latest version.
NO_VERSION_CHECK = frozenset({"set_focus", "link_inbox", "respond_human_action"})
MAX_TEXT = 4000

DONE_SUMMARY_HISTORY_HEADER = "---\n【历史记录】"
DONE_SUMMARY_HISTORY_SEP = f"\n\n{DONE_SUMMARY_HISTORY_HEADER}\n"


def split_done_summary(raw: str | None) -> tuple[str, str]:
    """Split `tasks.done_summary` into `(latest_summary, history_log)`.

    New entries are written newest-first using `DONE_SUMMARY_HISTORY_SEP` between the latest
    entry and older entries. Legacy rows without the separator were stored oldest-first, so we
    return their final block as `latest_summary` and the remaining blocks newest-first as history.
    """
    text = (raw or "").strip()
    if not text:
        return "", ""
    if DONE_SUMMARY_HISTORY_SEP in text:
        latest, history = text.split(DONE_SUMMARY_HISTORY_SEP, 1)
        return latest.strip(), history.strip()
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    if len(blocks) <= 1:
        return text, ""
    return blocks[-1], "\n\n".join(reversed(blocks[:-1]))


def latest_done_summary(raw: str | None) -> str:
    """Return the newest entry from `tasks.done_summary` (compatible with both new and legacy rows)."""
    return split_done_summary(raw)[0]


def format_done_summary(newest_first: list[str], *, max_len: int = MAX_TEXT) -> str:
    """Format progress entries newest-first within `max_len`, preserving the latest entry intact."""
    entries = [(e or "").strip() for e in newest_first if (e or "").strip()]
    if not entries:
        return ""
    latest = entries[0]
    if len(latest) >= max_len or len(entries) == 1:
        return latest[:max_len]
    rem = max_len - len(latest) - len(DONE_SUMMARY_HISTORY_SEP)
    if rem <= 0:
        return latest
    kept_hist: list[str] = []
    total = 0
    for block in entries[1:]:
        add = len(block) + (2 if kept_hist else 0)
        if total + add > rem:
            if not kept_hist and rem >= 40:
                kept_hist.append(block[:rem].rstrip())
            break
        kept_hist.append(block)
        total += add
    if not kept_hist:
        return latest
    return latest + DONE_SUMMARY_HISTORY_SEP + "\n\n".join(kept_hist)


def prepend_done_summary(prev: str | None, new_text: str | None, *, max_len: int = MAX_TEXT) -> str:
    """Prepend `new_text` above `prev` so the latest valid delivery always appears at the top."""
    cur = (new_text or "").strip()
    old = (prev or "").strip()
    if not cur:
        return old[:max_len]
    if not old:
        return cur[:max_len]
    prev_latest, prev_history = split_done_summary(old)
    entries = [cur]
    if prev_latest:
        entries.append(prev_latest)
    if prev_history:
        entries.extend(b.strip() for b in prev_history.split("\n\n") if b.strip())
    return format_done_summary(entries, max_len=max_len)


def _attach_summary_parts(task_dict: dict[str, Any]) -> dict[str, Any]:
    latest, history = split_done_summary(task_dict.get("done_summary"))
    task_dict["latest_summary"] = latest
    task_dict["history_log"] = history
    return task_dict

_VERSION_SUFFIX_RE = re.compile(r"(?:\s*\(v\d+\))+\s*$")


def compute_progress_fingerprint(
    git_head: str = "",
    changed_files_digest: str = "",
    error_signature: str = "",
) -> str:
    """Deterministic SHA-256 progress fingerprint for zero-progress circuit breaking (ADR-0007)."""
    raw = f"{(git_head or '').strip()}|{(changed_files_digest or '').strip()}|{(error_signature or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_continue_stop_reason(raw: Any) -> str | None:
    """Return canonical auto-continue stop reason ('time_budget' | 'context_near_limit') or None."""
    if not isinstance(raw, str):
        return None
    low = raw.strip().lower()
    if not low:
        return None
    if low in ("time_budget", "soft_timeout") or low.startswith(
        ("time_budget:", "soft_timeout:", "coordinator_wrap_up:time_budget", "coordinator_wrap_up:soft_timeout")
    ):
        return "time_budget"
    if low == "context_near_limit" or low.startswith(
        ("context_near_limit:", "coordinator_wrap_up:context_near_limit")
    ):
        return "context_near_limit"
    return None


def _strip_version_suffix(title: str) -> str:
    """Remove trailing `(vN)` markers an agent copied back from a prior deliverable title.
    The system appends its own `(v{revision})` in the owner notice, so repeating it in
    the stored title produces the `… (v3) (v3)` the owner saw on Telegram."""
    return _VERSION_SUFFIX_RE.sub("", title).rstrip()


def _extract_next_step_from_report_text(text: str) -> str:
    """Extract structured `下一步：...` from an agent hand-in report body as a fallback."""
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        for prefix in ("下一步：", "下一步:"):
            if line.startswith(prefix):
                val = line[len(prefix):].strip()
                if val:
                    return val[:MAX_TEXT]
    return ""


def _delay_problem(op: dict) -> str:
    """Say exactly what a later due date is missing, so the caller fixes it in one retry."""
    kind = op.get("delay_kind")
    if kind is None:
        what = "delay_kind is missing"
    elif kind not in DELAY_KINDS:
        what = f"delay_kind {kind!r} is not one of {', '.join(sorted(DELAY_KINDS))}"
    else:
        what = "reason is missing"
    return f"moving a due date later needs delay_kind and reason: {what}"


def _utc(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise InvalidOperation(f"{field} must be canonical UTC ending in Z", field=field)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise InvalidOperation(f"{field} is not a valid UTC timestamp", field=field) from exc
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _opt_utc(value: Any, field: str) -> str | None:
    return None if value is None else _utc(value, field)


def _local_to_utc(local_at: Any, tz_name: Any) -> str:
    if not isinstance(local_at, str) or not isinstance(tz_name, str):
        raise InvalidOperation("local_at and timezone are required")
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidOperation("unknown IANA timezone", field="timezone") from exc
    try:
        naive = datetime.fromisoformat(local_at)
    except ValueError as exc:
        raise InvalidOperation("local_at must be YYYY-MM-DDTHH:MM[:SS]", field="local_at") from exc
    if naive.tzinfo is not None:
        raise InvalidOperation("local_at must not carry an offset; pass timezone", field="local_at")
    return naive.replace(tzinfo=zone).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plus_days(now: str, days: int) -> str:
    from datetime import timedelta
    return (datetime.fromisoformat(now[:-1]) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any, field: str, *, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise InvalidOperation(f"{field} is required", field=field)
    if len(value) > MAX_TEXT:
        raise InvalidOperation(f"{field} too long", field=field)
    return value.strip()


def _str_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise InvalidOperation(f"{field} must be a list of nonempty strings", field=field)
    return sorted(set(value))


def _obj(value: Any, field: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvalidOperation(f"{field} must be an object", field=field)
    return value


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def _normalize_attachments(raw: Any, *, allow_paths: bool = False) -> list[dict]:
    """Accept op.get('attachments') and return a list of send-intent dicts the dispatcher can act on.
    Each entry carries `kind` ('photo' for sendPhoto, 'document' for sendDocument) and:
      - `bytes_b64`: standard base64 the dispatcher decodes and uploads (the ONLY channel accepted
        from remote/HTTP executors — bare host paths are rejected/ignored to prevent arbitrary file reads);
      - `path`: ONLY accepted when `allow_paths=True` (trusted local callers).
    Local image `artifact_ref` strings are NEVER implicitly promoted to host file reads."""
    import base64
    out: list[dict] = []
    MAX_B64_PER_ITEM = 350_000  # ~260 KB decoded; within Telegram photo/document limits with headroom
    MAX_ITEMS = 8  # Telegram media group caps at 10; we also leave room for the caption message

    def _add(item: Any) -> None:
        if isinstance(item, str):
            if not allow_paths:
                return
            path = item.strip()
            if not path:
                return
            kind = "photo" if path.lower().endswith(_IMAGE_SUFFIXES) else "document"
            out.append({"kind": kind, "path": path[:400]})
            return
        if not isinstance(item, dict):
            return
        kind = str(item.get("kind") or "").strip().lower()
        name = str(item["name"])[:120] if item.get("name") else ""
        if item.get("bytes_b64"):
            data = str(item["bytes_b64"]).strip()
            if not data or len(data) > MAX_B64_PER_ITEM:
                return
            try:
                base64.b64decode(data, validate=True)
            except (ValueError, TypeError):
                return
            if kind not in ("photo", "document"):
                kind = "photo" if name.lower().endswith(_IMAGE_SUFFIXES) else "document"
            entry = {"kind": kind, "bytes_b64": data}
            if name:
                entry["name"] = name
            out.append(entry)
            return
        if allow_paths and item.get("path"):
            path = str(item["path"])[:400]
            if kind not in ("photo", "document"):
                kind = "photo" if path.lower().endswith(_IMAGE_SUFFIXES) else "document"
            entry = {"kind": kind, "path": path}
            if name:
                entry["name"] = name
            out.append(entry)

    if isinstance(raw, list):
        for item in raw[:MAX_ITEMS]:
            _add(item)
    elif isinstance(raw, str) and raw.strip():
        _add(raw)
    return out[:MAX_ITEMS]


def _payload_hash(actor: ActorContext, operations: list[dict]) -> str:
    body = {"workspace": actor.workspace_id, "principal": actor.principal_id, "ops": operations}
    return hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()


class SqliteTaskService:
    """Implements `contracts.TaskService` on the WorkBench SQL schema."""

    def __init__(self, database: str | Path, *, clock: Callable[[], str] = utc_now,
                 new_id: Callable[[str], str] | None = None):
        self._database = str(database)
        self._clock = clock
        self._new_id = new_id or (lambda prefix: f"{prefix}-{uuid.uuid4().hex}")

    # ------------------------------------------------------------------ access
    @staticmethod
    def _role(conn: sqlite3.Connection, actor: ActorContext) -> str:
        row = conn.execute(
            """SELECT m.role FROM memberships m JOIN principals p ON p.id=m.principal_id
               WHERE m.workspace_id=? AND m.principal_id=? AND m.active=1 AND p.active=1""",
            (actor.workspace_id, actor.principal_id),
        ).fetchone()
        if row is None or row["role"] != actor.role:
            raise Forbidden("actor is not an active member with this role")
        return row["role"]

    @staticmethod
    def _visible_task(conn, actor: ActorContext, role: str, task_id: Any) -> sqlite3.Row:
        if not isinstance(task_id, str) or not task_id.strip():
            raise InvalidOperation("task_id is required", field="task_id")
        row = conn.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?",
                           (actor.workspace_id, task_id)).fetchone()
        if row is None:
            raise NotFound("task not found")
        if role in READ_ALL_ROLES:
            return row
        if role == "requester" and row["requester_id"] == actor.principal_id:
            return row
        raise NotFound("task not found")

    @staticmethod
    def _workspace(conn, workspace_id: str) -> sqlite3.Row:
        return conn.execute("SELECT * FROM workspaces WHERE id=?", (workspace_id,)).fetchone()

    # -------------------------------------------------------------------- reads
    def _denied(self, actor: ActorContext, action: str, code: str) -> None:
        """Write the refusal in its own transaction (the failed one rolls back). No content, no target id."""
        import threading
        def write():
            try:
                with write_transaction(self._database) as conn:
                    conn.execute("INSERT INTO access_denials VALUES(?,?,?,?,?)",
                                 (actor.workspace_id, actor.principal_id, action, code, self._clock()))
            except Exception:  # noqa: BLE001 - auditing must never break the caller
                pass
        # The failing apply still holds the write lock; record after it is released.
        threading.Timer(0.05, write).start()

    def read(self, *, actor: ActorContext, task_id: str) -> dict[str, Any]:
        with read_snapshot(self._database) as conn:
            role = self._role(conn, actor)
            try:
                task = self._visible_task(conn, actor, role, task_id)
            except NotFound:
                self._denied(actor, "read", "NOT_FOUND")
                raise
            if role == "requester":
                return {"view": "requester", "task": self._requester_view(task),
                        "notes": [dict(r) for r in conn.execute(
                            """SELECT kind,reason,occurred_at FROM task_events
                               WHERE workspace_id=? AND task_id=? AND actor_id=?
                               ORDER BY recorded_at,id""",
                            (actor.workspace_id, task_id, actor.principal_id))]}
            ws = actor.workspace_id
            src_rows = conn.execute(
                """SELECT ml.relation, i.id, i.platform, i.bot_id, i.sender_principal_id, i.raw_source_ref,
                          i.revision, i.received_at, i.edited_at, i.retracted_at, i.retracted_source_ref
                   FROM message_links ml JOIN inbox_messages i
                     ON i.workspace_id=ml.workspace_id AND i.id=ml.inbox_id
                   WHERE ml.workspace_id=? AND ml.task_id=? ORDER BY i.received_at, ml.relation""",
                (ws, task_id)).fetchall()
            att_map: dict[str, list[dict]] = {}
            if src_rows:
                in_ids = list({r["id"] for r in src_rows})
                marks = ",".join("?" * len(in_ids))
                for att in conn.execute(
                        f"""SELECT id, inbox_id, kind, file_name, mime_type, file_size, file_ref, caption, created_at
                            FROM inbox_attachments WHERE workspace_id=? AND inbox_id IN ({marks})
                            ORDER BY created_at, rowid""", (ws, *in_ids)):
                    att_map.setdefault(att["inbox_id"], []).append(dict(att))
            sources = [dict(r) | {"attachments": att_map.get(r["id"], [])} for r in src_rows]
            return {
                "view": "full",
                "task": _attach_summary_parts(dict(task)),
                "focus": [r["slot"] for r in conn.execute(
                    "SELECT slot FROM task_focus WHERE workspace_id=? AND task_id=?", (ws, task_id))],
                "dependencies": [dict(r) for r in conn.execute(
                    "SELECT * FROM dependencies WHERE workspace_id=? AND task_id=? ORDER BY created_at,id",
                    (ws, task_id))],
                "reminders": [dict(r) for r in conn.execute(
                    """SELECT * FROM reminders WHERE workspace_id=? AND task_id=?
                       AND status!='cancelled' ORDER BY due_at,id""", (ws, task_id))],
                "responsibility": self._row_dict(conn.execute(
                    "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                    (ws, task_id)).fetchone()),
                "human_actions": [dict(r) for r in conn.execute(
                    """SELECT * FROM human_action_requests WHERE workspace_id=? AND task_id=?
                       ORDER BY created_at,id""", (ws, task_id))],
                "approvals": [dict(r) for r in conn.execute(
                    """SELECT * FROM approval_requests WHERE workspace_id=? AND task_id=?
                       ORDER BY created_at DESC,id""", (ws, task_id))],
                "commitments": [dict(r) for r in conn.execute(
                    "SELECT * FROM commitments WHERE workspace_id=? AND task_id=? ORDER BY created_at,id",
                    (ws, task_id))],
                "deliverables": self._attach_latest_reviews(conn, ws, [dict(r) for r in conn.execute(
                    "SELECT * FROM deliverables WHERE workspace_id=? AND task_id=? ORDER BY created_at,id",
                    (ws, task_id))]),
                "watches": [dict(r) for r in conn.execute(
                    "SELECT * FROM external_watches WHERE workspace_id=? AND task_id=? ORDER BY created_at,id",
                    (ws, task_id))],
                "sources": sources,
                "latest_checkpoint": self._row_dict(conn.execute(
                    """SELECT * FROM work_checkpoints WHERE workspace_id=? AND task_id=?
                       ORDER BY created_at DESC, rowid DESC LIMIT 1""", (ws, task_id)).fetchone()),
                "events": [dict(r) for r in conn.execute(
                    """SELECT * FROM (SELECT rowid AS seq, * FROM task_events WHERE workspace_id=? AND task_id=?
                       ORDER BY recorded_at DESC, seq DESC LIMIT 100) ORDER BY recorded_at, seq""",
                    (ws, task_id))],
            }

    @staticmethod
    def _owner_next(conn, ws: str, owner: str, now: str, limit: int,
                    *, exclude: str | None = None) -> list[dict[str, Any]]:
        """Rank actionable owner work before limiting, shared by the dashboard and Agent tools."""
        zone = ZoneInfo(SqliteTaskService._workspace(conn, ws)["timezone"])
        ts = now[:-1] + "+00:00" if now.endswith("Z") else now
        local_now = datetime.fromisoformat(ts).astimezone(zone)
        tomorrow = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = tomorrow.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [_attach_summary_parts(dict(row)) for row in conn.execute(
            """WITH candidates AS (
                 SELECT t.*, f.slot,
                        CASE WHEN t.soft_due_at IS NULL THEN t.official_due_at
                             WHEN t.official_due_at IS NULL THEN t.soft_due_at
                             ELSE MIN(t.soft_due_at, t.official_due_at) END AS next_due_at
                 FROM tasks t
                 LEFT JOIN task_focus f ON f.workspace_id=t.workspace_id AND f.task_id=t.id
                 LEFT JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id
                 WHERE t.workspace_id=? AND t.state IN ('INBOX','READY','DOING')
                   AND t.title NOT LIKE '% 开发进度'
                   AND NOT EXISTS (
                     SELECT 1 FROM coding_device_clients c
                     WHERE c.workspace_id=t.workspace_id AND c.card_id=t.id
                   )
                   AND COALESCE(CASE WHEN r.status='active' THEN r.current_executor_id END, t.assignee_id, ?)=?
                   AND (f.slot IS NULL OR f.slot!='NOW') AND (? IS NULL OR t.id!=?)
               ) SELECT * FROM candidates
                 ORDER BY CASE WHEN next_due_at<=? THEN 0 WHEN next_due_at<? THEN 1 ELSE 2 END,
                          priority, next_due_at IS NULL, next_due_at,
                          CASE slot WHEN 'NEXT1' THEN 0 WHEN 'NEXT2' THEN 1 ELSE 2 END,
                          created_at, id
                 LIMIT ?""",
            (ws, owner, owner, exclude, exclude, now, cutoff, limit))]

    def overview(self, *, actor: ActorContext, limit: int) -> dict[str, Any]:
        now = self._clock()
        with read_snapshot(self._database) as conn:
            role = self._role(conn, actor)
            ws = actor.workspace_id
            if role == "requester":
                rows = conn.execute(
                    """SELECT * FROM tasks WHERE workspace_id=? AND requester_id=?
                       ORDER BY updated_at DESC, id LIMIT ?""", (ws, actor.principal_id, limit))
                return {"view": "requester", "tasks": [self._requester_view(r) for r in rows]}

            def tasks(where: str, args: tuple = (), order: str = "priority, updated_at DESC, id"):
                return [_attach_summary_parts(dict(r)) for r in conn.execute(
                    f"SELECT * FROM tasks WHERE workspace_id=? AND {where} ORDER BY {order} LIMIT ?",
                    (ws, *args, limit))]

            focus = {r["slot"]: self._row_dict(conn.execute(
                         "SELECT id,title,state,next_action,soft_due_at,official_due_at,version "
                         "FROM tasks WHERE workspace_id=? AND id=?", (ws, r["task_id"])).fetchone())
                     for r in conn.execute(
                         "SELECT slot,task_id FROM task_focus WHERE workspace_id=? AND task_id IS NOT NULL", (ws,))}
            owner_id = self._workspace(conn, ws)["owner_id"]
            waiting = tasks("state='WAITING'")
            for task in waiting:
                task["waiting_on"] = [dict(r) for r in conn.execute(
                    """SELECT id,kind,awaited_outcome,responsible_principal_id,holder_name,created_at
                       FROM dependencies WHERE workspace_id=? AND task_id=? AND status='open'""",
                    (ws, task["id"]))]
            return {
                "view": "full",
                "now": now,
                "next_for_owner": self._owner_next(conn, ws, owner_id, now, limit),
                "focus": {slot: focus.get(slot) for slot in ("NOW", "NEXT1", "NEXT2")},
                "inbox": tasks("state='INBOX'", order="created_at, id"),
                "ready": tasks("state='READY'"),
                "doing": tasks("state='DOING'"),
                "waiting": waiting,
                "blocked": tasks("state='BLOCKED'"),
                "overdue": tasks(
                    "state NOT IN ('DONE','CANCELLED') AND ((soft_due_at IS NOT NULL AND soft_due_at<?)"
                    " OR (official_due_at IS NOT NULL AND official_due_at<?))", (now, now),
                    order="COALESCE(official_due_at, soft_due_at), id"),
                "recently_done": tasks("state='DONE' AND completed_at>=?", (_plus_days(now, -7),),
                                       order="completed_at DESC, id"),
                "due_this_week": tasks(
                    "state NOT IN ('DONE','CANCELLED') AND COALESCE(official_due_at, soft_due_at) BETWEEN ? AND ?",
                    (now, _plus_days(now, 7)), order="COALESCE(official_due_at, soft_due_at), id"),
                "upcoming_followups": [dict(r) for r in conn.execute(
                    """SELECT r.id, r.task_id, t.title, r.due_at, r.kind, r.recipient_principal_id, r.repeats_left
                       FROM reminders r JOIN tasks t ON t.workspace_id=r.workspace_id AND t.id=r.task_id
                       WHERE r.workspace_id=? AND r.status='scheduled' ORDER BY r.due_at LIMIT ?""", (ws, limit))],
                "commitments_open": [dict(r) | {"direction": "owner_owes" if r["promisor_id"] == owner_id
                                                else "owed_to_owner" if r["promisee_id"] == owner_id
                                                else "third_party"}
                                     for r in conn.execute(
                    """SELECT id,task_id,promisor_id,promisee_id,promise_text,due_at,due_local FROM commitments
                       WHERE workspace_id=? AND status='open' ORDER BY due_at IS NULL, due_at LIMIT ?""",
                    (ws, limit))],
                "deliverables_pending": self._attach_latest_reviews(conn, ws, [dict(r) for r in conn.execute(
                    """SELECT d.id,d.task_id,t.title AS task_title,t.goal AS task_goal,t.done_summary AS task_done_summary,
                              d.title,d.artifact_ref,d.status,d.revision,d.submitted_at,
                              d.kind,d.executor_model,d.review_status,d.review_executor_id,d.rework_count,
                              d.boss_summary,d.verify_hint,d.boss_why,d.boss_what,d.boss_blocker,d.boss_verify,
                              d.keep_open,t.step_kind
                       FROM deliverables d
                       JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                       WHERE d.workspace_id=? AND d.status NOT IN ('ACCEPTED')
                         AND t.state NOT IN ('DONE','CANCELLED')
                         AND NOT (
                           t.step_kind='internal_step' AND d.review_status='passed'
                           AND EXISTS (
                             SELECT 1 FROM task_events ev
                             WHERE ev.workspace_id=d.workspace_id AND ev.task_id=d.task_id AND ev.kind='step_verified'
                           )
                         )
                       ORDER BY d.updated_at DESC LIMIT ?""",
                    (ws, limit))]),
                "my_approvals": [dict(r) for r in conn.execute(
                    """SELECT id,task_id,requested_by,tool_name,request_summary,details_text,host_deferred_ref,created_at,expires_at FROM approval_requests
                       WHERE workspace_id=? AND approver_id=? AND status='pending' ORDER BY created_at LIMIT ?""",
                    (ws, actor.principal_id, limit))],
                "unknown_outcomes": self._enriched_unknown_outcomes(conn, ws, limit),
                "my_human_actions": [dict(r) for r in conn.execute(
                    """SELECT * FROM human_action_requests WHERE workspace_id=? AND assignee_principal_id=?
                       AND status IN ('pending','in_progress') ORDER BY
                       CASE urgency WHEN 'interrupt' THEN 0 WHEN 'notify' THEN 1 ELSE 2 END,
                       due_at IS NULL, due_at, created_at LIMIT ?""", (ws, actor.principal_id, limit))],
                "triage_report": self._latest_triage_report(conn, ws),
            }

    def _latest_triage_report(self, conn, ws: str) -> dict[str, Any] | None:
        row = conn.execute(
            """SELECT * FROM deliverable_triage_reports
               WHERE workspace_id=? AND status IN ('open', 'pending')
               ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, created_at DESC LIMIT 1""",
            (ws,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["recommendations"] = json.loads(d.pop("recommendations_json") or "[]")
        except ValueError:
            d["recommendations"] = []
        return d

    def changes_since(self, *, actor: ActorContext, view: str = "default", limit: int = 200,
                      mark_seen: bool = False) -> dict[str, Any]:
        """Events the caller has not seen in this view; empty means nothing changed."""
        if not isinstance(view, str) or not view.strip():
            raise InvalidOperation("view is required")
        now = self._clock()
        with write_transaction(self._database) as conn:
            role = self._role(conn, actor)
            ws = actor.workspace_id
            mark = conn.execute(
                "SELECT last_seen_seq FROM view_watermarks WHERE workspace_id=? AND principal_id=? AND view=?",
                (ws, actor.principal_id, view)).fetchone()
            since = mark["last_seen_seq"] if mark else 0
            scope, args = ("", ()) if role in READ_ALL_ROLES else (
                REQUESTER_EVENT_SCOPE, (actor.principal_id, actor.principal_id))
            rows = conn.execute(
                f"""SELECT e.rowid AS seq, e.task_id, t.title, e.kind, e.actor_id, e.reason, e.after_json,
                          e.evidence_type, e.occurred_at
                    FROM task_events e JOIN tasks t ON t.workspace_id=e.workspace_id AND t.id=e.task_id
                    WHERE e.workspace_id=? AND e.rowid>? {scope} ORDER BY e.rowid LIMIT ?""",
                (ws, since, *args, limit)).fetchall()
            events = [dict(r) for r in rows]
            if role == "requester":
                for event in events:
                    event.pop("after_json")
                    event.pop("evidence_type")
                    if event["actor_id"] != actor.principal_id:
                        event["reason"], event["actor_id"] = "", None
            last = events[-1]["seq"] if events else since
            if mark_seen and last > since:
                conn.execute(
                    """INSERT INTO view_watermarks(workspace_id,principal_id,view,last_seen_seq,updated_at)
                       VALUES(?,?,?,?,?) ON CONFLICT(workspace_id,principal_id,view)
                       DO UPDATE SET last_seen_seq=excluded.last_seen_seq, updated_at=excluded.updated_at""",
                    (ws, actor.principal_id, view, last, now))
            by_kind: dict[str, int] = {}
            for event in events:
                by_kind[event["kind"]] = by_kind.get(event["kind"], 0) + 1
            return {"since_seq": since, "until_seq": last, "unchanged": not events,
                    "counts": by_kind, "events": events}

    def evaluate_action(self, *, actor: ActorContext, task_id: str, action: str,
                        triggered_conditions: list[str] | tuple[str, ...] = (),
                        recipient_id: str | None = None) -> dict[str, Any]:
        """Host-side routing check for a proposed business action (not a tool grant).
        Conditions the Host reports can only add to what WorkBench derives itself: "new_recipient" is
        decided here from delivery history, never from the model's own flag."""
        triggered_conditions = list(triggered_conditions)
        with read_snapshot(self._database) as conn:
            if recipient_id is not None and not conn.execute(
                    """SELECT 1 FROM delivery_outbox WHERE workspace_id=? AND recipient_principal_id=?
                       AND status='sent' AND provider_message_id IS NOT NULL""",
                    (actor.workspace_id, recipient_id)).fetchone():
                triggered_conditions.append("new_recipient")
            role = self._role(conn, actor)
            if role == "requester":
                raise Forbidden("requesters cannot evaluate delegated actions")
            self._visible_task(conn, actor, role, task_id)
            resp = conn.execute("SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                                (actor.workspace_id, task_id)).fetchone()
            if resp is None or resp["status"] == "revoked":
                return {"route": "out_of_scope", "reason": "no active delegation for this task"}
            if resp["status"] == "paused":
                return {"route": "human_execution_required", "reason": "delegation paused by owner"}
            if resp["current_executor_id"] != actor.principal_id:
                return {"route": "out_of_scope", "reason": "caller is not the current executor of this task"}
            profile = self._profile(conn, actor.workspace_id, resp["profile_id"]) if resp["profile_id"] else None
            if profile is not None and profile["status"] != "active":
                return {"route": "human_approval_required",
                        "reason": "the work-class profile changed; the owner must re-confirm this delegation"}
            envelope = self._envelope(resp, profile)
            route = route_action(envelope, action=action, triggered_conditions=triggered_conditions)
            return {"route": route.value, "executor_id": resp["current_executor_id"],
                    "autonomy_level": resp["autonomy_level"], "profile_version": resp["profile_version"]}

    # ------------------------------------------------------------------- writes
    def apply(self, *, actor: ActorContext, idempotency_key: str,
              operations: list[dict[str, Any]], _connection=None) -> list[dict[str, Any]]:
        from contextlib import nullcontext
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise InvalidOperation("idempotency_key required")
        payload_hash = _payload_hash(actor, operations)
        with (write_transaction(self._database) if _connection is None else nullcontext(_connection)) as conn:
            now = self._clock()
            # Claim the receipt first and let its primary key arbitrate. A prior SELECT would only be
            # safe under SQLite's whole-database write lock; with row-level locking (PostgreSQL READ
            # COMMITTED) two writers with the same key could both see "no receipt", both run the batch,
            # and the loser would fail on the receipt insert instead of getting the stored result.
            # The receipt row is written and filled in this same transaction, so nobody ever reads
            # the placeholder.
            # Unknown workspace: answer Forbidden before the insert. Catching the FK error afterwards would
            # not port, because PostgreSQL aborts the transaction on it and the follow-up query fails too.
            if conn.execute("SELECT 1 FROM workspaces WHERE id=?", (actor.workspace_id,)).fetchone() is None:
                self._role(conn, actor)
            claimed = conn.execute(
                """INSERT INTO command_receipts(workspace_id,idempotency_key,payload_hash,result_json,created_at)
                   VALUES(?,?,?,'null',?) ON CONFLICT(workspace_id,idempotency_key) DO NOTHING""",
                (actor.workspace_id, idempotency_key, payload_hash, now)).rowcount
            if not claimed:
                prior = conn.execute(
                    "SELECT payload_hash,result_json FROM command_receipts WHERE workspace_id=? AND idempotency_key=?",
                    (actor.workspace_id, idempotency_key)).fetchone()
                # Under READ COMMITTED (and SQLite) the conflicting INSERT waits for the winner, and this
                # SELECT sees its committed receipt. Under REPEATABLE READ or stricter it would still read
                # the transaction's first snapshot and find nothing: fail loudly instead of crashing on None.
                if prior is None:
                    raise RuntimeError("idempotency receipt not visible after conflict; "
                                       "apply() requires READ COMMITTED (see ADR-0004)")
                if prior["payload_hash"] != payload_hash:
                    raise IdempotencyConflict("idempotency key reused with a different payload")
                return json.loads(prior["result_json"])
            role = self._role(conn, actor)
            batch = _Batch(self, conn, actor, role, now)
            results = []
            for index, op in enumerate(operations):
                try:
                    results.append(batch.run(op))
                except WorkbenchError as exc:
                    exc.details.setdefault("op_index", index)
                    if exc.code in ("FORBIDDEN", "NOT_FOUND"):
                        self._denied(actor, f"apply:{op.get('op')}", exc.code)
                    raise
            batch.finish(results)
            filled = conn.execute(
                """UPDATE command_receipts SET result_json=? WHERE workspace_id=? AND idempotency_key=?""",
                (_dumps(results), actor.workspace_id, idempotency_key)).rowcount
            if filled != 1:  # never commit a placeholder receipt that would replay as None
                raise RuntimeError("idempotency receipt was not filled")
            return results

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _row_dict(row) -> dict | None:
        return None if row is None else dict(row)

    @staticmethod
    def _enriched_unknown_outcomes(conn, workspace_id: str, limit: int) -> list[dict]:
        """Return only actionable unknown wake/delivery outcomes enriched with task title & reason.

        Automatically suppresses stale noise whose task is already DONE/CANCELLED, standing device
        progress cards, and wake events already superseded by a newer completed/active wake event
        for the same (task_id, origin).
        """
        wake_rows = conn.execute(
            """SELECT w.id, w.kind, w.task_id, w.origin, w.host_run_ref, w.attempts, w.updated_at,
                      t.title AS task_title, t.state AS task_state,
                      c.executor_id AS control_executor_id, c.action AS control_action, c.reason AS control_reason
               FROM wake_events w
               LEFT JOIN tasks t ON t.workspace_id = w.workspace_id AND t.id = w.task_id
               LEFT JOIN executor_run_controls c ON c.workspace_id = w.workspace_id AND c.assignment_id = w.id
               WHERE w.workspace_id = ? AND w.status = 'unknown'
                 AND (t.state IS NULL OR t.state NOT IN ('DONE', 'CANCELLED'))
                 AND (t.title IS NULL OR t.title NOT LIKE '% 开发进度')
                 AND (
                   w.task_id IS NULL OR NOT EXISTS (
                     SELECT 1 FROM wake_events w2
                     WHERE w2.workspace_id = w.workspace_id
                       AND w2.task_id = w.task_id
                       AND w2.origin = w.origin
                       AND w2.id != w.id
                       AND w2.status IN ('completed', 'leased', 'pending')
                       AND w2.updated_at > w.updated_at
                   )
                 )
               ORDER BY w.updated_at DESC LIMIT ?""",
            (workspace_id, limit),
        ).fetchall()
        out: list[dict] = []
        for r in wake_rows:
            item = dict(r)
            detail_parts: list[str] = []
            origin = (item.get("origin") or "").strip()
            origin_lbl = {
                "workbench.review": "独立审核",
                "workbench.assignment": "任务执行",
                "workbench.resume": "答复续跑",
                "workbench.approval": "审批续跑",
                "workbench.timer": "定时触发",
            }.get(origin, "")
            if origin_lbl:
                detail_parts.append(origin_lbl)
            if item.get("control_reason"):
                detail_parts.append(str(item["control_reason"]).strip()[:80])
            elif (item.get("attempts") or 0) > 1:
                detail_parts.append(f"尝试 {int(item['attempts'])} 次后超时/中断")
            item["detail"] = " · ".join(detail_parts)
            out.append(item)

        deliv_rows = conn.execute(
            """SELECT d.id, 'delivery' AS kind, d.task_id, d.channel, d.payload_json, d.attempts, d.updated_at,
                      t.title AS task_title, t.state AS task_state
               FROM delivery_outbox d
               LEFT JOIN tasks t ON t.workspace_id = d.workspace_id AND t.id = d.task_id
               WHERE d.workspace_id = ? AND d.status = 'unknown'
                 AND (t.state IS NULL OR t.state NOT IN ('DONE', 'CANCELLED'))
               ORDER BY d.updated_at DESC LIMIT ?""",
            (workspace_id, limit),
        ).fetchall()
        for r in deliv_rows:
            item = dict(r)
            preview = ""
            raw_payload = item.pop("payload_json", None) or ""
            try:
                pdata = json.loads(raw_payload) if raw_payload else {}
            except ValueError:
                pdata = {}
            if isinstance(pdata, dict):
                raw_txt = (
                    pdata.get("title")
                    or pdata.get("summary")
                    or pdata.get("text")
                    or pdata.get("message")
                    or ""
                )
                first_line = next((ln.strip() for ln in str(raw_txt).splitlines() if ln.strip() and ln.strip() != "[WorkBench]"), "")
                preview = first_line[:90]
            ch = (item.get("channel") or "").strip()
            detail_bits = []
            if ch:
                detail_bits.append(f"渠道 {ch}")
            if preview:
                detail_bits.append(preview)
            item["detail"] = " · ".join(detail_bits)
            out.append(item)
        out.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return out[:limit]

    @staticmethod
    def _attach_latest_reviews(conn, workspace_id: str, deliverables: list[dict]) -> list[dict]:
        if not deliverables:
            return deliverables
        from .reviews import latest_reviews_map
        rmap = latest_reviews_map(conn, workspace_id, [d["id"] for d in deliverables])
        for d in deliverables:
            d["latest_review"] = rmap.get(d["id"])
        return deliverables

    @staticmethod
    def _requester_view(row) -> dict:
        keys = ("id", "title", "goal", "state", "official_due_at", "created_at", "updated_at")
        return {k: row[k] for k in keys}

    @staticmethod
    def _profile(conn, workspace_id: str, profile_id: str) -> sqlite3.Row:
        return conn.execute("SELECT * FROM delegation_profiles WHERE workspace_id=? AND id=?",
                            (workspace_id, profile_id)).fetchone()

    @staticmethod
    def _envelope(resp, profile) -> DelegationEnvelope:
        load = lambda row, key: frozenset(json.loads(row[key])) if row is not None else frozenset()
        level = AutonomyLevel[resp["autonomy_level"].upper()]
        return DelegationEnvelope(
            work_class=resp["work_class"],
            autonomy_level=level,
            profile_max_level=AutonomyLevel[profile["max_autonomy_level"].upper()] if profile else level,
            profile_allowed_actions=load(profile, "allowed_actions_json"),
            profile_reversible_actions=load(profile, "reversible_actions_json"),
            profile_review_actions=load(profile, "review_actions_json"),
            profile_approval_conditions=load(profile, "mandatory_approval_conditions_json"),
            allowed_actions=frozenset(json.loads(resp["effective_allowed_actions_json"])),
            reversible_actions=frozenset(json.loads(resp["effective_reversible_actions_json"])),
            approval_conditions=frozenset(json.loads(resp["effective_approval_conditions_json"])),
            review_actions=frozenset(json.loads(resp["effective_review_actions_json"])),
            policy_version=resp["profile_version"],
        )


class _Batch:
    """State for one atomic apply call."""

    def __init__(self, service: SqliteTaskService, conn, actor: ActorContext, role: str, now: str):
        self.s, self.c, self.actor, self.role, self.now = service, conn, actor, role, now
        self.ws = actor.workspace_id
        self.refs: dict[str, str] = {}
        self.touched: dict[str, int | None] = {}  # task_id -> version at batch start (None = created)
        self.owner_id = service._workspace(conn, self.ws)["owner_id"]
        # Set only while an owner-approved proposal (apply_approved_ops) runs: its approval id is then
        # the verified_tool evidence for every op in it, whichever task the op touches.
        self.approval_ref: str | None = None

    # ---------------------------------------------------------------- plumbing
    def run(self, op: dict) -> dict:
        name = op.get("op")
        handler = getattr(self, f"op_{name}", None) if isinstance(name, str) else None
        if handler is None:
            raise InvalidOperation(f"unsupported operation: {name}")
        if self.role == "requester" and name not in REQUESTER_OPS:
            raise Forbidden("requesters may only file requests and notes")
        if self.role not in WRITE_ROLES and self.role != "requester":
            raise Forbidden("read-only role")
        evidence = op.get("evidence_type")
        if evidence not in EVIDENCE:
            raise InvalidOperation("evidence_type is required", field="evidence_type")
        result = handler(op, evidence)
        result["op"] = name
        return result

    def ref(self, value: Any) -> Any:
        if isinstance(value, str) and value.startswith("$"):
            if value[1:] not in self.refs:
                raise InvalidOperation(f"unknown batch reference {value}")
            return self.refs[value[1:]]
        return value

    def bind(self, op: dict, value: str) -> None:
        name = op.get("ref")
        if name is not None:
            if not isinstance(name, str) or not name or name in self.refs:
                raise InvalidOperation("ref must be a unique nonempty string within the batch")
            self.refs[name] = value

    def task(self, op: dict, *, check_version: bool = True) -> sqlite3.Row:
        task_id = self.ref(op.get("task_id"))
        row = self.s._visible_task(self.c, self.actor, self.role, task_id)
        if row["id"] not in self.touched:
            if check_version:
                expected = op.get("expected_version")
                if type(expected) is not int:
                    raise InvalidOperation("expected_version is required", field="expected_version")
                if expected != row["version"]:
                    raise VersionConflict("task changed since it was read",
                                          task_id=row["id"], current_version=row["version"])
            self.touched[row["id"]] = row["version"]
        return row

    def event(self, task_id: str, kind: str, op: dict, evidence: str, *,
              before: dict | None = None, after: dict | None = None) -> str:
        event_id = self.s._new_id("evt")
        occurred = _opt_utc(op.get("occurred_at"), "occurred_at") or self.now
        source_ref = op.get("source_ref")
        self.c.execute(
            """INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,before_json,after_json,
                 reason,evidence_type,source_ref,occurred_at,recorded_at,channel)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event_id, self.ws, task_id, self.actor.principal_id, kind, _dumps(before or {}),
             _dumps(after or {}), _text(op.get("reason"), "reason"), evidence,
             source_ref, occurred, self.now, self.actor.source))
        if source_ref:
            inbox = self.c.execute(
                """SELECT i.id FROM inbox_messages i
                   WHERE i.workspace_id=? AND (
                     i.raw_source_ref=? OR EXISTS (
                       SELECT 1 FROM inbox_revisions r
                       WHERE r.inbox_id=i.id AND r.raw_source_ref=?
                     )
                   ) LIMIT 1""",
                (self.ws, source_ref, source_ref),
            ).fetchone()
            if inbox is not None:
                rel = "request" if kind == "created" else "context"
                self.c.execute(
                    "INSERT OR IGNORE INTO message_links(workspace_id,inbox_id,task_id,relation) VALUES(?,?,?,?)",
                    (self.ws, inbox["id"], task_id, rel),
                )
        return event_id

    def strong(self, op: dict, evidence: str, what: str, task: Any = None) -> None:
        """Closing, reopening, moving an official due or changing delegation needs evidence that exists.
        Through a chat Host the source_ref must resolve: explicit_user -> a message a team member (or this
        task's requester) really sent; verified_tool -> a record the system itself confirmed for this task
        (a carrier-confirmed delivery, a matched watch or an accepted deliverable). The trusted CLI and the
        owner acting directly (the owner's web console) are exempt: the act itself is the owner's word."""
        if evidence not in STRONG_EVIDENCE or not op.get("source_ref") or not _text(op.get("reason"), "reason"):
            raise EvidenceRequired(f"{what} needs explicit_user/verified_tool evidence, source_ref and reason")
        if self.direct:
            return
        ref = op["source_ref"]
        if evidence == "explicit_user":
            sender = self.cites_message(op, what, any_human=True)
            if self.role_of(sender) not in ("owner", "editor") and not (task is not None and sender == task["requester_id"]):
                raise EvidenceRequired(f"{what} must cite a message from a team member or this task's requester")
            return
        if self.approval_ref is not None and ref == self.approval_ref:
            return  # the owner approved this exact batch of operations (checked in apply_approved_ops)
        task_id = task["id"] if task is not None else None
        found = task_id is not None and self.c.execute(
            """SELECT 1 FROM delivery_outbox WHERE workspace_id=? AND id=? AND task_id=? AND status='sent'
                 AND provider_message_id IS NOT NULL
               UNION ALL SELECT 1 FROM external_watches WHERE workspace_id=? AND id=? AND task_id=? AND status='matched'
               UNION ALL SELECT 1 FROM deliverables WHERE workspace_id=? AND id=? AND task_id=? AND status='ACCEPTED'""",
            (self.ws, ref, task_id) * 3).fetchone()
        if not found:
            raise EvidenceRequired(f"{what}: verified_tool source_ref must be this task's confirmed delivery, "
                                   "matched watch or accepted deliverable")

    def owner_only(self, what: str, op: dict | None = None) -> None:
        if self.role != "owner":
            raise Forbidden(f"only the workspace owner may {what}")
        if op is not None:
            self.cites_message(op, f"{what}", sender=self.actor.principal_id)

    def cites_message(self, op: dict, what: str, *, sender: str | None = None, any_human: bool = False,
                      ref_field: str = "source_ref") -> str | None:
        """A human decision made through a chat Host must point at an inbox message that person really
        sent; otherwise the model could invent "the owner said yes". The trusted CLI, the owner acting
        directly on the web console, and a requester acting directly on their authenticated portal are exempt.
        Returns the sender principal of the cited message."""
        if self.direct:
            return sender or self.actor.principal_id
        if self.actor.source == "requester" and self.role == "requester":
            if sender is None or sender == self.actor.principal_id:
                return self.actor.principal_id
        ref = op.get(ref_field)
        row = ref and self.c.execute(
            """SELECT i.sender_principal_id, p.kind FROM inbox_messages i JOIN principals p ON p.id=i.sender_principal_id
               WHERE i.workspace_id=? AND i.retracted_at IS NULL
                 AND (i.raw_source_ref=? OR EXISTS (SELECT 1 FROM inbox_revisions r
                    WHERE r.inbox_id=i.id AND r.raw_source_ref=?))""", (self.ws, ref, ref)).fetchone()
        ok = row is not None and ((sender is not None and row["sender_principal_id"] == sender)
                                  or (any_human and row["kind"] == "human"))
        if not ok:
            raise EvidenceRequired(f"{what} must cite a message that person actually sent ({ref_field})")
        return row["sender_principal_id"]

    @property
    def direct(self) -> bool:
        """No chat in between: the trusted CLI, or the owner in person on the web console (actor source
        "owner", only ever built by the server for the configured owner principal, and only honoured for
        a principal whose role really is owner)."""
        return self.actor.source == "cli" or (self.actor.source == "owner" and self.role == "owner")

    def role_of(self, principal_id: str) -> str | None:
        row = self.c.execute("SELECT role FROM memberships WHERE workspace_id=? AND principal_id=? AND active=1",
                             (self.ws, principal_id)).fetchone()
        return row["role"] if row else None

    def project(self, project_id: Any) -> str | None:
        if project_id is None:
            return None
        if not self.c.execute("SELECT 1 FROM projects WHERE workspace_id=? AND id=?", (self.ws, project_id)).fetchone():
            raise InvalidOperation("project_id is not a project of this workspace", field="project_id")
        return project_id

    def member(self, principal_id: Any, field: str, roles: tuple[str, ...] | None = None) -> str:
        row = self.c.execute(
            """SELECT m.role FROM memberships m JOIN principals p ON p.id=m.principal_id
               WHERE m.workspace_id=? AND m.principal_id=? AND m.active=1 AND p.active=1""",
            (self.ws, principal_id)).fetchone()
        if row is None:
            raise InvalidOperation(f"{field} is not an active workspace member", field=field)
        if roles is not None and row["role"] not in roles:
            raise InvalidOperation(f"{field} must be one of the workspace's own people ({', '.join(roles)})", field=field)
        return principal_id

    def finish(self, results: list[dict]) -> None:
        versions = {}
        for task_id, start in self.touched.items():
            if start is None:
                versions[task_id] = 1
                continue
            updated = self.c.execute(
                "UPDATE tasks SET version=version+1, updated_at=? WHERE workspace_id=? AND id=? AND version=?",
                (self.now, self.ws, task_id, start)).rowcount
            if updated != 1:
                raise VersionConflict("task changed during the batch", task_id=task_id)
            versions[task_id] = start + 1
        for result in results:
            if result.get("task_id") in versions:
                result["version"] = versions[result["task_id"]]

    # ------------------------------------------------------------------- tasks
    def op_create_task(self, op: dict, evidence: str) -> dict:
        task_id = self.s._new_id("task")
        if self.role == "requester":
            requester, assignee, state = self.actor.principal_id, self.owner_id, "INBOX"
            if any(op.get(k) is not None for k in ("soft_due_at", "planned_start_at", "assignee_id", "state", "waiting_on", "step_kind")):
                raise Forbidden("requesters cannot set internal planning fields")
            step_kind = "deliverable"
        else:
            requester = op.get("requester_id")
            if requester is not None:
                self.member(requester, "requester_id")
            assignee = self.member(op.get("assignee_id") or self.owner_id, "assignee_id", ("owner", "editor"))
            # "Handed to X, I wait for their answer" in one op: waiting_on starts the task in WAITING.
            state = op.get("state") or ("WAITING" if op.get("waiting_on") is not None else "INBOX")
            if state == "WAITING" and op.get("waiting_on") is None:
                raise InvalidOperation("a new task starts in WAITING only with waiting_on {awaited_outcome, "
                                       "responsible_principal_id?}", field="waiting_on")
            if state not in ("INBOX", "READY", "DOING", "WAITING", "BLOCKED"):
                raise InvalidOperation("new tasks start in INBOX, READY, DOING or BLOCKED (WAITING with waiting_on)",
                                       field="state", allowed=["INBOX", "READY", "DOING", "WAITING", "BLOCKED"])
            raw_sk = op.get("step_kind")
            step_kind = (str(raw_sk).strip().lower() if raw_sk is not None else "deliverable") or "deliverable"
            if step_kind not in STEP_KINDS:
                raise InvalidOperation(f"step_kind must be one of {', '.join(STEP_KINDS)}", field="step_kind", allowed=list(STEP_KINDS))
        priority = op.get("priority", 2)
        if type(priority) is not int or not 0 <= priority <= 4:
            raise InvalidOperation("priority must be 0..4", field="priority")
        values = {
            "title": _text(op.get("title"), "title", required=True),
            "goal": _text(op.get("goal"), "goal"),
            "next_action": _text(op.get("next_action"), "next_action"),
            "state": state, "priority": priority, "step_kind": step_kind,
            "official_due_at": _opt_utc(op.get("official_due_at"), "official_due_at"),
            "soft_due_at": _opt_utc(op.get("soft_due_at"), "soft_due_at"),
            "planned_start_at": _opt_utc(op.get("planned_start_at"), "planned_start_at"),
            "project_id": self.project(self.ref(op.get("project_id"))), "requester_id": requester, "assignee_id": assignee,
        }
        cols = ", ".join(values)
        self.c.execute(
            f"INSERT INTO tasks(id,workspace_id,{cols},created_at,updated_at) "
            f"VALUES(?,?,{', '.join('?' * len(values))},?,?)",
            (task_id, self.ws, *values.values(), self.now, self.now))
        self.touched[task_id] = None
        self.bind(op, task_id)
        event_id = self.event(task_id, "created", op, evidence, after=values)
        result = {"task_id": task_id, "event_id": event_id}
        if op.get("waiting_on") is not None:
            result["dependency_id"] = self._wait_on(task_id, op, evidence)
        return result

    def _wait_on(self, task_id: str, op: dict, evidence: str) -> str:
        """waiting_on {awaited_outcome, responsible_principal_id?, holder_name?} -> an open external_response dependency."""
        wait = _obj(op.get("waiting_on"), "waiting_on")
        dep = {"op": "add_dependency", "task_id": task_id, "kind": "external_response",
               "awaited_outcome": wait.get("awaited_outcome"), "responsible_principal_id": wait.get("responsible_principal_id"),
               "holder_name": wait.get("holder_name"),
               **{k: op[k] for k in ("reason", "source_ref", "occurred_at") if op.get(k) is not None}}
        return self.op_add_dependency(dep, evidence)["dependency_id"]

    def op_patch_task(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        fields = _obj(op.get("fields"), "fields")
        unknown = set(fields) - set(PATCHABLE)
        if not fields or unknown:
            hint = (" (state: use transition; a note of what was done: append_progress text)"
                    if unknown & {"state", "done_summary", "progress", "status", "summary"} else "")
            raise InvalidOperation(f"{'not patchable: ' + ', '.join(sorted(unknown)) + '; ' if unknown else ''}"
                                   f"patchable fields: {', '.join(PATCHABLE)}{hint}", field="fields")
        before, after = {}, {}
        for key, value in fields.items():
            if key in ("soft_due_at", "planned_start_at", "official_due_at"):
                value = _opt_utc(value, key)
            elif key == "priority":
                if type(value) is not int or not 0 <= value <= 4:
                    raise InvalidOperation("priority must be 0..4", field="priority")
            elif key == "assignee_id":
                value = self.member(value, "assignee_id", ("owner", "editor"))
            elif key == "project_id":
                value = self.project(self.ref(value) or None)
            elif key == "step_kind":
                val_sk = str(value or "").strip().lower()
                if val_sk not in STEP_KINDS:
                    raise InvalidOperation(f"step_kind must be one of {', '.join(STEP_KINDS)}", field="step_kind", allowed=list(STEP_KINDS))
                value = val_sk
            else:
                value = _text(value, key, required=(key == "title"))
            if value != task[key]:
                before[key], after[key] = task[key], value
        if not after:
            return {"task_id": task["id"], "changed": False}
        if "official_due_at" in after and task["official_due_at"] is not None:
            self.strong(op, evidence, "changing an existing official due", task)
        delayed = [k for k in DUE_FIELDS if k in after and task[k] is not None
                   and (after[k] is None or after[k] > task[k])]
        if delayed:
            if op.get("delay_kind") not in DELAY_KINDS or not _text(op.get("reason"), "reason"):
                raise InvalidOperation(_delay_problem(op), field="delay_kind", allowed=sorted(DELAY_KINDS))
            after["delay_kind"] = op["delay_kind"]
        assignments = {k: v for k, v in after.items() if k != "delay_kind"}
        if "official_due_at" in assignments:  # a raw instant replaces any local-date record
            assignments.update(official_due_local=None, official_due_timezone=None,
                               official_due_precision="datetime" if assignments["official_due_at"] else None)
        self.c.execute(
            f"UPDATE tasks SET {', '.join(f'{k}=?' for k in assignments)} WHERE workspace_id=? AND id=?",
            (*assignments.values(), self.ws, task["id"]))
        kind = "delayed" if delayed else "patched"
        return {"task_id": task["id"], "event_id": self.event(task["id"], kind, op, evidence,
                                                              before=before, after=after)}

    def op_set_official_due(self, op: dict, evidence: str) -> dict:
        """Record an official deadline as the source stated it (date or local date-time)."""
        task = self.task(op)
        tz_name = op.get("timezone") or self.s._workspace(self.c, self.ws)["timezone"]
        local = op.get("local")
        if not isinstance(local, str):
            raise InvalidOperation("local is required (YYYY-MM-DD or YYYY-MM-DDTHH:MM)", field="local")
        precision = "date" if len(local) == 10 else "datetime"
        # A date-only deadline counts as due at the end of that local day, never at local midnight.
        due_at = _local_to_utc(local + "T23:59:59" if precision == "date" else local, tz_name)
        if task["official_due_at"] is not None and due_at != task["official_due_at"]:
            self.strong(op, evidence, "changing an existing official due", task)
            if due_at > task["official_due_at"] and op.get("delay_kind") not in DELAY_KINDS:
                raise InvalidOperation(_delay_problem(op), field="delay_kind", allowed=sorted(DELAY_KINDS))
        before = {k: task[k] for k in ("official_due_at", "official_due_local", "official_due_timezone",
                                       "official_due_precision")}
        after = {"official_due_at": due_at, "official_due_local": local,
                 "official_due_timezone": tz_name, "official_due_precision": precision}
        self.c.execute(
            f"UPDATE tasks SET {', '.join(f'{k}=?' for k in after)} WHERE workspace_id=? AND id=?",
            (*after.values(), self.ws, task["id"]))
        kind = "delayed" if task["official_due_at"] and due_at > task["official_due_at"] else "official_due_set"
        if kind == "delayed":
            after = dict(after, delay_kind=op["delay_kind"])
        suggestion = None if task["soft_due_at"] else self.suggest_soft_due(due_at, tz_name)
        if suggestion:
            after = dict(after, suggested_soft_due=suggestion)
        return {"task_id": task["id"], "official_due_at": due_at, "suggested_soft_due": suggestion,
                "event_id": self.event(task["id"], kind, op, evidence, before=before, after=after)}

    def suggest_soft_due(self, official_due_at: str, tz_name: str) -> dict | None:
        """Owner's rule, e.g. {"soft_due_rule": {"days_before": 3, "skip_weekends": true, "at": "18:00"}}.
        Only a suggestion with its basis; it becomes soft_due when someone patches it in."""
        row = self.c.execute(
            "SELECT work_preferences_json FROM user_profiles WHERE workspace_id=? AND principal_id=?",
            (self.ws, self.owner_id)).fetchone()
        rule = json.loads(row["work_preferences_json"]).get("soft_due_rule") if row else None
        if not rule:
            return None
        from datetime import timedelta
        zone = ZoneInfo(tz_name)
        day = datetime.fromisoformat(official_due_at[:-1] + "+00:00").astimezone(zone).date()
        left = int(rule.get("days_before", 3))
        while left > 0:
            day -= timedelta(days=1)
            if rule.get("skip_weekends", True) and day.weekday() >= 5:
                continue
            left -= 1
        local = f"{day.isoformat()}T{rule.get('at', '18:00')}"
        if _local_to_utc(local, tz_name) <= self.now:
            return None  # the rule's slot already passed; suggesting it would only be noise
        return {"soft_due_at": _local_to_utc(local, tz_name), "local": local,
                "basis": f"官方截止前 {rule.get('days_before', 3)} 个{'工作日' if rule.get('skip_weekends', True) else '天'}"}

    # ------------------------------------------------- commitments/deliverables
    def op_record_commitment(self, op: dict, evidence: str) -> dict:
        """Who owes whom what by when. Inferred promises are not recorded as commitments."""
        task = self.task(op)
        if evidence == "inferred":
            raise EvidenceRequired("a commitment must be stated, not inferred")
        promisor = op.get("promisor_id")
        promisee = op.get("promisee_id")
        for pid, field in ((promisor, "promisor_id"), (promisee, "promisee_id")):
            if pid is not None and self.c.execute("SELECT 1 FROM principals WHERE id=?", (pid,)).fetchone() is None:
                raise InvalidOperation(f"unknown {field}", field=field)
        if promisor is None:
            raise InvalidOperation("promisor_id is required", field="promisor_id")
        due_at = due_local = tz_name = None
        if op.get("due_local"):
            tz_name = op.get("timezone") or self.s._workspace(self.c, self.ws)["timezone"]
            due_local = op["due_local"]
            due_at = _local_to_utc(due_local + "T23:59:59" if len(due_local) == 10 else due_local, tz_name)
        commitment_id = self.s._new_id("com")
        self.c.execute(
            """INSERT INTO commitments(id,workspace_id,task_id,promisor_id,promisee_id,promise_text,due_at,
                 due_local,due_timezone,evidence_type,source_ref,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (commitment_id, self.ws, task["id"], promisor, promisee,
             _text(op.get("promise_text"), "promise_text", required=True), due_at, due_local, tz_name,
             evidence, op.get("source_ref"), self.now, self.now))
        self.bind(op, commitment_id)
        direction = "owner_owes" if promisor == self.owner_id else ("owed_to_owner" if promisee == self.owner_id else "third_party")
        return {"task_id": task["id"], "commitment_id": commitment_id, "direction": direction,
                "event_id": self.event(task["id"], "commitment_recorded", op, evidence, after={
                    "commitment_id": commitment_id, "promisor_id": promisor, "promisee_id": promisee,
                    "due_at": due_at, "direction": direction})}

    def op_update_commitment(self, op: dict, evidence: str) -> dict:
        cid = self.ref(op.get("commitment_id"))
        row = self.c.execute("SELECT * FROM commitments WHERE workspace_id=? AND id=?", (self.ws, cid)).fetchone()
        if row is None:
            raise NotFound("commitment not found")
        task = self.task(dict(op, task_id=row["task_id"]))
        status = op.get("status")
        if status not in ("kept", "broken", "rescheduled", "withdrawn"):
            raise InvalidOperation("status must be kept, broken, rescheduled or withdrawn", field="status", allowed=list(("kept", "broken", "rescheduled", "withdrawn")))
        if row["status"] != "open":
            raise InvalidOperation(f"commitment is already {row['status']}")
        if evidence == "inferred" or not op.get("source_ref"):
            raise EvidenceRequired("closing a commitment needs a non-inferred source_ref")
        self.c.execute("UPDATE commitments SET status=?, version=version+1, updated_at=? WHERE id=?",
                       (status, self.now, cid))
        result = {"task_id": task["id"], "commitment_id": cid, "status": status}
        if status == "rescheduled" and op.get("new_due_local"):
            follow = dict(op, op="record_commitment", task_id=task["id"], promisor_id=row["promisor_id"],
                          promisee_id=row["promisee_id"], promise_text=row["promise_text"],
                          due_local=op["new_due_local"], ref=None)
            follow.pop("ref")
            result["new_commitment_id"] = self.op_record_commitment(follow, evidence)["commitment_id"]
        result["event_id"] = self.event(task["id"], "commitment_updated", op, evidence,
                                        before={"status": "open"}, after={"commitment_id": cid, "status": status})
        return result

    DELIVERABLE_FLOW = {
        "DRAFT": {"SUBMITTED"},
        "SUBMITTED": {"ACKNOWLEDGED", "REVIEW_REQUIRED", "ACCEPTED", "REJECTED"},
        "ACKNOWLEDGED": {"REVIEW_REQUIRED", "ACCEPTED", "REJECTED"},
        "REVIEW_REQUIRED": {"SUBMITTED"},
        "REJECTED": {"SUBMITTED"},
        "ACCEPTED": set(),
    }

    def op_register_deliverable(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        deliverable_id = self.s._new_id("dlv")
        values = {"title": _text(op.get("title"), "title", required=True),
                  "artifact_ref": _text(op.get("artifact_ref"), "artifact_ref", required=True)}
        self.c.execute(
            """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?)""",
            (deliverable_id, self.ws, task["id"], *values.values(), self.now, self.now))
        self.bind(op, deliverable_id)
        return {"task_id": task["id"], "deliverable_id": deliverable_id,
                "event_id": self.event(task["id"], "deliverable_registered", op, evidence,
                                       after={"deliverable_id": deliverable_id, **values})}

    def op_update_deliverable(self, op: dict, evidence: str) -> dict:
        """Sent is not received; received is not accepted. Each step needs its own evidence."""
        did = self.ref(op.get("deliverable_id"))
        row = self.c.execute("SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        direct_requester = self.actor.source == "requester" and self.role == "requester"
        task = self.task(dict(op, task_id=row["task_id"]), check_version=(not direct_requester))
        status = op.get("status")
        if status == "ACCEPTED" and self.actor.source == "executor":
            raise Forbidden("executors cannot self-sign ACCEPTED on deliverables")
        if self.role == "requester" and status not in ("ACKNOWLEDGED", "REVIEW_REQUIRED", "ACCEPTED", "REJECTED"):
            raise Forbidden("requesters may only acknowledge, accept, or request changes on deliverables")
        allowed = self.DELIVERABLE_FLOW.get(row["status"], set())
        if row["status"] == "DRAFT" and self.direct and self.role == "owner":
            # The owner's own DRAFT (registered by hand on the console) was never "sent", so it has no receipt;
            # the owner in person may accept it or discard it, otherwise it would block closing forever (ADR-0005).
            allowed = allowed | {"ACCEPTED", "REJECTED"}
        if status not in allowed:
            raise InvalidOperation(f"deliverable cannot move {row['status']} -> {status}", field="status")
        sets = {"status": status}
        if status == "SUBMITTED":
            if evidence != "verified_tool" or not op.get("receipt_ref"):
                raise EvidenceRequired("SUBMITTED needs a verified delivery receipt (receipt_ref)")
            if self.actor.source != "cli" and not self.c.execute(
                    """SELECT 1 FROM delivery_outbox WHERE workspace_id=? AND id=? AND task_id=? AND status='sent'
                       AND provider_message_id IS NOT NULL""", (self.ws, op["receipt_ref"], task["id"])).fetchone():
                raise EvidenceRequired("receipt_ref must be a delivery of this task the carrier confirmed as sent")
            sets.update(submit_receipt_ref=op["receipt_ref"], submitted_at=self.now,
                        revision=row["revision"] + (1 if row["status"] in ("REVIEW_REQUIRED", "REJECTED") else 0),
                        artifact_ref=op.get("artifact_ref") or row["artifact_ref"])
        else:
            if evidence not in STRONG_EVIDENCE or not op.get("source_ref"):
                raise EvidenceRequired(f"{status} needs the recipient's own message as source_ref")
            # Outcomes count as promotion evidence, so they must come from a real person's message.
            sender = self.cites_message(op, f"marking a deliverable {status}", any_human=True)
            if not self.direct and not direct_requester:
                # The verdict must come from whoever the work is for (the requester, else the team), and be
                # said after the work was submitted: an unrelated or earlier message proves nothing.
                allowed = {task["requester_id"]} - {None} | {
                    r["promisee_id"] for r in self.c.execute(
                        "SELECT promisee_id FROM commitments WHERE workspace_id=? AND task_id=?", (self.ws, task["id"]))}
                allowed = allowed or {
                    r["principal_id"] for r in self.c.execute(
                        "SELECT principal_id FROM memberships WHERE workspace_id=? AND active=1 AND role IN ('owner','editor')",
                        (self.ws,))}
                said_at = self.c.execute(
                    """SELECT MAX(COALESCE(i.edited_at, i.received_at)) FROM inbox_messages i WHERE i.workspace_id=?
                       AND i.retracted_at IS NULL AND (i.raw_source_ref=? OR EXISTS (SELECT 1 FROM inbox_revisions r
                            WHERE r.inbox_id=i.id AND r.raw_source_ref=?))""", (self.ws, op["source_ref"], op["source_ref"])).fetchone()[0]
                if sender not in allowed or not row["submitted_at"] or said_at < row["submitted_at"]:
                    raise EvidenceRequired(f"marking a deliverable {status} needs a message from the person it was "
                                           "delivered to, sent after it was submitted")
            if status == "ACKNOWLEDGED":
                sets["acknowledged_at"] = self.now
            if status in ("ACCEPTED", "REJECTED", "REVIEW_REQUIRED"):
                sets["acceptance_source_ref"] = op["source_ref"]
            if status == "ACCEPTED":
                sets["accepted_at"] = self.now
            if status == "REVIEW_REQUIRED" and self.role == "owner":
                sets["rework_count"] = 0
        self.c.execute(
            f"UPDATE deliverables SET {', '.join(f'{k}=?' for k in sets)}, version=version+1, updated_at=? WHERE id=?",
            (*sets.values(), self.now, did))
        if status in ("ACCEPTED", "REJECTED", "REVIEW_REQUIRED"):
            self._supersede_deliverable_reviews(deliverable_id=did)
        ev_id = self.event(task["id"], "deliverable_" + status.lower(), op, evidence,
                           before={"status": row["status"]}, after={"deliverable_id": did, **sets})
        out: dict[str, Any] = {"task_id": task["id"], "deliverable_id": did, "status": status, "event_id": ev_id}
        if status in ("REVIEW_REQUIRED", "REJECTED") and row["status"] != "DRAFT":
            feedback = _text(op.get("reason"), "reason") or "交付物被退回，请按反馈修改后重新提交"
            rework_next = f"返工修改（{row['title']} v{row['revision']}）：{feedback}"[:MAX_TEXT]
            if task["state"] in ("DONE", "WAITING", "BLOCKED"):
                self.c.execute("UPDATE tasks SET state='READY', completed_at=NULL, next_action=? WHERE workspace_id=? AND id=?",
                               (rework_next, self.ws, task["id"]))
                self.event(task["id"], "state_changed", dict(op, reason=f"交付物退回返工：{feedback}"), evidence,
                           before={"state": task["state"]}, after={"state": "READY"})
            else:
                self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                               (rework_next, self.ws, task["id"]))
            self.op_save_checkpoint({
                "task_id": task["id"],
                "next_action": rework_next,
                "blockers": [f"交付物 {row['title']} (v{row['revision']}) 被退回：{feedback}"],
                "artifact_refs": [row["artifact_ref"]],
                "source_ref": op.get("source_ref"),
            }, evidence)
            if self._has_active_agent_executor(task["id"], include_paused=True):
                self._reactivate_paused_executor(task["id"])
                out["wake_event_id"] = self._notify_executor(task["id"], ev_id, "user_message", origin="workbench.resume")
            if direct_requester:
                self._enqueue_owner_notice(
                    task["id"], f"🔄 协作方退回交付物「{row['title']}」\n任务：{task['title']}\n意见：{feedback}",
                    dedupe_key=f"dlv-rework:{ev_id}", kind="deliverable_rework")
        elif status == "ACCEPTED":
            if int(row["keep_open"] or 0) == 1 and task["state"] not in ("DONE", "CANCELLED"):
                still_open = self.c.execute(
                    f"""SELECT 1 FROM deliverables
                        WHERE workspace_id=? AND task_id=?
                          AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})
                        LIMIT 1""",
                    (self.ws, task["id"], *self.SETTLED_DELIVERABLES),
                ).fetchone() is not None
                if not still_open:
                    if task["state"] != "READY":
                        self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                                       (self.ws, task["id"]))
                        self.event(task["id"], "state_changed",
                                   dict(op, reason="阶段交付物已验收，任务保留为待办继续下一阶段"),
                                   evidence, before={"state": task["state"]}, after={"state": "READY"})
                    self._pause_task_responsibility_for_owner_todo(task["id"], "阶段交付物已验收，保留在待办队列")
                    out["kept_ready"] = True
                    out["task_state"] = "READY"
            if direct_requester:
                self._enqueue_owner_notice(
                    task["id"], f"✅ 协作方已验收交付物「{row['title']}」\n任务：{task['title']}",
                    dedupe_key=f"dlv-accepted:{ev_id}", kind="deliverable_accepted")
        return out

    def op_save_checkpoint(self, op: dict, evidence: str) -> dict:
        """Resume point for the next person/Agent; unverified items stay labelled as such."""
        task = self.task(op, check_version=False)
        checkpoint_id = self.s._new_id("chk")
        self.c.execute(
            """INSERT INTO work_checkpoints(id,workspace_id,task_id,task_version,author_id,verified_at,repo_ref,
                 artifact_refs_json,completed_steps_json,unverified_json,next_action,blockers_json,source_ref,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (checkpoint_id, self.ws, task["id"], task["version"], self.actor.principal_id,
             _opt_utc(op.get("verified_at"), "verified_at") or self.now, op.get("repo_ref"),
             _dumps(_str_list(op.get("artifact_refs"), "artifact_refs")),
             _dumps(_str_list(op.get("completed_steps"), "completed_steps")),
             _dumps(_str_list(op.get("unverified"), "unverified")),
             _text(op.get("next_action"), "next_action", required=True),
             _dumps(_str_list(op.get("blockers"), "blockers")), op.get("source_ref"), self.now))
        return {"task_id": task["id"], "checkpoint_id": checkpoint_id,
                "event_id": self.event(task["id"], "checkpoint_saved", op, evidence,
                                       after={"checkpoint_id": checkpoint_id})}

    # ------------------------------------------------------ schedules/watches
    def op_create_schedule(self, op: dict, evidence: str) -> dict:
        """Recurring work, e.g. "month-end: pull the due-list and email the boss"."""
        from .scheduler import local_to_utc, validate_schedule
        tz_name = op.get("timezone") or self.s._workspace(self.c, self.ws)["timezone"]
        interval_n = op.get("interval", 1)
        local, at = validate_schedule(op.get("frequency"), interval_n, op.get("local_time", ""),
                                      op.get("start_local_date", ""), tz_name)
        max_occ = op.get("max_occurrences")
        if max_occ is not None and (type(max_occ) is not int or max_occ < 1):
            raise InvalidOperation("max_occurrences must be a positive integer")
        until_at = local_to_utc(op["until_local"], tz_name) if op.get("until_local") else None
        schedule_id = self.s._new_id("sch")
        template = _obj(op.get("template"), "template")
        if template.get("delegate"):
            self.owner_only("attach a delegation to a recurring schedule", op)
            spec = _obj(template["delegate"], "template.delegate")
            if spec.get("autonomy_level") not in LEVELS:
                raise InvalidOperation("template.delegate.autonomy_level is required", allowed=list(LEVELS))
            self.member(spec.get("executor_id"), "template.delegate.executor_id")
        self.c.execute(
            """INSERT INTO schedule_rules(id,workspace_id,title,template_json,timezone,frequency,interval_n,
                 local_time,next_fire_local,next_fire_at,max_occurrences,until_at,created_by_principal_id,
                 created_at,updated_at,anchor_day) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (schedule_id, self.ws, _text(op.get("title"), "title", required=True), _dumps(template), tz_name,
             op["frequency"], interval_n, op["local_time"], local, at, max_occ, until_at,
             self.actor.principal_id, self.now, self.now,
             int(op.get("anchor_day") or local[8:10]) if op["frequency"] == "monthly" else None))
        self.bind(op, schedule_id)
        return {"schedule_id": schedule_id, "next_fire_local": local, "next_fire_at": at}

    def op_set_schedule_active(self, op: dict, evidence: str) -> dict:
        sid = self.ref(op.get("schedule_id"))
        active = op.get("active")
        if type(active) is not bool:
            raise InvalidOperation("active must be true or false", field="active")
        changed = self.c.execute("UPDATE schedule_rules SET active=?, updated_at=? WHERE workspace_id=? AND id=?",
                                 (1 if active else 0, self.now, self.ws, sid)).rowcount
        if not changed:
            raise NotFound("schedule not found")
        return {"schedule_id": sid, "active": active}

    def op_add_watch(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        dep_id = self.ref(op.get("dependency_id"))
        if dep_id is not None and self.c.execute(
                "SELECT 1 FROM dependencies WHERE workspace_id=? AND id=? AND task_id=? AND status='open'",
                (self.ws, dep_id, task["id"])).fetchone() is None:
            raise InvalidOperation("dependency_id must be an open dependency of this task")
        watch_id = self.s._new_id("wat")
        values = {"source_kind": _text(op.get("source_kind"), "source_kind", required=True),
                  "target_ref": _text(op.get("target_ref"), "target_ref", required=True),
                  "expected_value": _text(op.get("expected_value"), "expected_value", required=True)}
        self.c.execute(
            """INSERT INTO external_watches(id,workspace_id,task_id,dependency_id,source_kind,target_ref,
                 expected_value,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (watch_id, self.ws, task["id"], dep_id, *values.values(), self.now, self.now))
        self.bind(op, watch_id)
        return {"task_id": task["id"], "watch_id": watch_id,
                "event_id": self.event(task["id"], "watch_added", op, evidence,
                                       after={"watch_id": watch_id, "dependency_id": dep_id, **values})}

    def op_cancel_watch(self, op: dict, evidence: str) -> dict:
        wid = self.ref(op.get("watch_id"))
        row = self.c.execute("SELECT * FROM external_watches WHERE workspace_id=? AND id=?", (self.ws, wid)).fetchone()
        if row is None:
            raise NotFound("watch not found")
        if row["status"] != "watching":
            raise InvalidOperation(f"watch is {row['status']}, not watching")
        task = self.task(dict(op, task_id=row["task_id"])) if row["task_id"] else None
        self.c.execute("UPDATE external_watches SET status='cancelled', updated_at=? WHERE id=?", (self.now, wid))
        out = {"watch_id": wid, "status": "cancelled"}
        if task is not None:
            out["task_id"] = task["id"]
            out["event_id"] = self.event(task["id"], "watch_cancelled", op, evidence, after={"watch_id": wid})
        return out

    # --------------------------------------------- proposals, projects, handoff
    def op_propose_change(self, op: dict, evidence: str) -> dict:
        """When the evidence is not enough to change something (e.g. an official due someone mentioned),
        file a decision for the owner with the proposed values instead of overwriting."""
        task = self.task(op, check_version=False)
        fields = _obj(op.get("fields"), "fields")
        if not fields or set(fields) - set(PATCHABLE) - {"official_due_local"}:
            raise InvalidOperation("fields must be patchable task fields", field="fields")
        request_id = self.s._new_id("hum")
        self.c.execute(
            """INSERT INTO human_action_requests(id,workspace_id,task_id,requested_by_principal_id,assignee_principal_id,
                 request_kind,title,request_json,urgency,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (request_id, self.ws, task["id"], self.actor.principal_id, self.owner_id, "decision",
             _text(op.get("title"), "title") or f"确认修改：{task['title']}",
             _dumps({"kind": "proposed_change", "fields": fields,
                     "current": {k: task[k] for k in fields if k in task.keys()},
                     "reason": _text(op.get("reason"), "reason"), "source_ref": op.get("source_ref")}),
             self.urgency(op), self.now, self.now))
        self.announce(task["id"], self.owner_id, self.urgency(op), _text(op.get("title"), "title")
                      or f"确认修改：{task['title']}", request_id)
        return {"task_id": task["id"], "human_action_id": request_id,
                "event_id": self.event(task["id"], "change_proposed", op, evidence,
                                       after={"human_action_id": request_id, "fields": fields})}

    def op_create_project(self, op: dict, evidence: str) -> dict:
        project_id = self.s._new_id("prj")
        self.c.execute(
            "INSERT INTO projects(id,workspace_id,title,goal,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (project_id, self.ws, _text(op.get("title"), "title", required=True), _text(op.get("goal"), "goal"),
             self.now, self.now))
        self.bind(op, project_id)
        return {"project_id": project_id}

    def op_update_project(self, op: dict, evidence: str) -> dict:
        pid = self.ref(op.get("project_id"))
        row = self.c.execute("SELECT * FROM projects WHERE workspace_id=? AND id=?", (self.ws, pid)).fetchone()
        if row is None:
            raise NotFound("project not found")
        state = op.get("state", row["state"])
        if state not in ("active", "paused", "done", "cancelled"):
            raise InvalidOperation("state must be active, paused, done or cancelled", field="state", allowed=list(("active", "paused", "done", "cancelled")))
        self.c.execute("UPDATE projects SET title=?, goal=?, state=?, updated_at=? WHERE id=?",
                       (_text(op.get("title"), "title") or row["title"],
                        _text(op.get("goal"), "goal") if op.get("goal") is not None else row["goal"],
                        state, self.now, pid))
        return {"project_id": pid, "state": state}

    def op_handoff(self, op: dict, evidence: str) -> dict:
        """The current executor (an Agent) passes the task to another Agent or logical pool at the same level or lower,
        leaving a checkpoint. Raising autonomy or handing to a human stays the owner's call."""
        from .executors import ensure_pool_principal, is_pool_id
        task = self.task(op)
        resp = self.c.execute("SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                              (self.ws, task["id"])).fetchone()
        holds_lease = resp is not None and self.c.execute(
            """SELECT 1 FROM wake_events WHERE workspace_id=? AND task_id=? AND status IN ('leased','unknown')
               AND host_run_ref=? LIMIT 1""",
            (self.ws, task["id"], f"executor:{self.actor.principal_id}:{resp['version']}"),
        ).fetchone() is not None
        if resp is None or resp["status"] != "active" or (
            resp["current_executor_id"] != self.actor.principal_id and not holds_lease
        ):
            raise Forbidden("only the current executor of an active delegation can hand off")
        raw_target = op.get("to_executor_id")
        if is_pool_id(raw_target):
            target = ensure_pool_principal(self.c, self.ws, str(raw_target), self.now)
        else:
            target = self.member(raw_target, "to_executor_id")
        if not self._is_agent(target) or target == self.actor.principal_id:
            raise InvalidOperation("handoff goes to another Agent; handing to a human is the owner's decision")
        next_action = _text(op.get("next_action"), "next_action", required=True)
        self.op_save_checkpoint(dict(op, next_action=next_action), evidence)
        self.c.execute(
            """UPDATE task_responsibilities SET current_executor_id=?, version=version+1, updated_by_principal_id=?,
                 updated_at=? WHERE workspace_id=? AND task_id=?""",
            (target, self.actor.principal_id, self.now, self.ws, task["id"]))
        profile = self.s._profile(self.c, self.ws, resp["profile_id"]) if resp["profile_id"] else None
        self._responsibility_event(task["id"], "delegated", dict(op, reason=_text(op.get("reason"), "reason") or "handoff"),
                                   resp, target, resp["autonomy_level"], profile)
        event_id = self.event(task["id"], "handoff", op, evidence, after={"from": self.actor.principal_id, "to": target})
        wake_id = self._notify_executor(
            task["id"], event_id, "agent_handoff",
            target_pool=(target if is_pool_id(target) else None),
            cross_device_handoff=True,
        )
        return {"task_id": task["id"], "to_executor_id": target, "wake_event_id": wake_id,
                "event_id": event_id}

    def op_transition(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        target, current = op.get("to"), task["state"]
        if target not in TRANSITIONS.get(current, ()):
            raise InvalidOperation(f"cannot move {current} -> {target}", field="to")
        if target in ("DONE", "CANCELLED") or current in ("DONE", "CANCELLED"):
            self.strong(op, evidence, f"{current} -> {target}", task)
        waived = self._acceptance_gate(task, op) if target == "DONE" else None
        if target == "WAITING" and op.get("waiting_on") is not None:
            self._wait_on(task["id"], op, evidence)
        if target == "WAITING" and not self.c.execute(
                "SELECT 1 FROM dependencies WHERE workspace_id=? AND task_id=? AND status='open'",
                (self.ws, task["id"])).fetchone():
            raise InvalidOperation("WAITING needs an open dependency: pass waiting_on {awaited_outcome, "
                                   "responsible_principal_id?} or add_dependency first")
        if target == "BLOCKED" and not _text(op.get("reason"), "reason"):
            raise InvalidOperation("BLOCKED needs a reason", field="reason")
        completed = self.now if target == "DONE" else (None if current == "DONE" else task["completed_at"])
        self.c.execute("UPDATE tasks SET state=?, completed_at=? WHERE workspace_id=? AND id=?",
                       (target, completed, self.ws, task["id"]))
        if target in ("DONE", "CANCELLED"):
            self._close_task(task["id"], cancel_dependencies=(target == "CANCELLED"))
        unlocked: list[dict[str, Any]] = []
        if target == "DONE":
            unlocked = self._unlock_dependent_tasks(
                task["id"],
                source_ref=op.get("source_ref") or f"task-done:{task['id']}",
                evidence=evidence,
                summary=f"前置任务「{task['title']}」已完成",
            )
        after: dict[str, Any] = {"state": target}
        if waived:
            after["acceptance_waived"] = waived
        out_res: dict[str, Any] = {"task_id": task["id"], "event_id": self.event(
            task["id"], "state_changed", op, evidence, before={"state": current}, after=after)}
        if unlocked:
            out_res["unlocked_tasks"] = unlocked
        return out_res

    # Deliverables in these states are settled: accepted, or turned down for good.
    SETTLED_DELIVERABLES = ("ACCEPTED", "REJECTED")

    def _acceptance_gate(self, task, op: dict) -> dict | None:
        """A task with deliverables closes only once every one of them is accepted (or rejected for good).
        Only the owner in person (web console, phone, or the operator CLI) may close it anyway, and must
        say why in `waive_acceptance`; the waiver is written into the state_changed event."""
        pending = [dict(r) for r in self.c.execute(
            f"""SELECT id, title, status FROM deliverables WHERE workspace_id=? AND task_id=?
                AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))}) ORDER BY created_at, id""",
            (self.ws, task["id"], *self.SETTLED_DELIVERABLES))]
        if not pending:
            return None
        waiver = op.get("waive_acceptance")
        if waiver is not None and waiver is not False:
            if not (self.direct and self.role == "owner"):
                raise Forbidden("only the owner in person may close a task whose deliverables are not accepted")
            if not isinstance(waiver, str) or not waiver.strip():
                raise InvalidOperation("waive_acceptance must be the reason for closing without acceptance",
                                       field="waive_acceptance")
            reason = _text(waiver.strip(), "waive_acceptance")
            return {"reason": reason, "deliverables": [{"id": d["id"], "status": d["status"]} for d in pending]}
        listing = "；".join(f"{d['title'][:40]}（{d['status']}）" for d in pending[:5])
        raise InvalidOperation(
            f"任务还有 {len(pending)} 个交付物未验收：{listing}。请先验收或退回；确需直接结案，由主人本人填写 waive_acceptance 理由",
            field="waive_acceptance", pending_deliverables=[d["id"] for d in pending])

    def _close_task(self, task_id: str, *, cancel_dependencies: bool) -> None:
        self._supersede_dispatch(task_id)
        self._supersede_deliverable_reviews(task_id=task_id)
        self.c.execute("""UPDATE reminders SET status='cancelled', updated_at=?
                          WHERE workspace_id=? AND task_id=? AND status='scheduled'""",
                       (self.now, self.ws, task_id))
        self.c.execute("DELETE FROM task_focus WHERE workspace_id=? AND task_id=?", (self.ws, task_id))
        self.c.execute("""UPDATE human_action_requests SET status='cancelled', updated_at=?
                          WHERE workspace_id=? AND task_id=? AND status IN ('pending','in_progress')""",
                       (self.now, self.ws, task_id))
        if cancel_dependencies:
            self.c.execute("""UPDATE dependencies SET status='cancelled', resolved_at=?
                              WHERE workspace_id=? AND task_id=? AND status='open'""",
                           (self.now, self.ws, task_id))

    def op_append_progress(self, op: dict, evidence: str) -> dict:
        task = self.task(op, check_version=(self.role != "requester"))
        text = _text(op.get("text"), "text", required=True)
        if self.role == "requester":
            note = dict(op, reason=text)
            return {"task_id": task["id"], "event_id": self.event(task["id"], "requester_note", note, evidence)}
        if op.get("replace_summary"):
            summary = text[:MAX_TEXT]
        else:
            summary = prepend_done_summary(task["done_summary"], text)
        after = {"done_summary": summary}
        if op.get("next_action") is not None:
            after["next_action"] = _text(op.get("next_action"), "next_action")
        self.c.execute(
            f"UPDATE tasks SET {', '.join(f'{k}=?' for k in after)} WHERE workspace_id=? AND id=?",
            (*after.values(), self.ws, task["id"]))
        return {"task_id": task["id"], "event_id": self.event(
            task["id"], "progress", op, evidence,
            before={k: (task[k][-400:] if isinstance(task[k], str) and len(task[k]) > 400 else task[k]) for k in after},
            after={"progress": text, **after})}

    def _rebuild_done_summary(self, task_id: str) -> None:
        """Recompute `tasks.done_summary` newest-first from the task's surviving progress events,
        keeping the same latest-first truncation the append path uses so a redaction or revision
        stays within MAX_TEXT. Events with a `redacted_at` are skipped; `revised_from_json` means
        `after_json` already carries the newer copy, so we read it as written."""
        rows = self.c.execute(
            """SELECT after_json FROM task_events
               WHERE workspace_id=? AND task_id=? AND kind='progress' AND redacted_at IS NULL
               ORDER BY occurred_at DESC, recorded_at DESC, rowid DESC""", (self.ws, task_id)).fetchall()
        texts: list[str] = []
        for r in rows:
            try:
                after = json.loads(r["after_json"] or "{}")
            except ValueError:
                continue
            text = after.get("progress")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        combined = format_done_summary(texts)
        self.c.execute("UPDATE tasks SET done_summary=? WHERE workspace_id=? AND id=?",
                       (combined, self.ws, task_id))

    def _event_row(self, event_id: Any) -> sqlite3.Row:
        if not isinstance(event_id, str) or not event_id:
            raise InvalidOperation("event_id is required", field="event_id")
        row = self.c.execute(
            """SELECT id, workspace_id, task_id, kind, actor_id, after_json, redacted_at
               FROM task_events WHERE workspace_id=? AND id=?""", (self.ws, event_id)).fetchone()
        if row is None:
            raise NotFound("event not found")
        return row

    def op_redact_event(self, op: dict, evidence: str) -> dict:
        """Mark a past event as redacted. The row is kept for audit (actor, kind, timestamps and
        original payload all stay) but reader views hide the body; progress events also trigger a
        recompute of the task's rolled-up `done_summary` so the task page stops showing the
        deleted note. Owner/editor only — a requester cannot wipe someone else's trail."""
        if self.role not in WRITE_ROLES:
            raise Forbidden("only owner or editor may redact events")
        ev = self._event_row(self.ref(op.get("event_id")))
        reason = _text(op.get("reason"), "reason", required=True)
        task = self.task(dict(op, task_id=ev["task_id"]), check_version=False)
        if ev["redacted_at"]:
            return {"task_id": task["id"], "event_id": ev["id"], "already_redacted": True}
        self.c.execute(
            """UPDATE task_events SET redacted_at=?, redacted_by=?, redaction_reason=?
               WHERE workspace_id=? AND id=?""",
            (self.now, self.actor.principal_id, reason, self.ws, ev["id"]))
        if ev["kind"] == "progress":
            self._rebuild_done_summary(task["id"])
        audit_id = self.event(task["id"], "event_redacted", dict(op, reason=reason), evidence,
                              after={"target_event_id": ev["id"], "target_kind": ev["kind"]})
        return {"task_id": task["id"], "event_id": ev["id"], "audit_event_id": audit_id}

    def op_revise_event(self, op: dict, evidence: str) -> dict:
        """Edit a progress note. The original payload is saved into `revised_from_json`, the new
        text replaces `after_json.progress`, and the task's rolled-up `done_summary` is recomputed.
        Non-progress events are not editable here — their shape (state, delivery, dependency) carries
        meaning the DB enforces elsewhere, so a reader-visible edit box could not keep it valid."""
        if self.role not in WRITE_ROLES:
            raise Forbidden("only owner or editor may revise events")
        ev = self._event_row(self.ref(op.get("event_id")))
        if ev["kind"] != "progress":
            raise InvalidOperation("only progress notes can be revised; redact and re-record other kinds",
                                   field="event_id")
        if ev["redacted_at"]:
            raise InvalidOperation("the event has been redacted; redact again or un-redact first",
                                   field="event_id")
        text = _text(op.get("text"), "text", required=True)
        if len(text) > MAX_TEXT:
            raise InvalidOperation(f"revised text exceeds {MAX_TEXT} characters", field="text")
        reason = _text(op.get("reason"), "reason", required=True)
        task = self.task(dict(op, task_id=ev["task_id"]), check_version=False)
        try:
            prev_after = json.loads(ev["after_json"] or "{}")
        except ValueError:
            prev_after = {}
        new_after = dict(prev_after, progress=text)
        self.c.execute(
            """UPDATE task_events SET after_json=?, revised_from_json=COALESCE(revised_from_json,?),
                 revised_at=?, revised_by=?, revision_reason=?
               WHERE workspace_id=? AND id=?""",
            (_dumps(new_after), ev["after_json"], self.now, self.actor.principal_id, reason,
             self.ws, ev["id"]))
        self._rebuild_done_summary(task["id"])
        audit_id = self.event(task["id"], "event_revised", dict(op, reason=reason), evidence,
                              after={"target_event_id": ev["id"], "target_kind": ev["kind"]})
        return {"task_id": task["id"], "event_id": ev["id"], "audit_event_id": audit_id}

    def op_merge_duplicate_progress(self, op: dict, evidence: str) -> dict:
        """Collapse runs of identical, consecutive progress notes on one task: the oldest keeps
        the text, the rest are redacted with a merge reason. Catches the common "same hourly
        report pasted again" pattern without the owner picking them one by one."""
        if self.role not in WRITE_ROLES:
            raise Forbidden("only owner or editor may merge events")
        task = self.task(op, check_version=False)
        rows = self.c.execute(
            """SELECT id, after_json FROM task_events
               WHERE workspace_id=? AND task_id=? AND kind='progress' AND redacted_at IS NULL
               ORDER BY occurred_at, recorded_at""", (self.ws, task["id"])).fetchall()
        reason = _text(op.get("reason"), "reason") or "合并重复的进展记录"
        redacted: list[str] = []
        prev_text: str | None = None
        for r in rows:
            try:
                after = json.loads(r["after_json"] or "{}")
            except ValueError:
                after = {}
            text = (after.get("progress") or "").strip()
            if prev_text is not None and text and text == prev_text:
                self.c.execute(
                    """UPDATE task_events SET redacted_at=?, redacted_by=?, redaction_reason=?
                       WHERE workspace_id=? AND id=?""",
                    (self.now, self.actor.principal_id, reason, self.ws, r["id"]))
                redacted.append(r["id"])
            else:
                prev_text = text
        if redacted:
            self._rebuild_done_summary(task["id"])
            audit_id = self.event(task["id"], "event_redacted", dict(op, reason=reason), evidence,
                                  after={"merged_event_ids": redacted, "merged_count": len(redacted)})
            return {"task_id": task["id"], "merged_count": len(redacted), "event_ids": redacted,
                    "audit_event_id": audit_id}
        return {"task_id": task["id"], "merged_count": 0, "event_ids": []}

    def op_merge_tasks(self, op: dict, evidence: str) -> dict:
        """Merge a duplicate/overlapping source task into a target task atomically.
        Carries over source context into target's progress history, relocates open child
        records (deliverables, commitments, scheduled reminders, open dependencies without
        self-loops, active watches, pending approvals/human actions, checkpoints, message links),
        revokes active agent dispatch on source, and cancels source with a clear pointer."""
        self.owner_only("merge tasks", op)
        self.strong(op, evidence, "merging tasks")
        source = self.task(op)
        target_id = self.ref(op.get("target_task_id"))
        if not isinstance(target_id, str) or not target_id.strip():
            raise InvalidOperation("target_task_id is required", field="target_task_id")
        target = self.s._visible_task(self.c, self.actor, self.role, target_id)
        if source["id"] == target["id"]:
            raise InvalidOperation("cannot merge a task into itself", field="target_task_id")
        if source["state"] == "CANCELLED":
            raise InvalidOperation("source task is already cancelled", field="task_id")
        if target["state"] == "CANCELLED":
            raise InvalidOperation("cannot merge into a cancelled task", field="target_task_id")
        retire_deliverables = bool(op.get("retire_deliverables"))
        open_dlvs = self.c.execute(
            f"""SELECT id, title, revision, artifact_ref, status FROM deliverables
                WHERE workspace_id=? AND task_id=?
                  AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})""",
            (self.ws, source["id"], *self.SETTLED_DELIVERABLES)).fetchall()
        if target["state"] == "DONE" and open_dlvs and not retire_deliverables:
            # Moving unaccepted deliverables under a closed task would skip the acceptance gate (ADR-0005).
            raise InvalidOperation("源任务还有未验收的交付物，不能并入已完结的任务：请先验收/退回，或勾选归档旧交付物后合流",
                                   field="target_task_id")
        if target["id"] not in self.touched:
            self.touched[target["id"]] = target["version"]

        reason = _text(op.get("reason"), "reason") or f"合并至任务：{target['title']}"
        moved: dict[str, int] = {}
        retired_dlv_notes: list[str] = []

        # Deliverables: either retire open ones cleanly (zero-wake合流) or relocate all to target
        if retire_deliverables:
            for d in open_dlvs:
                retired_dlv_notes.append(f"{d['title']} (v{d['revision']})")
            moved["retired_deliverables"] = self.c.execute(
                f"""UPDATE deliverables
                    SET status='REJECTED', acceptance_source_ref=?, version=version+1, updated_at=?
                    WHERE workspace_id=? AND task_id=?
                      AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})""",
                (f"superseded:merged_into:{target['id']}", self.now, self.ws, source["id"],
                 *self.SETTLED_DELIVERABLES)).rowcount
            moved["deliverables"] = self.c.execute(
                "UPDATE deliverables SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=? AND status='ACCEPTED'",
                (target["id"], self.now, self.ws, source["id"])).rowcount
        else:
            moved["deliverables"] = self.c.execute(
                "UPDATE deliverables SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=?",
                (target["id"], self.now, self.ws, source["id"])).rowcount
        moved["commitments"] = self.c.execute(
            "UPDATE commitments SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=?",
            (target["id"], self.now, self.ws, source["id"])).rowcount
        moved["checkpoints"] = self.c.execute(
            "UPDATE work_checkpoints SET task_id=? WHERE workspace_id=? AND task_id=?",
            (target["id"], self.ws, source["id"])).rowcount

        # Move still-live operational records (leave historical sent/closed rows on source)
        moved["reminders"] = self.c.execute(
            """UPDATE reminders SET task_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='scheduled'""",
            (target["id"], self.now, self.ws, source["id"])).rowcount
        moved["watches"] = self.c.execute(
            """UPDATE external_watches SET task_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='watching'""",
            (target["id"], self.now, self.ws, source["id"])).rowcount
        moved["human_actions"] = self.c.execute(
            """UPDATE human_action_requests SET task_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('pending','in_progress')""",
            (target["id"], self.now, self.ws, source["id"])).rowcount
        moved["approvals"] = self.c.execute(
            """UPDATE approval_requests SET task_id=?
               WHERE workspace_id=? AND task_id=? AND status='pending'""",
            (target["id"], self.ws, source["id"])).rowcount

        # Dependencies: cancel direct source<->target links to prevent self-loops, move remaining open ones
        self.c.execute(
            """UPDATE dependencies SET status='cancelled', resolved_at=?
               WHERE workspace_id=? AND status='open'
                 AND ((task_id=? AND related_task_id=?) OR (task_id=? AND related_task_id=?))""",
            (self.now, self.ws, source["id"], target["id"], target["id"], source["id"]))
        dep_out = self.c.execute(
            """UPDATE dependencies SET task_id=?
               WHERE workspace_id=? AND task_id=? AND status='open'""",
            (target["id"], self.ws, source["id"])).rowcount
        dep_in = self.c.execute(
            """UPDATE dependencies SET related_task_id=?
               WHERE workspace_id=? AND related_task_id=? AND status='open'""",
            (target["id"], self.ws, source["id"])).rowcount
        moved["dependencies"] = dep_out + dep_in

        # Copy message links without hitting PRIMARY KEY collisions
        msg_rows = self.c.execute(
            "SELECT inbox_id, relation FROM message_links WHERE workspace_id=? AND task_id=?",
            (self.ws, source["id"])).fetchall()
        moved_links = 0
        for mr in msg_rows:
            moved_links += self.c.execute(
                """INSERT OR IGNORE INTO message_links(workspace_id,inbox_id,task_id,relation)
                   VALUES(?,?,?,?)""",
                (self.ws, mr["inbox_id"], target["id"], mr["relation"])).rowcount
        moved["message_links"] = moved_links

        # Stop any active focus / dispatch / delegation on the source task
        self.c.execute("DELETE FROM task_focus WHERE workspace_id=? AND task_id=?", (self.ws, source["id"]))
        self._supersede_dispatch(source["id"])
        self._supersede_deliverable_reviews(task_id=source["id"])
        self.c.execute(
            """UPDATE task_responsibilities SET status='revoked', updated_by_principal_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('active','paused')""",
            (self.actor.principal_id, self.now, self.ws, source["id"]))

        # Append a clean structured merge note to target's summary + progress event
        note_lines = [f"【合并自任务】{source['title']}（{source['id']}，原状态 {source['state']}）"]
        if (source["goal"] or "").strip():
            note_lines.append(f"原目标：{(source['goal'] or '').strip()}")
        if (source["next_action"] or "").strip():
            note_lines.append(f"原下一步：{(source['next_action'] or '').strip()}")
        if (source["done_summary"] or "").strip():
            note_lines.append(f"原进展摘要：\n{(source['done_summary'] or '').strip()}")
        if reason:
            note_lines.append(f"合并说明：{reason}")
        if retired_dlv_notes:
            note_lines.append("已合流归档旧交付物：" + "；".join(retired_dlv_notes))
        moved_labels = {
            "deliverables": "交付物", "retired_deliverables": "已归档旧交付物", "commitments": "承诺",
            "checkpoints": "工作书签", "reminders": "提醒", "watches": "外部监控",
            "human_actions": "待处理项", "approvals": "审批", "dependencies": "依赖", "message_links": "关联消息",
        }
        moved_summary = "、".join(f"{moved_labels.get(k, k)} {v} 项" for k, v in moved.items() if v)
        if moved_summary:
            note_lines.append(f"已迁移关联记录：{moved_summary}")
        merge_note = "\n".join(note_lines)

        prev_target = (target["done_summary"] or "").strip()
        combined_target = prepend_done_summary(prev_target, merge_note)
        self.c.execute(
            "UPDATE tasks SET done_summary=? WHERE workspace_id=? AND id=?",
            (combined_target, self.ws, target["id"]))
        target_evt = self.event(
            target["id"], "progress", dict(op, reason=reason), evidence,
            before={"done_summary": prev_target[-400:]},
            after={"progress": merge_note, "done_summary": combined_target,
                   "merged_from_task_id": source["id"], "moved": moved})

        # Cancel source task with a pointer to the target task
        src_note = f"已合并至任务「{target['title']}」（{target['id']}）：{reason}"
        prev_src = (source["done_summary"] or "").strip()
        combined_src = prepend_done_summary(prev_src, src_note)
        self.c.execute(
            "UPDATE tasks SET state='CANCELLED', completed_at=?, done_summary=? WHERE workspace_id=? AND id=?",
            (self.now, combined_src, self.ws, source["id"]))
        source_evt = self.event(
            source["id"], "state_changed", dict(op, reason=reason), evidence,
            before={"state": source["state"]},
            after={"state": "CANCELLED", "merged_into_task_id": target["id"], "moved": moved})

        return {
            "task_id": source["id"],
            "source_task_id": source["id"],
            "target_task_id": target["id"],
            "source_state": "CANCELLED",
            "moved": moved,
            "target_event_id": target_evt,
            "source_event_id": source_evt,
        }

    def op_supersede_task(self, op: dict, evidence: str) -> dict:
        """Archive a task whose pending deliverable has already been superseded by follow-up work (zero Agent wake)."""
        self.owner_only("supersede task", op)
        self.strong(op, evidence, "superseding task")
        task = self.task(op)
        if task["state"] == "CANCELLED":
            raise InvalidOperation("task is already cancelled", field="task_id")
        reason = _text(op.get("reason"), "reason") or "已由后续处理覆盖，直接归档"
        src_ref = str(op.get("source_ref") or f"owner-supersede:{task['id']}").strip()[:200]
        open_dlvs = self.c.execute(
            f"""SELECT id, title, revision FROM deliverables
                WHERE workspace_id=? AND task_id=?
                  AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})""",
            (self.ws, task["id"], *self.SETTLED_DELIVERABLES)).fetchall()
        retired_ids = [d["id"] for d in open_dlvs]
        if retired_ids:
            self.c.execute(
                f"""UPDATE deliverables
                    SET status='REJECTED', acceptance_source_ref=?, version=version+1, updated_at=?
                    WHERE workspace_id=? AND task_id=?
                      AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})""",
                (f"superseded:{src_ref}", self.now, self.ws, task["id"], *self.SETTLED_DELIVERABLES))
            self.event(
                task["id"], "deliverable_superseded", dict(op, reason=reason), evidence,
                after={"retired_deliverable_ids": retired_ids,
                       "retired_titles": [f"{d['title']} (v{d['revision']})" for d in open_dlvs]},
            )
        self.c.execute("DELETE FROM task_focus WHERE workspace_id=? AND task_id=?", (self.ws, task["id"]))
        self._supersede_dispatch(task["id"])
        self._supersede_deliverable_reviews(task_id=task["id"])
        self.c.execute(
            """UPDATE task_responsibilities SET status='revoked', updated_by_principal_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('active','paused')""",
            (self.actor.principal_id, self.now, self.ws, task["id"]))
        note = f"【已由后续处理并归档】{reason}"
        prev = (task["done_summary"] or "").strip()
        combined = prepend_done_summary(prev, note)
        self.c.execute(
            "UPDATE tasks SET state='CANCELLED', completed_at=?, done_summary=? WHERE workspace_id=? AND id=?",
            (self.now, combined, self.ws, task["id"]))
        ev_id = self.event(
            task["id"], "state_changed", dict(op, reason=reason), evidence,
            before={"state": task["state"]},
            after={"state": "CANCELLED", "superseded": True, "retired_deliverables": len(retired_ids)},
        )
        return {
            "task_id": task["id"],
            "state": "CANCELLED",
            "retired_deliverables": len(retired_ids),
            "event_id": ev_id,
        }

    def op_executor_receipt(self, op: dict, evidence: str) -> dict:
        from .executors import _previous_task_executor, assignment, is_pool_id, review_assignment, triage_assignment
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        is_review = False
        is_triage = False
        try:
            job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        except NotFound:
            try:
                job = review_assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
                is_review = True
            except NotFound:
                job = triage_assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
                is_triage = True
        task_op = {"task_id": job["task_id"], "expected_version": job["version"], "source_ref": job["id"]}
        is_standing = False if (is_review or is_triage) else self._is_standing_card(job["task_id"])
        if op["action"] == "claim":
            if job["status"] != "pending":
                raise VersionConflict("assignment has already been accepted")
            if not is_review and not is_triage and job["available_at"] and job["available_at"] > self.now:
                raise InvalidOperation(
                    f"assignment is in cooldown until {job['available_at']}", field="assignment_id"
                )
            task = self.task(task_op)
            if is_triage:
                run = f"review:{self.actor.principal_id}:triage:{job['report_id']}"
            elif is_review:
                run = f"review:{self.actor.principal_id}:v{job['revision']}"
            else:
                run = f"executor:{self.actor.principal_id}:{job['assignment_version']}"
            lease_until = None
            if not is_standing:
                raw_lease = op.get("lease_seconds")
                lease_sec = max(60, min(7200, int(raw_lease))) if type(raw_lease) is int else 1800
                lease_until = (datetime.fromisoformat(self.now[:-1]) + timedelta(seconds=lease_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
            is_cross = False
            prev_exec = None
            if not is_review and not is_triage:
                prev_exec = _previous_task_executor(self.c, self.ws, job["task_id"])
                assigned_exec = job["current_executor_id"]
                is_cross = (
                    bool(job["cross_device_handoff"])
                    or (bool(prev_exec) and prev_exec != self.actor.principal_id)
                    or (bool(assigned_exec) and not is_pool_id(assigned_exec) and assigned_exec != self.actor.principal_id)
                )
            claimed = self.c.execute(
                """UPDATE wake_events
                   SET status='leased', host_run_ref=?, lease_until=?, cross_device_handoff=?,
                       attempts=attempts+1, updated_at=?
                   WHERE workspace_id=? AND id=? AND status='pending'""",
                (run, lease_until, 1 if is_cross else 0, self.now, self.ws, job["id"]),
            ).rowcount
            if claimed != 1:
                raise VersionConflict("assignment has already been accepted")
            if is_review and job["review_executor_id"] != self.actor.principal_id:
                self.c.execute(
                    "UPDATE deliverables SET review_executor_id=?, updated_at=? WHERE workspace_id=? AND id=?",
                    (self.actor.principal_id, self.now, self.ws, job["deliverable_id"]),
                )
            if is_triage and job["reviewer_principal_id"] != self.actor.principal_id:
                self.c.execute(
                    "UPDATE deliverable_triage_reports SET reviewer_principal_id=? WHERE workspace_id=? AND id=?",
                    (self.actor.principal_id, self.ws, job["report_id"]),
                )
            if not is_standing and not is_review and not is_triage:
                if task["loop_started_at"] is None:
                    self.c.execute(
                        "UPDATE tasks SET loop_started_at=? WHERE workspace_id=? AND id=? AND loop_started_at IS NULL",
                        (self.now, self.ws, job["task_id"]),
                    )
                if task["state"] in ("READY", "WAITING"):
                    prev_state = task["state"]
                    self.c.execute("UPDATE tasks SET state='DOING' WHERE workspace_id=? AND id=?", (self.ws, job["task_id"]))
                    self.event(job["task_id"], "state_changed", dict(task_op, reason="Agent 已认领并开始执行"),
                               evidence, before={"state": prev_state}, after={"state": "DOING"})
            after_accept: dict[str, Any] = {"executor_id": self.actor.principal_id}
            if is_triage:
                after_accept.update(triage=True, report_id=job["report_id"])
            elif is_review:
                after_accept.update(review=True, deliverable_id=job["deliverable_id"], revision=job["revision"])
                if job["target_pool"]:
                    after_accept["target_pool"] = job["target_pool"]
            else:
                if is_cross:
                    after_accept["cross_device_handoff"] = True
                if prev_exec and prev_exec != self.actor.principal_id:
                    after_accept["previous_executor_id"] = prev_exec
                if job["target_pool"]:
                    after_accept["target_pool"] = job["target_pool"]
            event_id = self.event(job["task_id"], "executor_accepted", task_op, evidence, after=after_accept)
            out_claim: dict[str, Any] = {
                "task_id": job["task_id"], "assignment_id": job["id"], "event_id": event_id,
                "executor_id": self.actor.principal_id,
            }
            if not is_review:
                out_claim["cross_device_handoff"] = is_cross
            return out_claim
        else:
            if is_review and op.get("final"):
                raise InvalidOperation("use submit_review to complete a deliverable review")
            if job["status"] not in ("leased", "unknown"):
                raise InvalidOperation("accept the assignment before reporting")
            text = _text(op.get("text"), "text", required=True)
            if len(text) > 16000 or type(op.get("final")) is not bool:
                raise InvalidOperation("a report needs up to 16000 characters and a boolean final flag")
            task = self.task(task_op)
            if is_review:
                # Never pollute tasks.done_summary or mutate tasks.state from a reviewer run crash/note.
                event_id = None
            else:
                event_id = self.op_append_progress(dict(task_op, text=text), evidence)["event_id"]
                if not is_standing and not is_triage:
                    explicit_next = _text(op.get("next_action") or op.get("next_step"), "next_action")
                    if not explicit_next and op["final"]:
                        explicit_next = _extract_next_step_from_report_text(text)
                    if explicit_next:
                        self.c.execute(
                            "UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                            (explicit_next, self.ws, job["task_id"]),
                        )
                        self.touched.setdefault(job["task_id"], task["version"])
            if op["final"]:
                self.c.execute("UPDATE wake_events SET status='completed',lease_until=NULL,updated_at=? WHERE workspace_id=? AND id=?",
                               (self.now, self.ws, job["id"]))
                from .executors import clear_active_run
                clear_active_run(self.c, self.ws, job["id"])
                if not is_standing and not is_triage:
                    from .policy import load_workspace_policy
                    ws_pol_final = load_workspace_policy(self.c, self.ws)
                    rp_final = ws_pol_final.review_policy
                    explicit_keep_ready = bool(op.get("keep_ready") or op.get("milestone"))
                    if explicit_keep_ready:
                        self.c.execute(
                            """UPDATE deliverables SET keep_open=1, updated_at=?
                               WHERE workspace_id=? AND task_id=? AND status IN ('SUBMITTED', 'ACKNOWLEDGED') AND keep_open=0""",
                            (self.now, self.ws, job["task_id"]),
                        )
                    has_keep_open_dlv = self.c.execute(
                        f"""SELECT 1 FROM deliverables
                            WHERE workspace_id=? AND task_id=? AND keep_open=1
                              AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})
                            LIMIT 1""",
                        (self.ws, job["task_id"], *self.SETTLED_DELIVERABLES),
                    ).fetchone() is not None
                    has_unsettled_dlv = self.c.execute(
                        f"""SELECT 1 FROM deliverables
                            WHERE workspace_id=? AND task_id=?
                              AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})
                            LIMIT 1""",
                        (self.ws, job["task_id"], *self.SETTLED_DELIVERABLES),
                    ).fetchone() is not None
                    is_sync_substep = (
                        (task["step_kind"] or "deliverable") == "internal_step"
                        and not has_unsettled_dlv
                        and not explicit_keep_ready
                        and ws_pol_final.governance_mode == "solo"
                    )
                    if is_sync_substep:
                        self.c.execute(
                            "UPDATE tasks SET state='DONE', completed_at=? WHERE workspace_id=? AND id=?",
                            (self.now, self.ws, job["task_id"]),
                        )
                        self.event(
                            job["task_id"], "state_changed",
                            dict(task_op, reason="协作/同步子单已完成并回传主会话，自动收口"),
                            evidence, before={"state": task["state"]}, after={"state": "DONE", "auto_closed_substep": True},
                        )
                        self._resume_delegators(job["task_id"], event_id, evidence)
                    elif explicit_keep_ready or has_keep_open_dlv:
                        if task["state"] in ("INBOX", "DOING", "WAITING"):
                            prev_state = task["state"]
                            self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                                           (self.ws, job["task_id"]))
                            self.event(job["task_id"], "state_changed",
                                       dict(task_op, reason="阶段交单已完成，保留为待办继续下一阶段"),
                                       evidence, before={"state": prev_state}, after={"state": "READY", "keep_ready": True})
                        self._pause_task_responsibility_for_owner_todo(
                            job["task_id"], "阶段交单后交还待办队列，等待主人启动下一阶段",
                        )
                        has_in_review = self.c.execute(
                            """SELECT 1 FROM deliverables
                               WHERE workspace_id=? AND task_id=? AND review_status='in_review'
                               LIMIT 1""",
                            (self.ws, job["task_id"]),
                        ).fetchone() is not None
                        if not (has_in_review and rp_final.quiet_rework):
                            trow = self.c.execute("SELECT title FROM tasks WHERE workspace_id=? AND id=?",
                                                  (self.ws, job["task_id"])).fetchone()
                            prow = self.c.execute("SELECT display_name FROM principals WHERE id=?",
                                                  (self.actor.principal_id,)).fetchone()
                            who_name = prow["display_name"] if prow else self.actor.principal_id
                            snippet = text.strip().replace("\n", " ")[:240]
                            self._enqueue_owner_notice(
                                job["task_id"],
                                f"Agent 已完成阶段交单（已保留为待办）\n任务：{trow['title'] if trow else job['task_id']}\n执行：{who_name}\n摘要：{snippet}",
                                dedupe_key=f"exec-final:{job['id']}", kind="executor_final")
                        if not (has_in_review and (task["step_kind"] or "deliverable") == "internal_step"):
                            self._resume_delegators(job["task_id"], event_id, evidence)
                    else:
                        if task["state"] in ("INBOX", "READY", "DOING"):
                            prev_state = task["state"]
                            self.c.execute("UPDATE tasks SET state='WAITING' WHERE workspace_id=? AND id=?",
                                           (self.ws, job["task_id"]))
                            self.event(job["task_id"], "state_changed", dict(task_op, reason="Agent 已完成汇报，待主人验收"),
                                       evidence, before={"state": prev_state}, after={"state": "WAITING"})
                        has_in_review = self.c.execute(
                            """SELECT 1 FROM deliverables
                               WHERE workspace_id=? AND task_id=? AND review_status='in_review'
                               LIMIT 1""",
                            (self.ws, job["task_id"]),
                        ).fetchone() is not None
                        if not (has_in_review and rp_final.quiet_rework):
                            trow = self.c.execute("SELECT title FROM tasks WHERE workspace_id=? AND id=?",
                                                  (self.ws, job["task_id"])).fetchone()
                            prow = self.c.execute("SELECT display_name FROM principals WHERE id=?",
                                                  (self.actor.principal_id,)).fetchone()
                            who_name = prow["display_name"] if prow else self.actor.principal_id
                            snippet = text.strip().replace("\n", " ")[:240]
                            self._enqueue_owner_notice(
                                job["task_id"],
                                f"Agent 已完成汇报待验收\n任务：{trow['title'] if trow else job['task_id']}\n执行：{who_name}\n摘要：{snippet}",
                                dedupe_key=f"exec-final:{job['id']}", kind="executor_final")
                        if not (has_in_review and (task["step_kind"] or "deliverable") == "internal_step"):
                            self._resume_delegators(job["task_id"], event_id, evidence)
            elif op.get("failed") and not is_standing:
                self.c.execute("UPDATE wake_events SET status='unknown',lease_until=NULL,updated_at=? WHERE workspace_id=? AND id=?",
                               (self.now, self.ws, job["id"]))
                from .executors import clear_active_run
                clear_active_run(self.c, self.ws, job["id"])
                if is_review:
                    from .reviews import latest_verdict_or_none
                    fallback = latest_verdict_or_none(self.c, self.ws, job["deliverable_id"])
                    self.c.execute(
                        """UPDATE deliverables SET review_status=?, review_executor_id=NULL, updated_at=?
                           WHERE workspace_id=? AND id=? AND review_status='in_review'""",
                        (fallback, self.now, self.ws, job["deliverable_id"]))
                elif task["state"] == "DOING":
                    self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                                   (self.ws, job["task_id"]))
                    self.event(job["task_id"], "state_changed", dict(task_op, reason="Agent 自动执行未结单，待人工核对"),
                               evidence, before={"state": "DOING"}, after={"state": "READY"})
                trow = self.c.execute("SELECT title FROM tasks WHERE workspace_id=? AND id=?",
                                      (self.ws, job["task_id"])).fetchone()
                prow = self.c.execute("SELECT display_name FROM principals WHERE id=?",
                                      (self.actor.principal_id,)).fetchone()
                task_title = trow["title"] if trow else job["task_id"]
                who_name = prow["display_name"] if prow else self.actor.principal_id
                who_label = (
                    who_name
                    if self.actor.principal_id in who_name
                    else f"{who_name} ({self.actor.principal_id})"
                )
                exit_code = op.get("exit_code")
                if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                    m_exit = re.search(r"\bexit=(-?\d+)\b", text)
                    exit_code = int(m_exit.group(1)) if m_exit else None
                raw_reason = op.get("stop_reason")
                stop_reason = str(raw_reason).strip()[:160] if isinstance(raw_reason, str) and raw_reason.strip() else None
                if not stop_reason:
                    m_reason = re.search(r"\breason=([^\s\n]+)", text)
                    stop_reason = m_reason.group(1).strip()[:160] if m_reason else None
                raw_err = op.get("error_summary")
                if isinstance(raw_err, str) and raw_err.strip():
                    error_summary = raw_err.strip().replace("\n", " ")
                else:
                    m_sum = re.search(r"输出摘要：([^\n]+)", text)
                    error_summary = (m_sum.group(1).strip() if m_sum else text.strip().replace("\n", " "))
                # Strip markdown file:// links so Telegram notices never display half-truncated local paths.
                error_summary = re.sub(r"\[([^\]]+)\]\(file:///[^)]+\)", r"\1", error_summary)[:260]

                is_manual_wrap_up = bool(stop_reason and stop_reason.startswith("coordinator_wrap_up:"))
                event_id = self.event(
                    job["task_id"],
                    "executor_run_failed",
                    dict(task_op, reason=stop_reason or (f"exit={exit_code}" if exit_code is not None else "run_failed")),
                    evidence,
                    after={
                        "assignment_id": job["id"],
                        "executor_id": self.actor.principal_id,
                        "executor_name": who_name,
                        "exit_code": exit_code,
                        "stop_reason": stop_reason,
                        "error_summary": error_summary,
                        **({"review": True, "deliverable_id": job["deliverable_id"]} if is_review else {}),
                    },
                )

                # Auto-fallback when the current executor is unavailable (subscription expired, billing past due,
                # quota/auth/CLI error), UNLESS the task explicitly pinned this executor.
                unavail_reason_cn = ""
                pinned_no_fallback = False
                if not is_review and not is_triage and not is_manual_wrap_up:
                    is_unavail, unavail_reason_cn = self._is_executor_unavailable_error(
                        error_summary, stop_reason, exit_code
                    )
                    if is_unavail:
                        resp = self.c.execute(
                            "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                            (self.ws, job["task_id"]),
                        ).fetchone()
                        if resp is not None:
                            if self._is_executor_pinned(task, resp):
                                pinned_no_fallback = True
                            else:
                                # Workspace-wide 30m unavailability cooldown (cleared if the executor later submitted/checkpointed)
                                cutoff = (datetime.fromisoformat(self.now[:-1]) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
                                prev_fail_rows = self.c.execute(
                                    """SELECT occurred_at, after_json FROM task_events
                                       WHERE workspace_id=? AND kind='executor_run_failed' AND occurred_at>=?
                                       ORDER BY occurred_at DESC""",
                                    (self.ws, cutoff),
                                ).fetchall()
                                failed_execs: set[str] = {self.actor.principal_id}
                                latest_unavail_ts: dict[str, str] = {}
                                for fr in prev_fail_rows:
                                    try:
                                        fa = json.loads(fr["after_json"] or "{}")
                                    except ValueError:
                                        fa = {}
                                    eid = str(fa.get("executor_id") or "").strip()
                                    if eid and eid not in latest_unavail_ts:
                                        fe_unavail, _ = self._is_executor_unavailable_error(
                                            str(fa.get("error_summary") or ""),
                                            fa.get("stop_reason"),
                                            fa.get("exit_code"),
                                        )
                                        if fe_unavail:
                                            latest_unavail_ts[eid] = str(fr["occurred_at"] or "")
                                for eid, fail_ts in latest_unavail_ts.items():
                                    if eid in failed_execs:
                                        continue
                                    recovered = self.c.execute(
                                        """SELECT 1 FROM task_events
                                           WHERE workspace_id=? AND actor_id=?
                                             AND kind IN ('deliverable_submitted','checkpoint_saved')
                                             AND occurred_at>?
                                           LIMIT 1""",
                                        (self.ws, eid, fail_ts),
                                    ).fetchone()
                                    if recovered is None:
                                        failed_execs.add(eid)
                                fb_target = self._pick_fallback_coding_executor(
                                    exclude_principals=failed_execs,
                                    prefer_same_host_as=self.actor.principal_id,
                                )
                                if fb_target:
                                    # Cleanly mark old wake failed (not unknown) so it doesn't clutter unknown_outcomes
                                    self.c.execute(
                                        "UPDATE wake_events SET status='failed', lease_until=NULL, updated_at=? WHERE workspace_id=? AND id=?",
                                        (self.now, self.ws, job["id"]),
                                    )
                                    self.c.execute(
                                        """UPDATE task_responsibilities
                                           SET current_executor_id=?, version=version+1, updated_by_principal_id=?, updated_at=?
                                           WHERE workspace_id=? AND task_id=?""",
                                        (fb_target, self.actor.principal_id, self.now, self.ws, job["task_id"]),
                                    )
                                    profile = self.s._profile(self.c, self.ws, resp["profile_id"]) if resp["profile_id"] else None
                                    fb_reason = f"原执行器 {who_name} 不可用（{unavail_reason_cn}），自动切流至 {fb_target} 继续执行"
                                    self._responsibility_event(
                                        job["task_id"], "delegated",
                                        {"reason": fb_reason, "source_ref": job["id"]},
                                        resp, fb_target, resp["autonomy_level"], profile,
                                    )
                                    fb_ev_id = self.event(
                                        job["task_id"], "executor_unavailable_fallback",
                                        {"reason": fb_reason, "source_ref": job["id"]},
                                        evidence,
                                        before={"executor_id": self.actor.principal_id},
                                        after={
                                            "from_executor_id": self.actor.principal_id,
                                            "to_executor_id": fb_target,
                                            "unavailable_reason": unavail_reason_cn,
                                            "error_summary": error_summary,
                                        },
                                    )
                                    fb_wake_id = self._notify_executor(
                                        job["task_id"], fb_ev_id, "agent_handoff", cross_device_handoff=True
                                    )
                                    fb_prow = self.c.execute("SELECT display_name FROM principals WHERE id=?", (fb_target,)).fetchone()
                                    fb_name = fb_prow["display_name"] if fb_prow else fb_target
                                    self._enqueue_owner_notice(
                                        job["task_id"],
                                        "\n".join([
                                            "[自动切流] 执行器不可用，已自动切给备选 Agent 继续执行",
                                            f"任务：{task_title}",
                                            f"原执行器：{who_name}（{unavail_reason_cn}）",
                                            f"接手执行器：{fb_name}（无需人工干预）",
                                        ]),
                                        dedupe_key=f"exec-fallback:{job['id']}:{fb_target}",
                                        kind="executor_fallback",
                                    )
                                    return {
                                        "task_id": job["task_id"],
                                        "assignment_id": job["id"],
                                        "event_id": event_id,
                                        "executor_id": self.actor.principal_id,
                                        "fallback_switched_to": fb_target,
                                        "fallback_wake_event_id": fb_wake_id,
                                    }

                is_abnormal_error = (exit_code is not None and exit_code != 0) or bool(stop_reason)
                if is_manual_wrap_up:
                    header = "[已按指令收尾] 任务已保存断点并暂停"
                elif is_abnormal_error:
                    header = "[执行异常] Agent 自动执行异常退出（未结单需核对）"
                else:
                    header = "[未结单] Agent 自动执行未结单需核对"
                alert_lines = [
                    header,
                    f"任务：{task_title}（{job['task_id']}）",
                    f"执行：{who_label}",
                ]
                if exit_code is not None or stop_reason:
                    code_part = str(exit_code) if exit_code is not None else "unknown"
                    reason_part = f" · {stop_reason}" if stop_reason else ""
                    alert_lines.append(f"原因：{code_part}{reason_part}" if is_manual_wrap_up else f"退出码：{code_part}{reason_part}")
                alert_lines.append(f"收尾说明：{error_summary}" if is_manual_wrap_up else f"报错摘要：{error_summary}")
                if pinned_no_fallback:
                    alert_lines.append(f"切流说明：检测到{unavail_reason_cn}，但本任务已明确指定该执行器，未自动切换。")
                elif unavail_reason_cn:
                    alert_lines.append(f"切流说明：检测到{unavail_reason_cn}，但当前没有其他在线可用的备选执行器。")
                self._enqueue_owner_notice(
                    job["task_id"],
                    "\n".join(alert_lines),
                    dedupe_key=f"exec-unknown:{job['id']}",
                    kind="executor_unknown",
                    extra={
                        "assignment_id": job["id"],
                        "task_title": task_title,
                        "executor_id": self.actor.principal_id,
                        "executor_name": who_name,
                        "exit_code": exit_code,
                        "stop_reason": stop_reason,
                        "error_summary": error_summary,
                    },
                )
            elif not is_review and not is_standing and not op.get("failed") and normalize_continue_stop_reason(op.get("stop_reason")):
                auto_continue = self._evaluate_auto_continue(task, job, op, text, event_id, evidence)
                return {
                    "task_id": job["task_id"],
                    "assignment_id": job["id"],
                    "event_id": event_id,
                    "executor_id": self.actor.principal_id,
                    "auto_continue": auto_continue,
                }
            elif not is_standing and job["status"] == "leased":
                lease_until = (datetime.fromisoformat(self.now[:-1]) + timedelta(seconds=1800)).strftime("%Y-%m-%dT%H:%M:%SZ")
                self.c.execute(
                    """UPDATE wake_events
                       SET lease_until=CASE WHEN lease_until IS NULL OR lease_until < ? THEN ? ELSE lease_until END,
                           updated_at=?
                       WHERE workspace_id=? AND id=?""",
                    (lease_until, lease_until, self.now, self.ws, job["id"]),
                )
        return {"task_id": job["task_id"], "assignment_id": job["id"], "event_id": event_id,
                "executor_id": self.actor.principal_id}

    @staticmethod
    def _is_executor_unavailable_error(error_summary: str, stop_reason: str | None, exit_code: int | None) -> tuple[bool, str]:
        """Detect executor-level unavailability (expired subscription/billing, quota, auth, CLI missing)."""
        del exit_code
        blob = f"{error_summary or ''} {stop_reason or ''}".lower()
        if not blob.strip():
            return False, ""
        if any(k in blob for k in (
            "payment is past due", "past due", "settings/billing", "billing",
            "can't use your claude subscription", "subscription", "credit balance",
            "insufficient_quota", "quota exceeded", "out of quota", "plan limit", "usage limit",
        )):
            return True, "订阅欠费或额度不可用"
        if any(k in blob for k in (
            "not logged in", "authentication_error", "invalid_api_key", "invalid api key",
            "login required", "token expired", "unauthorized", "oauth", "re-authenticate",
        )):
            return True, "账号登录或授权失效"
        if any(k in blob for k in (
            "rate limit", "too many requests", "overloaded", "service unavailable",
            "capacity exhausted", "model unavailable",
        )):
            return True, "服务限流或容量耗尽"
        if any(k in blob for k in (
            "is not supported when using", "not supported with a chatgpt account",
            "model not supported", "unsupported model", "unsupported_model",
            "model_not_found", "does not exist or you do not have access",
            "unsupported by this account",
        )):
            return True, "当前账号不支持所配模型"
        if any(k in blob for k in (
            "command not found", "not recognized as an internal or external command",
            "executable not found", "winerror 2", "enoent",
        )):
            return True, "本机执行器 CLI 未就绪"
        return False, ""

    @staticmethod
    def _is_executor_pinned(task, resp) -> bool:
        """Return True only when the owner explicitly pinned this task to a specific executor."""
        try:
            if resp is not None and int(resp["pin_executor"] or 0) == 1:
                return True
        except (KeyError, IndexError, TypeError, ValueError):
            pass
        text = f"{task['title'] or ''}\n{task['goal'] or ''}".lower()
        # Only honor explicit pinning phrases (e.g. "派单 Claude", "指定 claude", "必须用 codex", "仅限 agy")
        return bool(re.search(
            r"(?:明确指定|指定|仅用|仅限|必须用|只用|派单)\s*(?:claude|claude\s*code|codex|agy|antigravity)",
            text,
        ))

    def _pick_fallback_coding_executor(
        self,
        *,
        exclude_principal: str = "",
        exclude_principals: set[str] | None = None,
        prefer_same_host_as: str | None = None,
    ) -> str | None:
        """Pick one distinct active non-reviewer coding executor (preferring online same-host devices first)."""
        from .executors import heartbeats_map, roster
        from .reviews import DEFAULT_REVIEWER_ID

        excluded = set(exclude_principals or ())
        if exclude_principal:
            excluded.add(exclude_principal)
        hbs = heartbeats_map(self.c, self.ws, self.now)
        candidates = [
            pid for pid, _ in roster(self.c, self.ws)
            if pid not in excluded and pid != DEFAULT_REVIEWER_ID
        ]
        if not candidates:
            return None

        src_host = ((hbs.get(prefer_same_host_as or "") or {}).get("host_name") or "").strip().lower()
        online_cands: list[tuple[int, int, int, str]] = []
        offline_cands: list[str] = []
        for pid in candidates:
            hb = hbs.get(pid) or {}
            caps = hb.get("capabilities") or {}
            if caps.get("review_only"):
                continue
            if hb.get("online"):
                same_host = 0 if (src_host and (hb.get("host_name") or "").strip().lower() == src_host) else 1
                not_agy = 0 if (pid == "agy" or pid.endswith("-agy")) else 1
                is_idle = 0 if (hb.get("runner_status") == "idle") else 1
                online_cands.append((same_host, not_agy, is_idle, pid))
            else:
                offline_cands.append(pid)
        if online_cands:
            online_cands.sort()
            return online_cands[0][3]
        # For unavailable-executor fallback, prefer only online executors unless caller only passed exclude_principal
        if exclude_principals is None and offline_cands:
            return offline_cands[0]
        return None

    def _evaluate_auto_continue(
        self,
        task,
        job,
        op: dict,
        text: str,
        event_id: str | None,
        evidence: str,
    ) -> dict[str, Any]:
        """Evaluate ADR-0007 wrap_up -> workbench.continue auto-continuation and dual circuit breakers."""
        from .policy import load_workspace_policy

        norm_stop = normalize_continue_stop_reason(op.get("stop_reason"))
        if not norm_stop:
            return {"status": "skipped", "reason": "ineligible_stop_reason"}

        task_id = task["id"]
        job_id = job["id"]
        # Mark the gracefully wrapped-up Run complete and return task to READY
        self.c.execute(
            "UPDATE wake_events SET status='completed', lease_until=NULL, updated_at=? WHERE workspace_id=? AND id=?",
            (self.now, self.ws, job_id),
        )
        if task["state"] == "DOING":
            self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?", (self.ws, task_id))
            self.event(
                task_id, "state_changed",
                {"reason": f"本棒因 {norm_stop} 优雅收尾", "source_ref": job_id},
                evidence, before={"state": "DOING"}, after={"state": "READY"},
            )

        ws_policy = load_workspace_policy(self.c, self.ws)
        lp = ws_policy.loop_policy
        if not lp.auto_continue_enabled:
            return {"status": "disabled", "reason": "auto_continue_disabled", "stop_reason": norm_stop}

        # Rule 1: latest_checkpoint.next_action must be non-empty AND blockers must be empty
        chk = self.c.execute(
            """SELECT id, repo_ref, completed_steps_json, next_action, blockers_json
               FROM work_checkpoints WHERE workspace_id=? AND task_id=?
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (self.ws, task_id),
        ).fetchone()
        next_action = (chk["next_action"] or "").strip() if chk else ""
        blockers: list[str] = []
        if chk:
            try:
                raw_blk = json.loads(chk["blockers_json"] or "[]")
                if isinstance(raw_blk, list):
                    blockers = [str(b).strip() for b in raw_blk if str(b).strip()]
            except ValueError:
                blockers = []
        if not next_action:
            return {"status": "skipped", "reason": "missing_checkpoint_next_action", "stop_reason": norm_stop}
        if blockers:
            return {
                "status": "skipped",
                "reason": "has_blockers",
                "blockers": blockers,
                "stop_reason": norm_stop,
            }

        # Rule 2: Progress fingerprint comparison
        raw_fp = op.get("progress_fingerprint")
        if isinstance(raw_fp, str) and raw_fp.strip():
            fp = raw_fp.strip()[:128]
        elif any(op.get(k) is not None for k in ("git_head", "changed_files_digest", "error_signature")):
            fp = compute_progress_fingerprint(
                str(op.get("git_head") or ""),
                str(op.get("changed_files_digest") or ""),
                str(op.get("error_signature") or ""),
            )
        else:
            fp = compute_progress_fingerprint(
                str(chk["repo_ref"] or ""),
                str(chk["completed_steps_json"] or ""),
                str(op.get("error_summary") or ""),
            )

        prev_fp = (task["last_progress_fingerprint"] or "").strip()
        cur_stuck = int(task["stuck_repeat_count"] or 0)
        new_stuck = (cur_stuck + 1) if (prev_fp and fp == prev_fp) else 0
        cur_count = int(task["auto_continue_count"] or 0)
        loop_started_at = task["loop_started_at"] or self.now
        try:
            now_dt = datetime.fromisoformat(self.now[:-1] + "+00:00")
            start_dt = datetime.fromisoformat(loop_started_at[:-1] + "+00:00")
            elapsed_s = max(0, int((now_dt - start_dt).total_seconds()))
        except ValueError:
            elapsed_s = 0

        # Rule 3: Dual circuit breakers (budget breaker + zero-progress breaker with optional single fallback)
        halt_reason: str | None = None
        fallback_target: str | None = None
        if cur_count >= lp.max_auto_continues:
            halt_reason = "max_auto_continues"
        elif elapsed_s >= lp.max_task_elapsed_seconds:
            halt_reason = "max_task_elapsed_seconds"
        elif new_stuck >= lp.max_stuck_repeats:
            already_switched = self.c.execute(
                """SELECT 1 FROM task_events
                   WHERE workspace_id=? AND task_id=? AND kind='loop_fallback_switched' AND occurred_at>=?
                   LIMIT 1""",
                (self.ws, task_id, loop_started_at),
            ).fetchone() is not None
            if lp.fallback_executor_on_stuck and not already_switched:
                fallback_target = self._pick_fallback_coding_executor(exclude_principal=self.actor.principal_id)
            if fallback_target:
                resp = self.c.execute(
                    "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                    (self.ws, task_id),
                ).fetchone()
                if resp is not None:
                    self.c.execute(
                        """UPDATE task_responsibilities
                           SET current_executor_id=?, version=version+1, updated_by_principal_id=?, updated_at=?
                           WHERE workspace_id=? AND task_id=?""",
                        (fallback_target, self.actor.principal_id, self.now, self.ws, task_id),
                    )
                    profile = self.s._profile(self.c, self.ws, resp["profile_id"]) if resp["profile_id"] else None
                    self._responsibility_event(
                        task_id, "delegated",
                        {"reason": f"连续 {new_stuck} 棒无进展，自动切换备选执行器 {fallback_target} 试跑 1 棒",
                         "source_ref": job_id},
                        resp, fallback_target, resp["autonomy_level"], profile,
                    )
                    self.event(
                        task_id, "loop_fallback_switched",
                        {"reason": f"零进展切换备选执行器：{self.actor.principal_id} -> {fallback_target}",
                         "source_ref": job_id},
                        evidence,
                        before={"executor_id": self.actor.principal_id},
                        after={"from_executor_id": self.actor.principal_id, "to_executor_id": fallback_target,
                               "stuck_repeat_count": new_stuck, "progress_fingerprint": fp},
                    )
                else:
                    fallback_target = None
                    halt_reason = "stuck_no_progress"
            else:
                halt_reason = "stuck_no_progress"

        if halt_reason:
            self.c.execute(
                """UPDATE tasks
                   SET stuck_repeat_count=?, last_progress_fingerprint=?, loop_started_at=?
                   WHERE workspace_id=? AND id=?""",
                (new_stuck, fp, loop_started_at, self.ws, task_id),
            )
            halt_after = {
                "halt_reason": halt_reason,
                "stop_reason": norm_stop,
                "auto_continue_count": cur_count,
                "max_auto_continues": lp.max_auto_continues,
                "stuck_repeat_count": new_stuck,
                "max_stuck_repeats": lp.max_stuck_repeats,
                "elapsed_seconds": elapsed_s,
                "max_task_elapsed_seconds": lp.max_task_elapsed_seconds,
                "progress_fingerprint": fp,
                "next_action": next_action[:400],
            }
            halt_ev_id = self.event(
                task_id, "loop_halted",
                {"reason": f"自 Loop 触发熔断：{halt_reason}", "source_ref": job_id},
                evidence, after=halt_after,
            )
            breaker_desc = {
                "max_auto_continues": f"预算熔断（连续自动续棒已达上限 {cur_count}/{lp.max_auto_continues}）",
                "max_task_elapsed_seconds": f"预算熔断（累计运行已达上限 {elapsed_s}s/{lp.max_task_elapsed_seconds}s）",
                "stuck_no_progress": f"零进展熔断（连续 {new_stuck}/{lp.max_stuck_repeats} 棒进度指纹无变化）",
            }.get(halt_reason, halt_reason)
            snippet = (text or latest_done_summary(task["done_summary"])).strip().replace("\n", " ")[:240]
            msg = (
                f"🛑 自 Loop 熔断升级（需老板介入）\n"
                f"任务：{task['title']}（{task_id}）\n"
                f"原因：{breaker_desc}\n"
                f"累计：续棒 {cur_count}/{lp.max_auto_continues} 次 · 耗时 {elapsed_s}s\n"
                f"最后进度：{snippet or '（无）'}\n"
                f"当前卡点/下一步：{next_action[:200]}\n"
                f"建议：核对日志后调整指令或手动返工继续。"
            )
            self._enqueue_owner_notice(
                task_id, msg, dedupe_key=f"loop-halt:{job_id}", kind="loop_halted",
                extra={"assignment_id": job_id, "halt_reason": halt_reason,
                       "auto_continue_count": cur_count, "stuck_repeat_count": new_stuck},
            )
            return {
                "status": "halted",
                "halt_reason": halt_reason,
                "stop_reason": norm_stop,
                "auto_continue_count": cur_count,
                "stuck_repeat_count": new_stuck,
                "elapsed_seconds": elapsed_s,
                "progress_fingerprint": fp,
                "event_id": halt_ev_id,
            }

        # Rule 4: Schedule next baton with cooldown
        new_count = cur_count + 1
        available_at = (
            datetime.fromisoformat(self.now[:-1]) + timedelta(seconds=lp.continue_cooldown_seconds)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.c.execute(
            """UPDATE tasks
               SET auto_continue_count=?, stuck_repeat_count=?, last_progress_fingerprint=?, loop_started_at=?
               WHERE workspace_id=? AND id=?""",
            (new_count, new_stuck, fp, loop_started_at, self.ws, task_id),
        )
        trigger_ev_id = event_id or job_id
        next_wake_id = self._notify_executor(
            task_id,
            trigger_ev_id,
            "agent_handoff",
            origin="workbench.continue",
            available_at=available_at,
            cross_device_handoff=bool(fallback_target),
        )
        sched_ev_id = self.event(
            task_id, "auto_continue_scheduled",
            {"reason": f"因 {norm_stop} 自动续棒第 {new_count}/{lp.max_auto_continues} 棒",
             "source_ref": job_id},
            evidence,
            after={
                "wake_event_id": next_wake_id,
                "stop_reason": norm_stop,
                "auto_continue_count": new_count,
                "max_auto_continues": lp.max_auto_continues,
                "stuck_repeat_count": new_stuck,
                "available_at": available_at,
                "progress_fingerprint": fp,
                "fallback_switched_to": fallback_target,
            },
        )
        return {
            "status": "scheduled",
            "wake_event_id": next_wake_id,
            "stop_reason": norm_stop,
            "auto_continue_count": new_count,
            "stuck_repeat_count": new_stuck,
            "available_at": available_at,
            "progress_fingerprint": fp,
            "fallback_switched_to": fallback_target,
            "event_id": sched_ev_id,
        }

    def _is_standing_card(self, task_id: str) -> bool:
        if self.c.execute("SELECT 1 FROM coding_device_clients WHERE workspace_id=? AND card_id=?",
                          (self.ws, task_id)).fetchone():
            return True
        row = self.c.execute("SELECT title FROM tasks WHERE workspace_id=? AND id=?", (self.ws, task_id)).fetchone()
        return bool(row and str(row["title"]).endswith(" 开发进度"))

    def _enqueue_owner_notice(self, task_id: str, text: str, *, dedupe_key: str, kind: str = "notice",
                              attachments: list[dict] | None = None,
                              extra: dict | None = None) -> None:
        """Attachments: [{'kind': 'photo'|'document', 'bytes_b64': '...', 'name': 'optional-filename'}].
        The dispatcher picks the carrier verb (sendPhoto/sendDocument) from kind and streams bytes as multipart;
        `text` becomes the caption. If upload fails, the dispatcher falls back to a plain sendMessage."""
        payload: dict = {"kind": kind, "text": text, "task_id": task_id}
        if extra:
            payload.update({k: v for k, v in extra.items() if v is not None})
        if attachments:
            valid = [a for a in attachments if a.get("bytes_b64") or a.get("path")]
            if valid:
                payload["attachments"] = valid
        self.c.execute(
            """INSERT OR IGNORE INTO delivery_outbox(id,workspace_id,task_id,recipient_principal_id,channel,payload_json,
                 dedupe_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (self.s._new_id("dlv-out"), self.ws, task_id, self.owner_id, "telegram",
             _dumps(payload), dedupe_key, self.now, self.now))

    def _has_active_agent_executor(self, task_id: str, *, include_paused: bool = False) -> str | None:
        statuses = "('active','paused')" if include_paused else "('active')"
        row = self.c.execute(
            f"""SELECT r.current_executor_id FROM task_responsibilities r
                LEFT JOIN executor_bindings b ON b.workspace_id=r.workspace_id AND b.principal_id=r.current_executor_id
                JOIN memberships m ON m.workspace_id=r.workspace_id AND m.principal_id=r.current_executor_id
                JOIN principals p ON p.id=r.current_executor_id
                JOIN tasks t ON t.workspace_id=r.workspace_id AND t.id=r.task_id
                WHERE r.workspace_id=? AND r.task_id=? AND r.status IN {statuses}
                  AND (b.principal_id IS NOT NULL OR r.current_executor_id LIKE 'pool:%')
                  AND r.autonomy_level!='human_executes' AND m.active=1 AND p.active=1 AND p.kind='agent'
                  AND t.state NOT IN ('DONE','CANCELLED')""",
            (self.ws, task_id)).fetchone()
        return row["current_executor_id"] if row else None

    def _pause_task_responsibility_for_owner_todo(self, task_id: str, reason: str) -> None:
        """Pause active agent responsibility after a milestone hand-in so the task surfaces in
        `next_for_owner` (Web/App/Widgets/Band) while preserving the bound executor for rework/resume."""
        if self._is_standing_card(task_id):
            return
        resp = self.c.execute(
            "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
            (self.ws, task_id),
        ).fetchone()
        if resp is None:
            return
        self.c.execute(
            """UPDATE task_responsibilities
               SET status='paused', version=version+1, updated_by_principal_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='active'""",
            (self.actor.principal_id, self.now, self.ws, task_id),
        )
        self.c.execute(
            """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,to_actor_id,
                 from_autonomy_level,to_autonomy_level,profile_id,profile_version,actor_id,reason,occurred_at,recorded_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.s._new_id("resp"), self.ws, task_id, "human_takeover",
             resp["current_executor_id"], self.owner_id,
             resp["autonomy_level"], resp["autonomy_level"],
             resp["profile_id"], resp["profile_version"],
             self.actor.principal_id, reason[:400], self.now, self.now),
        )

    def _reactivate_paused_executor(self, task_id: str) -> str | None:
        """Reactivate a paused agent responsibility when rework or explicit resume wakes it."""
        resp = self.c.execute(
            "SELECT current_executor_id, autonomy_level, profile_id, profile_version FROM task_responsibilities "
            "WHERE workspace_id=? AND task_id=? AND status='paused'",
            (self.ws, task_id),
        ).fetchone()
        if resp is None:
            return None
        self.c.execute(
            """UPDATE task_responsibilities
               SET status='active', version=version+1, updated_by_principal_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='paused'""",
            (self.actor.principal_id, self.now, self.ws, task_id),
        )
        self.c.execute(
            """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,to_actor_id,
                 from_autonomy_level,to_autonomy_level,profile_id,profile_version,actor_id,reason,occurred_at,recorded_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.s._new_id("resp"), self.ws, task_id, "agent_resumed",
             self.owner_id, resp["current_executor_id"],
             resp["autonomy_level"], resp["autonomy_level"],
             resp["profile_id"], resp["profile_version"],
             self.actor.principal_id, "重新激活执行器处理返工或下一阶段", self.now, self.now),
        )
        return resp["current_executor_id"]

    def op_executor_ask_human(self, op: dict, evidence: str) -> dict:
        """Pause an agent Run to ask the owner (or task requester) for input/decision; auto-resumes on reply."""
        from .executors import assignment
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        if self._is_standing_card(job["task_id"]):
            raise InvalidOperation("cannot ask_human on a standing progress card")
        task = self.task({"task_id": job["task_id"], "expected_version": job["version"]})
        question = _text(op.get("question") or op.get("title"), "question", required=True)
        details = _text(op.get("details"), "details")
        kind = op.get("request_kind") or "decision"
        if kind not in ("input", "decision", "review", "execution", "exception"):
            raise InvalidOperation("unsupported request_kind", field="request_kind")
        urgency = op.get("urgency") or "notify"
        if urgency not in ("batch", "notify", "interrupt"):
            raise InvalidOperation("urgency must be batch, notify or interrupt", field="urgency")
        target = (op.get("target") or "owner").strip().lower()
        assignee = self.owner_id
        if target == "requester" and task["requester_id"]:
            chk_human = self.c.execute(
                """SELECT 1 FROM memberships m JOIN principals p ON p.id=m.principal_id
                   WHERE m.workspace_id=? AND m.principal_id=? AND m.active=1 AND p.active=1 AND p.kind='human'""",
                (self.ws, task["requester_id"])).fetchone()
            if chk_human:
                assignee = task["requester_id"]
        next_action = _text(op.get("next_action"), "next_action") or f"等待人类答复后继续：{question}"
        blockers = list(op.get("blockers") or [])
        if f"等待人类答复：{question}" not in blockers:
            blockers.append(f"等待人类答复：{question}")
        self.op_save_checkpoint({
            "task_id": task["id"],
            "next_action": next_action,
            "completed_steps": op.get("completed_steps") or [],
            "unverified": op.get("unverified") or [],
            "blockers": blockers,
            "artifact_refs": op.get("artifact_refs") or [],
            "repo_ref": op.get("repo_ref"),
            "source_ref": job["id"],
        }, evidence)
        dep_res = self.op_add_dependency({
            "task_id": task["id"],
            "kind": "external_response",
            "awaited_outcome": question[:400],
            "responsible_principal_id": assignee,
            "reason": f"Agent 挂起等待答复：{question}",
            "source_ref": job["id"],
        }, evidence)
        dep_id = dep_res["dependency_id"]
        attachments = _normalize_attachments(op.get("attachments"), allow_paths=False)
        req_id = self.s._new_id("hum")
        req_payload = {
            "kind": "agent_question",
            "ask": details or question,
            "dependency_id": dep_id,
            "resume_assignment_id": job["id"],
            "resume_executor_id": self.actor.principal_id,
        }
        if attachments:
            # Keep only lightweight metadata in human_action_requests so overview() never pulls base64 blobs;
            # inline bytes_b64 live solely in delivery_outbox for Telegram + on-demand Web preview.
            req_payload["attachment_count"] = len(attachments)
        self.c.execute(
            """INSERT INTO human_action_requests(id,workspace_id,task_id,requested_by_principal_id,
                 assignee_principal_id,request_kind,title,request_json,due_at,urgency,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (req_id, self.ws, task["id"], self.actor.principal_id, assignee, kind,
             question[:200], _dumps(req_payload), _opt_utc(op.get("due_at"), "due_at"), urgency, self.now, self.now))
        who_row = self.c.execute("SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)).fetchone()
        who_name = who_row["display_name"] if who_row else self.actor.principal_id
        msg = f"[待答复] {who_name} 需要你答复\n任务：{task['title']}\n问题：{question}"
        if details:
            msg += f"\n详情：{details}"
        if assignee == self.owner_id:
            msg += "\n操作：点下方「回复这条」或直接「回复」本条消息即可（回复后自动唤醒继续）。"
        self.announce(task["id"], assignee, urgency, question[:200], req_id, text=msg,
                      attachments=attachments, assignment_id=job["id"])
        self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?", (next_action, self.ws, task["id"]))
        if task["state"] != "WAITING":
            self.c.execute("UPDATE tasks SET state='WAITING' WHERE workspace_id=? AND id=?", (self.ws, task["id"]))
            self.event(task["id"], "state_changed", {"reason": f"等待人类答复：{question}", "source_ref": job["id"]},
                       evidence, before={"state": task["state"]}, after={"state": "WAITING"})
        self.c.execute("UPDATE wake_events SET status='deferred', deferred_ref=?, lease_until=NULL, updated_at=? WHERE workspace_id=? AND id=?",
                       (req_id, self.now, self.ws, job["id"]))
        ev_id = self.event(task["id"], "human_action_requested", {"reason": question, "source_ref": job["id"]}, evidence,
                           after={"human_action_id": req_id, "assignee": assignee, "kind": kind, "urgency": urgency})
        return {"task_id": task["id"], "assignment_id": job["id"], "human_action_id": req_id,
                "dependency_id": dep_id, "status": "deferred", "event_id": ev_id,
                "executor_id": self.actor.principal_id}

    def _render_proposed_ops(self, details: Any) -> str:
        """Show the owner what an apply_ops approval would really change, not only the Agent's summary.
        Every operation is checked and rendered with its arguments: what the owner reads is what may run."""
        ops = details.get("operations") if isinstance(details, dict) else None
        if not isinstance(ops, list) or not 1 <= len(ops) <= self.MAX_PROPOSED_OPS:
            raise InvalidOperation(f"workbench.apply_ops needs 1 to {self.MAX_PROPOSED_OPS} action_details.operations",
                                   field="action_details")

        def short(value: Any, n: int = 60) -> str:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
            text = " ".join(text.split())
            return text if len(text) <= n else text[:n] + "…"

        def title_of(task_id: Any) -> str:
            row = self.c.execute("SELECT title FROM tasks WHERE workspace_id=? AND id=?",
                                 (self.ws, task_id)).fetchone() if isinstance(task_id, str) else None
            return f"「{row['title'][:30]}」" if row else str(task_id or "")

        lines = []
        for index, inner in enumerate(ops, 1):
            if not isinstance(inner, dict):
                raise InvalidOperation("operations must be objects", field="action_details")
            name = inner.get("op")
            if name not in self.PROPOSABLE_OPS or "waive_acceptance" in inner:
                raise InvalidOperation(f"operation {name!r} cannot be proposed", field="action_details")
            extras = {k: v for k, v in inner.items()
                      if k not in ("op", "task_id", "expected_version", "reason", "evidence_type", "source_ref")}
            arg_parts = []
            for k, v in sorted(extras.items()):
                if isinstance(v, dict) and v:
                    for fk, fv in sorted(v.items()):
                        arg_parts.append(f"{k}.{fk}={short(fv)}")
                else:
                    arg_parts.append(f"{k}={short(v)}")
            args = " ".join(arg_parts)
            why = f"（{short(inner['reason'], 40)}）" if inner.get("reason") else ""
            lines.append(f"{index}. {name} {title_of(inner.get('task_id'))} {args}{why}".replace("  ", " ").rstrip())
        return "\n将执行（共 " + str(len(ops)) + " 条）：\n" + "\n".join(lines)

    def op_executor_request_approval(self, op: dict, evidence: str) -> dict:
        """Pause an agent Run for explicit owner approval on a high-risk action; auto-resumes on decision."""
        from .approvals import fingerprint
        from .executors import assignment
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        if self._is_standing_card(job["task_id"]):
            raise InvalidOperation("cannot request_approval on a standing progress card")
        task = self.task({"task_id": job["task_id"], "expected_version": job["version"]})
        summary = _text(op.get("summary"), "summary", required=True)
        tool_name = _text(op.get("tool_name"), "tool_name") or "agent_action"
        action_details = op.get("action_details")
        # Validate and render a proposed batch before anything else is written.
        ops_text = self._render_proposed_ops(action_details) if tool_name == self.APPLY_OPS_TOOL else ""
        expires_hours = op.get("expires_hours", 24)
        if type(expires_hours) is not int or not 1 <= expires_hours <= 168:
            raise InvalidOperation("expires_hours must be an integer 1..168", field="expires_hours")
        expires_at = (datetime.fromisoformat(self.now[:-1]) + timedelta(hours=expires_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        next_action = _text(op.get("next_action"), "next_action") or f"审批通过后继续：{summary}"
        blockers = list(op.get("blockers") or [])
        if f"等待审批：{summary}" not in blockers:
            blockers.append(f"等待审批：{summary}")
        self.op_save_checkpoint({
            "task_id": task["id"],
            "next_action": next_action,
            "completed_steps": op.get("completed_steps") or [],
            "unverified": op.get("unverified") or [],
            "blockers": blockers,
            "artifact_refs": op.get("artifact_refs") or [],
            "repo_ref": op.get("repo_ref"),
            "source_ref": job["id"],
        }, evidence)
        dep_res = self.op_add_dependency({
            "task_id": task["id"],
            "kind": "permission",
            "awaited_outcome": f"审批：{summary}"[:400],
            "responsible_principal_id": self.owner_id,
            "reason": f"等待审批：{summary}",
            "source_ref": job["id"],
        }, evidence)
        dep_id = dep_res["dependency_id"]
        approval_id = self.s._new_id("apr")
        deferred_ref = f"executor:{self.actor.principal_id}:{job['id']}:{dep_id}"
        self.c.execute(
            """INSERT INTO approval_requests(id,workspace_id,wake_event_id,task_id,requested_by,approver_id,
                 request_summary,host_deferred_ref,created_at,tool_name,action_fingerprint,expires_at,details_text)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (approval_id, self.ws, job["id"], task["id"], self.actor.principal_id, self.owner_id,
             summary[:400], deferred_ref, self.now, tool_name[:120],
             fingerprint(tool_name, action_details if action_details is not None else summary), expires_at,
             ops_text.strip() or None))
        who_row = self.c.execute("SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)).fetchone()
        who_name = who_row["display_name"] if who_row else self.actor.principal_id
        self._enqueue_owner_notice(
            task["id"],
            f"[待审批] 批准/拒绝后自动唤醒 {who_name}\n任务：{task['title']}\n申请：{summary}{ops_text}",
            dedupe_key=f"approval:{approval_id}", kind="approval_request",
            extra={"approval_id": approval_id, "assignment_id": job["id"]})
        self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?", (next_action, self.ws, task["id"]))
        if task["state"] != "WAITING":
            self.c.execute("UPDATE tasks SET state='WAITING' WHERE workspace_id=? AND id=?", (self.ws, task["id"]))
            self.event(task["id"], "state_changed", {"reason": f"挂起等待审批：{summary}", "source_ref": job["id"]},
                       evidence, before={"state": task["state"]}, after={"state": "WAITING"})
        self.c.execute("UPDATE wake_events SET status='deferred', deferred_ref=?, lease_until=NULL, updated_at=? WHERE workspace_id=? AND id=?",
                       (approval_id, self.now, self.ws, job["id"]))
        ev_id = self.event(task["id"], "approval_requested", {"reason": summary, "source_ref": job["id"]}, evidence,
                           after={"approval_id": approval_id, "tool_name": tool_name, "summary": summary})
        return {"task_id": task["id"], "assignment_id": job["id"], "approval_id": approval_id,
                "dependency_id": dep_id, "expires_at": expires_at, "status": "deferred",
                "event_id": ev_id, "executor_id": self.actor.principal_id}

    # What an Agent may change in WorkBench data once the owner has approved the exact batch. Accepting
    # deliverables, waiving acceptance, delegation and responsibility stay with people.
    PROPOSABLE_OPS = frozenset({"create_task", "patch_task", "transition", "append_progress", "link_inbox",
                                "add_dependency", "resolve_dependency", "register_deliverable",
                                "update_deliverable_brief"})
    MAX_PROPOSED_OPS = 40
    APPLY_OPS_TOOL = "workbench.apply_ops"

    def op_executor_apply_approved_ops(self, op: dict, evidence: str) -> dict:
        """Run a batch of WorkBench changes an Agent proposed with request_approval(tool_name=
        'workbench.apply_ops', action_details={'operations': [...]}) and the owner approved. The ops run as
        the Agent itself (never as the owner); the approval is their evidence and is consumed once."""
        from .approvals import fingerprint
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        if self.approval_ref is not None:
            raise InvalidOperation("approved batches cannot nest")
        approval_id = _text(op.get("approval_id"), "approval_id", required=True)
        operations = op.get("operations")
        if not isinstance(operations, list) or not 1 <= len(operations) <= self.MAX_PROPOSED_OPS or not all(
                isinstance(o, dict) for o in operations):
            raise InvalidOperation(f"operations must be 1 to {self.MAX_PROPOSED_OPS} objects", field="operations")
        row = self.c.execute(
            """SELECT * FROM approval_requests WHERE workspace_id=? AND id=? AND requested_by=?""",
            (self.ws, approval_id, self.actor.principal_id)).fetchone()
        if row is None:
            raise NotFound("approval not found")
        if row["tool_name"] != self.APPLY_OPS_TOOL:
            raise InvalidOperation(f"approval is not for {self.APPLY_OPS_TOOL}", field="approval_id")
        if row["status"] != "approved":
            raise Forbidden(f"approval is {row['status']}, not approved")
        if row["consumed_at"] is not None:
            raise Forbidden("approval was already used")
        if row["expires_at"] and row["expires_at"] <= self.now:
            raise Forbidden("approval has expired")
        if fingerprint(self.APPLY_OPS_TOOL, {"operations": operations}) != row["action_fingerprint"]:
            raise Forbidden("operations differ from what the owner approved")
        self.c.execute("UPDATE approval_requests SET consumed_at=? WHERE id=?", (self.now, approval_id))
        results = []
        self.approval_ref = approval_id
        try:
            for index, inner in enumerate(operations):
                name = inner.get("op")
                if name not in self.PROPOSABLE_OPS:
                    raise InvalidOperation(f"operation {name!r} cannot be applied from a proposal",
                                           field="operations", op_index=index)
                if "waive_acceptance" in inner:
                    raise Forbidden("waiving acceptance is the owner's decision", op_index=index)
                results.append(self.run(dict(inner, evidence_type="verified_tool", source_ref=approval_id,
                                             reason=_text(inner.get("reason"), "reason") or row["request_summary"])))
        finally:
            self.approval_ref = None
        if row["task_id"]:
            self.event(row["task_id"], "approved_ops_applied", {"reason": row["request_summary"],
                                                                "source_ref": approval_id}, "verified_tool",
                       after={"approval_id": approval_id, "count": len(results),
                              "ops": [r.get("op") for r in results]})
        return {"approval_id": approval_id, "results": results, "executor_id": self.actor.principal_id}

    def _dispatch_deliverable_review(self, task, deliverable_id: str, revision: int, reviewer_id: str,
                                     executor_model: str | None, source_ref: str, evidence: str, *,
                                     auto: bool, target_pool: str | None = None) -> dict:
        from .executors import POOL_REVIEW
        from .reviews import select_review_model, workspace_review_policy
        rp = workspace_review_policy(self.c, self.ws)
        eff_pool = target_pool or (POOL_REVIEW if reviewer_id == POOL_REVIEW else None)
        self.c.execute(
            """UPDATE wake_events SET status='completed', host_run_ref='superseded', lease_until=NULL, updated_at=?
               WHERE workspace_id=? AND origin='workbench.review' AND deferred_ref=?
                 AND status IN ('pending','leased','unknown')""",
            (self.now, self.ws, deliverable_id))
        self.c.execute(
            """UPDATE deliverables SET review_status='in_review', review_executor_id=?, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (reviewer_id, self.now, self.ws, deliverable_id))
        wake_id = self.s._new_id("wake")
        self.c.execute(
            """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,
                 deferred_ref,target_pool,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?)""",
            (wake_id, self.ws, task["id"], "workbench.review", f"{deliverable_id}:v{revision}:{wake_id[-8:]}",
             "agent_handoff", source_ref, deliverable_id, eff_pool, self.now, self.now))
        rec_model = select_review_model(executor_model, policy=rp)
        budget = rp.review_budget.to_dict()
        ev_id = self.event(
            task["id"], "deliverable_review_requested",
            {"reason": f"{'自动' if auto else '主人'}指派 {reviewer_id} 审核交付物 (v{revision})", "source_ref": source_ref},
            evidence,
            after={"deliverable_id": deliverable_id, "revision": revision, "reviewer_id": reviewer_id,
                   "target_pool": eff_pool, "executor_model": executor_model, "recommended_model": rec_model,
                   "auto": auto, "review_budget": budget, "wake_event_id": wake_id})
        out = {"review_status": "in_review", "reviewer_id": reviewer_id, "recommended_model": rec_model,
               "review_budget": budget, "review_wake_event_id": wake_id, "review_event_id": ev_id}
        if eff_pool:
            out["target_pool"] = eff_pool
        return out

    def op_request_deliverable_review(self, op: dict, evidence: str) -> dict:
        """Owner manually triggers an independent Agent review on any SUBMITTED/ACKNOWLEDGED deliverable."""
        from .reviews import deliverable_submitter, pick_reviewer
        self.owner_only("request deliverable review", op)
        did = self.ref(op.get("deliverable_id"))
        row = self.c.execute("SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        task = self.task(dict(op, task_id=row["task_id"]))
        if row["status"] not in ("SUBMITTED", "ACKNOWLEDGED"):
            raise InvalidOperation(f"cannot request review while deliverable is {row['status']}", field="deliverable_id")
        submitter = deliverable_submitter(self.c, self.ws, did, task["id"])
        reviewer_id = pick_reviewer(self.c, self.ws, exclude_principal=submitter,
                                    preferred=op.get("reviewer_id"))
        if reviewer_id is None:
            raise InvalidOperation("还没有注册可用的独立审核 Agent（请先 register-executor reviewer）", field="reviewer_id")
        res = self._dispatch_deliverable_review(
            task, did, row["revision"], reviewer_id, row["executor_model"],
            op.get("source_ref") or f"owner-review:{did}", evidence, auto=False)
        return {"task_id": task["id"], "deliverable_id": did, **res}

    def op_update_deliverable_brief(self, op: dict, evidence: str) -> dict:
        """Update the 4-item owner-facing boss brief on a deliverable (and sync latest review if present)."""
        if self.role not in WRITE_ROLES:
            raise Forbidden("only owner or editor may update deliverable brief")
        did = self.ref(op.get("deliverable_id"))
        row = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        boss_why = _text(op.get("boss_why"), "boss_why")[:180]
        boss_what = _text(op.get("boss_what"), "boss_what")[:260]
        boss_blocker = _text(op.get("boss_blocker"), "boss_blocker")[:220]
        boss_verify = _text(op.get("boss_verify"), "boss_verify")[:260]
        self.c.execute(
            """UPDATE deliverables
               SET boss_why=?, boss_what=?, boss_blocker=?, boss_verify=?,
                   boss_summary=?, verify_hint=?, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (boss_why, boss_what, boss_blocker, boss_verify,
             boss_what[:160], boss_verify[:160], self.now, self.ws, did),
        )
        latest_rev = self.c.execute(
            """SELECT id FROM deliverable_reviews
               WHERE workspace_id=? AND deliverable_id=?
               ORDER BY deliverable_revision DESC, created_at DESC, rowid DESC LIMIT 1""",
            (self.ws, did),
        ).fetchone()
        if latest_rev is not None:
            self.c.execute(
                """UPDATE deliverable_reviews
                   SET boss_why=?, boss_what=?, boss_blocker=?, boss_verify=?
                   WHERE workspace_id=? AND id=?""",
                (boss_why, boss_what, boss_blocker, boss_verify, self.ws, latest_rev["id"]),
            )
        ev_id = self.event(
            row["task_id"], "deliverable_brief_updated",
            {"reason": _text(op.get("reason"), "reason") or f"更新交付物简报：{row['title']}",
             "source_ref": op.get("source_ref") or f"brief:{did}"},
            evidence,
            after={"deliverable_id": did, "boss_why": boss_why, "boss_what": boss_what,
                   "boss_blocker": boss_blocker, "boss_verify": boss_verify},
        )
        return {"deliverable_id": did, "task_id": row["task_id"], "event_id": ev_id}

    def op_executor_submit_deliverable(self, op: dict, evidence: str) -> dict:
        """Register or revise a task deliverable directly as SUBMITTED and auto-dispatch review when configured."""
        from .executors import assignment
        from .reviews import DELIVERABLE_KINDS, pick_reviewer, workspace_review_policy
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        if self._is_standing_card(job["task_id"]):
            raise InvalidOperation(
                "cannot submit_deliverable on a standing progress card: "
                "禁止改用 delegate_task 绕过审单，请直接回报老板挂载正式业务单"
            )
        task = self.task({"task_id": job["task_id"], "expected_version": job["version"]})
        title = _strip_version_suffix(_text(op.get("title"), "title", required=True))[:200]
        artifact_ref = _text(op.get("artifact_ref"), "artifact_ref", required=True)[:400]
        summary = _text(op.get("summary"), "summary")
        boss_why = _text(op.get("boss_why"), "boss_why")[:180]
        boss_what = _text(op.get("boss_what"), "boss_what")[:260]
        boss_blocker = _text(op.get("boss_blocker"), "boss_blocker")[:220]
        boss_verify = _text(op.get("boss_verify"), "boss_verify")[:260]
        boss_summary = _text(op.get("boss_summary"), "boss_summary")[:160] or boss_what[:160]
        verify_hint = _text(op.get("verify_hint"), "verify_hint")[:160] or boss_verify[:160]
        if not boss_what and boss_summary:
            boss_what = boss_summary
        if not boss_verify and verify_hint:
            boss_verify = verify_hint
        kind = str(op.get("kind") or "general").strip().lower()
        if kind not in DELIVERABLE_KINDS:
            raise InvalidOperation(f"kind must be one of {', '.join(DELIVERABLE_KINDS)}", field="kind")
        raw_model = op.get("executor_model")
        executor_model = (str(raw_model).strip()[:120] or None) if raw_model is not None else None
        raw_slot = str(op.get("artifact_slot") or "").strip().lower()[:80]
        artifact_slot = re.sub(r"[^a-z0-9._:-]+", "-", raw_slot).strip("-") or None
        risk_tier = str(op.get("risk_tier") or "standard").strip().lower()
        if risk_tier not in ("low", "standard", "high"):
            raise InvalidOperation("risk_tier must be low, standard, or high", field="risk_tier")
        keep_open_specified = ("keep_open" in op) or ("milestone" in op)
        keep_open = 1 if bool(op.get("keep_open") or op.get("milestone")) else 0
        next_act_dlv = _text(op.get("next_action") or op.get("next_step"), "next_action")
        did = (op.get("deliverable_id") or "").strip() or None
        auto_revised = False
        if not did:
            # Coalesce same-slot (or exact same title+kind) open deliverable into a bumped revision
            # instead of spawning duplicate review cards on attach/re-submit.
            if artifact_slot:
                slot_row = self.c.execute(
                    """SELECT id FROM deliverables
                       WHERE workspace_id=? AND task_id=? AND artifact_slot=?
                         AND status NOT IN ('ACCEPTED','REJECTED')
                       ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
                    (self.ws, task["id"], artifact_slot),
                ).fetchone()
                if slot_row is not None:
                    did = slot_row["id"]
                    auto_revised = True
            if not did:
                same_row = self.c.execute(
                    """SELECT id FROM deliverables
                       WHERE workspace_id=? AND task_id=? AND title=? AND kind=?
                         AND status NOT IN ('ACCEPTED','REJECTED')
                       ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
                    (self.ws, task["id"], title, kind),
                ).fetchone()
                if same_row is not None:
                    did = same_row["id"]
                    auto_revised = True
        if did:
            existing = self.c.execute(
                "SELECT * FROM deliverables WHERE workspace_id=? AND id=? AND task_id=?",
                (self.ws, did, task["id"])).fetchone()
            if existing is None:
                raise NotFound("deliverable not found for this task")
            if existing["status"] == "ACCEPTED":
                raise InvalidOperation("deliverable is already ACCEPTED")
            revision = existing["revision"] + (1 if existing["status"] in ("REVIEW_REQUIRED", "REJECTED", "SUBMITTED") else 0)
            if "kind" not in op:
                kind = existing["kind"] or "general"
            if executor_model is None and "executor_model" not in op:
                executor_model = existing["executor_model"]
            if artifact_slot is None and "artifact_slot" not in op:
                artifact_slot = existing["artifact_slot"]
            if "risk_tier" not in op and existing["risk_tier"]:
                risk_tier = existing["risk_tier"]
            if not boss_why and "boss_why" not in op:
                boss_why = existing["boss_why"] or ""
            if not boss_what and "boss_what" not in op and "boss_summary" not in op:
                boss_what = existing["boss_what"] or existing["boss_summary"] or ""
            if not boss_blocker and "boss_blocker" not in op:
                boss_blocker = existing["boss_blocker"] or ""
            if not boss_verify and "boss_verify" not in op and "verify_hint" not in op:
                boss_verify = existing["boss_verify"] or existing["verify_hint"] or ""
            if not boss_summary and "boss_summary" not in op:
                boss_summary = boss_what[:160] or existing["boss_summary"] or ""
            if not verify_hint and "verify_hint" not in op:
                verify_hint = boss_verify[:160] or existing["verify_hint"] or ""
            if not keep_open_specified:
                keep_open = int(existing["keep_open"] or 0)
            self.c.execute(
                """UPDATE deliverables SET title=?, artifact_ref=?, revision=?, status='SUBMITTED',
                     kind=?, executor_model=?, artifact_slot=?, risk_tier=?, keep_open=?,
                     boss_summary=?, verify_hint=?,
                     boss_why=?, boss_what=?, boss_blocker=?, boss_verify=?,
                     review_status='none', review_executor_id=NULL,
                     submit_receipt_ref=?, submitted_at=?, version=version+1, updated_at=?
                   WHERE workspace_id=? AND id=?""",
                (title, artifact_ref, revision, kind, executor_model, artifact_slot, risk_tier, keep_open,
                 boss_summary, verify_hint, boss_why, boss_what, boss_blocker, boss_verify,
                 job["id"], self.now, self.now, self.ws, did))
            self._supersede_deliverable_reviews(deliverable_id=did, reset_status=False)
        else:
            did = self.s._new_id("dlv")
            revision = 1
            self.c.execute(
                """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,revision,status,
                     kind,executor_model,artifact_slot,risk_tier,keep_open,
                     boss_summary,verify_hint,boss_why,boss_what,boss_blocker,boss_verify,
                     review_status,review_executor_id,submit_receipt_ref,submitted_at,created_at,updated_at)
                   VALUES(?,?,?,?,?,1,'SUBMITTED',?,?,?,?,?,?,?,?,?,?,?,'none',NULL,?,?,?,?)""",
                (did, self.ws, task["id"], title, artifact_ref, kind, executor_model, artifact_slot, risk_tier, keep_open,
                 boss_summary, verify_hint, boss_why, boss_what, boss_blocker, boss_verify,
                 job["id"], self.now, self.now, self.now))
        if next_act_dlv:
            self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                           (next_act_dlv, self.ws, task["id"]))
            self.touched.setdefault(task["id"], task["version"])
        raw_wt_ev = op.get("worktree_evidence")
        wt_ev = raw_wt_ev if isinstance(raw_wt_ev, dict) else None
        if wt_ev is not None:
            raw_dirty = wt_ev.get("dirty_count")
            if isinstance(raw_dirty, (int, float)) and not isinstance(raw_dirty, bool) and int(raw_dirty) > 0:
                raise InvalidOperation(
                    f"工作树存在 {int(raw_dirty)} 个未提交的脏文件，请先清理或提交后再交单",
                    field="worktree_evidence",
                )
        attachments = _normalize_attachments(op.get("attachments"), allow_paths=False)
        ev_after = {"deliverable_id": did, "title": title, "artifact_ref": artifact_ref,
                    "revision": revision, "status": "SUBMITTED", "kind": kind, "keep_open": bool(keep_open)}
        if executor_model:
            ev_after["executor_model"] = executor_model
        if wt_ev is not None:
            git_ev = {
                k: wt_ev[k]
                for k in (
                    "repo_key", "branch_name", "base_sha", "head_sha",
                    "remote_pushed_sha", "dirty_count", "diff_summary", "test_exit_code",
                )
                if k in wt_ev and wt_ev[k] not in (None, "")
            }
            if git_ev:
                ev_after["git_evidence"] = git_ev
        if attachments:
            # Keep task_events.after_json lightweight so timeline() never loads base64 blobs.
            ev_after["attachment_count"] = len(attachments)
        from . import worktrees
        worktrees.mark_awaiting_review_conn(
            self.c, self.ws, task["id"], executor_id=self.actor.principal_id,
            evidence=wt_ev, now=self.now,
        )
        ev_id = self.event(task["id"], "deliverable_submitted",
                           {"reason": summary or f"提交交付物：{title} (v{revision})", "source_ref": job["id"]},
                           evidence, after=ev_after)
        if keep_open:
            if task["state"] in ("INBOX", "DOING", "WAITING"):
                prev_state = task["state"]
                self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                               (self.ws, task["id"]))
                self.event(task["id"], "state_changed",
                           {"reason": f"已提交阶段交付物：{title} (v{revision})，保留为待办继续推进", "source_ref": job["id"]},
                           evidence, before={"state": prev_state}, after={"state": "READY", "keep_open": True})
        elif task["state"] in ("INBOX", "READY"):
            prev_state = task["state"]
            self.c.execute("UPDATE tasks SET state='WAITING' WHERE workspace_id=? AND id=?",
                           (self.ws, task["id"]))
            self.event(task["id"], "state_changed",
                       {"reason": f"已提交交付物：{title} (v{revision})，待主人验收", "source_ref": job["id"]},
                       evidence, before={"state": prev_state}, after={"state": "WAITING"})
        rp = workspace_review_policy(self.c, self.ws)
        from .reviews import resolve_review_tier
        review_tier = resolve_review_tier(kind, risk_tier)
        review_dispatch = None
        review_degraded = False
        review_degrade_reason = ""
        if rp.enabled and kind in rp.auto_review_kinds:
            from .executors import POOL_REVIEW
            pool_review_cands = rp.project_device_priorities.get(POOL_REVIEW)
            prio_reviewers = pool_review_cands or rp.project_device_priorities.get("__reviewer__")
            reviewer_id = pick_reviewer(
                self.c, self.ws, exclude_principal=self.actor.principal_id,
                priority_candidates=prio_reviewers,
                now=self.now,
            )
            if reviewer_id:
                eff_reviewer = POOL_REVIEW if pool_review_cands else reviewer_id
                review_dispatch = self._dispatch_deliverable_review(
                    task, did, revision, eff_reviewer, executor_model, job["id"], evidence,
                    auto=True, target_pool=(POOL_REVIEW if pool_review_cands else None),
                )
            else:
                review_degraded = True
                review_degrade_reason = "无可用独立审核节点，已自动降级为待老板直接拍板或稍后重派"
                if risk_tier == "high":
                    self.c.execute(
                        "UPDATE deliverables SET acceptance_bucket='p0_pinned', updated_at=? WHERE workspace_id=? AND id=?",
                        (self.now, self.ws, did),
                    )
        # When Auto-Reviewer is actively reviewing and quiet_rework is on, hold owner notification
        # until compliance verdict (passed / conditional / escalated) so the owner is only paged once.
        wt_latest = worktrees.latest_task_worktree(self.c, self.ws, task["id"])
        wt_extra = (
            {
                "worktree_branch": wt_latest["branch_name"],
                "worktree_host": wt_latest["host_id"],
                "worktree_diff": wt_latest["diff_summary"],
            }
            if wt_latest and wt_latest["state"] in ("active", "awaiting_review", "conflict")
            else {}
        )
        if not (review_dispatch and rp.quiet_rework):
            who_row = self.c.execute("SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)).fetchone()
            who_name = who_row["display_name"] if who_row else self.actor.principal_id
            msg = f"📦 交付物待验收：{title} (v{revision})\n任务：{task['title']}\n提交：{who_name}\n产物：{artifact_ref}"
            if wt_extra:
                diff_tail = f" · {wt_extra['worktree_diff']}" if wt_extra["worktree_diff"] else ""
                msg += f"\n分支：{wt_extra['worktree_branch']} ({wt_extra['worktree_host']}){diff_tail}"
            if review_dispatch:
                msg += f"\n审核：已自动派给 {review_dispatch['reviewer_id']}（{review_tier} · 推荐模型 {review_dispatch['recommended_model']}）"
            elif review_degraded:
                msg += f"\n审核降级：{review_degrade_reason}"
            if summary:
                msg += f"\n说明：{summary}"
            self._enqueue_owner_notice(task["id"], msg, dedupe_key=f"dlv-sub:{did}:v{revision}",
                                       kind="deliverable_submitted", attachments=attachments,
                                       extra={"assignment_id": job["id"], "deliverable_id": did,
                                              "review_tier": review_tier, "risk_tier": risk_tier,
                                              "keep_open": bool(keep_open),
                                              "review_degraded": review_degraded,
                                              **wt_extra})
        out = {"task_id": task["id"], "assignment_id": job["id"], "deliverable_id": did,
               "status": "SUBMITTED", "revision": revision, "kind": kind, "event_id": ev_id,
               "auto_revised": auto_revised, "artifact_slot": artifact_slot,
               "risk_tier": risk_tier, "review_tier": review_tier, "keep_open": bool(keep_open),
               "review_degraded": review_degraded,
               "executor_id": self.actor.principal_id}
        if review_degrade_reason:
            out["review_degrade_reason"] = review_degrade_reason
        if review_dispatch:
            out.update(review_dispatch)
        return out

    def op_executor_submit_review(self, op: dict, evidence: str) -> dict:
        """Independent reviewer submits a structured verification verdict on a deliverable.

        - `failed` with `rework_count < max_rework_rounds`: increments `rework_count`, emits
          `workbench.rework` wake to the producing executor with issues list, and stays silent
          to the owner (audit log only) when `quiet_rework=True`.
        - `failed` at rework cap (`rework_count >= max_rework_rounds`): stops auto-rework and
          escalates to the owner with cumulative compliance findings.
        - `conditional`: stays SUBMITTED and escalates risk list to the owner.
        - `passed`: stays SUBMITTED (`review_status='passed'`) and sends a compact final
          confirmation card to the owner for one-click sign-off (`owner_confirm_and_close`).
        """
        from .executors import review_assignment
        from .policy import load_workspace_policy
        from .reviews import (REVIEW_VERDICTS, count_checks, deliverable_submitter,
                              format_review_notice, normalize_checks, normalize_issues,
                              parse_review_row)
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = review_assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        did = job["deliverable_id"]
        task = self.task({"task_id": job["task_id"], "expected_version": job["version"]})
        submitter = deliverable_submitter(self.c, self.ws, did, task["id"])
        if submitter and submitter == self.actor.principal_id:
            raise Forbidden("the executor who produced a deliverable cannot review it")
        if job["review_executor_id"] != self.actor.principal_id:
            raise Forbidden("this review is assigned to a different reviewer")
        if job["deliverable_status"] not in ("SUBMITTED", "ACKNOWLEDGED"):
            raise InvalidOperation(f"deliverable is {job['deliverable_status']}, not awaiting review")
        verdict = str(op.get("verdict") or "").strip().lower()
        if verdict not in REVIEW_VERDICTS:
            raise InvalidOperation(f"verdict must be one of {', '.join(REVIEW_VERDICTS)}", field="verdict")
        summary = _text(op.get("summary"), "summary", required=True)[:1200]
        boss_why = _text(op.get("boss_why"), "boss_why")[:180]
        boss_what = _text(op.get("boss_what"), "boss_what")[:260]
        boss_blocker = _text(op.get("boss_blocker"), "boss_blocker")[:220]
        boss_verify = _text(op.get("boss_verify"), "boss_verify")[:260]
        checks = normalize_checks(op.get("checks"))
        issues = normalize_issues(op.get("issues"))
        from .reviews import (
            REVIEW_TIERS,
            count_blocking_issues,
            has_real_verification_evidence,
            normalize_evidence_cmds,
            resolve_review_tier,
        )
        evidence_cmds = normalize_evidence_cmds(op.get("evidence_cmds"))
        report_ref = _text(op.get("report_ref"), "report_ref")[:400]
        raw_model = op.get("reviewer_model")
        reviewer_model = (str(raw_model).strip()[:120] or None) if raw_model is not None else None
        review_id = self.s._new_id("rev")

        ws_policy = load_workspace_policy(self.c, self.ws)
        rp = ws_policy.review_policy
        dlv_meta = self.c.execute(
            "SELECT kind, risk_tier, keep_open FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        dlv_kind = (dlv_meta["kind"] if dlv_meta and dlv_meta["kind"] else "general")
        dlv_risk = (dlv_meta["risk_tier"] if dlv_meta and dlv_meta["risk_tier"] else "standard")
        dlv_keep_open = bool(dlv_meta and int(dlv_meta["keep_open"] or 0) == 1)
        raw_tier = str(op.get("review_tier") or "").strip().lower()
        review_tier = raw_tier if raw_tier in REVIEW_TIERS else resolve_review_tier(dlv_kind, dlv_risk)

        # Evidence gate: when configured, deep `passed` reviews MUST include real verification evidence
        if (
            verdict == "passed"
            and review_tier == "deep"
            and rp.require_evidence_on_deep_pass
            and not has_real_verification_evidence(checks, evidence_cmds)
        ):
            raise InvalidOperation(
                "深度审单通过（passed）必须附带真实只读核验实证（evidence_cmds 或带 evidence 的 pass 检查项），禁止纯文字走过场",
                field="evidence_cmds",
            )

        blocking_cnt = count_blocking_issues(issues, checks)
        non_blocking_downgraded = False
        # Severity gating: when configured, non-blocking medium/low suggestions warn & pass instead of triggering rework
        if (
            verdict == "failed"
            and rp.rework_only_on_blocking
            and blocking_cnt == 0
            and len(issues) > 0
        ):
            verdict = "passed"
            non_blocking_downgraded = True

        current_rework = int(job["rework_count"] or 0)

        self.c.execute(
            """INSERT INTO deliverable_reviews(id,workspace_id,deliverable_id,task_id,deliverable_revision,
                 reviewer_principal_id,reviewer_model,verdict,review_tier,blocking_issues_count,evidence_cmds_json,
                 summary,boss_why,boss_what,boss_blocker,boss_verify,
                 checks_json,issues_json,report_ref,source_ref,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (review_id, self.ws, did, task["id"], job["revision"], self.actor.principal_id, reviewer_model,
             verdict, review_tier, blocking_cnt, _dumps(evidence_cmds),
             summary, boss_why, boss_what, boss_blocker, boss_verify,
             _dumps(checks), _dumps(issues), report_ref, job["id"], self.now))
        self.c.execute(
            """UPDATE wake_events SET status='completed', host_run_ref=?, lease_until=NULL, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (f"review:{self.actor.principal_id}:done", self.now, self.ws, job["id"]))
        from .executors import clear_active_run
        clear_active_run(self.c, self.ws, job["id"])

        counts = count_checks(checks)
        new_dlv_status = "REVIEW_REQUIRED" if verdict == "failed" else job["deliverable_status"]
        has_executor = self._has_active_agent_executor(task["id"], include_paused=True)
        can_auto_rework = (verdict == "failed") and (current_rework < rp.max_rework_rounds) and has_executor
        escalated = (verdict == "failed") and not can_auto_rework
        new_rework_count = current_rework + 1 if can_auto_rework else current_rework

        # Boss two-tier acceptance bucketing: P0 pinned vs quiet batch sign-off bucket
        if escalated or verdict == "conditional" or dlv_risk == "high":
            acceptance_bucket = "p0_pinned"
        elif verdict == "passed" and blocking_cnt == 0:
            acceptance_bucket = "batch_bucket"
        else:
            acceptance_bucket = "standard"

        self.c.execute(
            """UPDATE deliverables SET status=?, review_status=?, rework_count=?, acceptance_bucket=?,
                 version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (new_dlv_status, verdict, new_rework_count, acceptance_bucket, self.now, self.ws, did))
        ev_id = self.event(
            task["id"], "deliverable_reviewed",
            {"reason": f"审核结论 {verdict}：{summary[:240]}", "source_ref": job["id"]},
            evidence,
            before={"review_status": job["review_status"], "status": job["deliverable_status"], "rework_count": current_rework},
            after={"review_id": review_id, "deliverable_id": did, "revision": job["revision"],
                   "verdict": verdict, "reviewer_model": reviewer_model, "counts": counts,
                   "issue_count": len(issues), "report_ref": report_ref, "status": new_dlv_status,
                   "rework_count": new_rework_count, "max_rework_rounds": rp.max_rework_rounds,
                   "escalated": escalated})

        who_row = self.c.execute("SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)).fetchone()
        who_name = who_row["display_name"] if who_row else self.actor.principal_id
        sub_name = ""
        if submitter:
            srow = self.c.execute("SELECT display_name FROM principals WHERE id=?", (submitter,)).fetchone()
            sub_name = srow["display_name"] if srow else submitter
        sub_ev = self.c.execute(
            """SELECT reason FROM task_events
               WHERE workspace_id=? AND kind='deliverable_submitted'
                 AND json_extract(after_json, '$.deliverable_id')=?
               ORDER BY recorded_at DESC, rowid DESC LIMIT 1""",
            (self.ws, did),
        ).fetchone()
        dlv_summary = (sub_ev["reason"] if sub_ev and sub_ev["reason"] else "") or latest_done_summary(task["done_summary"])
        review_obj = {"id": review_id, "verdict": verdict, "summary": summary,
                      "boss_why": boss_why, "boss_what": boss_what,
                      "boss_blocker": boss_blocker, "boss_verify": boss_verify,
                      "checks": checks, "issues": issues, "counts": counts,
                      "report_ref": report_ref, "reviewer_model": reviewer_model}

        rework_wake_id = None
        owner_notified = False
        step_verified = False
        unlocked_tasks: list[dict[str, Any]] = []
        if verdict == "failed":
            issue_lines = "; ".join(f"[{i['severity']}] {i['title']}" for i in issues[:5])
            feedback = f"{summary}" + (f"（问题：{issue_lines}）" if issue_lines else "")
            if can_auto_rework:
                rework_next = (
                    f"合规退回自动返工（{new_rework_count}/{rp.max_rework_rounds} · "
                    f"{job['deliverable_title']} v{job['revision']}）：{feedback}"
                )[:MAX_TEXT]
                if task["state"] == "WAITING":
                    self.c.execute("UPDATE tasks SET state='READY', next_action=? WHERE workspace_id=? AND id=?",
                                   (rework_next, self.ws, task["id"]))
                    self.event(
                        task["id"], "state_changed",
                        {"reason": f"合规审核退回自动返工（{new_rework_count}/{rp.max_rework_rounds}）",
                         "source_ref": job["id"]},
                        evidence, before={"state": "WAITING"}, after={"state": "READY"},
                    )
                else:
                    self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                                   (rework_next, self.ws, task["id"]))
                self.event(
                    task["id"], "deliverable_review_required",
                    {"reason": f"合规总监 ({who_name}) 自动打回第 {new_rework_count}/{rp.max_rework_rounds} 轮：{feedback[:300]}",
                     "source_ref": job["id"]},
                    evidence, before={"status": job["deliverable_status"]},
                    after={"deliverable_id": did, "status": "REVIEW_REQUIRED", "review_id": review_id,
                           "rework_count": new_rework_count, "max_rework_rounds": rp.max_rework_rounds})
                self.op_save_checkpoint({
                    "task_id": task["id"],
                    "next_action": rework_next,
                    "blockers": [f"合规未通过（{job['deliverable_title']} v{job['revision']}）：{feedback[:300]}"],
                    "artifact_refs": [x for x in (job["artifact_ref"], report_ref) if x],
                    "source_ref": job["id"],
                }, evidence)
                self._reactivate_paused_executor(task["id"])
                rework_wake_id = self._notify_executor(task["id"], ev_id, "user_message", origin="workbench.rework")
                if not rp.quiet_rework:
                    self._enqueue_owner_notice(
                        task["id"],
                        format_review_notice(
                            task["title"], job["deliverable_title"], job["revision"], who_name, review_obj,
                            deliverable_id=did, deliverable_summary=dlv_summary,
                            artifact_ref=job["artifact_ref"] or "", submitter_name=sub_name,
                            rework_count=new_rework_count, max_rework_rounds=rp.max_rework_rounds,
                        ),
                        dedupe_key=f"dlv-rev:{review_id}", kind="deliverable_reviewed",
                        extra={"deliverable_id": did, "review_id": review_id, "verdict": verdict},
                    )
                    owner_notified = True
            else:
                esc_next = (
                    f"合规返工达上限待老板拍板（{current_rework}/{rp.max_rework_rounds} · "
                    f"{job['deliverable_title']} v{job['revision']}）：{feedback}"
                )[:MAX_TEXT]
                self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                               (esc_next, self.ws, task["id"]))
                self.event(
                    task["id"], "deliverable_review_escalated",
                    {"reason": f"合规审核连续未通过达到上限（{current_rework}/{rp.max_rework_rounds}），升级老板拍板：{feedback[:300]}",
                     "source_ref": job["id"]},
                    evidence, before={"status": job["deliverable_status"]},
                    after={"deliverable_id": did, "status": "REVIEW_REQUIRED", "review_id": review_id,
                           "rework_count": current_rework, "max_rework_rounds": rp.max_rework_rounds,
                           "escalated": True})
                prev_revs = [parse_review_row(x) for x in self.c.execute(
                    """SELECT * FROM deliverable_reviews WHERE workspace_id=? AND deliverable_id=?
                       ORDER BY deliverable_revision DESC, created_at DESC LIMIT 5""",
                    (self.ws, did))]
                from . import worktrees as _wt_mod
                wt_cur = _wt_mod.latest_task_worktree(self.c, self.ws, task["id"])
                wt_rev_extra = (
                    {
                        "worktree_branch": wt_cur["branch_name"],
                        "worktree_host": wt_cur["host_id"],
                        "worktree_diff": wt_cur["diff_summary"],
                    }
                    if wt_cur and wt_cur["state"] in ("active", "awaiting_review", "conflict")
                    else {}
                )
                esc_msg = format_review_notice(
                    task["title"], job["deliverable_title"], job["revision"], who_name, review_obj,
                    deliverable_id=did, deliverable_summary=dlv_summary,
                    artifact_ref=job["artifact_ref"] or "", submitter_name=sub_name,
                    escalated=True, rework_count=current_rework, max_rework_rounds=rp.max_rework_rounds,
                    previous_reviews=prev_revs,
                )
                if wt_rev_extra:
                    diff_tail = f" · {wt_rev_extra['worktree_diff']}" if wt_rev_extra["worktree_diff"] else ""
                    esc_msg += f"\n分支：{wt_rev_extra['worktree_branch']} ({wt_rev_extra['worktree_host']}){diff_tail}"
                self._enqueue_owner_notice(
                    task["id"],
                    esc_msg,
                    dedupe_key=f"dlv-rev:{review_id}", kind="deliverable_review_escalated",
                    extra={"deliverable_id": did, "review_id": review_id, "verdict": verdict,
                           "escalated": True, "owner_decision_needed": True,
                           "keep_open": dlv_keep_open,
                           "rework_count": current_rework,
                           "max_rework_rounds": rp.max_rework_rounds,
                           **wt_rev_extra},
                )
                owner_notified = True
        else:
            step_kind = (task["step_kind"] or "deliverable").strip().lower()
            has_high_issue = any(i.get("severity") == "high" for i in issues)
            has_dependent = self.c.execute(
                """SELECT 1 FROM dependencies
                   WHERE workspace_id=? AND kind='prerequisite_task' AND related_task_id=? AND status='open'
                   LIMIT 1""",
                (self.ws, task["id"]),
            ).fetchone() is not None
            belongs_to_milestone = bool(task["project_id"]) or has_dependent
            if (
                verdict == "passed"
                and ws_policy.governance_mode == "solo"
                and step_kind == "internal_step"
                and not has_high_issue
                and belongs_to_milestone
            ):
                step_verified = True
                self.event(
                    task["id"], "step_verified",
                    {"reason": f"内部子步骤通过合规核验（{who_name}），自动解锁下游依赖", "source_ref": review_id},
                    evidence,
                    after={"deliverable_id": did, "review_id": review_id, "step_kind": "internal_step",
                           "reviewer_id": self.actor.principal_id, "reviewer_model": reviewer_model},
                )
                unlocked_tasks = self._unlock_dependent_tasks(
                    task["id"],
                    source_ref=review_id,
                    evidence=evidence,
                    summary=f"内部子步骤「{task['title']}」已通过合规核验（{who_name} · {summary[:160]}）",
                )
                if not rp.quiet_rework:
                    self._enqueue_owner_notice(
                        task["id"],
                        format_review_notice(
                            task["title"], job["deliverable_title"], job["revision"], who_name, review_obj,
                            deliverable_id=did, deliverable_summary=dlv_summary,
                            artifact_ref=job["artifact_ref"] or "", submitter_name=sub_name,
                            one_click_hint=False,
                        ),
                        dedupe_key=f"dlv-rev:{review_id}", kind="deliverable_reviewed",
                        extra={"deliverable_id": did, "review_id": review_id, "verdict": verdict,
                               "step_verified": True},
                    )
                    owner_notified = True
            else:
                one_click = (verdict == "passed")
                suppress_per_item = (
                    verdict == "passed"
                    and acceptance_bucket == "batch_bucket"
                    and rp.batch_low_risk_passed
                )
                if not suppress_per_item:
                    from . import worktrees as _wt_mod
                    wt_cur = _wt_mod.latest_task_worktree(self.c, self.ws, task["id"])
                    wt_rev_extra = (
                        {
                            "worktree_branch": wt_cur["branch_name"],
                            "worktree_host": wt_cur["host_id"],
                            "worktree_diff": wt_cur["diff_summary"],
                        }
                        if wt_cur and wt_cur["state"] in ("active", "awaiting_review", "conflict")
                        else {}
                    )
                    rev_msg = format_review_notice(
                        task["title"], job["deliverable_title"], job["revision"], who_name, review_obj,
                        deliverable_id=did, deliverable_summary=dlv_summary,
                        artifact_ref=job["artifact_ref"] or "", submitter_name=sub_name,
                        one_click_hint=one_click,
                    )
                    if wt_rev_extra:
                        diff_tail = f" · {wt_rev_extra['worktree_diff']}" if wt_rev_extra["worktree_diff"] else ""
                        rev_msg += f"\n分支：{wt_rev_extra['worktree_branch']} ({wt_rev_extra['worktree_host']}){diff_tail}"
                    self._enqueue_owner_notice(
                        task["id"],
                        rev_msg,
                        dedupe_key=f"dlv-rev:{review_id}", kind="deliverable_reviewed",
                        extra={"deliverable_id": did, "review_id": review_id, "verdict": verdict,
                               "acceptance_bucket": acceptance_bucket, "review_tier": review_tier,
                               "keep_open": dlv_keep_open,
                               "one_click_accept": one_click,
                               "owner_decision_needed": verdict in ("passed", "conditional"),
                               **wt_rev_extra},
                    )
                    owner_notified = True
        return {"task_id": task["id"], "assignment_id": job["id"], "deliverable_id": did,
                "review_id": review_id, "verdict": verdict, "deliverable_status": new_dlv_status,
                "review_tier": review_tier, "acceptance_bucket": acceptance_bucket,
                "blocking_issues_count": blocking_cnt, "non_blocking_downgraded": non_blocking_downgraded,
                "counts": counts, "rework_count": new_rework_count, "max_rework_rounds": rp.max_rework_rounds,
                "escalated": escalated, "owner_notified": owner_notified,
                "step_verified": step_verified, "unlocked_tasks": unlocked_tasks,
                "rework_wake_event_id": rework_wake_id, "event_id": ev_id,
                "issues": issues,
                "executor_id": self.actor.principal_id}

    def op_owner_confirm_and_close(self, op: dict, evidence: str) -> dict:
        """Lightweight owner-only final sign-off for a compliance-passed deliverable (ADR-0006).

        Requires `role == 'owner'` and `channel in ('owner', 'telegram', 'cli')`. In one atomic
        transaction marks the passed deliverable `ACCEPTED` (recording provenance channel) and,
        when no other unsettled deliverables remain on the task, transitions the task to `DONE`.
        """
        if self.role != "owner" or self.actor.source not in ("owner", "telegram", "cli"):
            raise Forbidden("only the workspace owner via owner/telegram/cli may confirm and close deliverables")
        if self.actor.source == "telegram":
            if evidence not in STRONG_EVIDENCE or not op.get("source_ref"):
                raise EvidenceRequired("telegram confirmation needs explicit_user evidence and source_ref")
            self.cites_message(op, "confirm and close deliverable", sender=self.actor.principal_id)
        did = self.ref(op.get("deliverable_id"))
        if not isinstance(did, str) or not did.strip():
            raise InvalidOperation("deliverable_id is required", field="deliverable_id")
        row = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        task = self.task(dict(op, task_id=row["task_id"]), check_version=("expected_version" in op))
        override_review = bool(op.get("override_review"))
        if row["status"] == "ACCEPTED":
            raise InvalidOperation("deliverable is already ACCEPTED", field="deliverable_id")
        allowed_statuses = ("SUBMITTED", "ACKNOWLEDGED", "REVIEW_REQUIRED") if override_review else ("SUBMITTED", "ACKNOWLEDGED")
        if row["status"] not in allowed_statuses:
            raise InvalidOperation(
                f"deliverable is {row['status']} and cannot be confirmed", field="deliverable_id"
            )
        allowed_reviews = ("passed", "conditional", "failed") if override_review else ("passed", "conditional")
        if row["review_status"] not in allowed_reviews:
            raise InvalidOperation(
                f"deliverable has not passed compliance review (review_status={row['review_status']})",
                field="deliverable_id",
            )
        reason = _text(op.get("reason"), "reason") or (
            "老板拍板放行并结案" if row["review_status"] != "passed" else "老板最终确认收货并结案"
        )
        source_ref = op.get("source_ref") or f"{self.actor.source}:confirm:{did}"
        ev_op = dict(op, reason=reason, source_ref=source_ref)

        self.c.execute(
            """UPDATE deliverables
               SET status='ACCEPTED', accepted_at=?, acceptance_source_ref=?, version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (self.now, source_ref, self.now, self.ws, did),
        )
        self._supersede_deliverable_reviews(deliverable_id=did)
        after_payload: dict[str, Any] = {
            "deliverable_id": did, "status": "ACCEPTED", "review_status": row["review_status"],
            "acceptance_source_ref": source_ref, "accepted_at": self.now, "confirm_and_close": True,
        }
        if override_review and row["review_status"] == "failed":
            after_payload["review_override"] = True
        acc_ev_id = self.event(
            task["id"], "deliverable_accepted", ev_op, evidence,
            before={"status": row["status"], "review_status": row["review_status"]},
            after=after_payload,
        )
        remaining = [dict(r) for r in self.c.execute(
            f"""SELECT id, title, status FROM deliverables
                WHERE workspace_id=? AND task_id=?
                  AND status NOT IN ({','.join('?' * len(self.SETTLED_DELIVERABLES))})
                ORDER BY created_at, id""",
            (self.ws, task["id"], *self.SETTLED_DELIVERABLES),
        )]
        closed = False
        kept_ready = False
        close_ev_id = None
        final_state = task["state"]
        unlocked_tasks: list[dict[str, Any]] = []
        is_milestone = bool(int(row["keep_open"] or 0) == 1) and not bool(op.get("force_close"))
        if not remaining and task["state"] != "DONE":
            if is_milestone:
                if task["state"] != "READY":
                    self.c.execute(
                        "UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                        (self.ws, task["id"]),
                    )
                    close_ev_id = self.event(
                        task["id"], "state_changed",
                        dict(ev_op, reason="阶段交付物已签收，任务保留为待办继续下一阶段"),
                        evidence,
                        before={"state": task["state"]},
                        after={"state": "READY", "confirmed_deliverable_id": did, "kept_ready": True},
                    )
                self._pause_task_responsibility_for_owner_todo(task["id"], "阶段交付物已签收，保留在待办队列")
                kept_ready = True
                final_state = "READY"
            else:
                self.c.execute(
                    "UPDATE tasks SET state='DONE', completed_at=? WHERE workspace_id=? AND id=?",
                    (self.now, self.ws, task["id"]),
                )
                self._close_task(task["id"], cancel_dependencies=False)
                close_ev_id = self.event(
                    task["id"], "state_changed", ev_op, evidence,
                    before={"state": task["state"]},
                    after={"state": "DONE", "confirmed_deliverable_id": did},
                )
                closed = True
                final_state = "DONE"
                unlocked_tasks = self._unlock_dependent_tasks(
                    task["id"],
                    source_ref=source_ref,
                    evidence=evidence,
                    summary=f"前置任务「{task['title']}」已验收结案",
                )
        return {
            "task_id": task["id"],
            "deliverable_id": did,
            "status": "ACCEPTED",
            "task_state": final_state,
            "closed": closed,
            "kept_ready": kept_ready,
            "remaining_pending": [r["id"] for r in remaining],
            "unlocked_tasks": unlocked_tasks,
            "channel": self.actor.source,
            "event_id": acc_ev_id,
            "close_event_id": close_ev_id,
        }

    def op_rework_task(self, op: dict, evidence: str) -> dict:
        """Owner sends a task back to its assigned Agent with revision feedback, automatically waking the Agent."""
        self.owner_only("request task rework", op)
        task = self.task(op)
        if self._is_standing_card(task["id"]):
            raise InvalidOperation("cannot rework a standing progress card")
        feedback = _text(op.get("feedback") or op.get("reason"), "feedback", required=True)
        self._supersede_deliverable_reviews(task_id=task["id"])
        self.c.execute(
            "UPDATE tasks SET auto_continue_count=0, stuck_repeat_count=0, last_progress_fingerprint='', loop_started_at=NULL WHERE workspace_id=? AND id=?",
            (self.ws, task["id"]),
        )
        self.c.execute(
            "UPDATE deliverables SET rework_count=0, updated_at=? WHERE workspace_id=? AND task_id=? AND status='REVIEW_REQUIRED'",
            (self.now, self.ws, task["id"]),
        )
        rework_next = f"返工修改：{feedback}"[:MAX_TEXT]
        if task["state"] in ("DONE", "CANCELLED", "WAITING", "BLOCKED"):
            self.c.execute("UPDATE tasks SET state='READY', completed_at=NULL, next_action=? WHERE workspace_id=? AND id=?",
                           (rework_next, self.ws, task["id"]))
            self.event(task["id"], "state_changed", dict(op, reason=f"退回返工：{feedback}"), evidence,
                       before={"state": task["state"]}, after={"state": "READY"})
        else:
            self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                           (rework_next, self.ws, task["id"]))
        self.op_save_checkpoint({
            "task_id": task["id"],
            "next_action": rework_next,
            "blockers": [f"主人退回返工：{feedback}"],
            "source_ref": op.get("source_ref"),
        }, evidence)
        ev_id = self.event(task["id"], "rework_requested", dict(op, reason=feedback), evidence,
                           after={"feedback": feedback})
        out: dict[str, Any] = {"task_id": task["id"], "event_id": ev_id}
        if self._has_active_agent_executor(task["id"], include_paused=True):
            self._reactivate_paused_executor(task["id"])
            out["wake_event_id"] = self._notify_executor(task["id"], ev_id, "user_message", origin="workbench.resume")
        return out

    def op_executor_checkpoint(self, op: dict, evidence: str) -> dict:
        from .executors import assignment
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        chk_op = {
            "task_id": job["task_id"],
            "next_action": op.get("next_action"),
            "completed_steps": op.get("completed_steps") or [],
            "unverified": op.get("unverified") or [],
            "blockers": op.get("blockers") or [],
            "artifact_refs": op.get("artifact_refs") or [],
            "repo_ref": op.get("repo_ref"),
            "source_ref": job["id"],
        }
        res = self.op_save_checkpoint(chk_op, evidence)
        if op.get("next_action"):
            self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                           (_text(op.get("next_action"), "next_action", required=True), self.ws, job["task_id"]))
            self.touched.setdefault(job["task_id"], job["version"])
        if job["status"] == "leased" and not self._is_standing_card(job["task_id"]):
            ext_until = (datetime.fromisoformat(self.now[:-1]) + timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.c.execute(
                """UPDATE wake_events
                   SET lease_until=CASE WHEN lease_until IS NULL OR lease_until < ? THEN ? ELSE lease_until END,
                       updated_at=?
                   WHERE workspace_id=? AND id=?""",
                (ext_until, ext_until, self.now, self.ws, job["id"]),
            )
        return {"task_id": job["task_id"], "assignment_id": job["id"], "checkpoint_id": res["checkpoint_id"],
                "event_id": res["event_id"], "executor_id": self.actor.principal_id}

    def op_executor_resume(self, op: dict, evidence: str) -> dict:
        """Scoped interactive takeover for an eligible READY task without an active pending/leased wake.

        Enforces ownership boundaries (self, pool:dev, or offline/unknown cross-device fallback with owner notice),
        ADR-0007 self-loop circuit-breaker caps (at most 1 interactive rescue with explicit reason after loop_halted,
        never resetting auto_continue_count/stuck_repeat_count), and atomic direct-to-leased wake creation so
        headless wake_runner never races the interactive session.
        """
        from .executors import (
            EXECUTOR_WAKE_ORIGINS,
            POOL_DEV,
            _is_review_only_executor,
            _previous_task_executor,
            build_dev_resume_payload,
            heartbeats_map,
            is_pool_id,
        )

        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")

        hbs = heartbeats_map(self.c, self.ws, self.now)
        actor_hb = hbs.get(self.actor.principal_id) or {}
        if _is_review_only_executor(self.actor.principal_id, actor_hb):
            raise Forbidden("只读审核执行器不可接手开发任务")

        task_id = _text(op.get("task_id"), "task_id", required=True)
        task = self.task({"task_id": task_id}, check_version=False)
        if self._is_standing_card(task_id):
            raise InvalidOperation("设备常驻开发进度卡无需主动接手，请直接向对应独立业务单操作", field="task_id")
        if task["state"] != "READY":
            if task["state"] == "WAITING":
                origin_marks_chk = ",".join("?" * len(EXECUTOR_WAKE_ORIGINS))
                latest_wake_chk = self.c.execute(
                    f"""SELECT status FROM wake_events
                        WHERE workspace_id=? AND task_id=? AND origin IN ({origin_marks_chk})
                        ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
                    (self.ws, task_id, *EXECUTOR_WAKE_ORIGINS),
                ).fetchone()
                pending_acc_chk = self.c.execute(
                    """SELECT 1 FROM deliverables
                       WHERE workspace_id=? AND task_id=? AND status IN ('SUBMITTED', 'ACKNOWLEDGED') LIMIT 1""",
                    (self.ws, task_id),
                ).fetchone()
                if pending_acc_chk is not None and latest_wake_chk is not None and latest_wake_chk["status"] == "completed":
                    raise InvalidOperation(
                        "该任务已提交交付物待老板验收，如需返工请由老板退回或重新派单",
                        field="task_id",
                    )
            raise InvalidOperation(
                f"仅支持接手 READY 状态的任务（当前状态：{task['state']}）",
                field="task_id",
            )

        resp = self.c.execute(
            "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status IN ('active','paused')",
            (self.ws, task_id),
        ).fetchone()
        if resp is None:
            raise Forbidden("该任务尚未配置活跃执行归属，请先由老板派单")
        if resp["autonomy_level"] == "human_executes":
            raise Forbidden("该任务为人工执行模式（human_executes），执行器不可主动接手")

        in_review = self.c.execute(
            """SELECT 1 FROM deliverables
               WHERE workspace_id=? AND task_id=? AND review_status='in_review' LIMIT 1""",
            (self.ws, task_id),
        ).fetchone()
        if in_review is not None:
            raise VersionConflict("该任务交付物正在审核中，请等待审单完成后再处理")

        origin_marks = ",".join("?" * len(EXECUTOR_WAKE_ORIGINS))
        active_wake = self.c.execute(
            f"""SELECT id, status, host_run_ref FROM wake_events
                WHERE workspace_id=? AND task_id=? AND origin IN ({origin_marks})
                  AND status IN ('pending', 'leased')
                ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (self.ws, task_id, *EXECUTOR_WAKE_ORIGINS),
        ).fetchone()
        if active_wake is not None:
            raise VersionConflict(
                f"该任务已有活跃派单（{active_wake['id']}，状态 {active_wake['status']}），"
                "请通过 my_assignments 认领或等待当前执行结束"
            )

        latest_wake = self.c.execute(
            f"""SELECT id, status, origin, host_run_ref, updated_at FROM wake_events
                WHERE workspace_id=? AND task_id=? AND origin IN ({origin_marks})
                ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (self.ws, task_id, *EXECUTOR_WAKE_ORIGINS),
        ).fetchone()

        pending_acceptance = self.c.execute(
            """SELECT 1 FROM deliverables
               WHERE workspace_id=? AND task_id=? AND status IN ('SUBMITTED', 'ACKNOWLEDGED') LIMIT 1""",
            (self.ws, task_id),
        ).fetchone()
        if pending_acceptance is not None and latest_wake is not None and latest_wake["status"] == "completed":
            raise InvalidOperation(
                "该任务已提交交付物待老板验收，如需返工请由老板退回或重新派单",
                field="task_id",
            )

        reason = _text(op.get("reason"), "reason")
        assigned = resp["current_executor_id"]
        prev_exec = _previous_task_executor(self.c, self.ws, task_id)
        needs_owner_notice = False
        cross_device = False

        if assigned == self.actor.principal_id:
            takeover_mode = "self"
            cross_device = bool(prev_exec and prev_exec != self.actor.principal_id)
        elif is_pool_id(assigned):
            if assigned != POOL_DEV:
                raise Forbidden(f"该任务归属非开发池（{assigned}），开发执行器不可接手")
            takeover_mode = "pool"
            cross_device = bool(prev_exec and prev_exec != self.actor.principal_id)
        else:
            primary_online = bool((hbs.get(assigned) or {}).get("online"))
            last_wake_unknown = bool(latest_wake is not None and latest_wake["status"] == "unknown")
            if primary_online and not last_wake_unknown:
                raise Forbidden(
                    f"该任务当前归属 {assigned}（在线且无未决失败派单），不能跨机抢单；"
                    "请由原执行器 handoff_task 或在工作台改派"
                )
            if len(reason) < 4:
                raise InvalidOperation("跨设备接手他机任务必须提供明确理由（reason，至少 4 字）", field="reason")
            takeover_mode = "cross_device_fallback"
            cross_device = True
            needs_owner_notice = True

        # ADR-0007 self-loop circuit-breaker & anti-spam guards (never reset auto_continue / stuck counters).
        last_owner_row = self.c.execute(
            """SELECT rowid, recorded_at FROM task_events
               WHERE workspace_id=? AND task_id=? AND channel IN ('owner', 'cli', 'telegram')
               ORDER BY rowid DESC LIMIT 1""",
            (self.ws, task_id),
        ).fetchone()
        last_owner_rowid = int(last_owner_row["rowid"]) if last_owner_row else 0

        latest_halt = self.c.execute(
            """SELECT rowid, id, recorded_at FROM task_events
               WHERE workspace_id=? AND task_id=? AND kind='loop_halted' AND rowid > ?
               ORDER BY rowid DESC LIMIT 1""",
            (self.ws, task_id, last_owner_rowid),
        ).fetchone()
        resumed_after_loop_halt = latest_halt is not None

        if resumed_after_loop_halt:
            if len(reason) < 4:
                raise InvalidOperation(
                    "接手已触发自 Loop 熔断（loop_halted）的任务必须提供明确原因（reason，至少 4 字）",
                    field="reason",
                )
            since_halt = self.c.execute(
                """SELECT COUNT(*) FROM task_events
                   WHERE workspace_id=? AND task_id=? AND kind='executor_resumed' AND rowid > ?""",
                (self.ws, task_id, int(latest_halt["rowid"])),
            ).fetchone()[0]
            if since_halt >= 1:
                raise Forbidden(
                    "该任务在自 Loop 熔断后已允许交互接手过 1 次，继续执行需老板在工作台或 Telegram 显式解锁重派"
                )
            needs_owner_notice = True
        else:
            recent_resumes = self.c.execute(
                """SELECT recorded_at FROM task_events
                   WHERE workspace_id=? AND task_id=? AND kind='executor_resumed' AND rowid > ?
                   ORDER BY rowid DESC""",
                (self.ws, task_id, last_owner_rowid),
            ).fetchall()
            if len(recent_resumes) >= 2:
                raise Forbidden(
                    "该任务在老板未重新介入前已自行接手 2 次，为防异常循环请由老板核对后重新派单"
                )
            if recent_resumes:
                prev_dt = datetime.fromisoformat(recent_resumes[0]["recorded_at"][:-1])
                now_dt = datetime.fromisoformat(self.now[:-1])
                if (now_dt - prev_dt).total_seconds() < 60:
                    raise Forbidden("同一任务 60 秒内不可重复接手，请稍后再试或由老板重新派单")

        raw_lease = op.get("lease_seconds")
        lease_sec = max(300, min(14400, int(raw_lease))) if type(raw_lease) is int else 7200
        lease_until = (datetime.fromisoformat(self.now[:-1]) + timedelta(seconds=lease_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Mark superseded unknown dev wakes as failed so they do not clutter unknown_outcomes.
        self.c.execute(
            f"""UPDATE wake_events SET status='failed', lease_until=NULL, updated_at=?
                WHERE workspace_id=? AND task_id=? AND origin IN ({origin_marks}) AND status='unknown'""",
            (self.now, self.ws, task_id, *EXECUTOR_WAKE_ORIGINS),
        )

        eff_reason = reason or (
            "跨设备接手离线/失败任务" if takeover_mode == "cross_device_fallback"
            else ("认领公共池待办任务" if takeover_mode == "pool" else "交互式接手本机待办/失败任务")
        )
        resp_version = int(resp["version"])
        if assigned != self.actor.principal_id or resp["status"] != "active":
            resp_version += 1
            self.c.execute(
                """UPDATE task_responsibilities
                   SET current_executor_id=?, status='active', version=?, updated_by_principal_id=?, updated_at=?
                   WHERE workspace_id=? AND task_id=?""",
                (self.actor.principal_id, resp_version, self.actor.principal_id, self.now, self.ws, task_id),
            )
            profile = self.s._profile(self.c, self.ws, resp["profile_id"]) if resp["profile_id"] else None
            ev_t = "delegated" if assigned != self.actor.principal_id else "agent_resumed"
            self._responsibility_event(
                task_id, ev_t,
                {"reason": eff_reason, "source_ref": latest_wake["id"] if latest_wake else task_id},
                resp, self.actor.principal_id, resp["autonomy_level"], profile,
            )

        wake_id = self.s._new_id("wake")
        run_ref = f"executor:{self.actor.principal_id}:{resp_version}"
        wake_kind = "agent_handoff" if assigned != self.actor.principal_id else "responsibility_changed"
        event_id = self.event(
            task_id, "executor_resumed",
            {"reason": eff_reason, "source_ref": wake_id},
            evidence,
            before={
                "executor_id": assigned,
                "prev_wake_id": latest_wake["id"] if latest_wake else None,
                "prev_wake_status": latest_wake["status"] if latest_wake else None,
                "loop_halted": resumed_after_loop_halt,
            },
            after={
                "assignment_id": wake_id,
                "executor_id": self.actor.principal_id,
                "takeover_mode": takeover_mode,
                "cross_device_handoff": cross_device,
                "resumed_after_loop_halt": resumed_after_loop_halt,
                "lease_until": lease_until,
            },
        )
        # Insert directly as status='leased' (never 'pending') so headless wake_runner never races this session.
        self.c.execute(
            """INSERT INTO wake_events(
                 id, workspace_id, task_id, origin, origin_event_id, kind, source_ref,
                 status, attempts, lease_until, host_run_ref, cross_device_handoff,
                 created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,'leased',1,?,?,?,?,?)""",
            (
                wake_id, self.ws, task_id, "workbench.resume",
                f"interactive-resume:{task_id}:{event_id}",
                wake_kind, f"workdesk://assignment/{task_id}",
                lease_until, run_ref, 1 if cross_device else 0,
                self.now, self.now,
            ),
        )
        self.c.execute("UPDATE tasks SET state='DOING' WHERE workspace_id=? AND id=?", (self.ws, task_id))
        self.event(
            task_id, "state_changed",
            {"reason": f"交互式执行器主动接手任务（{eff_reason}）", "source_ref": wake_id},
            evidence, before={"state": "READY"}, after={"state": "DOING"},
        )

        if needs_owner_notice:
            prow_new = self.c.execute("SELECT display_name FROM principals WHERE id=?",
                                      (self.actor.principal_id,)).fetchone()
            prow_old = self.c.execute("SELECT display_name FROM principals WHERE id=?",
                                      (assigned,)).fetchone()
            new_name = prow_new["display_name"] if prow_new else self.actor.principal_id
            old_name = prow_old["display_name"] if prow_old else assigned
            tags = []
            if takeover_mode == "cross_device_fallback":
                tags.append("跨设备备机接手")
            if resumed_after_loop_halt:
                tags.append("自 Loop 熔断后单次救场")
            tag_str = " + ".join(tags) or "交互式接手"
            notice_lines = [
                f"[交互接手提醒 · {tag_str}]",
                f"任务：{task['title']}（{task_id}）",
                f"接手执行器：{new_name}",
            ]
            if assigned != self.actor.principal_id:
                notice_lines.append(f"原归属：{old_name}")
            notice_lines.append(f"理由：{eff_reason}")
            if resumed_after_loop_halt:
                notice_lines.append("说明：未重置熔断计数，本轮若仍未结单将需您亲自在工作台解锁重派。")
            self._enqueue_owner_notice(
                task_id, "\n".join(notice_lines),
                dedupe_key=f"exec-resume:{wake_id}",
                kind="executor_resumed",
            )

        proj_row = self.c.execute(
            "SELECT title FROM projects WHERE workspace_id=? AND id=?",
            (self.ws, task["project_id"]),
        ).fetchone() if task["project_id"] else None
        latest_checkpoint, resume_context = build_dev_resume_payload(self.c, self.ws, task_id)
        return {
            "task_id": task_id,
            "assignment_id": wake_id,
            "executor_id": self.actor.principal_id,
            "event_id": event_id,
            "title": task["title"],
            "goal": task["goal"],
            "next_action": task["next_action"],
            "done_summary": task["done_summary"],
            "project_id": task["project_id"],
            "project_title": proj_row["title"] if proj_row else None,
            "priority": task["priority"],
            "state": "DOING",
            "takeover_mode": takeover_mode,
            "previous_executor_id": assigned,
            "cross_device_handoff": cross_device,
            "resumed_from_wake_id": latest_wake["id"] if latest_wake else None,
            "resumed_after_loop_halt": resumed_after_loop_halt,
            "owner_notified": needs_owner_notice,
            "lease_until": lease_until,
            "latest_checkpoint": latest_checkpoint,
            "resume_context": resume_context,
        }

    def op_executor_handoff(self, op: dict, evidence: str) -> dict:
        from .executors import assignment
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        standing = self.c.execute(
            "SELECT 1 FROM coding_device_clients WHERE workspace_id=? AND card_id=?",
            (self.ws, job["task_id"])).fetchone()
        t_row = self.c.execute("SELECT title FROM tasks WHERE workspace_id=? AND id=?",
                               (self.ws, job["task_id"])).fetchone()
        if standing or (t_row and str(t_row["title"]).endswith(" 开发进度")):
            raise InvalidOperation("cannot hand off a standing progress card; use delegate to assign a peer task")
        handoff_op = {
            "task_id": job["task_id"],
            "expected_version": job["version"],
            "to_executor_id": op.get("to_executor_id"),
            "next_action": op.get("next_action"),
            "completed_steps": op.get("completed_steps") or [],
            "unverified": op.get("unverified") or [],
            "blockers": op.get("blockers") or [],
            "artifact_refs": op.get("artifact_refs") or [],
            "repo_ref": op.get("repo_ref"),
            "reason": op.get("reason") or f"由 {self.actor.principal_id} 交接",
            "source_ref": job["id"],
        }
        res = self.op_handoff(handoff_op, evidence)
        cur_state = self.c.execute("SELECT state FROM tasks WHERE workspace_id=? AND id=?",
                                   (self.ws, job["task_id"])).fetchone()
        if cur_state and cur_state["state"] == "DOING":
            self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?", (self.ws, job["task_id"]))
            self.event(job["task_id"], "state_changed", {"reason": "交接给下一位执行人等待认领", "source_ref": job["id"]},
                       evidence, before={"state": "DOING"}, after={"state": "READY"})
        self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                       (_text(op.get("next_action"), "next_action", required=True), self.ws, job["task_id"]))
        self.c.execute("UPDATE wake_events SET status='completed', lease_until=NULL, updated_at=? WHERE workspace_id=? AND id=?",
                       (self.now, self.ws, job["id"]))
        return {"task_id": job["task_id"], "assignment_id": res["wake_event_id"],
                "from_executor_id": self.actor.principal_id, "to_executor_id": res["to_executor_id"],
                "event_id": res["event_id"], "executor_id": self.actor.principal_id}

    def op_executor_delegate(self, op: dict, evidence: str) -> dict:
        from .executors import REPORT_WORK_CLASS, assignment, ensure_pool_principal, is_pool_id
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        raw_target = op.get("to_executor_id")
        if is_pool_id(raw_target):
            target = ensure_pool_principal(self.c, self.ws, str(raw_target), self.now)
        else:
            target = self.member(raw_target, "to_executor_id")
        if not self._is_agent(target):
            raise InvalidOperation("delegate target must be an active Agent")
        if target == self.actor.principal_id and op.get("parent_assignment_id"):
            raise InvalidOperation("cannot delegate a blocking child subtask to yourself (would deadlock)")
        parent_task_id = None
        project_id = op.get("project_id")
        if op.get("parent_assignment_id"):
            parent_job = assignment(self.c, self.actor, op.get("parent_assignment_id"), now=self.now)
            parent_task_id = parent_job["task_id"]
            if not project_id:
                prow = self.c.execute("SELECT project_id FROM tasks WHERE workspace_id=? AND id=?",
                                      (self.ws, parent_task_id)).fetchone()
                if prow:
                    project_id = prow["project_id"]
        owner_id = self.s._workspace(self.c, self.ws)["owner_id"]
        title = _text(op.get("title"), "title", required=True)
        goal = _text(op.get("goal"), "goal")
        next_action = _text(op.get("next_action"), "next_action", required=True)
        if parent_task_id:
            prefix = f"[由 {self.actor.principal_id} 从任务 {parent_task_id} 派发]"
            goal = f"{prefix}\n{goal}".strip() if goal else prefix
        else:
            prefix = f"[由 {self.actor.principal_id} 派发]"
            goal = f"{prefix}\n{goal}".strip() if goal else prefix
        create_res = self.op_create_task({
            "title": title,
            "goal": goal,
            "next_action": next_action,
            "state": "READY",
            "priority": op.get("priority", 2),
            "step_kind": op.get("step_kind") or "internal_step",
            "project_id": project_id,
            "assignee_id": owner_id,
            "reason": op.get("reason") or f"由 {self.actor.principal_id} 派发给 {target}",
            "source_ref": f"agent-delegate:{self.actor.principal_id}",
        }, evidence)
        task_id = create_res["task_id"]
        profile = self.c.execute(
            "SELECT * FROM delegation_profiles WHERE workspace_id=? AND work_class=? AND status='active'",
            (self.ws, REPORT_WORK_CLASS)).fetchone()
        if profile is None:
            raise InvalidOperation("no active delegation profile for agent delegation")
        self.c.execute(
            """INSERT INTO task_responsibilities(workspace_id,task_id,current_executor_id,profile_id,work_class,
                 autonomy_level,effective_allowed_actions_json,effective_reversible_actions_json,
                 effective_review_actions_json,effective_approval_conditions_json,profile_version,
                 updated_by_principal_id,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.ws, task_id, target, profile["id"], profile["work_class"], "agent_supervised",
             profile["allowed_actions_json"], profile["reversible_actions_json"],
             profile["review_actions_json"], profile["mandatory_approval_conditions_json"],
             profile["version"], self.actor.principal_id, self.now))
        self.c.execute(
            """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,to_actor_id,
                 to_autonomy_level,profile_id,profile_version,actor_id,reason,occurred_at,recorded_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.s._new_id("resp"), self.ws, task_id, "delegated", self.actor.principal_id, target,
             "agent_supervised", profile["id"], profile["version"], self.actor.principal_id,
             op.get("reason") or f"Agent 互派给 {target}", self.now, self.now))
        self.op_save_checkpoint({
            "task_id": task_id,
            "next_action": next_action,
            "completed_steps": op.get("completed_steps") or [],
            "unverified": op.get("unverified") or [],
            "blockers": op.get("blockers") or [],
            "artifact_refs": op.get("artifact_refs") or [],
            "repo_ref": op.get("repo_ref"),
            "source_ref": f"agent-delegate:{self.actor.principal_id}",
        }, evidence)
        event_id = self.event(task_id, "handoff", {
            "reason": op.get("reason") or f"由 {self.actor.principal_id} 派发给 {target}",
            "source_ref": f"agent-delegate:{self.actor.principal_id}",
        }, evidence, after={"from": self.actor.principal_id, "to": target, "parent_task_id": parent_task_id})
        wake_id = self._notify_executor(task_id, event_id, "agent_handoff")
        result = {"task_id": task_id, "assignment_id": wake_id, "from_executor_id": self.actor.principal_id,
                  "to_executor_id": target, "event_id": event_id, "executor_id": self.actor.principal_id}
        if parent_task_id and not self._is_standing_card(parent_task_id):
            result.update(self._wait_on_delegate(parent_job, task_id, target, title, evidence))
        return result

    def op_executor_promote_session(self, op: dict, evidence: str) -> dict:
        """Promote an active interactive desktop session into a standalone WorkBench business task.

        Eliminates the deadlock where an agent worked interactively in Desktop/CLI without a pre-created
        board task and then had to ask the owner to manually create a task just to submit deliverables.
        Guardrails:
        - Executor channel only; title must not mimic a standing device progress card.
        - Idempotent per (workspace_id, executor_id, session_id): repeated calls reuse the same task.
        - Rate-limited (max 12 promoted tasks per executor per hour).
        - Directly leases a fresh assignment (status='leased') so headless wake_runner never races it.
        - Optionally links existing child/verification subtasks into the promoted task's dependency timeline.
        """
        from datetime import datetime, timedelta, timezone
        from .executors import REPORT_WORK_CLASS

        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        attach_task_id = _text(op.get("attach_task_id"), "attach_task_id").strip()
        title = _text(op.get("title"), "title", required=not bool(attach_task_id)).strip()[:300]
        if not attach_task_id and len(title) < 3:
            raise InvalidOperation("title must be at least 3 characters", field="title")
        if title.endswith(" 开发进度"):
            raise InvalidOperation("promoted business task title must not end with ' 开发进度'", field="title")
        goal = _text(op.get("goal"), "goal").strip()[:1200]
        session_id = _text(op.get("session_id"), "session_id").strip()[:120]
        reason = _text(op.get("reason"), "reason").strip()[:400]
        project_id = _text(op.get("project_id"), "project_id").strip() or None
        priority = int(op.get("priority", 2))
        priority = max(0, min(4, priority))
        lease_seconds = max(300, min(86400, int(op.get("lease_seconds", 7200))))
        raw_children = op.get("child_task_ids") or []
        if not isinstance(raw_children, list):
            raise InvalidOperation("child_task_ids must be a list of task IDs", field="child_task_ids")
        child_ids = [str(x).strip() for x in raw_children if str(x).strip()][:10]

        now_dt = datetime.fromisoformat(self.now[:-1] + "+00:00") if self.now.endswith("Z") else datetime.fromisoformat(self.now)
        lease_until = (now_dt + timedelta(seconds=lease_seconds)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        one_hour_ago = (now_dt - timedelta(hours=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        src_ref = f"session-promote:{self.actor.principal_id}:{session_id}" if session_id else f"session-promote:{self.actor.principal_id}:{self.s._new_id('sp')}"

        # 0. Explicit attach onto an existing open non-standing business task (anti-fragmentation)
        reused = False
        attached = False
        task_id = ""
        if attach_task_id:
            if self._is_standing_card(attach_task_id):
                raise InvalidOperation("cannot attach session onto a standing progress card", field="attach_task_id")
            target_row = self.c.execute(
                "SELECT id, title, state, project_id FROM tasks WHERE workspace_id=? AND id=?",
                (self.ws, attach_task_id),
            ).fetchone()
            if target_row is None:
                raise NotFound("attach_task_id not found")
            if target_row["state"] in ("DONE", "CANCELLED"):
                raise InvalidOperation("cannot attach onto a DONE or CANCELLED task", field="attach_task_id")
            task_id = target_row["id"]
            title = title or target_row["title"]
            reused = True
            attached = True
            # Ensure responsibility exists/transfers cleanly to this executor if unassigned, paused, revoked, or pool:dev
            resp_row = self.c.execute(
                "SELECT current_executor_id, version, status FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                (self.ws, task_id),
            ).fetchone()
            if resp_row is None:
                profile = self.c.execute(
                    "SELECT * FROM delegation_profiles WHERE workspace_id=? AND work_class=? AND status='active'",
                    (self.ws, REPORT_WORK_CLASS),
                ).fetchone() or self.c.execute(
                    "SELECT * FROM delegation_profiles WHERE workspace_id=? AND status='active' ORDER BY rowid LIMIT 1",
                    (self.ws,),
                ).fetchone()
                if profile is not None:
                    self.c.execute(
                        """INSERT INTO task_responsibilities(workspace_id,task_id,current_executor_id,profile_id,work_class,
                             autonomy_level,effective_allowed_actions_json,effective_reversible_actions_json,
                             effective_review_actions_json,effective_approval_conditions_json,profile_version,
                             updated_by_principal_id,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (self.ws, task_id, self.actor.principal_id, profile["id"], profile["work_class"], "agent_supervised",
                         profile["allowed_actions_json"], profile["reversible_actions_json"],
                         profile["review_actions_json"], profile["mandatory_approval_conditions_json"],
                         profile["version"], self.actor.principal_id, self.now),
                    )
            elif resp_row["status"] != "active":
                from .executors import is_pool_id
                if resp_row["current_executor_id"] == self.actor.principal_id or is_pool_id(resp_row["current_executor_id"]) or resp_row["status"] == "revoked":
                    self.c.execute(
                        """UPDATE task_responsibilities SET current_executor_id=?, status='active', version=version+1,
                             updated_by_principal_id=?, updated_at=? WHERE workspace_id=? AND task_id=?""",
                        (self.actor.principal_id, self.actor.principal_id, self.now, self.ws, task_id),
                    )
                else:
                    raise Forbidden(
                        f"目标任务当前归属 {resp_row['current_executor_id']}，如需接手请先调用 resume_my_task 或请对方 handoff"
                    )
            elif resp_row["current_executor_id"] != self.actor.principal_id:
                from .executors import is_pool_id
                if is_pool_id(resp_row["current_executor_id"]):
                    self.c.execute(
                        """UPDATE task_responsibilities SET current_executor_id=?, version=version+1,
                             updated_by_principal_id=?, updated_at=? WHERE workspace_id=? AND task_id=? AND status='active'""",
                        (self.actor.principal_id, self.actor.principal_id, self.now, self.ws, task_id),
                    )
                else:
                    raise Forbidden(
                        f"目标任务当前归属 {resp_row['current_executor_id']}，如需接手请先调用 resume_my_task 或请对方 handoff"
                    )
            if target_row["state"] in ("INBOX", "READY", "WAITING"):
                self.c.execute(
                    "UPDATE tasks SET state='DOING', version=version+1, updated_at=? WHERE workspace_id=? AND id=?",
                    (self.now, self.ws, task_id),
                )
            self.event(
                task_id, "session_attached",
                {"reason": reason or f"交互会话挂靠已有业务单（{session_id[:12] if session_id else 'interactive'}）", "source_ref": src_ref},
                evidence,
                after={"executor_id": self.actor.principal_id, "session_id": session_id, "attached": True},
            )

        # 1. Idempotent reuse if this session_id already promoted a non-cancelled task
        if not task_id and session_id:
            prev = self.c.execute(
                """SELECT t.id FROM task_events e
                   JOIN tasks t ON t.workspace_id=e.workspace_id AND t.id=e.task_id
                   WHERE e.workspace_id=? AND e.actor_id=? AND e.kind IN ('created','session_promoted') AND e.source_ref=?
                     AND t.state <> 'CANCELLED'
                   ORDER BY e.recorded_at DESC LIMIT 1""",
                (self.ws, self.actor.principal_id, src_ref),
            ).fetchone()
            if prev is not None:
                task_id = prev["id"]
                reused = True

        if not reused:
            # Rate limit per executor per hour
            recent_n = self.c.execute(
                """SELECT COUNT(DISTINCT task_id) FROM task_events
                   WHERE workspace_id=? AND actor_id=? AND kind IN ('created','session_promoted')
                     AND source_ref LIKE ? AND recorded_at>=?""",
                (self.ws, self.actor.principal_id, f"session-promote:{self.actor.principal_id}:%", one_hour_ago),
            ).fetchone()[0]
            if int(recent_n or 0) >= 12:
                raise InvalidOperation("会话自动升格建单已达每小时上限（12单），请稍后再试或复用已有业务单")

            owner_id = self.s._workspace(self.c, self.ws)["owner_id"]
            full_goal = f"[由 {self.actor.principal_id} 交互会话升格建单]\n{goal}".strip() if goal else f"[由 {self.actor.principal_id} 交互会话升格建单]"
            create_res = self.op_create_task({
                "title": title,
                "goal": full_goal,
                "next_action": _text(op.get("next_action"), "next_action") or reason or "完成交付物整理并提交审单",
                "state": "DOING",
                "priority": priority,
                "step_kind": "deliverable",
                "project_id": project_id,
                "assignee_id": owner_id,
                "reason": reason or f"由交互会话 {session_id[:12] if session_id else ''} 自动升格为正式业务单",
                "source_ref": src_ref,
            }, evidence)
            task_id = create_res["task_id"]

            profile = self.c.execute(
                "SELECT * FROM delegation_profiles WHERE workspace_id=? AND work_class=? AND status='active'",
                (self.ws, REPORT_WORK_CLASS),
            ).fetchone()
            if profile is None:
                profile = self.c.execute(
                    "SELECT * FROM delegation_profiles WHERE workspace_id=? AND status='active' ORDER BY rowid LIMIT 1",
                    (self.ws,),
                ).fetchone()
            if profile is None:
                raise InvalidOperation("no active delegation profile for session promotion")
            self.c.execute(
                """INSERT INTO task_responsibilities(workspace_id,task_id,current_executor_id,profile_id,work_class,
                     autonomy_level,effective_allowed_actions_json,effective_reversible_actions_json,
                     effective_review_actions_json,effective_approval_conditions_json,profile_version,
                     updated_by_principal_id,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.ws, task_id, self.actor.principal_id, profile["id"], profile["work_class"], "agent_supervised",
                 profile["allowed_actions_json"], profile["reversible_actions_json"],
                 profile["review_actions_json"], profile["mandatory_approval_conditions_json"],
                 profile["version"], self.actor.principal_id, self.now),
            )
            self.c.execute(
                """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,to_actor_id,
                     to_autonomy_level,profile_id,profile_version,actor_id,reason,occurred_at,recorded_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.s._new_id("resp"), self.ws, task_id, "delegated", self.actor.principal_id, self.actor.principal_id,
                 "agent_supervised", profile["id"], profile["version"], self.actor.principal_id,
                 reason or "交互会话升格并自认领", self.now, self.now),
            )

        # 2. Ensure an active leased assignment exists for this executor (never passes through pending)
        existing_wake = self.c.execute(
            """SELECT id FROM wake_events
               WHERE workspace_id=? AND task_id=? AND status='leased'
                 AND origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
               ORDER BY updated_at DESC LIMIT 1""",
            (self.ws, task_id),
        ).fetchone()
        if existing_wake is not None:
            wake_id = existing_wake["id"]
            self.c.execute(
                "UPDATE wake_events SET lease_until=?, updated_at=? WHERE workspace_id=? AND id=?",
                (lease_until, self.now, self.ws, wake_id),
            )
        else:
            rrow = self.c.execute(
                "SELECT version FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                (self.ws, task_id),
            ).fetchone()
            resp_ver = int(rrow["version"]) if rrow else 1
            wake_id = self.s._new_id("wake")
            ev_id = self.event(
                task_id, "session_promoted",
                {"reason": reason or "交互会话升格为正式业务单并签发认领", "source_ref": src_ref},
                evidence,
                after={"executor_id": self.actor.principal_id, "session_id": session_id, "reused": reused},
            )
            self.c.execute(
                """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,
                     status,host_run_ref,lease_until,created_at,updated_at)
                   VALUES(?,?,?,'workbench.assignment',?,'responsibility_changed',?,'leased',?,?,?,?)""",
                (wake_id, self.ws, task_id, ev_id, src_ref,
                 f"executor:{self.actor.principal_id}:{resp_ver}",
                 lease_until, self.now, self.now),
            )

        # 3. Link child / verification subtasks cleanly into this task's timeline & dependencies
        linked_children: list[dict[str, str]] = []
        for cid in child_ids:
            if cid == task_id or self._is_standing_card(cid):
                continue
            crow = self.c.execute(
                "SELECT id, title, state FROM tasks WHERE workspace_id=? AND id=?",
                (self.ws, cid),
            ).fetchone()
            if crow is None:
                continue
            already_dep = self.c.execute(
                """SELECT id FROM dependencies
                   WHERE workspace_id=? AND task_id=? AND related_task_id=?""",
                (self.ws, task_id, cid),
            ).fetchone()
            if already_dep is None:
                dep_id = self.s._new_id("dep")
                dep_status = "resolved" if crow["state"] == "DONE" else "open"
                self.c.execute(
                    """INSERT INTO dependencies(id,workspace_id,task_id,kind,awaited_outcome,
                         responsible_principal_id,related_task_id,status,resolved_source_ref,created_at,resolved_at)
                       VALUES(?,?,?,'prerequisite_task',?,?,?,?,?,?,?)""",
                    (dep_id, self.ws, task_id, f"关联子单：{crow['title']}",
                     self.actor.principal_id, cid, dep_status,
                     src_ref if dep_status == "resolved" else None,
                     self.now, self.now if dep_status == "resolved" else None),
                )
                self.event(
                    task_id, "subtask_linked",
                    {"reason": f"将子单/实测单《{crow['title']}》纳入本单时间线", "source_ref": src_ref},
                    evidence,
                    after={"child_task_id": cid, "child_title": crow["title"], "child_state": crow["state"], "dependency_id": dep_id},
                )
                self.event(
                    cid, "linked_to_parent",
                    {"reason": f"作为子单纳入主线任务《{title}》({task_id})", "source_ref": src_ref},
                    evidence,
                    after={"parent_task_id": task_id, "parent_title": title},
                )
            linked_children.append({"task_id": cid, "title": crow["title"], "state": crow["state"]})

        # Surface any similar active tasks so Agents can notice merge opportunities immediately
        similar_active: list[dict[str, str]] = []
        if not attached:
            sim_rows = self.c.execute(
                """SELECT id, title, state, project_id FROM tasks
                   WHERE workspace_id=? AND id<>? AND state NOT IN ('DONE','CANCELLED')
                     AND title NOT LIKE '% 开发进度'
                     AND (? IS NULL OR project_id=?)
                   ORDER BY updated_at DESC LIMIT 30""",
                (self.ws, task_id, project_id, project_id),
            ).fetchall()
            title_tokens = {t for t in re.split(r"[\s/_,，。、：:()（）\-]+", title.lower()) if len(t) >= 2}
            for sr in sim_rows:
                st_low = (sr["title"] or "").lower()
                if (project_id and sr["project_id"] == project_id) or (
                    title_tokens and any(tok in st_low for tok in title_tokens)
                ):
                    similar_active.append({"task_id": sr["id"], "title": sr["title"], "state": sr["state"]})
                if len(similar_active) >= 5:
                    break

        return {
            "ok": True,
            "task_id": task_id,
            "assignment_id": wake_id,
            "reused": reused,
            "attached": attached,
            "linked_children": linked_children,
            "similar_active_tasks": similar_active,
            "executor_id": self.actor.principal_id,
        }

    def op_executor_merge_tasks(self, op: dict, evidence: str) -> dict:
        """Controlled self-owned duplicate/draft task merge by an executor (Phase 2).

        Guardrails:
        - Executor channel only; neither source nor target may be a standing card or DONE/CANCELLED.
        - Source task must be owned by this executor (active responsibility == actor, or created by actor
          with no other active executor) and have ZERO ACCEPTED deliverables.
        - Cross-project merges (both tasks have distinct non-null project_id) are refused and routed
          to owner / secretary triage.
        - Open deliverables matching target's artifact_slot or (title, kind) coalesce into a bumped
          revision on target while superseding stale pending review wakes.
        """
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        source_id = _text(op.get("source_task_id") or op.get("task_id"), "source_task_id", required=True).strip()
        target_id = _text(op.get("target_task_id"), "target_task_id", required=True).strip()
        if source_id == target_id:
            raise InvalidOperation("cannot merge a task into itself", field="target_task_id")
        if self._is_standing_card(source_id) or self._is_standing_card(target_id):
            raise InvalidOperation("standing progress cards cannot participate in task merges")

        source = self.c.execute(
            "SELECT * FROM tasks WHERE workspace_id=? AND id=?", (self.ws, source_id)
        ).fetchone()
        target = self.c.execute(
            "SELECT * FROM tasks WHERE workspace_id=? AND id=?", (self.ws, target_id)
        ).fetchone()
        if source is None:
            raise NotFound("source_task_id not found")
        if target is None:
            raise NotFound("target_task_id not found")
        if source["state"] in ("DONE", "CANCELLED"):
            raise InvalidOperation("source task is already closed/cancelled", field="source_task_id")
        if target["state"] in ("DONE", "CANCELLED"):
            raise InvalidOperation("target task is already closed/cancelled; cannot merge into it", field="target_task_id")
        if source["project_id"] and target["project_id"] and source["project_id"] != target["project_id"]:
            raise Forbidden("跨项目合单需由老板或秘书体检确认，执行 Agent 仅可合并同项目或未归类草稿单")

        # Ownership guardrail: source must belong to this executor
        resp = self.c.execute(
            "SELECT current_executor_id FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
            (self.ws, source_id),
        ).fetchone()
        if resp is not None:
            if resp["current_executor_id"] != self.actor.principal_id:
                raise Forbidden(
                    f"源任务归属 {resp['current_executor_id']}，执行 Agent 仅可合流自己名下未签收单；跨执行器合单请走提案或交秘书体检"
                )
        else:
            created_by = self.c.execute(
                "SELECT actor_id FROM task_events WHERE workspace_id=? AND task_id=? AND kind IN ('created','session_promoted') ORDER BY recorded_at ASC LIMIT 1",
                (self.ws, source_id),
            ).fetchone()
            if created_by is None or created_by["actor_id"] != self.actor.principal_id:
                raise Forbidden("源任务不是你名下的单，无法直接合流，请走合单提案或交秘书体检")

        # Unaccepted guardrail: source must have zero ACCEPTED deliverables
        accepted_cnt = self.c.execute(
            "SELECT COUNT(*) FROM deliverables WHERE workspace_id=? AND task_id=? AND status='ACCEPTED'",
            (self.ws, source_id),
        ).fetchone()[0]
        if int(accepted_cnt or 0) > 0:
            raise Forbidden("源任务包含老板已签收交付物，禁止执行 Agent 直接合并，请交老板或秘书体检处理")

        reason = _text(op.get("reason"), "reason").strip()[:400] or f"同项目/同主题重复单合流至《{target['title']}》"
        moved: dict[str, int] = {}
        coalesced_deliverables: list[dict[str, Any]] = []

        # Relocate or coalesce source deliverables (same artifact_slot or title+kind -> bump target revision & supersede stale reviews)
        src_dlvs = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND task_id=? ORDER BY updated_at ASC",
            (self.ws, source_id),
        ).fetchall()
        moved_dlv_count = 0
        for sd in src_dlvs:
            if sd["status"] == "REJECTED":
                continue
            tgt_match = None
            if sd["artifact_slot"]:
                tgt_match = self.c.execute(
                    """SELECT * FROM deliverables WHERE workspace_id=? AND task_id=? AND artifact_slot=?
                         AND status NOT IN ('ACCEPTED','REJECTED') ORDER BY updated_at DESC LIMIT 1""",
                    (self.ws, target_id, sd["artifact_slot"]),
                ).fetchone()
            if tgt_match is None:
                tgt_match = self.c.execute(
                    """SELECT * FROM deliverables WHERE workspace_id=? AND task_id=? AND title=? AND kind=?
                         AND status NOT IN ('ACCEPTED','REJECTED') ORDER BY updated_at DESC LIMIT 1""",
                    (self.ws, target_id, sd["title"], sd["kind"]),
                ).fetchone()
            if tgt_match is not None:
                new_rev = max(int(tgt_match["revision"]), int(sd["revision"])) + 1
                self.c.execute(
                    """UPDATE deliverables SET artifact_ref=?, revision=?, status='SUBMITTED',
                         boss_why=COALESCE(NULLIF(?,''), boss_why),
                         boss_what=COALESCE(NULLIF(?,''), boss_what),
                         boss_blocker=?,
                         boss_verify=COALESCE(NULLIF(?,''), boss_verify),
                         boss_summary=COALESCE(NULLIF(?,''), boss_summary),
                         verify_hint=COALESCE(NULLIF(?,''), verify_hint),
                         review_status='none', review_executor_id=NULL,
                         submitted_at=?, version=version+1, updated_at=?
                       WHERE workspace_id=? AND id=?""",
                    (sd["artifact_ref"], new_rev, sd["boss_why"] or "", sd["boss_what"] or "",
                     sd["boss_blocker"] or "", sd["boss_verify"] or "",
                     sd["boss_summary"] or "", sd["verify_hint"] or "",
                     self.now, self.now, self.ws, tgt_match["id"]),
                )
                self._supersede_deliverable_reviews(deliverable_id=tgt_match["id"], reset_status=False)
                self._supersede_deliverable_reviews(deliverable_id=sd["id"], reset_status=False)
                self.c.execute(
                    """UPDATE deliverables SET status='REJECTED', acceptance_source_ref=?, version=version+1, updated_at=?
                       WHERE workspace_id=? AND id=?""",
                    (f"coalesced_into:{tgt_match['id']}:v{new_rev}", self.now, self.ws, sd["id"]),
                )
                coalesced_deliverables.append({
                    "from_deliverable_id": sd["id"],
                    "into_deliverable_id": tgt_match["id"],
                    "new_revision": new_rev,
                    "artifact_slot": tgt_match["artifact_slot"] or sd["artifact_slot"],
                    "title": tgt_match["title"],
                    "artifact_ref": sd["artifact_ref"],
                    "summary": sd["boss_what"] or sd["boss_summary"] or tgt_match["boss_what"] or tgt_match["boss_summary"] or "",
                })
            else:
                self.c.execute(
                    "UPDATE deliverables SET task_id=?, updated_at=? WHERE workspace_id=? AND id=?",
                    (target_id, self.now, self.ws, sd["id"]),
                )
                moved_dlv_count += 1
        moved["deliverables"] = moved_dlv_count
        moved["coalesced_deliverables"] = len(coalesced_deliverables)
        moved["checkpoints"] = self.c.execute(
            "UPDATE work_checkpoints SET task_id=? WHERE workspace_id=? AND task_id=?",
            (target_id, self.ws, source_id),
        ).rowcount
        moved["commitments"] = self.c.execute(
            "UPDATE commitments SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=?",
            (target_id, self.now, self.ws, source_id),
        ).rowcount
        moved["reminders"] = self.c.execute(
            "UPDATE reminders SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=? AND status='scheduled'",
            (target_id, self.now, self.ws, source_id),
        ).rowcount
        moved["dependencies"] = self.c.execute(
            """UPDATE dependencies SET task_id=? WHERE workspace_id=? AND task_id=?
                 AND COALESCE(related_task_id,'')<>?""",
            (target_id, self.ws, source_id, target_id),
        ).rowcount

        from .memory_bridge import MemoryBridge

        src_tail_sb = MemoryBridge._latest_task_sb_id_conn(
            self.c, workspace_id=self.ws, task_id=source_id
        )
        tgt_tail_sb = MemoryBridge._latest_task_sb_id_conn(
            self.c, workspace_id=self.ws, task_id=target_id
        )
        moved["memory_links"] = self.c.execute(
            "UPDATE task_memory_links SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=?",
            (target_id, self.now, self.ws, source_id),
        ).rowcount
        moved["pending_memory_writes"] = self.c.execute(
            """UPDATE memory_write_retry SET task_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='pending'""",
            (target_id, self.now, self.ws, source_id),
        ).rowcount

        # Close open wake events and active responsibility on source task
        self.c.execute(
            """UPDATE wake_events SET status='completed', updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('pending','leased','deferred')""",
            (self.now, self.ws, source_id),
        )
        self.c.execute(
            """UPDATE task_responsibilities SET status='revoked', updated_by_principal_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='active'""",
            (self.actor.principal_id, self.now, self.ws, source_id),
        )
        # Cancel source and bump target version
        self.c.execute(
            "UPDATE tasks SET state='CANCELLED', version=version+1, updated_at=? WHERE workspace_id=? AND id=?",
            (self.now, self.ws, source_id),
        )
        self.c.execute(
            "UPDATE tasks SET version=version+1, updated_at=? WHERE workspace_id=? AND id=?",
            (self.now, self.ws, target_id),
        )
        self.event(
            source_id, "task_merged",
            {"reason": reason, "source_ref": f"executor-merge:{target_id}"},
            evidence,
            after={"merged_into": target_id, "target_title": target["title"], "moved": moved,
                   "coalesced_deliverables": coalesced_deliverables},
        )
        self.event(
            target_id, "task_merged_in",
            {"reason": f"合入重复单《{source['title']}》：{reason}", "source_ref": f"executor-merge:{source_id}"},
            evidence,
            after={"merged_from": source_id, "source_title": source["title"], "moved": moved,
                   "coalesced_deliverables": coalesced_deliverables},
        )
        return {
            "ok": True,
            "merged": True,
            "source_task_id": source_id,
            "target_task_id": target_id,
            "moved": moved,
            "coalesced_deliverables": coalesced_deliverables,
            "memory_merge_context": {
                "source_title": source["title"],
                "target_title": target["title"],
                "reason": reason,
                "src_tail_sb": src_tail_sb,
                "tgt_tail_sb": tgt_tail_sb,
                "moved_memory_links": moved["memory_links"],
            },
            "executor_id": self.actor.principal_id,
        }

    def op_executor_interactive_close(self, op: dict, evidence: str) -> dict:
        """Record an interactive, owner-confirmed stint directly to the WorkBench timeline & close it,
        without creating redundant deliverable review / boss sign-off cards (Phase 2).

        Hard guardrails:
        - Executor channel ONLY; MUST come from a non-headless interactive session
          (`interactive_channel=True` and `is_headless` falsy).
        - Requires explicit `confirm_evidence` (>= 4 chars) stating how the owner confirmed on the spot.
        - Never bypasses existing unaccepted formal deliverables on the target task.
        - Records full audit event with `close_mode='interactive_confirmed'` so the owner can 1-click undo/reopen.
        """
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        if op.get("is_headless") or not op.get("interactive_channel"):
            raise Forbidden(
                "仅限非无头交互会话且老板现场确认后才可直接记入时间线结单；后台无头 Run 严禁跳过审单自结案"
            )
        confirm_evidence = _text(op.get("confirm_evidence"), "confirm_evidence", required=True).strip()[:400]
        if len("".join(confirm_evidence.split())) < 4:
            raise InvalidOperation("confirm_evidence 太简略，请写明老板现场确认的依据（至少 4 字）", field="confirm_evidence")
        done = _text(op.get("done"), "done", required=True).strip()[:1200]
        summary = _text(op.get("summary"), "summary", required=True).strip()[:2000]
        if len("".join(done.split())) < 4 or len("".join(summary.split())) < 4:
            raise InvalidOperation("done 与 summary 均至少 4 字，请用简洁中文大白话概括结果与过程", field="done")
        session_id = _text(op.get("session_id"), "session_id").strip()[:120]
        project_id = _text(op.get("project_id"), "project_id").strip() or None
        task_id = _text(op.get("task_id"), "task_id").strip()
        assignment_id = _text(op.get("assignment_id"), "assignment_id").strip()
        title = _text(op.get("title"), "title").strip()[:300]
        src_ref = f"interactive-confirm:{self.actor.principal_id}:{session_id or self.s._new_id('ic')}"

        if assignment_id and not task_id:
            wrow = self.c.execute(
                "SELECT task_id FROM wake_events WHERE workspace_id=? AND id=?",
                (self.ws, assignment_id),
            ).fetchone()
            if wrow is None:
                raise NotFound("assignment_id not found")
            task_id = wrow["task_id"]

        created_new = False
        if task_id:
            if self._is_standing_card(task_id):
                raise InvalidOperation("严禁在设备聚合卡上直记结单，请传入正式业务单或新标题")
            trow = self.c.execute(
                "SELECT * FROM tasks WHERE workspace_id=? AND id=?", (self.ws, task_id)
            ).fetchone()
            if trow is None:
                raise NotFound("task_id not found")
            if trow["state"] == "CANCELLED":
                raise InvalidOperation("cannot close a cancelled task", field="task_id")
            if trow["state"] == "DONE":
                return {
                    "ok": True,
                    "task_id": task_id,
                    "state": "DONE",
                    "close_mode": trow["close_mode"],
                    "already_done": True,
                    "executor_id": self.actor.principal_id,
                }
            # Guardrail: if formal unaccepted deliverables already exist on this task, do NOT silently bypass them
            open_dlvs = self.c.execute(
                """SELECT COUNT(*) FROM deliverables WHERE workspace_id=? AND task_id=?
                     AND status NOT IN ('ACCEPTED','REJECTED')""",
                (self.ws, task_id),
            ).fetchone()[0]
            if int(open_dlvs or 0) > 0:
                raise InvalidOperation(
                    "该任务已有未签收的正式交付物，不能用交互直记结单绕过验收；请由老板签收或归档旧交付物"
                )
            # Ownership check: require an active task_responsibilities row owned by or leased to self.actor
            resp = self.c.execute(
                "SELECT current_executor_id FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                (self.ws, task_id),
            ).fetchone()
            if resp is None:
                raise Forbidden("该任务未指派给当前执行器，不能直接现场结单")
            if resp["current_executor_id"] != self.actor.principal_id:
                from .executors import is_pool_id
                if is_pool_id(resp["current_executor_id"]):
                    leased = self.c.execute(
                        """SELECT 1 FROM wake_events
                           WHERE workspace_id=? AND task_id=? AND status='leased' AND host_run_ref LIKE ?""",
                        (self.ws, task_id, f"executor:{self.actor.principal_id}:%"),
                    ).fetchone()
                    if leased is None:
                        raise Forbidden(f"该任务当前归属 {resp['current_executor_id']} 且未由你认领租约，不能直接现场结单")
                else:
                    raise Forbidden(f"该任务当前归属 {resp['current_executor_id']}，不能由你直接现场结单")
            title = title or trow["title"]
        else:
            if len(title) < 3:
                raise InvalidOperation("未传 task_id 时必须提供至少 3 字的 title", field="title")
            if title.endswith(" 开发进度"):
                raise InvalidOperation("title must not end with ' 开发进度'", field="title")
            owner_id = self.s._workspace(self.c, self.ws)["owner_id"]
            created = self.op_create_task({
                "title": title,
                "goal": _text(op.get("goal"), "goal").strip()[:1200] or done[:400],
                "state": "DOING",
                "priority": max(0, min(4, int(op.get("priority", 2)))),
                "step_kind": "internal_step",
                "project_id": project_id,
                "assignee_id": owner_id,
                "reason": f"交互现场确认直记时间线（{confirm_evidence[:120]}）",
                "source_ref": src_ref,
            }, evidence)
            task_id = created["task_id"]
            created_new = True

        # Close open executor wake events & mark task DONE with close_mode='interactive_confirmed'
        self.c.execute(
            """UPDATE wake_events SET status='completed', updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('pending','leased','deferred')
                 AND origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')""",
            (self.now, self.ws, task_id),
        )
        self.c.execute(
            """UPDATE tasks SET state='DONE', close_mode='interactive_confirmed',
                 confirmed_context_ref=?, completed_at=?, version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (src_ref, self.now, self.now, self.ws, task_id),
        )
        ev_id = self.event(
            task_id, "interactive_confirmed_close",
            {"reason": f"【现场确认已收口】{done}\n过程：{summary}\n确认依据：{confirm_evidence}",
             "source_ref": src_ref},
            evidence,
            after={
                "close_mode": "interactive_confirmed",
                "done": done,
                "summary": summary,
                "confirm_evidence": confirm_evidence,
                "session_id": session_id,
                "created_new": created_new,
                "reversible_by_owner": True,
            },
        )
        return {
            "ok": True,
            "task_id": task_id,
            "title": title,
            "state": "DONE",
            "close_mode": "interactive_confirmed",
            "created_new": created_new,
            "event_id": ev_id,
            "no_signoff_card": True,
            "executor_id": self.actor.principal_id,
        }

    def op_reopen_interactive_close(self, op: dict, evidence: str) -> dict:
        """Owner 1-click undo/reopen for a task closed via `interactive_confirmed`."""
        self.owner_only("reopen interactive close", op)
        task_id = _text(op.get("task_id"), "task_id", required=True).strip()
        trow = self.c.execute(
            "SELECT * FROM tasks WHERE workspace_id=? AND id=?", (self.ws, task_id)
        ).fetchone()
        if trow is None:
            raise NotFound("task not found")
        if trow["state"] != "DONE":
            raise InvalidOperation("task is not DONE", field="task_id")
        target_state = str(op.get("to_state") or "READY").strip().upper()
        if target_state not in ("READY", "DOING"):
            raise InvalidOperation("to_state must be READY or DOING", field="to_state")
        reason = _text(op.get("reason"), "reason").strip()[:400] or "老板撤销现场确认结单，重新打开核查"
        self.c.execute(
            """UPDATE tasks SET state=?, close_mode='standard', completed_at=NULL,
                 version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (target_state, self.now, self.ws, task_id),
        )
        ev_id = self.event(
            task_id, "interactive_close_reopened",
            {"reason": reason, "source_ref": f"owner-reopen:{task_id}"},
            evidence,
            before={"state": "DONE", "close_mode": trow["close_mode"]},
            after={"state": target_state, "close_mode": "standard"},
        )
        return {
            "ok": True,
            "task_id": task_id,
            "state": target_state,
            "close_mode": "standard",
            "event_id": ev_id,
        }

    def op_request_deliverable_triage(self, op: dict, evidence: str) -> dict:
        """Owner triggers a lightweight read-only Agent to audit pending deliverables for obsolete/mergeable items."""
        from .executors import POOL_REVIEW
        from .reviews import pick_reviewer, workspace_review_policy
        self.owner_only("request deliverable triage", op)
        existing = self.c.execute(
            """SELECT id, wake_event_id FROM deliverable_triage_reports
               WHERE workspace_id=? AND status='pending' ORDER BY created_at DESC LIMIT 1""",
            (self.ws,),
        ).fetchone()
        if existing is not None:
            return {"report_id": existing["id"], "wake_event_id": existing["wake_event_id"], "already_pending": True}
        first_dlv = self.c.execute(
            """SELECT d.task_id FROM deliverables d
               JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
               WHERE d.workspace_id=? AND d.status NOT IN ('ACCEPTED','REJECTED')
                 AND t.state NOT IN ('DONE','CANCELLED')
               ORDER BY d.updated_at DESC LIMIT 1""",
            (self.ws,),
        ).fetchone()
        if first_dlv is None:
            raise InvalidOperation("当前没有待验收的交付物，无需体检")
        rp = workspace_review_policy(self.c, self.ws)
        pool_cands = rp.project_device_priorities.get(POOL_REVIEW) or rp.project_device_priorities.get("__reviewer__")
        reviewer_id = pick_reviewer(
            self.c, self.ws, exclude_principal=None,
            preferred=op.get("reviewer_id"),
            priority_candidates=pool_cands,
            now=self.now,
        )
        if reviewer_id is None:
            raise InvalidOperation("还没有注册可用的审核 Agent（请先 register-executor reviewer）")
        report_id = self.s._new_id("trg")
        wake_id = self.s._new_id("wake")
        target_pool = POOL_REVIEW if reviewer_id == POOL_REVIEW else None
        actual_reviewer = reviewer_id
        if reviewer_id == POOL_REVIEW:
            from .executors import roster
            cands = roster(self.c, self.ws)
            actual_reviewer = cands[0][0] if cands else "reviewer"
        self.c.execute(
            """INSERT INTO deliverable_triage_reports(id,workspace_id,wake_event_id,reviewer_principal_id,
                 status,summary,recommendations_json,created_at)
               VALUES(?,?,?,?,'pending','','[]',?)""",
            (report_id, self.ws, wake_id, actual_reviewer, self.now),
        )
        self.c.execute(
            """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,
                 deferred_ref,status,target_pool,created_at,updated_at)
               VALUES(?,?,?,'workbench.triage',?,'responsibility_changed',?,?,'pending',?,?,?)""",
            (wake_id, self.ws, first_dlv["task_id"], f"triage:{report_id}",
             op.get("source_ref") or f"owner-triage:{report_id}", report_id, target_pool, self.now, self.now),
        )
        return {"report_id": report_id, "wake_event_id": wake_id, "reviewer_id": actual_reviewer}

    def op_executor_submit_triage(self, op: dict, evidence: str) -> dict:
        """Lightweight triage Agent submits structured obsolete/mergeable/accept recommendations."""
        from .executors import triage_assignment
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = triage_assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        report_id = job["report_id"]
        summary = _text(op.get("summary"), "summary", required=True)[:600]
        raw_recs = op.get("recommendations")
        if not isinstance(raw_recs, list):
            raise InvalidOperation("recommendations must be a list", field="recommendations")
        allowed_actions = ("merge", "supersede", "accept", "keep")
        clean_recs: list[dict[str, str]] = []
        for entry in raw_recs[:60]:
            if not isinstance(entry, dict):
                continue
            did = str(entry.get("deliverable_id") or "").strip()
            tid = str(entry.get("task_id") or "").strip()
            act = str(entry.get("action") or "keep").strip().lower()
            if not did or act not in allowed_actions:
                continue
            if not tid:
                drow = self.c.execute(
                    "SELECT task_id FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
                ).fetchone()
                tid = drow["task_id"] if drow else ""
            if not tid:
                continue
            clean_recs.append({
                "deliverable_id": did,
                "task_id": tid,
                "action": act,
                "target_task_id": str(entry.get("target_task_id") or "").strip(),
                "reason": str(entry.get("reason") or "").strip()[:200],
            })
        raw_model = op.get("reviewer_model")
        reviewer_model = (str(raw_model).strip()[:120] or None) if raw_model is not None else None
        self.c.execute(
            """UPDATE deliverable_triage_reports
               SET status='open', summary=?, recommendations_json=?, reviewer_model=?,
                   reviewer_principal_id=?, completed_at=?
               WHERE workspace_id=? AND id=?""",
            (summary, _dumps(clean_recs), reviewer_model, self.actor.principal_id, self.now, self.ws, report_id),
        )
        self.c.execute(
            """UPDATE wake_events SET status='completed', host_run_ref=?, lease_until=NULL, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (f"review:{self.actor.principal_id}:triage:{report_id}:done", self.now, self.ws, job["id"]),
        )
        from .executors import clear_active_run
        clear_active_run(self.c, self.ws, job["id"])
        self._enqueue_owner_notice(
            job["task_id"],
            f"[待验收批量体检完成]\n{summary}\n打开 WorkBench 首页即可一键执行推荐清理。",
            dedupe_key=f"triage-done:{report_id}",
            kind="triage_ready",
        )
        return {"report_id": report_id, "recommendation_count": len(clean_recs), "status": "open"}

    def op_resolve_triage_report(self, op: dict, evidence: str) -> dict:
        self.owner_only("resolve triage report", op)
        rid = str(op.get("report_id") or "").strip()
        new_st = str(op.get("status") or "dismissed").strip().lower()
        if new_st not in ("applied", "dismissed"):
            raise InvalidOperation("status must be applied or dismissed", field="status")
        row = self.c.execute(
            "SELECT id, wake_event_id FROM deliverable_triage_reports WHERE workspace_id=? AND id=?",
            (self.ws, rid),
        ).fetchone()
        if row is None:
            raise NotFound("triage report not found")
        self.c.execute(
            "UPDATE deliverable_triage_reports SET status=?, resolved_at=? WHERE workspace_id=? AND id=?",
            (new_st, self.now, self.ws, rid),
        )
        if row["wake_event_id"]:
            self.c.execute(
                "UPDATE wake_events SET status='completed', lease_until=NULL, updated_at=? WHERE workspace_id=? AND id=? AND status IN ('pending','leased')",
                (self.now, self.ws, row["wake_event_id"]),
            )
        return {"report_id": rid, "status": new_st}

    def _wait_on_delegate(self, parent_job, child_id: str, target: str, title: str, evidence: str) -> dict:
        """The delegating Run pauses on its own task until the delegate finishes: a prerequisite_task
        dependency links parent -> child, the parent's wake is deferred (like ask_human), and the child's
        final report wakes the parent again with the child's result (see _resume_delegators)."""
        parent = self.c.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?",
                                (self.ws, parent_job["task_id"])).fetchone()
        if parent is None or parent["state"] in ("DONE", "CANCELLED"):
            return {}
        self.touched.setdefault(parent["id"], parent["version"])
        dep_id = self.s._new_id("dep")
        target_row = self.c.execute("SELECT display_name FROM principals WHERE id=?", (target,)).fetchone()
        holder = (target_row["display_name"] if target_row else target)[:80]
        awaited = f"等 {holder} 完成子任务：{title}"[:400]
        self.c.execute(
            """INSERT INTO dependencies(id,workspace_id,task_id,kind,awaited_outcome,
                 responsible_principal_id,related_task_id,holder_name,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (dep_id, self.ws, parent["id"], "prerequisite_task", awaited, target, child_id, holder, self.now))
        src = {"reason": awaited, "source_ref": parent_job["id"]}
        self.event(parent["id"], "dependency_added", src, evidence,
                   after={"dependency_id": dep_id, "kind": "prerequisite_task", "related_task_id": child_id,
                          "responsible_principal_id": target, "awaited_outcome": awaited})
        next_action = f"子任务完成后自动唤醒继续：{title}"
        self.c.execute("UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?", (next_action, self.ws, parent["id"]))
        if parent["state"] != "WAITING":
            self.c.execute("UPDATE tasks SET state='WAITING' WHERE workspace_id=? AND id=?", (self.ws, parent["id"]))
            self.event(parent["id"], "state_changed", src, evidence,
                       before={"state": parent["state"]}, after={"state": "WAITING"})
        if parent_job["status"] in ("leased", "unknown", "pending"):
            self.c.execute("""UPDATE wake_events SET status='deferred', deferred_ref=?, lease_until=NULL, updated_at=?
                              WHERE workspace_id=? AND id=?""", (child_id, self.now, self.ws, parent_job["id"]))
        return {"parent_task_id": parent["id"], "parent_dependency_id": dep_id, "parent_status": "deferred"}

    def _unlock_dependent_tasks(
        self,
        completed_task_id: str,
        *,
        source_ref: str,
        evidence: str,
        summary: str = "",
    ) -> list[dict[str, Any]]:
        """Dependency-driven self-loop unlocker (ADR-0007).

        Resolves open `prerequisite_task` dependencies pointing at `completed_task_id`, rolls up
        progress summary onto waiting parent/downstream tasks, and whenever a downstream task has
        zero remaining open dependencies and is in BLOCKED / INBOX / WAITING, moves it to READY
        and enqueues a `workbench.assignment` wake event if it has an active Agent executor.
        """
        unlocked: list[dict[str, Any]] = []
        deps = self.c.execute(
            """SELECT id, task_id FROM dependencies
               WHERE workspace_id=? AND kind='prerequisite_task'
                 AND related_task_id=? AND status='open'
               ORDER BY created_at, id""",
            (self.ws, completed_task_id),
        ).fetchall()
        for dep in deps:
            downstream = self.c.execute(
                "SELECT * FROM tasks WHERE workspace_id=? AND id=?",
                (self.ws, dep["task_id"]),
            ).fetchone()
            if downstream is None or downstream["state"] in ("DONE", "CANCELLED"):
                continue
            ds_id = downstream["id"]
            self.touched.setdefault(ds_id, downstream["version"])
            dep_op = {"source_ref": source_ref, "reason": summary or "前置任务已完成/通过合规核验"}
            self.c.execute(
                "UPDATE dependencies SET status='resolved', resolved_source_ref=?, resolved_at=? WHERE id=?",
                (source_ref, self.now, dep["id"]),
            )
            self.c.execute(
                """UPDATE reminders SET status='cancelled', updated_at=?
                   WHERE workspace_id=? AND status='scheduled' AND dependency_id=?""",
                (self.now, self.ws, dep["id"]),
            )
            self.event(
                ds_id, "dependency_resolved", dep_op, evidence,
                before={"status": "open"},
                after={"dependency_id": dep["id"], "status": "resolved", "related_task_id": completed_task_id},
            )
            if summary:
                prev_sum = (downstream["done_summary"] or "").strip()
                rollup = prepend_done_summary(prev_sum, summary)
                self.c.execute(
                    "UPDATE tasks SET done_summary=? WHERE workspace_id=? AND id=?",
                    (rollup, self.ws, ds_id),
                )

            still_open = self.c.execute(
                "SELECT 1 FROM dependencies WHERE workspace_id=? AND task_id=? AND status='open' LIMIT 1",
                (self.ws, ds_id),
            ).fetchone()
            if still_open is not None:
                continue

            prev_state = downstream["state"]
            wake_id = None
            if prev_state in ("BLOCKED", "INBOX", "WAITING"):
                self.c.execute(
                    "UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                    (self.ws, ds_id),
                )
                self.event(
                    ds_id, "state_changed",
                    {"reason": "前置依赖已全部满足，自动解锁为待开工", "source_ref": source_ref},
                    evidence, before={"state": prev_state}, after={"state": "READY"},
                )
                unlock_ev = self.event(
                    ds_id, "dependency_auto_unlocked", dep_op, evidence,
                    after={"unlocked_by_task_id": completed_task_id, "dependency_id": dep["id"],
                           "prev_state": prev_state, "state": "READY"},
                )
                if self._has_active_agent_executor(ds_id):
                    wake_id = self._notify_executor(
                        ds_id, unlock_ev, "responsibility_changed", origin="workbench.assignment"
                    )
                unlocked.append({
                    "task_id": ds_id,
                    "prev_state": prev_state,
                    "state": "READY",
                    "wake_event_id": wake_id,
                })
            elif prev_state == "READY" and self._has_active_agent_executor(ds_id):
                has_live_wake = self.c.execute(
                    """SELECT 1 FROM wake_events
                       WHERE workspace_id=? AND task_id=?
                         AND origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
                         AND status IN ('pending','leased')
                       LIMIT 1""",
                    (self.ws, ds_id),
                ).fetchone()
                if has_live_wake is None:
                    unlock_ev = self.event(
                        ds_id, "dependency_auto_unlocked", dep_op, evidence,
                        after={"unlocked_by_task_id": completed_task_id, "dependency_id": dep["id"],
                               "prev_state": prev_state, "state": "READY"},
                    )
                    wake_id = self._notify_executor(
                        ds_id, unlock_ev, "responsibility_changed", origin="workbench.assignment"
                    )
                    unlocked.append({
                        "task_id": ds_id,
                        "prev_state": prev_state,
                        "state": "READY",
                        "wake_event_id": wake_id,
                    })
        return unlocked

    def _resume_delegators(self, child_id: str, event_id: str, evidence: str) -> list[str]:
        """A delegated child finished: release every parent waiting on it and wake the parent's Agent."""
        woken = []
        deps = self.c.execute(
            """SELECT id, task_id FROM dependencies WHERE workspace_id=? AND kind='prerequisite_task'
               AND related_task_id=? AND status='open'""", (self.ws, child_id)).fetchall()
        for dep in deps:
            parent = self.c.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?",
                                    (self.ws, dep["task_id"])).fetchone()
            if parent is None:
                continue
            self.touched.setdefault(parent["id"], parent["version"])
            op = {"source_ref": f"workdesk://{self.ws}/tasks/{child_id}/{event_id}", "reason": "委派的子任务已完成"}
            self._release_wait(parent, dep["id"], op, evidence)
            if self._has_active_agent_executor(parent["id"]):
                ev = self.event(parent["id"], "delegate_completed", op, evidence,
                                after={"child_task_id": child_id, "dependency_id": dep["id"]})
                woken.append(self._notify_executor(parent["id"], ev, "agent_handoff", origin="workbench.resume"))
        return woken

    def op_set_focus(self, op: dict, evidence: str) -> dict:
        self.owner_only("set NOW/NEXT focus", op)
        slot = op.get("slot")
        if slot not in ("NOW", "NEXT1", "NEXT2"):
            raise InvalidOperation("slot must be NOW, NEXT1 or NEXT2", field="slot", allowed=list(("NOW", "NEXT1", "NEXT2")))
        previous = self.c.execute("SELECT task_id FROM task_focus WHERE workspace_id=? AND slot=?",
                                  (self.ws, slot)).fetchone()
        target = None
        if op.get("task_id") is not None:
            target = self.task(op, check_version=False)
            if target["state"] in ("DONE", "CANCELLED"):
                raise InvalidOperation("closed tasks cannot take a focus slot")
            self.c.execute("DELETE FROM task_focus WHERE workspace_id=? AND task_id=?", (self.ws, target["id"]))
        self.c.execute("DELETE FROM task_focus WHERE workspace_id=? AND slot=?", (self.ws, slot))
        if target is not None:
            self.c.execute("INSERT INTO task_focus(workspace_id,slot,task_id,actor_id,updated_at) VALUES(?,?,?,?,?)",
                           (self.ws, slot, target["id"], self.actor.principal_id, self.now))
        result = {"slot": slot, "task_id": target["id"] if target else None}
        if previous and previous["task_id"] and (target is None or previous["task_id"] != target["id"]):
            self.touched.setdefault(previous["task_id"], self.c.execute(
                "SELECT version FROM tasks WHERE workspace_id=? AND id=?",
                (self.ws, previous["task_id"])).fetchone()["version"])
            self.event(previous["task_id"], "focus_cleared", op, evidence, before={"slot": slot})
        if target is not None:
            result["event_id"] = self.event(target["id"], "focus_set", op, evidence, after={"slot": slot})
        return result

    # ------------------------------------------------------- waiting/reminders
    def op_add_dependency(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        kind = op.get("kind")
        if kind not in ("external_response", "prerequisite_task", "artifact", "permission", "other"):
            raise InvalidOperation("unsupported dependency kind", field="kind", allowed=list(("external_response", "prerequisite_task", "artifact", "permission", "other")))
        responsible = op.get("responsible_principal_id")
        if responsible is not None and self.c.execute(
                "SELECT 1 FROM principals WHERE id=?", (responsible,)).fetchone() is None:
            raise InvalidOperation("unknown responsible principal", field="responsible_principal_id")
        related = self.ref(op.get("related_task_id"))
        if related is not None:
            self.s._visible_task(self.c, self.actor, self.role, related)
        dep_id = self.s._new_id("dep")
        holder = _text(op.get("holder_name"), "holder_name")[:80] or None
        if holder is None and responsible is not None:
            row = self.c.execute("SELECT display_name FROM principals WHERE id=?", (responsible,)).fetchone()
            holder = row["display_name"] if row else None
        values = {"kind": kind, "awaited_outcome": _text(op.get("awaited_outcome"), "awaited_outcome", required=True),
                  "responsible_principal_id": responsible, "related_task_id": related, "holder_name": holder}
        self.c.execute(
            """INSERT INTO dependencies(id,workspace_id,task_id,kind,awaited_outcome,
                 responsible_principal_id,related_task_id,holder_name,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (dep_id, self.ws, task["id"], *values.values(), self.now))
        self.bind(op, dep_id)
        return {"task_id": task["id"], "dependency_id": dep_id,
                "event_id": self.event(task["id"], "dependency_added", op, evidence,
                                       after={"dependency_id": dep_id, **values})}

    def op_resolve_dependency(self, op: dict, evidence: str) -> dict:
        dep_id = self.ref(op.get("dependency_id"))
        dep = self.c.execute("SELECT * FROM dependencies WHERE workspace_id=? AND id=?",
                             (self.ws, dep_id)).fetchone()
        if dep is None:
            raise NotFound("dependency not found")
        task = self.task(dict(op, task_id=dep["task_id"]))
        if dep["status"] != "open":
            raise InvalidOperation("dependency is not open")
        status = op.get("resolution", "resolved")
        if status not in ("resolved", "cancelled"):
            raise InvalidOperation("resolution must be resolved or cancelled", field="resolution", allowed=list(("resolved", "cancelled")))
        if status == "resolved" and (evidence == "inferred" or not op.get("source_ref")):
            raise EvidenceRequired("resolving a dependency needs a non-inferred source_ref")
        self.c.execute("UPDATE dependencies SET status=?, resolved_source_ref=?, resolved_at=? WHERE id=?",
                       (status, op.get("source_ref"), self.now, dep_id))
        cancelled = self.c.execute(
            """UPDATE reminders SET status='cancelled', updated_at=? WHERE workspace_id=? AND status='scheduled'
               AND (dependency_id=? OR (task_id=? AND condition='if_still_waiting' AND NOT EXISTS (
                 SELECT 1 FROM dependencies d WHERE d.workspace_id=? AND d.task_id=? AND d.status='open')))""",
            (self.now, self.ws, dep_id, task["id"], self.ws, task["id"])).rowcount
        return {"task_id": task["id"], "dependency_id": dep_id, "reminders_cancelled": cancelled,
                "event_id": self.event(task["id"], "dependency_resolved", op, evidence,
                                       before={"status": "open"}, after={"dependency_id": dep_id, "status": status})}

    def op_set_reminder(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        if task["state"] in ("DONE", "CANCELLED"):
            raise InvalidOperation("closed tasks cannot get reminders")
        ws = self.s._workspace(self.c, self.ws)
        tz_name = op.get("timezone") or ws["timezone"]
        due_at = _local_to_utc(op.get("local_at"), tz_name)
        if due_at <= self.now:
            raise InvalidOperation("reminder must be in the future", field="local_at")
        dep_id = self.ref(op.get("dependency_id"))
        if dep_id is not None and self.c.execute(
                "SELECT 1 FROM dependencies WHERE workspace_id=? AND id=? AND task_id=? AND status='open'",
                (self.ws, dep_id, task["id"])).fetchone() is None:
            raise InvalidOperation("dependency_id must be an open dependency of this task")
        kind = op.get("kind", "followup")
        condition = op.get("condition", "if_still_waiting" if dep_id else "if_open")
        every, repeats = op.get("repeat_every_days"), op.get("max_repeats")
        if every is not None and (type(every) is not int or not 1 <= every <= 90
                                  or type(repeats) is not int or not 1 <= repeats <= 20):
            raise InvalidOperation("repeating follow-ups need repeat_every_days 1..90 and max_repeats 1..20")
        recipient = self.member(op.get("recipient_principal_id") or self.owner_id, "recipient_principal_id")
        if self.role_of(recipient) not in ("owner", "editor"):
            # Chasing an outsider is external communication: the owner must ask for it in a real message,
            # and it can only be about something that person asked for or is responsible for.
            self.owner_only("set a reminder that goes to someone outside the team", op)
            concerns = task["requester_id"] == recipient or self.c.execute(
                "SELECT 1 FROM dependencies WHERE workspace_id=? AND task_id=? AND responsible_principal_id=?",
                (self.ws, task["id"], recipient)).fetchone()
            if not concerns:
                raise Forbidden("an outside recipient can only be reminded about their own request or dependency")
        dedupe = op.get("dedupe_key") or f"{self.ws}:{task['id']}:{kind}:{due_at}:{dep_id or ''}:{recipient}"
        existing = self.c.execute("SELECT id,task_id,due_at FROM reminders WHERE dedupe_key=?", (dedupe,)).fetchone()
        if existing is not None:
            if (existing["task_id"], existing["due_at"]) != (task["id"], due_at):
                raise InvalidOperation("dedupe_key already used for another reminder")
            return {"task_id": task["id"], "reminder_id": existing["id"], "duplicate": True}
        reminder_id = self.s._new_id("rem")
        try:
            self.c.execute(
                """INSERT INTO reminders(id,workspace_id,task_id,dependency_id,due_at,timezone,kind,condition,
                     recipient_principal_id,dedupe_key,created_at,updated_at,repeat_every_days,repeats_left,series_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (reminder_id, self.ws, task["id"], dep_id, due_at, tz_name, kind, condition,
                 recipient, dedupe, self.now, self.now, every, (repeats - 1) if every else None,
                 reminder_id if every else None))
        except sqlite3.IntegrityError as exc:
            raise InvalidOperation(f"invalid reminder: {exc}") from exc
        self.bind(op, reminder_id)
        return {"task_id": task["id"], "reminder_id": reminder_id, "due_at": due_at,
                "event_id": self.event(task["id"], "reminder_set", op, evidence, after={
                    "reminder_id": reminder_id, "due_at": due_at, "local_at": op.get("local_at"),
                    "timezone": tz_name, "kind": kind, "condition": condition})}

    def op_cancel_reminder(self, op: dict, evidence: str) -> dict:
        rem_id = self.ref(op.get("reminder_id"))
        rem = self.c.execute("SELECT * FROM reminders WHERE workspace_id=? AND id=?", (self.ws, rem_id)).fetchone()
        if rem is None:
            raise NotFound("reminder not found")
        task = self.task(dict(op, task_id=rem["task_id"]))
        if rem["status"] != "scheduled":
            raise InvalidOperation(f"reminder is {rem['status']}, not scheduled")
        self.c.execute("UPDATE reminders SET status='cancelled', updated_at=? WHERE id=?", (self.now, rem_id))
        return {"task_id": task["id"], "reminder_id": rem_id,
                "event_id": self.event(task["id"], "reminder_cancelled", op, evidence, after={"reminder_id": rem_id})}

    def op_link_inbox(self, op: dict, evidence: str) -> dict:
        task = self.task(op, check_version=False)
        relation = op.get("relation", "context")
        try:
            self.c.execute("INSERT OR IGNORE INTO message_links(workspace_id,inbox_id,task_id,relation) VALUES(?,?,?,?)",
                           (self.ws, op.get("inbox_id"), task["id"], relation))
        except sqlite3.IntegrityError as exc:
            raise InvalidOperation("inbox message not found in this workspace or bad relation") from exc
        return {"task_id": task["id"], "event_id": self.event(
            task["id"], "source_linked", op, evidence, after={"inbox_id": op.get("inbox_id"), "relation": relation})}

    # ------------------------------------------------------- human in the loop
    def op_request_human_action(self, op: dict, evidence: str) -> dict:
        task = self.task(op, check_version=(self.role != "requester"))
        if self.role == "requester":
            assignee = self.owner_id
        else:
            assignee = op.get("assignee_principal_id") or self.owner_id
            if assignee != task["requester_id"] and self.role_of(assignee) not in (None, "owner", "editor"):
                # Asking someone outside the team is external communication (same rule as an outside reminder):
                # the owner's own call, unless it is about that person's own request.
                self.owner_only("ask someone outside the team to act", op)
        dep_id = self.ref(op.get("dependency_id"))
        if dep_id is not None and self.c.execute(
                """SELECT 1 FROM dependencies WHERE workspace_id=? AND id=? AND task_id=? AND status='open'
                   AND responsible_principal_id=?""", (self.ws, dep_id, task["id"], assignee)).fetchone() is None:
            raise InvalidOperation("dependency_id must be an open dependency of this task on the assignee",
                                   field="dependency_id")
        request = _obj(op.get("request"), "request")
        if dep_id is not None:
            request["dependency_id"] = dep_id  # the answer releases this wait (respond_human_action)
        kind = op.get("request_kind")
        if kind not in ("input", "decision", "review", "execution", "exception"):
            raise InvalidOperation("unsupported request_kind", field="request_kind", allowed=list(("input", "decision", "review", "execution", "exception")))
        urgency = self.urgency(op)
        request_id = self.s._new_id("hum")
        try:
            self.c.execute(
                """INSERT INTO human_action_requests(id,workspace_id,task_id,requested_by_principal_id,
                     assignee_principal_id,request_kind,title,request_json,due_at,urgency,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (request_id, self.ws, task["id"], self.actor.principal_id, assignee, kind,
                 _text(op.get("title"), "title", required=True), _dumps(request),
                 _opt_utc(op.get("due_at"), "due_at"), urgency, self.now, self.now))
        except sqlite3.IntegrityError as exc:
            raise InvalidOperation("assignee must be an active human member") from exc
        self.bind(op, request_id)
        self.announce(task["id"], assignee, urgency, _text(op.get("title"), "title"), request_id,
                      text=_text(op.get("message"), "message"))
        return {"task_id": task["id"], "human_action_id": request_id,
                "event_id": self.event(task["id"], "human_action_requested", op, evidence, after={
                    "human_action_id": request_id, "assignee": assignee, "kind": kind, "urgency": urgency})}

    def urgency(self, op: dict) -> str:
        urgency = op.get("urgency", "batch")
        if urgency not in ("batch", "notify", "interrupt"):
            raise InvalidOperation("urgency must be batch, notify or interrupt", field="urgency", allowed=list(("batch", "notify", "interrupt")))
        # An outside requester's messages never interrupt the owner; they wait for the digest.
        return "batch" if self.role == "requester" else urgency

    def announce(self, task_id: str, assignee: str, urgency: str, title: str, request_id: str,
                 text: str | None = None, attachments: list[dict] | None = None,
                 assignment_id: str | None = None) -> None:
        valid_atts = [a for a in (attachments or []) if a.get("bytes_b64") or a.get("path")]
        if urgency not in ("notify", "interrupt"):
            if not valid_atts:
                return
            # Batch ask_human with inline attachments: store a cancelled/web-only row so Web UI can
            # preview the attachment on demand without triggering a Telegram push or bloating request_json.
            payload: dict = {"text": text or "需要你处理：" + title, "human_action_id": request_id,
                             "attachments": valid_atts}
            if assignment_id:
                payload["assignment_id"] = assignment_id
            self.c.execute(
                """INSERT INTO delivery_outbox(id,workspace_id,task_id,recipient_principal_id,channel,payload_json,
                     status,provider_message_id,dedupe_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (self.s._new_id("dlv-out"), self.ws, task_id, assignee, "telegram",
                 _dumps(payload), "cancelled", "web-only", f"human:{request_id}", self.now, self.now))
            return
        payload = {"text": ("【急】" if urgency == "interrupt" else "") + (text or "需要你处理：" + title),
                   "human_action_id": request_id}
        if assignment_id:
            payload["assignment_id"] = assignment_id
        if valid_atts:
            payload["attachments"] = valid_atts
        self.c.execute(
            """INSERT INTO delivery_outbox(id,workspace_id,task_id,recipient_principal_id,channel,payload_json,
                 dedupe_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (self.s._new_id("dlv-out"), self.ws, task_id, assignee, "telegram",
             _dumps(payload), f"human:{request_id}", self.now, self.now))

    def op_respond_human_action(self, op: dict, evidence: str) -> dict:
        request_id = self.ref(op.get("human_action_id"))
        req = self.c.execute("SELECT * FROM human_action_requests WHERE workspace_id=? AND id=?",
                             (self.ws, request_id)).fetchone()
        if req is None or req["assignee_principal_id"] != self.actor.principal_id:
            raise NotFound("human action request not found")
        if req["status"] not in ("pending", "in_progress"):
            raise InvalidOperation(f"request is already {req['status']}")
        status = op.get("status", "completed")
        if status not in ("completed", "declined"):
            raise InvalidOperation("status must be completed or declined", field="status", allowed=list(("completed", "declined")))
        if evidence not in STRONG_EVIDENCE or not op.get("source_ref"):
            raise EvidenceRequired("a human response needs explicit evidence and the source message ref")
        self.cites_message(op, "answering a human request", sender=self.actor.principal_id)
        self.c.execute(
            """UPDATE human_action_requests SET status=?, response_json=?, response_source_ref=?,
                 responded_at=?, updated_at=? WHERE id=?""",
            (status, _dumps(_obj(op.get("response"), "response")), op["source_ref"], self.now, self.now, request_id))
        # The response re-enters the work loop as a durable wake event in the same transaction. Answered
        # inside a live chat Run (a Host source), that Run already carries on: the event is recorded as
        # handled inline instead of starting a second Run that would repeat the same follow-up.
        inline = self.actor.source not in ("cli", "owner")
        wake_id = self.s._new_id("wake")
        self.c.execute(
            """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,
                 host_run_ref,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (wake_id, self.ws, req["task_id"], "workbench.human_action", request_id,
             "human_action_completed", op["source_ref"], "completed" if inline else "pending",
             "inline" if inline else None, self.now, self.now))
        result = {"human_action_id": request_id, "wake_event_id": wake_id, "status": status}
        if req["task_id"]:
            # Being asked is the access: a requester answers on the owner's task without seeing the rest of it.
            task = self.c.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?", (self.ws, req["task_id"])).fetchone()
            self.touched.setdefault(task["id"], task["version"])
            result["task_id"] = task["id"]
            result["event_id"] = self.event(task["id"], "human_action_responded", op, evidence,
                                            after={"human_action_id": request_id, "status": status})
            req_payload = json.loads(req["request_json"] or "{}")
            dep_id = req_payload.get("dependency_id")
            if dep_id:
                result.update(self._release_wait(task, dep_id, op, evidence))
            # If an Agent asked this human question and the task still has an active Agent executor,
            # wake the Agent automatically so the Always-On loop resumes with the human's answer.
            asked_by_agent = bool(req_payload.get("resume_executor_id") or self._is_agent(req["requested_by_principal_id"]))
            if asked_by_agent and self._has_active_agent_executor(task["id"]):
                result["resume_wake_event_id"] = self._notify_executor(
                    task["id"], result["event_id"], "human_action_completed", origin="workbench.resume")
        return result

    def _release_wait(self, task, dep_id: str, op: dict, evidence: str) -> dict:
        """The awaited person answered (yes or no): the wait on them ends, and a task left with nothing to
        wait for goes back to READY so it shows up as the owner's to pick up again."""
        dep = self.c.execute("SELECT status FROM dependencies WHERE workspace_id=? AND id=?", (self.ws, dep_id)).fetchone()
        if dep is None or dep["status"] != "open":
            return {}
        self.c.execute("UPDATE dependencies SET status='resolved', resolved_source_ref=?, resolved_at=? WHERE id=?",
                       (op["source_ref"], self.now, dep_id))
        self.c.execute("""UPDATE reminders SET status='cancelled', updated_at=? WHERE workspace_id=? AND status='scheduled'
                          AND dependency_id=?""", (self.now, self.ws, dep_id))
        self.event(task["id"], "dependency_resolved", op, evidence, before={"status": "open"},
                   after={"dependency_id": dep_id, "status": "resolved"})
        out = {"dependency_resolved": dep_id}
        current = self.c.execute("SELECT state FROM tasks WHERE workspace_id=? AND id=?", (self.ws, task["id"])).fetchone()["state"]
        still = self.c.execute("SELECT 1 FROM dependencies WHERE workspace_id=? AND task_id=? AND status='open'",
                               (self.ws, task["id"])).fetchone()
        if current == "WAITING" and not still:
            self.c.execute("UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?", (self.ws, task["id"]))
            self.event(task["id"], "state_changed", dict(op, reason="等的人已回复"), evidence,
                       before={"state": "WAITING"}, after={"state": "READY"})
            out["state"] = "READY"
        return out

    # --------------------------------------------------------- responsibility
    def op_assign_responsibility(self, op: dict, evidence: str) -> dict:
        self.owner_only("change responsibility or autonomy", op)
        self.strong(op, evidence, "changing responsibility or autonomy")
        task = self.task(op)
        level = op.get("autonomy_level")
        if level not in LEVELS:
            raise InvalidOperation("unsupported autonomy_level", field="autonomy_level", allowed=list(LEVELS))
        from .executors import ensure_pool_principal, is_pool_id
        raw_exec = op.get("executor_id")
        if is_pool_id(raw_exec):
            executor = ensure_pool_principal(self.c, self.ws, str(raw_exec), self.now)
        else:
            executor = self.member(raw_exec, "executor_id")
        work_class = _text(op.get("work_class"), "work_class", required=True)
        profile = self.c.execute(
            "SELECT * FROM delegation_profiles WHERE workspace_id=? AND work_class=? AND status='active'",
            (self.ws, work_class)).fetchone()
        if profile is None and level != "human_executes":
            raise InvalidOperation("no active owner-approved profile for this work class")

        def narrowed(key: str, profile_key: str) -> list[str]:
            if op.get(key) is not None:
                return _str_list(op.get(key), key)
            return sorted(json.loads(profile[profile_key])) if profile else []

        allowed = narrowed("allowed_actions", "allowed_actions_json")
        reversible = narrowed("reversible_actions", "reversible_actions_json")
        review = sorted(set(narrowed("review_actions", "review_actions_json"))
                        | (set(json.loads(profile["review_actions_json"])) if profile else set()))
        conditions = sorted(set(narrowed("approval_conditions", "mandatory_approval_conditions_json"))
                            | (set(json.loads(profile["mandatory_approval_conditions_json"])) if profile else set()))
        if profile is None and allowed:
            raise InvalidOperation("without a profile the task cannot have delegated actions")
        row = {
            "current_executor_id": executor, "profile_id": profile["id"] if profile else None,
            "work_class": work_class, "autonomy_level": level,
            "effective_allowed_actions_json": _dumps(allowed),
            "effective_reversible_actions_json": _dumps(reversible),
            "effective_review_actions_json": _dumps(review),
            "effective_approval_conditions_json": _dumps(conditions),
            "success_criteria_json": profile["success_criteria_json"] if profile else "[]",
            "evidence_requirements_json": profile["evidence_requirements_json"] if profile else "[]",
            "escalation_policy_json": profile["escalation_policy_json"] if profile else "{}",
            "profile_version": profile["version"] if profile else 1, "status": "active",
            "pin_executor": 1 if op.get("pin_executor") else 0,
        }
        try:
            self.s._envelope(row | {"profile_version": row["profile_version"]}, profile)
        except ValueError as exc:
            raise InvalidOperation(str(exc)) from exc
        old = self.c.execute("SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                             (self.ws, task["id"])).fetchone()
        event_type = self._responsibility_event_type(old, executor, level)
        if old is None:
            self.c.execute(
                f"""INSERT INTO task_responsibilities(workspace_id,task_id,{', '.join(row)},
                      updated_by_principal_id,updated_at) VALUES(?,?,{', '.join('?' * len(row))},?,?)""",
                (self.ws, task["id"], *row.values(), self.actor.principal_id, self.now))
        else:
            self.c.execute(
                f"""UPDATE task_responsibilities SET {', '.join(f'{k}=?' for k in row)}, version=version+1,
                      updated_by_principal_id=?, updated_at=? WHERE workspace_id=? AND task_id=?""",
                (*row.values(), self.actor.principal_id, self.now, self.ws, task["id"]))
        self._responsibility_event(task["id"], event_type, op, old, executor, level, profile)
        event_id = self.event(task["id"], "responsibility_changed", op, evidence, after={
            "executor_id": executor, "autonomy_level": level, "work_class": work_class,
            "profile_version": row["profile_version"], "responsibility_event": event_type})
        result = {"task_id": task["id"], "responsibility_event": event_type, "event_id": event_id}
        if self._is_agent(executor) and level != "human_executes" and task["state"] not in ("DONE", "CANCELLED"):
            has_open_prereq = self.c.execute(
                """SELECT 1 FROM dependencies
                   WHERE workspace_id=? AND task_id=? AND kind='prerequisite_task' AND status='open'
                   LIMIT 1""",
                (self.ws, task["id"]),
            ).fetchone() is not None
            blocked_by_dep = task["state"] == "BLOCKED" or (
                task["state"] in ("INBOX", "WAITING") and has_open_prereq
            )
            if not blocked_by_dep:
                result["wake_event_id"] = self._notify_executor(task["id"], event_id, "responsibility_changed")
        else:
            self._supersede_dispatch(task["id"])
            self._supersede_deliverable_reviews(task_id=task["id"])
        return result

    def _supersede_deliverable_reviews(self, *, task_id: str | None = None,
                                       deliverable_id: str | None = None,
                                       reset_status: bool = True) -> None:
        """Close open workbench.review wake events and roll back in_review status so cards never stay stuck."""
        from .reviews import latest_verdict_or_none
        if deliverable_id:
            self.c.execute(
                """UPDATE wake_events SET status='completed', host_run_ref='superseded', lease_until=NULL, updated_at=?
                   WHERE workspace_id=? AND origin='workbench.review' AND deferred_ref=?
                     AND status IN ('pending','leased','unknown')""",
                (self.now, self.ws, deliverable_id))
            if reset_status:
                fallback = latest_verdict_or_none(self.c, self.ws, deliverable_id)
                self.c.execute(
                    """UPDATE deliverables SET review_status=?, review_executor_id=NULL, updated_at=?
                       WHERE workspace_id=? AND id=? AND review_status='in_review'""",
                    (fallback, self.now, self.ws, deliverable_id))
        elif task_id:
            self.c.execute(
                """UPDATE wake_events SET status='completed', host_run_ref='superseded', lease_until=NULL, updated_at=?
                   WHERE workspace_id=? AND task_id=? AND origin='workbench.review'
                     AND status IN ('pending','leased','unknown')""",
                (self.now, self.ws, task_id))
            if reset_status:
                for row in self.c.execute(
                        "SELECT id FROM deliverables WHERE workspace_id=? AND task_id=? AND review_status='in_review'",
                        (self.ws, task_id)).fetchall():
                    fallback = latest_verdict_or_none(self.c, self.ws, row["id"])
                    self.c.execute(
                        """UPDATE deliverables SET review_status=?, review_executor_id=NULL, updated_at=?
                           WHERE workspace_id=? AND id=?""",
                        (fallback, self.now, self.ws, row["id"]))

    def _supersede_dispatch(self, task_id: str) -> None:
        self.c.execute("""UPDATE wake_events SET status='completed', host_run_ref='superseded', updated_at=?
                          WHERE workspace_id=? AND task_id=? AND (status='pending' OR
                          (status IN ('leased','unknown') AND host_run_ref LIKE 'executor:%'))
                          AND origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')""", (self.now, self.ws, task_id))

    def _notify_executor(
        self,
        task_id: str,
        event_id: str,
        kind: str,
        *,
        origin: str | None = None,
        available_at: str | None = None,
        target_pool: str | None = None,
        cross_device_handoff: bool = False,
    ) -> str:
        from .executors import is_pool_id
        self._supersede_dispatch(task_id)
        eff_pool = target_pool
        if eff_pool is None:
            r = self.c.execute(
                "SELECT current_executor_id FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                (self.ws, task_id),
            ).fetchone()
            if r and is_pool_id(r["current_executor_id"]):
                eff_pool = r["current_executor_id"]
        wake_id = self.s._new_id("wake")
        wake_origin = origin or ("workbench.handoff" if kind == "agent_handoff" else "workbench.assignment")
        self.c.execute(
            """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,
                 available_at,target_pool,cross_device_handoff,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (wake_id, self.ws, task_id, wake_origin, event_id, kind,
             f"workdesk://{self.ws}/tasks/{task_id}/{event_id}",
             available_at, eff_pool, 1 if cross_device_handoff else 0, self.now, self.now))
        return wake_id

    def op_set_responsibility_status(self, op: dict, evidence: str) -> dict:
        self.owner_only("pause, revoke or resume delegation", op)
        self.strong(op, evidence, "pausing, revoking or resuming delegation")
        task = self.task(op)
        status = op.get("status")
        if status not in ("active", "paused", "revoked"):
            raise InvalidOperation("status must be active, paused or revoked", field="status", allowed=list(("active", "paused", "revoked")))
        old = self.c.execute("SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                             (self.ws, task["id"])).fetchone()
        if old is None:
            raise InvalidOperation("task has no responsibility record")
        if old["status"] == status:
            return {"task_id": task["id"], "changed": False}
        if old["status"] == "revoked":
            raise InvalidOperation("revoked delegation must be re-assigned, not resumed")
        self.c.execute(
            """UPDATE task_responsibilities SET status=?, version=version+1, updated_by_principal_id=?,
                 updated_at=? WHERE workspace_id=? AND task_id=?""",
            (status, self.actor.principal_id, self.now, self.ws, task["id"]))
        event_type = {"paused": "override", "revoked": "revoked", "active": "agent_resumed"}[status]
        profile = self.s._profile(self.c, self.ws, old["profile_id"]) if old["profile_id"] else None
        self._responsibility_event(task["id"], event_type, op, old, old["current_executor_id"],
                                   old["autonomy_level"], profile)
        event_id = self.event(task["id"], "responsibility_changed", op, evidence,
                              before={"status": old["status"]}, after={"status": status})
        result = {"task_id": task["id"], "responsibility_event": event_type, "event_id": event_id}
        if status == "active" and self._is_agent(old["current_executor_id"]) and old["autonomy_level"] != "human_executes":
            result["wake_event_id"] = self._notify_executor(task["id"], event_id, "responsibility_changed")
        else:
            self._supersede_dispatch(task["id"])
            self._supersede_deliverable_reviews(task_id=task["id"])
        return result

    def _responsibility_event_type(self, old, executor: str, level: str) -> str:
        if old is None:
            return "delegated" if self._is_agent(executor) else "assigned"
        old_rank, new_rank = LEVELS.index(old["autonomy_level"]), LEVELS.index(level)
        if old["current_executor_id"] != executor:
            if self._is_agent(old["current_executor_id"]) and not self._is_agent(executor):
                return "human_takeover"
            return "delegated" if self._is_agent(executor) else "assigned"
        if new_rank > old_rank:
            return "promoted"
        if new_rank < old_rank:
            return "demoted"
        return "assigned"

    def _is_agent(self, principal_id: str) -> bool:
        row = self.c.execute("SELECT kind FROM principals WHERE id=?", (principal_id,)).fetchone()
        return row is not None and row["kind"] == "agent"

    def _responsibility_event(self, task_id, event_type, op, old, executor, level, profile) -> None:
        self.c.execute(
            """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,to_actor_id,
                 from_autonomy_level,to_autonomy_level,profile_id,profile_version,actor_id,reason,evidence_json,
                 source_ref,occurred_at,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.s._new_id("resp"), self.ws, task_id, event_type,
             old["current_executor_id"] if old else None, executor,
             old["autonomy_level"] if old else None, level,
             profile["id"] if profile else None, profile["version"] if profile else None,
             self.actor.principal_id, _text(op.get("reason"), "reason", required=True),
             _dumps(_obj(op.get("evidence"), "evidence")), op.get("source_ref"),
             _opt_utc(op.get("occurred_at"), "occurred_at") or self.now, self.now))
