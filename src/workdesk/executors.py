"""Private inboxes for agent runtimes. Each credential names exactly one workspace member."""
import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import uuid

from . import worktrees
from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation, NotFound
from .storage import read_snapshot, utc_now, write_transaction

REPORT_WORK_CLASS = "agent-reports"
ONLINE_WINDOW_SECONDS = 600
FRESH_BUSY_SECONDS = 45
FRESH_IDLE_SECONDS = 210
STALE_BUSY_SECONDS = 180
POOL_PREFIX = "pool:"
POOL_DEV = "pool:dev"
POOL_REVIEW = "pool:review"
_POOL_ID_RE = re.compile(r"^pool:[a-z0-9][a-z0-9_-]{0,40}$")
_TAIL_SECRET_RE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]{8,}|(?:sk|ghp|gho|glpat|xox[baprs])-[A-Za-z0-9_-]{10,}|"
    r"(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+|https?://[^/\s:@]+:[^/\s@]+@\S+)"
)
_VALID_LIVE_STATES = frozenset({
    "starting", "working", "subproc", "waiting_human", "wrap_up", "stalled", "exited", "dead_unexpected",
})


def is_pool_id(principal_id: str | None) -> bool:
    return bool(isinstance(principal_id, str) and _POOL_ID_RE.fullmatch(principal_id.strip()))


