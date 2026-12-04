"""Private inboxes for agent runtimes. Each credential names exactly one workspace member."""
import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime, timezone

from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation, NotFound
from .storage import read_snapshot, utc_now, write_transaction

REPORT_WORK_CLASS = "agent-reports"
ONLINE_WINDOW_SECONDS = 600


def roster(conn, workspace):
    return [tuple(row) for row in conn.execute("""SELECT p.id,p.display_name FROM executor_bindings b
        JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id JOIN principals p ON p.id=b.principal_id
        WHERE b.workspace_id=? AND m.active=1 AND p.active=1 AND p.kind='agent' AND m.role='editor'
        ORDER BY p.display_name,p.id""", (workspace,))]


DISPATCH_ROWS = """FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
    JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id
    JOIN executor_bindings b ON b.workspace_id=r.workspace_id AND b.principal_id=r.current_executor_id
    JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id
    JOIN principals p ON p.id=m.principal_id
    WHERE w.workspace_id=? AND b.principal_id=? AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume')
    AND r.status='active' AND r.autonomy_level!='human_executes' AND t.state NOT IN ('DONE','CANCELLED')
    AND m.active=1 AND m.role='editor' AND p.active=1 AND p.kind='agent'
    AND (w.status='pending' OR (w.status='leased' AND w.host_run_ref='executor:'||b.principal_id||':'||r.version))"""


def register(database, workspace, principal, name, token):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise InvalidOperation("use a dedicated random executor token of at least 32 characters")
    register_digest(database, workspace, principal, name, hashlib.sha256(token.encode()).hexdigest())


def register_digest(database, workspace, principal, name, digest, *, connection=None):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise InvalidOperation("expected a SHA-256 credential fingerprint")
    now = utc_now()
    with (write_transaction(database) if connection is None else nullcontext(connection)) as conn:
        conn.execute("INSERT OR IGNORE INTO principals(id,display_name,kind,created_at) VALUES(?,?,'agent',?)",
                     (principal, name, now))
        conn.execute("INSERT OR IGNORE INTO memberships(workspace_id,principal_id,role) VALUES(?,?,'editor')",
                     (workspace, principal))
        member = conn.execute("""SELECT p.kind, p.active, m.role, m.active FROM memberships m JOIN principals p
                              ON p.id=m.principal_id WHERE m.workspace_id=? AND p.id=?""", (workspace, principal)).fetchone()
        if tuple(member) != ("agent", 1, "editor", 1):
            raise Forbidden("existing identity is not an active agent editor")
        existing = conn.execute("SELECT token_hash FROM executor_bindings WHERE workspace_id=? AND principal_id=?",
                                (workspace, principal)).fetchone()
        w_owner = conn.execute("SELECT owner_id FROM workspaces WHERE id=?", (workspace,)).fetchone()
        if w_owner:
            for cap in ("memory.read", "memory.write"):
                conn.execute(
                    """INSERT OR IGNORE INTO memory_context_grants(
                         workspace_id, actor_principal_id, memory_user_id, capability,
                         granted_by_principal_id, grant_source_ref, created_at
                       ) VALUES(?,?,?,?,?,?,?)""",
                    (workspace, principal, f"workbench:{workspace}", cap, w_owner[0], f"executor-enroll:{principal}", now),
                )
        if existing:
            if existing[0] != digest:
                raise InvalidOperation("a different credential is already registered for this executor")
            return
        conn.execute("INSERT INTO executor_bindings VALUES(?,?,?)", (workspace, principal, digest))
        # Older releases recorded the first assignment without a wake event. Backfill existing open work once.
        conn.execute("""INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,created_at,updated_at)
            SELECT 'wake-'||lower(hex(randomblob(16))),r.workspace_id,r.task_id,'workbench.assignment',
                   'register:'||r.task_id||':'||r.version,'responsibility_changed','workdesk://assignment/'||r.task_id,?,?
            FROM task_responsibilities r JOIN tasks t ON t.id=r.task_id AND t.workspace_id=r.workspace_id
            WHERE r.workspace_id=? AND r.current_executor_id=? AND r.status='active' AND r.autonomy_level!='human_executes'
              AND t.state NOT IN ('DONE','CANCELLED') AND NOT EXISTS (SELECT 1 FROM wake_events w
                WHERE w.workspace_id=r.workspace_id AND w.task_id=r.task_id
                AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume')
                AND w.status IN ('pending','leased','unknown','deferred'))""",
                     (now, now, workspace, principal))


