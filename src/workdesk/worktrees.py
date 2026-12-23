"""SQL authority layer for per-(task, host) git worktree state and owner intents (ADR-0008 Phase B).

Strict boundary: this module NEVER accesses any local filesystem or spawns git processes.
Host runners (`host/coding-progress/worktree.py` + `wake_runner.py` + `bridge.py`) own physical
worktree lifecycles and report verified git evidence back through `/v1/executor/worktree_sync`.
Owner/coordinator actions write SQL intent states (`merge_requested` / `prune_requested`) which
the owning host pulls via `/v1/executor/worktree_ops` and executes idempotently.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation, NotFound
from .storage import read_snapshot, utc_now, write_transaction

WORKTREE_STATES = frozenset(
    {
        "active",
        "awaiting_review",
        "merge_requested",
        "merged",
        "prune_requested",
        "pruned",
        "orphan_unknown",
        "conflict",
    }
)
WORKTREE_ACTIONS = frozenset({"merge_ff", "merge_squash", "prune", "discard"})
_PENDING_INTENT_STATES = frozenset({"merge_requested", "prune_requested"})
_TERMINAL_OR_ACK_STATES = frozenset({"merged", "pruned", "conflict", "orphan_unknown"})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_SAFE_TEXT_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def has_task_worktrees_table(conn: sqlite3.Connection) -> bool:
    """Return True when Schema v33 (`task_worktrees`) is present on `conn`."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_worktrees'"
        ).fetchone()
        is not None
    )


def _clean_str(val: Any, limit: int) -> str:
    if not isinstance(val, str):
        return ""
    return _SAFE_TEXT_RE.sub("", val).strip()[:limit]


def _clean_sha(val: Any) -> str:
    s = _clean_str(val, 64).lower()
    return s if s and _SHA_RE.fullmatch(s) else ""


