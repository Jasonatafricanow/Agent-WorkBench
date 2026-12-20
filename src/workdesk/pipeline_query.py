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


_EVENT_KIND_LABELS: dict[str, str] = {
    "created": "建单",
    "session_promoted": "会话晋升建单",
    "task_merged": "合流归档",
    "task_merged_in": "合入重复单",
    "state_changed": "状态流转",
    "progress": "进展汇报",
    "deliverable_submitted": "提交交付物",
    "deliverable_registered": "登记交付物",
    "deliverable_accepted": "签收交付物",
    "deliverable_rejected": "驳回交付物",
    "deliverable_rework": "交付物返工",
    "interactive_confirmed_close": "现场确认直结",
    "reopen_interactive_close": "老板撤销直结",
    "handoff": "任务交接",
    "responsibility_changed": "责任转移",
}

_ENTRY_SORT_RANK: dict[str, int] = {
    "sql_event": 0,
    "checkpoint": 1,
    "review": 2,
    "memory_stretch": 3,
    "memory_block": 4,
}


def _scrub_export_text(text: str) -> str:
    from .memory_bridge import _SECRET_RE

    return _SECRET_RE.sub("[REDACTED_SECRET]", str(text or ""))


def _timeline_sort_occurred(occurred_at: str | None, recorded_at: str | None) -> str:
    """Normalize date-only ISO hints (`YYYY-MM-DD`) so same-day notes never sort ahead of
    earlier timestamped events on that day (`'2026-12-18' < '2026-12-18T08:00:00Z'`)."""
    occ = str(occurred_at or "").strip()
    rec = str(recorded_at or "").strip()
    if len(occ) == 10 and occ[4] == "-" and occ[7] == "-":
        if rec.startswith(occ) and len(rec) > 10:
            return rec
        return f"{occ}T23:59:59Z"
    return occ or rec or "9999-99-99"