def resolve(database, authorization):
    if not authorization or not authorization.startswith("Bearer "):
        return None
    digest = hashlib.sha256(authorization[7:].encode()).hexdigest()
    with read_snapshot(database) as conn:
        row = conn.execute("""SELECT b.workspace_id,b.principal_id FROM executor_bindings b JOIN memberships m
              ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id JOIN principals p ON p.id=m.principal_id
              WHERE b.token_hash=? AND m.active=1 AND p.active=1 AND p.kind='agent' AND m.role='editor'""", (digest,)).fetchone()
    return ActorContext(*row, "editor", "executor") if row else None


def _parse_utc(ts: str | None):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_online(last_seen_at: str | None, now: str | None = None, *, window_seconds: int = ONLINE_WINDOW_SECONDS) -> bool:
    seen = _parse_utc(last_seen_at)
    ref = _parse_utc(now or utc_now())
    if not seen or not ref:
        return False
    return (ref - seen).total_seconds() <= window_seconds


def record_heartbeat(database, actor: ActorContext, data: dict, *, now: str | None = None) -> dict:
    if actor.source != "executor":
        raise Forbidden("use the registered executor channel")
    stamp = now or utc_now()
    status = str(data.get("status") or "idle").strip().lower()
    if status not in ("idle", "busy", "offline"):
        raise InvalidOperation("status must be idle, busy or offline", field="status")
    wake_enabled = 1 if data.get("wake_enabled") else 0
    active_assignment = str(data.get("active_assignment_id") or "").strip()[:120] or None
    active_task = str(data.get("active_task_id") or "").strip()[:120] or None
    hostname = str(data.get("hostname") or "").strip()[:120]
    raw_repos = data.get("repos") or []
    if not isinstance(raw_repos, list):
        raise InvalidOperation("repos must be a list", field="repos")
    repos = []
    for item in raw_repos[:60]:
        if isinstance(item, str) and item.strip():
            repos.append({"name": item.strip()[:120], "branch": "", "dirty": False})
        elif isinstance(item, dict) and str(item.get("name") or "").strip():
            entry = {
                "name": str(item["name"]).strip()[:120],
                "branch": str(item.get("branch") or "").strip()[:80],
                "dirty": bool(item.get("dirty")),
            }
            if item.get("remote"):
                entry["remote"] = str(item["remote"]).strip()[:160]
            repos.append(entry)
    raw_caps = data.get("capabilities") or {}
    if not isinstance(raw_caps, dict):
        raise InvalidOperation("capabilities must be an object", field="capabilities")
    caps = {}
    for k, v in list(raw_caps.items())[:20]:
        key = str(k).strip()[:60]
        if not key:
            continue
        if isinstance(v, (bool, int, float)) or v is None:
            caps[key] = v
        elif isinstance(v, str):
            caps[key] = v.strip()[:300]
        elif isinstance(v, dict):
            caps[key] = {str(sk)[:40]: (str(sv)[:200] if isinstance(sv, str) else sv)
                         for sk, sv in list(v.items())[:10]
                         if isinstance(sv, (str, int, float, bool)) or sv is None}
    with write_transaction(database) as conn:
        conn.execute(
            """INSERT INTO executor_heartbeats(workspace_id,principal_id,last_seen_at,status,wake_enabled,
                 active_assignment_id,active_task_id,hostname,repos_json,capabilities_json)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(workspace_id,principal_id) DO UPDATE SET
                 last_seen_at=excluded.last_seen_at,
                 status=excluded.status,
                 wake_enabled=excluded.wake_enabled,
                 active_assignment_id=excluded.active_assignment_id,
                 active_task_id=excluded.active_task_id,
                 hostname=excluded.hostname,
                 repos_json=excluded.repos_json,
                 capabilities_json=excluded.capabilities_json""",
            (actor.workspace_id, actor.principal_id, stamp, status, wake_enabled,
             active_assignment, active_task, hostname,
             json.dumps(repos, ensure_ascii=False), json.dumps(caps, ensure_ascii=False)))
    return {
        "executor_id": actor.principal_id,
        "recorded_at": stamp,
        "status": status,
        "wake_enabled": bool(wake_enabled),
        "repo_count": len(repos),
    }


