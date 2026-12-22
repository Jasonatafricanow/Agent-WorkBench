"""Coordinator patrol watchdog for active executor Runs.

Two-tier design to prevent runaway loops without wasting tokens or false-killing slow builds:
- Tier 1 (zero-token deterministic rules): catches mechanical retry loops (`repeat_count >= repeat_threshold`),
  idle stalls (longer grace when `subproc_active=True`), and stalled `wrap_up` turns (escalates to `kill`).
- Tier 2 (optional semantic Main-Brain judge): only invoked on suspicious long-running Runs when
  `WORKBENCH_PATROL_LLM_BASE_URL` + `WORKBENCH_PATROL_LLM_MODEL` (or an injected `llm_judge`) is configured.
  Always fails open to `continue` on transport/parse errors.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from . import executors, worktrees
from .storage import read_snapshot, utc_now, write_transaction


def _default_llm_judge(run: dict[str, Any]) -> dict[str, str]:
    """Optional OpenAI-compatible semantic judge for suspicious long-running Runs (fail-open)."""
    base_url = (os.environ.get("WORKBENCH_PATROL_LLM_BASE_URL") or "").strip().rstrip("/")
    model = (os.environ.get("WORKBENCH_PATROL_LLM_MODEL") or "").strip()
    if not base_url or not model:
        return {"action": "continue", "reason": ""}
    api_key = (os.environ.get("WORKBENCH_PATROL_LLM_API_KEY") or "").strip()
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    tel = run.get("run_telemetry") or {}
    snapshot = {
        "task_title": str(run.get("task_title") or "")[:160],
        "executor_id": run.get("executor_id"),
        "elapsed_seconds": tel.get("elapsed_seconds"),
        "step_count": tel.get("step_count"),
        "idle_seconds": tel.get("idle_seconds"),
        "repeat_count": tel.get("repeat_count"),
        "subproc_active": tel.get("subproc_active"),
        "phase": tel.get("phase", "main"),
        "focus": tel.get("focus", ""),
        "last_action": tel.get("last_action", ""),
        "recent_steps": tel.get("recent_steps", ""),
        "context_tokens": tel.get("context_tokens"),
        "context_percent": tel.get("context_percent"),
        "queue_timeout_s": tel.get("queue_timeout_s"),
        "idle_timeout_s": tel.get("idle_timeout_s"),
    }
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are the WorkBench coordinator patrol watchdog. Inspect a running agent's compact telemetry "
                    "and decide whether it is making legitimate progress (including slow builds/tests), stuck in a "
                    "loop/stalled (request 'wrap_up' so it saves a checkpoint cleanly), or unrecoverable ('kill'). "
                    "Reply ONLY with strict JSON: {\"action\": \"continue\"|\"wrap_up\"|\"kill\", \"reason\": \"short\"}."
                ),
            },
            {"role": "user", "content": json.dumps(snapshot, ensure_ascii=False)},
        ],
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if content.startswith("```"):
            content = content.strip("`").lstrip("json").strip()
        verdict = json.loads(content)
        action = str(verdict.get("action") or "continue").strip().lower()
        if action not in ("continue", "wrap_up", "kill"):
            return {"action": "continue", "reason": ""}
        return {"action": action, "reason": str(verdict.get("reason") or "").strip()[:300]}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError):
        return {"action": "continue", "reason": ""}


def _is_suspicious_for_semantic_check(run: dict[str, Any]) -> bool:
    tel = run.get("run_telemetry")
    if not isinstance(tel, dict):
        return False
    elapsed = int(tel.get("elapsed_seconds") or 0)
    if elapsed < 600:
        return False
    return (
        int(tel.get("repeat_count") or 0) >= 3
        or int(tel.get("idle_seconds") or 0) >= 300
        or int(tel.get("step_count") or 0) == 0
    )


def _enqueue_patrol_notice(
    database: str | Path,
    *,
    workspace: str,
    task_id: str,
    task_title: str,
    executor_id: str,
    assignment_id: str,
    action: str,
    reason: str,
    now: str,
) -> None:
    with write_transaction(database) as conn:
        ws = conn.execute("SELECT owner_id FROM workspaces WHERE id=?", (workspace,)).fetchone()
        if not ws or not ws["owner_id"]:
            return
        verb = "已要求收尾保存进度" if action == "wrap_up" else "已强制中止"
        text = (
            f"🛡️ 主脑巡检{verb}\n"
            f"任务：{task_title}\n"
            f"执行：{executor_id}\n"
            f"原因：{reason or action}"
        )
        conn.execute(
            """INSERT OR IGNORE INTO delivery_outbox(
                 id, workspace_id, task_id, recipient_principal_id, channel, payload_json,
                 dedupe_key, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                f"dlv-out-{uuid.uuid4().hex}",
                workspace,
                task_id,
                ws["owner_id"],
                "telegram",
                json.dumps(
                    {
                        "kind": "patrol_intervention",
                        "task_id": task_id,
                        "assignment_id": assignment_id,
                        "action": action,
                        "text": text,
                    },
                    ensure_ascii=False,
                ),
                f"patrol:{assignment_id}:{action}",
                now,
                now,
            ),
        )