def ensure_pool_principal(conn, workspace_id: str, pool_id: str, now: str) -> str:
    """Ensure a logical capability pool (e.g. `pool:dev`, `pool:review`) exists in principals/memberships
    without creating an executor_bindings token row, so task_responsibilities FKs stay valid."""
    clean = (pool_id or "").strip()
    if not is_pool_id(clean):
        raise InvalidOperation(
            f"invalid logical pool id {pool_id!r}; expected 'pool:<name>'", field="executor_id"
        )
    label = f"Pool ({clean[len(POOL_PREFIX):]})"
    conn.execute(
        "INSERT OR IGNORE INTO principals(id,display_name,kind,active,created_at) VALUES(?,?,'agent',1,?)",
        (clean, label, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO memberships(workspace_id,principal_id,role,active) VALUES(?,?,'editor',1)",
        (workspace_id, clean),
    )
    return clean


def roster(conn, workspace):
    return [tuple(row) for row in conn.execute("""SELECT p.id,p.display_name FROM executor_bindings b
        JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id JOIN principals p ON p.id=b.principal_id
        WHERE b.workspace_id=? AND m.active=1 AND p.active=1 AND p.kind='agent' AND m.role='editor'
        ORDER BY p.display_name,p.id""", (workspace,))]


EXECUTOR_WAKE_ORIGINS = (
    "workbench.assignment",
    "workbench.handoff",
    "workbench.resume",
    "workbench.rework",
    "workbench.continue",
)

DISPATCH_ROWS = """FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
    JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id
    JOIN executor_bindings b ON b.workspace_id=r.workspace_id AND b.principal_id=r.current_executor_id
    JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id
    JOIN principals p ON p.id=m.principal_id
    WHERE w.workspace_id=? AND b.principal_id=? AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
    AND r.status='active' AND r.autonomy_level!='human_executes' AND t.state NOT IN ('DONE','CANCELLED','BLOCKED')
    AND m.active=1 AND m.role='editor' AND p.active=1 AND p.kind='agent'
    AND (w.status='pending' OR (w.status='leased' AND w.host_run_ref='executor:'||b.principal_id||':'||r.version))"""

REVIEW_DISPATCH_ROWS = """FROM wake_events w
    JOIN deliverables d ON d.workspace_id=w.workspace_id AND d.id=w.deferred_ref
    JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
    JOIN executor_bindings b ON b.workspace_id=d.workspace_id AND b.principal_id=d.review_executor_id
    JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id
    JOIN principals p ON p.id=m.principal_id
    WHERE w.workspace_id=? AND b.principal_id=? AND w.origin='workbench.review'
    AND d.status IN ('SUBMITTED','ACKNOWLEDGED') AND d.review_status='in_review'
    AND t.state NOT IN ('DONE','CANCELLED')
    AND m.active=1 AND m.role='editor' AND p.active=1 AND p.kind='agent'
    AND (w.status='pending' OR (w.status='leased' AND w.host_run_ref='review:'||b.principal_id||':v'||d.revision))"""


def find_active_tasks(
    database,
    actor: ActorContext,
    *,
    project_id: str = "",
    query: str = "",
    limit: int = 15,
) -> dict:
    """Return active, non-standing business tasks so interactive Agents can attach/revise
    existing tasks before creating duplicates (no audit_read required; workspace-scoped)."""
    lim = max(1, min(30, int(limit or 15)))
    clean_proj = (project_id or "").strip()
    clean_q = (query or "").strip().lower()
    tokens = [t for t in re.split(r"[\s/_,，。、：:()（）\-]+", clean_q) if len(t) >= 2][:8]
    with read_snapshot(database) as conn:
        rows = conn.execute(
            """SELECT t.id, t.title, t.state, t.priority, t.project_id, t.updated_at,
                      p.title AS project_name,
                      r.current_executor_id,
                      (SELECT COUNT(*) FROM deliverables d
                       WHERE d.workspace_id=t.workspace_id AND d.task_id=t.id
                         AND d.status NOT IN ('ACCEPTED','REJECTED')) AS open_deliverables
               FROM tasks t
               LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
               LEFT JOIN task_responsibilities r
                 ON r.workspace_id=t.workspace_id AND r.task_id=t.id AND r.status='active'
               WHERE t.workspace_id=? AND t.state NOT IN ('DONE','CANCELLED')
                 AND t.title NOT LIKE '% 开发进度'
               ORDER BY t.updated_at DESC LIMIT 200""",
            (actor.workspace_id,),
        ).fetchall()

    scored: list[tuple[int, str, dict]] = []
    for row in rows:
        tid = row["id"]
        title_low = (row["title"] or "").lower()
        proj_low = (row["project_name"] or "").lower()
        score = 0
        if clean_proj and (row["project_id"] == clean_proj or proj_low == clean_proj.lower()):
            score += 50
        if row["current_executor_id"] == actor.principal_id:
            score += 20
        elif row["current_executor_id"] in (None, "", POOL_DEV):
            score += 5
        if clean_q:
            if clean_q in title_low:
                score += 60
            elif tokens:
                hits = sum(1 for tok in tokens if tok in title_low or tok in proj_low)
                if hits == 0 and not clean_proj:
                    continue
                score += hits * 15
        scored.append((
            score,
            row["updated_at"] or "",
            {
                "task_id": tid,
                "title": row["title"],
                "state": row["state"],
                "priority": row["priority"],
                "project_id": row["project_id"],
                "project_name": row["project_name"] or "",
                "current_executor_id": row["current_executor_id"] or "",
                "open_deliverables": int(row["open_deliverables"] or 0),
                "updated_at": row["updated_at"],
                "match_score": score,
            },
        ))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {
        "executor_id": actor.principal_id,
        "tasks": [item[2] for item in scored[:lim]],
    }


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
                AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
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


def heartbeat_freshness(
    last_seen_at: str | None,
    status: str | None = "idle",
    now: str | None = None,
    *,
    window_seconds: int = ONLINE_WINDOW_SECONDS,
) -> tuple[int | None, str, bool]:
    """Return (age_seconds, freshness['fresh'|'delayed'|'offline'], online)."""
    seen = _parse_utc(last_seen_at)
    ref = _parse_utc(now or utc_now())
    if not seen or not ref:
        return None, "offline", False
    age = max(0, int((ref - seen).total_seconds()))
    st = str(status or "idle").strip().lower()
    if st == "offline" or age > window_seconds:
        return age, "offline", False
    fresh_limit = FRESH_BUSY_SECONDS if st == "busy" else FRESH_IDLE_SECONDS
    return age, ("fresh" if age <= fresh_limit else "delayed"), True


def _has_active_runs_table(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='executor_active_runs'"
    ).fetchone() is not None


def clear_active_run(conn, workspace_id: str, assignment_id: str | None) -> None:
    """Remove a settled assignment from `executor_active_runs` (no-op on pre-v32 DBs)."""
    if not assignment_id or not _has_active_runs_table(conn):
        return
    conn.execute(
        "DELETE FROM executor_active_runs WHERE workspace_id=? AND assignment_id=?",
        (workspace_id, str(assignment_id)),
    )


def derive_live_state(
    *,
    telemetry: dict | None,
    health_signal: str = "healthy",
    freshness: str = "fresh",
    heartbeat_age_seconds: int | None = None,
    has_pending_human: bool = False,
) -> str:
    """Derive Orca-inspired five-state live badge from verified OS/stream/heartbeat signals."""
    tel = telemetry if isinstance(telemetry, dict) else {}
    if tel.get("pid_alive") is False or tel.get("live_state") == "dead_unexpected":
        return "stalled"
    if health_signal in ("stalled", "looping"):
        return "stalled"
    if freshness == "offline" or (heartbeat_age_seconds is not None and heartbeat_age_seconds > STALE_BUSY_SECONDS):
        return "stalled"
    if has_pending_human:
        return "waiting_human"
    if str(tel.get("phase") or "main").strip().lower() == "wrap_up":
        return "wrap_up"
    if bool(tel.get("subproc_active")):
        return "subproc"
    return "working"


def _upsert_active_run(
    conn,
    *,
    workspace_id: str,
    executor_id: str,
    host_id: str,
    assignment_id: str,
    task_id: str | None,
    telemetry: dict | None,
    stamp: str,
) -> None:
    if not assignment_id or not _has_active_runs_table(conn):
        return
    tid = (task_id or "").strip()
    if not tid:
        wrow = conn.execute(
            "SELECT task_id FROM wake_events WHERE workspace_id=? AND id=?",
            (workspace_id, assignment_id),
        ).fetchone()
        tid = str(wrow["task_id"] or "") if wrow else ""
    existing = conn.execute(
        "SELECT started_at, telemetry_json FROM executor_active_runs WHERE workspace_id=? AND assignment_id=?",
        (workspace_id, assignment_id),
    ).fetchone()
    tel = _sanitize_run_telemetry(telemetry) if isinstance(telemetry, dict) and telemetry else {}
    if not tel and existing is not None:
        # Preserve rich telemetry across bare control-ack heartbeats; only refresh heartbeat timestamp.
        conn.execute(
            """UPDATE executor_active_runs
               SET host_id=CASE WHEN ?!='' THEN ? ELSE host_id END,
                   last_heartbeat_at=?, updated_at=?
               WHERE workspace_id=? AND assignment_id=?""",
            (host_id, host_id, stamp, stamp, workspace_id, assignment_id),
        )
        return
    if existing is not None:
        try:
            prev_tel = json.loads(existing["telemetry_json"] or "{}")
            if isinstance(prev_tel, dict):
                merged = dict(prev_tel)
                merged.update(tel)
                tel = merged
        except ValueError:
            pass
    health, signals = classify_run_health(tel)
    live_state = derive_live_state(
        telemetry=tel, health_signal=health, freshness="fresh", heartbeat_age_seconds=0,
    )
    if tel.get("live_state") == "dead_unexpected" or tel.get("pid_alive") is False:
        live_state = "dead_unexpected"
    phase = str(tel.get("phase") or "main")
    if phase not in ("main", "wrap_up"):
        phase = "main"
    started_at = str(existing["started_at"]) if existing else stamp
    pid_alive_i = 0 if tel.get("pid_alive") is False else 1
    conn.execute(
        """INSERT INTO executor_active_runs(
             workspace_id, assignment_id, task_id, executor_id, host_id,
             worker_pid, child_pid, child_cmdline, phase, live_state,
             health_signal, signals_json, pid_alive, subproc_active, has_real_activity,
             elapsed_seconds, idle_seconds, step_count, repeat_count,
             context_tokens, context_window, context_percent,
             focus, last_action, recent_steps, live_tail,
             branch_name, head_sha, dirty_count, diff_summary,
             telemetry_json, started_at, last_heartbeat_at, last_activity_at, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(workspace_id, assignment_id) DO UPDATE SET
             task_id=CASE WHEN excluded.task_id!='' THEN excluded.task_id ELSE executor_active_runs.task_id END,
             executor_id=excluded.executor_id,
             host_id=CASE WHEN excluded.host_id!='' THEN excluded.host_id ELSE executor_active_runs.host_id END,
             worker_pid=COALESCE(excluded.worker_pid, executor_active_runs.worker_pid),
             child_pid=excluded.child_pid,
             child_cmdline=excluded.child_cmdline,
             phase=excluded.phase,
             live_state=excluded.live_state,
             health_signal=excluded.health_signal,
             signals_json=excluded.signals_json,
             pid_alive=excluded.pid_alive,
             subproc_active=excluded.subproc_active,
             has_real_activity=excluded.has_real_activity,
             elapsed_seconds=excluded.elapsed_seconds,
             idle_seconds=excluded.idle_seconds,
             step_count=excluded.step_count,
             repeat_count=excluded.repeat_count,
             context_tokens=COALESCE(excluded.context_tokens, executor_active_runs.context_tokens),
             context_window=COALESCE(excluded.context_window, executor_active_runs.context_window),
             context_percent=COALESCE(excluded.context_percent, executor_active_runs.context_percent),
             focus=excluded.focus,
             last_action=excluded.last_action,
             recent_steps=excluded.recent_steps,
             live_tail=CASE WHEN excluded.live_tail!='' THEN excluded.live_tail ELSE executor_active_runs.live_tail END,
             branch_name=CASE WHEN excluded.branch_name!='' THEN excluded.branch_name ELSE executor_active_runs.branch_name END,
             head_sha=CASE WHEN excluded.head_sha!='' THEN excluded.head_sha ELSE executor_active_runs.head_sha END,
             dirty_count=excluded.dirty_count,
             diff_summary=CASE WHEN excluded.diff_summary!='' THEN excluded.diff_summary ELSE executor_active_runs.diff_summary END,
             telemetry_json=excluded.telemetry_json,
             last_heartbeat_at=excluded.last_heartbeat_at,
             last_activity_at=COALESCE(excluded.last_activity_at, executor_active_runs.last_activity_at),
             updated_at=excluded.updated_at""",
        (
            workspace_id, assignment_id, tid, executor_id, host_id,
            tel.get("worker_pid"), tel.get("child_pid"), str(tel.get("child_cmdline") or ""),
            phase, live_state, health, json.dumps(signals, ensure_ascii=False),
            pid_alive_i, 1 if tel.get("subproc_active") else 0, 1 if tel.get("has_real_activity") else 0,
            int(tel.get("elapsed_seconds") or 0), int(tel.get("idle_seconds") or 0),
            int(tel.get("step_count") or 0), int(tel.get("repeat_count") or 0),
            tel.get("context_tokens"), tel.get("context_window"), tel.get("context_percent"),
            str(tel.get("focus") or ""), str(tel.get("last_action") or ""),
            str(tel.get("recent_steps") or ""), str(tel.get("live_tail") or ""),
            str(tel.get("branch_name") or ""), str(tel.get("head_sha") or ""),
            int(tel.get("dirty_count") or 0), str(tel.get("diff_summary") or ""),
            json.dumps(tel, ensure_ascii=False), started_at, stamp,
            tel.get("last_activity_at") or (stamp if tel.get("has_real_activity") else None),
            stamp,
        ),
    )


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
            br = str(item.get("git_branch") or item.get("branch") or "").strip()[:80]
            entry = {
                "name": str(item["name"]).strip()[:120],
                "branch": br,
                "git_branch": br,
                "dirty": bool(item.get("dirty")),
                "path_ok": bool(item.get("path_ok", True)),
            }
            if item.get("remote"):
                entry["remote"] = str(item["remote"]).strip()[:160]
            repos.append(entry)
    raw_bindings = data.get("repo_bindings")
    repo_bindings = []
    if isinstance(raw_bindings, list):
        for item in raw_bindings[:60]:
            if isinstance(item, dict) and str(item.get("name") or "").strip():
                br = str(item.get("git_branch") or item.get("branch") or "").strip()[:80]
                repo_bindings.append({
                    "name": str(item["name"]).strip()[:120],
                    "path_ok": bool(item.get("path_ok", True)),
                    "git_branch": br,
                    "dirty": bool(item.get("dirty")),
                })
    raw_models = data.get("models_catalog")
    models_catalog: list[str] | dict[str, list[str]] | None = None
    if isinstance(raw_models, list):
        models_catalog = [str(m).strip()[:120] for m in raw_models[:40] if str(m).strip()]
    elif isinstance(raw_models, dict):
        models_catalog = {
            str(k).strip()[:60]: [str(m).strip()[:120] for m in v[:30] if str(m).strip()]
            for k, v in list(raw_models.items())[:16]
            if str(k).strip() and isinstance(v, list)
        }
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
                         for sk, sv in list(v.items())[:16]
                         if isinstance(sv, (str, int, float, bool)) or sv is None}

    if repo_bindings:
        caps["repo_bindings"] = repo_bindings
    if models_catalog is not None:
        caps["models_catalog"] = models_catalog

    raw_tel = data.get("run_telemetry")
    sanitized_tel: dict | None = None
    if isinstance(raw_tel, dict):
        sanitized_tel = _sanitize_run_telemetry(raw_tel)
        caps["run_telemetry"] = sanitized_tel
    elif isinstance(caps.get("run_telemetry"), dict):
        sanitized_tel = _sanitize_run_telemetry(caps["run_telemetry"])
        caps["run_telemetry"] = sanitized_tel

    for slot_key in ("max_concurrent_runs", "active_slots"):
        raw_val = data.get(slot_key)
        if raw_val is not None and not isinstance(raw_val, bool):
            try:
                caps[slot_key] = max(0, min(16, int(raw_val)))
            except (TypeError, ValueError):
                pass

    raw_active_runs = data.get("active_runs")
    active_runs_batch: list[dict] = []
    if isinstance(raw_active_runs, list):
        for item in raw_active_runs[:16]:
            if isinstance(item, dict) and str(item.get("assignment_id") or "").strip():
                active_runs_batch.append(item)

    ack_aid = str(data.get("ack_control_assignment_id") or "").strip()[:120] or None
    renew_raw = data.get("renew_lease_seconds")
    renew_seconds = None
    if renew_raw is not None:
        try:
            renew_seconds = max(60, min(7200, int(renew_raw)))
        except (TypeError, ValueError) as exc:
            raise InvalidOperation("renew_lease_seconds must be an integer", field="renew_lease_seconds") from exc

    control_cmd: dict = {"action": "continue"}
    lease_extended_until: str | None = None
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

        if _has_active_runs_table(conn):
            # Purge any rows for this executor whose wake_event is no longer leased
            conn.execute(
                """DELETE FROM executor_active_runs
                   WHERE workspace_id=? AND executor_id=?
                     AND NOT EXISTS (
                       SELECT 1 FROM wake_events w
                       WHERE w.workspace_id=executor_active_runs.workspace_id
                         AND w.id=executor_active_runs.assignment_id
                         AND w.status='leased'
                     )""",
                (actor.workspace_id, actor.principal_id),
            )
            if status == "busy" and active_assignment:
                _upsert_active_run(
                    conn,
                    workspace_id=actor.workspace_id,
                    executor_id=actor.principal_id,
                    host_id=hostname,
                    assignment_id=active_assignment,
                    task_id=active_task,
                    telemetry=sanitized_tel,
                    stamp=stamp,
                )
            for item in active_runs_batch:
                a_id = str(item.get("assignment_id") or "").strip()[:120]
                if not a_id or a_id == active_assignment:
                    continue
                t_id = str(item.get("task_id") or "").strip()[:120] or None
                item_tel = item.get("run_telemetry") if isinstance(item.get("run_telemetry"), dict) else item
                _upsert_active_run(
                    conn,
                    workspace_id=actor.workspace_id,
                    executor_id=actor.principal_id,
                    host_id=hostname,
                    assignment_id=a_id,
                    task_id=t_id,
                    telemetry=item_tel,
                    stamp=stamp,
                )
            if status == "idle" and not active_assignment and not active_runs_batch and int(caps.get("active_slots") or 0) == 0:
                conn.execute(
                    "DELETE FROM executor_active_runs WHERE workspace_id=? AND executor_id=?",
                    (actor.workspace_id, actor.principal_id),
                )

        if ack_aid:
            conn.execute(
                """UPDATE executor_run_controls
                   SET status='acked', acked_at=?
                   WHERE workspace_id=? AND assignment_id=? AND executor_id=? AND status='pending'""",
                (stamp, actor.workspace_id, ack_aid, actor.principal_id))

        if status == "busy" and active_assignment and renew_seconds:
            new_until = (datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                         + timedelta(seconds=renew_seconds)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = conn.execute(
                """UPDATE wake_events
                   SET lease_until=?, updated_at=?
                   WHERE workspace_id=? AND id=? AND status='leased'
                     AND (host_run_ref LIKE ? OR host_run_ref LIKE ?)""",
                (new_until, stamp, actor.workspace_id, active_assignment,
                 f"executor:{actor.principal_id}:%", f"review:{actor.principal_id}:%"))
            if cur.rowcount:
                lease_extended_until = new_until

        if active_assignment:
            ctrl_row = conn.execute(
                """SELECT assignment_id, action, reason, requested_by, created_at
                   FROM executor_run_controls
                   WHERE workspace_id=? AND assignment_id=? AND executor_id=? AND status='pending'""",
                (actor.workspace_id, active_assignment, actor.principal_id)).fetchone()
            if ctrl_row:
                control_cmd = {
                    "action": ctrl_row["action"],
                    "assignment_id": ctrl_row["assignment_id"],
                    "reason": ctrl_row["reason"] or "",
                    "requested_by": ctrl_row["requested_by"],
                    "created_at": ctrl_row["created_at"],
                }

    out = {
        "executor_id": actor.principal_id,
        "recorded_at": stamp,
        "status": status,
        "wake_enabled": bool(wake_enabled),
        "repo_count": len(repos),
        "control": control_cmd,
    }
    if lease_extended_until:
        out["lease_until"] = lease_extended_until
    return out


def _sanitize_live_tail(raw_tail: str, *, max_lines: int = 18, max_chars: int = 1800) -> str:
    """Keep the most recent sanitized, secret-redacted log lines for live observability."""
    if not isinstance(raw_tail, str) or not raw_tail.strip():
        return ""
    cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw_tail)
    cleaned = _TAIL_SECRET_RE.sub("[REDACTED]", cleaned)
    lines = []
    for ln in cleaned.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        safe_ln = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", ln).rstrip()
        if safe_ln:
            lines.append(safe_ln[:220])
    if not lines:
        return ""
    joined = "\n".join(lines[-max_lines:])
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def _sanitize_run_telemetry(raw: dict) -> dict:
    """Keep a bounded, typed snapshot of active Run telemetry for patrol and coordinator inspection."""
    out: dict = {}
    for int_key in (
        "elapsed_seconds", "step_count", "idle_seconds", "repeat_count", "grace_seconds",
        "queue_timeout_s", "idle_timeout_s", "total_timeout_s",
        "context_tokens", "input_tokens", "output_tokens", "context_window",
        "worker_pid", "child_pid", "dirty_count",
    ):
        val = raw.get(int_key)
        if val is not None and not isinstance(val, bool):
            try:
                out[int_key] = max(0, int(val))
            except (TypeError, ValueError):
                pass
    raw_pct = raw.get("context_percent")
    if raw_pct is not None and not isinstance(raw_pct, bool):
        try:
            out["context_percent"] = round(max(0.0, min(100.0, float(raw_pct))), 2)
        except (TypeError, ValueError):
            pass
    for bool_key in ("subproc_active", "has_real_activity", "pid_alive"):
        if bool_key in raw and raw.get(bool_key) is not None:
            out[bool_key] = bool(raw.get(bool_key))
    phase = str(raw.get("phase") or "").strip().lower()
    if phase in ("main", "wrap_up"):
        out["phase"] = phase
    live_st = str(raw.get("live_state") or "").strip().lower()
    if live_st in _VALID_LIVE_STATES:
        out["live_state"] = live_st
    for str_key, limit in (
        ("focus", 200), ("last_action", 200), ("soft_deadline_at", 40), ("recent_steps", 400),
        ("child_cmdline", 160), ("branch_name", 80), ("head_sha", 40), ("diff_summary", 160),
        ("last_activity_at", 40),
    ):
        val = raw.get(str_key)
        if isinstance(val, str) and val.strip():
            out[str_key] = _TAIL_SECRET_RE.sub("[REDACTED]", val.strip())[:limit]
    raw_tail = raw.get("live_tail")
    if isinstance(raw_tail, str) and raw_tail.strip():
        tail = _sanitize_live_tail(raw_tail)
        if tail:
            out["live_tail"] = tail
    return out


