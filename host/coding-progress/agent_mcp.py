"""Scoped stdio MCP server for Codex, Claude Code, and Antigravity (agy) with peer handoff & delegation."""
import argparse
import base64
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

from bridge import (
    AGENTS, database, digest, download_agent_file, http_call, principals,
    settings, state_dir, upload_agent_file, upload_owner_file,
    validate_download_dir, validate_upload_path,
)


def server(agent):
    if agent not in principals(settings()):
        raise ValueError("unknown client")
    is_reviewer = (agent == "reviewer")
    if is_reviewer:
        mcp = MCPServer("workbench-review", instructions=(
            "This WorkBench identity belongs to the independent Reviewer Agent (" + agent + "). "
            "You are strictly read-only: inspect deliverables, commits, tests, and evidence using read-only commands "
            "and task_query (if granted audit_read), then call submit_review(assignment_id, verdict, summary, checks, issues, report_ref, reviewer_model). "
            "Never modify repository files, never deploy, and never act as a producing agent or the owner."))
    else:
        mcp = MCPServer("workbench-dev", instructions=(
            "This WorkBench identity belongs to " + AGENTS.get(agent, agent) + ". "
            "Use my_assignments to check tasks assigned, handed off, or resumed for you (including latest_checkpoint and resume_context from human approvals/answers/rework), "
            "and accept_assignment to bind your session. In interactive sessions, if a READY task previously assigned to you (or pool:dev, or an offline/failed executor) is no longer in my_assignments because its previous run failed (unknown), call resume_my_task(task_id, reason) to atomically claim a fresh leased assignment and receive its full context without needing audit_read. Report like a team member handing in work, not a running log: call "
            "report_progress once per hand-in — when you finish an assigned task (final=True), or right before you hand it over or pause it "
            "(ask_human, request_approval, handoff_task, delegate_task). Before handing in, distill the whole run into a clear, readable summary "
            "in the user's language (never dump raw logs or unbroken walls of text): "
            "done = 1-3 crisp sentences stating the final verified outcome first, "
            "summary = concise numbered steps showing what each step did (e.g. 1) 定位原因… 2) 改动… 3) 验证…, target <=300 chars), "
            "why = one short sentence on why in your own words (not the request pasted back), "
            "difficulties = key issues hit, blocker = where it is stuck, next_step = one clear next action. Do not report every milestone. "
            "Use save_checkpoint to persist cross-session resume context. If you need human input/decision or explicit approval for a risky action, "
            "call ask_human or request_approval — keep question to 1 short sentence and details to a concise decision-first list of options + recommendation "
            "(avoid dumping huge raw tables/logs into details; store verbose diagnostics in checkpoints or file artifacts). "
            "When you produce a concrete deliverable (PR, commit, build artifact, doc), call submit_deliverable so the owner/requester can accept or request rework. "
            "For multi-stage / timeline tasks where the owner asks you to hand in this milestone AND keep the same task as READY (待办) with the next direction, pass keep_open=True and next_action='...' on submit_deliverable and keep_ready=True with next_step='...' on report_progress(final=True): the deliverable enters review & timeline while the task stays READY in the owner's todo list and accepting it will NOT close the task to DONE. "
            "Standing progress cards cannot submit deliverables or trigger Auto-Reviewer: if you worked interactively in a desktop/CLI session without a pre-created business task and the owner asks you to hand in, call promote_session_task(title, goal, child_task_ids=[...]) to promote this session into a standalone business task, bind local collector links, and immediately call submit_deliverable + report_progress(final=True) on the returned assignment_id. "
            "To collaborate with other agents/devices, call list_agents (shows online status, auto-wake readiness, and local git repos per machine), "
            "then handoff_task or delegate_task. Use work_memory_search for historical semantic context (current task truth is always my_assignments) "
            "and work_memory_write at wrap-up to record key factual decisions/findings for future Runs. Only pass final=True on an explicitly assigned business task after verification. "
            "You only ever act as yourself: never write WorkBench data as the owner and never read or write the WorkBench database or its "
            "tokens over a shell. To read other tasks use task_query (needs the owner's audit_read grant); to change anything outside your "
            "own assignment (other tasks' states, backfills, cleanups) use propose_ops and, once approved, apply_approved_ops. "
            "Closing a task needs its deliverables accepted by the owner; you cannot waive that. "
            "When the owner asks you to send a local build artifact (such as an APK, zip, PDF, or screenshot up to 50 MB) to their Telegram via the companion bot, call send_file_to_owner(file_path, caption) directly — it streams through WorkBench to the companion bot's Telegram delivery queue without needing SSH keys or hitting the 260 KB JSON attachment cap. "
            "To transfer files (up to 50 MB, e.g. APKs, MSI installers, weights, build packages) between devices/agents (e.g. laptop <-> workstation) WITHOUT touching the user's OS clipboard, call send_file_to_agent(to_executor_id, file_path, note) on the sender and list_inbox_files() + download_inbox_file(file_id) on the receiver. "
            "Strict hand-in discipline: NEVER hand in or post 【交单】 on a standing progress card; "
            "all report_progress/submit_deliverable summaries must be concise plain Chinese (problem -> actions -> verified result -> next step), never raw stacktraces or exit codes; "
            "always explicitly record key human decisions/tradeoffs/hold conditions as 【主人决策】 in task progress/state so future sessions never forget."))

    _RAW_DUMP_PATTERNS = (
        "traceback (most recent call last)",
        "exit=4294967295",
        "jetski: no output produced",
        "【自动唤醒 run 结束】",
        "waiting for authentication (timeout",
    )
    _STANDING_HANDIN_PATTERNS = ("【交单】", "正式交单", "交单完成")

    def _validate_handin_text(text: str, *, field_name: str, require_min_len: int = 0) -> None:
        cleaned = (text or "").strip()
        if require_min_len and len("".join(cleaned.split())) < require_min_len:
            raise ValueError(f"{field_name} 太简略（至少 {require_min_len} 字），请用简洁中文大白话说明做了什么与验证结果。")
        lowered = cleaned.lower()
        if any(pat in lowered for pat in _RAW_DUMP_PATTERNS):
            raise ValueError(f"{field_name} 严禁直接粘贴原始机器报错/堆栈/退出码，请先翻译为中文大白话说明原因与下一步。")

    def _active_worktree_snapshot(config, *, push_remote: bool = False) -> dict | None:
        wt_path = str(os.environ.get("WORKBENCH_WORKTREE_PATH") or "").strip()
        if not wt_path:
            return None
        try:
            import worktree
        except ImportError:
            return None
        if not worktree.is_real_git_repo(wt_path):
            return None
        return worktree.snapshot_evidence(
            wt_path,
            base_sha=str(os.environ.get("WORKBENCH_WORKTREE_BASE_SHA") or "").strip(),
            repo_key=str(os.environ.get("WORKBENCH_REPO_KEY") or "").strip(),
            push_remote=push_remote,
        )

    def _assert_clean_worktree(
        config, *, action_label: str, push_remote: bool = False
    ) -> dict | None:
        snap = _active_worktree_snapshot(config, push_remote=push_remote)
        if snap is None:
            return None
        if int(snap.get("dirty_count") or 0) > 0:
            sample = "、".join((snap.get("dirty_files") or [])[:6])
            raise ValueError(
                f"当前任务 worktree（{snap.get('branch_name') or 'branch'}）"
                f"存在 {snap['dirty_count']} 个未提交的脏文件"
                + (f"：{sample}" if sample else "")
                + f"；请先 git commit 或清理干净后再调用 {action_label}。"
            )
        return snap

    def native_session(value):
        key = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID", "agy": "AGY_SESSION_ID"}.get(agent)
        raw = value or (os.environ.get(key) if key else None)
        return str(UUID(raw)) if raw else ""

    @mcp.tool()
    def my_assignments() -> list[dict]:
        """List WorkBench tasks assigned or handed off to this coding client, with latest_checkpoint context."""
        return http_call(settings(), agent, "inbox", {})["assignments"]

    @mcp.tool()
    def accept_assignment(assignment_id: str, session_id: str = "") -> dict:
        """Accept an assigned task. Bind this native session UUID to route subsequent automatic progress to the task.
        Returns `latest_checkpoint` plus pre-warmed `memory_hints` from MR-Mem `work:*` (empty when offline)."""
        session = native_session(session_id)
        config = settings()
        jobs = http_call(config, agent, "inbox", {})["assignments"]
        job = next((j for j in jobs if j["assignment_id"] == assignment_id), None)
        if not job:
            raise ValueError("assignment is not in this client's inbox")
        claim_res = {}
        if job["status"] == "pending":
            claim_res = http_call(config, agent, "claim", {"assignment_id": assignment_id, "idempotency_key": "claim-" + assignment_id}) or {}
        if session:
            with database(state_dir() / "outbox.sqlite") as db:
                db.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)", (agent, session, assignment_id))
        out = {
            "task_id": job["task_id"],
            "assignment_id": assignment_id,
            "session_bound": bool(session),
            "latest_checkpoint": job.get("latest_checkpoint"),
            "memory_hints": claim_res.get("memory_hints") or [],
        }
        if claim_res.get("memory_tree"):
            out["memory_tree"] = claim_res["memory_tree"]
        return out

    @mcp.tool()
    def find_active_tasks(project_id: str = "", query: str = "", limit: int = 15) -> dict:
        """Search open non-standing business tasks in this workspace BEFORE creating a new task.
        Use this to find an existing project/topic task to attach onto via `promote_session_task(attach_task_id=...)`."""
        return http_call(settings(), agent, "find_active_tasks", {
            "project_id": (project_id or "").strip(),
            "query": (query or "").strip(),
            "limit": int(limit),
        })

    @mcp.tool()
    def task_query(kind: str, task_id: str = "", states: list[str] | None = None, since: str = "",
                   until: str = "", time_field: str = "updated_at", kinds: list[str] | None = None,
                   actor_id: str = "", channel: str = "", statuses: list[str] | None = None,
                   limit: int = 50) -> dict:
        """Read-only WorkBench query (needs the owner's audit_read grant). kind: get_task (task + all events +
        deliverables) | list_tasks (filter by states, since/until on time_field) | events (filter by task_id,
        actor_id, channel, kinds, since/until) | deliverables (filter by statuses, since). Times are UTC ...Z;
        limit 1..200. Redacted events come back without their content.
        Use this instead of reading the WorkBench database over a shell."""
        body: dict = {"kind": kind, "limit": limit}
        for key, value in (("task_id", task_id), ("since", since), ("until", until), ("actor_id", actor_id),
                           ("channel", channel)):
            if value:
                body[key] = value
        if kind == "list_tasks":
            body["time_field"] = time_field
        for key, value in (("states", states), ("kinds", kinds), ("statuses", statuses)):
            if value:
                body[key] = value
        return http_call(settings(), agent, "task_query", body)

    @mcp.tool()
    def work_memory_search(query: str, limit: int = 5, include_spans: bool = False) -> dict:
        """Search workspace semantic memory (MR-Mem) for historical architecture decisions, conventions, and prior Run context.
        Returns compact summaries by default (set include_spans=True to also fetch raw evidence spans).
        Background reference only — current task state always comes from my_assignments."""
        return http_call(
            settings(),
            agent,
            "memory_search",
            {"query": query, "limit": limit, "include_spans": bool(include_spans)},
        )

    @mcp.tool()
    def pipeline_trace(task_id: str = "", project_id: str = "", scope: str = "auto",
                       include_memory: bool = True, memory_limit: int = 4) -> dict:
        """Trace the end-to-end causal pipeline for a task or project (origin -> lineage/merges -> execution ->
        reviews -> MR-Mem evidence -> current bottleneck). Coding executors are strictly isolated to
        scope='engineering' (WorkBench + MR-Mem work:*); scope='full' requires owner/secretary or personal_triage_read grant."""
        return http_call(settings(), agent, "pipeline_trace", {
            "task_id": (task_id or "").strip(),
            "project_id": (project_id or "").strip(),
            "scope": (scope or "auto").strip().lower(),
            "include_memory": bool(include_memory),
            "memory_limit": int(memory_limit),
        })

    @mcp.tool()
    def pipeline_explain(subject_kind: str, subject_id: str = "", target_task_id: str = "",
                         urgency: str = "normal", scope: str = "auto") -> dict:
        """Deterministic policy explanation tree for a task, deliverable, notice, or merge dry-run
        (explains routing, review tier/skip, model avoidance, acceptance bucket, or merge eligibility)."""
        payload = {
            "subject_kind": (subject_kind or "task").strip().lower(),
            "subject_id": (subject_id or "").strip(),
            "urgency": (urgency or "normal").strip().lower(),
            "scope": (scope or "auto").strip().lower(),
        }
        if (target_task_id or "").strip():
            payload["target_task_id"] = target_task_id.strip()
        return http_call(settings(), agent, "pipeline_explain", payload)

    @mcp.tool()
    def pipeline_export_timeline(
        task_id: str = "",
        project_id: str = "",
        format: str = "both",
        include_memory: bool = True,
        include_spans: bool = True,
        expand_hops: int = 1,
        start_ts: str = "",
        end_ts: str = "",
        as_of: str = "",
    ) -> dict:
        """Export a dual-stream development timeline joining WorkBench SQL skeleton (recursive
        merged_from lineage, events, deliverable slot revisions, reviews, checkpoints) with
        MR-Mem work:* cognitive flesh (exact task_memory_links -> SBs, raw spans, 4-slot Stretches,
        ProjectTrees, and cross-project analogies) in JSON and/or Markdown postmortem format."""
        payload: dict = {
            "task_id": (task_id or "").strip(),
            "project_id": (project_id or "").strip(),
            "format": (format or "both").strip().lower(),
            "include_memory": bool(include_memory),
            "include_spans": bool(include_spans),
            "expand_hops": int(expand_hops),
        }
        if (start_ts or "").strip():
            payload["start_ts"] = start_ts.strip()
        if (end_ts or "").strip():
            payload["end_ts"] = end_ts.strip()
        if (as_of or "").strip():
            payload["as_of"] = as_of.strip()
        return http_call(settings(), agent, "pipeline_export_timeline", payload)

    @mcp.tool()
    def full_triage_packet(stale_days: int = 2, limit: int = 25) -> dict:
        """Fetch a full-domain triage packet combining WorkBench open tasks/deliverables + MR-Mem personal:* + Statebar.
        Strictly restricted to owner/secretary or executors granted personal_triage_read (ordinary coding Agents get 403)."""
        return http_call(settings(), agent, "full_triage_packet", {
            "stale_days": int(stale_days),
            "limit": int(limit),
        })

    @mcp.tool()
    def submit_full_triage(summary: str, recommendations: list[dict], reviewer_model: str = "") -> dict:
        """Submit a full-domain triage report (report_scope='full_domain') and enqueue one collapsed owner notice.
        recommendations: list of {"action": "mark_executed_check_followup"|"merge_to_project"|"supersede"|"batch_accept"|"keep",
        "task_id": "task-...", "deliverable_id": "(optional)", "target_task_id": "(optional)",
        "followup_question": "(optional)", "reason": "一句大白话理由"}.
        Strictly restricted to executors granted personal_triage_read (ordinary coding Agents get 403)."""
        payload = {
            "summary": summary,
            "recommendations": recommendations or [],
        }
        if (reviewer_model or "").strip():
            payload["reviewer_model"] = reviewer_model.strip()
        return http_call(settings(), agent, "submit_full_triage", payload)

    if is_reviewer:
        @mcp.tool()
        def submit_review(assignment_id: str, verdict: str, summary: str,
                          checks: list[dict] | None = None, issues: list[dict] | None = None,
                          evidence_cmds: list[dict] | None = None, review_tier: str = "",
                          report_ref: str = "", reviewer_model: str = "", review_id: str = "",
                          boss_why: str = "", boss_what: str = "",
                          boss_blocker: str = "", boss_verify: str = "") -> dict:
            """Submit an independent verification review for a workbench.review assignment (reviewer != submitter).
            verdict: passed | conditional | failed (failed with blocking issues auto-returns to REVIEW_REQUIRED;
            non-blocking warnings pass and distill lessons into MR-Mem work:*).
            checks: list of {"item": "...", "result": "pass"|"warn"|"fail"|"unknown", "evidence": "..."}.
            issues: list of {"severity": "high"|"medium"|"low", "title": "...", "detail": "..."}.
            evidence_cmds: list of {"cmd": "pytest ...", "result": "pass"|"fail"|"warn", "excerpt": "..."} (real read-only verification proofs).
            boss_why / boss_what / boss_blocker (omit if clear) / boss_verify: 4 plain-Chinese boss brief sentences."""
            config = settings()
            key = review_id.strip() or digest("rev", agent, assignment_id, verdict, summary)[:32]
            payload = {
                "idempotency_key": "rev-" + key,
                "assignment_id": assignment_id,
                "verdict": verdict,
                "summary": summary,
                "checks": checks or [],
                "issues": issues or [],
            }
            if evidence_cmds:
                payload["evidence_cmds"] = evidence_cmds
            if review_tier.strip():
                payload["review_tier"] = review_tier.strip().lower()
            if report_ref.strip():
                payload["report_ref"] = report_ref.strip()
            if reviewer_model.strip():
                payload["reviewer_model"] = reviewer_model.strip()
            if boss_why.strip():
                payload["boss_why"] = boss_why.strip()
            if boss_what.strip():
                payload["boss_what"] = boss_what.strip()
            if boss_blocker.strip():
                payload["boss_blocker"] = boss_blocker.strip()
            if boss_verify.strip():
                payload["boss_verify"] = boss_verify.strip()
            return http_call(config, agent, "submit_review", payload)

        @mcp.tool()
        def submit_triage(assignment_id: str, summary: str, recommendations: list[dict],
                          reviewer_model: str = "", triage_id: str = "") -> dict:
            """Submit structured batch triage recommendations for a workbench.triage assignment.
            recommendations: list of {"deliverable_id": "dlv-...", "task_id": "task-...",
            "action": "merge"|"supersede"|"accept"|"keep", "target_task_id": "(required for merge)",
            "reason": "一句大白话理由"}."""
            config = settings()
            key = triage_id.strip() or digest("trg", agent, assignment_id, summary)[:32]
            payload = {
                "idempotency_key": "trg-" + key,
                "assignment_id": assignment_id,
                "summary": summary,
                "recommendations": recommendations or [],
            }
            if reviewer_model.strip():
                payload["reviewer_model"] = reviewer_model.strip()
            return http_call(config, agent, "submit_triage", payload)

        return mcp

    @mcp.tool()
    def merge_my_tasks(source_task_id: str, target_task_id: str, reason: str = "", merge_id: str = "") -> dict:
        """Merge a self-owned, unaccepted duplicate/draft task (`source_task_id`) into an open target task
        (`target_task_id`) in the same project. Coalesces matching-slot deliverables into a bumped revision and
        supersedes stale pending reviews. Cross-owner, cross-project, or ACCEPTED-deliverable merges stay with
        the owner / secretary triage."""
        src = (source_task_id or "").strip()
        tgt = (target_task_id or "").strip()
        if not src or not tgt:
            raise ValueError("source_task_id and target_task_id are required")
        key = (merge_id or "").strip() or digest("merge-my", agent, src, tgt, reason.strip())[:32]
        return http_call(settings(), agent, "merge_tasks", {
            "idempotency_key": "mrg-" + key,
            "source_task_id": src,
            "target_task_id": tgt,
            "reason": (reason or "").strip(),
        })

    is_headless = bool(
        os.environ.get("WORKBENCH_HEADLESS")
        or os.environ.get("WORKBENCH_ASSIGNMENT_ID")
    )

    if not is_headless:
        @mcp.tool()
        def resume_my_task(task_id: str, reason: str = "", session_id: str = "",
                           lease_seconds: int = 7200, resume_id: str = "") -> dict:
            """Interactive-only scoped takeover for a READY task with no active pending/leased wake event
            (e.g. after a headless run failed with status='unknown'). Atomically leases a fresh assignment directly
            without passing through 'pending' (so headless wake_runner never races you) and returns the task's
            details, latest_checkpoint, and resume_context without requiring audit_read.

            Guardrails:
            - Disabled in headless wake_runner runs.
            - Allowed for tasks owned by this executor or pool:dev; cross-device takeover of another named executor
              is allowed ONLY when that executor is offline or its last run failed (unknown), requires a clear reason,
              and notifies the owner.
            - After ADR-0007 loop_halted, allowed at most ONCE with a clear reason (notifies the owner; never resets
              loop circuit-breaker counters)."""
            clean_tid = (task_id or "").strip()
            if not clean_tid:
                raise ValueError("task_id is required")
            session = native_session(session_id)
            config = settings()
            key = (resume_id or "").strip() or digest(
                "resume-task", agent, clean_tid, reason.strip(), session or datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
            )[:32]
            payload = {
                "idempotency_key": "rsm-" + key,
                "task_id": clean_tid,
                "reason": (reason or "").strip(),
                "lease_seconds": int(lease_seconds),
            }
            res = http_call(config, agent, "resume_task", payload)
            aid = res.get("assignment_id")
            if session and aid:
                with database(state_dir() / "outbox.sqlite") as db:
                    db.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)", (agent, session, aid))
            res["session_bound"] = bool(session and aid)
            return res

        @mcp.tool()
        def promote_session_task(
            title: str = "",
            goal: str = "",
            next_action: str = "",
            attach_task_id: str = "",
            child_task_ids: list[str] | None = None,
            session_id: str = "",
            project_id: str = "",
            priority: int = 2,
            reason: str = "",
            lease_seconds: int = 7200,
        ) -> dict:
            """Interactive-only: attach this session onto an existing open business task (`attach_task_id` —
            call `find_active_tasks` first to avoid duplicates!) OR promote it into a standalone business task,
            atomically bind local collector links, return pre-warmed `memory_hints`, and optionally attach
            existing child/verification subtasks into this task's timeline.

            Use this when the owner worked with you directly in a session without pre-creating a board task and asks
            to hand in deliverables. Immediately use the returned `assignment_id` to call `submit_deliverable`
            (with all 4 plain-Chinese boss brief fields) and `report_progress(final=True)`.
            """
            clean_attach = (attach_task_id or "").strip()
            clean_title = (title or "").strip()
            if not clean_attach and len(clean_title) < 3:
                raise ValueError("title must be at least 3 characters unless attach_task_id is provided")
            session = native_session(session_id)
            config = settings()
            key = digest(
                "promote-session", agent, session or clean_attach or clean_title, clean_attach or clean_title,
            )[:32]
            payload = {
                "idempotency_key": "prm-" + key,
                "title": clean_title,
                "goal": (goal or "").strip(),
                "attach_task_id": clean_attach,
                "session_id": session,
                "project_id": (project_id or "").strip(),
                "child_task_ids": [str(x).strip() for x in (child_task_ids or []) if str(x).strip()],
                "priority": int(priority),
                "reason": (reason or "").strip(),
                "lease_seconds": int(lease_seconds),
            }
            if (next_action or "").strip():
                payload["next_action"] = next_action.strip()
            res = http_call(config, agent, "promote_session_task", payload)
            aid = res.get("assignment_id")
            if session and aid:
                with database(state_dir() / "outbox.sqlite") as db:
                    db.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)", (agent, session, aid))
            res["session_bound"] = bool(session and aid)
            return res

        @mcp.tool()
        def record_interactive_completion(
            done: str,
            summary: str,
            confirm_evidence: str,
            task_id: str = "",
            assignment_id: str = "",
            title: str = "",
            goal: str = "",
            project_id: str = "",
            priority: int = 2,
            session_id: str = "",
            agent_notes: str = "",
            close_id: str = "",
        ) -> dict:
            """Interactive-only: when the owner personally supervised and confirmed completion on the spot in this
            interactive session, record the outcome directly to the WorkBench timeline and close it WITHOUT creating
            a redundant deliverable sign-off card (owner retains 1-click undo/reopen on the timeline).
            Pass `agent_notes` for Agent-facing technical pitfalls/workarounds — auto-routed to MR-Mem `work:*`,
            never shown as noise on the owner's board."""
            _validate_handin_text(done, field_name="done", require_min_len=4)
            _validate_handin_text(summary, field_name="summary", require_min_len=4)
            session = native_session(session_id)
            config = settings()
            key = (close_id or "").strip() or digest(
                "ic-close", agent, task_id.strip(), assignment_id.strip(), title.strip(), done.strip(),
            )[:32]
            payload = {
                "idempotency_key": "ic-" + key,
                "task_id": (task_id or "").strip(),
                "assignment_id": (assignment_id or "").strip(),
                "title": (title or "").strip(),
                "goal": (goal or "").strip(),
                "project_id": (project_id or "").strip(),
                "priority": int(priority),
                "done": done.strip(),
                "summary": summary.strip(),
                "confirm_evidence": (confirm_evidence or "").strip(),
                "session_id": session,
                "interactive_channel": True,
                "is_headless": False,
            }
            if (agent_notes or "").strip():
                payload["agent_notes"] = agent_notes.strip()[:2000]
            return http_call(config, agent, "interactive_close", payload)

    @mcp.tool()
    def list_agents() -> list[dict]:
        """List all active Agent executors registered in WorkBench (across devices) available for handoff or delegation."""
        return http_call(settings(), agent, "roster", {})["agents"]

    @mcp.tool()
    def report_progress(checkpoint_id: str, summary: str, next_step: str = "", blocker: str = "",
                        assignment_id: str = "", session_id: str = "", final: bool = False,
                        keep_ready: bool = False,
                        done: str = "", difficulties: str = "", why: str = "",
                        agent_notes: str = "") -> dict:
        """Hand in a report on this stint of work, the way a team member reports to their lead — once when the task
        is finished (final=True) or when you hand it over / pause it, not at every milestone.
        Distill and structure the run so a human can grasp it in 10 seconds (never dump raw logs or walls of text):
        - done: 1-3 crisp sentences stating the final verified conclusion/outcome FIRST (required with final).
        - summary: concise numbered step-by-step recap of what each step did (e.g. "1) 排查... 2) 修复... 3) 验证...", target <= 300 chars).
        - why: one short sentence, in your own words, on why this work was done (not the request pasted back).
        - decisions: if the human owner made any key decision, tradeoff, scope cut, or hold condition, explicitly include "【主人决策】..." in summary/done so it persists in task state.
        - difficulties: concrete problems hit (short). blocker: where it is stuck. next_step: one clear next action (also synced to tasks.next_action).
        - keep_ready: set True with final=True for a milestone hand-in on a timeline task — marks open deliverables keep_open=1, keeps the task READY (待办) in the owner's todo list with updated next_action, and prevents sign-off from closing the task to DONE.
        Reuse checkpoint_id when retrying. Without assignment_id use the linked session or this client's progress card."""
        fields = (summary, next_step, blocker, done, difficulties, why)
        if not checkpoint_id.strip() or len(checkpoint_id) > 160 or not summary.strip() or max(map(len, fields)) > 2000:
            raise ValueError("provide a checkpoint ID (1–160) and a short progress summary (up to 2000 characters per field)")
        if final and not done.strip():
            raise ValueError("final requires done: what is now finished and verified")
        config = settings()
        session = native_session(session_id)
        standing_aid = str((config.get("assignments") or {}).get(agent) or "").strip()
        with database(state_dir() / "outbox.sqlite") as db:
            link = db.execute("SELECT assignment FROM links WHERE agent=? AND session=?", (agent, session)).fetchone()
            dest = assignment_id or (link[0] if link else config["assignments"][agent])
            is_standing = bool(standing_aid and dest == standing_aid)
            if final and (not assignment_id or is_standing):
                raise ValueError("final requires an explicitly assigned business task (严禁在设备聚合卡上标记 final=True，请绑定独立业务任务单)")
            if is_standing and any(tag in f"{summary}\n{done}" for tag in _STANDING_HANDIN_PATTERNS):
                raise ValueError("严禁把【交单】内容发到设备聚合卡！请使用对应独立业务任务单的 assignment_id；若尚无业务单请先回报主人建单。")
            if final:
                _validate_handin_text(done, field_name="done", require_min_len=8)
                _validate_handin_text(summary, field_name="summary", require_min_len=8)
                _assert_clean_worktree(
                    config, action_label="report_progress(final=True)", push_remote=False
                )
            uid = digest("checkpoint", agent, dest, session, checkpoint_id)
            details = [label + value.strip() for label, value in (
                ("做了什么：", summary), ("为什么：", why), ("完成了什么：", done), ("遇到的困难：", difficulties),
                ("卡在：", blocker), ("下一步：", next_step)) if value.strip()]
            payload = "\n".join(details)
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT body,final,sent,next_action,keep_ready FROM outbox WHERE id=?", (uid,)).fetchone()
            clean_next = next_step.strip() or None
            kr_int = 1 if keep_ready else 0
            if old:
                if (old["body"].split("\n", 1)[-1] != payload or bool(old["final"]) != final
                        or (old["next_action"] or None) != clean_next or int(old["keep_ready"] or 0) != kr_int):
                    raise ValueError("checkpoint_id already used for different content")
                return {"state": "delivered" if old["sent"] else "queued", "checkpoint_id": checkpoint_id}
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.execute("INSERT INTO outbox(id,agent,session,assignment,body,final,next_action,keep_ready) VALUES(?,?,?,?,?,?,?,?)",
                       (uid, agent, session, dest, "来源时间 " + stamp + "\n" + payload, int(final), clean_next, kr_int))
        out = {"state": "queued", "checkpoint_id": checkpoint_id}
        if (agent_notes or "").strip():
            try:
                mem_res = http_call(config, agent, "memory_write", {
                    "idempotency_key": "notes-rp-" + digest("notes-rp", agent, dest, checkpoint_id)[:32],
                    "summary": f"[工程避坑记忆]\n{agent_notes.strip()}"[:2000],
                    "assignment_id": dest or None,
                    "session_id": session or None,
                })
                out["agent_notes_memory"] = {"stored": True, "queued": bool(mem_res.get("queued"))}
            except Exception as exc:  # noqa: BLE001
                out["agent_notes_memory"] = {"stored": False, "error": str(exc)[:160]}
        return out

    @mcp.tool()
    def save_checkpoint(assignment_id: str, next_action: str, completed_steps: list[str] | None = None,
                        unverified: list[str] | None = None, blockers: list[str] | None = None,
                        repo_ref: str = "", agent_notes: str = "", checkpoint_id: str = "") -> dict:
        """Persist a structured work checkpoint (next_action, completed_steps, unverified, blockers) for cross-session resume.
        Optional `agent_notes` (code pitfalls/workarounds) is auto-routed to MR-Mem `work:*`."""
        config = settings()
        key = checkpoint_id.strip() or digest("save-chk", agent, assignment_id, next_action, completed_steps or [], unverified or [])[:32]
        payload = {
            "idempotency_key": "chk-" + key,
            "assignment_id": assignment_id,
            "next_action": next_action,
            "completed_steps": completed_steps or [],
            "unverified": unverified or [],
            "blockers": blockers or [],
            "repo_ref": repo_ref or None,
        }
        if (agent_notes or "").strip():
            payload["agent_notes"] = agent_notes.strip()[:2000]
        return http_call(config, agent, "checkpoint", payload)

    @mcp.tool()
    def handoff_task(assignment_id: str, to_executor_id: str, next_action: str,
                     completed_steps: list[str] | None = None, unverified: list[str] | None = None,
                     blockers: list[str] | None = None, reason: str = "", repo_ref: str = "",
                     agent_notes: str = "", handoff_id: str = "") -> dict:
        """Hand off an assigned business task to another active Agent (from list_agents), leaving a structured checkpoint.
        Optional `agent_notes` (engineering pitfalls/workarounds) is auto-routed to MR-Mem `work:*`."""
        config = settings()
        key = handoff_id.strip() or digest("handoff", agent, assignment_id, to_executor_id, next_action)[:32]
        payload = {
            "idempotency_key": "hoff-" + key,
            "assignment_id": assignment_id,
            "to_executor_id": to_executor_id,
            "next_action": next_action,
            "completed_steps": completed_steps or [],
            "unverified": unverified or [],
            "blockers": blockers or [],
            "reason": reason,
            "repo_ref": repo_ref or None,
        }
        if (agent_notes or "").strip():
            payload["agent_notes"] = agent_notes.strip()[:2000]
        return http_call(config, agent, "handoff", payload)

    @mcp.tool()
    def delegate_task(title: str, to_executor_id: str, next_action: str, goal: str = "",
                      parent_assignment_id: str = "", priority: int = 2, step_kind: str = "internal_step",
                      completed_steps: list[str] | None = None, reason: str = "",
                      delegation_id: str = "") -> dict:
        """Create and assign a new task (or sub-task) to another active Agent (from list_agents).

        step_kind defaults to 'internal_step' so cross-device sync / helper sub-tasks auto-close cleanly
        when the receiving Agent finishes and reports back (avoiding redundant boss sign-off cards on WorkBench).
        Pass step_kind='deliverable' only when the delegated task is a standalone boss-facing deliverable.

        Pass parent_assignment_id (your current assignment) when you need the result back: your task then
        pauses (WAITING) and you are woken automatically with the delegate's result in
        resume_context.delegated_results once it finishes - end your Run after delegating. As the receiving
        Agent, "replying" means finishing your own assignment with report_progress(final=True) (plus
        submit_deliverable only for real standalone deliverables); never create a separate receipt/reply task back to the delegator."""
        config = settings()
        key = delegation_id.strip() or digest("delegate", agent, title, to_executor_id, next_action, parent_assignment_id)[:32]
        payload = {
            "idempotency_key": "del-" + key,
            "title": title,
            "to_executor_id": to_executor_id,
            "next_action": next_action,
            "goal": goal,
            "priority": priority,
            "step_kind": step_kind or "internal_step",
            "completed_steps": completed_steps or [],
            "reason": reason,
        }
        if parent_assignment_id:
            payload["parent_assignment_id"] = parent_assignment_id
        return http_call(config, agent, "delegate", payload)

    def _pack_attachments(raw, config=None):
        if not raw:
            return None
        img_ext = (".png", ".jpg", ".jpeg", ".webp", ".gif")
        packed = []
        for item in (raw if isinstance(raw, list) else [raw])[:8]:
            if isinstance(item, str):
                candidate = item.strip()
                if not candidate:
                    continue
                p = Path(candidate).expanduser()
                if p.is_file():
                    safe_p = validate_upload_path(candidate, config)
                    data = safe_p.read_bytes()
                    kind = "photo" if safe_p.suffix.lower() in img_ext else "document"
                    if len(data) <= 250_000:
                        packed.append({"kind": kind, "name": safe_p.name, "bytes_b64": base64.b64encode(data).decode("ascii")})
                    else:
                        packed.append({"kind": kind, "path": str(safe_p), "name": safe_p.name})
                else:
                    packed.append(candidate)
            elif isinstance(item, dict):
                packed.append(item)
        return packed or None

    @mcp.tool()
    def ask_human(assignment_id: str, question: str, details: str = "", request_kind: str = "decision",
                  target: str = "owner", urgency: str = "notify", next_action: str = "",
                  completed_steps: list[str] | None = None, unverified: list[str] | None = None,
                  repo_ref: str = "", request_id: str = "", attachments: list | None = None) -> dict:
        """Pause this assignment and ask a human (owner or task requester) for input/decision.
        Saves a checkpoint, moves the task to WAITING, notifies the human, and auto-wakes you once answered.
        Keep question to 1 short sentence; keep details concise and decision-first (numbered options + your recommendation
        in <= 6 short lines — never dump huge raw tables or log walls into details; put verbose diagnostics in save_checkpoint or an artifact)."""
        config = settings()
        key = request_id.strip() or digest("ask-human", agent, assignment_id, question, details)[:32]
        payload = {
            "idempotency_key": "ask-" + key,
            "assignment_id": assignment_id,
            "question": question,
            "details": details,
            "request_kind": request_kind,
            "target": target,
            "urgency": urgency,
            "next_action": next_action,
            "completed_steps": completed_steps or [],
            "unverified": unverified or [],
            "repo_ref": repo_ref or None,
        }
        packed = _pack_attachments(attachments, config)
        if packed:
            payload["attachments"] = packed
        return http_call(config, agent, "ask_human", payload)

    @mcp.tool()
    def propose_ops(assignment_id: str, summary: str, operations: list[dict], expires_hours: int = 24,
                    request_id: str = "") -> dict:
        """Propose a batch of WorkBench data changes (other tasks' states, backfills, cleanups) for the owner to
        approve. You never write as the owner. Each operation is a WorkBench op object such as
        {"op":"transition","task_id":...,"expected_version":N,"to":"READY","reason":...}; at most 40; allowed ops:
        create_task, patch_task, transition, append_progress, link_inbox, add_dependency, resolve_dependency,
        register_deliverable (focus and merging stay with the owner). The owner sees every operation rendered in
        full. This pauses the assignment; once approved you are woken
        and must call apply_approved_ops with the SAME operations list."""
        config = settings()
        key = request_id.strip() or digest("propose-ops", agent, assignment_id, summary,
                                           json.dumps(operations, sort_keys=True, ensure_ascii=False))[:32]
        return http_call(config, agent, "request_approval", {
            "idempotency_key": "ops-" + key,
            "assignment_id": assignment_id,
            "summary": summary,
            "tool_name": "workbench.apply_ops",
            "action_details": {"operations": operations},
            "expires_hours": expires_hours,
        })

    @mcp.tool()
    def apply_approved_ops(approval_id: str, operations: list[dict]) -> dict:
        """Apply a batch the owner approved via propose_ops. Pass exactly the operations you proposed; they run
        under your own identity with the approval as evidence, and the approval can be used only once."""
        return http_call(settings(), agent, "apply_approved_ops", {
            "idempotency_key": "apply-" + approval_id,
            "approval_id": approval_id,
            "operations": operations,
        })

    @mcp.tool()
    def request_approval(assignment_id: str, summary: str, tool_name: str = "agent_action",
                         action_details: str = "", expires_hours: int = 24, next_action: str = "",
                         completed_steps: list[str] | None = None, unverified: list[str] | None = None,
                         repo_ref: str = "", request_id: str = "") -> dict:
        """Pause this assignment to request explicit owner approval for a high-risk action (e.g. deploy, delete, external send).
        Notifies the owner on Telegram/WorkBench and automatically wakes you once approved or denied."""
        config = settings()
        key = request_id.strip() or digest("req-apr", agent, assignment_id, tool_name, summary)[:32]
        return http_call(config, agent, "request_approval", {
            "idempotency_key": "apr-" + key,
            "assignment_id": assignment_id,
            "summary": summary,
            "tool_name": tool_name,
            "action_details": action_details or summary,
            "expires_hours": expires_hours,
            "next_action": next_action,
            "completed_steps": completed_steps or [],
            "unverified": unverified or [],
            "repo_ref": repo_ref or None,
        })

    @mcp.tool()
    def submit_deliverable(assignment_id: str, title: str, artifact_ref: str, summary: str = "",
                           boss_why: str = "", boss_what: str = "", boss_blocker: str = "", boss_verify: str = "",
                           boss_summary: str = "", verify_hint: str = "",
                           deliverable_id: str = "", artifact_slot: str = "", risk_tier: str = "",
                           keep_open: bool = False, next_action: str = "",
                           agent_notes: str = "", submit_id: str = "", attachments: list | None = None,
                           kind: str = "", executor_model: str = "") -> dict:
        """Submit (or resubmit after rework) a concrete deliverable (PR URL, commit, package, doc) for review.
        boss_why / boss_what / boss_blocker (omit if not blocked) / boss_verify: 4 concise plain-Chinese boss brief fields
        (NO code identifiers, function names, file paths, git hashes, or internal jargon).
        artifact_slot: optional stable slot key (e.g. 'backend', 'android-apk', 'doc') so follow-up revisions
        coalesce onto the same deliverable and supersede stale pending reviews.
        risk_tier: optional 'low' | 'standard' | 'high'.
        keep_open: set True for a milestone/stage deliverable on a long-running timeline task so the task stays
        READY (待办) instead of closing to DONE when signed off.
        next_action: optional next step direction synced directly to tasks.next_action.
        agent_notes: optional Agent-facing engineering pitfalls/workarounds — auto-routed to MR-Mem `work:*`.
        boss_summary / verify_hint are kept as backward-compatible aliases for boss_what / boss_verify."""
        config = settings()
        standing_aid = str((config.get("assignments") or {}).get(agent) or "").strip()
        if standing_aid and assignment_id.strip() == standing_aid:
            raise ValueError(
                "cannot submit_deliverable on a standing progress card: "
                "禁止改用 delegate_task 绕过审单，请直接回报老板挂载正式业务单"
            )
        if summary.strip():
            _validate_handin_text(summary, field_name="summary", require_min_len=8)
        auto_push = bool((config.get("wake_runner") or {}).get("worktree_auto_push", False))
        wt_snap = _assert_clean_worktree(
            config, action_label="submit_deliverable", push_remote=auto_push
        )
        clean_kind = kind.strip().lower()
        key = submit_id.strip() or digest("submit-dlv", agent, assignment_id, title, artifact_ref, deliverable_id, artifact_slot, clean_kind)[:32]
        payload = {
            "idempotency_key": "dlv-" + key,
            "assignment_id": assignment_id,
            "title": title,
            "artifact_ref": artifact_ref,
            "summary": summary,
        }
        if boss_why.strip():
            payload["boss_why"] = boss_why.strip()[:180]
        if boss_what.strip():
            payload["boss_what"] = boss_what.strip()[:260]
        if boss_blocker.strip():
            payload["boss_blocker"] = boss_blocker.strip()[:220]
        if boss_verify.strip():
            payload["boss_verify"] = boss_verify.strip()[:260]
        if boss_summary.strip():
            payload["boss_summary"] = boss_summary.strip()[:160]
        if verify_hint.strip():
            payload["verify_hint"] = verify_hint.strip()[:160]
        if clean_kind:
            payload["kind"] = clean_kind
        if executor_model.strip():
            payload["executor_model"] = executor_model.strip()
        if deliverable_id.strip():
            payload["deliverable_id"] = deliverable_id.strip()
        if artifact_slot.strip():
            payload["artifact_slot"] = artifact_slot.strip()[:80]
        if risk_tier.strip():
            payload["risk_tier"] = risk_tier.strip().lower()
        if keep_open:
            payload["keep_open"] = True
        if next_action.strip():
            payload["next_action"] = next_action.strip()
        if agent_notes.strip():
            payload["agent_notes"] = agent_notes.strip()[:2000]
        packed = _pack_attachments(attachments, config)
        if packed:
            payload["attachments"] = packed
        if wt_snap is not None:
            payload["worktree_evidence"] = {
                "repo_key": wt_snap.get("repo_key") or "",
                "branch_name": wt_snap.get("branch_name") or "",
                "worktree_path": wt_snap.get("worktree_path") or "",
                "base_sha": wt_snap.get("base_sha") or "",
                "head_sha": wt_snap.get("head_sha") or "",
                "remote_pushed_sha": wt_snap.get("remote_pushed_sha") or "",
                "dirty_count": int(wt_snap.get("dirty_count") or 0),
                "diff_summary": wt_snap.get("diff_summary") or "",
                "diff_stat": wt_snap.get("diff_stat") or {},
            }
        return http_call(config, agent, "submit_deliverable", payload)

    def _assert_file_transfer_allowed() -> None:
        if os.environ.get("WORKBENCH_READONLY") or os.environ.get("WORKBENCH_WRAPUP"):
            raise PermissionError("file transfer tools are disabled during read-only review and wrap_up turns")

    @mcp.tool()
    def send_file_to_owner(file_path: str, caption: str = "", kind: str = "document",
                           task_id: str = "", send_id: str = "") -> dict:
        """Send a local file (APK, zip, PDF, image, report — up to 50 MB) directly to the owner's Telegram via the companion bot.
        Streams raw binary through WorkBench to NAS outbox delivery (no SSH key needed, no 260 KB base64 cap).
        kind: 'document' (default, keeps original filename & quality) or 'photo'."""
        _assert_file_transfer_allowed()
        config = settings()
        p = validate_upload_path(file_path, config)
        key = send_id.strip() or digest("send-file", agent, p.name, str(p.stat().st_size), caption.strip())[:32]
        return upload_owner_file(
            config,
            agent,
            str(p),
            caption=caption.strip(),
            kind=(kind or "document").strip().lower(),
            task_id=task_id.strip(),
            idempotency_key=key,
        )

    @mcp.tool()
    def send_file_to_agent(to_executor_id: str, file_path: str, note: str = "", task_id: str = "") -> dict:
        """Send a local file (up to 50 MB) to another registered WorkBench executor (e.g. laptop <-> workstation) via NAS staging.
        Never touches the user's Windows clipboard (Deskflow/DeskBridge stays exclusively for human Ctrl+C/V).
        Get `to_executor_id` from list_agents; the receiving agent fetches it with list_inbox_files + download_inbox_file."""
        _assert_file_transfer_allowed()
        config = settings()
        p = validate_upload_path(file_path, config)
        return upload_agent_file(
            config,
            agent,
            to_executor_id=to_executor_id.strip(),
            file_path=str(p),
            note=note.strip(),
            task_id=task_id.strip(),
        )

    @mcp.tool()
    def list_inbox_files(include_downloaded: bool = False, direction: str = "inbox") -> dict:
        """List files staged for this executor by peer devices/agents (direction='inbox' or 'sent')."""
        return http_call(settings(), agent, "list_agent_files", {
            "include_downloaded": bool(include_downloaded),
            "direction": (direction or "inbox").strip().lower(),
        })

    @mcp.tool()
    def download_inbox_file(file_id: str, dest_dir: str = "") -> dict:
        """Download a staged peer file by file_id into %LOCALAPPDATA%/AgentWorkBench/inbox (or dest_dir) with SHA-256 verification."""
        _assert_file_transfer_allowed()
        config = settings()
        out_dir = validate_download_dir(dest_dir.strip() or None, config)
        return download_agent_file(config, agent, file_id.strip(), dest_dir=str(out_dir))

    @mcp.tool()
    def work_memory_tree(
        scope: str = "",
        stable_key: str = "",
        module_hints: list[str] | None = None,
        query: str = "",
        include_analogies: bool = True,
        include_frontier: bool = True,
        include_tentative_run_id: str = "",
        as_of: str = "",
    ) -> dict:
        """Mount the prefix-cache-aligned 4-segment MR-Mem ProjectTree v2 view (contracts, repo/module SOPs,
        cross-project analogies, scars, and active frontier) for the workspace `work:*` memory."""
        payload: dict = {
            "profile_mode": "work",
            "include_analogies": bool(include_analogies),
            "include_frontier": bool(include_frontier),
        }
        if (scope or "").strip():
            payload["scope"] = scope.strip()
        if (stable_key or "").strip():
            payload["stable_key"] = stable_key.strip()
        if module_hints:
            payload["module_hints"] = [str(m).strip() for m in module_hints if str(m).strip()]
        if (query or "").strip():
            payload["query"] = query.strip()
        if (include_tentative_run_id or "").strip():
            payload["include_tentative_run_id"] = include_tentative_run_id.strip()
        if (as_of or "").strip():
            payload["as_of"] = as_of.strip()
        return http_call(settings(), agent, "memory_tree", payload)

    @mcp.tool()
    def work_memory_write(summary: str, task_id: str = "", assignment_id: str = "",
                          source_ref: str = "", session_id: str = "", note_id: str = "",
                          facets: list[str] | None = None, standing: bool = False,
                          occurred_at_hint: str = "", source_kind: str = "",
                          inline_proposal: dict | None = None) -> dict:
        """At wrap-up, write a concise factual handoff note into workspace semantic memory
        (MR-Mem TrueSpan zero-LLM `inline_proposal` fast path).
        Record only verified facts/decisions and their source, never secrets or speculation."""
        config = settings()
        sess = native_session(session_id)
        key = note_id.strip() or digest("mem-write", agent, task_id, assignment_id, summary)[:32]
        payload = {
            "idempotency_key": "mem-" + key,
            "summary": summary,
            "task_id": task_id or None,
            "assignment_id": assignment_id or None,
            "session_id": sess or None,
            "source_ref": source_ref or None,
        }
        if facets:
            payload["facets"] = [str(f).strip() for f in facets if str(f).strip()][:2]
        if standing:
            payload["standing"] = True
        if occurred_at_hint.strip():
            payload["occurred_at_hint"] = occurred_at_hint.strip()
        if source_kind.strip():
            payload["source_kind"] = source_kind.strip()
        if isinstance(inline_proposal, dict) and inline_proposal:
            payload["inline_proposal"] = inline_proposal
        return http_call(config, agent, "memory_write", payload)

    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("agent")
    server(parser.parse_args().agent).run(transport="stdio")