def reconcile_wrapped_up_continues(
    database: str | Path,
    workspace: str,
    *,
    now: str | None = None,
) -> list[dict[str, Any]]:
    """Trigger idempotent auto-continue evaluation when a patrol-requested graceful wrap_up finishes."""
    from .contracts import ActorContext
    from .errors import WorkbenchError
    from .policy import load_workspace_policy
    from .task_service import SqliteTaskService, normalize_continue_stop_reason

    stamp = now or utc_now()
    with read_snapshot(database) as conn:
        if not load_workspace_policy(conn, workspace).loop_policy.auto_continue_enabled:
            return []
        hbs = executors.heartbeats_map(conn, workspace, stamp)
        rows = conn.execute(
            """SELECT c.assignment_id, c.executor_id, c.reason, w.task_id, w.status AS wake_status
               FROM executor_run_controls c
               JOIN wake_events w ON w.workspace_id=c.workspace_id AND w.id=c.assignment_id
               JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
               WHERE c.workspace_id=? AND c.action='wrap_up' AND c.status='acked'
                 AND w.status IN ('leased', 'unknown')
                 AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
                 AND t.state NOT IN ('DONE', 'CANCELLED')
                 AND NOT EXISTS (
                   SELECT 1 FROM task_events e
                   WHERE e.workspace_id=c.workspace_id AND e.task_id=w.task_id
                     AND e.source_ref=c.assignment_id
                     AND e.kind IN ('auto_continue_scheduled', 'loop_halted')
                 )""",
            (workspace,),
        ).fetchall()

    svc = SqliteTaskService(database, clock=lambda: stamp)
    outcomes: list[dict[str, Any]] = []
    for r in rows:
        norm_stop = normalize_continue_stop_reason(r["reason"])
        if not norm_stop:
            continue
        hb = hbs.get(r["executor_id"]) or {}
        if hb.get("runner_status") == "busy" and hb.get("active_assignment_id") == r["assignment_id"]:
            continue  # wrap_up turn is still actively running
        actor = ActorContext(workspace, r["executor_id"], "editor", "executor")
        try:
            res = svc.apply(
                actor=actor,
                idempotency_key=f"patrol-continue:{r['assignment_id']}",
                operations=[{
                    "op": "executor_receipt",
                    "assignment_id": r["assignment_id"],
                    "action": "report",
                    "text": f"主脑巡检确认收尾完成（{norm_stop}），自动进入续棒评估",
                    "final": False,
                    "failed": False,
                    "stop_reason": norm_stop,
                    "evidence_type": "system",
                }],
            )
            ac = res[0].get("auto_continue") if res else None
            if ac:
                outcomes.append({
                    "assignment_id": r["assignment_id"],
                    "task_id": r["task_id"],
                    "executor_id": r["executor_id"],
                    **ac,
                })
        except WorkbenchError:
            continue
    return outcomes


