"""Full-Domain AI Triage for Secretary & Authorized Triage Specialists (Phase 4).

Role isolation:
- Calls `resolve_pipeline_scope(conn, actor, "full")`: strictly restricted to owner, secretary
  (host/companion/cli), and executors granted `personal_triage_read`. Ordinary coding Agents
  receive HTTP 403 Forbidden.
- Cross-checks real-life / general tasks against MR-Mem `personal:*` + Statebar (e.g. detecting
  "去法院提交执行线索" already happened per personal memory -> suggesting
  `mark_executed_check_followup`), while also grouping fragmented coding project tasks for
  project consolidation (`merge_to_project`) and surfacing open deliverables.
"""
from __future__ import annotations

import json
import re
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from .contracts import ActorContext
from .errors import InvalidOperation
from .pipeline_query import _search_memory_safe, resolve_pipeline_scope
from .storage import connect, utc_now, write_transaction

FULL_TRIAGE_ACTIONS = frozenset({
    "mark_executed_check_followup",
    "merge_to_project",
    "supersede",
    "batch_accept",
    "keep",
})

_STOP_TOKENS = frozenset({
    "一下", "一个", "这个", "那个", "需要", "准备", "处理", "安排", "确认", "跟进", "完成",
    "提交", "联系", "查询", "查看", "更新", "修改", "问题", "事项", "任务", "计划", "东西",
    "今天", "明天", "昨天", "本周", "下周", "最近", "尽快",
})
_PAST_OR_DONE_CUES = (
    "去了", "办完", "办好", "搞定", "交了", "提交了", "跑完", "跑了", "去过", "已经",
    "回来", "做完", "好了", "结束了", "签了", "买完", "买了", "挂号了", "复查了",
)
_FUTURE_OR_PLAN_CUES = (
    "明天", "后天", "下周", "下月", "下个月", "准备", "计划", "打算", "将要", "即将",
    "待会", "待会儿", "稍后", "改天", "回头", "预计", "想要", "想去", "要去", "要看",
    "还没", "还未", "尚未",
)
_STANDING_MARKERS = ("开发进度", "进度采集", "standing progress")


def _is_standing_title(title: str) -> bool:
    low = str(title or "").lower()
    return any(m in low for m in _STANDING_MARKERS)


def _extract_topic_tokens(title: str) -> list[str]:
    """Extract meaningful 2+ char CJK phrases / bigrams and ASCII words from a task title."""
    text = str(title or "").strip()
    tokens: list[str] = []
    # ASCII/alphanumeric words >= 3 chars
    for m in re.findall(r"[A-Za-z0-9_.-]{3,}", text):
        low = m.lower()
        if low not in tokens:
            tokens.append(low)
    # CJK segments -> extract 2-char sliding windows skipping generic verbs/fillers
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        cleaned = re.sub(r"^[去到在给把帮让想做要看找]+", "", seg)
        if len(cleaned) >= 2 and cleaned not in _STOP_TOKENS and cleaned not in tokens:
            tokens.append(cleaned)
        for i in range(0, max(0, len(cleaned) - 1)):
            bg = cleaned[i : i + 2]
            if len(bg) == 2 and bg not in _STOP_TOKENS and bg not in tokens:
                tokens.append(bg)
    return tokens[:24]


def _check_personal_execution_evidence(title: str, personal_hits: list[dict[str, Any]]) -> tuple[bool, list[str], str]:
    """Return `(evidence_suggests_executed, matched_keywords, best_excerpt)`."""
    tokens = _extract_topic_tokens(title)
    if not tokens or not personal_hits:
        return False, [], ""
    best_excerpt = ""
    matched: list[str] = []
    has_past_cue = False
    for hit in personal_hits:
        txt = str(hit.get("text") or "").strip()
        if not txt:
            continue
        low = txt.lower()
        hit_tokens = [tok for tok in tokens if tok in low]
        if not hit_tokens:
            continue
        has_future = any(cue in txt for cue in _FUTURE_OR_PLAN_CUES)
        has_past = any(cue in txt for cue in _PAST_OR_DONE_CUES)
        if has_past and not has_future:
            has_past_cue = True
            if not best_excerpt:
                best_excerpt = txt[:240]
            for tk in hit_tokens:
                if tk not in matched:
                    matched.append(tk)
    # Require explicit past/done cue without future/plan wording on the matching hit
    suggests = bool(matched) and has_past_cue
    return suggests, matched[:6], best_excerpt