def heartbeats_map(conn, workspace: str, now: str | None = None) -> dict[str, dict]:
    ref = now or utc_now()
    rows = conn.execute(
        """SELECT principal_id, last_seen_at, status, wake_enabled, active_assignment_id,
                  active_task_id, hostname, repos_json, capabilities_json
           FROM executor_heartbeats WHERE workspace_id=?""",
        (workspace,)).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        online = is_online(r["last_seen_at"], ref) and r["status"] != "offline"
        try:
            repos = json.loads(r["repos_json"] or "[]")
        except ValueError:
            repos = []
        try:
            caps = json.loads(r["capabilities_json"] or "{}")
        except ValueError:
            caps = {}
        out[r["principal_id"]] = {
            "last_seen_at": r["last_seen_at"],
            "online": online,
            "runner_status": r["status"] if online else "offline",
            "wake_enabled": bool(r["wake_enabled"]),
            "active_assignment_id": r["active_assignment_id"] if online else None,
            "active_task_id": r["active_task_id"] if online else None,
            "hostname": r["hostname"] or "",
            "repos": repos,
            "capabilities": caps,
        }
    return out


def roster_details(database, actor, *, now: str | None = None):
    ref = now or utc_now()
    with read_snapshot(database) as conn:
        hbs = heartbeats_map(conn, actor.workspace_id, ref)
        rows = conn.execute("""SELECT p.id AS principal_id, p.display_name, k.client, d.label AS device_label
            FROM executor_bindings b
            JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id
            JOIN principals p ON p.id=b.principal_id
            LEFT JOIN coding_device_clients k ON k.workspace_id=b.workspace_id AND k.principal_id=b.principal_id
            LEFT JOIN coding_devices d ON d.id=k.device_id AND d.revoked_at IS NULL
            WHERE b.workspace_id=? AND m.active=1 AND p.active=1 AND p.kind='agent' AND m.role='editor'
            ORDER BY p.display_name, p.id""", (actor.workspace_id,)).fetchall()
        agents = []
        for r in rows:
            hb = hbs.get(r["principal_id"]) or {}
            caps = hb.get("capabilities") or {}
            agents.append({
                "principal_id": r["principal_id"],
                "display_name": r["display_name"],
                "client": r["client"],
                "device_label": r["device_label"] or hb.get("hostname") or None,
                "is_self": r["principal_id"] == actor.principal_id,
                "online": bool(hb.get("online")),
                "last_seen_at": hb.get("last_seen_at"),
                "runner_status": hb.get("runner_status") or "unknown",
                "wake_enabled": bool(hb.get("wake_enabled")),
                "active_task_id": hb.get("active_task_id"),
                "repos": hb.get("repos") or [],
                "recent_run": caps.get("recent_run"),
            })
        return {"executor_id": actor.principal_id, "agents": agents}


