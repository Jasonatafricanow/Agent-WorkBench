"""Deliverable lifecycle, Auto-Reviewer dispatch/verdicts, owner sign-off, and triage ops."""

from __future__ import annotations

import base64
import re
from typing import Any

from .errors import EvidenceRequired, Forbidden, InvalidOperation, NotFound

_VERSION_SUFFIX_RE = re.compile(r"(?:\s*\(v\d+\))+\s*$")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_MAX_B64_PER_ITEM = 350_000
_MAX_ATTACHMENT_ITEMS = 8


def _strip_version_suffix(title: str) -> str:
    """Remove trailing `(vN)` markers an agent copied back from a prior deliverable title."""
    return _VERSION_SUFFIX_RE.sub("", title).rstrip()


def _parse_attachment_item(item: Any, *, allow_paths: bool) -> dict[str, str] | None:
    if isinstance(item, str):
        path = item.strip()
        if not allow_paths or not path:
            return None
        kind = "photo" if path.lower().endswith(_IMAGE_SUFFIXES) else "document"
        return {"kind": kind, "path": path[:400]}
    if not isinstance(item, dict):
        return None
    kind = str(item.get("kind") or "").strip().lower()
    name = str(item["name"])[:120] if item.get("name") else ""
    if item.get("bytes_b64"):
        data = str(item["bytes_b64"]).strip()
        if not data or len(data) > _MAX_B64_PER_ITEM:
            return None
        try:
            base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            return None
        if kind not in ("photo", "document"):
            kind = "photo" if name.lower().endswith(_IMAGE_SUFFIXES) else "document"
        entry = {"kind": kind, "bytes_b64": data}
        if name:
            entry["name"] = name
        return entry
    if allow_paths and item.get("path"):
        path = str(item["path"])[:400]
        if kind not in ("photo", "document"):
            kind = "photo" if path.lower().endswith(_IMAGE_SUFFIXES) else "document"
        entry = {"kind": kind, "path": path}
        if name:
            entry["name"] = name
        return entry
    return None


def _normalize_attachments(raw: Any, *, allow_paths: bool = False) -> list[dict]:
    """Normalize op.get('attachments') into send-intent dicts (bytes_b64 for remote callers)."""
    items = raw[:_MAX_ATTACHMENT_ITEMS] if isinstance(raw, list) else (
        [raw] if isinstance(raw, str) and raw.strip() else []
    )
    out: list[dict] = []
    for item in items:
        parsed = _parse_attachment_item(item, allow_paths=allow_paths)
        if parsed is not None:
            out.append(parsed)
    return out[:_MAX_ATTACHMENT_ITEMS]