def build_full_domain_triage_packet(
    database: str | Path,
    memory_bridge,
    actor: ActorContext,
    *,
    statebar_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    stale_days: int = 2,
    limit: int = 25,
    now: str | None = None,
) -> dict[str, Any]:
    """Build a full-domain triage inspection packet combining WorkBench + MR-Mem personal:* + Statebar."""
    now_ts = now or utc_now()
    ws = actor.workspace_id
    eff_limit = max(1, min(60, int(limit or 25)))

    with closing(connect(database)) as conn:
        scope = resolve_pipeline_scope(conn, actor, "full")
        task_rows = [
            dict(r)
            for r in conn.execute(
                """SELECT t.id, t.title, t.state, t.priority, t.project_id, t.step_kind,
                          t.next_action, t.soft_due_at, t.official_due_at,
                          t.created_at, t.updated_at,
                          p.title AS project_title,
                          r.current_executor_id,
                          (SELECT COUNT(*) FROM deliverables d
                            WHERE d.workspace_id=t.workspace_id AND d.task_id=t.id
                              AND d.status NOT IN ('ACCEPTED','REJECTED')) AS open_deliverables,
                          (SELECT COUNT(*) FROM deliverables d
                            WHERE d.workspace_id=t.workspace_id AND d.task_id=t.id
                              AND d.kind IN ('code','deploy','build','patch')) AS code_deliverables
                   FROM tasks t
                   LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
                   LEFT JOIN task_responsibilities r
                     ON r.workspace_id=t.workspace_id AND r.task_id=t.id AND r.status='active'
                   WHERE t.workspace_id=? AND t.state NOT IN ('DONE','CANCELLED')
                   ORDER BY t.updated_at DESC LIMIT ?""",
                (ws, eff_limit * 2),
            )
        ]
        open_deliverables = [
            dict(r)
            for r in conn.execute(
                """SELECT d.id, d.task_id, d.title, d.kind, d.risk_tier, d.status,
                          d.review_status, d.acceptance_bucket, d.revision, d.updated_at,
                          t.title AS task_title, t.project_id
                   FROM deliverables d
                   JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                   WHERE d.workspace_id=?
                     AND d.status NOT IN ('ACCEPTED','REJECTED')
                     AND t.state NOT IN ('DONE','CANCELLED')
                   ORDER BY d.updated_at DESC LIMIT 40""",
                (ws,),
            )
        ]

    # Filter out standing progress cards
    active_tasks = [t for t in task_rows if not _is_standing_title(t.get("title", ""))]

    # Partition into coding/project tasks vs real-life/general tasks
    project_buckets: dict[str, list[dict[str, Any]]] = {}
    life_candidates: list[dict[str, Any]] = []
    for t in active_tasks:
        pid = str(t.get("project_id") or "").strip()
        is_coding = bool(pid or int(t.get("code_deliverables") or 0) > 0)
        if pid:
            project_buckets.setdefault(pid, []).append(t)
        elif not is_coding and t["state"] in ("INBOX", "READY", "WAITING", "DOING", "BLOCKED"):
            life_candidates.append(t)

    # Query Statebar once for global live context
    statebar_ctx = None
    if statebar_fetcher is not None:
        try:
            statebar_ctx = statebar_fetcher("")
        except Exception:  # noqa: BLE001
            statebar_ctx = None

    # Cross-check real-life/general tasks against MR-Mem personal:*
    life_and_general_tasks: list[dict[str, Any]] = []
    for t in life_candidates[: min(12, eff_limit)]:
        hits = _search_memory_safe(
            memory_bridge, actor, query=t["title"], session_kind="personal", limit=3
        )
        suggests_done, matched_kws, best_excerpt = _check_personal_execution_evidence(t["title"], hits)
        life_and_general_tasks.append({
            "task_id": t["id"],
            "title": t["title"],
            "state": t["state"],
            "priority": t["priority"],
            "soft_due_at": t.get("soft_due_at"),
            "official_due_at": t.get("official_due_at"),
            "updated_at": t["updated_at"],
            "personal_memory_hits": hits,
            "evidence_suggests_executed": suggests_done,
            "matched_keywords": matched_kws,
            "evidence_excerpt": best_excerpt,
            "suggested_action": "mark_executed_check_followup" if suggests_done else "keep",
            "suggested_followup": (
                f"个人记忆显示「{t['title']}」大概率已去办过，建议核实是否已办妥以及是否产生后续待办"
                if suggests_done
                else ""
            ),
        })

    # Group fragmented project sub-tasks (>= 2 open tasks under the same project)
    coding_merge_groups: list[dict[str, Any]] = []
    for pid, grp in project_buckets.items():
        if len(grp) < 2:
            continue
        proj_title = str(grp[0].get("project_title") or pid)
        coding_merge_groups.append({
            "project_id": pid,
            "project_title": proj_title,
            "task_count": len(grp),
            "suggested_action": "merge_to_project",
            "tasks": [
                {
                    "task_id": item["id"],
                    "title": item["title"],
                    "state": item["state"],
                    "priority": item["priority"],
                    "executor_id": item.get("current_executor_id") or "",
                    "open_deliverables": int(item.get("open_deliverables") or 0),
                    "updated_at": item["updated_at"],
                }
                for item in grp
            ],
        })

    return {
        "scope": scope,
        "stale_days": int(stale_days),
        "generated_at": now_ts,
        "statebar_context": statebar_ctx,
        "life_and_general_tasks": life_and_general_tasks,
        "coding_merge_groups": coding_merge_groups,
        "open_deliverables": open_deliverables,
        "stats": {
            "life_checked": len(life_and_general_tasks),
            "life_suggest_executed": sum(1 for x in life_and_general_tasks if x["evidence_suggests_executed"]),
            "coding_merge_group_count": len(coding_merge_groups),
            "open_deliverable_count": len(open_deliverables),
        },
    }