def _collect_task_lineage_family(
    conn,
    ws: str,
    seed_task_ids: list[str],
    *,
    follow_merged_into: bool = True,
) -> tuple[list[str], list[str], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Resolve canonical root task(s) and recursively expand all `merged_from*` lineage tasks."""
    canonical_roots: list[str] = []
    seen_roots: set[str] = set()
    for tid in seed_task_ids:
        cur = tid
        if follow_merged_into:
            visited_fwd = {cur}
            while True:
                ev = conn.execute(
                    """SELECT after_json FROM task_events
                       WHERE workspace_id=? AND task_id=? AND kind='task_merged'
                       ORDER BY recorded_at DESC LIMIT 1""",
                    (ws, cur),
                ).fetchone()
                if ev is None:
                    break
                after = _parse_json(ev["after_json"], {})
                nxt = str(after.get("merged_into") or "").strip() if isinstance(after, dict) else ""
                if not nxt or nxt in visited_fwd:
                    break
                visited_fwd.add(nxt)
                cur = nxt
        if cur not in seen_roots:
            seen_roots.add(cur)
            canonical_roots.append(cur)

    family_ids: list[str] = list(canonical_roots)
    seen_family: set[str] = set(canonical_roots)
    merge_edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str]] = set()
    queue = list(canonical_roots)
    while queue:
        cur_id = queue.pop(0)
        rows = conn.execute(
            """SELECT id, actor_id, reason, after_json, occurred_at, recorded_at
               FROM task_events
               WHERE workspace_id=? AND task_id=? AND kind='task_merged_in' AND redacted_at IS NULL
               ORDER BY recorded_at ASC, rowid ASC""",
            (ws, cur_id),
        ).fetchall()
        for r in rows:
            after = _parse_json(r["after_json"], {})
            if not isinstance(after, dict):
                continue
            src_id = str(after.get("merged_from") or "").strip()
            if not src_id:
                continue
            ek = (src_id, cur_id)
            if ek not in seen_edge_keys:
                seen_edge_keys.add(ek)
                merge_edges.append({
                    "from_task_id": src_id,
                    "to_task_id": cur_id,
                    "source_title": str(after.get("source_title") or ""),
                    "at": r["occurred_at"] or r["recorded_at"],
                    "actor_id": r["actor_id"],
                    "reason": _scrub_export_text(r["reason"] or ""),
                    "coalesced_deliverables": list(after.get("coalesced_deliverables") or []),
                })
            if src_id not in seen_family:
                seen_family.add(src_id)
                family_ids.append(src_id)
                queue.append(src_id)

    merged_source_ids = {me["from_task_id"] for me in merge_edges}
    canonical_roots = [r for r in canonical_roots if r not in merged_source_ids]
    root_set = set(canonical_roots)

    tasks_by_id: dict[str, dict[str, Any]] = {}
    if family_ids:
        ph = ",".join("?" for _ in family_ids)
        for r in conn.execute(
            f"""SELECT t.id, t.title, t.goal, t.state, t.priority, t.project_id,
                       p.title AS project_title, t.close_mode, t.step_kind,
                       t.created_at, t.updated_at, t.completed_at
                FROM tasks t
                LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
                WHERE t.workspace_id=? AND t.id IN ({ph})""",
            (ws, *family_ids),
        ):
            d = dict(r)
            d["is_root"] = d["id"] in root_set
            d["is_merged_source"] = d["id"] not in root_set
            tasks_by_id[d["id"]] = d
    return canonical_roots, family_ids, merge_edges, tasks_by_id


def render_timeline_markdown(bundle: dict[str, Any]) -> str:
    """Render a merged WorkBench SQL + MR-Mem timeline bundle into readable Markdown postmortem."""
    subj = bundle.get("subject") or {}
    title = _scrub_export_text(subj.get("title") or subj.get("id") or "开发演进时间线")
    kind_lbl = "项目全周期开发演进史" if bundle.get("kind") == "project" else "任务开发演进时间线"
    lines: list[str] = [
        f"# {kind_lbl}：{title}",
        "",
        f"- **标识**：`{subj.get('id', '')}` | **状态**：`{subj.get('state', '')}` | **域隔离**：`{bundle.get('memory_scope', 'work')}`",
    ]
    tr = bundle.get("time_range") or {}
    if tr.get("start") or tr.get("end"):
        lines.append(f"- **时间跨度**：`{tr.get('start') or '?'}` → `{tr.get('end') or '?'}`")
    stats = bundle.get("stats") or {}
    lines.append(
        f"- **合流统计**：任务族 `{stats.get('family_task_count', 0)}` 单（含合流源单 `{stats.get('merged_source_count', 0)}`）"
        f" · SQL 事件 `{stats.get('sql_event_count', 0)}` · 交付物 `{stats.get('deliverable_count', 0)}`"
        f" · MR-Mem 认知段 `{stats.get('stretch_count', 0)}` · 记忆块 `{stats.get('memory_block_count', 0)}`"
        f"（精确匹配 `{stats.get('exact_memory_links', 0)}`）"
    )

    lineage = bundle.get("lineage") or {}
    merge_edges = lineage.get("merge_edges") or []
    if merge_edges:
        lines.extend(["", "## 1. 合流溯源链（Merged Lineage）", ""])
        for me in merge_edges:
            lines.append(
                f"- `{me.get('at', '')}`：`{me.get('from_task_id', '')}`（{_scrub_export_text(me.get('source_title', ''))}）"
                f" → 合入 `{me.get('to_task_id', '')}`"
                + (f" — {_scrub_export_text(me.get('reason', ''))}" if me.get("reason") else "")
            )

    dlvs = (bundle.get("sql_skeleton") or {}).get("deliverables") or []
    if dlvs:
        lines.extend(["", "## 2. 交付物与槽位叠版史（Deliverables & Revisions）", ""])
        for d in dlvs:
            slot_tag = f"槽位 `{d['artifact_slot']}` · " if d.get("artifact_slot") else ""
            coal = ""
            acc_ref = str(d.get("acceptance_source_ref") or "")
            if acc_ref.startswith("coalesced_into:"):
                coal = f" → `{acc_ref}`"
            lines.append(
                f"- **{slot_tag}`v{d.get('revision', 1)}`《{_scrub_export_text(d.get('title', ''))}》** "
                f"(`{d.get('status', '')}` / `{d.get('task_id', '')}`{coal})"
                + (f" — `{_scrub_export_text(d.get('artifact_ref', ''))}`" if d.get("artifact_ref") else "")
            )

    merged = bundle.get("merged_timeline") or []
    lines.extend(["", "## 3. 双流合流时间线（SQL 骨架 × MR-Mem 血肉）", ""])
    if not merged:
        lines.append("_暂无可展示的时间线事件。_")
    for entry in merged:
        at = entry.get("occurred_at") or entry.get("recorded_at") or ""
        etype = entry.get("entry_type")
        if etype == "sql_event":
            k = str(entry.get("kind") or "")
            klbl = _EVENT_KIND_LABELS.get(k, k)
            actor_s = entry.get("actor_id") or "system"
            tid = entry.get("task_id") or ""
            reason = _scrub_export_text(entry.get("reason") or "").strip()
            lines.append(
                f"- **`{at}`** · **[SQL · {klbl}]** (`{tid}` / `{actor_s}`)"
                + (f"：{reason}" if reason else "")
            )
        elif etype == "checkpoint":
            actor_s = entry.get("author_id") or ""
            nxt = _scrub_export_text(entry.get("next_action") or "").strip()
            done_steps = entry.get("completed_steps") or []
            blockers = entry.get("blockers") or []
            detail = f"下一步：{nxt}" if nxt else ""
            if done_steps:
                detail = f"已完成 {len(done_steps)} 项；{detail}".strip("；")
            if blockers:
                detail = f"{detail}；阻塞：{', '.join(_scrub_export_text(str(b)) for b in blockers[:3])}".strip("；")
            lines.append(f"- **`{at}`** · **[SQL · 交接点]** (`{entry.get('task_id', '')}` / `{actor_s}`)：{detail}")
        elif etype == "review":
            verdict = entry.get("verdict") or ""
            tier = entry.get("review_tier") or ""
            rname = entry.get("reviewer_name") or entry.get("reviewer_principal_id") or "Auto-Reviewer"
            rsum = _scrub_export_text(entry.get("summary") or "").strip()
            lines.append(
                f"- **`{at}`** · **[SQL · 审单 {verdict}/{tier}]** (`{rname}`)"
                + (f"：{rsum}" if rsum else "")
            )
        elif etype == "memory_stretch":
            arc = entry.get("arc_type") or "STRETCH"
            sid = entry.get("stretch_id") or ""
            tags = ", ".join(entry.get("operator_tags") or [])
            hdr = f"- **`{at}`** · **[MR-Mem 认知弧 `{sid}` · `{arc}`]**"
            if tags:
                hdr += f" (`{tags}`)"
            lines.append(hdr)
            if entry.get("stretch_summary"):
                lines.append(f"  - 摘要：{_scrub_export_text(entry['stretch_summary'])}")
            for lbl, key in (
                ("Expectation", "slot_expectation"),
                ("Rupture", "slot_rupture"),
                ("Diagnosis", "slot_diagnosis"),
                ("Operator", "slot_operator"),
            ):
                val = _scrub_export_text(entry.get(key) or "").strip()
                if val:
                    lines.append(f"  - **{lbl}**：{val}")
            for sp in (entry.get("spans") or [])[:4]:
                sp_txt = _scrub_export_text(sp.get("full_text") or "").replace("\n", " ").strip()[:240]
                if sp_txt:
                    lines.append(f"  - 原始证据 `{sp.get('span_id', '')}`：{sp_txt}")
        elif etype == "memory_block":
            gid = entry.get("global_id") or ""
            conf = entry.get("match_confidence") or "exact"
            wb_link = entry.get("workbench_link") or {}
            nk = wb_link.get("note_kind") or "memory"
            txt = _scrub_export_text(entry.get("text") or "").strip()
            lines.append(f"- **`{at}`** · **[MR-Mem `{gid}` · `{nk}`/{conf}]**：{txt}")
            for sp in (entry.get("spans") or [])[:3]:
                sp_txt = _scrub_export_text(sp.get("full_text") or "").replace("\n", " ").strip()[:240]
                if sp_txt:
                    lines.append(f"  - 原始证据 `{sp.get('span_id', '')}`：{sp_txt}")

    mem_flesh = bundle.get("memory_flesh") or {}
    trees = mem_flesh.get("project_trees") or []
    if trees:
        lines.extend(["", "## 4. 关联 MR-Mem 涌现项目树（Project Trees）", ""])
        for tr_node in trees[:8]:
            st_cnt = len(tr_node.get("stretch_ids") or [])
            br_cnt = len(tr_node.get("bridge_link_ids") or [])
            lines.append(
                f"- **`{tr_node.get('tree_id', '')}`** {_scrub_export_text(tr_node.get('root_signature', ''))} "
                f"（{tr_node.get('active_sb_count', 0)} SBs · {st_cnt} 认知段 · {br_cnt} 跨场桥接）"
            )

    analogies = mem_flesh.get("cross_tree_analogies") or []
    if not analogies:
        analogies = [
            lk for lk in (mem_flesh.get("stretch_links") or [])
            if lk.get("link_kind") == "SURFACE2_ANALOGY"
        ]
    if analogies:
        lines.extend(["", "## 5. 跨项目结构同构教训（Surface-2 Analogies）", ""])
        for an in analogies[:8]:
            rat = _scrub_export_text(an.get("rationale") or "").strip()
            lid = f"[{an['link_id']}] " if an.get("link_id") else ""
            lines.append(
                f"- {lid}`{an.get('stretch_a_id', '')}` ↔ `{an.get('stretch_b_id', '')}` "
                f"(conf={an.get('confidence', 0)}){'：' + rat if rat else ''}"
            )

    return "\n".join(lines) + "\n"


def pipeline_export_timeline(
    database: str | Path,
    memory_bridge,
    actor: ActorContext,
    body: dict[str, Any],
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """Dual-stream development timeline exporter joining WorkBench SQL skeleton (recursive
    `merged_from*` lineage, `task_events`, `deliverables` with `coalesced_into`, `reviews`,
    `work_checkpoints`) with MR-Mem `work:*` cognitive flesh (exact `task_memory_links` ->
    `POST /v1/memory/export_timeline` SBs, raw spans, 4-slot Stretches, ProjectTrees, and
    cross-project `SURFACE2_ANALOGY` insights)."""
    now_ts = now or utc_now()
    ws = actor.workspace_id
    task_id = str(body.get("task_id") or "").strip()
    project_id = str(body.get("project_id") or "").strip()
    if not task_id and not project_id:
        raise InvalidOperation("task_id or project_id is required", field="task_id")

    fmt = str(body.get("format") or "both").strip().lower()
    if fmt not in ("json", "markdown", "both"):
        raise InvalidOperation("format must be json, markdown, or both", field="format")

    include_memory = bool(body.get("include_memory", True))
    include_spans = bool(body.get("include_spans", True))
    allow_fuzzy_fallback = bool(body.get("allow_fuzzy_fallback", True))
    follow_merged_into = bool(body.get("follow_merged_into", True))
    start_ts = str(body.get("start_ts") or "").strip() or None
    end_ts = str(body.get("end_ts") or "").strip() or None
    as_of = str(body.get("as_of") or "").strip() or None
    expand_hops = max(0, min(2, int(body.get("expand_hops", 1))))

    with closing(connect(database)) as conn:
        scope = resolve_pipeline_scope(conn, actor, body.get("scope"))

        if task_id:
            trow = conn.execute(
                "SELECT id FROM tasks WHERE workspace_id=? AND id=?", (ws, task_id)
            ).fetchone()
            if trow is None:
                raise NotFound("task_id not found")
            export_kind = "task"
            seed_ids = [task_id]
            project_meta = None
        else:
            prow = conn.execute(
                "SELECT id, title, goal, state, created_at, updated_at FROM projects WHERE workspace_id=? AND id=?",
                (ws, project_id),
            ).fetchone()
            if prow is None:
                raise NotFound("project_id not found")
            export_kind = "project"
            project_meta = dict(prow)
            seed_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM tasks WHERE workspace_id=? AND project_id=? ORDER BY created_at ASC LIMIT 200",
                    (ws, project_id),
                )
            ]

        canonical_roots, family_ids, merge_edges, tasks_by_id = _collect_task_lineage_family(
            conn, ws, seed_ids, follow_merged_into=follow_merged_into
        )

        if export_kind == "task":
            root_task = tasks_by_id.get(canonical_roots[0]) or {}
            subject = {
                "id": root_task.get("id", task_id),
                "requested_task_id": task_id,
                "title": root_task.get("title", ""),
                "goal": root_task.get("goal", ""),
                "state": root_task.get("state", ""),
                "project_id": root_task.get("project_id"),
                "project_title": root_task.get("project_title") or "",
                "close_mode": root_task.get("close_mode") or "standard",
                "created_at": root_task.get("created_at"),
                "completed_at": root_task.get("completed_at"),
            }
        else:
            subject = {
                "id": project_meta["id"],
                "title": project_meta["title"],
                "goal": project_meta.get("goal") or "",
                "state": project_meta.get("state") or "ACTIVE",
                "created_at": project_meta.get("created_at"),
                "updated_at": project_meta.get("updated_at"),
            }

        sql_events: list[dict[str, Any]] = []
        deliverables: list[dict[str, Any]] = []
        reviews: list[dict[str, Any]] = []
        checkpoints: list[dict[str, Any]] = []
        memory_links: list[dict[str, Any]] = []

        if family_ids:
            ph = ",".join("?" for _ in family_ids)
            ev_clauses = ["workspace_id=?", f"task_id IN ({ph})", "redacted_at IS NULL"]
            ev_params: list[Any] = [ws, *family_ids]
            if start_ts:
                ev_clauses.append("occurred_at >= ?")
                ev_params.append(start_ts)
            if end_ts:
                ev_clauses.append("occurred_at <= ?")
                ev_params.append(end_ts)
            if as_of:
                ev_clauses.append("recorded_at <= ?")
                ev_params.append(as_of)

            for r in conn.execute(
                f"""SELECT id, task_id, actor_id, kind, evidence_type, source_ref, channel,
                           reason, after_json, occurred_at, recorded_at
                    FROM task_events
                    WHERE {' AND '.join(ev_clauses)}
                    ORDER BY occurred_at ASC, recorded_at ASC, rowid ASC LIMIT 1000""",
                tuple(ev_params),
            ):
                tmeta = tasks_by_id.get(r["task_id"]) or {}
                sql_events.append({
                    "id": r["id"],
                    "task_id": r["task_id"],
                    "task_title": tmeta.get("title") or "",
                    "actor_id": r["actor_id"],
                    "kind": r["kind"],
                    "evidence_type": r["evidence_type"],
                    "source_ref": r["source_ref"],
                    "channel": r["channel"],
                    "reason": _scrub_export_text(r["reason"] or ""),
                    "after": _parse_json(r["after_json"], {}),
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                })

            dlv_clauses = ["workspace_id=?", f"task_id IN ({ph})"]
            dlv_params: list[Any] = [ws, *family_ids]
            if as_of:
                dlv_clauses.append("created_at <= ?")
                dlv_params.append(as_of)
            for r in conn.execute(
                f"""SELECT id, task_id, title, artifact_ref, artifact_slot, revision, status, kind,
                           risk_tier, acceptance_bucket, acceptance_source_ref, review_status,
                           rework_count, boss_why, boss_what, boss_blocker, boss_verify,
                           submitted_at, created_at, updated_at
                    FROM deliverables
                    WHERE {' AND '.join(dlv_clauses)}
                    ORDER BY created_at ASC, revision ASC""",
                tuple(dlv_params),
            ):
                d = dict(r)
                for field in ("title", "artifact_ref", "boss_why", "boss_what", "boss_blocker", "boss_verify"):
                    if d.get(field):
                        d[field] = _scrub_export_text(d[field])
                deliverables.append(d)

            rev_clauses = ["r.workspace_id=?", f"r.task_id IN ({ph})"]
            rev_params: list[Any] = [ws, *family_ids]
            if start_ts:
                rev_clauses.append("r.created_at >= ?")
                rev_params.append(start_ts)
            if end_ts:
                rev_clauses.append("r.created_at <= ?")
                rev_params.append(end_ts)
            if as_of:
                rev_clauses.append("r.created_at <= ?")
                rev_params.append(as_of)
            for r in conn.execute(
                f"""SELECT r.*, p.display_name AS reviewer_name
                    FROM deliverable_reviews r
                    LEFT JOIN principals p ON p.id=r.reviewer_principal_id
                    WHERE {' AND '.join(rev_clauses)}
                    ORDER BY r.created_at ASC""",
                tuple(rev_params),
            ):
                pr = parse_review_row(r)
                if pr.get("summary"):
                    pr["summary"] = _scrub_export_text(pr["summary"])
                reviews.append(pr)

            cp_clauses = ["workspace_id=?", f"task_id IN ({ph})"]
            cp_params: list[Any] = [ws, *family_ids]
            if start_ts:
                cp_clauses.append("created_at >= ?")
                cp_params.append(start_ts)
            if end_ts:
                cp_clauses.append("created_at <= ?")
                cp_params.append(end_ts)
            if as_of:
                cp_clauses.append("created_at <= ?")
                cp_params.append(as_of)
            for r in conn.execute(
                f"""SELECT id, task_id, author_id, next_action, completed_steps_json,
                           blockers_json, repo_ref, created_at
                    FROM work_checkpoints
                    WHERE {' AND '.join(cp_clauses)}
                    ORDER BY created_at ASC""",
                tuple(cp_params),
            ):
                checkpoints.append({
                    "id": r["id"],
                    "task_id": r["task_id"],
                    "author_id": r["author_id"],
                    "next_action": _scrub_export_text(r["next_action"] or ""),
                    "completed_steps": [
                        _scrub_export_text(str(s)) for s in (_parse_json(r["completed_steps_json"], []) or [])
                    ],
                    "blockers": [
                        _scrub_export_text(str(b)) for b in (_parse_json(r["blockers_json"], []) or [])
                    ],
                    "repo_ref": r["repo_ref"],
                    "created_at": r["created_at"],
                })

            ml_clauses = [
                "workspace_id=?",
                f"(task_id IN ({ph}) OR origin_task_id IN ({ph}))",
            ]
            ml_params: list[Any] = [ws, *family_ids, *family_ids]
            if as_of:
                ml_clauses.append("created_at <= ?")
                ml_params.append(as_of)
            for r in conn.execute(
                f"""SELECT id, task_id, origin_task_id, entry_id, memory_user_id,
                           sb_global_id, seq_in_entry, note_kind, artifact_slot, created_at
                    FROM task_memory_links
                    WHERE {' AND '.join(ml_clauses)}
                    ORDER BY created_at ASC, seq_in_entry ASC, rowid ASC""",
                tuple(ml_params),
            ):
                memory_links.append(dict(r))

    # Retrieve MR-Mem work:* cognitive flesh (strictly locked to work:* by default)
    exact_sb_ids: list[str] = []
    sb_link_meta: dict[str, dict[str, Any]] = {}
    for ml in memory_links:
        gid = str(ml.get("sb_global_id") or "").strip().upper()
        if gid and gid not in sb_link_meta:
            sb_link_meta[gid] = {
                "task_id": ml["task_id"],
                "origin_task_id": ml["origin_task_id"],
                "note_kind": ml["note_kind"],
                "artifact_slot": ml["artifact_slot"],
                "created_at": ml["created_at"],
            }
            exact_sb_ids.append(gid)

    mem_blocks: list[dict[str, Any]] = []
    mem_spans: list[dict[str, Any]] = []
    mem_stretches: list[dict[str, Any]] = []
    mem_links_out: list[dict[str, Any]] = []
    mem_trees: list[dict[str, Any]] = []
    mem_analogies: list[dict[str, Any]] = []
    mem_source_mode = "disabled"
    mem_unavailable = False

    if include_memory and memory_bridge is not None:
        mem_source_mode = "empty"
        if exact_sb_ids:
            try:
                exp = memory_bridge.export_timeline(
                    actor,
                    sb_ids=exact_sb_ids,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    as_of=as_of,
                    session_kind="work",
                    include_spans=include_spans,
                    include_stretches=True,
                    include_project_tree=True,
                    expand_hops=expand_hops,
                    timeout_seconds=5.0,
                )
            except Forbidden:
                raise
            except (OSError, TimeoutError, ValueError):
                exp = {"unavailable": True}
            if not exp.get("unavailable"):
                mem_source_mode = "exact_export_timeline"
                mem_blocks = list(exp.get("blocks") or [])
                mem_spans = list(exp.get("spans") or [])
                mem_stretches = list(exp.get("stretches") or [])
                mem_links_out = list(exp.get("stretch_links") or [])
                mem_trees = list(exp.get("project_trees") or [])
                mem_analogies = list(exp.get("cross_tree_analogies") or [])
            else:
                mem_unavailable = True
                mem_source_mode = "unavailable"
        # Fuzzy fallback uses untimestamped semantic search; never invoke it on bitemporal/windowed
        # queries (as_of / start_ts / end_ts) where it would leak future or out-of-window blocks.
        if (
            not mem_blocks
            and allow_fuzzy_fallback
            and not as_of
            and not start_ts
            and not end_ts
            and (not exact_sb_ids or mem_unavailable)
        ):
            q_parts = [
                str(subject.get("project_title") or "").strip(),
                str(subject.get("title") or "").strip(),
            ]
            fuzzy_q = " ".join(p for p in q_parts if p).strip()
            if fuzzy_q:
                fuzzy_hits = _search_memory_safe(
                    memory_bridge, actor, query=fuzzy_q, session_kind="work", limit=8
                )
                if fuzzy_hits:
                    mem_source_mode = "fuzzy_search_fallback"
                    for it in fuzzy_hits:
                        raw_gid = str(it.get("id") or "")
                        clean_gid = raw_gid.split(":", 1)[1] if ":" in raw_gid else raw_gid
                        mem_blocks.append({
                            "global_id": clean_gid,
                            "text": _scrub_export_text(it.get("text") or ""),
                            "timestamp": "",
                            "occurred_at_hint": None,
                            "spans": [],
                            "facets": [],
                            "match_confidence": "fuzzy",
                        })

    span_by_id = {str(sp.get("span_id") or ""): sp for sp in mem_spans if isinstance(sp, dict)}
    exact_sb_set = set(exact_sb_ids)
    for blk in mem_blocks:
        gid = str(blk.get("global_id") or "").upper()
        if "match_confidence" not in blk:
            blk["match_confidence"] = "exact" if gid in exact_sb_set else "expanded_1hop"
        if gid in sb_link_meta:
            blk["workbench_link"] = sb_link_meta[gid]
        if blk.get("text"):
            blk["text"] = _scrub_export_text(blk["text"])

    # Merge SQL skeleton + MR-Mem flesh onto unified dual-time axis
    merged_timeline: list[dict[str, Any]] = []
    for ev in sql_events:
        merged_timeline.append({
            "entry_type": "sql_event",
            "occurred_at": ev["occurred_at"] or ev["recorded_at"] or "",
            "recorded_at": ev["recorded_at"] or "",
            **ev,
        })
    for cp in checkpoints:
        merged_timeline.append({
            "entry_type": "checkpoint",
            "occurred_at": cp["created_at"] or "",
            "recorded_at": cp["created_at"] or "",
            **cp,
        })
    for rv in reviews:
        merged_timeline.append({
            "entry_type": "review",
            "occurred_at": rv.get("created_at") or "",
            "recorded_at": rv.get("created_at") or "",
            **rv,
        })

    # Multi-SB stretches (or card-bearing stretches) render as rich cognitive arcs; uncovered SBs render directly
    covered_by_stretch: set[str] = set()
    blk_by_id = {str(b.get("global_id") or "").upper(): b for b in mem_blocks}
    for st in mem_stretches:
        mids = [str(m).upper() for m in (st.get("member_sb_ids") or [])]
        has_card = bool(
            (st.get("slot_rupture") or "").strip()
            or (st.get("slot_operator") or "").strip()
            or (st.get("stretch_summary") or "").strip()
        )
        if len(mids) >= 2 or has_card:
            covered_by_stretch.update(mids)
            st_spans: list[dict[str, Any]] = []
            seen_sp: set[str] = set()
            for mid in mids:
                b = blk_by_id.get(mid)
                if not b:
                    continue
                for sid in (b.get("spans") or []):
                    if sid in span_by_id and sid not in seen_sp:
                        seen_sp.add(sid)
                        st_spans.append(span_by_id[sid])
            st_rec = str(st.get("known_at") or st.get("occurred_end") or "")
            st_raw_occ = str(st.get("occurred_start") or st_rec)
            st_norm_occ = _timeline_sort_occurred(st_raw_occ, st_rec)
            merged_timeline.append({
                "entry_type": "memory_stretch",
                "occurred_at": st_norm_occ if st_norm_occ != "9999-99-99" else st_raw_occ,
                "occurred_start": st.get("occurred_start"),
                "recorded_at": st_rec,
                "stretch_id": st.get("stretch_id"),
                "arc_type": st.get("arc_type") or "",
                "operator_tags": list(st.get("operator_tags") or []),
                "stretch_summary": _scrub_export_text(st.get("stretch_summary") or ""),
                "slot_expectation": _scrub_export_text(st.get("slot_expectation") or ""),
                "slot_rupture": _scrub_export_text(st.get("slot_rupture") or ""),
                "slot_diagnosis": _scrub_export_text(st.get("slot_diagnosis") or ""),
                "slot_operator": _scrub_export_text(st.get("slot_operator") or ""),
                "member_sb_ids": mids,
                "spans": st_spans,
            })

    for blk in mem_blocks:
        gid = str(blk.get("global_id") or "").upper()
        if gid in covered_by_stretch:
            continue
        b_spans = [span_by_id[sid] for sid in (blk.get("spans") or []) if sid in span_by_id]
        rec_ts = str(
            blk.get("timestamp")
            or ((blk.get("workbench_link") or {}).get("created_at") or "")
        )
        raw_occ = str(blk.get("occurred_at_hint") or rec_ts)
        norm_occ = _timeline_sort_occurred(raw_occ, rec_ts)
        merged_timeline.append({
            "entry_type": "memory_block",
            "occurred_at": norm_occ if norm_occ != "9999-99-99" else raw_occ,
            "occurred_at_hint": blk.get("occurred_at_hint"),
            "recorded_at": rec_ts,
            "global_id": gid,
            "text": blk.get("text") or "",
            "facets": list(blk.get("facets") or []),
            "after": list(blk.get("after") or []),
            "updates": list(blk.get("updates") or []),
            "match_confidence": blk.get("match_confidence") or "exact",
            "workbench_link": blk.get("workbench_link"),
            "spans": b_spans,
        })

    merged_timeline.sort(
        key=lambda item: (
            _timeline_sort_occurred(item.get("occurred_at"), item.get("recorded_at")),
            str(item.get("recorded_at") or "9999-99-99"),
            _ENTRY_SORT_RANK.get(str(item.get("entry_type") or ""), 9),
        )
    )

    occ_times = [str(it.get("occurred_at") or "") for it in merged_timeline if it.get("occurred_at")]
    bundle: dict[str, Any] = {
        "scope": scope,
        "memory_scope": "work",
        "kind": export_kind,
        "subject": subject,
        "time_range": {
            "start": min(occ_times) if occ_times else None,
            "end": max(occ_times) if occ_times else None,
            "filter_start_ts": start_ts,
            "filter_end_ts": end_ts,
            "as_of": as_of,
        },
        "lineage": {
            "canonical_root_ids": canonical_roots,
            "family_task_ids": family_ids,
            "merge_edges": merge_edges,
            "tasks": list(tasks_by_id.values()),
        },
        "sql_skeleton": {
            "events": sql_events,
            "deliverables": deliverables,
            "reviews": reviews,
            "checkpoints": checkpoints,
        },
        "memory_flesh": {
            "source_mode": mem_source_mode,
            "unavailable": mem_unavailable,
            "exact_sb_ids": exact_sb_ids,
            "blocks": mem_blocks,
            "spans": mem_spans,
            "stretches": mem_stretches,
            "stretch_links": mem_links_out,
            "project_trees": mem_trees,
            "cross_tree_analogies": mem_analogies,
        },
        "merged_timeline": merged_timeline,
        "stats": {
            "family_task_count": len(family_ids),
            "merged_source_count": max(0, len(family_ids) - len(canonical_roots)),
            "sql_event_count": len(sql_events),
            "deliverable_count": len(deliverables),
            "review_count": len(reviews),
            "checkpoint_count": len(checkpoints),
            "exact_memory_links": len(exact_sb_ids),
            "memory_block_count": len(mem_blocks),
            "stretch_count": len(mem_stretches),
            "merged_entry_count": len(merged_timeline),
        },
        "generated_at": now_ts,
    }
    if fmt in ("markdown", "both"):
        bundle["markdown"] = render_timeline_markdown(bundle)
    if fmt == "markdown":
        return {
            "scope": scope,
            "memory_scope": "work",
            "kind": export_kind,
            "subject": subject,
            "stats": bundle["stats"],
            "markdown": bundle["markdown"],
            "generated_at": now_ts,
        }
    return bundle
