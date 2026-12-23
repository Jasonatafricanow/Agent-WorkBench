"""Local HTTP service for the Agent Host and a read-only dashboard.

- `/v1/*` (POST, JSON): only the Host may call it, with `Authorization: Bearer
  $WORKBENCH_HOST_TOKEN`. The acting person/agent is passed as a verified
  transport identity (`provider`, `bot_id`, `external_user_id`) and resolved
  here; the Host cannot name a principal or role directly.
- `/` dashboard (GET): read-only owner view behind HTTP Basic auth with
  `$WORKBENCH_DASHBOARD_TOKEN`; it can never write.

Bind to localhost / a private network (Tailscale); this is not an Internet API.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from . import executors, http_owner_actions, views, worktrees
from .approvals import ApprovalService
from .contracts import ActorContext
from .dispatcher import Dispatcher
from .errors import ConflictError, Forbidden, InvalidOperation, NotFound, WorkbenchError
from .http_owner_actions import (
    _PWA_ICON_SVG,
    MAX_OWNER_FILE_BYTES,
    _event_dict,
    _is_allowed_origin,
    _origin_hostname,
    _pwa_icon_png,
    _safe_upload_filename,
    _sanitize_executor_attachments,
    _strip_base,
    workbench_error_http_status,
)
from .identity import (
    SqlIdentityProvider,
    finish_inbound,
    record_edit,
    record_inbound,
    record_outbound_card,
    record_retract,
)
from .insights import schedule_load, stagnation
from .outboxes import DeliveryOutbox, MemoryPointerQueue
from .panel_base import url_for
from .runtime_bridge import HostOutcome
from .scheduler import fire_due, observe_watch
from .storage import connect, utc_now
from .task_service import SqliteTaskService

__all__ = [
    "MAX_OWNER_FILE_BYTES",
    "WorkbenchApp",
    "_PWA_ICON_SVG",
    "_event_dict",
    "_is_allowed_origin",
    "_origin_hostname",
    "_pwa_icon_png",
    "_safe_upload_filename",
    "_sanitize_executor_attachments",
    "_strip_base",
    "make_handler",
    "make_status_handler",
    "serve",
]


class WorkbenchApp:
    def __init__(self, database: str | Path, *, host_token: str, dashboard_token: str | None = None,
                 dashboard_workspace: str | None = None, dashboard_principal: str | None = None,
                 clock: Callable[[], str] = utc_now, life_adapter=None, status_token: str | None = None,
                 owner_token: str | None = None, companion_token: str | None = None, companion_bot_id: str = "companion",
                 requester_tokens: dict[str, str] | None = None,
                 mrmem_url: str | None = None, mrmem_token: str | None = None,
                 statebar_url: str | None = None, statebar_token: str | None = None,
                 bus_url: str | None = None, bus_token: str | None = None):
        if not host_token or len(host_token) < 16:
            raise ValueError("WORKBENCH_HOST_TOKEN must be set (16+ chars)")
        self.db = str(database)
        self.host_token, self.dashboard_token = host_token, dashboard_token
        self.dashboard_actor = (ActorContext(dashboard_workspace, dashboard_principal, "owner", "dashboard")
                                if dashboard_token and dashboard_workspace and dashboard_principal else None)
        self.clock = clock
        self.life = life_adapter  # LifeStateAdapter for the owner's Life view only; never on the Host API
        # Read-only token for workbench.status.v1 (desktop indicator); too short counts as not configured.
        self.status_token = status_token if status_token and len(status_token) >= 24 else None
        self.host_seen_at: float | None = None  # wall time of the Host's last authenticated call
        # The owner in person (DEV_LOG rule 9): the owner token signs in to the dashboard with write forms.
        # Same workspace and principal as the dashboard, actor source "owner" (direct, no chat in between).
        self.owner_token = owner_token if owner_token and len(owner_token) >= 16 else None
        self.owner_actor = (ActorContext(dashboard_workspace, dashboard_principal, "owner", "owner")
                            if self.owner_token and dashboard_workspace and dashboard_principal else None)
        self.requester_tokens = {
            pid.strip(): tok.strip()
            for pid, tok in (requester_tokens or {}).items()
            if pid and pid.strip() and tok and len(tok.strip()) >= 16
        }
        # A companion agent of the owner: task tools and inbound recording only, under its own bot id,
        # never the Host's wake/approval/delivery routes, and it does not count as the work bot being online.
        self.companion_token = companion_token if companion_token and len(companion_token) >= 24 else None
        self.companion_bot_id = companion_bot_id
        self.tasks = SqliteTaskService(self.db, clock=clock)
        self.identities = SqlIdentityProvider(self.db)
        self.approvals = ApprovalService(self.db, clock=clock)
        from .memory_bridge import MemoryBridge
        from .statebar_bridge import StatebarBridge
        self.delivery = DeliveryOutbox(self.db, clock=clock)
        self.memory = MemoryPointerQueue(self.db, clock=clock)
        self.memory_bridge = MemoryBridge(self.db, mrmem_url=mrmem_url, mrmem_token=mrmem_token, clock=clock)
        self.statebar_bridge = StatebarBridge(
            statebar_url=statebar_url,
            statebar_token=statebar_token,
            bus_url=bus_url,
            bus_token=bus_token,
            database=self.db,
            clock=clock,
        )
        self.dispatcher = Dispatcher(self.db, host=None, clock=clock)  # Host pulls; no push port here

    # ----------------------------------------------------------------- routing
    def actor(self, body: dict) -> ActorContext:
        ident = body.get("identity") or {}
        return self.identities.resolve_authenticated(
            provider=str(ident.get("provider", "")), connection_id=str(ident.get("bot_id", "")),
            external_user_id=str(ident.get("external_user_id", "")), workspace_id=str(body.get("workspace_id", "")))

    def handle(self, path: str, body: dict) -> Any:
        now = self.clock()
        ws = body.get("workspace_id")
        routes: dict[str, Callable[[], Any]] = {
            "/v1/intake/inbound": lambda: record_inbound(self.db, clock=self.clock, **{k: body[k] for k in (
                "workspace_id", "platform", "bot_id", "update_id", "chat_id", "message_id",
                "external_user_id", "raw_source_ref")}, handled_inline=bool(body.get("handled_inline", True)),
                attachments=body.get("attachments"),
                reply_to_message_id=body.get("reply_to_message_id")),
            "/v1/intake/outbound_card": lambda: record_outbound_card(
                self.db, clock=self.clock, workspace_id=ws,
                platform=str(body.get("platform", "")), bot_id=str(body.get("bot_id", "")),
                chat_id=str(body.get("chat_id", "")), message_id=str(body.get("message_id", "")),
                kind=str(body.get("kind", "plain")), task_id=body.get("task_id"),
                human_request_id=body.get("human_request_id"), approval_id=body.get("approval_id"),
                assignment_id=body.get("assignment_id"), delivery_id=body.get("delivery_id"),
                deliverable_id=body.get("deliverable_id")),
            "/v1/intake/edited": lambda: record_edit(self.db, clock=self.clock, **{k: body[k] for k in (
                "workspace_id", "platform", "bot_id", "update_id", "chat_id", "message_id",
                "external_user_id", "raw_source_ref")}),
            "/v1/intake/retracted": lambda: record_retract(self.db, clock=self.clock, **{k: body[k] for k in (
                "workspace_id", "platform", "bot_id", "update_id", "chat_id", "message_id",
                "raw_source_ref")}, external_user_id=body.get("external_user_id")),
            "/v1/companion/message": lambda: self.companion_message(body),
            "/v1/intake/finish":lambda: finish_inbound(self.db, workspace_id=ws, inbox_id=body["inbox_id"],
                                                        ok=bool(body.get("ok")), clock=self.clock),
            "/v1/tools/list_tasks": lambda: self.tasks.overview(actor=self.actor(body), limit=int(body.get("limit", 50))),
            "/v1/tools/get_task": lambda: self.tasks.read(actor=self.actor(body), task_id=body.get("task_id")),
            "/v1/tools/change_tasks": lambda: self.tasks.apply(actor=self.actor(body),
                                                               idempotency_key=body.get("idempotency_key"),
                                                               operations=body.get("operations")),
            "/v1/tools/whats_new": lambda: self.tasks.changes_since(actor=self.actor(body),
                                                                    view=body.get("view", "agent"),
                                                                    mark_seen=bool(body.get("mark_seen", True))),
            "/v1/evaluate_action": lambda: self.tasks.evaluate_action(
                actor=self.actor(body), task_id=body.get("task_id"), action=body.get("action"),
                triggered_conditions=body.get("triggered_conditions") or [], recipient_id=body.get("recipient_id")),
            "/v1/insights/stagnation": lambda: stagnation(self.db, actor=self.actor(body), now=now),
            "/v1/insights/schedule_load": lambda: schedule_load(self.db, actor=self.actor(body), now=now),
            "/v1/views/calendar": lambda: views.calendar(
                self.db, actor=self.actor(body), start=body["start"], end=body["end"],
                project_id=body.get("project_id"), requester_id=body.get("requester_id")),
            "/v1/views/timeline": lambda: views.timeline(
                self.db, actor=self.actor(body), start=body["start"], end=body["end"],
                project_id=body.get("project_id"), requester_id=body.get("requester_id"),
                limit=body.get("limit", 300)),
            "/v1/views/projects": lambda: views.projects(
                self.db, actor=self.actor(body), project_id=body.get("project_id"),
                requester_id=body.get("requester_id")),
            "/v1/wake/claim": lambda: self._claim(ws, int(body.get("lease_seconds", 600))),
            "/v1/wake/settle": lambda: self.dispatcher.settle(ws, body["event_id"], HostOutcome(
                body["status"], body["run_ref"], body.get("session_ref"), body.get("deferred_ref"))),
            "/v1/approvals/request": lambda: self.approvals.request(
                host_actor=self.actor(body), wake_event_id=body["wake_event_id"], tool_name=body["tool_name"],
                tool_input=body.get("tool_input"), summary=body["summary"],
                host_deferred_ref=body["host_deferred_ref"], expires_at=body["expires_at"],
                task_id=body.get("task_id"), approver_id=None),
            "/v1/approvals/decide": lambda: self.approvals.decide(
                approver=self.actor(body), approval_id=body["approval_id"], approve=body.get("approve"),
                source_ref=body.get("source_ref", "")),
            "/v1/tools/record_approval": lambda: self.approvals.record_external(
                approver=self.actor(body), recorded_by=str((body.get("identity") or {}).get("bot_id", "")),
                system=body.get("system"), action=body.get("action"), subject_ref=body.get("subject_ref"),
                payload_digest=body.get("payload_digest"), source_ref=body.get("source_ref"),
                decided_at=body.get("decided_at"), issued_at=body.get("issued_at")),
            "/v1/tools/record_credential_use": lambda: self.approvals.record_credential_use(
                owner=self.actor(body), recorded_by=str((body.get("identity") or {}).get("bot_id", "")),
                item_ref=body.get("item_ref"), item_kind=body.get("item_kind"), host=body.get("host"),
                field=body.get("field"), item_tail=body.get("item_tail"), item_owner=body.get("item_owner"),
                approval_ref=body.get("approval_ref"), session_ref=body.get("session_ref")),
            "/v1/approvals/consume": lambda: self.approvals.consume(
                workspace_id=ws, tool_name=body["tool_name"], tool_input=body.get("tool_input"),
                session_ref=body.get("session_ref", ""), task_id=body.get("task_id")),
            "/v1/wake/unknown": lambda: self.dispatcher.unknown(ws),
            "/v1/delivery/enqueue": lambda: self.delivery.enqueue(
                workspace_id=ws, recipient_id=body["recipient_id"], channel=body.get("channel", "telegram"),
                payload=body.get("payload") or {}, dedupe_key=body["dedupe_key"], task_id=body.get("task_id"),
                reminder_id=body.get("reminder_id")),
            "/v1/delivery/claim": lambda: self.delivery.claim(workspace_id=ws, limit=int(body.get("limit", 10))),
            "/v1/delivery/item": lambda: self._delivery_item(ws, body),
            "/v1/delivery/settle": lambda: self.delivery.settle(
                workspace_id=ws, delivery_id=body["delivery_id"], status=body["status"],
                provider_message_id=body.get("provider_message_id"),
                delivered_at=body.get("delivered_at"),
                fail_reason=body.get("fail_reason"),
                retry_after_seconds=body.get("retry_after_seconds"),
                consume_attempt=bool(body.get("consume_attempt", True))),
            "/v1/delivery/callbacks/flush": lambda: self._flush_delivery_callbacks(body),
            "/v1/delivery/report": lambda: self.delivery.report(workspace_id=ws),
            "/v1/memory/authorize": lambda: self._memory_authorize(body),
            "/v1/memory/enqueue": lambda: self.memory.enqueue(
                workspace_id=ws, task_event_id=body["task_event_id"], scope=body.get("scope", "workspace"),
                source_ref=body["source_ref"]),
            "/v1/memory/claim": lambda: self.memory.claim(workspace_id=ws),
            "/v1/memory/settle": lambda: self.memory.settle(workspace_id=ws, pointer_id=body["pointer_id"],
                                                            status=body["status"]),
            "/v1/memory/replay": lambda: self.memory_bridge.replay_pending(limit=int(body.get("limit", 20))),
            "/v1/tools/memory_search": lambda: self.memory_bridge.search(
                self.actor(body), query=body.get("query", ""), limit=int(body.get("limit", 5)),
                mode=body.get("mode", "auto"),
                include_spans=bool(body.get("include_spans", False))),
            "/v1/tools/memory_tree": lambda: self.memory_bridge.tree_mount(
                self.actor(body),
                scope=body.get("scope"),
                profile_mode=str(body.get("profile_mode") or "work"),
                stable_key=body.get("stable_key"),
                module_hints=body.get("module_hints"),
                query=str(body.get("query") or ""),
                include_analogies=bool(body.get("include_analogies", True)),
                include_frontier=bool(body.get("include_frontier", True)),
                include_tentative_run_id=body.get("include_tentative_run_id"),
                max_contracts=int(body.get("max_contracts", 12)),
                max_scars=int(body.get("max_scars", 8)),
                max_frontier=int(body.get("max_frontier", 6)),
                as_of=body.get("as_of"),
            ),
            "/v1/tools/memory_write": lambda: self.memory_bridge.write(
                self.actor(body), summary=body.get("summary", ""), idempotency_key=body["idempotency_key"],
                task_id=body.get("task_id"), assignment_id=body.get("assignment_id"),
                session_id=body.get("session_id"), source_ref=body.get("source_ref"),
                source_kind=body.get("source_kind"),
                facets=body.get("facets"),
                standing=bool(body.get("standing", False)),
                occurred_at_hint=body.get("occurred_at_hint"),
                inline_proposal=body.get("inline_proposal"),
                after_sb_ids=body.get("after_sb_ids"),
                updates_sb_ids=body.get("updates_sb_ids"),
                contradicts_sb_ids=body.get("contradicts_sb_ids"),
            ),
            "/v1/timers/fire": lambda: fire_due(self.db, now=now),
            "/v1/notices/sweep": lambda: __import__("workdesk.notices", fromlist=["sweep"]).sweep(self.db, now=now),
            "/v1/imports/rows": lambda: __import__("workdesk.imports", fromlist=["import_rows"]).import_rows(
                self.db, actor=self.actor(body), source_name=body["source_name"], period=body["period"],
                rows=body["rows"], clock=self.clock),
            "/v1/watches/observe": lambda: observe_watch(
                self.db, workspace_id=ws, watch_id=body["watch_id"], observed_value=str(body["observed_value"]),
                source_ref=body["source_ref"], now=now),
            "/v1/executor/runs": lambda: self._executor_runs(body, now=now),
            "/v1/executor/control": lambda: self._executor_control(body, now=now),
            "/v1/worktrees/list": lambda: self._worktrees_list(body),
            "/v1/worktrees/request": lambda: self._worktrees_request(body, now=now),
            "/v1/executor/route": lambda: executors.select_best_executor(
                self.db, ws,
                project_title=body.get("project_title"),
                project_id=body.get("project_id"),
                preferred_order=body.get("preferred_order"),
                exclude_principal=body.get("exclude_principal"),
                require_repo=body.get("require_repo"),
                required_runtime=body.get("required_runtime"),
                pool=body.get("pool"),
                now=now,
            ),
            "/v1/executor/patrol": lambda: __import__("workdesk.patrol", fromlist=["patrol_workspace"]).patrol_workspace(
                self.db, ws, now=now,
                idle_threshold_s=int(body.get("idle_threshold_s", 900)),
                repeat_threshold=int(body.get("repeat_threshold", 5)),
                auto_intervene=bool(body.get("auto_intervene", True)),
            ),
            "/v1/pipeline/trace": lambda: __import__("workdesk.pipeline_query", fromlist=["pipeline_trace"]).pipeline_trace(
                self.db,
                self.memory_bridge,
                self.actor(body),
                body,
                statebar_fetcher=lambda q: self.statebar_bridge.fetch_snapshot(q),
                now=now,
            ),
            "/v1/pipeline/explain": lambda: __import__("workdesk.pipeline_query", fromlist=["pipeline_explain"]).pipeline_explain(
                self.db,
                self.actor(body),
                body,
                statebar_snapshot=(
                    self.statebar_bridge.fetch_snapshot("")
                    if str(body.get("subject_kind") or "").strip().lower() == "notice"
                    else None
                ),
                now=now,
            ),
            "/v1/pipeline/export_timeline": lambda: __import__("workdesk.pipeline_query", fromlist=["pipeline_export_timeline"]).pipeline_export_timeline(
                self.db,
                self.memory_bridge,
                self.actor(body),
                body,
                now=now,
            ),
            "/v1/statebar/push": lambda: self.statebar_bridge.set_pushed_snapshot(
                body.get("snapshot") if isinstance(body.get("snapshot"), dict) else body,
                ttl_seconds=float(body.get("ttl_seconds", 180)),
            ),
            "/v1/statebar/dnd": lambda: self.statebar_bridge.read_dnd_state(),
            "/v1/triage/full_packet": lambda: __import__("workdesk.full_triage", fromlist=["build_full_domain_triage_packet"]).build_full_domain_triage_packet(
                self.db,
                self.memory_bridge,
                self.actor(body),
                statebar_fetcher=lambda q: self.statebar_bridge.fetch_snapshot(q),
                stale_days=int(body.get("stale_days", 2)),
                limit=int(body.get("limit", 25)),
                now=now,
            ),
            "/v1/triage/full_submit": lambda: __import__("workdesk.full_triage", fromlist=["submit_full_domain_triage"]).submit_full_domain_triage(
                self.db,
                self.actor(body),
                body,
                now=now,
            ),
        }
        if path not in routes:
            raise LookupError(path)
        try:
            return routes[path]()
        except KeyError as exc:
            raise InvalidOperation(f"missing field {exc}") from exc

    def _delivery_item(self, workspace_id: str, body: dict) -> dict:
        """Return full & collapsed Telegram representations of a persisted outbox item for on-demand expand."""
        from .outbox_dispatcher import (
            build_collapsed_telegram_text,
            build_telegram_reply_markup,
            format_telegram_text,
        )
        did = str(body.get("delivery_id") or "").strip()
        if not did:
            raise InvalidOperation("delivery_id is required", field="delivery_id")
        item = self.delivery.get_item(workspace_id=workspace_id, delivery_id=did)
        if item is None:
            raise NotFound("delivery item not found")
        payload = item.get("payload") or {}
        raw_text = str(payload.get("text") or "").strip()
        tid = item.get("task_id")
        return {
            "delivery_id": did,
            "task_id": tid,
            "status": item.get("status"),
            "full_text": format_telegram_text(payload, raw_text),
            "collapsed_text": build_collapsed_telegram_text(payload, raw_text),
            "expanded_markup": build_telegram_reply_markup(payload, task_id=tid, outbox_id=did, collapsed=False),
            "collapsed_markup": build_telegram_reply_markup(payload, task_id=tid, outbox_id=did, collapsed=True),
        }

    def _flush_delivery_callbacks(self, body: dict) -> dict:
        from .outboxes import flush_delivery_callbacks
        mr_url = (body.get("mr_url") or os.environ.get("MR_HTTP_URL") or "").strip()
        mr_token = (body.get("mr_token") or os.environ.get("MR_HTTP_TOKEN") or "").strip() or None
        limit = int(body.get("limit", 20))
        return flush_delivery_callbacks(
            self.db,
            mr_url=mr_url,
            mr_token=mr_token,
            limit=limit,
            clock=self.clock,
        )

    def _claim(self, ws: str, lease_seconds: int) -> dict | None:
        event = _event_dict(self.dispatcher.claim(ws, lease_seconds=lease_seconds))
        if event is not None:  # an approval decision points back at the blocked Host session
            from .storage import connect
            from contextlib import closing
            with closing(connect(self.db)) as conn:
                row = conn.execute("SELECT deferred_ref FROM wake_events WHERE workspace_id=? AND id=?",
                                   (ws, event["event_id"])).fetchone()
            event["deferred_ref"] = row["deferred_ref"] if row else None
            with closing(connect(self.db)) as conn:
                # Who a fired reminder is for (team members only; outsiders get fixed-text follow-ups,
                # never a model Run's reply) and which Agent currently executes the task.
                rem = conn.execute(
                    """SELECT r.recipient_principal_id FROM reminders r JOIN memberships m
                         ON m.workspace_id=r.workspace_id AND m.principal_id=r.recipient_principal_id
                       WHERE r.workspace_id=? AND r.id=? AND m.role IN ('owner','editor')""",
                    (ws, event["origin_event_id"])).fetchone() if event["origin"] == "workbench.timer" else None
                resp = conn.execute(
                    "SELECT current_executor_id FROM task_responsibilities WHERE workspace_id=? AND task_id=? AND status='active'",
                    (ws, event["task_id"])).fetchone() if event["task_id"] else None
            event["recipient_id"] = rem["recipient_principal_id"] if rem else None
            event["executor_id"] = resp["current_executor_id"] if resp else None
        return event

    def _memory_authorize(self, body: dict) -> dict:
        """Work memory is a USER-scope like any other: only principals with an explicit grant
        may search or write it. A requester has none unless the owner grants one."""
        from .user_context import SqlMemoryGrantChecker
        actor = self.actor(body)
        action = body.get("action")
        try:
            SqlMemoryGrantChecker(self.db).assert_allowed(
                principal_id=actor.principal_id, workspace_id=actor.workspace_id,
                user_id=f"workbench:{actor.workspace_id}", action=action)
        except PermissionError as exc:
            raise Forbidden("memory access denied") from exc
        return {"allowed": True, "memory_user_id": f"workbench:{actor.workspace_id}"}

    def check_host(self, header: str | None, *, worker: str | None = None) -> bool:
        expected = f"Bearer {self.host_token}"
        ok = bool(header) and hmac.compare_digest(header, expected)
        if ok and (worker or "").strip().lower() != "delivery-outbox":
            self.host_seen_at = time.time()  # Host liveness for the status indicator (cron delivery worker excluded)
        return ok

    def check_status(self, header: str | None) -> bool:
        return bool(self.status_token and header) and hmac.compare_digest(header, f"Bearer {self.status_token}")

    def status(self) -> dict:
        from .status import build_status
        return build_status(
            self.tasks, self.dashboard_actor,
            generated_at=self.clock(), host_seen_at=self.host_seen_at, database=self.db,
        )

    def check_dashboard(self, header: str | None) -> str | None:
        """'owner', 'viewer', 'requester:<principal_id>', or None."""
        if not self.dashboard_actor or not header or not header.startswith("Basic "):
            return None
        try:
            _, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except Exception:  # noqa: BLE001
            return None
        if self.owner_actor and hmac.compare_digest(password, self.owner_token):
            return "owner"
        if hmac.compare_digest(password, self.dashboard_token):
            return "viewer"
        for pid, tok in self.requester_tokens.items():
            if hmac.compare_digest(password, tok):
                return f"requester:{pid}"
        return None

    COMPANION_ROUTES = frozenset({"/v1/tools/list_tasks", "/v1/tools/get_task", "/v1/tools/change_tasks",
                                  "/v1/tools/whats_new", "/v1/companion/message", "/v1/tools/record_approval",
                                  "/v1/tools/record_credential_use", "/v1/approvals/decide",
                                  "/v1/tools/memory_search", "/v1/tools/memory_write",
                                  "/v1/delivery/item", "/v1/pipeline/trace", "/v1/pipeline/explain",
                                  "/v1/pipeline/export_timeline",
                                  "/v1/triage/full_packet", "/v1/triage/full_submit",
                                  "/v1/executor/runs", "/v1/executor/control",
                                  "/v1/worktrees/list", "/v1/worktrees/request"})

    def _executor_runs(self, body: dict, *, now: str) -> dict:
        ws = body.get("workspace_id")
        roster_actor = ActorContext(ws, "host", "owner", "host")
        if body.get("identity"):
            actor = self.actor(body)
            if actor.role not in ("owner", "editor"):
                raise Forbidden("only owner or editor may inspect active executor runs")
            roster_actor = actor
        roster = executors.roster_details(self.db, roster_actor, now=now)
        exec_list = [
            {
                "executor_id": a["principal_id"],
                "display_name": a["display_name"],
                "device_label": a["device_label"],
                "online": a["online"],
                "wake_enabled": a["wake_enabled"],
                "runner_status": a["runner_status"],
                "repos": [r.get("name") for r in (a.get("repos") or []) if isinstance(r, dict) and r.get("name")],
            }
            for a in (roster.get("agents") or [])
        ]
        return {
            "runs": executors.list_active_runs(
                self.db, ws, now=now,
                idle_threshold_s=int(body.get("idle_threshold_s", 900)),
                repeat_threshold=int(body.get("repeat_threshold", 5)),
            ),
            "executors": exec_list,
            "recent_failures": executors.list_recent_failures(
                self.db, ws, now=now,
                within_hours=int(body.get("failure_window_hours", 24)),
                limit=int(body.get("failure_limit", 20)),
            ),
        }

    def _executor_control(self, body: dict, *, now: str) -> dict:
        ws = body.get("workspace_id")
        requested_by = str(body.get("requested_by") or "").strip()
        if body.get("identity"):
            actor = self.actor(body)
            if actor.role != "owner":
                raise Forbidden("only owner may control executor runs")
            if not requested_by:
                bot_id = str((body.get("identity") or {}).get("bot_id") or "companion").strip()
                requested_by = f"companion:{bot_id}:{actor.principal_id}"
        return executors.issue_run_control(
            self.db, ws,
            assignment_id=body["assignment_id"],
            action=body["action"],
            reason=str(body.get("reason") or ""),
            requested_by=requested_by or "coordinator",
            now=now,
        )

    def _worktrees_list(self, body: dict) -> dict:
        ws = body.get("workspace_id")
        if body.get("identity"):
            actor = self.actor(body)
            if actor.role not in ("owner", "editor"):
                raise Forbidden("only owner or editor may inspect task worktrees")
        return {
            "worktrees": worktrees.list_task_worktrees(
                self.db,
                ws,
                task_id=str(body.get("task_id") or "").strip() or None,
                host_id=str(body.get("host_id") or "").strip() or None,
                include_pruned=bool(body.get("include_pruned", False)),
            )
        }

    def _resolve_owner_actor(self, workspace_id: str = "") -> ActorContext | None:
        return http_owner_actions.resolve_owner_actor(self, workspace_id)

    def _worktrees_request(self, body: dict, *, now: str) -> dict:
        return http_owner_actions.worktrees_request(self, body, now=now)

    def auto_close_task_after_worktree_merge(self, wt_row: dict[str, Any]) -> None:
        http_owner_actions.auto_close_task_after_worktree_merge(self, wt_row)

    def _owner_wt_accept_and_merge(self, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        return http_owner_actions.owner_wt_accept_and_merge(self, **kwargs)

    def _owner_wt_reassign(self, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        return http_owner_actions.owner_wt_reassign(self, **kwargs)

    def _execute_owner_worktree_action(self, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        return http_owner_actions.execute_owner_worktree_action(self, **kwargs)

    def check_companion(self, header: str | None, path: str, body: dict) -> bool:
        """The companion token only reaches its routes, and only as its own bot (identity or inbound bot_id)."""
        if not self.companion_token or not header or path not in self.COMPANION_ROUTES:
            return False
        if not hmac.compare_digest(header, f"Bearer {self.companion_token}"):
            return False
        if path in ("/v1/delivery/item", "/v1/pipeline/trace", "/v1/pipeline/explain",
                    "/v1/pipeline/export_timeline",
                    "/v1/triage/full_packet", "/v1/triage/full_submit"):
            bot = (body.get("identity") or {}).get("bot_id") or body.get("bot_id")
        elif path.startswith("/v1/tools/") or path in (
            "/v1/approvals/decide", "/v1/executor/runs", "/v1/executor/control",
            "/v1/worktrees/list", "/v1/worktrees/request",
        ):
            bot = (body.get("identity") or {}).get("bot_id")
        else:
            bot = body.get("bot_id")
        return bot == self.companion_bot_id

    def _emit_human_presence(
        self,
        *,
        event_id: str,
        activity: str | None = "work",
        focus_title: str = "",
        is_headless: bool = False,
    ) -> None:
        """Best-effort async fire-and-forget human activity probe to Statebar/Bus;
        hard-blocked on headless runs and never blocks or raises on the request path."""
        if is_headless or not self.statebar_bridge.configured:
            return
        bridge = self.statebar_bridge

        def _send() -> None:
            try:
                bridge.emit_human_activity(
                    event_id=event_id,
                    actor_kind="human",
                    is_headless=False,
                    activity=activity,
                    focus_title=focus_title,
                )
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_send, name="statebar-presence", daemon=True).start()

    emit_human_presence = _emit_human_presence

    def companion_message(self, body: dict) -> dict:
        """Record the owner's message of this turn so a strong change can cite it (ids only, never its text).
        The companion answers it inline, so its wake event is settled and the message closed at once: nothing
        is left for the work bot to claim and no outcome turns "unknown"."""
        ws = body["workspace_id"]
        result = record_inbound(self.db, clock=self.clock, workspace_id=ws, platform=body["platform"],
                                bot_id=self.companion_bot_id, update_id=body["update_id"], chat_id=body["chat_id"],
                                message_id=body["message_id"], external_user_id=body["external_user_id"],
                                raw_source_ref=body["raw_source_ref"], handled_inline=True,
                                reply_to_message_id=body.get("reply_to_message_id"))
        if result.get("wake_event_id"):
            self.dispatcher.settle(ws, result["wake_event_id"], HostOutcome("completed", f"companion:{self.companion_bot_id}"))
        if result.get("inbox_id") and result.get("accepted"):
            finish_inbound(self.db, workspace_id=ws, inbox_id=result["inbox_id"], ok=True, clock=self.clock)
        self._emit_human_presence(
            event_id=f"tg:{body.get('raw_source_ref') or body.get('message_id')}",
            activity=None,
            is_headless=False,
        )
        return {"source_ref": body["raw_source_ref"],
                "accepted": bool(result.get("accepted")) or bool(result.get("duplicate")),
                "reply_context": result.get("reply_context")}

    def owner_form(self, form: dict) -> str:
        """Run one owner form; returns the success message (raises WorkbenchError on refusal)."""
        return http_owner_actions.owner_form(self, form)

    def owner_api_auth_kind(self, auth: str | None) -> str | None:
        """Return 'bearer' or 'basic' for valid owner auth on mobile/widget JSON endpoints, else None."""
        if not self.owner_token or not self.owner_actor or not auth:
            return None
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), self.owner_token):
            return "bearer"
        if self.check_dashboard(auth) == "owner":
            return "basic"
        return None

    def check_owner_api(self, auth: str | None) -> bool:
        """Accept either Bearer <owner_token> or Basic owner auth for mobile/widget JSON endpoints."""
        return self.owner_api_auth_kind(auth) is not None

    def mobile_today(self) -> dict[str, Any]:
        """Compact JSON snapshot for Android app & Home Screen Widget (NOW, Next, Deferred, counts)."""
        return http_owner_actions.mobile_today(self)

    def mobile_quick_add(self, body: dict) -> dict[str, Any]:
        return http_owner_actions.mobile_quick_add(self, body)

    def mobile_action(self, body: dict) -> dict[str, Any]:
        return http_owner_actions.mobile_action(self, body)

    def executor_send_owner_file(
        self,
        executor: Any,
        *,
        filename: str,
        raw_bytes: bytes,
        caption: str = "",
        kind: str = "document",
        task_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Accept a binary file (<= 50 MB) from an authenticated dev executor and enqueue Telegram delivery to the owner."""
        if not raw_bytes:
            raise InvalidOperation("file content cannot be empty", field="file")
        if len(raw_bytes) > MAX_OWNER_FILE_BYTES:
            raise InvalidOperation(f"file exceeds 50 MB Telegram limit ({len(raw_bytes)} bytes)", field="file")
        safe_name = _safe_upload_filename(filename)
        clean_kind = "photo" if str(kind or "").strip().lower() == "photo" else "document"
        clean_caption = str(caption or "").strip()[:900]
        clean_tid = str(task_id or "").strip() or None
        ws = executor.workspace_id
        sha_hex = hashlib.sha256(raw_bytes).hexdigest()

        sender_label = getattr(executor, "display_name", None) or executor.principal_id
        text = clean_caption or f"{safe_name}（来自 {sender_label}，{len(raw_bytes) / (1024 * 1024):.2f} MB）"
        dedupe_suffix = (idempotency_key or "").strip()[:80] or f"{sha_hex[:16]}:{uuid.uuid4().hex[:8]}"
        dedupe_key = f"owner-file:{executor.principal_id}:{dedupe_suffix}"

        with closing(connect(self.db)) as conn:
            since_1h = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            recent_n = int(conn.execute(
                """SELECT COUNT(*) FROM delivery_outbox
                   WHERE workspace_id=? AND dedupe_key LIKE ? AND created_at>=?""",
                (ws, f"owner-file:{executor.principal_id}:%", since_1h),
            ).fetchone()[0])
            owner_row = conn.execute(
                "SELECT owner_id AS id FROM workspaces WHERE id=? LIMIT 1",
                (ws,),
            ).fetchone()
            if owner_row is None or not owner_row["id"]:
                owner_row = conn.execute(
                    "SELECT principal_id AS id FROM memberships WHERE workspace_id=? AND role='owner' LIMIT 1",
                    (ws,),
                ).fetchone()
            if owner_row is None or not owner_row["id"]:
                owner_row = conn.execute(
                    "SELECT principal_id AS id FROM external_identities WHERE provider='telegram' ORDER BY rowid ASC LIMIT 1",
                ).fetchone()
            if owner_row is None:
                raise NotFound("owner principal not found for workspace")
            owner_id = str(owner_row["id"])
            existing = conn.execute(
                """SELECT id, status, recipient_principal_id, channel, payload_json, task_id
                   FROM delivery_outbox WHERE workspace_id=? AND dedupe_key=?""",
                (ws, dedupe_key),
            ).fetchone()

        # Check idempotency / conflict BEFORE writing up to 50 MB to disk!
        if existing is not None:
            try:
                old_payload = json.loads(existing["payload_json"] or "{}")
            except ValueError:
                old_payload = {}
            old_atts = old_payload.get("attachments") or []
            old_kind = old_atts[0].get("kind") if old_atts and isinstance(old_atts[0], dict) else None
            same_req = (
                existing["recipient_principal_id"] == owner_id
                and existing["channel"] == "telegram"
                and existing["task_id"] == clean_tid
                and old_payload.get("kind") == "owner_file"
                and old_payload.get("sha256") == sha_hex
                and old_payload.get("filename") == safe_name
                and int(old_payload.get("size_bytes") or 0) == len(raw_bytes)
                and old_payload.get("text") == text
                and old_kind == clean_kind
            )
            if not same_req:
                raise ConflictError(
                    "dedupe_key already used with a different file or payload",
                    code="delivery_dedupe_conflict",
                )
            return {
                "executor_id": executor.principal_id,
                "delivery_id": existing["id"],
                "status": existing["status"],
                "duplicate": True,
                "filename": safe_name,
                "size_bytes": len(raw_bytes),
                "sha256": sha_hex,
                "queued": True,
            }

        if recent_n >= 20:
            raise InvalidOperation("file delivery rate limit reached (max 20/hour per executor)")

        outbox_dir = Path(self.db).resolve().parent / "outbox_files"
        outbox_dir.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4().hex[:12]}_{safe_name}"
        target_path = outbox_dir / stored_name
        target_path.write_bytes(raw_bytes)
        try:
            os.chmod(target_path, 0o644)
        except OSError:
            pass

        payload = {
            "kind": "owner_file",
            "text": text,
            "sender_executor": executor.principal_id,
            "filename": safe_name,
            "size_bytes": len(raw_bytes),
            "sha256": sha_hex,
            "attachments": [{"kind": clean_kind, "name": safe_name, "disk_relpath": stored_name}],
        }
        try:
            queued = self.delivery.enqueue(
                workspace_id=ws,
                recipient_id=owner_id,
                channel="telegram",
                payload=payload,
                dedupe_key=dedupe_key,
                task_id=clean_tid,
            )
        except BaseException:
            try:
                target_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if queued.get("duplicate"):
            try:
                target_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "executor_id": executor.principal_id,
            "delivery_id": queued["delivery_id"],
            "status": queued["status"],
            "duplicate": bool(queued.get("duplicate")),
            "filename": safe_name,
            "size_bytes": len(raw_bytes),
            "sha256": sha_hex,
            "queued": True,
        }

    def _agent_files_dir(self) -> Path:
        d = Path(self.db).resolve().parent / "agent_files"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _sweep_stale_agent_files(self, files_dir: Path, max_age_seconds: int = 7 * 86400) -> None:
        cutoff = time.time() - max_age_seconds
        try:
            for entry in files_dir.iterdir():
                if entry.is_file():
                    try:
                        if entry.stat().st_mtime < cutoff:
                            entry.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def executor_send_agent_file(
        self,
        executor: Any,
        *,
        to_executor_id: str,
        filename: str,
        raw_bytes: bytes,
        note: str = "",
        task_id: str = "",
    ) -> dict[str, Any]:
        """Stage a binary file (<= 50 MB) for another registered executor (e.g. laptop <-> workstation) without touching clipboard."""
        if not raw_bytes:
            raise InvalidOperation("file content cannot be empty", field="file")
        if len(raw_bytes) > MAX_OWNER_FILE_BYTES:
            raise InvalidOperation(f"file exceeds 50 MB limit ({len(raw_bytes)} bytes)", field="file")
        target_id = str(to_executor_id or "").strip()
        if not target_id:
            raise InvalidOperation("to_executor_id is required", field="to_executor_id")
        ws = executor.workspace_id
        with closing(connect(self.db)) as conn:
            row = conn.execute(
                """SELECT b.principal_id, p.display_name FROM executor_bindings b
                   JOIN principals p ON p.id=b.principal_id
                   WHERE b.workspace_id=? AND b.principal_id=? AND p.active=1 LIMIT 1""",
                (ws, target_id),
            ).fetchone()
            if row is None:
                raise NotFound(f"target executor not found: {target_id}")
            target_name = str(row["display_name"] or target_id)

        files_dir = self._agent_files_dir()
        self._sweep_stale_agent_files(files_dir)

        # Rate limit: max 30 agent files/hour per sender
        since_1h = time.time() - 3600
        recent_n = 0
        for meta_p in files_dir.glob("*.json"):
            try:
                if meta_p.stat().st_mtime < since_1h:
                    continue
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                if m.get("workspace_id") == ws and m.get("from_executor_id") == executor.principal_id:
                    recent_n += 1
            except (OSError, ValueError):
                continue
        if recent_n >= 30:
            raise InvalidOperation("agent file transfer rate limit reached (max 30/hour)")

        safe_name = _safe_upload_filename(filename)
        file_id = f"af-{uuid.uuid4().hex[:16]}"
        sha_hex = hashlib.sha256(raw_bytes).hexdigest()
        stored_name = f"{file_id}_{safe_name}"
        (files_dir / stored_name).write_bytes(raw_bytes)
        now = self.clock()
        meta = {
            "file_id": file_id,
            "workspace_id": ws,
            "from_executor_id": executor.principal_id,
            "to_executor_id": target_id,
            "to_display_name": target_name,
            "filename": safe_name,
            "stored_name": stored_name,
            "size_bytes": len(raw_bytes),
            "sha256": sha_hex,
            "note": str(note or "").strip()[:500],
            "task_id": str(task_id or "").strip(),
            "created_at": now,
            "downloaded_at": None,
        }
        (files_dir / f"{file_id}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return {
            "executor_id": executor.principal_id,
            "file_id": file_id,
            "to_executor_id": target_id,
            "to_display_name": target_name,
            "filename": safe_name,
            "size_bytes": len(raw_bytes),
            "sha256": sha_hex,
            "created_at": now,
        }

    def executor_list_agent_files(
        self,
        executor: Any,
        *,
        include_downloaded: bool = False,
        direction: str = "inbox",
    ) -> dict[str, Any]:
        files_dir = self._agent_files_dir()
        ws = executor.workspace_id
        pid = executor.principal_id
        want_sent = str(direction or "inbox").strip().lower() == "sent"
        items: list[dict[str, Any]] = []
        for meta_p in sorted(files_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if m.get("workspace_id") != ws:
                continue
            if want_sent:
                if m.get("from_executor_id") != pid:
                    continue
            else:
                if m.get("to_executor_id") != pid:
                    continue
                if not include_downloaded and m.get("downloaded_at"):
                    continue
            stored = m.get("stored_name") or ""
            if not stored or not (files_dir / stored).is_file():
                continue
            items.append({
                "file_id": m.get("file_id", ""),
                "from_executor_id": m.get("from_executor_id", ""),
                "to_executor_id": m.get("to_executor_id", ""),
                "filename": m.get("filename", ""),
                "size_bytes": int(m.get("size_bytes") or 0),
                "sha256": m.get("sha256", ""),
                "note": m.get("note", ""),
                "task_id": m.get("task_id", ""),
                "created_at": m.get("created_at", ""),
                "downloaded_at": m.get("downloaded_at"),
            })
            if len(items) >= 50:
                break
        return {"executor_id": pid, "files": items}

    def executor_download_agent_file(self, executor: Any, *, file_id: str) -> tuple[dict[str, Any], bytes]:
        clean_id = str(file_id or "").strip()
        if not re.fullmatch(r"af-[a-f0-9]{16}", clean_id):
            raise InvalidOperation("invalid file_id", field="file_id")
        files_dir = self._agent_files_dir()
        meta_p = files_dir / f"{clean_id}.json"
        if not meta_p.is_file():
            raise NotFound("staged file not found or expired")
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        if meta.get("workspace_id") != executor.workspace_id:
            raise Forbidden("file belongs to another workspace")
        if executor.principal_id not in (meta.get("to_executor_id"), meta.get("from_executor_id")):
            raise Forbidden("file is addressed to another executor")
        stored = str(meta.get("stored_name") or "")
        data_p = (files_dir / stored).resolve()
        if data_p.parent != files_dir.resolve() or not data_p.is_file():
            raise NotFound("staged file payload missing")
        raw = data_p.read_bytes()
        if executor.principal_id == meta.get("to_executor_id") and not meta.get("downloaded_at"):
            meta["downloaded_at"] = self.clock()
            try:
                meta_p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return meta, raw

    def route_agent_notes_to_memory(
        self,
        executor: ActorContext,
        *,
        action: str,
        idempotency_key: str,
        agent_notes: str,
        task_id: str | None = None,
        assignment_id: str | None = None,
        session_id: str | None = None,
        note_kind: str = "agent_note",
        artifact_slot: str | None = None,
        after_sb_ids: list[str] | tuple[str, ...] | None = None,
        updates_sb_ids: list[str] | tuple[str, ...] | None = None,
        contradicts_sb_ids: list[str] | tuple[str, ...] | None = None,
        auto_chain_task: bool = True,
        tentative: bool | None = None,
        standing: bool = False,
        facets: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Auto-route Agent-facing engineering notes (pitfalls, workarounds, verified commands)
        to MR-Mem `work:*` without polluting owner-facing WorkBench views (Phase 2 / PT-6).

        Mid-flight subagent notes (`report`/`checkpoint`/`handoff`/`submit_deliverable`) default to
        `source_kind="tool_log"` with a `br:t:<run_key>` tentative branch tag so parallel subagents
        never contaminate each other's trunk contracts before review/approval.
        """
        clean_notes = str(agent_notes or "").strip()
        if not clean_notes:
            return None
        prefix = ""
        if task_id:
            with closing(connect(self.db)) as conn:
                row = conn.execute(
                    """SELECT t.title, p.title AS project_name FROM tasks t
                       LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
                       WHERE t.workspace_id=? AND t.id=?""",
                    (executor.workspace_id, task_id),
                ).fetchone()
                if row is not None:
                    proj = (row["project_name"] or "").strip()
                    head = f"{proj} / {row['title']}" if proj else str(row["title"])
                    prefix = f"[工程避坑记忆 · {head[:120]}]\n"
        body_text = (prefix + clean_notes)[:2000]
        is_tentative = (
            bool(tentative)
            if tentative is not None
            else (action in ("report", "checkpoint", "handoff", "submit_deliverable"))
        )
        if is_tentative and not updates_sb_ids and not contradicts_sb_ids:
            from .memory_bridge import format_tentative_branch_facet

            eff_source_kind = "tool_log"
            run_seed = str(assignment_id or session_id or task_id or idempotency_key or "").strip()
            br_tag = format_tentative_branch_facet(run_seed)
            base_facets = list(facets) if facets else ["工程避坑"]
            eff_facets = [*base_facets, br_tag] if br_tag else base_facets
        else:
            eff_source_kind = "user_authored"
            eff_facets = (
                list(facets)
                if facets
                else (["审单避坑"] if note_kind == "review_lesson" else ["工程避坑"])
            )
        try:
            res = self.memory_bridge.write(
                executor,
                summary=body_text,
                idempotency_key=f"notes:{action}:{idempotency_key}"[:180],
                task_id=task_id,
                assignment_id=assignment_id,
                session_id=session_id,
                source_ref=f"workdesk://{executor.workspace_id}/tasks/{task_id or 'adhoc'}/agent_notes",
                session_kind="work",
                source_kind=eff_source_kind,
                facets=eff_facets,
                standing=standing,
                note_kind=note_kind,
                artifact_slot=artifact_slot,
                after_sb_ids=after_sb_ids,
                updates_sb_ids=updates_sb_ids,
                contradicts_sb_ids=contradicts_sb_ids,
                auto_chain_task=auto_chain_task,
                trusted_internal=True,
            )
            out: dict[str, Any] = {
                "stored": True,
                "queued": bool(res.get("queued")),
                "id": res.get("id", ""),
                "duplicate": bool(res.get("duplicate")),
                "tentative": bool(eff_source_kind == "tool_log"),
            }
            if res.get("touched_ids"):
                out["touched_ids"] = list(res["touched_ids"])
            return out
        except WorkbenchError as exc:
            return {"stored": False, "error": str(exc)[:160]}

    def sync_deliverable_decision_memory(
        self,
        actor: ActorContext,
        *,
        task_id: str | None,
        decision: str,
        deliverable_id: str | None = None,
        reason: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any] | None:
        """Promote approved drafts into MR-Mem `contracts` via `updates`, or turn rejected/reworked
        attempts into `scars` via `contradicts` (fail-soft, never blocks approval/rejection)."""
        if not self.memory_bridge.configured or self.memory_bridge.api_mode != "truespan_v41":
            return None
        clean_tid = str(task_id or "").strip()
        if not clean_tid or decision not in ("approved", "rejected"):
            return None
        try:
            with closing(connect(self.db)) as conn:
                trow = conn.execute(
                    """SELECT t.title, p.title AS project_name FROM tasks t
                       LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
                       WHERE t.workspace_id=? AND t.id=?""",
                    (actor.workspace_id, clean_tid),
                ).fetchone()
                drow = None
                if deliverable_id:
                    drow = conn.execute(
                        "SELECT * FROM deliverables WHERE workspace_id=? AND id=?",
                        (actor.workspace_id, str(deliverable_id).strip()),
                    ).fetchone()
        except sqlite3.Error as exc:
            return {"stored": False, "error": str(exc)[:160]}
        if trow is None:
            return None

        from .memory_bridge import _resolve_truespan_scope_user_id

        ts_uid = _resolve_truespan_scope_user_id(actor.workspace_id, session_kind="work")
        dmap = dict(drow) if drow is not None else {}
        slot = str(dmap.get("artifact_slot") or "").strip() or None
        draft_sbs = self.memory_bridge.list_task_sb_ids(
            actor.workspace_id,
            clean_tid,
            memory_user_id=ts_uid,
            note_kinds=("agent_note", "deliverable_summary"),
            limit=8,
        )
        proj = str(trow["project_name"] or "").strip()
        head = f"{proj} / {trow['title']}" if proj else str(trow["title"])
        d_title = str(dmap.get("title") or "").strip()
        d_sum = str(dmap.get("boss_what") or dmap.get("boss_summary") or dmap.get("summary") or "").strip()
        d_ref = str(dmap.get("artifact_ref") or "").strip()
        clean_reason = str(reason or "").strip()

        if decision == "approved":
            detail = d_sum or d_title or clean_reason or "交付验收通过"
            if d_ref:
                detail = f"{detail}（产物引用：{d_ref[:200]}）"
            text = f"[验收契约 · {head[:100]}] {detail[:1200]}"
            try:
                res = self.memory_bridge.write(
                    actor,
                    summary=text[:2000],
                    idempotency_key=f"decision:approved:{clean_tid}:{deliverable_id or 'task'}:{idempotency_key}"[:180],
                    task_id=clean_tid,
                    session_id=f"decision-{clean_tid}",
                    session_kind="work",
                    source_kind="user_authored",
                    facets=["验收契约"],
                    standing=True,
                    note_kind="approved_contract",
                    artifact_slot=slot,
                    updates_sb_ids=draft_sbs or None,
                    auto_chain_task=False,
                    trusted_internal=True,
                )
                return {
                    "stored": True,
                    "decision": "approved",
                    "action": "updates" if draft_sbs else "new",
                    "promoted_sb_ids": draft_sbs,
                    "touched_ids": list(res.get("touched_ids") or []),
                    "queued": bool(res.get("queued")),
                }
            except WorkbenchError as exc:
                return {"stored": False, "decision": "approved", "error": str(exc)[:160]}

        # decision == "rejected": emit `contradicts` against draft SBs (or `br:x` when no draft SB exists)
        detail = clean_reason or d_sum or "交付被打回返工"
        if d_title:
            detail = f"{d_title}：{detail}"
        text = f"[打回教训 · {head[:100]}] {detail[:1200]}"
        rej_facets = ["打回教训"] if draft_sbs else ["打回教训", "br:x"]
        try:
            res = self.memory_bridge.write(
                actor,
                summary=text[:2000],
                idempotency_key=f"decision:rejected:{clean_tid}:{deliverable_id or 'task'}:{idempotency_key}"[:180],
                task_id=clean_tid,
                session_id=f"decision-{clean_tid}",
                session_kind="work",
                source_kind="user_authored",
                facets=rej_facets,
                standing=False,
                note_kind="review_lesson",
                artifact_slot=slot,
                contradicts_sb_ids=draft_sbs or None,
                auto_chain_task=False,
                trusted_internal=True,
            )
            return {
                "stored": True,
                "decision": "rejected",
                "action": "contradicts" if draft_sbs else "abandoned",
                "falsified_sb_ids": draft_sbs,
                "touched_ids": list(res.get("touched_ids") or []),
                "queued": bool(res.get("queued")),
            }
        except WorkbenchError as exc:
            return {"stored": False, "decision": "rejected", "error": str(exc)[:160]}

    def sync_deliverable_slot_memory(
        self,
        executor: ActorContext,
        *,
        result: dict[str, Any],
        body: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Record or supersede a deliverable slot conclusion in MR-Mem (`updates` on same artifact_slot)."""
        if not self.memory_bridge.configured or self.memory_bridge.api_mode != "truespan_v41":
            return None
        slot = str(result.get("artifact_slot") or "").strip()
        task_id = str(result.get("task_id") or body.get("task_id") or "").strip()
        if not slot or not task_id:
            return None
        desc = str(
            body.get("boss_what") or body.get("summary") or result.get("title") or ""
        ).strip()
        ref = str(result.get("artifact_ref") or body.get("artifact_ref") or "").strip()
        rev = int(result.get("revision") or 1)
        if not desc and not ref:
            return None
        from .memory_bridge import _resolve_truespan_scope_user_id

        ts_uid = _resolve_truespan_scope_user_id(executor.workspace_id, session_kind="work")
        prev_slot_sb = self.memory_bridge.latest_task_sb_id(
            executor.workspace_id,
            task_id,
            memory_user_id=ts_uid,
            artifact_slot=slot,
            note_kind="deliverable_summary",
        )
        title = str(result.get("title") or body.get("title") or slot).strip()
        text = f"[交付槽位 {slot} · v{rev} · {title[:80]}] {desc[:900]}"
        if ref:
            text = f"{text}（产物引用：{ref[:240]}）"
        try:
            res = self.memory_bridge.write(
                executor,
                summary=text[:2000],
                idempotency_key=f"slot:{task_id}:{slot}:v{rev}:{idempotency_key}"[:180],
                task_id=task_id,
                assignment_id=result.get("assignment_id") or body.get("assignment_id"),
                session_id=body.get("session_id"),
                session_kind="work",
                source_kind="user_authored",
                facets=["交付叠版" if prev_slot_sb else "交付结论"],
                note_kind="deliverable_summary",
                artifact_slot=slot,
                updates_sb_ids=[prev_slot_sb] if prev_slot_sb else None,
                auto_chain_task=not bool(prev_slot_sb),
                trusted_internal=True,
            )
            return {
                "stored": True,
                "action": "updates" if prev_slot_sb else "new",
                "superseded_sb_id": prev_slot_sb,
                "touched_ids": list(res.get("touched_ids") or []),
                "queued": bool(res.get("queued")),
            }
        except WorkbenchError as exc:
            return {"stored": False, "error": str(exc)[:160]}

    def sync_merge_memory(
        self,
        executor: ActorContext,
        *,
        merge_result: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Bridge merged task memory lineages in MR-Mem via causal `after` (never destructively
        hiding source pitfalls via `updates`), plus slot-level `updates` for coalesced deliverables."""
        if not self.memory_bridge.configured or self.memory_bridge.api_mode != "truespan_v41":
            return None
        ctx = merge_result.get("memory_merge_context") or {}
        src_id = str(merge_result.get("source_task_id") or "").strip()
        tgt_id = str(merge_result.get("target_task_id") or "").strip()
        if not src_id or not tgt_id:
            return None
        src_sb = ctx.get("src_tail_sb")
        tgt_sb = ctx.get("tgt_tail_sb")
        moved_links = int(ctx.get("moved_memory_links") or 0)
        after_ids: list[str] = []
        for cand in (src_sb, tgt_sb):
            if cand and cand not in after_ids:
                after_ids.append(cand)
        if not after_ids and moved_links <= 0:
            return {"bridged": False, "reason": "no_source_memory_links"}

        src_title = str(ctx.get("source_title") or src_id).strip()[:100]
        tgt_title = str(ctx.get("target_title") or tgt_id).strip()[:100]
        reason = str(ctx.get("reason") or "重复单合流").strip()[:300]
        bridge_text = (
            f"[任务合流桥接] 将任务《{src_title}》({src_id}) 合入主任务《{tgt_title}》({tgt_id})，"
            f"原任务工程记忆已并入主线保留溯源。合流原因：{reason}"
        )
        out: dict[str, Any] = {"bridged": False, "after_sb_ids": list(after_ids)}
        try:
            res = self.memory_bridge.write(
                executor,
                summary=bridge_text[:2000],
                idempotency_key=f"merge:{src_id}:{tgt_id}:{idempotency_key}"[:180],
                task_id=tgt_id,
                origin_task_id=src_id,
                session_id=f"merge-{tgt_id}",
                session_kind="work",
                source_kind="user_authored",
                facets=["任务合流"],
                note_kind="merge_bridge",
                after_sb_ids=after_ids or None,
                auto_chain_task=False,
                trusted_internal=True,
            )
            out["bridged"] = True
            out["queued"] = bool(res.get("queued"))
            out["touched_ids"] = list(res.get("touched_ids") or [])
        except WorkbenchError as exc:
            out["error"] = str(exc)[:160]

        # If merge coalesced any deliverable slots that already had a deliverable_summary SB, supersede cleanly
        from .memory_bridge import _resolve_truespan_scope_user_id

        ts_uid = _resolve_truespan_scope_user_id(executor.workspace_id, session_kind="work")
        slot_updates: list[dict[str, Any]] = []
        for idx, cd in enumerate(merge_result.get("coalesced_deliverables") or []):
            slot = str(cd.get("artifact_slot") or "").strip()
            if not slot:
                continue
            prev_slot_sbs = self.memory_bridge.list_task_slot_sb_ids(
                executor.workspace_id,
                tgt_id,
                memory_user_id=ts_uid,
                artifact_slot=slot,
                note_kind="deliverable_summary",
                limit=8,
            )
            if not prev_slot_sbs:
                continue
            rev = int(cd.get("new_revision") or 2)
            c_title = str(cd.get("title") or slot).strip()[:80]
            c_sum = str(cd.get("summary") or "").strip()[:800]
            c_ref = str(cd.get("artifact_ref") or "").strip()[:240]
            stext = f"[合单叠版槽位 {slot} · v{rev} · {c_title}] {c_sum or '已由合入草稿单刷新版本'}"
            if c_ref:
                stext = f"{stext}（产物引用：{c_ref}）"
            try:
                sres = self.memory_bridge.write(
                    executor,
                    summary=stext[:2000],
                    idempotency_key=f"merge-slot:{tgt_id}:{slot}:v{rev}:{idx}:{idempotency_key}"[:180],
                    task_id=tgt_id,
                    origin_task_id=src_id,
                    session_id=f"merge-{tgt_id}",
                    session_kind="work",
                    source_kind="user_authored",
                    facets=["交付叠版"],
                    note_kind="deliverable_summary",
                    artifact_slot=slot,
                    updates_sb_ids=prev_slot_sbs,
                    auto_chain_task=False,
                    trusted_internal=True,
                )
                slot_updates.append({
                    "artifact_slot": slot,
                    "superseded_sb_id": prev_slot_sbs[0],
                    "superseded_sb_ids": prev_slot_sbs,
                    "touched_ids": list(sres.get("touched_ids") or []),
                })
            except WorkbenchError as exc:
                slot_updates.append({"artifact_slot": slot, "error": str(exc)[:160]})
        if slot_updates:
            out["coalesced_slot_updates"] = slot_updates
        return out

    @staticmethod
    def _extract_module_hints_from_text(text: str) -> list[str]:
        """Extract code path & module identifier hints from task title/goal/project text."""
        if not text:
            return []
        found: list[str] = []
        for pat in (
            r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8}",
            r"\b[A-Za-z_][A-Za-z0-9_]{2,}\.(?:py|ts|tsx|js|mjs|go|rs|sql|md)\b",
        ):
            for m in re.findall(pat, text):
                if m not in found:
                    found.append(m)
        return found[:12]

    @staticmethod
    def _format_tree_mount_hints(tree_res: dict[str, Any], *, limit: int) -> list[dict[str, Any]]:
        """Project a matched `/v1/memory/tree` response into prioritized `memory_hints`."""
        hints: list[dict[str, Any]] = []
        mg = tree_res.get("module_guardrails") or {}
        rga = tree_res.get("repo_guardrails_and_analogies") or {}
        for sop in mg.get("sops") or ():
            if not isinstance(sop, dict):
                continue
            rtag = " [RATCHET]" if sop.get("ratchet_candidate") else ""
            txt = f"[SOP{rtag}] avoid={sop.get('anti_pattern', '')} -> guard={sop.get('required_guard', '')}"
            hints.append({"id": str(sop.get("sop_id") or ""), "text": txt[:400], "score": 5.0, "slot": "module_sop"})
        for sc in mg.get("scars") or ():
            if not isinstance(sc, dict):
                continue
            txt = f"[SCAR] 避坑={sc.get('rupture_summary', '')} -> 守卫={sc.get('guard_summary', '')}"
            hints.append({"id": str(sc.get("scar_id") or ""), "text": txt[:400], "score": 4.5, "slot": "scar"})
        for sop in rga.get("repo_sops") or ():
            if not isinstance(sop, dict):
                continue
            rtag = " [RATCHET]" if sop.get("ratchet_candidate") else ""
            txt = f"[REPO_SOP{rtag}] avoid={sop.get('anti_pattern', '')} -> guard={sop.get('required_guard', '')}"
            hints.append({"id": str(sop.get("sop_id") or ""), "text": txt[:400], "score": 4.0, "slot": "repo_sop"})
        for an in rga.get("cross_tree_analogies") or ():
            if not isinstance(an, dict):
                continue
            txt = f"[ANALOGY] {an.get('rationale', '')}"
            hints.append({"id": str(an.get("link_id") or ""), "text": txt[:400], "score": 3.5, "slot": "analogy"})
        for c in tree_res.get("trunk_contracts") or ():
            if not isinstance(c, dict):
                continue
            tag = "STANDING" if c.get("standing") else "CONTRACT"
            txt = f"[{tag}] {c.get('text', '')}"
            hints.append({"id": str(c.get("global_id") or ""), "text": txt[:400], "score": 3.0, "slot": "contract"})
        for fr in tree_res.get("active_frontier") or ():
            if not isinstance(fr, dict):
                continue
            txt = f"[FRONTIER] {fr.get('text', '')}"
            hints.append({"id": str(fr.get("global_id") or ""), "text": txt[:400], "score": 2.0, "slot": "frontier"})
        return hints[:limit]

    def prewarm_work_memory_bundle(
        self,
        executor: ActorContext,
        *,
        task_id: str | None,
        limit: int = 4,
        module_hints: list[str] | tuple[str, ...] | None = None,
        include_tentative_run_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Auto-mount ProjectTree v2 (`/v1/memory/tree`) on claim/resume with fail-soft fallback
        to `/v1/memory/search`. Never blocks or raises when MR-Mem is offline, slow, or ungranted."""
        if not task_id:
            return [], None
        try:
            with closing(connect(self.db)) as conn:
                row = conn.execute(
                    """SELECT t.title, t.goal, p.title AS project_name FROM tasks t
                       LEFT JOIN projects p ON p.workspace_id=t.workspace_id AND p.id=t.project_id
                       WHERE t.workspace_id=? AND t.id=?""",
                    (executor.workspace_id, task_id),
                ).fetchone()
        except Exception:  # noqa: BLE001
            return [], None
        if row is None:
            return [], None
        parts = [str(row["project_name"] or "").strip(), str(row["title"] or "").strip()]
        goal_snip = " ".join(str(row["goal"] or "").split())[:120]
        if goal_snip:
            parts.append(goal_snip)
        query = " ".join(p for p in parts if p).strip()[:400]
        if not query:
            return [], None

        eff_limit = max(1, min(12, int(limit)))
        if self.memory_bridge.api_mode == "truespan_v41":
            inferred_hints = list(module_hints) if module_hints else self._extract_module_hints_from_text(
                f"{row['project_name'] or ''} {row['title'] or ''} {row['goal'] or ''}"
            )
            try:
                tree_res = self.memory_bridge.tree_mount(
                    executor,
                    profile_mode="work",
                    module_hints=inferred_hints or None,
                    query=query,
                    include_tentative_run_id=include_tentative_run_id,
                    session_kind="work",
                    timeout_seconds=2.5,
                )
            except Exception:  # noqa: BLE001
                tree_res = {"unavailable": True, "matched": False}
            if not tree_res.get("unavailable") and tree_res.get("matched"):
                tree_hints = self._format_tree_mount_hints(tree_res, limit=eff_limit)
                if tree_hints:
                    return tree_hints, tree_res

        try:
            res = self.memory_bridge.search(
                executor,
                query=query,
                limit=max(1, min(6, eff_limit)),
                session_kind="work",
                timeout_seconds=2.5,
            )
        except Exception:  # noqa: BLE001
            return [], None
        if res.get("unavailable"):
            return [], None
        hints: list[dict[str, Any]] = []
        for item in (res.get("items") or [])[:eff_limit]:
            if not isinstance(item, dict):
                continue
            txt = str(item.get("text") or item.get("summary") or "").strip()
            if not txt:
                continue
            hints.append({
                "id": str(item.get("id") or ""),
                "text": txt[:400],
                "score": item.get("z_score", item.get("score", 0.0)),
            })
        return hints, None

    def prewarm_work_memory(
        self,
        executor: ActorContext,
        *,
        task_id: str | None,
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        """Auto-recall Top-K project/task engineering guardrails via `/v1/memory/tree` (with fail-soft
        fallback to `/v1/memory/search`). Never blocks or raises when MR-Mem is offline or slow."""
        hints, _ = self.prewarm_work_memory_bundle(executor, task_id=task_id, limit=limit)
        return hints

    def mobile_architecture(self) -> dict[str, Any]:
        """Real-time loop architecture, multi-device executor health, Auto-Reviewer stats, and live blockers."""
        return http_owner_actions.mobile_architecture(self)


def _drain_small_post_body(handler: BaseHTTPRequestHandler, *, max_bytes: int = 65_536) -> None:
    """Drain small unread POST bodies before early 4xx replies so Windows loopback TCP never emits RST."""
    if getattr(handler, "command", "") != "POST" or getattr(handler, "_body_consumed", False):
        return
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except (ValueError, TypeError):
        return
    if 0 < length <= max_bytes:
        try:
            handler.rfile.read(length)
            handler._body_consumed = True
        except OSError:
            pass


def make_handler(app: WorkbenchApp, *, host_api: bool = True):
    """host_api=False: the LAN listener — read-only dashboard pages and /status/v1 by default
    (POST returns 405 unless WORKBENCH_LAN_ALLOW_FORMS=1 explicitly enables /owner/ops & /requester/ops).
    The Host API (/v1/*) never leaves loopback."""
    from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlparse
    from .dashboard import (render_calendar, render_dashboard, render_life, render_projects, render_schedules,
                            render_task, render_timeline)
    from contextlib import closing
    from .owner_ui import assignable, csrf_value, notice, quick_add_form, task_panel
    from .storage import connect
    pages = {"/calendar", "/timeline", "/projects", "/schedules", "/life", "/devices", "/devices/config",
             "/devices/client.zip", "/governance"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "WorkBench/1"

        def log_message(self, fmt, *args):  # no request bodies or tokens in logs
            pass

        def _send(self, status: int, payload: Any, content_type: str = "application/json") -> None:
            if status >= 400:
                _drain_small_post_body(self)
            data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self, length: int) -> bytes:
            self._body_consumed = True
            return self.rfile.read(length)

        def do_GET(self):
            route, query = _strip_base(self.path)
            if route == "/healthz":
                return self._send(200, {"ok": True})
            if route == "/status/v1":
                return _status_reply(self, app)
            if route == "/manifest.webmanifest":
                manifest = {
                    "name": "WorkBench 工作台",
                    "short_name": "工作台",
                    "description": "个人待办、今日焦点、日历与 Agent 工作台",
                    "start_url": url_for("/"),
                    "scope": url_for("/"),
                    "display": "standalone",
                    "orientation": "portrait-primary",
                    "background_color": "#F8F7F3",
                    "theme_color": "#1F3A6B",
                    "icons": [
                        {"src": url_for("/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                        {"src": url_for("/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
                        {"src": url_for("/icon.svg"), "sizes": "any", "type": "image/svg+xml"},
                    ],
                }
                return self._send(200, manifest, "application/manifest+json")
            if route == "/icon.svg":
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(_PWA_ICON_SVG)))
                self.end_headers()
                self.wfile.write(_PWA_ICON_SVG)
                return
            if route in ("/icon-192.png", "/icon-512.png"):
                png = _pwa_icon_png(192 if route == "/icon-192.png" else 512)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
                return
            if route in ("/api/mobile/today", "/api/mobile/hub"):
                if not app.check_owner_api(self.headers.get("Authorization")):
                    return self._send(401, {"ok": False, "code": "UNAUTHORIZED"})
                try:
                    return self._send(200, app.mobile_today())
                except WorkbenchError as exc:
                    return self._send(400, {"ok": False, "code": exc.code, "message": str(exc)})
            if route == "/api/mobile/architecture":
                if not app.check_owner_api(self.headers.get("Authorization")):
                    return self._send(401, {"ok": False, "code": "UNAUTHORIZED"})
                try:
                    return self._send(200, app.mobile_architecture())
                except WorkbenchError as exc:
                    return self._send(400, {"ok": False, "code": exc.code, "message": str(exc)})
            if route == "/api/owner/live-fleet":
                auth_hdr = self.headers.get("Authorization")
                who_live = app.check_dashboard(auth_hdr)
                if who_live != "owner" and not app.check_owner_api(auth_hdr):
                    code = 401 if not who_live else 403
                    return self._send(code, {"ok": False, "code": "UNAUTHORIZED"})
                try:
                    ws_id = app.owner_actor.workspace_id
                    snap = executors.fleet_snapshot(app.db, ws_id, now=app.clock())
                    payload = {"ok": True, **snap}
                    if parse_qs(query).get("fragments") == ["1"]:
                        from .device_ui import render_live_fragments
                        payload["fragments"] = render_live_fragments(
                            app.db, ws_id, snap, csrf_value(app.owner_token)
                        )
                    return self._send(200, payload)
                except WorkbenchError as exc:
                    return self._send(400, {"ok": False, "code": exc.code, "message": str(exc)})
            if route not in ("/", "/dashboard", *pages) and not route.startswith("/task/"):
                return self._send(404, {"code": "NOT_FOUND"})
            who = app.check_dashboard(self.headers.get("Authorization"))
            if not who:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="WorkBench"')
                self.end_headers()
                return
            # Query values only narrow a view; `views` checks them against the dashboard owner's scope.
            q = {k: v[0] for k, v in parse_qs(query).items() if v and v[0]}
            if who.startswith("requester:"):
                req_pid = who.split(":", 1)[1]
                if route not in ("/", "/dashboard", "/calendar", "/timeline") and not route.startswith("/task/"):
                    return self._send(403, {"code": "FORBIDDEN"})
                req_actor = ActorContext(app.dashboard_actor.workspace_id, req_pid, "requester", "requester")
                from .requester_ui import render_requester_dashboard, requester_csrf
                now = app.clock()
                req_csrf = requester_csrf(app.requester_tokens[req_pid])
                try:
                    if route == "/calendar":
                        page = render_calendar(app.tasks, req_actor, app.db, now, range_kind=q.get("range", "month"),
                                               month=q.get("month"), selected_day=q.get("day"))
                    elif route == "/timeline":
                        page = render_timeline(app.tasks, req_actor, app.db, now, range_kind=q.get("range", "week"),
                                               view_mode=q.get("view", "feed"))
                    elif route.startswith("/task/"):
                        page = render_requester_dashboard(app.tasks, req_actor, app.db, now,
                                                          selected=route[len("/task/"):], csrf=req_csrf, notice=notice(q))
                    else:
                        page = render_requester_dashboard(app.tasks, req_actor, app.db, now,
                                                          csrf=req_csrf, notice=notice(q))
                except WorkbenchError as exc:
                    return self._send(404 if exc.code in ("NOT_FOUND", "FORBIDDEN") else 400, {"code": exc.code})
                return self._send(200, page.encode("utf-8"), "text/html")
            actor, now = app.dashboard_actor, app.clock()
            narrow = {"project": q.get("project"), "requester": q.get("requester")}
            search = q.get("q", "")
            owner = who == "owner"
            csrf = csrf_value(app.owner_token) if owner else ""
            try:
                if route == "/governance":
                    if not owner:
                        return self._send(403, {"code": "FORBIDDEN"})
                    from .governance_ui import render as render_governance
                    page = render_governance(app.db, app.owner_actor, now, csrf, notice(q))
                    return self._send(200, page.encode("utf-8"), "text/html")
                if route in ("/devices", "/devices/config", "/devices/client.zip"):
                    if not owner:
                        return self._send(403, {"code": "FORBIDDEN"})
                    if route == "/devices/config":
                        from .devices import manifest
                        return self._send(200, manifest(app.db, app.owner_actor, q.get("device")))
                    if route == "/devices/client.zip":
                        from .device_ui import client_kit
                        return self._send(200, client_kit(), "application/zip")
                    from .device_ui import render
                    try:
                        dev_days = int(q.get("days") or "14")
                    except ValueError:
                        dev_days = 14
                    page = render(app.db, app.owner_actor, now, csrf, notice(q),
                                  days=dev_days, status_filter=q.get("status", "all"),
                                  agent_filter=q.get("agent", ""))
                    return self._send(200, page.encode("utf-8"), "text/html")
                quick, people, recent, proj_list, team, all_members, enrolled, heartbeats, merge_targets = "", [], [], [], [], [], [], {}, []
                if owner and (route.startswith("/task/") or route in ("/", "/dashboard")):
                    with closing(connect(app.db)) as conn:
                        people = assignable(conn, actor.workspace_id)
                        enrolled = executors.roster(conn, actor.workspace_id)
                        heartbeats = executors.heartbeats_map(conn, actor.workspace_id, now)
                        recent = [r[0] for r in conn.execute(
                            """SELECT holder_name FROM dependencies WHERE workspace_id=? AND holder_name IS NOT NULL
                               GROUP BY holder_name ORDER BY MAX(created_at) DESC LIMIT 12""", (actor.workspace_id,))]
                        proj_list = [(r[0], r[1]) for r in conn.execute(
                            "SELECT id, title FROM projects WHERE workspace_id=? AND state='active' ORDER BY title",
                            (actor.workspace_id,))]
                        team = [(r[0], r[1]) for r in conn.execute(
                            """SELECT p.id, p.display_name FROM memberships m JOIN principals p ON p.id=m.principal_id
                               WHERE m.workspace_id=? AND m.active=1 AND p.active=1 AND m.role IN ('owner','editor')
                               ORDER BY m.role='owner' DESC, p.display_name""", (actor.workspace_id,))]
                        all_members = [(r[0], r[1]) for r in conn.execute(
                            """SELECT p.id, p.display_name FROM memberships m JOIN principals p ON p.id=m.principal_id
                               WHERE m.workspace_id=? AND m.active=1 AND p.active=1 ORDER BY p.display_name""",
                            (actor.workspace_id,))]
                        if route.startswith("/task/"):
                            merge_targets = [(r[0], r[1], r[2]) for r in conn.execute(
                                """SELECT id, title, state FROM tasks
                                   WHERE workspace_id=? AND state != 'CANCELLED'
                                   ORDER BY state='DONE', priority ASC, updated_at DESC LIMIT 80""",
                                (actor.workspace_id,))]
                    filter_qs = urlencode({k: v for k, v in (("q", search.strip()), ("project", narrow["project"])) if v})
                    back_path = (route if route.startswith("/task/") else "/") + (f"?{filter_qs}" if filter_qs else "")
                    quick = quick_add_form(csrf, back=back_path, people=people, recent=recent, projects=proj_list,
                                           executors=enrolled, heartbeats=heartbeats)
                if owner and route == "/calendar":
                    with closing(connect(app.db)) as conn:
                        proj_list = [(r[0], r[1]) for r in conn.execute(
                            "SELECT id, title FROM projects WHERE workspace_id=? AND state='active' ORDER BY title",
                            (actor.workspace_id,))]
                if route.startswith("/task/"):
                    page = render_task(app.tasks, actor, app.db, route[len("/task/"):], now,
                                       owner_panel=(lambda t, slot, tz: task_panel(csrf, dict(
                                           t, people=people, recent=recent, projects=proj_list, team=team, executors=enrolled,
                                           heartbeats=heartbeats, all_members=all_members, owner_id=actor.principal_id,
                                           merge_targets=merge_targets), slot, tz))
                                       if owner else None,
                                       notice=notice(q) if owner else "", owner_html=quick, owner_csrf=csrf,
                                       search=search, project=narrow["project"],
                                       companion_bot_id=app.companion_bot_id if app.companion_token else "")
                elif route == "/calendar":
                    page = render_calendar(app.tasks, actor, app.db, now, range_kind=q.get("range", "month"),
                                           owner=owner, month=q.get("month"), selected_day=q.get("day"),
                                           owner_csrf=csrf, projects=proj_list,
                                           notice=notice(q) if owner else "", **narrow)
                elif route == "/timeline":
                    page = render_timeline(app.tasks, actor, app.db, now, range_kind=q.get("range", "week"),
                                           owner=owner, kind=q.get("kind"), view_mode=q.get("view", "feed"), **narrow)
                elif route == "/projects":
                    page = render_projects(app.tasks, actor, app.db, now, owner=owner,
                                           owner_csrf=csrf, notice=notice(q) if owner else "",
                                           show_done=q.get("show_done") == "1", **narrow)
                elif route == "/schedules":
                    page = render_schedules(app.tasks, actor, app.db, now, project=narrow["project"],
                                            owner=owner, owner_csrf=csrf, notice=notice(q) if owner else "")
                elif route == "/life":
                    page = render_life(actor, app.db, now, app.life, owner=owner)
                else:
                    page = render_dashboard(app.tasks, actor, app.db, now, owner_html=quick,
                                            notice=notice(q) if owner else "", owner_csrf=csrf,
                                            search=search, project=narrow["project"],
                                            companion_bot_id=app.companion_bot_id if app.companion_token else "")
            except WorkbenchError as exc:
                return self._send(404 if exc.code in ("NOT_FOUND", "FORBIDDEN") else 400, {"code": exc.code})
            self._send(200, page.encode("utf-8"), "text/html")

        def _owner_post(self):
            """POST /owner/ops: one owner form, then back to the page it came from (303) with a notice."""
            if app.check_dashboard(self.headers.get("Authorization")) != "owner":
                return self._send(401 if not app.owner_actor else 403, {"code": "UNAUTHORIZED"})
            origin = self.headers.get("Origin")
            # Same host, any port (including multi-hop X-Forwarded-Host / Forwarded / WORKBENCH_ALLOWED_ORIGINS).
            # The csrf value below is what proves the form came from this page.
            if not _is_allowed_origin(self.headers, origin):
                return self._send(403, {"code": "CROSS_ORIGIN"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > 500_000:
                return self._send(413, {"code": "TOO_LARGE"})
            parsed_multi = parse_qs(self._read_body(length).decode("utf-8"))
            form = {k: v[0] for k, v in parsed_multi.items() if v}
            form["__multi__"] = parsed_multi
            if not hmac.compare_digest(form.get("csrf", ""), csrf_value(app.owner_token)):
                return self._send(403, {"code": "CSRF"})
            back = form.get("back", "/")
            if not back.startswith("/") or back.startswith("//"):
                back = "/"
            try:
                result = "ok=" + quote(app.owner_form(form))
                app.emit_human_presence(
                    event_id=f"web:{form.get('action', 'op')}:{form.get('nonce') or app.clock()}",
                    activity="work",
                    focus_title=str(form.get("title") or ""),
                    is_headless=False,
                )
                if form.get("action") == "merge_task" and not (back == "/" and form.get("retire_deliverables") == "1"):
                    tgt = (form.get("target_task_id") or "").strip()
                    if tgt and all(ch.isalnum() or ch in ("-", "_") for ch in tgt):
                        back = f"/task/{tgt}"
                elif form.get("action") == "create_calendar_event":
                    ev_d = (form.get("event_date") or "").strip()
                    if len(ev_d) == 10 and ev_d[4] == "-" and ev_d[7] == "-":
                        back = f"/calendar?range=month&month={ev_d[:7]}&day={ev_d}"
                elif form.get("action") == "create_schedule" and back.startswith("/calendar"):
                    sd = (form.get("start_local_date") or "").strip()
                    if len(sd) == 10 and sd[4] == "-" and sd[7] == "-":
                        back = f"/calendar?range=month&month={sd[:7]}&day={sd}"
            except WorkbenchError as exc:
                result = "err=" + quote(str(exc)[:300])
            except (ValueError, TypeError, KeyError) as exc:
                result = "err=" + quote(str(exc)[:200])
            parsed = urlparse(back)
            clean_qs = [(k, v) for k, v in parse_qsl(parsed.query) if k not in ("ok", "err")]
            qs = urlencode(clean_qs) + ("&" if clean_qs else "") + result
            self.send_response(303)
            self.send_header("Location", f"{url_for(parsed.path or '/')}?{qs}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _requester_post(self):
            """POST /requester/ops: scoped requester form (create request, note, reply), 303 back."""
            who = app.check_dashboard(self.headers.get("Authorization"))
            if not who or not who.startswith("requester:"):
                return self._send(401 if not who else 403, {"code": "UNAUTHORIZED"})
            req_pid = who.split(":", 1)[1]
            origin = self.headers.get("Origin")
            if not _is_allowed_origin(self.headers, origin):
                return self._send(403, {"code": "CROSS_ORIGIN"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > 20_000:
                return self._send(413, {"code": "TOO_LARGE"})
            parsed_multi = parse_qs(self._read_body(length).decode("utf-8"))
            form = {k: v[0] for k, v in parsed_multi.items() if v}
            form["__multi__"] = parsed_multi
            from .requester_ui import requester_csrf, run_requester_form
            if not hmac.compare_digest(form.get("csrf", ""), requester_csrf(app.requester_tokens[req_pid])):
                return self._send(403, {"code": "CSRF"})
            back = form.get("back", "/")
            if not back.startswith("/") or back.startswith("//"):
                back = "/"
            req_actor = ActorContext(app.dashboard_actor.workspace_id, req_pid, "requester", "requester")
            try:
                result = "ok=" + quote(run_requester_form(app, req_actor, form))
            except WorkbenchError as exc:
                result = "err=" + quote(str(exc)[:300])
            except (ValueError, TypeError, KeyError) as exc:
                result = "err=" + quote(str(exc)[:200])
            parsed = urlparse(back)
            clean_qs = [(k, v) for k, v in parse_qsl(parsed.query) if k not in ("ok", "err")]
            qs = urlencode(clean_qs) + ("&" if clean_qs else "") + result
            self.send_response(303)
            self.send_header("Location", f"{url_for(parsed.path or '/')}?{qs}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            self._body_consumed = False
            if not host_api and os.environ.get("WORKBENCH_LAN_ALLOW_FORMS") != "1":
                return self._send(405, {"code": "METHOD_NOT_ALLOWED"})
            route, _ = _strip_base(self.path)
            if route == "/owner/ops":
                return self._owner_post()
            if route == "/requester/ops":
                return self._requester_post()
            if route in ("/api/mobile/quick_add", "/api/mobile/action"):
                auth_kind = app.owner_api_auth_kind(self.headers.get("Authorization"))
                if not auth_kind:
                    return self._send(401, {"ok": False, "code": "UNAUTHORIZED"})
                basic_csrf_header_ok = True
                if auth_kind == "basic":
                    ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if ctype != "application/json":
                        return self._send(415, {"ok": False, "code": "UNSUPPORTED_MEDIA_TYPE",
                                                "message": "Content-Type must be application/json"})
                    sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                    if sec_fetch == "cross-site":
                        return self._send(403, {"ok": False, "code": "CROSS_ORIGIN"})
                    origin = self.headers.get("Origin")
                    if not _is_allowed_origin(self.headers, origin, require_origin=True):
                        return self._send(403, {"ok": False, "code": "CROSS_ORIGIN"})
                    expected_csrf = csrf_value(app.owner_token)
                    x_csrf = self.headers.get("X-CSRF-Token")
                    x_req_with = (self.headers.get("X-Requested-With") or "").strip()
                    if x_csrf is not None:
                        if not hmac.compare_digest(x_csrf, expected_csrf):
                            return self._send(403, {"ok": False, "code": "CSRF"})
                        basic_csrf_header_ok = True
                    elif x_req_with:
                        basic_csrf_header_ok = True
                    else:
                        basic_csrf_header_ok = False
                length = int(self.headers.get("Content-Length") or 0)
                if length > 64_000:
                    return self._send(413, {"ok": False, "code": "TOO_LARGE"})
                try:
                    body = json.loads(self._read_body(length).decode("utf-8") or "{}")
                    if not isinstance(body, dict):
                        raise InvalidOperation("JSON body must be an object")
                    if auth_kind == "basic" and not basic_csrf_header_ok:
                        body_csrf = body.get("csrf")
                        if not isinstance(body_csrf, str) or not hmac.compare_digest(body_csrf, csrf_value(app.owner_token)):
                            return self._send(403, {"ok": False, "code": "CSRF"})
                    res = (app.mobile_quick_add(body) if route == "/api/mobile/quick_add"
                           else app.mobile_action(body))
                    app.emit_human_presence(
                        event_id=f"mobile:{body.get('action') or 'quick_add'}:{body.get('idempotency_key') or app.clock()}",
                        activity="work",
                        focus_title=str(body.get("title") or ""),
                        is_headless=False,
                    )
                    return self._send(200, res)
                except WorkbenchError as exc:
                    status = workbench_error_http_status(exc.code, default=400, include_conflict=False)
                    return self._send(status, {"ok": False, "code": exc.code, "message": str(exc),
                                               "details": exc.details})
                except (ValueError, TypeError) as exc:
                    return self._send(400, {"ok": False, "code": "INVALID_JSON", "message": str(exc)[:200]})
            if not host_api:
                return self._send(405, {"code": "METHOD_NOT_ALLOWED"})
            auth = self.headers.get("Authorization")
            if route in ("/v1/executor/send_owner_file", "/v1/executor/send_agent_file"):
                executor = executors.resolve(app.db, auth)
                if executor is None:
                    return self._send(401, {"code": "UNAUTHORIZED"})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length <= 0:
                        return self._send(400, {"code": "EMPTY_FILE", "message": "file body is empty"})
                    if length > MAX_OWNER_FILE_BYTES:
                        return self._send(413, {"code": "TOO_LARGE", "message": "file exceeds 50 MB limit"})
                    chunks: list[bytes] = []
                    remaining = length
                    self._body_consumed = True
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 262_144))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    raw_bytes = b"".join(chunks)
                    if len(raw_bytes) != length:
                        return self._send(400, {"code": "INCOMPLETE_UPLOAD", "message": "truncated upload body"})
                    filename = unquote(self.headers.get("X-File-Name") or "file.bin")
                    tid = (self.headers.get("X-Task-Id") or "").strip()
                    if route == "/v1/executor/send_owner_file":
                        caption = unquote(self.headers.get("X-Caption") or "")
                        file_kind = (self.headers.get("X-File-Kind") or "document").strip()
                        ikey = (self.headers.get("X-Idempotency-Key") or "").strip()
                        result = app.executor_send_owner_file(
                            executor,
                            filename=filename,
                            raw_bytes=raw_bytes,
                            caption=caption,
                            kind=file_kind,
                            task_id=tid,
                            idempotency_key=ikey,
                        )
                    else:
                        to_exec = (self.headers.get("X-To-Executor") or "").strip()
                        note = unquote(self.headers.get("X-Note") or "")
                        result = app.executor_send_agent_file(
                            executor,
                            to_executor_id=to_exec,
                            filename=filename,
                            raw_bytes=raw_bytes,
                            note=note,
                            task_id=tid,
                        )
                    return self._send(200, {"ok": True, "result": result})
                except WorkbenchError as exc:
                    return self._send(exc.http_status, {"error": exc.to_dict()})
                except (ValueError, TypeError) as exc:
                    return self._send(400, {"code": "BAD_REQUEST", "message": str(exc)[:200]})
            if route == "/v1/executor/download_agent_file":
                executor = executors.resolve(app.db, auth)
                if executor is None:
                    return self._send(401, {"code": "UNAUTHORIZED"})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 64_000:
                        return self._send(413, {"code": "TOO_LARGE"})
                    body = json.loads(self._read_body(length) or b"{}")
                    meta, raw_bytes = app.executor_download_agent_file(executor, file_id=str(body.get("file_id") or ""))
                    from urllib.parse import quote as _urlquote
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.send_header("X-File-Name", _urlquote(str(meta.get("filename") or "file.bin")))
                    self.send_header("X-File-Sha256", str(meta.get("sha256") or ""))
                    self.send_header("X-From-Executor", str(meta.get("from_executor_id") or ""))
                    self.send_header("X-Executor-Id", executor.principal_id)
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return
                except WorkbenchError as exc:
                    return self._send(exc.http_status, {"error": exc.to_dict()})
                except (ValueError, TypeError) as exc:
                    return self._send(400, {"code": "BAD_REQUEST", "message": str(exc)[:200]})
            executor_route = route in (
                "/v1/executor/inbox", "/v1/executor/claim", "/v1/executor/report",
                "/v1/executor/roster", "/v1/executor/handoff", "/v1/executor/delegate", "/v1/executor/checkpoint",
                "/v1/executor/heartbeat", "/v1/executor/ask_human", "/v1/executor/request_approval",
                "/v1/executor/submit_deliverable", "/v1/executor/submit_review", "/v1/executor/submit_triage",
                "/v1/executor/memory_search", "/v1/executor/memory_tree", "/v1/executor/memory_write",
                "/v1/executor/task_query", "/v1/executor/apply_approved_ops",
                "/v1/executor/resume_task", "/v1/executor/promote_session_task",
                "/v1/executor/find_active_tasks", "/v1/executor/merge_tasks", "/v1/executor/interactive_close",
                "/v1/executor/pipeline_trace", "/v1/executor/pipeline_explain",
                "/v1/executor/pipeline_export_timeline",
                "/v1/executor/full_triage_packet", "/v1/executor/submit_full_triage",
                "/v1/executor/list_agent_files",
                "/v1/executor/worktree_sync", "/v1/executor/worktree_ops",
            )
            executor = executors.resolve(app.db, auth) if executor_route else None
            if executor_route and executor is None:
                return self._send(401, {"code": "UNAUTHORIZED"})
            host = not executor_route and app.check_host(auth, worker=self.headers.get("X-WorkBench-Worker"))
            # Nothing is read from a caller holding neither token; a companion is checked against the body below.
            if not executor and not host and not (app.companion_token and auth and hmac.compare_digest(auth, f"Bearer {app.companion_token}")):
                return self._send(401, {"code": "UNAUTHORIZED"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 1_000_000:
                    return self._send(413, {"code": "TOO_LARGE"})
                body = json.loads(self._read_body(length) or b"{}")
                if not isinstance(body, dict):
                    raise InvalidOperation("body must be a JSON object")
                if executor:
                    action = route.rsplit("/", 1)[1]
                    if action == "inbox":
                        result = executors.inbox(app.db, executor, now=app.clock())
                    elif action == "roster":
                        result = executors.roster_details(app.db, executor, now=app.clock())
                    elif action == "heartbeat":
                        result = executors.record_heartbeat(app.db, executor, body, now=app.clock())
                    elif action == "worktree_sync":
                        result = worktrees.sync_worktree(app.db, executor, body, now=app.clock())
                        wt_row = result.get("worktree") if isinstance(result, dict) else None
                        if isinstance(wt_row, dict) and wt_row.get("state") == "merged":
                            app.auto_close_task_after_worktree_merge(wt_row)
                    elif action == "worktree_ops":
                        result = worktrees.list_pending_ops(
                            app.db,
                            executor,
                            host_id=str(body.get("host_id") or ""),
                            now=app.clock(),
                        )
                    elif action == "memory_search":
                        result = app.memory_bridge.search(
                            executor, query=body.get("query", ""),
                            limit=int(body.get("limit", 5)), mode=body.get("mode", "auto"),
                            include_spans=bool(body.get("include_spans", False)),
                        )
                    elif action == "memory_tree":
                        req_pm = str(body.get("profile_mode") or "work").strip().lower() or "work"
                        if req_pm != "work":
                            raise Forbidden("executors may only mount memory_tree with profile_mode='work'")
                        result = app.memory_bridge.tree_mount(
                            executor,
                            scope=body.get("scope"),
                            profile_mode="work",
                            stable_key=body.get("stable_key"),
                            module_hints=body.get("module_hints"),
                            query=str(body.get("query") or ""),
                            include_analogies=bool(body.get("include_analogies", True)),
                            include_frontier=bool(body.get("include_frontier", True)),
                            include_tentative_run_id=body.get("include_tentative_run_id"),
                            max_contracts=int(body.get("max_contracts", 12)),
                            max_scars=int(body.get("max_scars", 8)),
                            max_frontier=int(body.get("max_frontier", 6)),
                            as_of=body.get("as_of"),
                        )
                    elif action == "memory_write":
                        if body.get("inline_proposal") or body.get("updates_sb_ids") or body.get("contradicts_sb_ids"):
                            raise Forbidden(
                                "executors cannot supply inline_proposal, updates_sb_ids, or contradicts_sb_ids"
                            )
                        result = app.memory_bridge.write(
                            executor, summary=body.get("summary", ""),
                            idempotency_key=body.get("idempotency_key", ""),
                            task_id=body.get("task_id"), assignment_id=body.get("assignment_id"),
                            session_id=body.get("session_id"), source_ref=body.get("source_ref"),
                            source_kind="tool_log",
                            facets=body.get("facets"),
                            standing=False,
                            occurred_at_hint=body.get("occurred_at_hint"),
                            inline_proposal=None,
                            after_sb_ids=body.get("after_sb_ids"),
                            updates_sb_ids=None,
                            contradicts_sb_ids=None,
                        )
                    elif action == "task_query":
                        from .audit_query import query as audit_query
                        result = audit_query(app.db, app.tasks, executor, body)
                        result["executor_id"] = executor.principal_id
                    elif action == "list_agent_files":
                        result = app.executor_list_agent_files(
                            executor,
                            include_downloaded=bool(body.get("include_downloaded")),
                            direction=str(body.get("direction") or "inbox"),
                        )
                    elif action == "find_active_tasks":
                        result = executors.find_active_tasks(
                            app.db,
                            executor,
                            project_id=str(body.get("project_id") or ""),
                            query=str(body.get("query") or ""),
                            limit=int(body.get("limit", 15)),
                        )
                    elif action == "pipeline_trace":
                        from .pipeline_query import pipeline_trace
                        result = pipeline_trace(
                            app.db,
                            app.memory_bridge,
                            executor,
                            body,
                            statebar_fetcher=lambda q: app.statebar_bridge.fetch_snapshot(q),
                            now=app.clock(),
                        )
                    elif action == "pipeline_explain":
                        from .pipeline_query import pipeline_explain
                        result = pipeline_explain(
                            app.db,
                            executor,
                            body,
                            statebar_snapshot=(
                                app.statebar_bridge.fetch_snapshot("")
                                if str(body.get("subject_kind") or "").strip().lower() == "notice"
                                else None
                            ),
                            now=app.clock(),
                        )
                    elif action == "pipeline_export_timeline":
                        from .pipeline_query import pipeline_export_timeline
                        result = pipeline_export_timeline(
                            app.db,
                            app.memory_bridge,
                            executor,
                            body,
                            now=app.clock(),
                        )
                    elif action == "full_triage_packet":
                        from .full_triage import build_full_domain_triage_packet
                        result = build_full_domain_triage_packet(
                            app.db,
                            app.memory_bridge,
                            executor,
                            statebar_fetcher=lambda q: app.statebar_bridge.fetch_snapshot(q),
                            stale_days=int(body.get("stale_days", 2)),
                            limit=int(body.get("limit", 25)),
                            now=app.clock(),
                        )
                    elif action == "submit_full_triage":
                        from .full_triage import submit_full_domain_triage
                        result = submit_full_domain_triage(app.db, executor, body, now=app.clock())
                    else:
                        key = body.get("idempotency_key")
                        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 180:
                            raise InvalidOperation("idempotency_key is required (maximum 180 characters)")
                        if action == "apply_approved_ops":
                            op = {"op": "executor_apply_approved_ops", "evidence_type": "verified_tool",
                                  "approval_id": body.get("approval_id"), "operations": body.get("operations")}
                        elif action in ("claim", "report"):
                            op = {"op": "executor_receipt", "assignment_id": body.get("assignment_id"), "action": action,
                                  "evidence_type": "system" if action == "claim" else "reported_third_party"}
                            if action == "claim" and "lease_seconds" in body:
                                op["lease_seconds"] = body["lease_seconds"]
                            if action == "report":
                                op.update(text=body.get("text"), final=body.get("final", False),
                                          failed=bool(body.get("failed", False)))
                                for extra_key in (
                                    "exit_code", "stop_reason", "error_summary",
                                    "progress_fingerprint", "git_head", "changed_files_digest", "error_signature",
                                    "next_action", "next_step", "keep_ready", "milestone",
                                ):
                                    if extra_key in body and body[extra_key] is not None:
                                        op[extra_key] = body[extra_key]
                        elif action == "checkpoint":
                            op = {"op": "executor_checkpoint", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "next_action", "completed_steps",
                                                          "unverified", "blockers", "artifact_refs", "repo_ref") if k in body}}
                        elif action == "handoff":
                            op = {"op": "executor_handoff", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "to_executor_id", "next_action",
                                                          "completed_steps", "unverified", "blockers",
                                                          "artifact_refs", "repo_ref", "reason") if k in body}}
                        elif action == "delegate":
                            op = {"op": "executor_delegate", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("title", "goal", "next_action", "to_executor_id",
                                                          "parent_assignment_id", "project_id", "priority", "step_kind",
                                                          "completed_steps", "unverified", "blockers",
                                                          "artifact_refs", "repo_ref", "reason") if k in body}}
                        elif action == "ask_human":
                            op = {"op": "executor_ask_human", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "question", "title", "details",
                                                          "request_kind", "target", "urgency", "due_at",
                                                          "next_action", "completed_steps", "unverified",
                                                          "blockers", "artifact_refs", "repo_ref") if k in body}}
                            if "attachments" in body:
                                op["attachments"] = _sanitize_executor_attachments(body.get("attachments"))
                        elif action == "request_approval":
                            op = {"op": "executor_request_approval", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "summary", "tool_name", "action_details",
                                                          "expires_hours", "next_action", "completed_steps",
                                                          "unverified", "blockers", "artifact_refs", "repo_ref") if k in body}}
                        elif action == "submit_deliverable":
                            op = {"op": "executor_submit_deliverable", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "title", "artifact_ref", "summary",
                                                          "boss_summary", "verify_hint",
                                                          "boss_why", "boss_what", "boss_blocker", "boss_verify",
                                                          "deliverable_id", "artifact_slot", "risk_tier",
                                                          "keep_open", "milestone", "next_action", "next_step",
                                                          "kind", "executor_model",
                                                          "worktree_evidence") if k in body}}
                            if "attachments" in body:
                                op["attachments"] = _sanitize_executor_attachments(body.get("attachments"))
                        elif action == "submit_review":
                            op = {"op": "executor_submit_review", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "verdict", "summary",
                                                          "boss_why", "boss_what", "boss_blocker", "boss_verify",
                                                          "checks", "issues", "evidence_cmds", "review_tier",
                                                          "report_ref", "reviewer_model") if k in body}}
                        elif action == "submit_triage":
                            op = {"op": "executor_submit_triage", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("assignment_id", "summary", "recommendations",
                                                          "reviewer_model") if k in body}}
                        elif action == "resume_task":
                            op = {"op": "executor_resume", "evidence_type": "verified_tool",
                                  **{k: body[k] for k in ("task_id", "reason", "lease_seconds") if k in body}}
                        elif action == "promote_session_task":
                            op = {"op": "executor_promote_session", "evidence_type": "explicit_user",
                                  **{k: body[k] for k in ("title", "goal", "next_action", "session_id", "project_id",
                                                          "attach_task_id", "child_task_ids", "priority",
                                                          "reason", "lease_seconds") if k in body}}
                        elif action == "merge_tasks":
                            op = {"op": "executor_merge_tasks", "evidence_type": "reported_third_party",
                                  **{k: body[k] for k in ("source_task_id", "target_task_id", "reason") if k in body}}
                        elif action == "interactive_close":
                            op = {"op": "executor_interactive_close", "evidence_type": "explicit_user",
                                  **{k: body[k] for k in ("task_id", "assignment_id", "title", "goal",
                                                          "project_id", "priority", "done", "summary",
                                                          "confirm_evidence", "session_id",
                                                          "interactive_channel", "is_headless") if k in body}}
                        result = app.tasks.apply(actor=executor, idempotency_key=f"exec:{executor.principal_id}:{key}",
                                                 operations=[op])[0]
                        if isinstance(result, dict):
                            if action in ("report", "submit_deliverable", "checkpoint", "handoff", "interactive_close"):
                                raw_notes = body.get("agent_notes")
                                if isinstance(raw_notes, str) and raw_notes.strip():
                                    mem_note = app.route_agent_notes_to_memory(
                                        executor,
                                        action=action,
                                        idempotency_key=key,
                                        agent_notes=raw_notes,
                                        task_id=result.get("task_id") or body.get("task_id"),
                                        assignment_id=result.get("assignment_id") or body.get("assignment_id"),
                                        session_id=body.get("session_id"),
                                        note_kind="agent_note",
                                        artifact_slot=result.get("artifact_slot") or body.get("artifact_slot"),
                                        auto_chain_task=True,
                                    )
                                    if mem_note is not None:
                                        result["agent_notes_memory"] = mem_note
                            if action == "submit_deliverable":
                                slot_mem = app.sync_deliverable_slot_memory(
                                    executor,
                                    result=result,
                                    body=body,
                                    idempotency_key=key,
                                )
                                if slot_mem is not None:
                                    result["deliverable_slot_memory"] = slot_mem
                            if action == "merge_tasks":
                                merge_mem = app.sync_merge_memory(
                                    executor,
                                    merge_result=result,
                                    idempotency_key=key,
                                )
                                if merge_mem is not None:
                                    result["merge_memory"] = merge_mem
                            if action == "submit_review":
                                rev_verdict = str(result.get("verdict") or body.get("verdict") or "").strip().lower()
                                rev_issues = result.get("issues") or []
                                lesson_lines = [
                                    f"- [{it.get('severity','medium')}] {it.get('title','')}"
                                    + (f"：{it.get('detail','')}" if it.get("detail") else "")
                                    for it in rev_issues[:8]
                                ]
                                lesson_note = (
                                    f"审单教训（{result.get('verdict','')} · {result.get('review_tier','deep')}）：\n"
                                    + ("\n".join(lesson_lines) if lesson_lines else str(body.get("summary") or result.get("summary") or ""))
                                ).strip()
                                if rev_verdict in ("fail", "failed", "rejected", "rework", "changes_requested"):
                                    mem_lesson = app.sync_deliverable_decision_memory(
                                        executor,
                                        deliverable_id=result.get("deliverable_id"),
                                        task_id=result.get("task_id"),
                                        decision="rejected",
                                        reason=lesson_note,
                                        idempotency_key=f"rev:{result.get('review_id') or key}",
                                    )
                                    if mem_lesson is not None:
                                        result["review_lesson_memory"] = mem_lesson
                                elif rev_issues:
                                    mem_lesson = app.route_agent_notes_to_memory(
                                        executor,
                                        action="review_lesson",
                                        idempotency_key=f"rev:{result.get('review_id') or key}",
                                        agent_notes=lesson_note,
                                        task_id=result.get("task_id"),
                                        assignment_id=result.get("assignment_id"),
                                        note_kind="review_lesson",
                                        auto_chain_task=True,
                                    )
                                    if mem_lesson is not None:
                                        result["review_lesson_memory"] = mem_lesson
                            if action in ("claim", "resume_task", "promote_session_task"):
                                prewarm_hints, prewarm_tree = app.prewarm_work_memory_bundle(
                                    executor,
                                    task_id=result.get("task_id") or body.get("task_id"),
                                    module_hints=body.get("module_hints"),
                                    include_tentative_run_id=body.get("include_tentative_run_id"),
                                )
                                result["memory_hints"] = prewarm_hints
                                if prewarm_tree is not None:
                                    result["memory_tree"] = prewarm_tree
                            if action in ("promote_session_task", "interactive_close") and not bool(body.get("is_headless")):
                                app.emit_human_presence(
                                    event_id=f"exec:{action}:{key}",
                                    activity="coding",
                                    focus_title=str(result.get("title") or body.get("title") or ""),
                                    is_headless=bool(body.get("is_headless")),
                                )
                    return self._send(200, {"ok": True, "result": result})
                if not host and not app.check_companion(auth, route, body):
                    return self._send(403, {"code": "FORBIDDEN"})
                return self._send(200, {"ok": True, "result": app.handle(route, body)})
            except LookupError:
                return self._send(404, {"code": "NOT_FOUND"})
            except WorkbenchError as exc:
                status = workbench_error_http_status(exc.code, default=422)
                return self._send(status, {"ok": False, "error": exc.to_dict()})
            except (ValueError, TypeError) as exc:
                return self._send(422, {"ok": False, "error": {"code": "INVALID", "message": str(exc)[:300]}})
            except sqlite3.OperationalError as exc:
                return self._send(503, {"ok": False, "error": {"code": "BUSY", "message": str(exc)[:200]}})
            except sqlite3.Error as exc:
                return self._send(409, {"ok": False, "error": {"code": "CONSTRAINT", "message": str(exc)[:200]}})

    return Handler


