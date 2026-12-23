"""Interactive executor session ops: resume, handoff, delegate, promote, merge, close."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from .errors import Forbidden, InvalidOperation, NotFound, VersionConflict
from .memory_bridge import _GLOBAL_SB_ID_RE


def _latest_task_sb_id(conn, *, workspace_id: str, task_id: str) -> str | None:
    rows = conn.execute(
        """SELECT sb_global_id FROM task_memory_links
           WHERE workspace_id=? AND task_id=?
           ORDER BY created_at DESC, seq_in_entry DESC, rowid DESC LIMIT 16""",
        (workspace_id, task_id),
    ).fetchall()
    for r in rows:
        cand = str(r["sb_global_id"] or "").strip().upper()
        if _GLOBAL_SB_ID_RE.match(cand):
            return cand
    return None


class ExecutorSessionBatchMixin:
    """Cohesive `_Batch` mixin for executor session lifecycle and controlled task merging."""

    def _validate_resume_preconditions(self, task_id: str, hbs: dict) -> tuple[Any, Any, Any]:
        from .executors import EXECUTOR_WAKE_ORIGINS, _is_review_only_executor

        actor_hb = hbs.get(self.actor.principal_id) or {}
        if _is_review_only_executor(self.actor.principal_id, actor_hb):
            raise Forbidden("只读审核执行器不可接手开发任务")
        task = self.task({"task_id": task_id}, check_version=False)
        if self._is_standing_card(task_id):
            raise InvalidOperation(
                "设备常驻开发进度卡无需主动接手，请直接向对应独立业务单操作", field="task_id"
            )
        origin_marks = ",".join("?" * len(EXECUTOR_WAKE_ORIGINS))
        if task["state"] != "READY":
            if task["state"] == "WAITING":
                latest_wake_chk = self.c.execute(
                    f"""SELECT status FROM wake_events
                        WHERE workspace_id=? AND task_id=? AND origin IN ({origin_marks})
                        ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
                    (self.ws, task_id, *EXECUTOR_WAKE_ORIGINS),
                ).fetchone()
                pending_acc_chk = self.c.execute(
                    """SELECT 1 FROM deliverables
                       WHERE workspace_id=? AND task_id=?
                         AND status IN ('SUBMITTED', 'ACKNOWLEDGED') LIMIT 1""",
                    (self.ws, task_id),
                ).fetchone()
                if (
                    pending_acc_chk is not None
                    and latest_wake_chk is not None
                    and latest_wake_chk["status"] == "completed"
                ):
                    raise InvalidOperation(
                        "该任务已提交交付物待老板验收，如需返工请由老板退回或重新派单",
                        field="task_id",
                    )
            raise InvalidOperation(
                f"仅支持接手 READY 状态的任务（当前状态：{task['state']}）", field="task_id"
            )

        resp = self.c.execute(
            "SELECT * FROM task_responsibilities "
            "WHERE workspace_id=? AND task_id=? AND status IN ('active','paused')",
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
               WHERE workspace_id=? AND task_id=?
                 AND status IN ('SUBMITTED', 'ACKNOWLEDGED') LIMIT 1""",
            (self.ws, task_id),
        ).fetchone()
        if (
            pending_acceptance is not None
            and latest_wake is not None
            and latest_wake["status"] == "completed"
        ):
            raise InvalidOperation(
                "该任务已提交交付物待老板验收，如需返工请由老板退回或重新派单", field="task_id"
            )
        return task, resp, latest_wake

    def _resolve_resume_takeover_and_guards(
        self, task_id: str, resp, latest_wake, hbs: dict, reason: str
    ) -> tuple[str, bool, bool, bool]:
        from .executors import POOL_DEV, _previous_task_executor, is_pool_id

        assigned = resp["current_executor_id"]
        prev_exec = _previous_task_executor(self.c, self.ws, task_id)
        needs_owner_notice = False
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
                raise InvalidOperation(
                    "跨设备接手他机任务必须提供明确理由（reason，至少 4 字）", field="reason"
                )
            takeover_mode = "cross_device_fallback"
            cross_device = True
            needs_owner_notice = True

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
                    "接手已触发自 Loop 熔断（loop_halted）的任务必须提供明确原因"
                    "（reason，至少 4 字）",
                    field="reason",
                )
            since_halt = self.c.execute(
                """SELECT COUNT(*) FROM task_events
                   WHERE workspace_id=? AND task_id=? AND kind='executor_resumed' AND rowid > ?""",
                (self.ws, task_id, int(latest_halt["rowid"])),
            ).fetchone()[0]
            if since_halt >= 1:
                raise Forbidden(
                    "该任务在自 Loop 熔断后已允许交互接手过 1 次，"
                    "继续执行需老板在工作台或 Telegram 显式解锁重派"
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
        return takeover_mode, cross_device, needs_owner_notice, resumed_after_loop_halt

    def op_executor_resume(self, op: dict, evidence: str) -> dict:
        """Scoped interactive takeover for an eligible READY task without an active wake."""
        from .executors import EXECUTOR_WAKE_ORIGINS, build_dev_resume_payload, heartbeats_map

        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        hbs = heartbeats_map(self.c, self.ws, self.now)
        task_id = self.text(op.get("task_id"), "task_id", required=True)
        task, resp, latest_wake = self._validate_resume_preconditions(task_id, hbs)
        reason = self.text(op.get("reason"), "reason")
        assigned = resp["current_executor_id"]
        takeover_mode, cross_device, needs_owner_notice, resumed_after_loop_halt = (
            self._resolve_resume_takeover_and_guards(task_id, resp, latest_wake, hbs, reason)
        )
        raw_lease = op.get("lease_seconds")
        lease_sec = max(300, min(14400, int(raw_lease))) if type(raw_lease) is int else 7200
        lease_until = (
            datetime.fromisoformat(self.now[:-1]) + timedelta(seconds=lease_sec)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        origin_marks = ",".join("?" * len(EXECUTOR_WAKE_ORIGINS))
        self.c.execute(
            f"""UPDATE wake_events SET status='failed', lease_until=NULL, updated_at=?
                WHERE workspace_id=? AND task_id=? AND origin IN ({origin_marks})
                  AND status='unknown'""",
            (self.now, self.ws, task_id, *EXECUTOR_WAKE_ORIGINS),
        )
        eff_reason = reason or (
            "跨设备接手离线/失败任务"
            if takeover_mode == "cross_device_fallback"
            else (
                "认领公共池待办任务" if takeover_mode == "pool" else "交互式接手本机待办/失败任务"
            )
        )
        resp_version = int(resp["version"])
        if assigned != self.actor.principal_id or resp["status"] != "active":
            resp_version += 1
            self.c.execute(
                """UPDATE task_responsibilities
                   SET current_executor_id=?, status='active', version=?,
                       updated_by_principal_id=?, updated_at=?
                   WHERE workspace_id=? AND task_id=?""",
                (
                    self.actor.principal_id,
                    resp_version,
                    self.actor.principal_id,
                    self.now,
                    self.ws,
                    task_id,
                ),
            )
            profile = self.profile_row(resp["profile_id"]) if resp["profile_id"] else None
            ev_t = "delegated" if assigned != self.actor.principal_id else "agent_resumed"
            self._responsibility_event(
                task_id,
                ev_t,
                {"reason": eff_reason, "source_ref": latest_wake["id"] if latest_wake else task_id},
                resp,
                self.actor.principal_id,
                resp["autonomy_level"],
                profile,
            )

        wake_id = self.new_id("wake")
        run_ref = f"executor:{self.actor.principal_id}:{resp_version}"
        wake_kind = (
            "agent_handoff" if assigned != self.actor.principal_id else "responsibility_changed"
        )
        event_id = self.event(
            task_id,
            "executor_resumed",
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
        self.c.execute(
            """INSERT INTO wake_events(
                 id, workspace_id, task_id, origin, origin_event_id, kind, source_ref,
                 status, attempts, lease_until, host_run_ref, cross_device_handoff,
                 created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,'leased',1,?,?,?,?,?)""",
            (
                wake_id,
                self.ws,
                task_id,
                "workbench.resume",
                f"interactive-resume:{task_id}:{event_id}",
                wake_kind,
                f"workdesk://assignment/{task_id}",
                lease_until,
                run_ref,
                1 if cross_device else 0,
                self.now,
                self.now,
            ),
        )
        self.c.execute(
            "UPDATE tasks SET state='DOING' WHERE workspace_id=? AND id=?", (self.ws, task_id)
        )
        self.event(
            task_id,
            "state_changed",
            {"reason": f"交互式执行器主动接手任务（{eff_reason}）", "source_ref": wake_id},
            evidence,
            before={"state": "READY"},
            after={"state": "DOING"},
        )
        if needs_owner_notice:
            self._notify_owner_on_resume(
                task_id,
                task["title"],
                assigned,
                takeover_mode,
                resumed_after_loop_halt,
                eff_reason,
                wake_id,
            )
        proj_row = (
            self.c.execute(
                "SELECT title FROM projects WHERE workspace_id=? AND id=?",
                (self.ws, task["project_id"]),
            ).fetchone()
            if task["project_id"]
            else None
        )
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

    def _notify_owner_on_resume(
        self,
        task_id: str,
        title: str,
        assigned: str,
        takeover_mode: str,
        resumed_after_loop_halt: bool,
        eff_reason: str,
        wake_id: str,
    ) -> None:
        prow_new = self.c.execute(
            "SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)
        ).fetchone()
        prow_old = self.c.execute(
            "SELECT display_name FROM principals WHERE id=?", (assigned,)
        ).fetchone()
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
            f"任务：{title}（{task_id}）",
            f"接手执行器：{new_name}",
        ]
        if assigned != self.actor.principal_id:
            notice_lines.append(f"原归属：{old_name}")
        notice_lines.append(f"理由：{eff_reason}")
        if resumed_after_loop_halt:
            notice_lines.append("说明：未重置熔断计数，本轮若仍未结单将需您亲自在工作台解锁重派。")
        self._enqueue_owner_notice(
            task_id,
            "\n".join(notice_lines),
            dedupe_key=f"exec-resume:{wake_id}",
            kind="executor_resumed",
        )

    def op_executor_handoff(self, op: dict, evidence: str) -> dict:
        from .executors import assignment

        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        standing = self.c.execute(
            "SELECT 1 FROM coding_device_clients WHERE workspace_id=? AND card_id=?",
            (self.ws, job["task_id"]),
        ).fetchone()
        t_row = self.c.execute(
            "SELECT title FROM tasks WHERE workspace_id=? AND id=?", (self.ws, job["task_id"])
        ).fetchone()
        if standing or (t_row and str(t_row["title"]).endswith(" 开发进度")):
            raise InvalidOperation(
                "cannot hand off a standing progress card; use delegate to assign a peer task"
            )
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
        cur_state = self.c.execute(
            "SELECT state FROM tasks WHERE workspace_id=? AND id=?", (self.ws, job["task_id"])
        ).fetchone()
        if cur_state and cur_state["state"] == "DOING":
            self.c.execute(
                "UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                (self.ws, job["task_id"]),
            )
            self.event(
                job["task_id"],
                "state_changed",
                {"reason": "交接给下一位执行人等待认领", "source_ref": job["id"]},
                evidence,
                before={"state": "DOING"},
                after={"state": "READY"},
            )
        self.c.execute(
            "UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
            (
                self.text(op.get("next_action"), "next_action", required=True),
                self.ws,
                job["task_id"],
            ),
        )
        self.c.execute(
            "UPDATE wake_events SET status='completed', lease_until=NULL, updated_at=? "
            "WHERE workspace_id=? AND id=?",
            (self.now, self.ws, job["id"]),
        )
        return {
            "task_id": job["task_id"],
            "assignment_id": res["wake_event_id"],
            "from_executor_id": self.actor.principal_id,
            "to_executor_id": res["to_executor_id"],
            "event_id": res["event_id"],
            "executor_id": self.actor.principal_id,
        }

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
            raise InvalidOperation(
                "cannot delegate a blocking child subtask to yourself (would deadlock)"
            )
        parent_task_id = None
        parent_job = None
        project_id = op.get("project_id")
        if op.get("parent_assignment_id"):
            parent_job = assignment(
                self.c, self.actor, op.get("parent_assignment_id"), now=self.now
            )
            parent_task_id = parent_job["task_id"]
            if not project_id:
                prow = self.c.execute(
                    "SELECT project_id FROM tasks WHERE workspace_id=? AND id=?",
                    (self.ws, parent_task_id),
                ).fetchone()
                if prow:
                    project_id = prow["project_id"]
        owner_id = self.workspace_row()["owner_id"]
        title = self.text(op.get("title"), "title", required=True)
        goal = self.text(op.get("goal"), "goal")
        next_action = self.text(op.get("next_action"), "next_action", required=True)
        prefix = (
            f"[由 {self.actor.principal_id} 从任务 {parent_task_id} 派发]"
            if parent_task_id
            else f"[由 {self.actor.principal_id} 派发]"
        )
        goal = f"{prefix}\n{goal}".strip() if goal else prefix
        create_res = self.op_create_task(
            {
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
            },
            evidence,
        )
        task_id = create_res["task_id"]
        profile = self.c.execute(
            "SELECT * FROM delegation_profiles "
            "WHERE workspace_id=? AND work_class=? AND status='active'",
            (self.ws, REPORT_WORK_CLASS),
        ).fetchone()
        if profile is None:
            raise InvalidOperation("no active delegation profile for agent delegation")
        self._insert_agent_responsibility(task_id, target, profile)
        self.c.execute(
            """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,
                 to_actor_id,to_autonomy_level,profile_id,profile_version,actor_id,reason,
                 occurred_at,recorded_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                self.new_id("resp"),
                self.ws,
                task_id,
                "delegated",
                self.actor.principal_id,
                target,
                "agent_supervised",
                profile["id"],
                profile["version"],
                self.actor.principal_id,
                op.get("reason") or f"Agent 互派给 {target}",
                self.now,
                self.now,
            ),
        )
        self.op_save_checkpoint(
            {
                "task_id": task_id,
                "next_action": next_action,
                "completed_steps": op.get("completed_steps") or [],
                "unverified": op.get("unverified") or [],
                "blockers": op.get("blockers") or [],
                "artifact_refs": op.get("artifact_refs") or [],
                "repo_ref": op.get("repo_ref"),
                "source_ref": f"agent-delegate:{self.actor.principal_id}",
            },
            evidence,
        )
        event_id = self.event(
            task_id,
            "handoff",
            {
                "reason": op.get("reason") or f"由 {self.actor.principal_id} 派发给 {target}",
                "source_ref": f"agent-delegate:{self.actor.principal_id}",
            },
            evidence,
            after={
                "from": self.actor.principal_id,
                "to": target,
                "parent_task_id": parent_task_id,
            },
        )
        wake_id = self._notify_executor(task_id, event_id, "agent_handoff")
        result = {
            "task_id": task_id,
            "assignment_id": wake_id,
            "from_executor_id": self.actor.principal_id,
            "to_executor_id": target,
            "event_id": event_id,
            "executor_id": self.actor.principal_id,
        }
        if parent_task_id and parent_job is not None and not self._is_standing_card(parent_task_id):
            result.update(self._wait_on_delegate(parent_job, task_id, target, title, evidence))
        return result

    def _insert_agent_responsibility(self, task_id: str, executor_id: str, profile) -> None:
        self.c.execute(
            """INSERT INTO task_responsibilities(workspace_id,task_id,current_executor_id,
                 profile_id,work_class,autonomy_level,effective_allowed_actions_json,
                 effective_reversible_actions_json,effective_review_actions_json,
                 effective_approval_conditions_json,profile_version,
                 updated_by_principal_id,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                self.ws,
                task_id,
                executor_id,
                profile["id"],
                profile["work_class"],
                "agent_supervised",
                profile["allowed_actions_json"],
                profile["reversible_actions_json"],
                profile["review_actions_json"],
                profile["mandatory_approval_conditions_json"],
                profile["version"],
                self.actor.principal_id,
                self.now,
            ),
        )

    def _attach_session_to_task(
        self,
        attach_task_id: str,
        title: str,
        session_id: str,
        reason: str,
        src_ref: str,
        evidence: str,
    ) -> tuple[str, str]:
        from .executors import REPORT_WORK_CLASS, is_pool_id

        if self._is_standing_card(attach_task_id):
            raise InvalidOperation(
                "cannot attach session onto a standing progress card", field="attach_task_id"
            )
        target_row = self.c.execute(
            "SELECT id, title, state, project_id FROM tasks WHERE workspace_id=? AND id=?",
            (self.ws, attach_task_id),
        ).fetchone()
        if target_row is None:
            raise NotFound("attach_task_id not found")
        if target_row["state"] in ("DONE", "CANCELLED"):
            raise InvalidOperation(
                "cannot attach onto a DONE or CANCELLED task", field="attach_task_id"
            )
        task_id = target_row["id"]
        eff_title = title or target_row["title"]
        resp_row = self.c.execute(
            "SELECT current_executor_id, version, status FROM task_responsibilities "
            "WHERE workspace_id=? AND task_id=?",
            (self.ws, task_id),
        ).fetchone()
        if resp_row is None:
            profile = self.c.execute(
                "SELECT * FROM delegation_profiles "
                "WHERE workspace_id=? AND work_class=? AND status='active'",
                (self.ws, REPORT_WORK_CLASS),
            ).fetchone() or self.c.execute(
                "SELECT * FROM delegation_profiles WHERE workspace_id=? AND status='active' "
                "ORDER BY rowid LIMIT 1",
                (self.ws,),
            ).fetchone()
            if profile is not None:
                self._insert_agent_responsibility(task_id, self.actor.principal_id, profile)
        elif resp_row["status"] != "active":
            can_claim = (
                resp_row["current_executor_id"] == self.actor.principal_id
                or is_pool_id(resp_row["current_executor_id"])
                or resp_row["status"] == "revoked"
            )
            if not can_claim:
                raise Forbidden(
                    f"目标任务当前归属 {resp_row['current_executor_id']}，"
                    "如需接手请先调用 resume_my_task 或请对方 handoff"
                )
            self.c.execute(
                """UPDATE task_responsibilities
                   SET current_executor_id=?, status='active', version=version+1,
                       updated_by_principal_id=?, updated_at=?
                   WHERE workspace_id=? AND task_id=?""",
                (self.actor.principal_id, self.actor.principal_id, self.now, self.ws, task_id),
            )
        elif resp_row["current_executor_id"] != self.actor.principal_id:
            if not is_pool_id(resp_row["current_executor_id"]):
                raise Forbidden(
                    f"目标任务当前归属 {resp_row['current_executor_id']}，"
                    "如需接手请先调用 resume_my_task 或请对方 handoff"
                )
            self.c.execute(
                """UPDATE task_responsibilities
                   SET current_executor_id=?, version=version+1,
                       updated_by_principal_id=?, updated_at=?
                   WHERE workspace_id=? AND task_id=? AND status='active'""",
                (self.actor.principal_id, self.actor.principal_id, self.now, self.ws, task_id),
            )
        if target_row["state"] in ("INBOX", "READY", "WAITING"):
            self.c.execute(
                "UPDATE tasks SET state='DOING', version=version+1, updated_at=? "
                "WHERE workspace_id=? AND id=?",
                (self.now, self.ws, task_id),
            )
        tag = session_id[:12] if session_id else "interactive"
        self.event(
            task_id,
            "session_attached",
            {"reason": reason or f"交互会话挂靠已有业务单（{tag}）", "source_ref": src_ref},
            evidence,
            after={
                "executor_id": self.actor.principal_id,
                "session_id": session_id,
                "attached": True,
            },
        )
        return task_id, eff_title

    def _create_promoted_task(
        self,
        op: dict,
        *,
        title: str,
        goal: str,
        session_id: str,
        reason: str,
        project_id: str | None,
        priority: int,
        src_ref: str,
        one_hour_ago: str,
        evidence: str,
    ) -> str:
        from .executors import REPORT_WORK_CLASS

        recent_n = self.c.execute(
            """SELECT COUNT(DISTINCT task_id) FROM task_events
               WHERE workspace_id=? AND actor_id=? AND kind IN ('created','session_promoted')
                 AND source_ref LIKE ? AND recorded_at>=?""",
            (
                self.ws,
                self.actor.principal_id,
                f"session-promote:{self.actor.principal_id}:%",
                one_hour_ago,
            ),
        ).fetchone()[0]
        if int(recent_n or 0) >= 12:
            raise InvalidOperation(
                "会话自动升格建单已达每小时上限（12单），请稍后再试或复用已有业务单"
            )
        owner_id = self.workspace_row()["owner_id"]
        head_tag = f"[由 {self.actor.principal_id} 交互会话升格建单]"
        full_goal = f"{head_tag}\n{goal}".strip() if goal else head_tag
        sid_tag = session_id[:12] if session_id else ""
        create_res = self.op_create_task(
            {
                "title": title,
                "goal": full_goal,
                "next_action": (
                    self.text(op.get("next_action"), "next_action")
                    or reason
                    or "完成交付物整理并提交审单"
                ),
                "state": "DOING",
                "priority": priority,
                "step_kind": "deliverable",
                "project_id": project_id,
                "assignee_id": owner_id,
                "reason": reason or f"由交互会话 {sid_tag} 自动升格为正式业务单",
                "source_ref": src_ref,
            },
            evidence,
        )
        task_id = create_res["task_id"]
        profile = self.c.execute(
            "SELECT * FROM delegation_profiles "
            "WHERE workspace_id=? AND work_class=? AND status='active'",
            (self.ws, REPORT_WORK_CLASS),
        ).fetchone() or self.c.execute(
            "SELECT * FROM delegation_profiles WHERE workspace_id=? AND status='active' "
            "ORDER BY rowid LIMIT 1",
            (self.ws,),
        ).fetchone()
        if profile is None:
            raise InvalidOperation("no active delegation profile for session promotion")
        self._insert_agent_responsibility(task_id, self.actor.principal_id, profile)
        self.c.execute(
            """INSERT INTO responsibility_events(id,workspace_id,task_id,event_type,from_actor_id,
                 to_actor_id,to_autonomy_level,profile_id,profile_version,actor_id,reason,
                 occurred_at,recorded_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                self.new_id("resp"),
                self.ws,
                task_id,
                "delegated",
                self.actor.principal_id,
                self.actor.principal_id,
                "agent_supervised",
                profile["id"],
                profile["version"],
                self.actor.principal_id,
                reason or "交互会话升格并自认领",
                self.now,
                self.now,
            ),
        )
        return task_id

    def _link_promoted_children(
        self, task_id: str, title: str, child_ids: list[str], src_ref: str, evidence: str
    ) -> list[dict[str, str]]:
        linked: list[dict[str, str]] = []
        for cid in child_ids:
            if cid == task_id or self._is_standing_card(cid):
                continue
            crow = self.c.execute(
                "SELECT id, title, state FROM tasks WHERE workspace_id=? AND id=?", (self.ws, cid)
            ).fetchone()
            if crow is None:
                continue
            already_dep = self.c.execute(
                "SELECT id FROM dependencies "
                "WHERE workspace_id=? AND task_id=? AND related_task_id=?",
                (self.ws, task_id, cid),
            ).fetchone()
            if already_dep is None:
                dep_id = self.new_id("dep")
                dep_status = "resolved" if crow["state"] == "DONE" else "open"
                self.c.execute(
                    """INSERT INTO dependencies(id,workspace_id,task_id,kind,awaited_outcome,
                         responsible_principal_id,related_task_id,status,resolved_source_ref,
                         created_at,resolved_at)
                       VALUES(?,?,?,'prerequisite_task',?,?,?,?,?,?,?)""",
                    (
                        dep_id,
                        self.ws,
                        task_id,
                        f"关联子单：{crow['title']}",
                        self.actor.principal_id,
                        cid,
                        dep_status,
                        src_ref if dep_status == "resolved" else None,
                        self.now,
                        self.now if dep_status == "resolved" else None,
                    ),
                )
                self.event(
                    task_id,
                    "subtask_linked",
                    {
                        "reason": f"将子单/实测单《{crow['title']}》纳入本单时间线",
                        "source_ref": src_ref,
                    },
                    evidence,
                    after={
                        "child_task_id": cid,
                        "child_title": crow["title"],
                        "child_state": crow["state"],
                        "dependency_id": dep_id,
                    },
                )
                self.event(
                    cid,
                    "linked_to_parent",
                    {
                        "reason": f"作为子单纳入主线任务《{title}》({task_id})",
                        "source_ref": src_ref,
                    },
                    evidence,
                    after={"parent_task_id": task_id, "parent_title": title},
                )
            linked.append({"task_id": cid, "title": crow["title"], "state": crow["state"]})
        return linked

    def op_executor_promote_session(self, op: dict, evidence: str) -> dict:
        """Promote an active interactive desktop session into a standalone business task."""
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        attach_task_id = self.text(op.get("attach_task_id"), "attach_task_id").strip()
        title = self.text(op.get("title"), "title", required=not bool(attach_task_id)).strip()[:300]
        if not attach_task_id and len(title) < 3:
            raise InvalidOperation("title must be at least 3 characters", field="title")
        if title.endswith(" 开发进度"):
            raise InvalidOperation(
                "promoted business task title must not end with ' 开发进度'", field="title"
            )
        goal = self.text(op.get("goal"), "goal").strip()[:1200]
        session_id = self.text(op.get("session_id"), "session_id").strip()[:120]
        reason = self.text(op.get("reason"), "reason").strip()[:400]
        project_id = self.text(op.get("project_id"), "project_id").strip() or None
        priority = max(0, min(4, int(op.get("priority", 2))))
        lease_seconds = max(300, min(86400, int(op.get("lease_seconds", 7200))))
        raw_children = op.get("child_task_ids") or []
        if not isinstance(raw_children, list):
            raise InvalidOperation(
                "child_task_ids must be a list of task IDs", field="child_task_ids"
            )
        child_ids = [str(x).strip() for x in raw_children if str(x).strip()][:10]

        now_dt = (
            datetime.fromisoformat(self.now[:-1] + "+00:00")
            if self.now.endswith("Z")
            else datetime.fromisoformat(self.now)
        )
        lease_until = (
            (now_dt + timedelta(seconds=lease_seconds))
            .astimezone(UTC)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        one_hour_ago = (
            (now_dt - timedelta(hours=1)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        src_ref = (
            f"session-promote:{self.actor.principal_id}:{session_id}"
            if session_id
            else f"session-promote:{self.actor.principal_id}:{self.new_id('sp')}"
        )

        reused, attached, task_id = False, False, ""
        if attach_task_id:
            task_id, title = self._attach_session_to_task(
                attach_task_id, title, session_id, reason, src_ref, evidence
            )
            reused, attached = True, True
        if not task_id and session_id:
            prev = self.c.execute(
                """SELECT t.id FROM task_events e
                   JOIN tasks t ON t.workspace_id=e.workspace_id AND t.id=e.task_id
                   WHERE e.workspace_id=? AND e.actor_id=?
                     AND e.kind IN ('created','session_promoted') AND e.source_ref=?
                     AND t.state <> 'CANCELLED'
                   ORDER BY e.recorded_at DESC LIMIT 1""",
                (self.ws, self.actor.principal_id, src_ref),
            ).fetchone()
            if prev is not None:
                task_id, reused = prev["id"], True
        if not reused:
            task_id = self._create_promoted_task(
                op,
                title=title,
                goal=goal,
                session_id=session_id,
                reason=reason,
                project_id=project_id,
                priority=priority,
                src_ref=src_ref,
                one_hour_ago=one_hour_ago,
                evidence=evidence,
            )

        existing_wake = self.c.execute(
            """SELECT id FROM wake_events
               WHERE workspace_id=? AND task_id=? AND status='leased'
                 AND origin IN (
                     'workbench.assignment','workbench.handoff',
                     'workbench.resume','workbench.rework','workbench.continue'
                 )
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
                "SELECT version FROM task_responsibilities "
                "WHERE workspace_id=? AND task_id=? AND status='active'",
                (self.ws, task_id),
            ).fetchone()
            resp_ver = int(rrow["version"]) if rrow else 1
            wake_id = self.new_id("wake")
            ev_id = self.event(
                task_id,
                "session_promoted",
                {"reason": reason or "交互会话升格为正式业务单并签发认领", "source_ref": src_ref},
                evidence,
                after={
                    "executor_id": self.actor.principal_id,
                    "session_id": session_id,
                    "reused": reused,
                },
            )
            self.c.execute(
                """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,
                     source_ref,status,host_run_ref,lease_until,created_at,updated_at)
                   VALUES(?,?,?,'workbench.assignment',?,'responsibility_changed',?,'leased',?,?,?,?)""",
                (
                    wake_id,
                    self.ws,
                    task_id,
                    ev_id,
                    src_ref,
                    f"executor:{self.actor.principal_id}:{resp_ver}",
                    lease_until,
                    self.now,
                    self.now,
                ),
            )

        linked_children = self._link_promoted_children(task_id, title, child_ids, src_ref, evidence)
        similar_active: list[dict[str, str]] = []
        if not attached:
            sim_rows = self.c.execute(
                """SELECT id, title, state, project_id FROM tasks
                   WHERE workspace_id=? AND id<>? AND state NOT IN ('DONE','CANCELLED')
                     AND title NOT LIKE '% 开发进度' AND (? IS NULL OR project_id=?)
                   ORDER BY updated_at DESC LIMIT 30""",
                (self.ws, task_id, project_id, project_id),
            ).fetchall()
            tokens = {
                t
                for t in re.split(r"[\s/_,，。、：:()（）\-]+", title.lower())
                if len(t) >= 2
            }
            for sr in sim_rows:
                st_low = (sr["title"] or "").lower()
                if (project_id and sr["project_id"] == project_id) or (
                    tokens and any(tok in st_low for tok in tokens)
                ):
                    similar_active.append(
                        {"task_id": sr["id"], "title": sr["title"], "state": sr["state"]}
                    )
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

    def _validate_executor_merge_tasks(self, source_id: str, target_id: str) -> tuple[Any, Any]:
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
            raise InvalidOperation(
                "source task is already closed/cancelled", field="source_task_id"
            )
        if target["state"] in ("DONE", "CANCELLED"):
            raise InvalidOperation(
                "target task is already closed/cancelled; cannot merge into it",
                field="target_task_id",
            )
        if (
            source["project_id"]
            and target["project_id"]
            and source["project_id"] != target["project_id"]
        ):
            raise Forbidden(
                "跨项目合单需由老板或秘书体检确认，执行 Agent 仅可合并同项目或未归类草稿单"
            )
        resp = self.c.execute(
            "SELECT current_executor_id FROM task_responsibilities "
            "WHERE workspace_id=? AND task_id=? AND status='active'",
            (self.ws, source_id),
        ).fetchone()
        if resp is not None:
            if resp["current_executor_id"] != self.actor.principal_id:
                raise Forbidden(
                    f"源任务归属 {resp['current_executor_id']}，"
                    "执行 Agent 仅可合流自己名下未签收单；跨执行器合单请走提案或交秘书体检"
                )
        else:
            created_by = self.c.execute(
                """SELECT actor_id FROM task_events
                   WHERE workspace_id=? AND task_id=? AND kind IN ('created','session_promoted')
                   ORDER BY recorded_at ASC LIMIT 1""",
                (self.ws, source_id),
            ).fetchone()
            if created_by is None or created_by["actor_id"] != self.actor.principal_id:
                raise Forbidden("源任务不是你名下的单，无法直接合流，请走合单提案或交秘书体检")
        accepted_cnt = self.c.execute(
            "SELECT COUNT(*) FROM deliverables "
            "WHERE workspace_id=? AND task_id=? AND status='ACCEPTED'",
            (self.ws, source_id),
        ).fetchone()[0]
        if int(accepted_cnt or 0) > 0:
            raise Forbidden(
                "源任务包含老板已签收交付物，禁止执行 Agent 直接合并，请交老板或秘书体检处理"
            )
        return source, target

    def _relocate_merge_deliverables(
        self, source_id: str, target_id: str
    ) -> tuple[int, list[dict[str, Any]]]:
        src_dlvs = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND task_id=? ORDER BY updated_at ASC",
            (self.ws, source_id),
        ).fetchall()
        moved_cnt = 0
        coalesced: list[dict[str, Any]] = []
        for sd in src_dlvs:
            if sd["status"] == "REJECTED":
                continue
            tgt_match = None
            if sd["artifact_slot"]:
                tgt_match = self.c.execute(
                    """SELECT * FROM deliverables
                       WHERE workspace_id=? AND task_id=? AND artifact_slot=?
                         AND status NOT IN ('ACCEPTED','REJECTED')
                       ORDER BY updated_at DESC LIMIT 1""",
                    (self.ws, target_id, sd["artifact_slot"]),
                ).fetchone()
            if tgt_match is None:
                tgt_match = self.c.execute(
                    """SELECT * FROM deliverables
                       WHERE workspace_id=? AND task_id=? AND title=? AND kind=?
                         AND status NOT IN ('ACCEPTED','REJECTED')
                       ORDER BY updated_at DESC LIMIT 1""",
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
                    (
                        sd["artifact_ref"],
                        new_rev,
                        sd["boss_why"] or "",
                        sd["boss_what"] or "",
                        sd["boss_blocker"] or "",
                        sd["boss_verify"] or "",
                        sd["boss_summary"] or "",
                        sd["verify_hint"] or "",
                        self.now,
                        self.now,
                        self.ws,
                        tgt_match["id"],
                    ),
                )
                self._supersede_deliverable_reviews(
                    deliverable_id=tgt_match["id"], reset_status=False
                )
                self._supersede_deliverable_reviews(deliverable_id=sd["id"], reset_status=False)
                self.c.execute(
                    """UPDATE deliverables SET status='REJECTED', acceptance_source_ref=?,
                         version=version+1, updated_at=? WHERE workspace_id=? AND id=?""",
                    (f"coalesced_into:{tgt_match['id']}:v{new_rev}", self.now, self.ws, sd["id"]),
                )
                coalesced.append(
                    {
                        "from_deliverable_id": sd["id"],
                        "into_deliverable_id": tgt_match["id"],
                        "new_revision": new_rev,
                        "artifact_slot": tgt_match["artifact_slot"] or sd["artifact_slot"],
                        "title": tgt_match["title"],
                        "artifact_ref": sd["artifact_ref"],
                        "summary": (
                            sd["boss_what"]
                            or sd["boss_summary"]
                            or tgt_match["boss_what"]
                            or tgt_match["boss_summary"]
                            or ""
                        ),
                    }
                )
            else:
                self.c.execute(
                    "UPDATE deliverables SET task_id=?, updated_at=? WHERE workspace_id=? AND id=?",
                    (target_id, self.now, self.ws, sd["id"]),
                )
                moved_cnt += 1
        return moved_cnt, coalesced

    def op_executor_merge_tasks(self, op: dict, evidence: str) -> dict:
        """Controlled self-owned duplicate/draft task merge by an executor."""
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        source_id = self.text(
            op.get("source_task_id") or op.get("task_id"), "source_task_id", required=True
        ).strip()
        target_id = self.text(op.get("target_task_id"), "target_task_id", required=True).strip()
        source, target = self._validate_executor_merge_tasks(source_id, target_id)
        reason = (
            self.text(op.get("reason"), "reason").strip()[:400]
            or f"同项目/同主题重复单合流至《{target['title']}》"
        )
        moved_dlv_count, coalesced_deliverables = self._relocate_merge_deliverables(
            source_id, target_id
        )
        moved: dict[str, int] = {
            "deliverables": moved_dlv_count,
            "coalesced_deliverables": len(coalesced_deliverables),
            "checkpoints": self.c.execute(
                "UPDATE work_checkpoints SET task_id=? WHERE workspace_id=? AND task_id=?",
                (target_id, self.ws, source_id),
            ).rowcount,
            "commitments": self.c.execute(
                "UPDATE commitments SET task_id=?, updated_at=? WHERE workspace_id=? AND task_id=?",
                (target_id, self.now, self.ws, source_id),
            ).rowcount,
            "reminders": self.c.execute(
                "UPDATE reminders SET task_id=?, updated_at=? "
                "WHERE workspace_id=? AND task_id=? AND status='scheduled'",
                (target_id, self.now, self.ws, source_id),
            ).rowcount,
            "dependencies": self.c.execute(
                """UPDATE dependencies SET task_id=? WHERE workspace_id=? AND task_id=?
                     AND COALESCE(related_task_id,'')<>?""",
                (target_id, self.ws, source_id, target_id),
            ).rowcount,
        }
        src_tail_sb = _latest_task_sb_id(self.c, workspace_id=self.ws, task_id=source_id)
        tgt_tail_sb = _latest_task_sb_id(self.c, workspace_id=self.ws, task_id=target_id)
        moved["memory_links"] = self.c.execute(
            "UPDATE task_memory_links SET task_id=?, updated_at=? "
            "WHERE workspace_id=? AND task_id=?",
            (target_id, self.now, self.ws, source_id),
        ).rowcount
        moved["pending_memory_writes"] = self.c.execute(
            """UPDATE memory_write_retry SET task_id=?, updated_at=?
               WHERE workspace_id=? AND task_id=? AND status='pending'""",
            (target_id, self.now, self.ws, source_id),
        ).rowcount
        self.c.execute(
            """UPDATE wake_events SET status='completed', updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('pending','leased','deferred')""",
            (self.now, self.ws, source_id),
        )
        self.c.execute(
            """UPDATE task_responsibilities SET status='revoked', updated_by_principal_id=?,
                 updated_at=? WHERE workspace_id=? AND task_id=? AND status='active'""",
            (self.actor.principal_id, self.now, self.ws, source_id),
        )
        self.c.execute(
            "UPDATE tasks SET state='CANCELLED', version=version+1, updated_at=? "
            "WHERE workspace_id=? AND id=?",
            (self.now, self.ws, source_id),
        )
        self.c.execute(
            "UPDATE tasks SET version=version+1, updated_at=? WHERE workspace_id=? AND id=?",
            (self.now, self.ws, target_id),
        )
        self.event(
            source_id,
            "task_merged",
            {"reason": reason, "source_ref": f"executor-merge:{target_id}"},
            evidence,
            after={
                "merged_into": target_id,
                "target_title": target["title"],
                "moved": moved,
                "coalesced_deliverables": coalesced_deliverables,
            },
        )
        self.event(
            target_id,
            "task_merged_in",
            {
                "reason": f"合入重复单《{source['title']}》：{reason}",
                "source_ref": f"executor-merge:{source_id}",
            },
            evidence,
            after={
                "merged_from": source_id,
                "source_title": source["title"],
                "moved": moved,
                "coalesced_deliverables": coalesced_deliverables,
            },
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

    def _validate_interactive_close_target(self, task_id: str) -> Any:
        from .executors import is_pool_id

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
            return trow
        open_dlvs = self.c.execute(
            """SELECT COUNT(*) FROM deliverables WHERE workspace_id=? AND task_id=?
                 AND status NOT IN ('ACCEPTED','REJECTED')""",
            (self.ws, task_id),
        ).fetchone()[0]
        if int(open_dlvs or 0) > 0:
            raise InvalidOperation(
                "该任务已有未签收的正式交付物，不能用交互直记结单绕过验收；请由老板签收或归档旧交付物"
            )
        resp = self.c.execute(
            "SELECT current_executor_id FROM task_responsibilities "
            "WHERE workspace_id=? AND task_id=? AND status='active'",
            (self.ws, task_id),
        ).fetchone()
        if resp is None:
            raise Forbidden("该任务未指派给当前执行器，不能直接现场结单")
        if resp["current_executor_id"] != self.actor.principal_id:
            if is_pool_id(resp["current_executor_id"]):
                leased = self.c.execute(
                    """SELECT 1 FROM wake_events
                       WHERE workspace_id=? AND task_id=? AND status='leased'
                         AND host_run_ref LIKE ?""",
                    (self.ws, task_id, f"executor:{self.actor.principal_id}:%"),
                ).fetchone()
                if leased is None:
                    raise Forbidden(
                        f"该任务当前归属 {resp['current_executor_id']} 且未由你认领租约，"
                        "不能直接现场结单"
                    )
            else:
                raise Forbidden(
                    f"该任务当前归属 {resp['current_executor_id']}，不能由你直接现场结单"
                )
        return trow

    def op_executor_interactive_close(self, op: dict, evidence: str) -> dict:
        """Record an interactive, owner-confirmed stint directly to the timeline & close it."""
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        if op.get("is_headless") or not op.get("interactive_channel"):
            raise Forbidden(
                "仅限非无头交互会话且老板现场确认后才可直接记入时间线结单；"
                "后台无头 Run 严禁跳过审单自结案"
            )
        confirm_evidence = self.text(
            op.get("confirm_evidence"), "confirm_evidence", required=True
        ).strip()[:400]
        if len("".join(confirm_evidence.split())) < 4:
            raise InvalidOperation(
                "confirm_evidence 太简略，请写明老板现场确认的依据（至少 4 字）",
                field="confirm_evidence",
            )
        done = self.text(op.get("done"), "done", required=True).strip()[:1200]
        summary = self.text(op.get("summary"), "summary", required=True).strip()[:2000]
        if len("".join(done.split())) < 4 or len("".join(summary.split())) < 4:
            raise InvalidOperation(
                "done 与 summary 均至少 4 字，请用简洁中文大白话概括结果与过程", field="done"
            )
        session_id = self.text(op.get("session_id"), "session_id").strip()[:120]
        project_id = self.text(op.get("project_id"), "project_id").strip() or None
        task_id = self.text(op.get("task_id"), "task_id").strip()
        assignment_id = self.text(op.get("assignment_id"), "assignment_id").strip()
        title = self.text(op.get("title"), "title").strip()[:300]
        src_ref = f"interactive-confirm:{self.actor.principal_id}:{session_id or self.new_id('ic')}"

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
            trow = self._validate_interactive_close_target(task_id)
            if trow["state"] == "DONE":
                return {
                    "ok": True,
                    "task_id": task_id,
                    "state": "DONE",
                    "close_mode": trow["close_mode"],
                    "already_done": True,
                    "executor_id": self.actor.principal_id,
                }
            title = title or trow["title"]
        else:
            if len(title) < 3:
                raise InvalidOperation("未传 task_id 时必须提供至少 3 字的 title", field="title")
            if title.endswith(" 开发进度"):
                raise InvalidOperation("title must not end with ' 开发进度'", field="title")
            owner_id = self.workspace_row()["owner_id"]
            created = self.op_create_task(
                {
                    "title": title,
                    "goal": self.text(op.get("goal"), "goal").strip()[:1200] or done[:400],
                    "state": "DOING",
                    "priority": max(0, min(4, int(op.get("priority", 2)))),
                    "step_kind": "internal_step",
                    "project_id": project_id,
                    "assignee_id": owner_id,
                    "reason": f"交互现场确认直记时间线（{confirm_evidence[:120]}）",
                    "source_ref": src_ref,
                },
                evidence,
            )
            task_id = created["task_id"]
            created_new = True

        self.c.execute(
            """UPDATE wake_events SET status='completed', updated_at=?
               WHERE workspace_id=? AND task_id=? AND status IN ('pending','leased','deferred')
                 AND origin IN (
                     'workbench.assignment','workbench.handoff',
                     'workbench.resume','workbench.rework','workbench.continue'
                 )""",
            (self.now, self.ws, task_id),
        )
        self.c.execute(
            """UPDATE tasks SET state='DONE', close_mode='interactive_confirmed',
                 confirmed_context_ref=?, completed_at=?, version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (src_ref, self.now, self.now, self.ws, task_id),
        )
        ev_id = self.event(
            task_id,
            "interactive_confirmed_close",
            {
                "reason": (
                    f"【现场确认已收口】{done}\n过程：{summary}\n确认依据：{confirm_evidence}"
                ),
                "source_ref": src_ref,
            },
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
        task_id = self.text(op.get("task_id"), "task_id", required=True).strip()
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
        reason = (
            self.text(op.get("reason"), "reason").strip()[:400]
            or "老板撤销现场确认结单，重新打开核查"
        )
        self.c.execute(
            """UPDATE tasks SET state=?, close_mode='standard', completed_at=NULL,
                 version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (target_state, self.now, self.ws, task_id),
        )
        ev_id = self.event(
            task_id,
            "interactive_close_reopened",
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