def inbox(database, actor):
    with read_snapshot(database) as conn:
        rows = conn.execute("""SELECT w.id AS assignment_id, w.origin, w.kind AS wake_kind,
                         t.id AS task_id, t.project_id, t.title, t.goal, t.next_action, t.done_summary,
                         t.priority, t.state, w.status, w.created_at,
                         pr.title AS project_title """ + DISPATCH_ROWS.replace(
                             "FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id",
                             "FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id"
                         ) +
                         " ORDER BY (w.status='leased') DESC,t.priority,w.created_at,w.id",
                         (actor.workspace_id, actor.principal_id)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            tid = item["task_id"]
            chk = conn.execute(
                """SELECT id, author_id, verified_at, repo_ref, completed_steps_json, unverified_json,
                          next_action, blockers_json, created_at
                   FROM work_checkpoints WHERE workspace_id=? AND task_id=?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (actor.workspace_id, tid)).fetchone()
            if chk:
                item["latest_checkpoint"] = {
                    "id": chk["id"],
                    "author_id": chk["author_id"],
                    "verified_at": chk["verified_at"],
                    "repo_ref": chk["repo_ref"],
                    "completed_steps": json.loads(chk["completed_steps_json"] or "[]"),
                    "unverified": json.loads(chk["unverified_json"] or "[]"),
                    "next_action": chk["next_action"],
                    "blockers": json.loads(chk["blockers_json"] or "[]"),
                    "created_at": chk["created_at"],
                }
            else:
                item["latest_checkpoint"] = None

            resume_ctx: dict = {}
            apr = conn.execute(
                """SELECT id, request_summary, status, decided_at
                   FROM approval_requests WHERE workspace_id=? AND task_id=? AND status IN ('approved','denied','expired')
                   ORDER BY decided_at DESC, rowid DESC LIMIT 1""",
                (actor.workspace_id, tid)).fetchone()
            if apr:
                resume_ctx["latest_approval"] = dict(apr)
            hum = conn.execute(
                """SELECT id, title, request_kind, status, response_json, responded_at, assignee_principal_id
                   FROM human_action_requests WHERE workspace_id=? AND task_id=? AND status IN ('completed','declined')
                   ORDER BY responded_at DESC, rowid DESC LIMIT 1""",
                (actor.workspace_id, tid)).fetchone()
            if hum:
                resp_obj = {}
                try:
                    resp_obj = json.loads(hum["response_json"] or "{}")
                except ValueError:
                    pass
                resume_ctx["latest_human_response"] = {
                    "id": hum["id"],
                    "title": hum["title"],
                    "request_kind": hum["request_kind"],
                    "status": hum["status"],
                    "response": resp_obj,
                    "responded_at": hum["responded_at"],
                    "responder_id": hum["assignee_principal_id"],
                }
            dlvs = [dict(d) for d in conn.execute(
                """SELECT id, title, artifact_ref, status, revision, updated_at
                   FROM deliverables WHERE workspace_id=? AND task_id=? ORDER BY updated_at DESC LIMIT 10""",
                (actor.workspace_id, tid))]
            if dlvs:
                resume_ctx["deliverables"] = dlvs
            rework_ev = conn.execute(
                """SELECT kind, actor_id, reason, occurred_at FROM task_events
                   WHERE workspace_id=? AND task_id=? AND kind IN ('deliverable_rejected','deliverable_review_required','rework_requested')
                   ORDER BY recorded_at DESC, rowid DESC LIMIT 1""",
                (actor.workspace_id, tid)).fetchone()
            if rework_ev:
                resume_ctx["latest_rework"] = dict(rework_ev)
            delegated = []
            for d in conn.execute(
                    """SELECT d.related_task_id, d.status AS dep_status, d.holder_name, c.title, c.state, c.done_summary
                       FROM dependencies d JOIN tasks c ON c.workspace_id=d.workspace_id AND c.id=d.related_task_id
                       WHERE d.workspace_id=? AND d.task_id=? AND d.kind='prerequisite_task'
                       ORDER BY d.created_at DESC LIMIT 5""", (actor.workspace_id, tid)):
                child = {"task_id": d["related_task_id"], "title": d["title"], "state": d["state"],
                         "executor": d["holder_name"], "waiting": d["dep_status"] == "open",
                         "result": (d["done_summary"] or "").strip()[-1500:]}
                child["deliverables"] = [dict(x) for x in conn.execute(
                    """SELECT id, title, artifact_ref, status, revision FROM deliverables
                       WHERE workspace_id=? AND task_id=? ORDER BY updated_at DESC LIMIT 5""",
                    (actor.workspace_id, d["related_task_id"]))]
                delegated.append(child)
            if delegated:
                resume_ctx["delegated_results"] = delegated
            item["resume_context"] = resume_ctx or None
            out.append(item)
        return {"executor_id": actor.principal_id, "assignments": out}


def assignment(conn, actor, assignment_id):
    assign_rows = DISPATCH_ROWS.replace(
        "AND (w.status='pending' OR (w.status='leased' AND w.host_run_ref='executor:'||b.principal_id||':'||r.version))",
        "AND (w.status='pending' OR (w.status IN ('leased','unknown') AND w.host_run_ref='executor:'||b.principal_id||':'||r.version))",
    )
    row = conn.execute("SELECT w.id,w.status,t.id AS task_id,t.version,r.version AS assignment_version " +
                       assign_rows + " AND w.id=?", (actor.workspace_id, actor.principal_id, assignment_id)).fetchone()
    if row is None:
        raise NotFound("assignment is no longer in this executor's inbox")
    return row