def _clean_diff_stat(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("files_changed", "insertions", "deletions", "commits_ahead", "test_exit_code"):
        v = raw.get(key)
        if isinstance(v, int) and not isinstance(v, bool):
            out[key] = v
    if isinstance(raw.get("stat_text"), str) and raw["stat_text"].strip():
        out["stat_text"] = _clean_str(raw["stat_text"], 1600)
    raw_files = raw.get("files")
    if isinstance(raw_files, list):
        files: list[str] = []
        for item in raw_files[:40]:
            s = _clean_str(item, 200)
            if s:
                files.append(s)
        if files:
            out["files"] = files
    raw_dirty = raw.get("dirty_files")
    if isinstance(raw_dirty, list):
        dirty_files = [_clean_str(x, 200) for x in raw_dirty[:30] if _clean_str(x, 200)]
        if dirty_files:
            out["dirty_files"] = dirty_files
    return out


def _format_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        diff_stat = json.loads(row["diff_stat_json"] or "{}")
    except ValueError:
        diff_stat = {}
    if not isinstance(diff_stat, dict):
        diff_stat = {}
    out = {
        "workspace_id": row["workspace_id"],
        "task_id": row["task_id"],
        "host_id": row["host_id"],
        "executor_id": row["executor_id"] or "",
        "repo_key": row["repo_key"],
        "branch_name": row["branch_name"],
        "worktree_path": row["worktree_path"] or "",
        "base_ref": row["base_ref"] or "",
        "base_sha": row["base_sha"] or "",
        "head_sha": row["head_sha"] or "",
        "remote_pushed_sha": row["remote_pushed_sha"] or "",
        "dirty_count": int(row["dirty_count"] or 0),
        "diff_summary": row["diff_summary"] or "",
        "diff_stat": diff_stat,
        "state": row["state"],
        "last_error": row["last_error"] or "",
        "requested_action": row["requested_action"] or "",
        "requested_by": row["requested_by"] or "",
        "requested_at": row["requested_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    keys = row.keys() if hasattr(row, "keys") else ()
    if "task_title" in keys:
        out["task_title"] = row["task_title"] or ""
    if "task_state" in keys:
        out["task_state"] = row["task_state"] or ""
    return out


def resolve_executor_host_id(
    conn: sqlite3.Connection, workspace_id: str, executor_id: str, explicit_host: str = ""
) -> str:
    """Resolve canonical host label for an executor (explicit -> device label -> heartbeat host)."""
    host = _clean_str(explicit_host, 120)
    if host:
        return host
    dev = conn.execute(
        """SELECT d.label FROM coding_device_clients k
           JOIN coding_devices d ON d.id=k.device_id AND d.workspace_id=k.workspace_id
           WHERE k.workspace_id=? AND k.principal_id=? AND d.revoked_at IS NULL
           LIMIT 1""",
        (workspace_id, executor_id),
    ).fetchone()
    if dev and str(dev["label"] or "").strip():
        return str(dev["label"]).strip()[:120]
    hb = conn.execute(
        "SELECT hostname FROM executor_heartbeats WHERE workspace_id=? AND principal_id=?",
        (workspace_id, executor_id),
    ).fetchone()
    if hb and str(hb["hostname"] or "").strip():
        return str(hb["hostname"]).strip()[:120]
    return executor_id


def _append_worktree_event(
    conn: sqlite3.Connection,
    *,
    workspace_id: str,
    task_id: str,
    actor_id: str,
    kind: str,
    after: dict[str, Any],
    reason: str,
    source_ref: str,
    stamp: str,
) -> None:
    eff_actor = actor_id
    if not conn.execute("SELECT 1 FROM principals WHERE id=?", (eff_actor,)).fetchone():
        eff_actor = "workbench-system"
        conn.execute(
            """INSERT OR IGNORE INTO principals(id,display_name,kind,created_at)
               VALUES('workbench-system','WorkBench system','service',?)""",
            (stamp,),
        )
    conn.execute(
        """INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,before_json,after_json,
             reason,evidence_type,source_ref,occurred_at,recorded_at,channel)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"evt-{uuid.uuid4().hex}",
            workspace_id,
            task_id,
            eff_actor,
            kind,
            "{}",
            json.dumps(after, ensure_ascii=False),
            reason[:400],
            "system",
            source_ref[:160],
            stamp,
            stamp,
            "system",
        ),
    )


def sync_worktree(
    database: str | Any,
    actor: ActorContext,
    data: dict[str, Any],
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """Executor upsert for physical git worktree evidence on `(workspace_id, task_id, host_id)`."""
    if actor.source != "executor":
        raise Forbidden("use the registered executor channel")
    task_id = _clean_str(data.get("task_id"), 120)
    repo_key = _clean_str(data.get("repo_key"), 120)
    branch_name = _clean_str(data.get("branch_name"), 120)
    if not task_id:
        raise InvalidOperation("task_id is required", field="task_id")
    if not repo_key:
        raise InvalidOperation("repo_key is required", field="repo_key")
    if not branch_name:
        raise InvalidOperation("branch_name is required", field="branch_name")

    req_state = _clean_str(data.get("state") or "active", 40).lower()
    if req_state not in WORKTREE_STATES:
        raise InvalidOperation(f"invalid worktree state {req_state!r}", field="state")
    if req_state in _PENDING_INTENT_STATES:
        raise Forbidden("executors may not self-issue merge_requested or prune_requested intents")

    worktree_path = _clean_str(data.get("worktree_path"), 400)
    base_ref = _clean_str(data.get("base_ref"), 120)
    base_sha = _clean_sha(data.get("base_sha"))
    head_sha = _clean_sha(data.get("head_sha"))
    remote_pushed_sha = _clean_sha(data.get("remote_pushed_sha"))
    raw_dirty = data.get("dirty_count", 0)
    if isinstance(raw_dirty, bool):
        dirty_count = 0
    else:
        try:
            dirty_count = max(0, int(raw_dirty or 0))
        except (TypeError, ValueError) as exc:
            raise InvalidOperation("dirty_count must be an integer", field="dirty_count") from exc
    diff_summary = _clean_str(data.get("diff_summary"), 200)
    diff_stat = _clean_diff_stat(data.get("diff_stat"))
    last_error = _clean_str(data.get("last_error"), 400)
    clear_request = bool(data.get("clear_request"))
    stamp = now or utc_now()

    with write_transaction(database) as conn:
        if not has_task_worktrees_table(conn):
            raise InvalidOperation("task_worktrees schema (v33) is not migrated yet")
        if not conn.execute(
            "SELECT 1 FROM tasks WHERE workspace_id=? AND id=?", (actor.workspace_id, task_id)
        ).fetchone():
            raise NotFound("task not found")
        host_id = resolve_executor_host_id(
            conn, actor.workspace_id, actor.principal_id, str(data.get("host_id") or "")
        )
        existing = conn.execute(
            "SELECT * FROM task_worktrees WHERE workspace_id=? AND task_id=? AND host_id=?",
            (actor.workspace_id, task_id, host_id),
        ).fetchone()

        eff_state = req_state
        eff_req_action = ""
        eff_req_by = ""
        eff_req_at = None
        if existing is not None:
            prev_state = str(existing["state"] or "")
            if (
                prev_state in _PENDING_INTENT_STATES
                and not clear_request
                and req_state not in _TERMINAL_OR_ACK_STATES
            ):
                # Never clobber a pending owner merge/prune intent with a routine active sync.
                eff_state = prev_state
                eff_req_action = str(existing["requested_action"] or "")
                eff_req_by = str(existing["requested_by"] or "")
                eff_req_at = existing["requested_at"]
            elif req_state not in _TERMINAL_OR_ACK_STATES and not clear_request:
                eff_req_action = str(existing["requested_action"] or "")
                eff_req_by = str(existing["requested_by"] or "")
                eff_req_at = existing["requested_at"]

        conn.execute(
            """INSERT INTO task_worktrees(
                 workspace_id, task_id, host_id, executor_id, repo_key, branch_name,
                 worktree_path, base_ref, base_sha, head_sha, remote_pushed_sha,
                 dirty_count, diff_summary, diff_stat_json, state, last_error,
                 requested_action, requested_by, requested_at, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(workspace_id, task_id, host_id) DO UPDATE SET
                 executor_id=excluded.executor_id,
                 repo_key=excluded.repo_key,
                 branch_name=excluded.branch_name,
                 worktree_path=CASE WHEN excluded.worktree_path!='' THEN excluded.worktree_path
                                    ELSE task_worktrees.worktree_path END,
                 base_ref=CASE WHEN excluded.base_ref!='' THEN excluded.base_ref
                               ELSE task_worktrees.base_ref END,
                 base_sha=CASE WHEN excluded.base_sha!='' THEN excluded.base_sha
                               ELSE task_worktrees.base_sha END,
                 head_sha=CASE WHEN excluded.head_sha!='' THEN excluded.head_sha
                               ELSE task_worktrees.head_sha END,
                 remote_pushed_sha=CASE WHEN excluded.remote_pushed_sha!=''
                   THEN excluded.remote_pushed_sha
                                        ELSE task_worktrees.remote_pushed_sha END,
                 dirty_count=excluded.dirty_count,
                 diff_summary=CASE WHEN excluded.diff_summary!='' THEN excluded.diff_summary
                                   ELSE task_worktrees.diff_summary END,
                 diff_stat_json=CASE WHEN excluded.diff_stat_json!='{}' THEN excluded.diff_stat_json
                                     ELSE task_worktrees.diff_stat_json END,
                 state=excluded.state,
                 last_error=excluded.last_error,
                 requested_action=excluded.requested_action,
                 requested_by=excluded.requested_by,
                 requested_at=excluded.requested_at,
                 updated_at=excluded.updated_at""",
            (
                actor.workspace_id,
                task_id,
                host_id,
                actor.principal_id,
                repo_key,
                branch_name,
                worktree_path,
                base_ref,
                base_sha,
                head_sha,
                remote_pushed_sha,
                dirty_count,
                diff_summary,
                json.dumps(diff_stat, ensure_ascii=False),
                eff_state,
                last_error,
                eff_req_action,
                eff_req_by,
                eff_req_at,
                stamp,
                stamp,
            ),
        )
        prev_state = str(existing["state"]) if existing is not None else ""
        if eff_state in _TERMINAL_OR_ACK_STATES and eff_state != prev_state:
            _append_worktree_event(
                conn,
                workspace_id=actor.workspace_id,
                task_id=task_id,
                actor_id=actor.principal_id,
                kind=f"worktree_{eff_state}",
                after={
                    "host_id": host_id,
                    "repo_key": repo_key,
                    "branch_name": branch_name,
                    "head_sha": head_sha,
                    "state": eff_state,
                    "last_error": last_error,
                },
                reason=last_error or f"worktree on {host_id} transitioned to {eff_state}",
                source_ref=f"worktree:{host_id}:{branch_name}",
                stamp=stamp,
            )
        row = conn.execute(
            "SELECT * FROM task_worktrees WHERE workspace_id=? AND task_id=? AND host_id=?",
            (actor.workspace_id, task_id, host_id),
        ).fetchone()
    return {"executor_id": actor.principal_id, "worktree": _format_row(row)}


def list_pending_ops(
    database: str | Any,
    actor: ActorContext,
    *,
    host_id: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    """Return pending owner worktree ops (`merge_requested`, `prune_requested`) for this host."""
    if actor.source != "executor":
        raise Forbidden("use the registered executor channel")
    with read_snapshot(database) as conn:
        if not has_task_worktrees_table(conn):
            return {"executor_id": actor.principal_id, "host_id": host_id, "ops": []}
        eff_host = resolve_executor_host_id(conn, actor.workspace_id, actor.principal_id, host_id)
        rows = conn.execute(
            """SELECT w.*, t.title AS task_title, t.state AS task_state
               FROM task_worktrees w
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               WHERE w.workspace_id=? AND w.host_id=?
                 AND w.state IN ('merge_requested', 'prune_requested')
               ORDER BY COALESCE(w.requested_at, w.updated_at) ASC""",
            (actor.workspace_id, eff_host),
        ).fetchall()
    ops = []
    for row in rows:
        item = _format_row(row)
        item["task_title"] = row["task_title"]
        item["task_state"] = row["task_state"]
        ops.append(item)
    return {"executor_id": actor.principal_id, "host_id": eff_host, "ops": ops}


def request_worktree_action(
    database: str | Any,
    workspace_id: str,
    *,
    task_id: str,
    action: str,
    host_id: str = "",
    requested_by: str = "owner",
    reason: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    """Owner/coordinator SQL intent mutation (`merge_ff` | `merge_squash` | `prune` | `discard`)."""
    clean_tid = _clean_str(task_id, 120)
    clean_action = _clean_str(action, 40).lower()
    if not clean_tid:
        raise InvalidOperation("task_id is required", field="task_id")
    if clean_action not in WORKTREE_ACTIONS:
        raise InvalidOperation(
            f"action must be one of {', '.join(sorted(WORKTREE_ACTIONS))}", field="action"
        )
    target_state = (
        "merge_requested" if clean_action in ("merge_ff", "merge_squash") else "prune_requested"
    )
    clean_host = _clean_str(host_id, 120)
    clean_req = _clean_str(requested_by, 120) or "owner"
    clean_reason = _clean_str(reason, 300)
    stamp = now or utc_now()

    with write_transaction(database) as conn:
        if not has_task_worktrees_table(conn):
            raise InvalidOperation("task_worktrees schema (v33) is not migrated yet")
        if clean_host:
            row = conn.execute(
                "SELECT * FROM task_worktrees WHERE workspace_id=? AND task_id=? AND host_id=?",
                (workspace_id, clean_tid, clean_host),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT * FROM task_worktrees
                   WHERE workspace_id=? AND task_id=? AND state!='pruned'
                   ORDER BY updated_at DESC LIMIT 1""",
                (workspace_id, clean_tid),
            ).fetchone()
        if row is None:
            raise NotFound("worktree record not found for task")
        if row["state"] == "pruned":
            raise InvalidOperation("worktree is already pruned")
        if target_state == "merge_requested" and row["state"] == "merged":
            raise InvalidOperation("worktree branch is already merged")
        eff_host = str(row["host_id"])
        conn.execute(
            """UPDATE task_worktrees
               SET state=?, requested_action=?, requested_by=?, requested_at=?,
                   last_error='', updated_at=?
               WHERE workspace_id=? AND task_id=? AND host_id=?""",
            (
                target_state,
                clean_action,
                clean_req,
                stamp,
                stamp,
                workspace_id,
                clean_tid,
                eff_host,
            ),
        )
        _append_worktree_event(
            conn,
            workspace_id=workspace_id,
            task_id=clean_tid,
            actor_id=clean_req,
            kind=f"worktree_{target_state}",
            after={
                "host_id": eff_host,
                "repo_key": row["repo_key"],
                "branch_name": row["branch_name"],
                "action": clean_action,
                "state": target_state,
            },
            reason=clean_reason or f"requested worktree action {clean_action}",
            source_ref=f"worktree:{eff_host}:{row['branch_name']}",
            stamp=stamp,
        )
        updated = conn.execute(
            "SELECT * FROM task_worktrees WHERE workspace_id=? AND task_id=? AND host_id=?",
            (workspace_id, clean_tid, eff_host),
        ).fetchone()
    return _format_row(updated)


def list_task_worktrees_conn(
    conn: sqlite3.Connection,
    workspace_id: str,
    *,
    task_id: str | None = None,
    host_id: str | None = None,
    include_pruned: bool = False,
) -> list[dict[str, Any]]:
    """Query `task_worktrees` on an open connection."""
    if not has_task_worktrees_table(conn):
        return []
    clauses = ["w.workspace_id=?"]
    params: list[Any] = [workspace_id]
    if task_id:
        clauses.append("w.task_id=?")
        params.append(task_id)
    if host_id:
        clauses.append("w.host_id=?")
        params.append(host_id)
    if not include_pruned:
        clauses.append("w.state!='pruned'")
    sql = (
        "SELECT w.*, t.title AS task_title, t.state AS task_state "
        "FROM task_worktrees w "
        "LEFT JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id "
        f"WHERE {' AND '.join(clauses)} ORDER BY w.updated_at DESC LIMIT 200"
    )
    return [_format_row(r) for r in conn.execute(sql, params).fetchall()]


def list_task_worktrees(
    database: str | Any,
    workspace_id: str,
    *,
    task_id: str | None = None,
    host_id: str | None = None,
    include_pruned: bool = False,
) -> list[dict[str, Any]]:
    """Query `task_worktrees` using a read snapshot."""
    with read_snapshot(database) as conn:
        return list_task_worktrees_conn(
            conn, workspace_id, task_id=task_id, host_id=host_id, include_pruned=include_pruned
        )


def latest_task_worktree(
    conn: sqlite3.Connection, workspace_id: str, task_id: str
) -> dict[str, Any] | None:
    """Return the most recent non-pruned worktree record for `task_id`, if any."""
    if not task_id or not has_task_worktrees_table(conn):
        return None
    row = conn.execute(
        """SELECT * FROM task_worktrees
           WHERE workspace_id=? AND task_id=? AND state!='pruned'
           ORDER BY updated_at DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
    return _format_row(row) if row is not None else None


def mark_awaiting_review_conn(
    conn: sqlite3.Connection,
    workspace_id: str,
    task_id: str,
    *,
    executor_id: str,
    evidence: dict[str, Any] | None = None,
    now: str,
) -> None:
    """Advance task worktree to `awaiting_review` inside a SQL transaction."""
    if not has_task_worktrees_table(conn):
        return
    ev = evidence if isinstance(evidence, dict) else {}
    host_id = resolve_executor_host_id(
        conn, workspace_id, executor_id, str(ev.get("host_id") or "")
    )
    existing = conn.execute(
        "SELECT * FROM task_worktrees WHERE workspace_id=? AND task_id=? AND host_id=?",
        (workspace_id, task_id, host_id),
    ).fetchone()
    if existing is None:
        repo_key = _clean_str(ev.get("repo_key"), 120)
        branch_name = _clean_str(ev.get("branch_name"), 120)
        if not (repo_key and branch_name):
            return
        conn.execute(
            """INSERT INTO task_worktrees(
                 workspace_id, task_id, host_id, executor_id, repo_key, branch_name,
                 worktree_path, base_ref, base_sha, head_sha, remote_pushed_sha,
                 dirty_count, diff_summary, diff_stat_json, state, last_error,
                 requested_action, requested_by, requested_at, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'awaiting_review','','','',NULL,?,?)""",
            (
                workspace_id,
                task_id,
                host_id,
                executor_id,
                repo_key,
                branch_name,
                _clean_str(ev.get("worktree_path"), 400),
                _clean_str(ev.get("base_ref"), 120),
                _clean_sha(ev.get("base_sha")),
                _clean_sha(ev.get("head_sha")),
                _clean_sha(ev.get("remote_pushed_sha")),
                max(0, int(ev.get("dirty_count") or 0)),
                _clean_str(ev.get("diff_summary"), 200),
                json.dumps(_clean_diff_stat(ev.get("diff_stat")), ensure_ascii=False),
                now,
                now,
            ),
        )
        return

    if existing["state"] in ("merged", "pruned", "merge_requested", "prune_requested"):
        return
    head_sha = _clean_sha(ev.get("head_sha")) or str(existing["head_sha"] or "")
    remote_sha = _clean_sha(ev.get("remote_pushed_sha")) or str(existing["remote_pushed_sha"] or "")
    diff_summary = _clean_str(ev.get("diff_summary"), 200) or str(existing["diff_summary"] or "")
    diff_stat = _clean_diff_stat(ev.get("diff_stat"))
    diff_stat_json = (
        json.dumps(diff_stat, ensure_ascii=False)
        if diff_stat
        else str(existing["diff_stat_json"] or "{}")
    )
    dirty = (
        max(0, int(ev.get("dirty_count") or 0))
        if "dirty_count" in ev
        else int(existing["dirty_count"] or 0)
    )
    conn.execute(
        """UPDATE task_worktrees
           SET head_sha=?, remote_pushed_sha=?, dirty_count=?, diff_summary=?,
               diff_stat_json=?, state='awaiting_review', last_error='', updated_at=?
           WHERE workspace_id=? AND task_id=? AND host_id=?""",
        (
            head_sha,
            remote_sha,
            dirty,
            diff_summary,
            diff_stat_json,
            now,
            workspace_id,
            task_id,
            host_id,
        ),
    )


def mark_resumed_conn(
    conn: sqlite3.Connection,
    workspace_id: str,
    task_id: str,
    host_id: str,
    *,
    stamp: str,
) -> bool:
    """Reset an `orphan_unknown` or `conflict` worktree to `active` upon owner resume."""
    if not has_task_worktrees_table(conn):
        return False
    cur = conn.execute(
        """UPDATE task_worktrees
           SET state='active', last_error='', updated_at=?
           WHERE workspace_id=? AND task_id=? AND host_id=?
             AND state IN ('orphan_unknown', 'conflict')""",
        (stamp, workspace_id, task_id, host_id),
    )
    return cur.rowcount > 0


def _enqueue_worktree_owner_notice(
    conn: sqlite3.Connection,
    *,
    workspace_id: str,
    task_id: str,
    kind: str,
    text: str,
    dedupe_key: str,
    extra: dict[str, Any],
    stamp: str,
) -> bool:
    ws = conn.execute("SELECT owner_id FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
    if not ws or not ws["owner_id"]:
        return False
    cur = conn.execute(
        """INSERT OR IGNORE INTO delivery_outbox(
             id, workspace_id, task_id, recipient_principal_id, channel, payload_json,
             dedupe_key, created_at, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            f"dlv-out-{uuid.uuid4().hex}",
            workspace_id,
            task_id,
            ws["owner_id"],
            "telegram",
            json.dumps(
                {"kind": kind, "task_id": task_id, "text": text, **extra}, ensure_ascii=False
            ),
            dedupe_key[:180],
            stamp,
            stamp,
        ),
    )
    return cur.rowcount > 0


def reconcile_worktrees_for_patrol(
    database: str | Any,
    workspace_id: str,
    *,
    now: str | None = None,
    prune_grace_hours: int = 24,
) -> dict[str, list[dict[str, Any]]]:
    """Periodic SQL-only worktree governance (ADR-0008 Phase C).

    1. Schedule `prune_requested` for `merged` or `CANCELLED` worktrees past `prune_grace_hours`.
    2. NEVER auto-delete expired `unknown` leases: mark `orphan_unknown` and push decision card.
    3. Surface `conflict` worktrees with a deduped owner decision card.
    """
    stamp = now or utc_now()
    ref_dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=UTC)
    cutoff = (
        (ref_dt - timedelta(hours=max(1, int(prune_grace_hours))))
        .astimezone(UTC)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    prune_scheduled: list[dict[str, Any]] = []
    orphans_flagged: list[dict[str, Any]] = []
    conflicts_notified: list[dict[str, Any]] = []

    with write_transaction(database) as conn:
        if not has_task_worktrees_table(conn):
            return {
                "prune_scheduled": prune_scheduled,
                "orphans_flagged": orphans_flagged,
                "conflicts_notified": conflicts_notified,
            }

        # 1. Expired `unknown` leases -> `orphan_unknown` (checked first so never pruned!)
        unk_rows = conn.execute(
            """SELECT w.*, t.title AS task_title, we.id AS unknown_wake_id
               FROM task_worktrees w
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               JOIN wake_events we
                 ON we.workspace_id=w.workspace_id AND we.task_id=w.task_id AND we.status='unknown'
               WHERE w.workspace_id=? AND w.state IN ('active', 'awaiting_review')
                 AND t.state NOT IN ('DONE', 'CANCELLED')
                 AND NOT EXISTS (
                   SELECT 1 FROM wake_events l
                   WHERE l.workspace_id=w.workspace_id AND l.task_id=w.task_id AND l.status='leased'
                 )
               ORDER BY we.updated_at DESC""",
            (workspace_id,),
        ).fetchall()
        seen_orphans: set[tuple[str, str]] = set()
        for r in unk_rows:
            key = (r["task_id"], r["host_id"])
            if key in seen_orphans:
                continue
            seen_orphans.add(key)
            reason = "租约已过期失联，已保留本地工作树等待主人裁决（重派续跑或丢弃工作树）"
            conn.execute(
                """UPDATE task_worktrees
                   SET state='orphan_unknown', last_error=?, updated_at=?
                   WHERE workspace_id=? AND task_id=? AND host_id=?""",
                (reason, stamp, workspace_id, r["task_id"], r["host_id"]),
            )
            _append_worktree_event(
                conn,
                workspace_id=workspace_id,
                task_id=r["task_id"],
                actor_id="patrol",
                kind="worktree_orphan_unknown",
                after={
                    "host_id": r["host_id"],
                    "repo_key": r["repo_key"],
                    "branch_name": r["branch_name"],
                    "unknown_wake_id": r["unknown_wake_id"],
                    "state": "orphan_unknown",
                },
                reason=reason,
                source_ref=f"worktree:{r['host_id']}:{r['branch_name']}",
                stamp=stamp,
            )
            diff_bit = f" · {r['diff_summary']}" if r["diff_summary"] else ""
            dirty_bit = (
                f"（含 {int(r['dirty_count'] or 0)} 处未提交改动）"
                if int(r["dirty_count"] or 0) > 0
                else ""
            )
            msg = (
                f"工作树孤儿现场待裁决（严禁自动删目录）\n"
                f"任务：{r['task_title']}\n"
                f"设备：{r['host_id']} · 仓库：{r['repo_key']}\n"
                f"分支：{r['branch_name']}{diff_bit}{dirty_bit}\n"
                f"说明：原执行租约已过期失联，请选择「重派续跑」或「丢弃工作树」。"
            )
            _enqueue_worktree_owner_notice(
                conn,
                workspace_id=workspace_id,
                task_id=r["task_id"],
                kind="worktree_orphan",
                text=msg,
                dedupe_key=f"wt-orphan:{r['task_id']}:{r['host_id']}:{r['unknown_wake_id']}",
                extra={
                    "host_id": r["host_id"],
                    "repo_key": r["repo_key"],
                    "branch_name": r["branch_name"],
                    "worktree_decision": True,
                },
                stamp=stamp,
            )
            orphans_flagged.append(
                {
                    "task_id": r["task_id"],
                    "host_id": r["host_id"],
                    "branch_name": r["branch_name"],
                    "unknown_wake_id": r["unknown_wake_id"],
                }
            )

        # 2. Overdue `merged` or `CANCELLED` worktrees past grace period -> `prune_requested`
        prune_rows = conn.execute(
            """SELECT w.*, t.title AS task_title, t.state AS task_state
               FROM task_worktrees w
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               WHERE w.workspace_id=?
                 AND (
                   (w.state='merged' AND w.updated_at<=?)
                   OR (t.state='CANCELLED' AND w.state IN ('active','awaiting_review','merged')
                       AND w.updated_at<=? AND t.updated_at<=?)
                 )
                 AND NOT EXISTS (
                   SELECT 1 FROM wake_events we
                   WHERE we.workspace_id=w.workspace_id
                     AND we.task_id=w.task_id AND we.status='unknown'
                 )""",
            (workspace_id, cutoff, cutoff, cutoff),
        ).fetchall()
        for r in prune_rows:
            prune_reason = (
                f"patrol 自动清理：{r['state']}/{r['task_state']} "
                f"已超过 {prune_grace_hours}h 宽限期"
            )
            conn.execute(
                """UPDATE task_worktrees
                   SET state='prune_requested', requested_action='prune',
                       requested_by='patrol', requested_at=?, updated_at=?
                   WHERE workspace_id=? AND task_id=? AND host_id=?""",
                (stamp, stamp, workspace_id, r["task_id"], r["host_id"]),
            )
            _append_worktree_event(
                conn,
                workspace_id=workspace_id,
                task_id=r["task_id"],
                actor_id="patrol",
                kind="worktree_prune_requested",
                after={
                    "host_id": r["host_id"],
                    "repo_key": r["repo_key"],
                    "branch_name": r["branch_name"],
                    "action": "prune",
                    "state": "prune_requested",
                },
                reason=prune_reason,
                source_ref=f"worktree:{r['host_id']}:{r['branch_name']}",
                stamp=stamp,
            )
            prune_scheduled.append(
                {
                    "task_id": r["task_id"],
                    "host_id": r["host_id"],
                    "branch_name": r["branch_name"],
                    "previous_state": r["state"],
                }
            )

        # 3. Conflict worktrees -> deduped owner decision card (even if task is DONE)
        conf_rows = conn.execute(
            """SELECT w.*, t.title AS task_title
               FROM task_worktrees w
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               WHERE w.workspace_id=? AND w.state='conflict' AND t.state!='CANCELLED'""",
            (workspace_id,),
        ).fetchall()
        for r in conf_rows:
            msg = (
                f"工作树冲突停机保护\n"
                f"任务：{r['task_title']}\n"
                f"设备：{r['host_id']} · 仓库：{r['repo_key']}\n"
                f"分支：{r['branch_name']}\n"
                f"原因：{r['last_error'] or 'HEAD 校验不一致或合并冲突'}"
            )
            sent = _enqueue_worktree_owner_notice(
                conn,
                workspace_id=workspace_id,
                task_id=r["task_id"],
                kind="worktree_conflict",
                text=msg,
                dedupe_key=f"wt-conflict:{r['task_id']}:{r['host_id']}:{r['updated_at']}",
                extra={
                    "host_id": r["host_id"],
                    "repo_key": r["repo_key"],
                    "branch_name": r["branch_name"],
                    "worktree_decision": True,
                },
                stamp=stamp,
            )
            if sent:
                conflicts_notified.append(
                    {
                        "task_id": r["task_id"],
                        "host_id": r["host_id"],
                        "branch_name": r["branch_name"],
                    }
                )

    return {
        "prune_scheduled": prune_scheduled,
        "orphans_flagged": orphans_flagged,
        "conflicts_notified": conflicts_notified,
    }