def _status_reply(handler, app: WorkbenchApp) -> None:
    if not app.status_token or not app.dashboard_actor:
        return handler._send(404, {"code": "NOT_FOUND"})
    if not app.check_status(handler.headers.get("Authorization")):
        return handler._send(401, {"code": "UNAUTHORIZED"})
    try:
        return handler._send(200, app.status())
    except WorkbenchError as exc:
        return handler._send(503, {"code": exc.code})


def make_status_handler(app: WorkbenchApp):
    """A listener that serves only GET /status/v1 — what may be exposed to the LAN for the indicator."""
    class StatusHandler(BaseHTTPRequestHandler):
        server_version = "WorkBench-status/1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, status: int, payload: Any, content_type: str = "application/json") -> None:
            if status >= 400:
                _drain_small_post_body(self)
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.split("?")[0] != "/status/v1":
                return self._send(404, {"code": "NOT_FOUND"})
            return _status_reply(self, app)

        def do_POST(self):
            self._body_consumed = False
            return self._send(405, {"code": "METHOD_NOT_ALLOWED"})
    return StatusHandler


def serve(app: WorkbenchApp, *, host: str = "127.0.0.1", port: int = 8790, timer_seconds: int = 30) -> None:
    stop = threading.Event()

    import os
    from .notices import sweep
    from .patrol import patrol_all_workspaces
    from .promotion import review_delegations
    from .storage import backup
    from .watchers import poll_watches
    backup_dir = os.environ.get("WORKBENCH_BACKUP_DIR")
    patrol_enabled = os.environ.get("WORKBENCH_PATROL_ENABLED", "1") != "0"
    auto_sleep_enabled = os.environ.get("WORKBENCH_MRMEM_AUTO_SLEEP", "1") != "0"

    def timers():
        ticks = 0
        while not stop.wait(timer_seconds):
            ticks += 1
            jobs = [("timers", lambda: fire_due(app.db, now=app.clock())),
                    ("notices", lambda: sweep(app.db, now=app.clock())),
                    ("memory retry", lambda: app.memory_bridge.replay_pending(limit=10))]
            if ticks % max(1, 300 // timer_seconds) == 0:       # every ~5 minutes
                jobs.append(("watches", lambda: poll_watches(app.db, now=app.clock())))
                if patrol_enabled:
                    jobs.append(("patrol", lambda: patrol_all_workspaces(app.db, now=app.clock())))
                if auto_sleep_enabled:
                    jobs.append(("memory sleep", lambda: app.memory_bridge.maybe_idle_sleep()))
            if ticks % max(1, 86400 // timer_seconds) == 1:     # once a day (and at start)
                jobs.append(("delegation review", lambda: review_delegations(app.db, now=app.clock())))
                if backup_dir:
                    jobs.append(("backup", lambda: backup(app.db, backup_dir)))
            for name, job in jobs:
                try:
                    job()
                except Exception as exc:  # noqa: BLE001 - keep the loop alive; surface in logs
                    print(f"{name} error: {exc}", flush=True)

    threading.Thread(target=timers, daemon=True).start()
    # Optional second listener with only GET /status/v1, e.g. WORKBENCH_STATUS_BIND=0.0.0.0:8791, so a
    # desktop indicator on another machine can read it while everything else stays on loopback.
    # LAN listener for other devices (phone, other PCs): read-only dashboard + /status/v1, no Host API.
    lan_bind = os.environ.get("WORKBENCH_LAN_BIND")
    if lan_bind:
        l_host, _, l_port = lan_bind.rpartition(":")
        lan_server = ThreadingHTTPServer((l_host or "0.0.0.0", int(l_port)), make_handler(app, host_api=False))
        threading.Thread(target=lan_server.serve_forever, daemon=True).start()
        lan_mode = ("dashboard + forms + status; Host API disabled"
                    if os.environ.get("WORKBENCH_LAN_ALLOW_FORMS") == "1"
                    else "read-only dashboard + status; POST disabled")
        print(f"WorkBench LAN ({lan_mode}) listening on {l_host}:{l_port}", flush=True)
    status_bind = os.environ.get("WORKBENCH_STATUS_BIND")
    if status_bind and app.status_token:
        s_host, _, s_port = status_bind.rpartition(":")
        status_server = ThreadingHTTPServer((s_host or "127.0.0.1", int(s_port)), make_status_handler(app))
        threading.Thread(target=status_server.serve_forever, daemon=True).start()
        print(f"WorkBench status listening on {s_host}:{s_port}", flush=True)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"WorkBench listening on {host}:{port}", flush=True)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
