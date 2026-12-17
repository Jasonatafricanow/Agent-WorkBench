"""Unified Logic Pipeline Query API (Phase 3): causal `trace` + deterministic `explain`.

Strictly enforces two-tier role isolation:
- `scope="engineering"` (WorkBench SQL + MR-Mem `work:*`): open to coding executors & Auto-Reviewer.
- `scope="full"` (WorkBench SQL + MR-Mem `work:*` & `personal:*` + Statebar): EXCLUSIVELY open to
  the workspace owner, secretary/host/companion, and executors explicitly granted
  `personal_triage_read` in `executor_grants`. Ordinary coding Agents receive HTTP 403 Forbidden.
"""
from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from .audit_query import has_grant
from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation, NotFound
from .policy import load_workspace_policy
from .reviews import parse_review_row, resolve_review_tier, select_review_model
from .storage import connect, utc_now

PERSONAL_TRIAGE_READ = "personal_triage_read"
PIPELINE_SCOPES = ("engineering", "full", "auto")


def resolve_pipeline_scope(conn, actor: ActorContext, requested: str | None) -> str:
    """Resolve and strictly authorize the pipeline query scope (`engineering` vs `full`)."""
    req = str(requested or "auto").strip().lower()
    if req not in PIPELINE_SCOPES:
        raise InvalidOperation("scope must be engineering, full, or auto", field="scope")
    is_privileged = (
        actor.role == "owner"
        or actor.source in ("owner", "host", "companion", "cli")
    )
    if is_privileged:
        return "full" if req in ("full", "auto") else "engineering"
    # Executor channel: `full` requires explicit owner grant `personal_triage_read`.
    has_full = has_grant(conn, actor, PERSONAL_TRIAGE_READ)
    if req == "full":
        if not has_full:
            raise Forbidden(
                "scope='full' 仅限老板、秘书及获授 personal_triage_read 的差事专员使用，"
                "普通开发 Agent 仅可查询 scope='engineering'"
            )
        return "full"
    if req == "auto":
        return "full" if has_full else "engineering"
    return "engineering"


def _parse_json(raw: Any, default: Any):
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _search_memory_safe(
    memory_bridge,
    actor: ActorContext,
    *,
    query: str,
    session_kind: str,
    limit: int = 4,
) -> list[dict[str, Any]]:
    if memory_bridge is None or not query.strip():
        return []
    try:
        # Privileged owner/host/companion callers query via workspace grant or directly via bridge search
        res = memory_bridge.search(
            actor,
            query=query[:400],
            limit=max(1, min(8, int(limit))),
            session_kind=session_kind,
            timeout_seconds=2.5,
        )
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(res, dict) or res.get("unavailable"):
        return []
    items: list[dict[str, Any]] = []
    for it in (res.get("items") or [])[:limit]:
        if not isinstance(it, dict):
            continue
        txt = str(it.get("text") or it.get("summary") or "").strip()
        if txt:
            items.append({
                "id": str(it.get("id") or ""),
                "text": txt[:400],
                "score": it.get("z_score", it.get("score", 0.0)),
            })
    return items