class DeliverableBatchMixin:
    """Cohesive `_Batch` mixin for deliverables, independent reviews, owner sign-off, and triage."""

    DELIVERABLE_FLOW = {
        "DRAFT": {"SUBMITTED"},
        "SUBMITTED": {"ACKNOWLEDGED", "REVIEW_REQUIRED", "ACCEPTED", "REJECTED"},
        "ACKNOWLEDGED": {"REVIEW_REQUIRED", "ACCEPTED", "REJECTED"},
        "REVIEW_REQUIRED": {"SUBMITTED"},
        "REJECTED": {"SUBMITTED"},
        "ACCEPTED": set(),
    }
    SETTLED_DELIVERABLES = ("ACCEPTED", "REJECTED")

    def op_register_deliverable(self, op: dict, evidence: str) -> dict:
        task = self.task(op)
        deliverable_id = self.new_id("dlv")
        values = {
            "title": self.text(op.get("title"), "title", required=True),
            "artifact_ref": self.text(op.get("artifact_ref"), "artifact_ref", required=True),
        }
        self.c.execute(
            """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,
                 created_at,updated_at) VALUES(?,?,?,?,?,?,?)""",
            (deliverable_id, self.ws, task["id"], *values.values(), self.now, self.now),
        )
        self.bind(op, deliverable_id)
        return {
            "task_id": task["id"],
            "deliverable_id": deliverable_id,
            "event_id": self.event(
                task["id"],
                "deliverable_registered",
                op,
                evidence,
                after={"deliverable_id": deliverable_id, **values},
            ),
        }

    def _validate_deliverable_update_sets(
        self, op: dict, evidence: str, row, task, status: str, *, direct_requester: bool
    ) -> dict[str, Any]:
        sets: dict[str, Any] = {"status": status}
        if status == "SUBMITTED":
            if evidence != "verified_tool" or not op.get("receipt_ref"):
                raise EvidenceRequired("SUBMITTED needs a verified delivery receipt (receipt_ref)")
            if self.actor.source != "cli" and not self.c.execute(
                """SELECT 1 FROM delivery_outbox
                   WHERE workspace_id=? AND id=? AND task_id=? AND status='sent'
                     AND provider_message_id IS NOT NULL""",
                (self.ws, op["receipt_ref"], task["id"]),
            ).fetchone():
                raise EvidenceRequired(
                    "receipt_ref must be a delivery of this task the carrier confirmed as sent"
                )
            bump = 1 if row["status"] in ("REVIEW_REQUIRED", "REJECTED") else 0
            sets.update(
                submit_receipt_ref=op["receipt_ref"],
                submitted_at=self.now,
                revision=row["revision"] + bump,
                artifact_ref=op.get("artifact_ref") or row["artifact_ref"],
            )
            return sets

        if evidence not in self.STRONG_EVIDENCE or not op.get("source_ref"):
            raise EvidenceRequired(f"{status} needs the recipient's own message as source_ref")
        sender = self.cites_message(op, f"marking a deliverable {status}", any_human=True)
        if not self.direct and not direct_requester:
            allowed_senders = {task["requester_id"]} - {None} | {
                r["promisee_id"]
                for r in self.c.execute(
                    "SELECT promisee_id FROM commitments WHERE workspace_id=? AND task_id=?",
                    (self.ws, task["id"]),
                )
            }
            if not allowed_senders:
                allowed_senders = {
                    r["principal_id"]
                    for r in self.c.execute(
                        """SELECT principal_id FROM memberships
                           WHERE workspace_id=? AND active=1 AND role IN ('owner','editor')""",
                        (self.ws,),
                    )
                }
            said_at = self.c.execute(
                """SELECT MAX(COALESCE(i.edited_at, i.received_at))
                   FROM inbox_messages i WHERE i.workspace_id=?
                     AND i.retracted_at IS NULL
                     AND (i.raw_source_ref=? OR EXISTS (
                         SELECT 1 FROM inbox_revisions r
                         WHERE r.inbox_id=i.id AND r.raw_source_ref=?))""",
                (self.ws, op["source_ref"], op["source_ref"]),
            ).fetchone()[0]
            if (
                sender not in allowed_senders
                or not row["submitted_at"]
                or said_at < row["submitted_at"]
            ):
                raise EvidenceRequired(
                    f"marking a deliverable {status} needs a message from the person it was "
                    "delivered to, sent after it was submitted"
                )
        if status == "ACKNOWLEDGED":
            sets["acknowledged_at"] = self.now
        if status in ("ACCEPTED", "REJECTED", "REVIEW_REQUIRED"):
            sets["acceptance_source_ref"] = op["source_ref"]
        if status == "ACCEPTED":
            sets["accepted_at"] = self.now
        if status == "REVIEW_REQUIRED" and self.role == "owner":
            sets["rework_count"] = 0
        return sets

    def _after_deliverable_rework(
        self, op: dict, evidence: str, row, task, ev_id: str, out: dict, *, direct_requester: bool
    ) -> None:
        feedback = self.text(op.get("reason"), "reason") or "交付物被退回，请按反馈修改后重新提交"
        rework_next = f"返工修改（{row['title']} v{row['revision']}）：{feedback}"[: self.MAX_TEXT]
        if task["state"] in ("DONE", "WAITING", "BLOCKED"):
            self.c.execute(
                "UPDATE tasks SET state='READY', completed_at=NULL, next_action=? "
                "WHERE workspace_id=? AND id=?",
                (rework_next, self.ws, task["id"]),
            )
            self.event(
                task["id"],
                "state_changed",
                dict(op, reason=f"交付物退回返工：{feedback}"),
                evidence,
                before={"state": task["state"]},
                after={"state": "READY"},
            )
        else:
            self.c.execute(
                "UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                (rework_next, self.ws, task["id"]),
            )
        self.op_save_checkpoint(
            {
                "task_id": task["id"],
                "next_action": rework_next,
                "blockers": [f"交付物 {row['title']} (v{row['revision']}) 被退回：{feedback}"],
                "artifact_refs": [row["artifact_ref"]],
                "source_ref": op.get("source_ref"),
            },
            evidence,
        )
        if self._has_active_agent_executor(task["id"], include_paused=True):
            self._reactivate_paused_executor(task["id"])
            out["wake_event_id"] = self._notify_executor(
                task["id"], ev_id, "user_message", origin="workbench.resume"
            )
        if direct_requester:
            self._enqueue_owner_notice(
                task["id"],
                f"🔄 协作方退回交付物「{row['title']}」\n任务：{task['title']}\n意见：{feedback}",
                dedupe_key=f"dlv-rework:{ev_id}",
                kind="deliverable_rework",
            )

    def _after_deliverable_accepted(
        self, op: dict, evidence: str, row, task, ev_id: str, out: dict, *, direct_requester: bool
    ) -> None:
        if int(row["keep_open"] or 0) == 1 and task["state"] not in ("DONE", "CANCELLED"):
            marks = ",".join("?" * len(self.SETTLED_DELIVERABLES))
            still_open = (
                self.c.execute(
                    f"""SELECT 1 FROM deliverables
                        WHERE workspace_id=? AND task_id=?
                          AND status NOT IN ({marks}) LIMIT 1""",
                    (self.ws, task["id"], *self.SETTLED_DELIVERABLES),
                ).fetchone()
                is not None
            )
            if not still_open:
                if task["state"] != "READY":
                    self.c.execute(
                        "UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                        (self.ws, task["id"]),
                    )
                    self.event(
                        task["id"],
                        "state_changed",
                        dict(op, reason="阶段交付物已验收，任务保留为待办继续下一阶段"),
                        evidence,
                        before={"state": task["state"]},
                        after={"state": "READY"},
                    )
                self._pause_task_responsibility_for_owner_todo(
                    task["id"], "阶段交付物已验收，保留在待办队列"
                )
                out["kept_ready"] = True
                out["task_state"] = "READY"
        if direct_requester:
            self._enqueue_owner_notice(
                task["id"],
                f"✅ 协作方已验收交付物「{row['title']}」\n任务：{task['title']}",
                dedupe_key=f"dlv-accepted:{ev_id}",
                kind="deliverable_accepted",
            )

    def op_update_deliverable(self, op: dict, evidence: str) -> dict:
        """Sent is not received; received is not accepted. Each step needs its own evidence."""
        did = self.ref(op.get("deliverable_id"))
        row = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        direct_requester = self.actor.source == "requester" and self.role == "requester"
        task = self.task(dict(op, task_id=row["task_id"]), check_version=(not direct_requester))
        status = op.get("status")
        if status == "ACCEPTED" and self.actor.source == "executor":
            raise Forbidden("executors cannot self-sign ACCEPTED on deliverables")
        if self.role == "requester" and status not in (
            "ACKNOWLEDGED",
            "REVIEW_REQUIRED",
            "ACCEPTED",
            "REJECTED",
        ):
            raise Forbidden(
                "requesters may only acknowledge, accept, or request changes on deliverables"
            )
        allowed = self.DELIVERABLE_FLOW.get(row["status"], set())
        if row["status"] == "DRAFT" and self.direct and self.role == "owner":
            allowed = allowed | {"ACCEPTED", "REJECTED"}
        if status not in allowed:
            raise InvalidOperation(
                f"deliverable cannot move {row['status']} -> {status}", field="status"
            )
        sets = self._validate_deliverable_update_sets(
            op, evidence, row, task, status, direct_requester=direct_requester
        )
        col_sql = ", ".join(f"{k}=?" for k in sets)
        self.c.execute(
            f"UPDATE deliverables SET {col_sql}, version=version+1, updated_at=? WHERE id=?",
            (*sets.values(), self.now, did),
        )
        if status in ("ACCEPTED", "REJECTED", "REVIEW_REQUIRED"):
            self._supersede_deliverable_reviews(deliverable_id=did)
        ev_id = self.event(
            task["id"],
            "deliverable_" + status.lower(),
            op,
            evidence,
            before={"status": row["status"]},
            after={"deliverable_id": did, **sets},
        )
        out: dict[str, Any] = {
            "task_id": task["id"],
            "deliverable_id": did,
            "status": status,
            "event_id": ev_id,
        }
        if status in ("REVIEW_REQUIRED", "REJECTED") and row["status"] != "DRAFT":
            self._after_deliverable_rework(
                op, evidence, row, task, ev_id, out, direct_requester=direct_requester
            )
        elif status == "ACCEPTED":
            self._after_deliverable_accepted(
                op, evidence, row, task, ev_id, out, direct_requester=direct_requester
            )
        return out

    def _dispatch_deliverable_review(
        self,
        task,
        deliverable_id: str,
        revision: int,
        reviewer_id: str,
        executor_model: str | None,
        source_ref: str,
        evidence: str,
        *,
        auto: bool,
        target_pool: str | None = None,
    ) -> dict:
        from .executors import POOL_REVIEW
        from .reviews import select_review_model, workspace_review_policy

        rp = workspace_review_policy(self.c, self.ws)
        eff_pool = target_pool or (POOL_REVIEW if reviewer_id == POOL_REVIEW else None)
        self.c.execute(
            """UPDATE wake_events
               SET status='completed', host_run_ref='superseded', lease_until=NULL, updated_at=?
               WHERE workspace_id=? AND origin='workbench.review' AND deferred_ref=?
                 AND status IN ('pending','leased','unknown')""",
            (self.now, self.ws, deliverable_id),
        )
        self.c.execute(
            """UPDATE deliverables SET review_status='in_review', review_executor_id=?, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (reviewer_id, self.now, self.ws, deliverable_id),
        )
        wake_id = self.new_id("wake")
        self.c.execute(
            """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,
                 source_ref,status,deferred_ref,target_pool,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?)""",
            (
                wake_id,
                self.ws,
                task["id"],
                "workbench.review",
                f"{deliverable_id}:v{revision}:{wake_id[-8:]}",
                "agent_handoff",
                source_ref,
                deliverable_id,
                eff_pool,
                self.now,
                self.now,
            ),
        )
        rec_model = select_review_model(executor_model, policy=rp)
        budget = rp.review_budget.to_dict()
        ev_id = self.event(
            task["id"],
            "deliverable_review_requested",
            {
                "reason": (
                    f"{'自动' if auto else '主人'}指派 {reviewer_id} 审核交付物 (v{revision})"
                ),
                "source_ref": source_ref,
            },
            evidence,
            after={
                "deliverable_id": deliverable_id,
                "revision": revision,
                "reviewer_id": reviewer_id,
                "target_pool": eff_pool,
                "executor_model": executor_model,
                "recommended_model": rec_model,
                "auto": auto,
                "review_budget": budget,
                "wake_event_id": wake_id,
            },
        )
        out = {
            "review_status": "in_review",
            "reviewer_id": reviewer_id,
            "recommended_model": rec_model,
            "review_budget": budget,
            "review_wake_event_id": wake_id,
            "review_event_id": ev_id,
        }
        if eff_pool:
            out["target_pool"] = eff_pool
        return out

    def op_request_deliverable_review(self, op: dict, evidence: str) -> dict:
        """Owner manually triggers an independent Agent review on a SUBMITTED deliverable."""
        from .reviews import deliverable_submitter, pick_reviewer

        self.owner_only("request deliverable review", op)
        did = self.ref(op.get("deliverable_id"))
        row = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        task = self.task(dict(op, task_id=row["task_id"]))
        if row["status"] not in ("SUBMITTED", "ACKNOWLEDGED"):
            raise InvalidOperation(
                f"cannot request review while deliverable is {row['status']}",
                field="deliverable_id",
            )
        submitter = deliverable_submitter(self.c, self.ws, did, task["id"])
        reviewer_id = pick_reviewer(
            self.c, self.ws, exclude_principal=submitter, preferred=op.get("reviewer_id")
        )
        if reviewer_id is None:
            raise InvalidOperation(
                "还没有注册可用的独立审核 Agent（请先 register-executor reviewer）",
                field="reviewer_id",
            )
        res = self._dispatch_deliverable_review(
            task,
            did,
            row["revision"],
            reviewer_id,
            row["executor_model"],
            op.get("source_ref") or f"owner-review:{did}",
            evidence,
            auto=False,
        )
        return {"task_id": task["id"], "deliverable_id": did, **res}

    def op_update_deliverable_brief(self, op: dict, evidence: str) -> dict:
        """Update the 4-item owner-facing boss brief on a deliverable (and latest review)."""
        if self.role not in self.WRITE_ROLES:
            raise Forbidden("only owner or editor may update deliverable brief")
        did = self.ref(op.get("deliverable_id"))
        row = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        boss_why = self.text(op.get("boss_why"), "boss_why")[:180]
        boss_what = self.text(op.get("boss_what"), "boss_what")[:260]
        boss_blocker = self.text(op.get("boss_blocker"), "boss_blocker")[:220]
        boss_verify = self.text(op.get("boss_verify"), "boss_verify")[:260]
        self.c.execute(
            """UPDATE deliverables
               SET boss_why=?, boss_what=?, boss_blocker=?, boss_verify=?,
                   boss_summary=?, verify_hint=?, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (
                boss_why,
                boss_what,
                boss_blocker,
                boss_verify,
                boss_what[:160],
                boss_verify[:160],
                self.now,
                self.ws,
                did,
            ),
        )
        latest_rev = self.c.execute(
            """SELECT id FROM deliverable_reviews
               WHERE workspace_id=? AND deliverable_id=?
               ORDER BY deliverable_revision DESC, created_at DESC, rowid DESC LIMIT 1""",
            (self.ws, did),
        ).fetchone()
        if latest_rev is not None:
            self.c.execute(
                """UPDATE deliverable_reviews
                   SET boss_why=?, boss_what=?, boss_blocker=?, boss_verify=?
                   WHERE workspace_id=? AND id=?""",
                (boss_why, boss_what, boss_blocker, boss_verify, self.ws, latest_rev["id"]),
            )
        ev_id = self.event(
            row["task_id"],
            "deliverable_brief_updated",
            {
                "reason": (
                    self.text(op.get("reason"), "reason") or f"更新交付物简报：{row['title']}"
                ),
                "source_ref": op.get("source_ref") or f"brief:{did}",
            },
            evidence,
            after={
                "deliverable_id": did,
                "boss_why": boss_why,
                "boss_what": boss_what,
                "boss_blocker": boss_blocker,
                "boss_verify": boss_verify,
            },
        )
        return {"deliverable_id": did, "task_id": row["task_id"], "event_id": ev_id}

    def _worktree_notice_extra(self, task_id: str) -> tuple[dict[str, Any], str]:
        from . import worktrees as wt_mod

        wt = wt_mod.latest_task_worktree(self.c, self.ws, task_id)
        if not wt or wt["state"] not in ("active", "awaiting_review", "conflict"):
            return {}, ""
        extra = {
            "worktree_branch": wt["branch_name"],
            "worktree_host": wt["host_id"],
            "worktree_diff": wt["diff_summary"],
        }
        diff_tail = f" · {extra['worktree_diff']}" if extra["worktree_diff"] else ""
        line = f"\n分支：{extra['worktree_branch']} ({extra['worktree_host']}){diff_tail}"
        return extra, line

    def _find_coalescable_deliverable(
        self, task_id: str, title: str, kind: str, artifact_slot: str | None
    ) -> str | None:
        if artifact_slot:
            slot_row = self.c.execute(
                """SELECT id FROM deliverables
                   WHERE workspace_id=? AND task_id=? AND artifact_slot=?
                     AND status NOT IN ('ACCEPTED','REJECTED')
                   ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
                (self.ws, task_id, artifact_slot),
            ).fetchone()
            if slot_row is not None:
                return slot_row["id"]
        same_row = self.c.execute(
            """SELECT id FROM deliverables
               WHERE workspace_id=? AND task_id=? AND title=? AND kind=?
                 AND status NOT IN ('ACCEPTED','REJECTED')
               ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (self.ws, task_id, title, kind),
        ).fetchone()
        return same_row["id"] if same_row is not None else None

    def _upsert_submitted_deliverable(
        self, op: dict, job: dict, task, parsed: dict[str, Any]
    ) -> tuple[str, int, dict[str, Any]]:
        did = parsed["did"]
        keep_open_specified = ("keep_open" in op) or ("milestone" in op)
        if did:
            existing = self.c.execute(
                "SELECT * FROM deliverables WHERE workspace_id=? AND id=? AND task_id=?",
                (self.ws, did, task["id"]),
            ).fetchone()
            if existing is None:
                raise NotFound("deliverable not found for this task")
            if existing["status"] == "ACCEPTED":
                raise InvalidOperation("deliverable is already ACCEPTED")
            bump = 1 if existing["status"] in ("REVIEW_REQUIRED", "REJECTED", "SUBMITTED") else 0
            revision = existing["revision"] + bump
            kind = parsed["kind"] if "kind" in op else (existing["kind"] or "general")
            exec_model = (
                parsed["executor_model"]
                if (parsed["executor_model"] is not None or "executor_model" in op)
                else existing["executor_model"]
            )
            slot = (
                parsed["artifact_slot"]
                if (parsed["artifact_slot"] is not None or "artifact_slot" in op)
                else existing["artifact_slot"]
            )
            risk_tier = (
                parsed["risk_tier"]
                if ("risk_tier" in op or not existing["risk_tier"])
                else existing["risk_tier"]
            )
            boss_why = (
                parsed["boss_why"]
                if (parsed["boss_why"] or "boss_why" in op)
                else (existing["boss_why"] or "")
            )
            boss_what = (
                parsed["boss_what"]
                if (parsed["boss_what"] or "boss_what" in op or "boss_summary" in op)
                else (existing["boss_what"] or existing["boss_summary"] or "")
            )
            boss_blocker = (
                parsed["boss_blocker"]
                if (parsed["boss_blocker"] or "boss_blocker" in op)
                else (existing["boss_blocker"] or "")
            )
            boss_verify = (
                parsed["boss_verify"]
                if (parsed["boss_verify"] or "boss_verify" in op or "verify_hint" in op)
                else (existing["boss_verify"] or existing["verify_hint"] or "")
            )
            boss_summary = (
                parsed["boss_summary"]
                if (parsed["boss_summary"] or "boss_summary" in op)
                else (boss_what[:160] or existing["boss_summary"] or "")
            )
            verify_hint = (
                parsed["verify_hint"]
                if (parsed["verify_hint"] or "verify_hint" in op)
                else (boss_verify[:160] or existing["verify_hint"] or "")
            )
            keep_open = (
                parsed["keep_open"] if keep_open_specified else int(existing["keep_open"] or 0)
            )
            self.c.execute(
                """UPDATE deliverables SET title=?, artifact_ref=?, revision=?, status='SUBMITTED',
                     kind=?, executor_model=?, artifact_slot=?, risk_tier=?, keep_open=?,
                     boss_summary=?, verify_hint=?,
                     boss_why=?, boss_what=?, boss_blocker=?, boss_verify=?,
                     review_status='none', review_executor_id=NULL,
                     submit_receipt_ref=?, submitted_at=?, version=version+1, updated_at=?
                   WHERE workspace_id=? AND id=?""",
                (
                    parsed["title"],
                    parsed["artifact_ref"],
                    revision,
                    kind,
                    exec_model,
                    slot,
                    risk_tier,
                    keep_open,
                    boss_summary,
                    verify_hint,
                    boss_why,
                    boss_what,
                    boss_blocker,
                    boss_verify,
                    job["id"],
                    self.now,
                    self.now,
                    self.ws,
                    did,
                ),
            )
            self._supersede_deliverable_reviews(deliverable_id=did, reset_status=False)
            meta = {
                "kind": kind,
                "executor_model": exec_model,
                "artifact_slot": slot,
                "risk_tier": risk_tier,
                "keep_open": keep_open,
            }
            return did, revision, meta

        did = self.new_id("dlv")
        self.c.execute(
            """INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,revision,status,
                 kind,executor_model,artifact_slot,risk_tier,keep_open,
                 boss_summary,verify_hint,boss_why,boss_what,boss_blocker,boss_verify,
                 review_status,review_executor_id,submit_receipt_ref,submitted_at,
                 created_at,updated_at)
               VALUES(?,?,?,?,?,1,'SUBMITTED',?,?,?,?,?,?,?,?,?,?,?,'none',NULL,?,?,?,?)""",
            (
                did,
                self.ws,
                task["id"],
                parsed["title"],
                parsed["artifact_ref"],
                parsed["kind"],
                parsed["executor_model"],
                parsed["artifact_slot"],
                parsed["risk_tier"],
                parsed["keep_open"],
                parsed["boss_summary"],
                parsed["verify_hint"],
                parsed["boss_why"],
                parsed["boss_what"],
                parsed["boss_blocker"],
                parsed["boss_verify"],
                job["id"],
                self.now,
                self.now,
                self.now,
            ),
        )
        meta = {
            "kind": parsed["kind"],
            "executor_model": parsed["executor_model"],
            "artifact_slot": parsed["artifact_slot"],
            "risk_tier": parsed["risk_tier"],
            "keep_open": parsed["keep_open"],
        }
        return did, 1, meta

    def _parse_submit_deliverable_op(self, op: dict, task_id: str) -> dict[str, Any]:
        from .reviews import DELIVERABLE_KINDS

        title = _strip_version_suffix(self.text(op.get("title"), "title", required=True))[:200]
        artifact_ref = self.text(op.get("artifact_ref"), "artifact_ref", required=True)[:400]
        summary = self.text(op.get("summary"), "summary")
        boss_why = self.text(op.get("boss_why"), "boss_why")[:180]
        boss_what = self.text(op.get("boss_what"), "boss_what")[:260]
        boss_blocker = self.text(op.get("boss_blocker"), "boss_blocker")[:220]
        boss_verify = self.text(op.get("boss_verify"), "boss_verify")[:260]
        boss_summary = self.text(op.get("boss_summary"), "boss_summary")[:160] or boss_what[:160]
        verify_hint = self.text(op.get("verify_hint"), "verify_hint")[:160] or boss_verify[:160]
        if not boss_what and boss_summary:
            boss_what = boss_summary
        if not boss_verify and verify_hint:
            boss_verify = verify_hint
        kind = str(op.get("kind") or "general").strip().lower()
        if kind not in DELIVERABLE_KINDS:
            raise InvalidOperation(
                f"kind must be one of {', '.join(DELIVERABLE_KINDS)}", field="kind"
            )
        raw_model = op.get("executor_model")
        executor_model = (str(raw_model).strip()[:120] or None) if raw_model is not None else None
        raw_slot = str(op.get("artifact_slot") or "").strip().lower()[:80]
        artifact_slot = re.sub(r"[^a-z0-9._:-]+", "-", raw_slot).strip("-") or None
        risk_tier = str(op.get("risk_tier") or "standard").strip().lower()
        if risk_tier not in ("low", "standard", "high"):
            raise InvalidOperation("risk_tier must be low, standard, or high", field="risk_tier")
        keep_open = 1 if bool(op.get("keep_open") or op.get("milestone")) else 0
        did = (op.get("deliverable_id") or "").strip() or None
        auto_revised = False
        if not did:
            coalesced = self._find_coalescable_deliverable(task_id, title, kind, artifact_slot)
            if coalesced:
                did = coalesced
                auto_revised = True
        return {
            "did": did,
            "auto_revised": auto_revised,
            "title": title,
            "artifact_ref": artifact_ref,
            "summary": summary,
            "boss_why": boss_why,
            "boss_what": boss_what,
            "boss_blocker": boss_blocker,
            "boss_verify": boss_verify,
            "boss_summary": boss_summary,
            "verify_hint": verify_hint,
            "kind": kind,
            "executor_model": executor_model,
            "artifact_slot": artifact_slot,
            "risk_tier": risk_tier,
            "keep_open": keep_open,
        }

    def _transition_after_deliverable_submit(
        self, task, title: str, revision: int, job_id: str, keep_open: int, evidence: str
    ) -> None:
        if keep_open:
            if task["state"] in ("INBOX", "DOING", "WAITING"):
                prev_state = task["state"]
                self.c.execute(
                    "UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                    (self.ws, task["id"]),
                )
                self.event(
                    task["id"],
                    "state_changed",
                    {
                        "reason": f"已提交阶段交付物：{title} (v{revision})，保留为待办继续推进",
                        "source_ref": job_id,
                    },
                    evidence,
                    before={"state": prev_state},
                    after={"state": "READY", "keep_open": True},
                )
        elif task["state"] in ("INBOX", "READY"):
            prev_state = task["state"]
            self.c.execute(
                "UPDATE tasks SET state='WAITING' WHERE workspace_id=? AND id=?",
                (self.ws, task["id"]),
            )
            self.event(
                task["id"],
                "state_changed",
                {
                    "reason": f"已提交交付物：{title} (v{revision})，待主人验收",
                    "source_ref": job_id,
                },
                evidence,
                before={"state": prev_state},
                after={"state": "WAITING"},
            )

    def _auto_dispatch_review_for_deliverable(
        self,
        task,
        did: str,
        revision: int,
        kind: str,
        risk_tier: str,
        executor_model: str | None,
        job_id: str,
        evidence: str,
    ) -> tuple[Any, str, dict | None, bool, str]:
        from .executors import POOL_REVIEW
        from .reviews import pick_reviewer, resolve_review_tier, workspace_review_policy

        rp = workspace_review_policy(self.c, self.ws)
        review_tier = resolve_review_tier(kind, risk_tier)
        review_dispatch = None
        review_degraded = False
        review_degrade_reason = ""
        if rp.enabled and kind in rp.auto_review_kinds:
            pool_review_cands = rp.project_device_priorities.get(POOL_REVIEW)
            prio_reviewers = pool_review_cands or rp.project_device_priorities.get("__reviewer__")
            reviewer_id = pick_reviewer(
                self.c,
                self.ws,
                exclude_principal=self.actor.principal_id,
                priority_candidates=prio_reviewers,
                now=self.now,
            )
            if reviewer_id:
                eff_reviewer = POOL_REVIEW if pool_review_cands else reviewer_id
                review_dispatch = self._dispatch_deliverable_review(
                    task,
                    did,
                    revision,
                    eff_reviewer,
                    executor_model,
                    job_id,
                    evidence,
                    auto=True,
                    target_pool=(POOL_REVIEW if pool_review_cands else None),
                )
            else:
                review_degraded = True
                review_degrade_reason = "无可用独立审核节点，已自动降级为待老板直接拍板或稍后重派"
                if risk_tier == "high":
                    self.c.execute(
                        "UPDATE deliverables SET acceptance_bucket='p0_pinned', updated_at=? "
                        "WHERE workspace_id=? AND id=?",
                        (self.now, self.ws, did),
                    )
        return rp, review_tier, review_dispatch, review_degraded, review_degrade_reason

    @staticmethod
    def _extract_worktree_evidence(op: dict) -> tuple[dict | None, dict[str, Any] | None]:
        raw_wt_ev = op.get("worktree_evidence")
        wt_ev = raw_wt_ev if isinstance(raw_wt_ev, dict) else None
        if wt_ev is None:
            return None, None
        raw_dirty = wt_ev.get("dirty_count")
        if (
            isinstance(raw_dirty, (int, float))
            and not isinstance(raw_dirty, bool)
            and int(raw_dirty) > 0
        ):
            raise InvalidOperation(
                f"工作树存在 {int(raw_dirty)} 个未提交的脏文件，请先清理或提交后再交单",
                field="worktree_evidence",
            )
        git_ev = {
            k: wt_ev[k]
            for k in (
                "repo_key",
                "branch_name",
                "base_sha",
                "head_sha",
                "remote_pushed_sha",
                "dirty_count",
                "diff_summary",
                "test_exit_code",
            )
            if k in wt_ev and wt_ev[k] not in (None, "")
        }
        return wt_ev, (git_ev or None)

    def op_executor_submit_deliverable(self, op: dict, evidence: str) -> dict:
        """Register or revise a task deliverable as SUBMITTED and auto-dispatch review."""
        from . import worktrees
        from .executors import assignment

        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        if self._is_standing_card(job["task_id"]):
            raise InvalidOperation(
                "cannot submit_deliverable on a standing progress card: "
                "禁止改用 delegate_task 绕过审单，请直接回报老板挂载正式业务单"
            )
        task = self.task({"task_id": job["task_id"], "expected_version": job["version"]})
        parsed = self._parse_submit_deliverable_op(op, task["id"])
        did, revision, meta = self._upsert_submitted_deliverable(op, job, task, parsed)
        kind = meta["kind"]
        executor_model = meta["executor_model"]
        artifact_slot = meta["artifact_slot"]
        risk_tier = meta["risk_tier"]
        keep_open = meta["keep_open"]

        next_act_dlv = self.text(op.get("next_action") or op.get("next_step"), "next_action")
        if next_act_dlv:
            self.c.execute(
                "UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                (next_act_dlv, self.ws, task["id"]),
            )
            self.touched.setdefault(task["id"], task["version"])
        wt_ev, git_ev = self._extract_worktree_evidence(op)
        attachments = _normalize_attachments(op.get("attachments"), allow_paths=False)
        ev_after: dict[str, Any] = {
            "deliverable_id": did,
            "title": parsed["title"],
            "artifact_ref": parsed["artifact_ref"],
            "revision": revision,
            "status": "SUBMITTED",
            "kind": kind,
            "keep_open": bool(keep_open),
        }
        if executor_model:
            ev_after["executor_model"] = executor_model
        if git_ev:
            ev_after["git_evidence"] = git_ev
        if attachments:
            ev_after["attachment_count"] = len(attachments)
        worktrees.mark_awaiting_review_conn(
            self.c,
            self.ws,
            task["id"],
            executor_id=self.actor.principal_id,
            evidence=wt_ev,
            now=self.now,
        )
        ev_id = self.event(
            task["id"],
            "deliverable_submitted",
            {
                "reason": parsed["summary"] or f"提交交付物：{parsed['title']} (v{revision})",
                "source_ref": job["id"],
            },
            evidence,
            after=ev_after,
        )
        self._transition_after_deliverable_submit(
            task, parsed["title"], revision, job["id"], keep_open, evidence
        )
        rp, review_tier, review_dispatch, review_degraded, degrade_reason = (
            self._auto_dispatch_review_for_deliverable(
                task, did, revision, kind, risk_tier, executor_model, job["id"], evidence
            )
        )
        wt_extra, wt_line = self._worktree_notice_extra(task["id"])
        if not (review_dispatch and rp.quiet_rework):
            who_row = self.c.execute(
                "SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)
            ).fetchone()
            who_name = who_row["display_name"] if who_row else self.actor.principal_id
            msg = (
                f"📦 交付物待验收：{parsed['title']} (v{revision})\n任务：{task['title']}\n"
                f"提交：{who_name}\n产物：{parsed['artifact_ref']}{wt_line}"
            )
            if review_dispatch:
                msg += (
                    f"\n审核：已自动派给 {review_dispatch['reviewer_id']}"
                    f"（{review_tier} · 推荐模型 {review_dispatch['recommended_model']}）"
                )
            elif review_degraded:
                msg += f"\n审核降级：{degrade_reason}"
            if parsed["summary"]:
                msg += f"\n说明：{parsed['summary']}"
            self._enqueue_owner_notice(
                task["id"],
                msg,
                dedupe_key=f"dlv-sub:{did}:v{revision}",
                kind="deliverable_submitted",
                attachments=attachments,
                extra={
                    "assignment_id": job["id"],
                    "deliverable_id": did,
                    "review_tier": review_tier,
                    "risk_tier": risk_tier,
                    "keep_open": bool(keep_open),
                    "review_degraded": review_degraded,
                    **wt_extra,
                },
            )
        out: dict[str, Any] = {
            "task_id": task["id"],
            "assignment_id": job["id"],
            "deliverable_id": did,
            "status": "SUBMITTED",
            "revision": revision,
            "kind": kind,
            "event_id": ev_id,
            "auto_revised": parsed["auto_revised"],
            "artifact_slot": artifact_slot,
            "risk_tier": risk_tier,
            "review_tier": review_tier,
            "keep_open": bool(keep_open),
            "review_degraded": review_degraded,
            "executor_id": self.actor.principal_id,
        }
        if degrade_reason:
            out["review_degrade_reason"] = degrade_reason
        if review_dispatch:
            out.update(review_dispatch)
        return out

    def _handle_failed_review_verdict(
        self,
        *,
        task,
        job: dict,
        did: str,
        review_id: str,
        ev_id: str,
        verdict: str,
        summary: str,
        issues: list[dict],
        report_ref: str,
        who_name: str,
        sub_name: str,
        dlv_summary: str,
        review_obj: dict,
        rp: Any,
        can_auto_rework: bool,
        current_rework: int,
        new_rework_count: int,
        dlv_keep_open: bool,
        evidence: str,
    ) -> tuple[str | None, bool]:
        from .reviews import format_review_notice, parse_review_row

        issue_lines = "; ".join(f"[{i['severity']}] {i['title']}" for i in issues[:5])
        feedback = f"{summary}" + (f"（问题：{issue_lines}）" if issue_lines else "")
        if can_auto_rework:
            rework_next = (
                f"合规退回自动返工（{new_rework_count}/{rp.max_rework_rounds} · "
                f"{job['deliverable_title']} v{job['revision']}）：{feedback}"
            )[: self.MAX_TEXT]
            if task["state"] == "WAITING":
                self.c.execute(
                    "UPDATE tasks SET state='READY', next_action=? WHERE workspace_id=? AND id=?",
                    (rework_next, self.ws, task["id"]),
                )
                self.event(
                    task["id"],
                    "state_changed",
                    {
                        "reason": (
                            f"合规审核退回自动返工"
                            f"（{new_rework_count}/{rp.max_rework_rounds}）"
                        ),
                        "source_ref": job["id"],
                    },
                    evidence,
                    before={"state": "WAITING"},
                    after={"state": "READY"},
                )
            else:
                self.c.execute(
                    "UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
                    (rework_next, self.ws, task["id"]),
                )
            self.event(
                task["id"],
                "deliverable_review_required",
                {
                    "reason": (
                        f"合规总监 ({who_name}) 自动打回第 {new_rework_count}/"
                        f"{rp.max_rework_rounds} 轮：{feedback[:300]}"
                    ),
                    "source_ref": job["id"],
                },
                evidence,
                before={"status": job["deliverable_status"]},
                after={
                    "deliverable_id": did,
                    "status": "REVIEW_REQUIRED",
                    "review_id": review_id,
                    "rework_count": new_rework_count,
                    "max_rework_rounds": rp.max_rework_rounds,
                },
            )
            self.op_save_checkpoint(
                {
                    "task_id": task["id"],
                    "next_action": rework_next,
                    "blockers": [
                        f"合规未通过（{job['deliverable_title']} v{job['revision']}）："
                        f"{feedback[:300]}"
                    ],
                    "artifact_refs": [x for x in (job["artifact_ref"], report_ref) if x],
                    "source_ref": job["id"],
                },
                evidence,
            )
            self._reactivate_paused_executor(task["id"])
            rework_wake_id = self._notify_executor(
                task["id"], ev_id, "user_message", origin="workbench.rework"
            )
            owner_notified = False
            if not rp.quiet_rework:
                self._enqueue_owner_notice(
                    task["id"],
                    format_review_notice(
                        task["title"],
                        job["deliverable_title"],
                        job["revision"],
                        who_name,
                        review_obj,
                        deliverable_id=did,
                        deliverable_summary=dlv_summary,
                        artifact_ref=job["artifact_ref"] or "",
                        submitter_name=sub_name,
                        rework_count=new_rework_count,
                        max_rework_rounds=rp.max_rework_rounds,
                    ),
                    dedupe_key=f"dlv-rev:{review_id}",
                    kind="deliverable_reviewed",
                    extra={"deliverable_id": did, "review_id": review_id, "verdict": verdict},
                )
                owner_notified = True
            return rework_wake_id, owner_notified

        esc_next = (
            f"合规返工达上限待老板拍板（{current_rework}/{rp.max_rework_rounds} · "
            f"{job['deliverable_title']} v{job['revision']}）：{feedback}"
        )[: self.MAX_TEXT]
        self.c.execute(
            "UPDATE tasks SET next_action=? WHERE workspace_id=? AND id=?",
            (esc_next, self.ws, task["id"]),
        )
        self.event(
            task["id"],
            "deliverable_review_escalated",
            {
                "reason": (
                    f"合规审核连续未通过达到上限（{current_rework}/{rp.max_rework_rounds}），"
                    f"升级老板拍板：{feedback[:300]}"
                ),
                "source_ref": job["id"],
            },
            evidence,
            before={"status": job["deliverable_status"]},
            after={
                "deliverable_id": did,
                "status": "REVIEW_REQUIRED",
                "review_id": review_id,
                "rework_count": current_rework,
                "max_rework_rounds": rp.max_rework_rounds,
                "escalated": True,
            },
        )
        prev_revs = [
            parse_review_row(x)
            for x in self.c.execute(
                """SELECT * FROM deliverable_reviews
                   WHERE workspace_id=? AND deliverable_id=?
                   ORDER BY deliverable_revision DESC, created_at DESC LIMIT 5""",
                (self.ws, did),
            )
        ]
        wt_rev_extra, wt_rev_line = self._worktree_notice_extra(task["id"])
        esc_msg = (
            format_review_notice(
                task["title"],
                job["deliverable_title"],
                job["revision"],
                who_name,
                review_obj,
                deliverable_id=did,
                deliverable_summary=dlv_summary,
                artifact_ref=job["artifact_ref"] or "",
                submitter_name=sub_name,
                escalated=True,
                rework_count=current_rework,
                max_rework_rounds=rp.max_rework_rounds,
                previous_reviews=prev_revs,
            )
            + wt_rev_line
        )
        self._enqueue_owner_notice(
            task["id"],
            esc_msg,
            dedupe_key=f"dlv-rev:{review_id}",
            kind="deliverable_review_escalated",
            extra={
                "deliverable_id": did,
                "review_id": review_id,
                "verdict": verdict,
                "escalated": True,
                "owner_decision_needed": True,
                "keep_open": dlv_keep_open,
                "rework_count": current_rework,
                "max_rework_rounds": rp.max_rework_rounds,
                **wt_rev_extra,
            },
        )
        return None, True

    def _handle_non_failed_review_verdict(
        self,
        *,
        task,
        job: dict,
        did: str,
        review_id: str,
        verdict: str,
        summary: str,
        issues: list[dict],
        reviewer_model: str | None,
        who_name: str,
        sub_name: str,
        dlv_summary: str,
        review_obj: dict,
        ws_policy: Any,
        acceptance_bucket: str,
        review_tier: str,
        dlv_keep_open: bool,
        evidence: str,
    ) -> tuple[bool, bool, list[dict[str, Any]]]:
        from .reviews import format_review_notice

        rp = ws_policy.review_policy
        step_kind = (task["step_kind"] or "deliverable").strip().lower()
        has_high_issue = any(i.get("severity") == "high" for i in issues)
        has_dependent = (
            self.c.execute(
                """SELECT 1 FROM dependencies
                   WHERE workspace_id=? AND kind='prerequisite_task'
                     AND related_task_id=? AND status='open' LIMIT 1""",
                (self.ws, task["id"]),
            ).fetchone()
            is not None
        )
        belongs_to_milestone = bool(task["project_id"]) or has_dependent
        if (
            verdict == "passed"
            and ws_policy.governance_mode == "solo"
            and step_kind == "internal_step"
            and not has_high_issue
            and belongs_to_milestone
        ):
            self.event(
                task["id"],
                "step_verified",
                {
                    "reason": f"内部子步骤通过合规核验（{who_name}），自动解锁下游依赖",
                    "source_ref": review_id,
                },
                evidence,
                after={
                    "deliverable_id": did,
                    "review_id": review_id,
                    "step_kind": "internal_step",
                    "reviewer_id": self.actor.principal_id,
                    "reviewer_model": reviewer_model,
                },
            )
            unlocked_tasks = self._unlock_dependent_tasks(
                task["id"],
                source_ref=review_id,
                evidence=evidence,
                summary=(
                    f"内部子步骤「{task['title']}」已通过合规核验"
                    f"（{who_name} · {summary[:160]}）"
                ),
            )
            owner_notified = False
            if not rp.quiet_rework:
                self._enqueue_owner_notice(
                    task["id"],
                    format_review_notice(
                        task["title"],
                        job["deliverable_title"],
                        job["revision"],
                        who_name,
                        review_obj,
                        deliverable_id=did,
                        deliverable_summary=dlv_summary,
                        artifact_ref=job["artifact_ref"] or "",
                        submitter_name=sub_name,
                        one_click_hint=False,
                    ),
                    dedupe_key=f"dlv-rev:{review_id}",
                    kind="deliverable_reviewed",
                    extra={
                        "deliverable_id": did,
                        "review_id": review_id,
                        "verdict": verdict,
                        "step_verified": True,
                    },
                )
                owner_notified = True
            return owner_notified, True, unlocked_tasks

        one_click = verdict == "passed"
        suppress_per_item = (
            verdict == "passed"
            and acceptance_bucket == "batch_bucket"
            and rp.batch_low_risk_passed
        )
        owner_notified = False
        if not suppress_per_item:
            wt_rev_extra, wt_rev_line = self._worktree_notice_extra(task["id"])
            rev_msg = (
                format_review_notice(
                    task["title"],
                    job["deliverable_title"],
                    job["revision"],
                    who_name,
                    review_obj,
                    deliverable_id=did,
                    deliverable_summary=dlv_summary,
                    artifact_ref=job["artifact_ref"] or "",
                    submitter_name=sub_name,
                    one_click_hint=one_click,
                )
                + wt_rev_line
            )
            self._enqueue_owner_notice(
                task["id"],
                rev_msg,
                dedupe_key=f"dlv-rev:{review_id}",
                kind="deliverable_reviewed",
                extra={
                    "deliverable_id": did,
                    "review_id": review_id,
                    "verdict": verdict,
                    "acceptance_bucket": acceptance_bucket,
                    "review_tier": review_tier,
                    "keep_open": dlv_keep_open,
                    "one_click_accept": one_click,
                    "owner_decision_needed": verdict in ("passed", "conditional"),
                    **wt_rev_extra,
                },
            )
            owner_notified = True
        return owner_notified, False, []

    def op_executor_submit_review(self, op: dict, evidence: str) -> dict:
        """Independent reviewer submits a structured verification verdict on a deliverable."""
        from .executors import clear_active_run, review_assignment
        from .policy import load_workspace_policy
        from .reviews import (
            REVIEW_TIERS,
            REVIEW_VERDICTS,
            count_blocking_issues,
            count_checks,
            deliverable_submitter,
            has_real_verification_evidence,
            normalize_checks,
            normalize_evidence_cmds,
            normalize_issues,
            resolve_review_tier,
        )

        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = review_assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        did = job["deliverable_id"]
        task = self.task({"task_id": job["task_id"], "expected_version": job["version"]})
        submitter = deliverable_submitter(self.c, self.ws, did, task["id"])
        if submitter and submitter == self.actor.principal_id:
            raise Forbidden("the executor who produced a deliverable cannot review it")
        if job["review_executor_id"] != self.actor.principal_id:
            raise Forbidden("this review is assigned to a different reviewer")
        if job["deliverable_status"] not in ("SUBMITTED", "ACKNOWLEDGED"):
            raise InvalidOperation(
                f"deliverable is {job['deliverable_status']}, not awaiting review"
            )
        verdict = str(op.get("verdict") or "").strip().lower()
        if verdict not in REVIEW_VERDICTS:
            raise InvalidOperation(
                f"verdict must be one of {', '.join(REVIEW_VERDICTS)}", field="verdict"
            )
        summary = self.text(op.get("summary"), "summary", required=True)[:1200]
        boss_why = self.text(op.get("boss_why"), "boss_why")[:180]
        boss_what = self.text(op.get("boss_what"), "boss_what")[:260]
        boss_blocker = self.text(op.get("boss_blocker"), "boss_blocker")[:220]
        boss_verify = self.text(op.get("boss_verify"), "boss_verify")[:260]
        checks = normalize_checks(op.get("checks"))
        issues = normalize_issues(op.get("issues"))
        evidence_cmds = normalize_evidence_cmds(op.get("evidence_cmds"))
        report_ref = self.text(op.get("report_ref"), "report_ref")[:400]
        raw_model = op.get("reviewer_model")
        reviewer_model = (str(raw_model).strip()[:120] or None) if raw_model is not None else None
        review_id = self.new_id("rev")

        ws_policy = load_workspace_policy(self.c, self.ws)
        rp = ws_policy.review_policy
        dlv_meta = self.c.execute(
            "SELECT kind, risk_tier, keep_open FROM deliverables WHERE workspace_id=? AND id=?",
            (self.ws, did),
        ).fetchone()
        dlv_kind = dlv_meta["kind"] if dlv_meta and dlv_meta["kind"] else "general"
        dlv_risk = dlv_meta["risk_tier"] if dlv_meta and dlv_meta["risk_tier"] else "standard"
        dlv_keep_open = bool(dlv_meta and int(dlv_meta["keep_open"] or 0) == 1)
        raw_tier = str(op.get("review_tier") or "").strip().lower()
        review_tier = (
            raw_tier if raw_tier in REVIEW_TIERS else resolve_review_tier(dlv_kind, dlv_risk)
        )
        if (
            verdict == "passed"
            and review_tier == "deep"
            and rp.require_evidence_on_deep_pass
            and not has_real_verification_evidence(checks, evidence_cmds)
        ):
            raise InvalidOperation(
                "深度审单通过（passed）必须附带真实只读核验实证"
                "（evidence_cmds 或带 evidence 的 pass 检查项），禁止纯文字走过场",
                field="evidence_cmds",
            )
        blocking_cnt = count_blocking_issues(issues, checks)
        non_blocking_downgraded = False
        if (
            verdict == "failed"
            and rp.rework_only_on_blocking
            and blocking_cnt == 0
            and len(issues) > 0
        ):
            verdict = "passed"
            non_blocking_downgraded = True

        current_rework = int(job["rework_count"] or 0)
        self.c.execute(
            """INSERT INTO deliverable_reviews(id,workspace_id,deliverable_id,task_id,
                 deliverable_revision,reviewer_principal_id,reviewer_model,verdict,review_tier,
                 blocking_issues_count,evidence_cmds_json,summary,boss_why,boss_what,
                 boss_blocker,boss_verify,checks_json,issues_json,report_ref,source_ref,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                review_id,
                self.ws,
                did,
                task["id"],
                job["revision"],
                self.actor.principal_id,
                reviewer_model,
                verdict,
                review_tier,
                blocking_cnt,
                self.dumps(evidence_cmds),
                summary,
                boss_why,
                boss_what,
                boss_blocker,
                boss_verify,
                self.dumps(checks),
                self.dumps(issues),
                report_ref,
                job["id"],
                self.now,
            ),
        )
        self.c.execute(
            """UPDATE wake_events SET status='completed', host_run_ref=?, lease_until=NULL,
                 updated_at=? WHERE workspace_id=? AND id=?""",
            (f"review:{self.actor.principal_id}:done", self.now, self.ws, job["id"]),
        )
        clear_active_run(self.c, self.ws, job["id"])

        counts = count_checks(checks)
        new_dlv_status = "REVIEW_REQUIRED" if verdict == "failed" else job["deliverable_status"]
        has_executor = self._has_active_agent_executor(task["id"], include_paused=True)
        can_auto_rework = (
            verdict == "failed" and current_rework < rp.max_rework_rounds and has_executor
        )
        escalated = verdict == "failed" and not can_auto_rework
        new_rework_count = current_rework + 1 if can_auto_rework else current_rework
        if escalated or verdict == "conditional" or dlv_risk == "high":
            acceptance_bucket = "p0_pinned"
        elif verdict == "passed" and blocking_cnt == 0:
            acceptance_bucket = "batch_bucket"
        else:
            acceptance_bucket = "standard"

        self.c.execute(
            """UPDATE deliverables SET status=?, review_status=?, rework_count=?,
                 acceptance_bucket=?, version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (new_dlv_status, verdict, new_rework_count, acceptance_bucket, self.now, self.ws, did),
        )
        ev_id = self.event(
            task["id"],
            "deliverable_reviewed",
            {"reason": f"审核结论 {verdict}：{summary[:240]}", "source_ref": job["id"]},
            evidence,
            before={
                "review_status": job["review_status"],
                "status": job["deliverable_status"],
                "rework_count": current_rework,
            },
            after={
                "review_id": review_id,
                "deliverable_id": did,
                "revision": job["revision"],
                "verdict": verdict,
                "reviewer_model": reviewer_model,
                "counts": counts,
                "issue_count": len(issues),
                "report_ref": report_ref,
                "status": new_dlv_status,
                "rework_count": new_rework_count,
                "max_rework_rounds": rp.max_rework_rounds,
                "escalated": escalated,
            },
        )
        who_row = self.c.execute(
            "SELECT display_name FROM principals WHERE id=?", (self.actor.principal_id,)
        ).fetchone()
        who_name = who_row["display_name"] if who_row else self.actor.principal_id
        sub_name = ""
        if submitter:
            srow = self.c.execute(
                "SELECT display_name FROM principals WHERE id=?", (submitter,)
            ).fetchone()
            sub_name = srow["display_name"] if srow else submitter
        sub_ev = self.c.execute(
            """SELECT reason FROM task_events
               WHERE workspace_id=? AND kind='deliverable_submitted'
                 AND json_extract(after_json, '$.deliverable_id')=?
               ORDER BY recorded_at DESC, rowid DESC LIMIT 1""",
            (self.ws, did),
        ).fetchone()
        dlv_summary = (
            sub_ev["reason"] if sub_ev and sub_ev["reason"] else ""
        ) or self.latest_done_summary(task["done_summary"])
        review_obj = {
            "id": review_id,
            "verdict": verdict,
            "summary": summary,
            "boss_why": boss_why,
            "boss_what": boss_what,
            "boss_blocker": boss_blocker,
            "boss_verify": boss_verify,
            "checks": checks,
            "issues": issues,
            "counts": counts,
            "report_ref": report_ref,
            "reviewer_model": reviewer_model,
        }
        rework_wake_id = None
        step_verified = False
        unlocked_tasks: list[dict[str, Any]] = []
        if verdict == "failed":
            rework_wake_id, owner_notified = self._handle_failed_review_verdict(
                task=task,
                job=job,
                did=did,
                review_id=review_id,
                ev_id=ev_id,
                verdict=verdict,
                summary=summary,
                issues=issues,
                report_ref=report_ref,
                who_name=who_name,
                sub_name=sub_name,
                dlv_summary=dlv_summary,
                review_obj=review_obj,
                rp=rp,
                can_auto_rework=can_auto_rework,
                current_rework=current_rework,
                new_rework_count=new_rework_count,
                dlv_keep_open=dlv_keep_open,
                evidence=evidence,
            )
        else:
            owner_notified, step_verified, unlocked_tasks = (
                self._handle_non_failed_review_verdict(
                    task=task,
                    job=job,
                    did=did,
                    review_id=review_id,
                    verdict=verdict,
                    summary=summary,
                    issues=issues,
                    reviewer_model=reviewer_model,
                    who_name=who_name,
                    sub_name=sub_name,
                    dlv_summary=dlv_summary,
                    review_obj=review_obj,
                    ws_policy=ws_policy,
                    acceptance_bucket=acceptance_bucket,
                    review_tier=review_tier,
                    dlv_keep_open=dlv_keep_open,
                    evidence=evidence,
                )
            )
        return {
            "task_id": task["id"],
            "assignment_id": job["id"],
            "deliverable_id": did,
            "review_id": review_id,
            "verdict": verdict,
            "deliverable_status": new_dlv_status,
            "review_tier": review_tier,
            "acceptance_bucket": acceptance_bucket,
            "blocking_issues_count": blocking_cnt,
            "non_blocking_downgraded": non_blocking_downgraded,
            "counts": counts,
            "rework_count": new_rework_count,
            "max_rework_rounds": rp.max_rework_rounds,
            "escalated": escalated,
            "owner_notified": owner_notified,
            "step_verified": step_verified,
            "unlocked_tasks": unlocked_tasks,
            "rework_wake_event_id": rework_wake_id,
            "event_id": ev_id,
            "issues": issues,
            "executor_id": self.actor.principal_id,
        }

    def op_owner_confirm_and_close(self, op: dict, evidence: str) -> dict:
        """Lightweight owner-only final sign-off for a compliance-passed deliverable (ADR-0006)."""
        if self.role != "owner" or self.actor.source not in ("owner", "telegram", "cli"):
            raise Forbidden(
                "only the workspace owner via owner/telegram/cli may confirm and close deliverables"
            )
        if self.actor.source == "telegram":
            if evidence not in self.STRONG_EVIDENCE or not op.get("source_ref"):
                raise EvidenceRequired(
                    "telegram confirmation needs explicit_user evidence and source_ref"
                )
            self.cites_message(op, "confirm and close deliverable", sender=self.actor.principal_id)
        did = self.ref(op.get("deliverable_id"))
        if not isinstance(did, str) or not did.strip():
            raise InvalidOperation("deliverable_id is required", field="deliverable_id")
        row = self.c.execute(
            "SELECT * FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
        ).fetchone()
        if row is None:
            raise NotFound("deliverable not found")
        task = self.task(dict(op, task_id=row["task_id"]), check_version=("expected_version" in op))
        override_review = bool(op.get("override_review"))
        if row["status"] == "ACCEPTED":
            raise InvalidOperation("deliverable is already ACCEPTED", field="deliverable_id")
        allowed_statuses = (
            ("SUBMITTED", "ACKNOWLEDGED", "REVIEW_REQUIRED")
            if override_review
            else ("SUBMITTED", "ACKNOWLEDGED")
        )
        if row["status"] not in allowed_statuses:
            raise InvalidOperation(
                f"deliverable is {row['status']} and cannot be confirmed", field="deliverable_id"
            )
        allowed_reviews = (
            ("passed", "conditional", "failed") if override_review else ("passed", "conditional")
        )
        if row["review_status"] not in allowed_reviews:
            raise InvalidOperation(
                f"deliverable has not passed compliance review "
                f"(review_status={row['review_status']})",
                field="deliverable_id",
            )
        reason = self.text(op.get("reason"), "reason") or (
            "老板拍板放行并结案" if row["review_status"] != "passed" else "老板最终确认收货并结案"
        )
        source_ref = op.get("source_ref") or f"{self.actor.source}:confirm:{did}"
        ev_op = dict(op, reason=reason, source_ref=source_ref)

        self.c.execute(
            """UPDATE deliverables
               SET status='ACCEPTED', accepted_at=?, acceptance_source_ref=?,
                   version=version+1, updated_at=?
               WHERE workspace_id=? AND id=?""",
            (self.now, source_ref, self.now, self.ws, did),
        )
        self._supersede_deliverable_reviews(deliverable_id=did)
        after_payload: dict[str, Any] = {
            "deliverable_id": did,
            "status": "ACCEPTED",
            "review_status": row["review_status"],
            "acceptance_source_ref": source_ref,
            "accepted_at": self.now,
            "confirm_and_close": True,
        }
        if override_review and row["review_status"] == "failed":
            after_payload["review_override"] = True
        acc_ev_id = self.event(
            task["id"],
            "deliverable_accepted",
            ev_op,
            evidence,
            before={"status": row["status"], "review_status": row["review_status"]},
            after=after_payload,
        )
        marks = ",".join("?" * len(self.SETTLED_DELIVERABLES))
        remaining = [
            dict(r)
            for r in self.c.execute(
                f"""SELECT id, title, status FROM deliverables
                    WHERE workspace_id=? AND task_id=?
                      AND status NOT IN ({marks})
                    ORDER BY created_at, id""",
                (self.ws, task["id"], *self.SETTLED_DELIVERABLES),
            )
        ]
        closed, kept_ready, close_ev_id = False, False, None
        final_state = task["state"]
        unlocked_tasks: list[dict[str, Any]] = []
        is_milestone = bool(int(row["keep_open"] or 0) == 1) and not bool(op.get("force_close"))
        if not remaining and task["state"] != "DONE":
            if is_milestone:
                if task["state"] != "READY":
                    self.c.execute(
                        "UPDATE tasks SET state='READY' WHERE workspace_id=? AND id=?",
                        (self.ws, task["id"]),
                    )
                    close_ev_id = self.event(
                        task["id"],
                        "state_changed",
                        dict(ev_op, reason="阶段交付物已签收，任务保留为待办继续下一阶段"),
                        evidence,
                        before={"state": task["state"]},
                        after={
                            "state": "READY",
                            "confirmed_deliverable_id": did,
                            "kept_ready": True,
                        },
                    )
                self._pause_task_responsibility_for_owner_todo(
                    task["id"], "阶段交付物已签收，保留在待办队列"
                )
                kept_ready, final_state = True, "READY"
            else:
                self.c.execute(
                    "UPDATE tasks SET state='DONE', completed_at=? WHERE workspace_id=? AND id=?",
                    (self.now, self.ws, task["id"]),
                )
                self._close_task(task["id"], cancel_dependencies=False)
                close_ev_id = self.event(
                    task["id"],
                    "state_changed",
                    ev_op,
                    evidence,
                    before={"state": task["state"]},
                    after={"state": "DONE", "confirmed_deliverable_id": did},
                )
                closed, final_state = True, "DONE"
                unlocked_tasks = self._unlock_dependent_tasks(
                    task["id"],
                    source_ref=source_ref,
                    evidence=evidence,
                    summary=f"前置任务「{task['title']}」已验收结案",
                )
        return {
            "task_id": task["id"],
            "deliverable_id": did,
            "status": "ACCEPTED",
            "task_state": final_state,
            "closed": closed,
            "kept_ready": kept_ready,
            "remaining_pending": [r["id"] for r in remaining],
            "unlocked_tasks": unlocked_tasks,
            "channel": self.actor.source,
            "event_id": acc_ev_id,
            "close_event_id": close_ev_id,
        }

    def op_request_deliverable_triage(self, op: dict, evidence: str) -> dict:
        """Owner triggers a read-only Agent to audit pending deliverables for cleanup."""
        from .executors import POOL_REVIEW, roster
        from .reviews import pick_reviewer, workspace_review_policy

        del evidence
        self.owner_only("request deliverable triage", op)
        existing = self.c.execute(
            """SELECT id, wake_event_id FROM deliverable_triage_reports
               WHERE workspace_id=? AND status='pending' ORDER BY created_at DESC LIMIT 1""",
            (self.ws,),
        ).fetchone()
        if existing is not None:
            return {
                "report_id": existing["id"],
                "wake_event_id": existing["wake_event_id"],
                "already_pending": True,
            }
        first_dlv = self.c.execute(
            """SELECT d.task_id FROM deliverables d
               JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
               WHERE d.workspace_id=? AND d.status NOT IN ('ACCEPTED','REJECTED')
                 AND t.state NOT IN ('DONE','CANCELLED')
               ORDER BY d.updated_at DESC LIMIT 1""",
            (self.ws,),
        ).fetchone()
        if first_dlv is None:
            raise InvalidOperation("当前没有待验收的交付物，无需体检")
        rp = workspace_review_policy(self.c, self.ws)
        pool_cands = rp.project_device_priorities.get(
            POOL_REVIEW
        ) or rp.project_device_priorities.get("__reviewer__")
        reviewer_id = pick_reviewer(
            self.c,
            self.ws,
            exclude_principal=None,
            preferred=op.get("reviewer_id"),
            priority_candidates=pool_cands,
            now=self.now,
        )
        if reviewer_id is None:
            raise InvalidOperation("还没有注册可用的审核 Agent（请先 register-executor reviewer）")
        report_id = self.new_id("trg")
        wake_id = self.new_id("wake")
        target_pool = POOL_REVIEW if reviewer_id == POOL_REVIEW else None
        actual_reviewer = reviewer_id
        if reviewer_id == POOL_REVIEW:
            cands = roster(self.c, self.ws)
            actual_reviewer = cands[0][0] if cands else "reviewer"
        self.c.execute(
            """INSERT INTO deliverable_triage_reports(id,workspace_id,wake_event_id,
                 reviewer_principal_id,status,summary,recommendations_json,created_at)
               VALUES(?,?,?,?,'pending','','[]',?)""",
            (report_id, self.ws, wake_id, actual_reviewer, self.now),
        )
        self.c.execute(
            """INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,
                 source_ref,deferred_ref,status,target_pool,created_at,updated_at)
               VALUES(?,?,?,'workbench.triage',?,'responsibility_changed',?,?,'pending',?,?,?)""",
            (
                wake_id,
                self.ws,
                first_dlv["task_id"],
                f"triage:{report_id}",
                op.get("source_ref") or f"owner-triage:{report_id}",
                report_id,
                target_pool,
                self.now,
                self.now,
            ),
        )
        return {"report_id": report_id, "wake_event_id": wake_id, "reviewer_id": actual_reviewer}

    def op_executor_submit_triage(self, op: dict, evidence: str) -> dict:
        """Lightweight triage Agent submits structured obsolete/mergeable/accept recommendations."""
        from .executors import clear_active_run, triage_assignment

        del evidence
        if self.actor.source != "executor":
            raise Forbidden("use the registered executor channel")
        job = triage_assignment(self.c, self.actor, op.get("assignment_id"), now=self.now)
        report_id = job["report_id"]
        summary = self.text(op.get("summary"), "summary", required=True)[:600]
        raw_recs = op.get("recommendations")
        if not isinstance(raw_recs, list):
            raise InvalidOperation("recommendations must be a list", field="recommendations")
        allowed_actions = ("merge", "supersede", "accept", "keep")
        clean_recs: list[dict[str, str]] = []
        for entry in raw_recs[:60]:
            if not isinstance(entry, dict):
                continue
            did = str(entry.get("deliverable_id") or "").strip()
            tid = str(entry.get("task_id") or "").strip()
            act = str(entry.get("action") or "keep").strip().lower()
            if not did or act not in allowed_actions:
                continue
            if not tid:
                drow = self.c.execute(
                    "SELECT task_id FROM deliverables WHERE workspace_id=? AND id=?", (self.ws, did)
                ).fetchone()
                tid = drow["task_id"] if drow else ""
            if not tid:
                continue
            clean_recs.append(
                {
                    "deliverable_id": did,
                    "task_id": tid,
                    "action": act,
                    "target_task_id": str(entry.get("target_task_id") or "").strip(),
                    "reason": str(entry.get("reason") or "").strip()[:200],
                }
            )
        raw_model = op.get("reviewer_model")
        reviewer_model = (str(raw_model).strip()[:120] or None) if raw_model is not None else None
        self.c.execute(
            """UPDATE deliverable_triage_reports
               SET status='open', summary=?, recommendations_json=?, reviewer_model=?,
                   reviewer_principal_id=?, completed_at=?
               WHERE workspace_id=? AND id=?""",
            (
                summary,
                self.dumps(clean_recs),
                reviewer_model,
                self.actor.principal_id,
                self.now,
                self.ws,
                report_id,
            ),
        )
        self.c.execute(
            """UPDATE wake_events SET status='completed', host_run_ref=?, lease_until=NULL,
                 updated_at=? WHERE workspace_id=? AND id=?""",
            (
                f"review:{self.actor.principal_id}:triage:{report_id}:done",
                self.now,
                self.ws,
                job["id"],
            ),
        )
        clear_active_run(self.c, self.ws, job["id"])
        self._enqueue_owner_notice(
            job["task_id"],
            f"[待验收批量体检完成]\n{summary}\n打开 WorkBench 首页即可一键执行推荐清理。",
            dedupe_key=f"triage-done:{report_id}",
            kind="triage_ready",
        )
        return {"report_id": report_id, "recommendation_count": len(clean_recs), "status": "open"}

    def op_resolve_triage_report(self, op: dict, evidence: str) -> dict:
        del evidence
        self.owner_only("resolve triage report", op)
        rid = str(op.get("report_id") or "").strip()
        new_st = str(op.get("status") or "dismissed").strip().lower()
        if new_st not in ("applied", "dismissed"):
            raise InvalidOperation("status must be applied or dismissed", field="status")
        row = self.c.execute(
            "SELECT id, wake_event_id FROM deliverable_triage_reports "
            "WHERE workspace_id=? AND id=?",
            (self.ws, rid),
        ).fetchone()
        if row is None:
            raise NotFound("triage report not found")
        self.c.execute(
            "UPDATE deliverable_triage_reports SET status=?, resolved_at=? "
            "WHERE workspace_id=? AND id=?",
            (new_st, self.now, self.ws, rid),
        )
        if row["wake_event_id"]:
            self.c.execute(
                """UPDATE wake_events SET status='completed', lease_until=NULL, updated_at=?
                   WHERE workspace_id=? AND id=? AND status IN ('pending','leased')""",
                (self.now, self.ws, row["wake_event_id"]),
            )
        return {"report_id": rid, "status": new_st}
