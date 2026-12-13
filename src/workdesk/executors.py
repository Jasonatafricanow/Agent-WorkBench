"""Private inboxes for agent runtimes. Each credential names exactly one workspace member."""
import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import uuid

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
    if isinstance(raw_tel, dict):
        caps["run_telemetry"] = _sanitize_run_telemetry(raw_tel)
    elif isinstance(caps.get("run_telemetry"), dict):
        caps["run_telemetry"] = _sanitize_run_telemetry(caps["run_telemetry"])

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


def _sanitize_run_telemetry(raw: dict) -> dict:
    """Keep a bounded, typed snapshot of active Run telemetry for patrol and coordinator inspection."""
    out: dict = {}
    for int_key in (
        "elapsed_seconds", "step_count", "idle_seconds", "repeat_count", "grace_seconds",
        "queue_timeout_s", "idle_timeout_s", "total_timeout_s",
        "context_tokens", "input_tokens", "output_tokens", "context_window",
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
    for bool_key in ("subproc_active", "has_real_activity"):
        if bool_key in raw:
            out[bool_key] = bool(raw.get(bool_key))
    phase = str(raw.get("phase") or "").strip().lower()
    if phase in ("main", "wrap_up"):
        out["phase"] = phase
    for str_key, limit in (("focus", 200), ("last_action", 200), ("soft_deadline_at", 40), ("recent_steps", 400)):
        val = raw.get(str_key)
        if isinstance(val, str) and val.strip():
            out[str_key] = val.strip()[:limit]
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
    stalls, mechanical tool/error retry loops, and context window saturation.
    """
    tel = telemetry if isinstance(telemetry, dict) else {}
    signals: list[str] = []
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
    """List currently active/busy executor runs with telemetry, pending controls, and health signals."""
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
        rows = conn.execute(
            """SELECT w.id AS assignment_id, w.task_id, w.status AS wake_status, w.lease_until,
                      w.host_run_ref, w.updated_at AS wake_updated_at,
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
        runs = []
        seen_aids: set[str] = set()
        for r in rows:
            aid = r["assignment_id"]
            seen_aids.add(aid)
            eid = r["executor_id"] or (r["host_run_ref"].split(":")[1] if r["host_run_ref"].count(":") >= 2 else "")
            hb = hbs.get(eid) or {}
            caps = hb.get("capabilities") or {}
            tel = caps.get("run_telemetry") if hb.get("active_assignment_id") == aid else None
            health, signals = classify_run_health(
                tel, idle_threshold_s=idle_threshold_s, repeat_threshold=repeat_threshold
            )
            runs.append({
                "assignment_id": aid,
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "task_state": r["task_state"],
                "executor_id": eid,
                "display_name": r["display_name"] or eid,
                "online": bool(hb.get("online")),
                "runner_status": hb.get("runner_status") or "unknown",
                "last_seen_at": hb.get("last_seen_at"),
                "lease_until": r["lease_until"],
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
                "active_assignment_id": hb.get("active_assignment_id"),
                "active_task_id": hb.get("active_task_id"),
                "active_run_telemetry": caps.get("run_telemetry"),
                "repos": hb.get("repos") or [],
                "repo_bindings": caps.get("repo_bindings") or hb.get("repos") or [],
                "models_catalog": caps.get("models_catalog") or [],
                "recent_run": caps.get("recent_run"),
            })
        return {"executor_id": actor.principal_id, "agents": agents}


def select_best_executor(
    database,
    workspace: str,
    *,
    project_title: str | None = None,
    project_id: str | None = None,
    preferred_order: list[str] | tuple[str, ...] | None = None,
    exclude_principal: str | None = None,
    require_repo: str | None = None,
    now: str | None = None,
) -> dict:
    """Resolve the best available executor using project device priority and live online/repo status.

    Priority order: explicit `preferred_order` -> `WorkspacePolicy.review_policy.project_device_priorities`
    (keyed by `project_title`, `project_id`, or `'__default__'`) -> registered roster order.
    When the primary device is offline, seamlessly falls back to the next online device.
    """
    from .policy import load_workspace_policy

    ref = now or utc_now()
    with read_snapshot(database) as conn:
        pol = load_workspace_policy(conn, workspace)
        prio_map = pol.review_policy.project_device_priorities
        hbs = heartbeats_map(conn, workspace, ref)
        active_roster = [
            pid for pid, _ in roster(conn, workspace)
            if pid != exclude_principal
        ]
        active_set = set(active_roster)

        configured_order: list[str] = []
        if preferred_order:
            configured_order = [str(p).strip() for p in preferred_order if str(p).strip()]
        else:
            for key in (project_title, project_id, "__default__"):
                if key and key in prio_map:
                    configured_order = list(prio_map[key])
                    break

        ordered_ids = [pid for pid in configured_order if pid in active_set]
        for pid in active_roster:
            if pid not in ordered_ids:
                ordered_ids.append(pid)

        repo_needle = (require_repo or "").strip().lower()

        def _repo_ok(hb: dict) -> bool:
            if not repo_needle:
                return True
            caps = hb.get("capabilities") or {}
            bindings = caps.get("repo_bindings") or hb.get("repos") or []
            for b in bindings:
                if isinstance(b, dict) and str(b.get("name") or "").strip().lower() == repo_needle:
                    return bool(b.get("path_ok", True))
            return False

        candidates = []
        for idx, pid in enumerate(ordered_ids):
            hb = hbs.get(pid) or {}
            online = bool(hb.get("online"))
            status = hb.get("runner_status") or ("idle" if online else "offline")
            repo_matched = _repo_ok(hb)
            candidates.append({
                "executor_id": pid,
                "priority_rank": idx,
                "online": online,
                "runner_status": status,
                "wake_enabled": bool(hb.get("wake_enabled")),
                "repo_ok": repo_matched,
            })

        chosen = None
        reason = "no_registered_executor"
        # Tier 1: online + idle + repo_ok in strict priority order
        for c in candidates:
            if c["online"] and c["runner_status"] == "idle" and c["repo_ok"]:
                chosen = c
                reason = "online_idle_preferred" if c["priority_rank"] == 0 else "online_idle_fallback"
                break
        # Tier 2: online + repo_ok (busy) in priority order
        if chosen is None:
            for c in candidates:
                if c["online"] and c["repo_ok"]:
                    chosen = c
                    reason = "online_busy_preferred" if c["priority_rank"] == 0 else "online_busy_fallback"
                    break
        # Tier 3: any online device (repo can be cloned/resumed)
        if chosen is None:
            for c in candidates:
                if c["online"]:
                    chosen = c
                    reason = "online_without_local_repo"
                    break
        # Tier 4: all offline -> queue on top priority device so it claims upon reconnect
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


def inbox(database, actor, *, now: str | None = None):
    ref = now or utc_now()
    with read_snapshot(database) as conn:
        rows = conn.execute("""SELECT w.id AS assignment_id, w.origin, w.kind AS wake_kind,
                         t.id AS task_id, t.project_id, t.title, t.goal, t.next_action, t.done_summary,
                         t.priority, t.state, w.status, w.created_at, w.available_at,
                         w.target_pool, w.cross_device_handoff,
                         pr.title AS project_title """ + DISPATCH_ROWS.replace(
                             "FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id",
                             "FROM wake_events w JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id"
                         ) +
                         " AND (w.status='leased' OR w.available_at IS NULL OR w.available_at<=?)"
                         " ORDER BY (w.status='leased') DESC,t.priority,w.created_at,w.id",
                         (actor.workspace_id, actor.principal_id, ref)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["cross_device_handoff"] = bool(item.get("cross_device_handoff"))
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
                   WHERE workspace_id=? AND task_id=?
                     AND kind IN ('deliverable_rejected','deliverable_review_required','rework_requested')
                     AND COALESCE(json_extract(before_json, '$.status'), '') != 'DRAFT'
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

        # Independent deliverable review assignments (separate from task responsibility).
        from .reviews import deliverable_submitter, parse_review_row, select_review_model, workspace_review_policy
        rp = workspace_review_policy(conn, actor.workspace_id)
        rev_rows = conn.execute(
            """SELECT w.id AS assignment_id, w.origin, w.kind AS wake_kind,
                      t.id AS task_id, t.project_id, t.title, t.goal, t.next_action, t.done_summary,
                      t.priority, t.state, w.status, w.created_at, pr.title AS project_title,
                      d.id AS deliverable_id, d.title AS deliverable_title, d.artifact_ref,
                      d.revision AS deliverable_revision, d.kind AS deliverable_kind,
                      d.executor_model, d.status AS deliverable_status, d.review_status, d.rework_count
               """ + REVIEW_DISPATCH_ROWS.replace(
                   "JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id",
                   "JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id LEFT JOIN projects pr ON pr.workspace_id=t.workspace_id AND pr.id=t.project_id"
               ) + " ORDER BY (w.status='leased') DESC, t.priority, w.created_at, w.id",
            (actor.workspace_id, actor.principal_id)).fetchall()
        for row in rev_rows:
            r = dict(row)
            did = r.pop("deliverable_id")
            submitter = deliverable_submitter(conn, actor.workspace_id, did, r["task_id"])
            if submitter and submitter == actor.principal_id:
                continue  # separation of duties: never surface self-produced deliverables to the submitter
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
            out.append(r)
        return {"executor_id": actor.principal_id, "assignments": out}


def review_assignment(conn, actor, assignment_id):
    """Look up a pending/leased/unknown workbench.review wake event assigned to `actor`."""
    rows_sql = REVIEW_DISPATCH_ROWS.replace(
        "AND (w.status='pending' OR (w.status='leased' AND w.host_run_ref='review:'||b.principal_id||':v'||d.revision))",
        "AND (w.status='pending' OR (w.status IN ('leased','unknown') AND w.host_run_ref='review:'||b.principal_id||':v'||d.revision))",
    )
    row = conn.execute(
        """SELECT w.id, w.status, w.origin, t.id AS task_id, t.version,
                  d.id AS deliverable_id, d.title AS deliverable_title, d.artifact_ref,
                  d.revision, d.kind AS deliverable_kind, d.executor_model,
                  d.status AS deliverable_status, d.review_status, d.review_executor_id,
                  d.rework_count """ +
        rows_sql + " AND w.id=?",
        (actor.workspace_id, actor.principal_id, assignment_id)).fetchone()
    if row is None:
        raise NotFound("review assignment is no longer in this reviewer's inbox")
    return row


def assignment(conn, actor, assignment_id):
    assign_rows = DISPATCH_ROWS.replace(
        "AND (w.status='pending' OR (w.status='leased' AND w.host_run_ref='executor:'||b.principal_id||':'||r.version))",
        "AND (w.status='pending' OR (w.status IN ('leased','unknown') AND w.host_run_ref='executor:'||b.principal_id||':'||r.version))",
    )
    row = conn.execute("SELECT w.id,w.status,w.available_at,w.origin,w.target_pool,w.cross_device_handoff,"
                       "t.id AS task_id,t.version,r.version AS assignment_version " +
                       assign_rows + " AND w.id=?", (actor.workspace_id, actor.principal_id, assignment_id)).fetchone()
    if row is None:
        raise NotFound("assignment is no longer in this executor's inbox")
    return row