def patrol_workspace(
    database: str | Path,
    workspace: str,
    *,
    now: str | None = None,
    idle_threshold_s: int = 900,
    repeat_threshold: int = 5,
    wrap_up_max_s: int = 360,
    auto_intervene: bool = True,
    llm_judge: Callable[[dict[str, Any]], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Inspect active executor Runs in ``workspace`` and optionally issue ``wrap_up`` / ``kill`` controls."""
    stamp = now or utc_now()
    runs = executors.list_active_runs(
        database,
        workspace,
        now=stamp,
        idle_threshold_s=idle_threshold_s,
        repeat_threshold=repeat_threshold,
    )
    flagged: list[dict[str, Any]] = []
    intervened: list[dict[str, Any]] = []
    judge = llm_judge if llm_judge is not None else _default_llm_judge

    for run in runs:
        aid = run["assignment_id"]
        tel = run.get("run_telemetry") or {}
        phase = str(tel.get("phase") or "main")
        pending = run.get("pending_control")
        health = run["health_signal"]
        signals = list(run.get("signals") or [])

        # Skip if already waiting for an unacked kill; or waiting for wrap_up while not yet stuck in wrap_up
        if pending and pending.get("action") == "kill":
            continue
        if pending and pending.get("action") == "wrap_up" and not (
            phase == "wrap_up" and int(tel.get("idle_seconds") or 0) >= wrap_up_max_s
        ):
            continue

        decision_action = "continue"
        decision_reason = ""
        decision_source = "rule"

        if health == "looping":
            decision_action = "kill" if phase == "wrap_up" else "wrap_up"
            decision_reason = "loop_detected: " + ", ".join(signals)
        elif health == "stalled":
            decision_action = "kill" if phase == "wrap_up" else "wrap_up"
            decision_reason = "stalled: " + ", ".join(signals)
        elif health == "context_near_limit":
            decision_action = "continue" if phase == "wrap_up" else "wrap_up"
            decision_reason = "context_near_limit: " + ", ".join(signals)
        elif _is_suspicious_for_semantic_check(run):
            verdict = judge(run) or {}
            v_action = str(verdict.get("action") or "continue").strip().lower()
            if v_action in ("wrap_up", "kill"):
                decision_action = "kill" if (phase == "wrap_up" and v_action == "wrap_up") else v_action
                decision_reason = str(verdict.get("reason") or "coordinator_semantic_patrol")
                decision_source = "semantic_patrol"

        if decision_action == "continue":
            continue

        entry = {
            "assignment_id": aid,
            "task_id": run["task_id"],
            "executor_id": run["executor_id"],
            "action": decision_action,
            "reason": decision_reason,
            "source": decision_source,
            "health_signal": health,
        }
        flagged.append(entry)

        if auto_intervene:
            ctrl = executors.issue_run_control(
                database,
                workspace,
                assignment_id=aid,
                action=decision_action,
                reason=decision_reason,
                requested_by="patrol",
                now=stamp,
            )
            _enqueue_patrol_notice(
                database,
                workspace=workspace,
                task_id=run["task_id"],
                task_title=run["task_title"],
                executor_id=run["executor_id"],
                assignment_id=aid,
                action=decision_action,
                reason=decision_reason,
                now=stamp,
            )
            intervened.append({**entry, "control": ctrl})

    continued = reconcile_wrapped_up_continues(database, workspace, now=stamp) if auto_intervene else []
    wt_patrol = (
        worktrees.reconcile_worktrees_for_patrol(database, workspace, now=stamp)
        if auto_intervene
        else {"prune_scheduled": [], "orphans_flagged": [], "conflicts_notified": []}
    )
    return {
        "workspace_id": workspace,
        "checked_at": stamp,
        "checked": len(runs),
        "flagged": flagged,
        "intervened": intervened,
        "continued": continued,
        "worktrees": wt_patrol,
    }


def patrol_all_workspaces(
    database: str | Path,
    *,
    now: str | None = None,
    idle_threshold_s: int = 900,
    repeat_threshold: int = 5,
    auto_intervene: bool = True,
    llm_judge: Callable[[dict[str, Any]], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Run patrol across all workspaces in the database (safe for periodic server timer loop)."""
    stamp = now or utc_now()
    with read_snapshot(database) as conn:
        ws_ids = [r[0] for r in conn.execute("SELECT id FROM workspaces ORDER BY id").fetchall()]
    results = []
    total_checked = 0
    total_intervened = 0
    for ws in ws_ids:
        res = patrol_workspace(
            database,
            ws,
            now=stamp,
            idle_threshold_s=idle_threshold_s,
            repeat_threshold=repeat_threshold,
            auto_intervene=auto_intervene,
            llm_judge=llm_judge,
        )
        total_checked += res["checked"]
        total_intervened += len(res["intervened"])
        if res["checked"] or res["flagged"]:
            results.append(res)
    return {
        "checked_at": stamp,
        "checked": total_checked,
        "intervened": total_intervened,
        "workspaces": results,
    }