def classify_run_health(
    telemetry: dict | None,
    *,
    idle_threshold_s: int = 900,
    repeat_threshold: int = 5,
    wrap_up_max_s: int = 360,
) -> tuple[str, list[str]]:
    """Deterministic Level-1 health classification for an active executor Run.

    Distinguishes normal slow subcommands (e.g. Docker build / full pytest) from true queue/idle
    stalls, dead OS PIDs, mechanical tool/error retry loops, and context window saturation.
    """
    tel = telemetry if isinstance(telemetry, dict) else {}
    signals: list[str] = []
    if tel.get("pid_alive") is False or tel.get("live_state") == "dead_unexpected":
        signals.append("pid_dead")
        return "stalled", signals
    phase = str(tel.get("phase") or "main")
    idle_s = int(tel.get("idle_seconds") or 0)
    repeat_n = int(tel.get("repeat_count") or 0)
    elapsed_s = int(tel.get("elapsed_seconds") or 0)
    subproc = bool(tel.get("subproc_active"))
    run_idle_limit = int(tel.get("idle_timeout_s") or 0)
    eff_base_idle = min(idle_threshold_s, run_idle_limit) if run_idle_limit > 0 else idle_threshold_s
    queue_limit = int(tel.get("queue_timeout_s") or 0)
    has_activity = tel.get("has_real_activity")

    if phase == "wrap_up" and idle_s >= wrap_up_max_s:
        signals.append(f"wrap_up_stalled:{idle_s}s")
        return "stalled", signals

    if repeat_n >= repeat_threshold:
        signals.append(f"repeated_action:{repeat_n}")
        return "looping", signals

    if queue_limit > 0 and has_activity is False and elapsed_s >= queue_limit:
        signals.append(f"queue_timeout:{elapsed_s}s>={queue_limit}s")
        return "stalled", signals

    effective_idle_limit = eff_base_idle * 2 if subproc else eff_base_idle
    if idle_s >= effective_idle_limit:
        signals.append(f"idle:{idle_s}s>={effective_idle_limit}s")
        return "stalled", signals

    ctx_pct = tel.get("context_percent")
    if isinstance(ctx_pct, (int, float)) and not isinstance(ctx_pct, bool):
        if ctx_pct >= 95.0:
            signals.append(f"context_near_limit:{ctx_pct:.1f}%")
            return "context_near_limit", signals
        if ctx_pct >= 90.0:
            signals.append(f"high_context_usage:{ctx_pct:.1f}%")

    if subproc and idle_s >= max(120, eff_base_idle // 3):
        signals.append(f"slow_command:{idle_s}s")
        return "slow_command", signals

    if elapsed_s >= 600 and int(tel.get("step_count") or 0) == 0 and idle_s >= 300:
        signals.append(f"zero_steps_after:{elapsed_s}s")
        return "stalled", signals

    return "healthy", signals


def list_active_runs(
    database,
    workspace: str,
    *,
    now: str | None = None,
    idle_threshold_s: int = 900,
    repeat_threshold: int = 5,
) -> list[dict]:
    """List currently active/busy executor runs with per-assignment telemetry, OS liveness, and 5-state badges."""
    ref = now or utc_now()
    with read_snapshot(database) as conn:
        hbs = heartbeats_map(conn, workspace, ref)
        ctrls = {
            r["assignment_id"]: dict(r)
            for r in conn.execute(
                """SELECT assignment_id, executor_id, action, reason, requested_by, status, created_at, acked_at
                   FROM executor_run_controls
                   WHERE workspace_id=? AND status='pending'""",
                (workspace,)).fetchall()
        }
        ar_map: dict[str, dict] = {}
        if _has_active_runs_table(conn):
            for ar in conn.execute(
                "SELECT * FROM executor_active_runs WHERE workspace_id=?",
                (workspace,),
            ).fetchall():
                ar_map[ar["assignment_id"]] = dict(ar)
        rows = conn.execute(
            """SELECT w.id AS assignment_id, w.task_id, w.status AS wake_status, w.lease_until,
                      w.host_run_ref, w.updated_at AS wake_updated_at, w.origin,
                      t.title AS task_title, t.state AS task_state,
                      r.current_executor_id AS executor_id, p.display_name
               FROM wake_events w
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               LEFT JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id AND r.status='active'
               LEFT JOIN principals p ON p.id=r.current_executor_id
               WHERE w.workspace_id=? AND w.status='leased'
                 AND (w.host_run_ref LIKE 'executor:%' OR w.host_run_ref LIKE 'review:%')
               ORDER BY w.updated_at DESC""",
            (workspace,)).fetchall()
        task_ids = list({r["task_id"] for r in rows if r["task_id"]})
        pending_human_tasks: set[str] = set()
        if task_ids:
            ph = ",".join("?" * len(task_ids))
            for hr in conn.execute(
                f"SELECT DISTINCT task_id FROM human_action_requests WHERE workspace_id=? AND status='pending' AND task_id IN ({ph})",
                (workspace, *task_ids),
            ).fetchall():
                pending_human_tasks.add(hr["task_id"])
            for apr in conn.execute(
                f"SELECT DISTINCT task_id FROM approval_requests WHERE workspace_id=? AND status='pending' AND task_id IN ({ph})",
                (workspace, *task_ids),
            ).fetchall():
                pending_human_tasks.add(apr["task_id"])
        runs = []
        for r in rows:
            aid = r["assignment_id"]
            ref_str = str(r["host_run_ref"] or "")
            eid = (
                ref_str.split(":")[1]
                if (ref_str.startswith("executor:") or ref_str.startswith("review:")) and ref_str.count(":") >= 2
                else (r["executor_id"] or "")
            )
            hb = hbs.get(eid) or {}
            caps = hb.get("capabilities") or {}
            ar = ar_map.get(aid)
            tel: dict | None = None
            if ar is not None:
                try:
                    parsed = json.loads(ar.get("telemetry_json") or "{}")
                    tel = parsed if isinstance(parsed, dict) else {}
                except ValueError:
                    tel = {}
                # Ensure column-level authoritative fields are always reflected
                tel.setdefault("phase", ar.get("phase") or "main")
                tel.setdefault("elapsed_seconds", int(ar.get("elapsed_seconds") or 0))
                tel.setdefault("idle_seconds", int(ar.get("idle_seconds") or 0))
                tel.setdefault("step_count", int(ar.get("step_count") or 0))
                tel.setdefault("repeat_count", int(ar.get("repeat_count") or 0))
                tel.setdefault("subproc_active", bool(ar.get("subproc_active")))
                tel.setdefault("has_real_activity", bool(ar.get("has_real_activity")))
                tel.setdefault("pid_alive", bool(ar.get("pid_alive")))
                if ar.get("worker_pid") is not None:
                    tel.setdefault("worker_pid", int(ar["worker_pid"]))
                if ar.get("child_pid") is not None:
                    tel.setdefault("child_pid", int(ar["child_pid"]))
                if ar.get("child_cmdline"):
                    tel.setdefault("child_cmdline", ar["child_cmdline"])
                if ar.get("focus"):
                    tel.setdefault("focus", ar["focus"])
                if ar.get("last_action"):
                    tel.setdefault("last_action", ar["last_action"])
                if ar.get("recent_steps"):
                    tel.setdefault("recent_steps", ar["recent_steps"])
                if ar.get("live_tail"):
                    tel.setdefault("live_tail", ar["live_tail"])
                if ar.get("branch_name"):
                    tel.setdefault("branch_name", ar["branch_name"])
                if ar.get("head_sha"):
                    tel.setdefault("head_sha", ar["head_sha"])
                if ar.get("diff_summary"):
                    tel.setdefault("diff_summary", ar["diff_summary"])
                if ar.get("dirty_count"):
                    tel.setdefault("dirty_count", int(ar["dirty_count"]))
                if ar.get("context_tokens") is not None:
                    tel.setdefault("context_tokens", int(ar["context_tokens"]))
                if ar.get("context_window") is not None:
                    tel.setdefault("context_window", int(ar["context_window"]))
                if ar.get("context_percent") is not None:
                    tel.setdefault("context_percent", float(ar["context_percent"]))
            elif hb.get("active_assignment_id") == aid:
                tel = caps.get("run_telemetry")

            health, signals = classify_run_health(
                tel, idle_threshold_s=idle_threshold_s, repeat_threshold=repeat_threshold
            )
            run_last_hb = (ar.get("last_heartbeat_at") if ar else None) or hb.get("last_seen_at")
            hb_age, freshness, run_online = heartbeat_freshness(
                run_last_hb,
                "busy" if (ar is not None or hb.get("runner_status") == "busy") else hb.get("runner_status"),
                ref,
            )
            has_pending_human = r["task_id"] in pending_human_tasks
            live_state = derive_live_state(
                telemetry=tel,
                health_signal=health,
                freshness=freshness,
                heartbeat_age_seconds=hb_age,
                has_pending_human=has_pending_human,
            )
            tel_dict = tel if isinstance(tel, dict) else {}
            runs.append({
                "assignment_id": aid,
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "task_state": r["task_state"],
                "origin": r["origin"] or "",
                "executor_id": eid,
                "display_name": r["display_name"] or eid,
                "host_id": (ar.get("host_id") if ar and ar.get("host_id") else None) or hb.get("hostname") or "",
                "online": bool(run_online or hb.get("online")),
                "freshness": freshness,
                "heartbeat_age_seconds": hb_age,
                "runner_status": hb.get("runner_status") or ("busy" if ar else "unknown"),
                "last_seen_at": run_last_hb,
                "lease_until": r["lease_until"],
                "worker_pid": tel_dict.get("worker_pid"),
                "child_pid": tel_dict.get("child_pid"),
                "child_cmdline": str(tel_dict.get("child_cmdline") or ""),
                "pid_alive": (False if tel_dict.get("pid_alive") is False else True),
                "subproc_active": bool(tel_dict.get("subproc_active")),
                "live_state": live_state,
                "has_pending_human": has_pending_human,
                "branch_name": str(tel_dict.get("branch_name") or ""),
                "head_sha": str(tel_dict.get("head_sha") or ""),
                "dirty_count": int(tel_dict.get("dirty_count") or 0),
                "diff_summary": str(tel_dict.get("diff_summary") or ""),
                "live_tail": str(tel_dict.get("live_tail") or ""),
                "run_telemetry": tel,
                "health_signal": health,
                "signals": signals,
                "pending_control": ctrls.get(aid),
            })
        return runs


def list_recent_failures(
    database,
    workspace: str,
    *,
    now: str | None = None,
    within_hours: int = 24,
    limit: int = 20,
) -> list[dict]:
    """List recent abnormal/unfinished auto-wake executor runs alongside delivery_outbox status.

    Enables companion/patrol watchers to observe failed runs (even after task transitions back to READY)
    and fall back to Telegram notification ONLY when WorkBench outbox delivery has not already succeeded.
    """
    ref = now or utc_now()
    ref_dt = _parse_utc(ref) or datetime.now(timezone.utc)
    cutoff = (ref_dt - timedelta(hours=max(1, int(within_hours)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    max_rows = max(1, min(50, int(limit)))
    with read_snapshot(database) as conn:
        outbox_by_aid: dict[str, dict] = {}
        for ob in conn.execute(
            """SELECT id, task_id, status, dedupe_key, payload_json, delivered_at, created_at, updated_at
               FROM delivery_outbox
               WHERE workspace_id=? AND dedupe_key LIKE 'exec-unknown:%' AND created_at>=?
               ORDER BY created_at DESC LIMIT ?""",
            (workspace, cutoff, max_rows * 2),
        ).fetchall():
            aid = str(ob["dedupe_key"]).split("exec-unknown:", 1)[1]
            if aid and aid not in outbox_by_aid:
                outbox_by_aid[aid] = dict(ob)

        failures: list[dict] = []
        seen_aids: set[str] = set()
        ev_rows = conn.execute(
            """SELECT e.task_id, e.actor_id, e.after_json, e.reason, e.occurred_at, e.source_ref,
                      t.title AS task_title, t.state AS task_state,
                      p.display_name AS executor_name
               FROM task_events e
               JOIN tasks t ON t.workspace_id=e.workspace_id AND t.id=e.task_id
               LEFT JOIN principals p ON p.id=e.actor_id
               WHERE e.workspace_id=? AND e.kind='executor_run_failed' AND e.occurred_at>=?
               ORDER BY e.occurred_at DESC, e.rowid DESC LIMIT ?""",
            (workspace, cutoff, max_rows),
        ).fetchall()
        for r in ev_rows:
            try:
                after = json.loads(r["after_json"] or "{}")
            except ValueError:
                after = {}
            aid = str(after.get("assignment_id") or r["source_ref"] or "").strip()
            if not aid or aid in seen_aids:
                continue
            seen_aids.add(aid)
            ob = outbox_by_aid.get(aid) or {}
            failures.append({
                "assignment_id": aid,
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "task_state": r["task_state"],
                "executor_id": str(after.get("executor_id") or r["actor_id"] or ""),
                "executor_name": str(after.get("executor_name") or r["executor_name"] or r["actor_id"] or ""),
                "exit_code": after.get("exit_code"),
                "stop_reason": after.get("stop_reason"),
                "error_summary": str(after.get("error_summary") or r["reason"] or "")[:320],
                "occurred_at": r["occurred_at"],
                "delivery_id": ob.get("id"),
                "delivery_status": ob.get("status"),
                "delivered_at": ob.get("delivered_at"),
            })

        # Backward compatibility: include recent exec-unknown outbox rows created before executor_run_failed existed
        if len(failures) < max_rows:
            for aid, ob in outbox_by_aid.items():
                if aid in seen_aids or len(failures) >= max_rows:
                    continue
                try:
                    payload = json.loads(ob.get("payload_json") or "{}")
                except ValueError:
                    payload = {}
                tid = ob.get("task_id") or payload.get("task_id") or ""
                trow = conn.execute(
                    "SELECT title, state FROM tasks WHERE workspace_id=? AND id=?", (workspace, tid)
                ).fetchone() if tid else None
                raw_text = str(payload.get("text") or "")
                exit_code = payload.get("exit_code")
                if exit_code is None:
                    m_exit = re.search(r"\bexit=(-?\d+)\b", raw_text)
                    exit_code = int(m_exit.group(1)) if m_exit else None
                stop_reason = payload.get("stop_reason")
                if not stop_reason:
                    m_reason = re.search(r"\breason=([^\s\n]+)", raw_text)
                    stop_reason = m_reason.group(1).strip()[:160] if m_reason else None
                seen_aids.add(aid)
                failures.append({
                    "assignment_id": aid,
                    "task_id": tid,
                    "task_title": str(payload.get("task_title") or (trow["title"] if trow else tid)),
                    "task_state": trow["state"] if trow else None,
                    "executor_id": str(payload.get("executor_id") or ""),
                    "executor_name": str(payload.get("executor_name") or ""),
                    "exit_code": exit_code,
                    "stop_reason": stop_reason,
                    "error_summary": str(payload.get("error_summary") or raw_text.replace("\n", " "))[:320],
                    "occurred_at": ob.get("created_at"),
                    "delivery_id": ob.get("id"),
                    "delivery_status": ob.get("status"),
                    "delivered_at": ob.get("delivered_at"),
                })
        return failures


def issue_run_control(
    database,
    workspace: str,
    *,
    assignment_id: str,
    action: str,
    reason: str = "",
    requested_by: str = "coordinator",
    now: str | None = None,
) -> dict:
    """Queue a coordinator run-control command (`wrap_up` or `kill`) delivered on the next heartbeat."""
    clean_action = str(action or "").strip().lower()
    if clean_action not in ("wrap_up", "kill"):
        raise InvalidOperation("action must be 'wrap_up' or 'kill'", field="action")
    clean_aid = str(assignment_id or "").strip()
    if not clean_aid:
        raise InvalidOperation("assignment_id is required", field="assignment_id")
    clean_reason = str(reason or "").strip()[:400]
    clean_req = str(requested_by or "coordinator").strip()[:120] or "coordinator"
    stamp = now or utc_now()

    with write_transaction(database) as conn:
        wake = conn.execute(
            """SELECT w.id, w.task_id, w.status, w.host_run_ref,
                      r.current_executor_id AS executor_id
               FROM wake_events w
               LEFT JOIN task_responsibilities r
                 ON r.workspace_id=w.workspace_id AND r.task_id=w.task_id AND r.status='active'
               WHERE w.workspace_id=? AND w.id=?""",
            (workspace, clean_aid)).fetchone()
        if not wake:
            raise NotFound("assignment not found")
        executor_id = None
        if wake["host_run_ref"] and (wake["host_run_ref"].startswith("executor:") or wake["host_run_ref"].startswith("review:")):
            parts = wake["host_run_ref"].split(":")
            if len(parts) >= 2 and parts[1]:
                executor_id = parts[1]
        if not executor_id:
            hb_row = conn.execute(
                "SELECT principal_id FROM executor_heartbeats WHERE workspace_id=? AND active_assignment_id=?",
                (workspace, clean_aid)).fetchone()
            executor_id = hb_row["principal_id"] if hb_row else wake["executor_id"]
        if not executor_id:
            raise InvalidOperation("cannot determine active executor for assignment", field="assignment_id")

        conn.execute(
            """INSERT INTO executor_run_controls(
                 workspace_id, assignment_id, executor_id, action, reason, requested_by, status, created_at, acked_at
               ) VALUES(?,?,?,?,?,?,'pending',?,NULL)
               ON CONFLICT(workspace_id, assignment_id) DO UPDATE SET
                 executor_id=excluded.executor_id,
                 action=excluded.action,
                 reason=excluded.reason,
                 requested_by=excluded.requested_by,
                 status='pending',
                 created_at=excluded.created_at,
                 acked_at=NULL""",
            (workspace, clean_aid, executor_id, clean_action, clean_reason, clean_req, stamp))

        # Record audit event on the task
        actor_id = clean_req
        has_principal = conn.execute("SELECT 1 FROM principals WHERE id=?", (actor_id,)).fetchone()
        if not has_principal:
            actor_id = "workbench-system"
            conn.execute(
                "INSERT OR IGNORE INTO principals(id,display_name,kind,created_at) VALUES('workbench-system','WorkBench system','service',?)",
                (stamp,))
        conn.execute(
            """INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,before_json,after_json,
                 reason,evidence_type,source_ref,occurred_at,recorded_at,channel)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"evt-{uuid.uuid4().hex}", workspace, wake["task_id"], actor_id, "run_control_requested",
             "{}", json.dumps({"assignment_id": clean_aid, "executor_id": executor_id, "action": clean_action}),
             clean_reason or f"coordinator requested {clean_action}", "system", clean_aid, stamp, stamp, "system"))

    return {
        "workspace_id": workspace,
        "assignment_id": clean_aid,
        "task_id": wake["task_id"],
        "executor_id": executor_id,
        "action": clean_action,
        "reason": clean_reason,
        "requested_by": clean_req,
        "status": "pending",
        "created_at": stamp,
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
        age, freshness, online = heartbeat_freshness(r["last_seen_at"], r["status"], ref)
        try:
            repos = json.loads(r["repos_json"] or "[]")
        except ValueError:
            repos = []
        try:
            caps = json.loads(r["capabilities_json"] or "{}")
        except ValueError:
            caps = {}
        try:
            max_conc = max(1, int(caps.get("max_concurrent_runs") or 1))
        except (TypeError, ValueError):
            max_conc = 1
        try:
            active_slots = max(0, int(caps.get("active_slots"))) if caps.get("active_slots") is not None else (
                1 if (online and r["status"] == "busy") else 0
            )
        except (TypeError, ValueError):
            active_slots = 1 if (online and r["status"] == "busy") else 0
        out[r["principal_id"]] = {
            "last_seen_at": r["last_seen_at"],
            "heartbeat_age_seconds": age,
            "freshness": freshness,
            "online": online,
            "runner_status": r["status"] if online else "offline",
            "wake_enabled": bool(r["wake_enabled"]),
            "active_assignment_id": r["active_assignment_id"] if online else None,
            "active_task_id": r["active_task_id"] if online else None,
            "hostname": r["hostname"] or "",
            "max_concurrent_runs": max_conc,
            "active_slots": active_slots if online else 0,
            "repos": repos,
            "capabilities": caps,
        }
    return out


def fleet_snapshot(database, workspace: str, *, now: str | None = None) -> dict:
    """Unified multi-device live fleet & active Run projection for /devices, /api/mobile/hub, and /status/v1."""
    ref = now or utc_now()
    active_runs = list_active_runs(database, workspace, now=ref)
    runs_by_exec: dict[str, list[dict]] = {}
    for run in active_runs:
        runs_by_exec.setdefault(run["executor_id"], []).append(run)

    with read_snapshot(database) as conn:
        hbs = heartbeats_map(conn, workspace, ref)
        all_execs = roster(conn, workspace)
        wt_rows = worktrees.list_task_worktrees_conn(conn, workspace, include_pruned=False)
        dev_rows = conn.execute(
            """SELECT d.id AS device_id, d.label AS device_label, k.client, k.principal_id
               FROM coding_devices d
               JOIN coding_device_clients k ON k.device_id=d.id AND k.workspace_id=d.workspace_id
               JOIN memberships m ON m.workspace_id=k.workspace_id AND m.principal_id=k.principal_id
               WHERE d.workspace_id=? AND d.revoked_at IS NULL AND m.active=1
               ORDER BY d.label, d.id, k.client""",
            (workspace,),
        ).fetchall()

    exec_name_map = {pid: name for pid, name in all_execs}
    device_by_pid = {
        r["principal_id"]: (r["device_id"], r["device_label"], r["client"])
        for r in dev_rows
    }

    hosts_map: dict[str, dict] = {}
    fresh_agents = delayed_agents = offline_agents = wake_agents = busy_agents = 0

    for pid, disp in all_execs:
        hb = hbs.get(pid) or {}
        freshness = hb.get("freshness") or "offline"
        online = bool(hb.get("online"))
        if freshness == "fresh":
            fresh_agents += 1
        elif freshness == "delayed":
            delayed_agents += 1
        else:
            offline_agents += 1
        if hb.get("wake_enabled"):
            wake_agents += 1
        exec_runs = runs_by_exec.get(pid) or []
        is_busy = bool(exec_runs) or (online and hb.get("runner_status") == "busy")
        if is_busy:
            busy_agents += 1
        max_conc = int(hb.get("max_concurrent_runs") or 1)
        used_slots = max(len(exec_runs), int(hb.get("active_slots") or 0)) if online else len(exec_runs)

        dev_info = device_by_pid.get(pid)
        if dev_info:
            host_key = f"device:{dev_info[0]}"
            host_label = dev_info[1]
            client = dev_info[2]
        else:
            hname = (hb.get("hostname") or "").strip()
            host_key = f"host:{hname.lower()}" if hname else "host:standalone"
            host_label = hname or "单机接入"
            client = pid

        entry = hosts_map.get(host_key)
        if entry is None:
            entry = {
                "host_key": host_key,
                "label": host_label,
                "freshness": "offline",
                "online": False,
                "heartbeat_age_seconds": None,
                "active_slots": 0,
                "max_slots": 0,
                "active_runs": 0,
                "wake_enabled": False,
                "repos": [],
                "agents": [],
            }
            hosts_map[host_key] = entry

        rank = {"fresh": 2, "delayed": 1, "offline": 0}
        if rank[freshness] > rank[entry["freshness"]]:
            entry["freshness"] = freshness
        if online:
            entry["online"] = True
        age = hb.get("heartbeat_age_seconds")
        if age is not None and (entry["heartbeat_age_seconds"] is None or age < entry["heartbeat_age_seconds"]):
            entry["heartbeat_age_seconds"] = age
        entry["active_slots"] += used_slots
        entry["max_slots"] += max_conc
        entry["active_runs"] += len(exec_runs)
        entry["wake_enabled"] = entry["wake_enabled"] or bool(hb.get("wake_enabled"))
        if hb.get("repos") and not entry["repos"]:
            entry["repos"] = [
                {
                    "name": rp.get("name", ""),
                    "branch": rp.get("branch") or rp.get("git_branch") or "",
                    "dirty": bool(rp.get("dirty")),
                }
                for rp in hb["repos"][:20]
                if isinstance(rp, dict) and rp.get("name")
            ]
        entry["agents"].append({
            "executor_id": pid,
            "display_name": exec_name_map.get(pid, disp),
            "client": client,
            "online": online,
            "freshness": freshness,
            "heartbeat_age_seconds": age,
            "last_seen_at": hb.get("last_seen_at"),
            "runner_status": "busy" if is_busy else (hb.get("runner_status") or "offline"),
            "wake_enabled": bool(hb.get("wake_enabled")),
            "active_slots": used_slots,
            "max_concurrent_runs": max_conc,
            "active_run_count": len(exec_runs),
        })

    hosts = sorted(
        hosts_map.values(),
        key=lambda h: ({"fresh": 0, "delayed": 1, "offline": 2}[h["freshness"]], h["label"].lower()),
    )
    stalled_runs = sum(1 for r in active_runs if r["live_state"] == "stalled")
    subproc_runs = sum(1 for r in active_runs if r["live_state"] == "subproc")
    waiting_human_runs = sum(1 for r in active_runs if r["live_state"] == "waiting_human")
    wrap_up_runs = sum(1 for r in active_runs if r["live_state"] == "wrap_up")
    hosts_online = sum(1 for h in hosts if h["online"])

    wt_by_task: dict[str, dict] = {}
    for wt in wt_rows:
        wt_by_task.setdefault(wt["task_id"], wt)
    for run in active_runs:
        wt = wt_by_task.get(run["task_id"])
        if wt is not None:
            run["worktree"] = {
                "host_id": wt["host_id"],
                "repo_key": wt["repo_key"],
                "branch_name": wt["branch_name"],
                "state": wt["state"],
                "head_sha": wt["head_sha"],
                "remote_pushed_sha": wt["remote_pushed_sha"],
                "dirty_count": wt["dirty_count"],
                "diff_summary": wt["diff_summary"],
            }
    active_worktrees = sum(1 for w in wt_rows if w["state"] in ("active", "awaiting_review", "merge_requested"))
    conflict_worktrees = sum(1 for w in wt_rows if w["state"] == "conflict")
    orphan_worktrees = sum(1 for w in wt_rows if w["state"] == "orphan_unknown")

    return {
        "generated_at": ref,
        "summary": {
            "total_agents": len(all_execs),
            "online_agents": fresh_agents + delayed_agents,
            "fresh_agents": fresh_agents,
            "delayed_agents": delayed_agents,
            "offline_agents": offline_agents,
            "wake_agents": wake_agents,
            "busy_agents": busy_agents,
            "active_runs": len(active_runs),
            "stalled_runs": stalled_runs,
            "subproc_runs": subproc_runs,
            "waiting_human_runs": waiting_human_runs,
            "wrap_up_runs": wrap_up_runs,
            "hosts_online": hosts_online,
            "hosts_total": len(hosts),
            "active_worktrees": active_worktrees,
            "conflict_worktrees": conflict_worktrees,
            "orphan_worktrees": orphan_worktrees,
        },
        "hosts": hosts,
        "active_runs": active_runs,
        "worktrees": wt_rows,
    }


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
                "active_assignment_id": hb.get("active_assignment_id"),
                "active_task_id": hb.get("active_task_id"),
                "active_run_telemetry": caps.get("run_telemetry"),
                "repos": hb.get("repos") or [],
                "repo_bindings": caps.get("repo_bindings") or hb.get("repos") or [],
                "models_catalog": caps.get("models_catalog") or [],
                "recent_run": caps.get("recent_run"),
                "deskflow": caps.get("deskflow"),
            })
        return {"executor_id": actor.principal_id, "agents": agents}


def _active_run_counts(conn, workspace: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    rows = conn.execute(
        """SELECT host_run_ref FROM wake_events
           WHERE workspace_id=? AND status='leased'
             AND (host_run_ref LIKE 'executor:%' OR host_run_ref LIKE 'review:%')""",
        (workspace,),
    ).fetchall()
    for r in rows:
        parts = str(r["host_run_ref"] or "").split(":")
        if len(parts) >= 2 and parts[1]:
            counts[parts[1]] = counts.get(parts[1], 0) + 1
    return counts


def _previous_task_executor(conn, workspace_id: str, task_id: str) -> str | None:
    """Return the last concrete (non-pool) executor that accepted, resumed, or checkpointed `task_id`."""
    row = conn.execute(
        """SELECT json_extract(after_json, '$.executor_id') AS eid
           FROM task_events
           WHERE workspace_id=? AND task_id=? AND kind IN ('executor_accepted', 'executor_resumed')
             AND COALESCE(json_extract(after_json, '$.review'), 0)=0
           ORDER BY recorded_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
    if row and row["eid"] and not is_pool_id(row["eid"]):
        return str(row["eid"])
    chk = conn.execute(
        """SELECT c.author_id FROM work_checkpoints c
           JOIN executor_bindings b ON b.workspace_id=c.workspace_id AND b.principal_id=c.author_id
           WHERE c.workspace_id=? AND c.task_id=?
           ORDER BY c.created_at DESC, c.rowid DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
    if chk and chk["author_id"] and not is_pool_id(chk["author_id"]):
        return str(chk["author_id"])
    return None


def _is_review_only_executor(pid: str, hb: dict) -> bool:
    caps = hb.get("capabilities") or {}
    return pid == "reviewer" or pid.endswith("-reviewer") or bool(caps.get("review_only"))


def _select_best_executor_conn(
    conn,
    workspace: str,
    *,
    project_title: str | None = None,
    project_id: str | None = None,
    preferred_order: list[str] | tuple[str, ...] | None = None,
    exclude_principal: str | None = None,
    require_repo: str | None = None,
    required_runtime: str | None = None,
    pool: str | None = None,
    now: str | None = None,
) -> dict:
    """Internal connection-scoped executor selector used by `/v1/executor/route`, inbox, and claim."""
    from .policy import load_workspace_policy

    ref = now or utc_now()
    pol = load_workspace_policy(conn, workspace)
    prio_map = pol.review_policy.project_device_priorities
    hbs = heartbeats_map(conn, workspace, ref)
    run_counts = _active_run_counts(conn, workspace)
    client_rows = conn.execute(
        "SELECT principal_id, client FROM coding_device_clients WHERE workspace_id=?",
        (workspace,),
    ).fetchall()
    client_map = {r["principal_id"]: str(r["client"] or "").strip().lower() for r in client_rows}

    active_roster = [
        pid for pid, _ in roster(conn, workspace)
        if pid != exclude_principal and not is_pool_id(pid)
    ]
    active_set = set(active_roster)

    pool_clean = (pool or "").strip().lower() or None
    configured_order: list[str] = []
    if preferred_order:
        configured_order = [str(p).strip() for p in preferred_order if str(p).strip()]
    elif pool_clean == POOL_REVIEW:
        for key in (POOL_REVIEW, "__reviewer__"):
            if key in prio_map:
                configured_order = list(prio_map[key])
                break
    else:
        for key in (project_title, project_id, pool_clean, "__default__"):
            if key and key in prio_map:
                configured_order = list(prio_map[key])
                break

    configured_set = set(configured_order)
    if pool_clean == POOL_REVIEW:
        review_tagged = [
            pid for pid in active_roster
            if pid in configured_set
            or _is_review_only_executor(pid, hbs.get(pid) or {})
            or "review" in ((hbs.get(pid) or {}).get("capabilities") or {}).get("roles", [])
        ]
        eligible_roster = review_tagged if review_tagged else list(active_roster)
    elif pool_clean and pool_clean.startswith(POOL_PREFIX):
        eligible_roster = [
            pid for pid in active_roster
            if pid in configured_set or not _is_review_only_executor(pid, hbs.get(pid) or {})
        ]
    else:
        eligible_roster = list(active_roster)

    eligible_set = set(eligible_roster)
    ordered_ids = [pid for pid in configured_order if pid in eligible_set]
    for pid in eligible_roster:
        if pid not in ordered_ids:
            ordered_ids.append(pid)

    repo_needle = (require_repo or "").strip().lower()
    rt_needle = (required_runtime or "").strip().lower()

    def _repo_ok(hb: dict) -> bool:
        if not repo_needle:
            return True
        caps = hb.get("capabilities") or {}
        bindings = caps.get("repo_bindings") or hb.get("repos") or []
        for b in bindings:
            if isinstance(b, dict) and str(b.get("name") or "").strip().lower() == repo_needle:
                return bool(b.get("path_ok", True))
        return False

    def _runtime_ok(pid: str, hb: dict) -> bool:
        if not rt_needle:
            return True
        caps = hb.get("capabilities") or {}
        known = {
            client_map.get(pid, ""),
            str(caps.get("cli") or "").strip().lower(),
            str(caps.get("runtime") or "").strip().lower(),
        }
        if rt_needle in known:
            return True
        low_pid = pid.lower()
        return low_pid == rt_needle or low_pid.endswith("-" + rt_needle) or low_pid.endswith("_" + rt_needle)

    candidates = []
    for idx, pid in enumerate(ordered_ids):
        hb = hbs.get(pid) or {}
        caps = hb.get("capabilities") or {}
        online = bool(hb.get("online"))
        status = hb.get("runner_status") or ("idle" if online else "offline")
        repo_matched = _repo_ok(hb)
        rt_matched = _runtime_ok(pid, hb)
        active_runs = run_counts.get(pid, 0)
        try:
            max_conc = max(1, int(caps.get("max_concurrent_runs") or 1))
        except (TypeError, ValueError):
            max_conc = 1
        under_cap = active_runs < max_conc
        candidates.append({
            "executor_id": pid,
            "priority_rank": idx,
            "online": online,
            "runner_status": status,
            "wake_enabled": bool(hb.get("wake_enabled")),
            "repo_ok": repo_matched,
            "runtime_ok": rt_matched,
            "active_runs": active_runs,
            "max_concurrent_runs": max_conc,
            "under_concurrency_cap": under_cap,
        })

    chosen = None
    reason = "no_registered_executor"
    # Tier 1: online + idle + under concurrency cap + repo_ok + runtime_ok
    for c in candidates:
        if c["online"] and c["runner_status"] == "idle" and c["under_concurrency_cap"] and c["repo_ok"] and c["runtime_ok"]:
            chosen = c
            reason = "online_idle_preferred" if c["priority_rank"] == 0 else "online_idle_fallback"
            break
    # Tier 2: online + under cap + repo_ok + runtime_ok (busy within cap)
    if chosen is None:
        for c in candidates:
            if c["online"] and c["under_concurrency_cap"] and c["repo_ok"] and c["runtime_ok"]:
                chosen = c
                reason = "online_busy_preferred" if c["priority_rank"] == 0 else "online_busy_fallback"
                break
    # Tier 3: online + under cap + runtime_ok (without local repo)
    if chosen is None:
        for c in candidates:
            if c["online"] and c["under_concurrency_cap"] and c["runtime_ok"]:
                chosen = c
                reason = "online_without_local_repo"
                break
    # Tier 4: online + repo_ok (busy at cap, still preferred over offline)
    if chosen is None:
        for c in candidates:
            if c["online"] and c["repo_ok"]:
                chosen = c
                reason = "online_busy_preferred" if c["priority_rank"] == 0 else "online_busy_fallback"
                break
    # Tier 5: any online device
    if chosen is None:
        for c in candidates:
            if c["online"]:
                chosen = c
                reason = "online_without_local_repo"
                break
    # Tier 6: all offline -> queue on top priority device so it claims upon reconnect
    if chosen is None and candidates:
        chosen = candidates[0]
        reason = "all_offline_queued_primary"

    primary_id = ordered_ids[0] if ordered_ids else None
    return {
        "workspace_id": workspace,
        "executor_id": chosen["executor_id"] if chosen else None,
        "primary_executor_id": primary_id,
        "fallback_used": bool(chosen and primary_id and chosen["executor_id"] != primary_id),
        "reason": reason,
        "candidates": candidates,
    }


def select_best_executor(
    database,
    workspace: str,
    *,
    project_title: str | None = None,
    project_id: str | None = None,
    preferred_order: list[str] | tuple[str, ...] | None = None,
    exclude_principal: str | None = None,
    require_repo: str | None = None,
    required_runtime: str | None = None,
    pool: str | None = None,
    now: str | None = None,
) -> dict:
    """Resolve the best available executor using project device priority, live online/repo status,
    runtime compatibility, and concurrency limits."""
    with read_snapshot(database) as conn:
        return _select_best_executor_conn(
            conn,
            workspace,
            project_title=project_title,
            project_id=project_id,
            preferred_order=preferred_order,
            exclude_principal=exclude_principal,
            require_repo=require_repo,
            required_runtime=required_runtime,
            pool=pool,
            now=now,
        )


def _can_claim_dev_wake(conn, workspace: str, actor_id: str, row, hbs: dict, ref: str) -> tuple[bool, bool, str | None]:
    """Return (allowed, is_fallback, pool_name) for a pending dev wake event."""
    assigned = row["current_executor_id"]
    target_pool = row["target_pool"]
    if assigned == actor_id:
        return True, False, target_pool
    pool_name = target_pool if is_pool_id(target_pool) else (assigned if is_pool_id(assigned) else None)
    if pool_name:
        routed = _select_best_executor_conn(
            conn, workspace,
            project_title=row["project_title"],
            project_id=row["project_id"],
            pool=pool_name,
            require_repo=row["project_title"],
            now=ref,
        )
        return (routed["executor_id"] == actor_id), False, pool_name
    # Concrete primary executor offline -> online standby fallback via select_best_executor
    actor_hb = hbs.get(actor_id) or {}
    primary_hb = hbs.get(assigned) or {}
    if actor_hb.get("online") and not primary_hb.get("online") and not _is_review_only_executor(actor_id, actor_hb):
        routed = _select_best_executor_conn(
            conn, workspace,
            project_title=row["project_title"],
            project_id=row["project_id"],
            pool=POOL_DEV,
            require_repo=row["project_title"],
            now=ref,
        )
        if routed["executor_id"] == actor_id:
            return True, True, POOL_DEV
    return False, False, None


def _same_host_reviewers(
    conn, workspace: str, host_id: str, hbs: dict[str, dict], *, exclude_principal: str | None = None
) -> list[str]:
    """Return online eligible reviewers located on `host_id` (for unpushed local worktree affinity)."""
    needle = (host_id or "").strip().lower()
    if not needle:
        return []
    dev_labels = {
        r["principal_id"]: str(r["label"] or "").strip().lower()
        for r in conn.execute(
            """SELECT k.principal_id, d.label FROM coding_device_clients k
               JOIN coding_devices d ON d.id=k.device_id AND d.workspace_id=k.workspace_id
               WHERE k.workspace_id=? AND d.revoked_at IS NULL""",
            (workspace,),
        ).fetchall()
    }
    matched: list[str] = []
    for pid, _ in roster(conn, workspace):
        if pid == exclude_principal or is_pool_id(pid):
            continue
        hb = hbs.get(pid) or {}
        if not hb.get("online"):
            continue
        hb_host = str(hb.get("hostname") or "").strip().lower()
        dev_host = dev_labels.get(pid, "")
        if needle not in (hb_host, dev_host):
            continue
        caps = hb.get("capabilities") or {}
        if _is_review_only_executor(pid, hb) or "review" in (caps.get("roles") or ()):
            matched.append(pid)
    return matched


def _can_claim_review_wake(conn, workspace: str, actor_id: str, row, submitter: str | None, hbs: dict, ref: str) -> bool:
    """Return True if `actor_id` is authorized and routed to claim a pending workbench.review wake."""
    if submitter and submitter == actor_id:
        return False  # separation of duties
    rev_exec = row["review_executor_id"]
    target_pool = row["target_pool"]
    if rev_exec == actor_id:
        return True
    wt = worktrees.latest_task_worktree(conn, workspace, row["task_id"])
    affinity_order: list[str] | None = None
    if wt and wt["state"] in ("active", "awaiting_review") and not wt.get("remote_pushed_sha"):
        same_host = _same_host_reviewers(conn, workspace, wt["host_id"], hbs, exclude_principal=submitter)
        if same_host:
            affinity_order = same_host
    if rev_exec == POOL_REVIEW or target_pool == POOL_REVIEW:
        routed = _select_best_executor_conn(
            conn, workspace,
            project_title=row["project_title"],
            project_id=row["project_id"],
            preferred_order=affinity_order,
            pool=POOL_REVIEW,
            exclude_principal=submitter,
            now=ref,
        )
        return routed["executor_id"] == actor_id
    # Concrete assigned reviewer offline -> online standby reviewer in pool:review / __reviewer__
    actor_hb = hbs.get(actor_id) or {}
    assigned_hb = hbs.get(rev_exec) or {}
    if actor_hb.get("online") and not assigned_hb.get("online"):
        routed = _select_best_executor_conn(
            conn, workspace,
            project_title=row["project_title"],
            project_id=row["project_id"],
            preferred_order=affinity_order,
            pool=POOL_REVIEW,
            exclude_principal=submitter,
            now=ref,
        )
        return routed["executor_id"] == actor_id
    return False


def build_dev_resume_payload(conn, workspace_id: str, task_id: str) -> tuple[dict | None, dict | None]:
    """Return (latest_checkpoint, resume_context) for a single authorized development task."""
    chk = conn.execute(
        """SELECT id, author_id, verified_at, repo_ref, completed_steps_json, unverified_json,
                  next_action, blockers_json, created_at
           FROM work_checkpoints WHERE workspace_id=? AND task_id=?
           ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
    if chk:
        latest_checkpoint = {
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
        latest_checkpoint = None

    resume_ctx: dict = {}
    apr = conn.execute(
        """SELECT id, request_summary, status, decided_at
           FROM approval_requests WHERE workspace_id=? AND task_id=? AND status IN ('approved','denied','expired')
           ORDER BY decided_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
    if apr:
        resume_ctx["latest_approval"] = dict(apr)
    hum = conn.execute(
        """SELECT id, title, request_kind, status, response_json, responded_at, assignee_principal_id
           FROM human_action_requests WHERE workspace_id=? AND task_id=? AND status IN ('completed','declined')
           ORDER BY responded_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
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
        (workspace_id, task_id),
    )]
    if dlvs:
        resume_ctx["deliverables"] = dlvs
    rework_ev = conn.execute(
        """SELECT kind, actor_id, reason, occurred_at FROM task_events
           WHERE workspace_id=? AND task_id=?
             AND kind IN ('deliverable_rejected','deliverable_review_required','rework_requested')
             AND COALESCE(json_extract(before_json, '$.status'), '') != 'DRAFT'
           ORDER BY recorded_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, task_id),
    ).fetchone()
    if rework_ev:
        resume_ctx["latest_rework"] = dict(rework_ev)
    from .task_service import split_done_summary
    delegated = []
    for d in conn.execute(
            """SELECT d.related_task_id, d.status AS dep_status, d.holder_name, c.title, c.state, c.done_summary
               FROM dependencies d JOIN tasks c ON c.workspace_id=d.workspace_id AND c.id=d.related_task_id
               WHERE d.workspace_id=? AND d.task_id=? AND d.kind='prerequisite_task'
               ORDER BY d.created_at DESC LIMIT 5""", (workspace_id, task_id)):
        latest_res, hist_res = split_done_summary(d["done_summary"])
        ordered_res = "\n\n".join(filter(None, (latest_res, hist_res)))
        child = {"task_id": d["related_task_id"], "title": d["title"], "state": d["state"],
                 "executor": d["holder_name"], "waiting": d["dep_status"] == "open",
                 "result": ordered_res[:1500]}
        child["deliverables"] = [dict(x) for x in conn.execute(
            """SELECT id, title, artifact_ref, status, revision FROM deliverables
               WHERE workspace_id=? AND task_id=? ORDER BY updated_at DESC LIMIT 5""",
            (workspace_id, d["related_task_id"]))]
        delegated.append(child)
    if delegated:
        resume_ctx["delegated_results"] = delegated
    return latest_checkpoint, (resume_ctx or None)


def inbox(database, actor, *, now: str | None = None):
    ref = now or utc_now()
    with read_snapshot(database) as conn:
        hbs = heartbeats_map(conn, actor.workspace_id, ref)
        raw_rows = conn.execute(
            """SELECT w.id AS assignment_id, w.origin, w.kind AS wake_kind,
                      t.id AS task_id, t.project_id, t.title, t.goal, t.next_action, t.done_summary,
                      t.priority, t.state, w.status, w.created_at, w.available_at,
                      w.target_pool, w.cross_device_handoff, w.host_run_ref,
                      r.current_executor_id, r.version AS assignment_version,
                      pr.title AS project_title
               FROM wake_events w
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id
               JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id
               WHERE w.workspace_id=?
                 AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
                 AND r.status='active' AND r.autonomy_level!='human_executes'
                 AND t.state NOT IN ('DONE','CANCELLED','BLOCKED')
                 AND (
                   (w.status='leased' AND w.host_run_ref='executor:'||?||':'||r.version)
                   OR (w.status='pending' AND (w.available_at IS NULL OR w.available_at<=?))
                 )
               ORDER BY (w.status='leased') DESC, t.priority, w.created_at, w.id""",
            (actor.workspace_id, actor.principal_id, ref),
        ).fetchall()

        out = []
        for row in raw_rows:
            is_fallback = False
            if row["status"] == "pending":
                allowed, is_fallback, _ = _can_claim_dev_wake(conn, actor.workspace_id, actor.principal_id, row, hbs, ref)
                if not allowed:
                    continue
            item = dict(row)
            assigned_exec = item.pop("current_executor_id", None)
            item.pop("host_run_ref", None)
            item.pop("assignment_version", None)
            tid = item["task_id"]
            prev_exec = _previous_task_executor(conn, actor.workspace_id, tid)
            is_cross = (
                bool(item.get("cross_device_handoff"))
                or is_fallback
                or (bool(prev_exec) and prev_exec != actor.principal_id)
                or (bool(assigned_exec) and not is_pool_id(assigned_exec) and assigned_exec != actor.principal_id)
            )
            item["cross_device_handoff"] = is_cross
            if prev_exec:
                item["previous_executor_id"] = prev_exec
            if is_fallback and assigned_exec:
                item["fallback_from"] = assigned_exec
            tid = item["task_id"]
            item["latest_checkpoint"], item["resume_context"] = build_dev_resume_payload(
                conn, actor.workspace_id, tid
            )
            wt = worktrees.latest_task_worktree(conn, actor.workspace_id, tid)
            if wt is not None:
                item["worktree"] = wt
            out.append(item)

        # Independent deliverable review assignments (direct, pool:review, or online standby fallback).
        from .reviews import deliverable_submitter, parse_review_row, select_review_model, workspace_review_policy
        rp = workspace_review_policy(conn, actor.workspace_id)
        rev_rows = conn.execute(
            """SELECT w.id AS assignment_id, w.origin, w.kind AS wake_kind,
                      t.id AS task_id, t.project_id, t.title, t.goal, t.next_action, t.done_summary,
                      t.priority, t.state, w.status, w.created_at, w.target_pool, pr.title AS project_title,
                      d.id AS deliverable_id, d.title AS deliverable_title, d.artifact_ref,
                      d.revision AS deliverable_revision, d.kind AS deliverable_kind,
                      d.executor_model, d.status AS deliverable_status, d.review_status,
                      d.review_executor_id, d.rework_count
               FROM wake_events w
               JOIN deliverables d ON d.workspace_id=w.workspace_id AND d.id=w.deferred_ref
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id
               WHERE w.workspace_id=? AND w.origin='workbench.review'
                 AND d.status IN ('SUBMITTED','ACKNOWLEDGED') AND d.review_status='in_review'
                 AND t.state NOT IN ('DONE','CANCELLED')
                 AND (
                   (w.status='leased' AND w.host_run_ref='review:'||?||':v'||d.revision)
                   OR w.status='pending'
                 )
               ORDER BY (w.status='leased') DESC, t.priority, w.created_at, w.id""",
            (actor.workspace_id, actor.principal_id),
        ).fetchall()
        for row in rev_rows:
            did = row["deliverable_id"]
            submitter = deliverable_submitter(conn, actor.workspace_id, did, row["task_id"])
            if submitter and submitter == actor.principal_id:
                continue  # separation of duties: never surface self-produced deliverables to the submitter
            if row["status"] == "pending":
                if not _can_claim_review_wake(conn, actor.workspace_id, actor.principal_id, row, submitter, hbs, ref):
                    continue
            r = dict(row)
            r.pop("deliverable_id")
            r.pop("review_executor_id", None)
            prev = [parse_review_row(x) for x in conn.execute(
                """SELECT * FROM deliverable_reviews WHERE workspace_id=? AND deliverable_id=?
                   ORDER BY deliverable_revision DESC, created_at DESC LIMIT 3""",
                (actor.workspace_id, did))]
            r["latest_checkpoint"] = None
            r["resume_context"] = None
            r["review_context"] = {
                "deliverable_id": did,
                "deliverable_title": r.pop("deliverable_title"),
                "artifact_ref": r.pop("artifact_ref"),
                "deliverable_revision": r.pop("deliverable_revision"),
                "deliverable_kind": r.pop("deliverable_kind"),
                "deliverable_status": r.pop("deliverable_status"),
                "review_status": r.pop("review_status"),
                "rework_count": int(r.pop("rework_count") or 0),
                "max_rework_rounds": rp.max_rework_rounds,
                "review_budget": rp.review_budget.to_dict(),
                "submitter_id": submitter,
                "executor_model": r.pop("executor_model"),
                "recommended_model": select_review_model(row["executor_model"], policy=rp),
                "previous_reviews": prev,
            }
            wt = worktrees.latest_task_worktree(conn, actor.workspace_id, row["task_id"])
            if wt is not None:
                r["worktree"] = wt
            out.append(r)

        # 3. Pending lightweight AI triage assignments (`workbench.triage`) for reviewers
        triage_rows = conn.execute(
            """SELECT w.id AS assignment_id, w.origin, w.kind AS wake_kind, w.task_id,
                      w.status, w.created_at, w.available_at, w.target_pool, w.host_run_ref,
                      tr.id AS report_id, tr.reviewer_principal_id
               FROM wake_events w
               JOIN deliverable_triage_reports tr
                 ON tr.workspace_id=w.workspace_id AND tr.id=w.deferred_ref
               WHERE w.workspace_id=? AND w.origin='workbench.triage' AND tr.status='pending'
                 AND (
                   (w.status='leased' AND w.host_run_ref='review:'||?||':triage:'||tr.id)
                   OR w.status='pending'
                 )
               ORDER BY w.created_at ASC""",
            (actor.workspace_id, actor.principal_id),
        ).fetchall()
        for row in triage_rows:
            if row["status"] == "pending":
                rev_exec = row["reviewer_principal_id"]
                tpool = row["target_pool"]
                if rev_exec != actor.principal_id and tpool != POOL_REVIEW:
                    continue
                if tpool == POOL_REVIEW and rev_exec != actor.principal_id:
                    routed = _select_best_executor_conn(
                        conn, actor.workspace_id, pool=POOL_REVIEW, hbs=hbs, now=ref,
                    )
                    if routed["executor_id"] != actor.principal_id:
                        continue
            pending_dlvs = [dict(x) for x in conn.execute(
                """SELECT d.id AS deliverable_id, d.task_id, t.title AS task_title, d.title AS dlv_title,
                          d.revision, d.status, d.review_status, d.artifact_ref, d.submitted_at,
                          d.boss_why, d.boss_what, d.boss_blocker, d.boss_verify, d.boss_summary, d.verify_hint
                   FROM deliverables d
                   JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                   WHERE d.workspace_id=? AND d.status NOT IN ('ACCEPTED','REJECTED')
                     AND t.state NOT IN ('DONE','CANCELLED')
                   ORDER BY d.updated_at DESC LIMIT 60""",
                (actor.workspace_id,),
            )]
            recent_tasks = [dict(x) for x in conn.execute(
                """SELECT id AS task_id, title, state, updated_at
                   FROM tasks
                   WHERE workspace_id=? AND state != 'CANCELLED' AND title NOT LIKE '% 开发进度'
                   ORDER BY state='DONE', updated_at DESC LIMIT 50""",
                (actor.workspace_id,),
            )]
            out.append({
                "assignment_id": row["assignment_id"],
                "origin": "workbench.triage",
                "wake_kind": row["wake_kind"],
                "task_id": row["task_id"],
                "title": f"批量体检待验收交付物（共 {len(pending_dlvs)} 条）",
                "status": row["status"],
                "created_at": row["created_at"],
                "available_at": row["available_at"],
                "target_pool": row["target_pool"],
                "triage_context": {
                    "report_id": row["report_id"],
                    "pending_deliverables": pending_dlvs,
                    "recent_tasks": recent_tasks,
                    "recommended_model": "gemini-4-neon-medium",
                },
            })
        return {"executor_id": actor.principal_id, "assignments": out}


def triage_assignment(conn, actor, assignment_id, *, now: str | None = None):
    """Look up a pending/leased/unknown workbench.triage wake event routable to `actor`."""
    ref = now or utc_now()
    row = conn.execute(
        """SELECT w.id, w.status, w.origin, w.host_run_ref, w.target_pool, w.task_id,
                  tr.id AS report_id, tr.reviewer_principal_id,
                  t.version
           FROM wake_events w
           JOIN deliverable_triage_reports tr
             ON tr.workspace_id=w.workspace_id AND tr.id=w.deferred_ref
           JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
           WHERE w.workspace_id=? AND w.id=? AND w.origin='workbench.triage' AND tr.status='pending'""",
        (actor.workspace_id, assignment_id),
    ).fetchone()
    if row is None:
        raise NotFound("triage assignment is no longer in this reviewer's inbox")
    expected_ref = f"review:{actor.principal_id}:triage:{row['report_id']}"
    if row["status"] in ("leased", "unknown") and row["host_run_ref"] == expected_ref:
        return row
    if row["status"] == "pending":
        if row["reviewer_principal_id"] == actor.principal_id or row["target_pool"] == POOL_REVIEW:
            return row
    raise NotFound("triage assignment is no longer in this reviewer's inbox")


def review_assignment(conn, actor, assignment_id, *, now: str | None = None):
    """Look up a pending/leased/unknown workbench.review wake event routable to `actor`."""
    from .reviews import deliverable_submitter

    ref = now or utc_now()
    row = conn.execute(
        """SELECT w.id, w.status, w.origin, w.host_run_ref, w.target_pool,
                  t.id AS task_id, t.project_id, t.version, pr.title AS project_title,
                  d.id AS deliverable_id, d.title AS deliverable_title, d.artifact_ref,
                  d.revision, d.kind AS deliverable_kind, d.executor_model,
                  d.status AS deliverable_status, d.review_status, d.review_executor_id,
                  d.rework_count
           FROM wake_events w
           JOIN deliverables d ON d.workspace_id=w.workspace_id AND d.id=w.deferred_ref
           JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
           LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id
           WHERE w.workspace_id=? AND w.id=? AND w.origin='workbench.review'
             AND d.status IN ('SUBMITTED','ACKNOWLEDGED') AND d.review_status='in_review'
             AND t.state NOT IN ('DONE','CANCELLED')""",
        (actor.workspace_id, assignment_id),
    ).fetchone()
    if row is None:
        raise NotFound("review assignment is no longer in this reviewer's inbox")
    expected_ref = f"review:{actor.principal_id}:v{row['revision']}"
    if row["status"] in ("leased", "unknown") and row["host_run_ref"] == expected_ref:
        return row
    if row["status"] == "pending":
        submitter = deliverable_submitter(conn, actor.workspace_id, row["deliverable_id"], row["task_id"])
        hbs = heartbeats_map(conn, actor.workspace_id, ref)
        if _can_claim_review_wake(conn, actor.workspace_id, actor.principal_id, row, submitter, hbs, ref):
            return row
    raise NotFound("review assignment is no longer in this reviewer's inbox")


def assignment(conn, actor, assignment_id, *, now: str | None = None):
    """Look up a pending/leased/unknown dev wake event owned by or dynamically routed to `actor`."""
    ref = now or utc_now()
    row = conn.execute(
        """SELECT w.id, w.status, w.available_at, w.origin, w.target_pool,
                  w.cross_device_handoff, w.host_run_ref,
                  t.id AS task_id, t.project_id, t.version, pr.title AS project_title,
                  r.current_executor_id, r.version AS assignment_version
           FROM wake_events w
           JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
           LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id
           JOIN task_responsibilities r ON r.workspace_id=t.workspace_id AND r.task_id=t.id
           WHERE w.workspace_id=? AND w.id=?
             AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
             AND r.status='active' AND r.autonomy_level!='human_executes'
             AND t.state NOT IN ('DONE','CANCELLED','BLOCKED')""",
        (actor.workspace_id, assignment_id),
    ).fetchone()
    if row is None:
        raise NotFound("assignment is no longer in this executor's inbox")
    expected_ref = f"executor:{actor.principal_id}:{row['assignment_version']}"
    if row["status"] in ("leased", "unknown") and row["host_run_ref"] == expected_ref:
        return row
    if row["status"] == "pending":
        hbs = heartbeats_map(conn, actor.workspace_id, ref)
        allowed, _, _ = _can_claim_dev_wake(conn, actor.workspace_id, actor.principal_id, row, hbs, ref)
        if allowed:
            return row
    raise NotFound("assignment is no longer in this executor's inbox")