def pipeline_trace(
    database: str | Path,
    memory_bridge,
    actor: ActorContext,
    body: dict[str, Any],
    *,
    statebar_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Build an end-to-end causal pipeline trace for a `task_id` (or `project_id`)."""
    now_ts = now or utc_now()
    ws = actor.workspace_id
    task_id = str(body.get("task_id") or "").strip()
    project_id = str(body.get("project_id") or "").strip()
    include_memory = bool(body.get("include_memory", True))
    include_statebar = bool(body.get("include_statebar", True))
    memory_limit = max(1, min(8, int(body.get("memory_limit", 4))))

    with closing(connect(database)) as conn:
        scope = resolve_pipeline_scope(conn, actor, body.get("scope"))

        if not task_id and project_id:
            proj = conn.execute(
                "SELECT id, title, goal, state, created_at, updated_at FROM projects WHERE workspace_id=? AND id=?",
                (ws, project_id),
            ).fetchone()
            if proj is None:
                raise NotFound("project_id not found")
            ptasks = [dict(r) for r in conn.execute(
                """SELECT t.id, t.title, t.state, t.priority, t.close_mode, t.step_kind, t.updated_at,
                          r.current_executor_id,
                          (SELECT COUNT(*) FROM deliverables d WHERE d.workspace_id=t.workspace_id AND d.task_id=t.id
                           AND d.status NOT IN ('ACCEPTED','REJECTED')) AS open_deliverables
                   FROM tasks t
                   LEFT JOIN task_responsibilities r
                     ON r.workspace_id=t.workspace_id AND r.task_id=t.id AND r.status='active'
                   WHERE t.workspace_id=? AND t.project_id=?
                   ORDER BY t.updated_at DESC LIMIT 50""",
                (ws, project_id),
            )]
            return {
                "scope": scope,
                "kind": "project",
                "project": dict(proj),
                "tasks": ptasks,
                "open_count": sum(1 for t in ptasks if t["state"] not in ("DONE", "CANCELLED")),
                "generated_at": now_ts,
            }

        if not task_id:
            raise InvalidOperation("task_id or project_id is required", field="task_id")

        trow = conn.execute(
            """SELECT t.*, p.title AS project_title
               FROM tasks t
               LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
               WHERE t.workspace_id=? AND t.id=?""",
            (ws, task_id),
        ).fetchone()
        if trow is None:
            raise NotFound("task_id not found")
        task = dict(trow)

        events = [dict(r) for r in conn.execute(
            """SELECT id, actor_id, kind, evidence_type, source_ref, channel, reason,
                      before_json, after_json, occurred_at, recorded_at, redacted_at
               FROM task_events WHERE workspace_id=? AND task_id=?
               ORDER BY recorded_at ASC, rowid ASC LIMIT 200""",
            (ws, task_id),
        )]
        origin_ev = events[0] if events else None
        origin = {
            "event_id": origin_ev["id"] if origin_ev else "",
            "kind": origin_ev["kind"] if origin_ev else "",
            "actor_id": origin_ev["actor_id"] if origin_ev else "",
            "channel": origin_ev["channel"] if origin_ev else "",
            "source_ref": origin_ev["source_ref"] if origin_ev else "",
            "occurred_at": origin_ev["occurred_at"] if origin_ev else task["created_at"],
            "reason": "" if (origin_ev and origin_ev.get("redacted_at")) else (origin_ev["reason"] if origin_ev else ""),
        }

        # Lineage: dependencies + merged-in / merged-into events
        deps = [dict(r) for r in conn.execute(
            """SELECT d.id, d.kind, d.awaited_outcome, d.related_task_id, d.status,
                      rt.title AS related_title, rt.state AS related_state
               FROM dependencies d
               LEFT JOIN tasks rt ON rt.workspace_id=d.workspace_id AND rt.id=d.related_task_id
               WHERE d.workspace_id=? AND d.task_id=? ORDER BY d.created_at ASC""",
            (ws, task_id),
        )]
        merged_from: list[dict[str, Any]] = []
        merged_into: dict[str, Any] | None = None
        for ev in events:
            after = _parse_json(ev.get("after_json"), {})
            if ev["kind"] == "task_merged_in" and isinstance(after, dict):
                merged_from.append({
                    "task_id": after.get("merged_from", ""),
                    "title": after.get("source_title", ""),
                    "at": ev["recorded_at"],
                })
            elif ev["kind"] == "task_merged" and isinstance(after, dict):
                merged_into = {
                    "task_id": after.get("merged_into", ""),
                    "title": after.get("target_title", ""),
                    "at": ev["recorded_at"],
                }

        # Execution chain: responsibility, wakes, checkpoints, approvals, human requests
        resp_row = conn.execute(
            """SELECT current_executor_id, work_class, autonomy_level, status, pin_executor, version, updated_at
               FROM task_responsibilities WHERE workspace_id=? AND task_id=?""",
            (ws, task_id),
        ).fetchone()
        wakes = [dict(r) for r in conn.execute(
            """SELECT id, origin, kind, status, host_run_ref, lease_until, created_at, updated_at
               FROM wake_events WHERE workspace_id=? AND task_id=?
               ORDER BY created_at DESC LIMIT 20""",
            (ws, task_id),
        )]
        checkpoints = [
            {
                "id": r["id"],
                "author_id": r["author_id"],
                "next_action": r["next_action"],
                "completed_steps": _parse_json(r["completed_steps_json"], []),
                "blockers": _parse_json(r["blockers_json"], []),
                "repo_ref": r["repo_ref"],
                "created_at": r["created_at"],
            }
            for r in conn.execute(
                """SELECT id, author_id, next_action, completed_steps_json, blockers_json, repo_ref, created_at
                   FROM work_checkpoints WHERE workspace_id=? AND task_id=?
                   ORDER BY created_at DESC LIMIT 8""",
                (ws, task_id),
            )
        ]
        pending_approvals = [dict(r) for r in conn.execute(
            """SELECT id, tool_name, request_summary, status, created_at, expires_at
               FROM approval_requests WHERE workspace_id=? AND task_id=? AND status='pending'""",
            (ws, task_id),
        )]
        pending_human = [dict(r) for r in conn.execute(
            """SELECT id, request_kind, title, urgency, status, created_at
               FROM human_action_requests WHERE workspace_id=? AND task_id=? AND status IN ('pending','in_progress')""",
            (ws, task_id),
        )]

        # Review chain: deliverables + structured reviews
        dlvs = [dict(r) for r in conn.execute(
            """SELECT id, title, artifact_ref, artifact_slot, revision, status, kind, risk_tier,
                      acceptance_bucket, review_status, review_executor_id, rework_count,
                      boss_why, boss_what, boss_blocker, boss_verify, submitted_at, updated_at
               FROM deliverables WHERE workspace_id=? AND task_id=?
               ORDER BY created_at ASC""",
            (ws, task_id),
        )]
        reviews = [
            parse_review_row(r)
            for r in conn.execute(
                """SELECT r.*, p.display_name AS reviewer_name
                   FROM deliverable_reviews r
                   LEFT JOIN principals p ON p.id=r.reviewer_principal_id
                   WHERE r.workspace_id=? AND r.task_id=?
                   ORDER BY r.created_at DESC LIMIT 20""",
                (ws, task_id),
            )
        ]

    # Memory evidence (role-isolated!)
    mem_query = " ".join(
        p for p in (str(task.get("project_title") or "").strip(), str(task.get("title") or "").strip())
        if p
    )
    work_items: list[dict[str, Any]] = []
    personal_items: list[dict[str, Any]] = []
    if include_memory and mem_query:
        work_items = _search_memory_safe(
            memory_bridge, actor, query=mem_query, session_kind="work", limit=memory_limit
        )
        if scope == "full" and bool(body.get("include_personal_memory", True)):
            personal_items = _search_memory_safe(
                memory_bridge, actor, query=mem_query, session_kind="personal", limit=memory_limit
            )

    statebar_ctx = None
    if scope == "full" and include_statebar and statebar_fetcher is not None:
        try:
            statebar_ctx = statebar_fetcher(mem_query)
        except Exception:  # noqa: BLE001
            statebar_ctx = None

    # Deterministic bottleneck diagnosis
    bottleneck = "none"
    next_step = "无阻塞，按计划推进"
    if task["state"] == "DONE":
        bottleneck = "interactive_confirmed_done" if task.get("close_mode") == "interactive_confirmed" else "done"
        next_step = "任务已完结（现场确认直记时间线）" if bottleneck == "interactive_confirmed_done" else "任务已完结"
    elif task["state"] == "CANCELLED":
        bottleneck = "merged_into_other" if merged_into else "cancelled"
        next_step = f"已合流至 {merged_into['task_id']}" if merged_into else "任务已取消"
    elif pending_approvals:
        bottleneck = "pending_approval"
        next_step = f"等待老板审批（{pending_approvals[0]['request_summary'][:60]}）"
    elif pending_human:
        bottleneck = "pending_human_action"
        next_step = f"等待人工回复/拍板（{pending_human[0]['title'][:60]}）"
    elif any(d["acceptance_bucket"] == "p0_pinned" and d["status"] not in ("ACCEPTED", "REJECTED") for d in dlvs):
        bottleneck = "review_escalated_p0"
        next_step = "P0 置顶待老板拍板（审单发现风险/返工达上限/高危交付物）"
    elif any(d["review_status"] == "in_review" and d["status"] not in ("ACCEPTED", "REJECTED") for d in dlvs):
        bottleneck = "in_review"
        next_step = "等待 Auto-Reviewer 完成独立只读核验"
    elif any(d["acceptance_bucket"] == "batch_bucket" and d["status"] == "SUBMITTED" for d in dlvs):
        bottleneck = "batch_ready_for_signoff"
        next_step = "低风险交付物已通过审单，归集在批量验收桶待一键签收"
    elif any(w["status"] in ("failed", "unknown") for w in wakes[:3]):
        bottleneck = "executor_failed"
        next_step = "最近一次执行异常/超时，建议交互接手（resume_my_task）或切换在线设备重派"

    out: dict[str, Any] = {
        "scope": scope,
        "kind": "task",
        "task": {
            "id": task["id"],
            "title": task["title"],
            "state": task["state"],
            "priority": task["priority"],
            "project_id": task["project_id"],
            "project_title": task.get("project_title") or "",
            "close_mode": task.get("close_mode") or "standard",
            "step_kind": task.get("step_kind") or "deliverable",
            "next_action": task.get("next_action") or "",
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "completed_at": task.get("completed_at"),
        },
        "origin": origin,
        "lineage": {
            "dependencies": deps,
            "merged_from": merged_from,
            "merged_into": merged_into,
        },
        "execution_chain": {
            "responsibility": dict(resp_row) if resp_row else None,
            "recent_wakes": wakes,
            "checkpoints": checkpoints,
            "pending_approvals": pending_approvals,
            "pending_human_actions": pending_human,
        },
        "review_chain": {
            "deliverables": dlvs,
            "reviews": reviews,
        },
        "memory_evidence": {
            "work": work_items,
            **({"personal": personal_items} if scope == "full" else {}),
        },
        "current_bottleneck": bottleneck,
        "recommended_next_action": next_step,
        "generated_at": now_ts,
    }
    if scope == "full":
        out["statebar_context"] = statebar_ctx
    return out


def pipeline_explain(
    database: str | Path,
    actor: ActorContext,
    body: dict[str, Any],
    *,
    statebar_snapshot: dict[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Deterministic policy explainability tree for `task`, `deliverable`, `notice`, or `merge`."""
    now_ts = now or utc_now()
    ws = actor.workspace_id
    subject_kind = str(body.get("subject_kind") or "task").strip().lower()
    subject_id = str(body.get("subject_id") or "").strip()
    if subject_kind not in ("task", "deliverable", "notice", "merge"):
        raise InvalidOperation("subject_kind must be task, deliverable, notice, or merge", field="subject_kind")

    with closing(connect(database)) as conn:
        scope = resolve_pipeline_scope(conn, actor, body.get("scope"))
        ws_policy = load_workspace_policy(conn, ws)
        rp = ws_policy.review_policy
        rules: list[dict[str, Any]] = []

        if subject_kind == "deliverable":
            if not subject_id:
                raise InvalidOperation("subject_id (deliverable_id) is required", field="subject_id")
            drow = conn.execute(
                "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (ws, subject_id)
            ).fetchone()
            if drow is None:
                raise NotFound("deliverable not found")
            kind = drow["kind"] or "general"
            risk = drow["risk_tier"] or "standard"
            tier = resolve_review_tier(kind, risk)
            rec_model = select_review_model(drow["executor_model"], rp)
            auto_hit = bool(rp.enabled and kind in rp.auto_review_kinds)
            rules.append({"rule": "review_policy.enabled", "passed": rp.enabled, "detail": f"auto_review_kinds={sorted(rp.auto_review_kinds)}"})
            rules.append({"rule": "auto_review_kind_match", "passed": auto_hit, "detail": f"kind={kind}, risk_tier={risk} -> review_tier={tier}"})
            rules.append({"rule": "model_family_avoidance", "passed": True, "detail": f"submitter_model={drow['executor_model'] or 'unknown'} -> reviewer_model={rec_model}"})
            rules.append({
                "rule": "rework_budget",
                "passed": int(drow["rework_count"] or 0) < rp.max_rework_rounds,
                "detail": f"rework_count={drow['rework_count']}/{rp.max_rework_rounds}, rework_only_on_blocking={rp.rework_only_on_blocking}",
            })
            rules.append({
                "rule": "acceptance_bucket",
                "passed": drow["acceptance_bucket"] != "p0_pinned",
                "detail": f"bucket={drow['acceptance_bucket']}, review_status={drow['review_status']}, status={drow['status']}",
            })
            return {
                "scope": scope,
                "subject_kind": subject_kind,
                "subject_id": subject_id,
                "rules_evaluated": rules,
                "conclusion": f"交付物 {subject_id} 处于 {drow['status']}/{drow['review_status']}，审单分级 {tier}，归桶 {drow['acceptance_bucket']}",
                "generated_at": now_ts,
            }

        if subject_kind == "merge":
            target_id = str(body.get("target_task_id") or "").strip()
            if not subject_id or not target_id:
                raise InvalidOperation("subject_id (source_task_id) and target_task_id are required", field="target_task_id")
            src = conn.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?", (ws, subject_id)).fetchone()
            tgt = conn.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?", (ws, target_id)).fetchone()
            if src is None or tgt is None:
                raise NotFound("source or target task not found")
            same_proj = (not src["project_id"]) or (not tgt["project_id"]) or (src["project_id"] == tgt["project_id"])
            acc_cnt = conn.execute(
                "SELECT COUNT(*) FROM deliverables WHERE workspace_id=? AND task_id=? AND status='ACCEPTED'",
                (ws, subject_id),
            ).fetchone()[0]
            resp = conn.execute(
                "SELECT current_executor_id FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                (ws, subject_id),
            ).fetchone()
            self_owned = (actor.role == "owner") or (resp is not None and resp["current_executor_id"] == actor.principal_id)
            open_both = (src["state"] not in ("DONE", "CANCELLED")) and (tgt["state"] not in ("DONE", "CANCELLED"))
            rules.extend([
                {"rule": "open_source_and_target", "passed": open_both, "detail": f"source={src['state']}, target={tgt['state']}"},
                {"rule": "same_project_or_unassigned", "passed": same_proj, "detail": f"source_proj={src['project_id']}, target_proj={tgt['project_id']}"},
                {"rule": "zero_accepted_deliverables_on_source", "passed": int(acc_cnt or 0) == 0, "detail": f"accepted_count={acc_cnt}"},
                {"rule": "ownership_check", "passed": self_owned, "detail": f"actor={actor.principal_id}, source_executor={resp['current_executor_id'] if resp else None}"},
            ])
            can_direct = all(r["passed"] for r in rules)
            return {
                "scope": scope,
                "subject_kind": subject_kind,
                "subject_id": subject_id,
                "target_task_id": target_id,
                "can_direct_merge": can_direct,
                "rules_evaluated": rules,
                "conclusion": "允许直接合流" if can_direct else "不满足执行 Agent 直接合流条件，需交老板或秘书体检处理",
                "generated_at": now_ts,
            }

        if subject_kind == "notice":
            urgency = str(body.get("urgency") or "normal").strip().lower()
            is_p0 = urgency in ("p0", "urgent", "high", "escalated")
            state_keys: list[str] = []
            if scope == "full" and isinstance(statebar_snapshot, dict):
                for it in (statebar_snapshot.get("items") or []):
                    if isinstance(it, dict) and it.get("status") in ("active", "in_progress"):
                        state_keys.append(str(it.get("key") or ""))
            dnd_hit = any(k in ("sleeping", "meeting", "driving") for k in state_keys)
            defer = dnd_hit and not is_p0
            rules.append({"rule": "urgency_breakthrough", "passed": is_p0, "detail": f"urgency={urgency}"})
            rules.append({
                "rule": "statebar_dnd_gate",
                "passed": not defer,
                "detail": f"scope={scope}, active_states={state_keys}" if scope == "full" else "engineering scope does not read Statebar",
            })
            return {
                "scope": scope,
                "subject_kind": subject_kind,
                "subject_id": subject_id or "notice",
                "would_defer": defer,
                "rules_evaluated": rules,
                "conclusion": "延迟合并至醒来/空闲摘要" if defer else "允许立即推送（Telegram 默认折叠摘要）",
                "generated_at": now_ts,
            }

        # Default: subject_kind == "task"
        if not subject_id:
            raise InvalidOperation("subject_id (task_id) is required", field="subject_id")
        trow = conn.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?", (ws, subject_id)).fetchone()
        if trow is None:
            raise NotFound("task not found")
        resp = conn.execute(
            "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
            (ws, subject_id),
        ).fetchone()
        from .executors import heartbeats_map
        hbs = heartbeats_map(conn, ws, now_ts)
        cur_exec = resp["current_executor_id"] if resp else ""
        exec_online = bool((hbs.get(cur_exec) or {}).get("online")) if cur_exec else False
        rules.append({"rule": "governance_mode", "passed": True, "detail": f"mode={ws_policy.governance_mode}"})
        rules.append({"rule": "close_mode", "passed": True, "detail": f"state={trow['state']}, close_mode={trow['close_mode']}"})
        rules.append({
            "rule": "executor_assignment_health",
            "passed": exec_online or not cur_exec,
            "detail": f"executor={cur_exec or 'unassigned'}, online={exec_online}, pinned={bool(resp['pin_executor']) if resp else False}",
        })
        return {
            "scope": scope,
            "subject_kind": subject_kind,
            "subject_id": subject_id,
            "rules_evaluated": rules,
            "conclusion": f"任务 {subject_id} 当前状态 {trow['state']}（{trow['close_mode']}），执行器 {cur_exec or '未分配'}（{'在线' if exec_online else '离线/未注册'}）",
            "generated_at": now_ts,
        }