def submit_full_domain_triage(
    database: str | Path,
    actor: ActorContext,
    body: dict[str, Any],
    *,
    now: str | None = None,
) -> dict[str, Any]:
    """Persist a full-domain triage report (`report_scope='full_domain'`) and enqueue 1 collapsed owner notice."""
    now_ts = now or utc_now()
    ws = actor.workspace_id
    summary = str(body.get("summary") or "").strip()
    if not summary or len(summary) > 800:
        raise InvalidOperation("summary is required (1..800 chars)", field="summary")
    raw_recs = body.get("recommendations")
    if not isinstance(raw_recs, list):
        raise InvalidOperation("recommendations must be a list", field="recommendations")

    clean_recs: list[dict[str, Any]] = []
    for entry in raw_recs[:60]:
        if not isinstance(entry, dict):
            continue
        act = str(entry.get("action") or "keep").strip().lower()
        if act not in FULL_TRIAGE_ACTIONS:
            continue
        tid = str(entry.get("task_id") or "").strip()
        did = str(entry.get("deliverable_id") or "").strip()
        if not tid and not did:
            continue
        rec: dict[str, Any] = {
            "action": act,
            "task_id": tid,
            "deliverable_id": did,
            "target_task_id": str(entry.get("target_task_id") or "").strip(),
            "reason": str(entry.get("reason") or "").strip()[:240],
        }
        fq = str(entry.get("followup_question") or "").strip()[:240]
        if fq:
            rec["followup_question"] = fq
        clean_recs.append(rec)

    reviewer_model = str(body.get("reviewer_model") or "").strip()[:120] or None
    report_id = f"trg-full-{uuid.uuid4().hex[:16]}"
    first_tid = next((r["task_id"] for r in clean_recs if r.get("task_id")), None)

    with write_transaction(database) as conn:
        scope = resolve_pipeline_scope(conn, actor, "full")
        owner_row = conn.execute(
            "SELECT principal_id FROM memberships WHERE workspace_id=? AND role='owner' AND active=1 ORDER BY rowid ASC LIMIT 1",
            (ws,),
        ).fetchone()
        owner_id = owner_row["principal_id"] if owner_row else actor.principal_id
        conn.execute(
            """INSERT INTO deliverable_triage_reports(
                 id, workspace_id, wake_event_id, reviewer_principal_id, reviewer_model,
                 status, summary, recommendations_json, report_scope, created_at, completed_at
               ) VALUES(?,?,NULL,?,?,'open',?,?,'full_domain',?,?)""",
            (
                report_id,
                ws,
                actor.principal_id,
                reviewer_model,
                summary,
                json.dumps(clean_recs, ensure_ascii=False),
                now_ts,
                now_ts,
            ),
        )
        # Build concise multi-line notice (sent default-collapsed in Telegram with on-demand expand)
        lines = [
            f"全域待办体检完成（共 {len(clean_recs)} 条建议）",
            f"结论：{summary}",
        ]
        for idx, rec in enumerate(clean_recs[:6], 1):
            label = {
                "mark_executed_check_followup": "疑已办结需核后续",
                "merge_to_project": "建议合入主项目",
                "supersede": "建议作废过时项",
                "batch_accept": "建议批量签收",
                "keep": "保留观察",
            }.get(rec["action"], rec["action"])
            ref = rec["task_id"] or rec["deliverable_id"]
            detail = rec.get("followup_question") or rec.get("reason") or ""
            lines.append(f"{idx}. [{label}] {ref}" + (f" — {detail}" if detail else ""))
        lines.append("可点击展开详情或在 WorkBench 一键处理。")
        notice_payload = {
            "kind": "full_triage_report",
            "report_id": report_id,
            "report_scope": "full_domain",
            "task_id": first_tid,
            "default_collapsed": True,
            "text": "\n".join(lines),
        }
        outbox_id = f"dlv-out-{uuid.uuid4().hex}"
        conn.execute(
            """INSERT OR IGNORE INTO delivery_outbox(
                 id, workspace_id, task_id, recipient_principal_id, channel, payload_json,
                 dedupe_key, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                outbox_id,
                ws,
                first_tid,
                owner_id,
                "telegram",
                json.dumps(notice_payload, ensure_ascii=False),
                f"full-triage:{report_id}",
                now_ts,
                now_ts,
            ),
        )

    return {
        "scope": scope,
        "report_id": report_id,
        "report_scope": "full_domain",
        "status": "open",
        "recommendation_count": len(clean_recs),
        "delivery_id": outbox_id,
    }
