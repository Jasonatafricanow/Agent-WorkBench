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
import html
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .approvals import ApprovalService
from .contracts import ActorContext
from .dispatcher import Dispatcher
from .errors import ConflictError, Forbidden, InvalidOperation, NotFound, WorkbenchError
from .identity import SqlIdentityProvider, finish_inbound, record_edit, record_inbound, record_outbound_card, record_retract
from .insights import schedule_load, stagnation
from . import executors, views, worktrees
from .outboxes import DeliveryOutbox, MemoryPointerQueue
from .panel_base import base_path, url_for
from .runtime_bridge import HostOutcome
from .scheduler import fire_due, observe_watch
from .storage import connect, utc_now, write_transaction
from .task_service import SqliteTaskService, latest_done_summary


def _origin_hostname(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    if "://" in text:
        host = urlparse(text).hostname
    else:
        host = urlparse("//" + text).hostname
    return host.lower() if host else None


def _is_allowed_origin(headers, origin: str | None, *, require_origin: bool = False) -> bool:
    """Same-host Origin check; rejects Origin: null and trusts forwarded headers only when WORKBENCH_TRUST_PROXY=1."""
    if origin is None or not str(origin).strip():
        return not require_origin
    clean_origin = str(origin).strip()
    if clean_origin.lower() == "null":
        return False
    origin_host = _origin_hostname(clean_origin)
    if not origin_host:
        return False
    allowed: set[str] = set()
    trust_proxy = os.environ.get("WORKBENCH_TRUST_PROXY") == "1"
    host_headers = ("Host", "X-Forwarded-Host") if trust_proxy else ("Host",)
    for hdr_name in host_headers:
        raw = headers.get(hdr_name)
        if not raw:
            continue
        for part in raw.split(","):
            h = _origin_hostname(part)
            if h:
                allowed.add(h)
    if trust_proxy:
        fwd = headers.get("Forwarded")
        if fwd:
            for item in fwd.split(","):
                for seg in item.split(";"):
                    k, sep, v = seg.strip().partition("=")
                    if sep and k.strip().lower() == "host":
                        h = _origin_hostname(v.strip().strip('"'))
                        if h:
                            allowed.add(h)
    extra_env = os.environ.get("WORKBENCH_ALLOWED_ORIGINS", "")
    for part in extra_env.split(","):
        h = _origin_hostname(part)
        if h:
            allowed.add(h)
    return origin_host in allowed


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
        except PermissionError:
            raise Forbidden("memory access denied")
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
        ws = str(workspace_id or "").strip()
        if self.owner_actor is not None and (not ws or ws == self.owner_actor.workspace_id):
            return self.owner_actor
        with closing(connect(self.db)) as conn:
            if ws:
                row = conn.execute(
                    "SELECT id, owner_id FROM workspaces WHERE id=?", (ws,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id, owner_id FROM workspaces ORDER BY rowid LIMIT 1"
                ).fetchone()
        if row is None or not row["owner_id"]:
            return None
        return ActorContext(str(row["id"]), str(row["owner_id"]), "owner", "owner")

    def _worktrees_request(self, body: dict, *, now: str) -> dict:
        ws = str(body.get("workspace_id") or "").strip()
        requested_by = str(body.get("requested_by") or "").strip()
        source_prefix = "companion"
        if body.get("identity"):
            actor = self.actor(body)
            if actor.role != "owner":
                raise Forbidden("only owner may request worktree merge or prune")
            ws = ws or actor.workspace_id
            bot_id = str((body.get("identity") or {}).get("bot_id") or "companion").strip()
            source_prefix = f"companion:{bot_id}"
            if not requested_by:
                requested_by = f"{source_prefix}:{actor.principal_id}"
        act = str(body.get("action") or body.get("wt_action") or "").strip().lower()
        if act in ("accept_and_merge", "resume", "switch_host"):
            msg, detail = self._execute_owner_worktree_action(
                task_id=str(body.get("task_id") or ""),
                wt_action=act,
                host_id=str(body.get("host_id") or ""),
                deliverable_id=str(body.get("deliverable_id") or ""),
                merge_mode=str(body.get("merge_mode") or "merge_ff").strip().lower(),
                target_executor_id=str(body.get("target_executor_id") or ""),
                allow_unpushed_reset=bool(body.get("allow_unpushed_reset")),
                reason=str(body.get("reason") or ""),
                source_prefix=source_prefix,
                key=str(body.get("idempotency_key") or body.get("key") or ""),
                workspace_id=ws,
            )
            return {"message": msg, **detail}
        wt = worktrees.request_worktree_action(
            self.db,
            ws,
            task_id=str(body.get("task_id") or ""),
            action=act,
            host_id=str(body.get("host_id") or ""),
            requested_by=requested_by or "owner",
            reason=str(body.get("reason") or ""),
            now=now,
        )
        labels = {
            "merge_ff": "快速合并 (FF)",
            "merge_squash": "Squash 合并",
            "prune": "安全清理",
            "discard": "强制丢弃工作树",
        }
        lbl = labels.get(act, act)
        return {
            "message": f"已向 {wt['host_id']} 下发「{lbl}」指令（{wt['branch_name']}）",
            "worktree": wt,
        }

    def auto_close_task_after_worktree_merge(self, wt_row: dict[str, Any]) -> None:
        if wt_row.get("state") != "merged":
            return
        owner_actor = self._resolve_owner_actor(str(wt_row.get("workspace_id") or ""))
        if owner_actor is None:
            return
        ws = owner_actor.workspace_id
        tid = str(wt_row.get("task_id") or "").strip()
        if not tid:
            return
        with closing(connect(self.db)) as conn:
            trow = conn.execute(
                "SELECT state, version FROM tasks WHERE workspace_id=? AND id=?", (ws, tid)
            ).fetchone()
            if trow is None or trow["state"] in ("DONE", "CANCELLED"):
                return
            dlvs = conn.execute(
                """SELECT status, keep_open FROM deliverables
                   WHERE workspace_id=? AND task_id=?
                   ORDER BY updated_at DESC, rowid DESC""",
                (ws, tid),
            ).fetchall()
        if not dlvs:
            return
        latest = dlvs[0]
        latest_closable = latest["status"] == "ACCEPTED" and int(latest["keep_open"] or 0) == 0
        has_pending = any(r["status"] not in ("ACCEPTED", "REJECTED") for r in dlvs)
        if not latest_closable or has_pending:
            return
        head_tag = (wt_row.get("head_sha") or "merged")[:12]
        try:
            self.tasks.apply(
                actor=owner_actor,
                idempotency_key=f"wt-merged-close:{tid}:{head_tag}",
                operations=[{
                    "op": "transition",
                    "task_id": tid,
                    "expected_version": int(trow["version"]),
                    "to": "DONE",
                    "evidence_type": "verified_tool",
                    "source_ref": (
                        f"worktree:{wt_row.get('host_id', '')}:{wt_row.get('branch_name', '')}"
                    ),
                    "reason": f"Host ({wt_row.get('host_id')}) 已完成本地主干合并，自动结案",
                }],
            )
        except WorkbenchError:
            pass

    def _owner_wt_accept_and_merge(
        self,
        *,
        owner_actor: ActorContext,
        clean_tid: str,
        clean_did: str,
        host_id: str,
        merge_mode: str,
        reason: str,
        source_prefix: str,
        eff_key: str,
        req_by: str,
        now: str,
    ) -> tuple[str, dict[str, Any]]:
        ws = owner_actor.workspace_id
        mode = merge_mode if merge_mode in ("merge_ff", "merge_squash") else "merge_ff"
        with closing(connect(self.db)) as conn:
            if clean_did:
                drow = conn.execute(
                    """SELECT d.id, d.task_id, d.status, d.keep_open, t.version, t.state
                       FROM deliverables d
                       JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                       WHERE d.workspace_id=? AND d.id=?""",
                    (ws, clean_did),
                ).fetchone()
            elif clean_tid:
                drow = conn.execute(
                    """SELECT d.id, d.task_id, d.status, d.keep_open, t.version, t.state
                       FROM deliverables d
                       JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                       WHERE d.workspace_id=? AND d.task_id=?
                         AND d.status NOT IN ('ACCEPTED','REJECTED')
                       ORDER BY d.updated_at DESC LIMIT 1""",
                    (ws, clean_tid),
                ).fetchone()
            else:
                drow = None
        if drow is not None:
            clean_tid = clean_tid or str(drow["task_id"])
            clean_did = str(drow["id"])
            base = {"evidence_type": "explicit_user", "source_ref": f"{source_prefix}:{eff_key}"}
            if drow["status"] != "ACCEPTED":
                self.tasks.apply(
                    actor=owner_actor,
                    idempotency_key=f"{source_prefix}:am:{eff_key}",
                    operations=[{
                        "op": "update_deliverable",
                        "deliverable_id": clean_did,
                        "task_id": clean_tid,
                        "expected_version": int(drow["version"]),
                        "status": "ACCEPTED",
                        "reason": reason or "主人确认签收并授权合并工作树",
                        **base,
                    }],
                )
                self.sync_deliverable_decision_memory(
                    owner_actor,
                    deliverable_id=clean_did,
                    task_id=clean_tid,
                    decision="approved",
                    reason=reason or "签收并授权合并工作树",
                    idempotency_key=f"{source_prefix}:am-mem:{clean_did}:{eff_key}",
                )
        if not clean_tid:
            raise InvalidOperation("task_id or deliverable_id is required", field="task_id")
        wt = worktrees.request_worktree_action(
            self.db,
            ws,
            task_id=clean_tid,
            action=mode,
            host_id=host_id,
            requested_by=req_by,
            reason=reason or "主人点击签收并合并",
            now=now,
        )
        msg = (
            f"已签收并下发合并指令（{wt['branch_name']} -> "
            f"{wt['host_id']}，待合并后自动结案）"
        )
        return msg, {
            "worktree": wt,
            "deliverable_id": clean_did or None,
            "task_id": clean_tid,
        }

    def _owner_wt_reassign(
        self,
        *,
        owner_actor: ActorContext,
        clean_tid: str,
        wt_action: str,
        host_id: str,
        target_executor_id: str,
        allow_unpushed_reset: bool,
        reason: str,
        source_prefix: str,
        eff_key: str,
        now: str,
    ) -> tuple[str, dict[str, Any]]:
        ws = owner_actor.workspace_id
        if not clean_tid:
            raise InvalidOperation("task_id is required", field="task_id")
        with closing(connect(self.db)) as conn:
            enrolled = dict(executors.roster(conn, ws))
            trow = conn.execute(
                "SELECT state, version FROM tasks WHERE workspace_id=? AND id=?", (ws, clean_tid)
            ).fetchone()
            if trow is None:
                raise NotFound("task not found")
            if trow["state"] == "CANCELLED":
                raise InvalidOperation("已取消的任务不可重派续跑", field="task_id")
            wt = None
            if host_id.strip():
                rows = worktrees.list_task_worktrees_conn(
                    conn, ws, task_id=clean_tid, host_id=host_id.strip(), include_pruned=False
                )
                wt = rows[0] if rows else None
            if wt is None:
                wt = worktrees.latest_task_worktree(conn, ws, clean_tid)
            target = target_executor_id.strip()
            if wt_action == "resume" and not target:
                if wt and wt.get("executor_id") and wt["executor_id"] in enrolled:
                    target = str(wt["executor_id"])
                elif wt and wt.get("host_id"):
                    wt_host = str(wt["host_id"]).lower()
                    for eid in enrolled:
                        if worktrees.resolve_executor_host_id(conn, ws, eid).lower() == wt_host:
                            target = eid
                            break
            if not target or target not in enrolled:
                raise InvalidOperation("请选择目标在线执行 Agent", field="target_executor_id")
            target_host = worktrees.resolve_executor_host_id(conn, ws, target)
            is_cross_host = bool(
                wt is not None
                and wt.get("host_id")
                and target_host.lower() != str(wt["host_id"]).lower()
            )
            has_unpushed = bool(
                wt is not None
                and (
                    not wt.get("remote_pushed_sha")
                    or (wt.get("head_sha") and wt["head_sha"] != wt["remote_pushed_sha"])
                    or int(wt.get("dirty_count") or 0) > 0
                )
            )
            if is_cross_host and has_unpushed and not allow_unpushed_reset:
                raise InvalidOperation(
                    f"工作树 {wt['branch_name']} 在 {wt['host_id']} 存在未推送提交或未提交改动"
                    f"（remote_pushed_sha 不一致或脏工作树），跨设备切换至 {target_host} "
                    "会丢失改动；请在原设备重派续跑或勾选放弃未推改动",
                    field="target_executor_id",
                )
        base = {"evidence_type": "explicit_user", "source_ref": f"{source_prefix}:{eff_key}"}
        ops: list[dict[str, Any]] = []
        if trow["state"] in ("WAITING", "BLOCKED", "INBOX", "DONE"):
            ops.append({
                "op": "transition",
                "task_id": clean_tid,
                "expected_version": int(trow["version"]),
                "to": "READY",
                "reason": reason or f"主人重派续跑至 {enrolled[target]}",
                **base,
            })
        ops.append({
            "op": "assign_responsibility",
            "task_id": clean_tid,
            "expected_version": int(trow["version"]),
            "executor_id": target,
            "work_class": executors.REPORT_WORK_CLASS,
            "autonomy_level": "agent_bounded",
            "allowed_actions": [],
            "reason": reason or f"主人从工作树面板重派至 {enrolled[target]}",
            **base,
        })
        self.tasks.apply(
            actor=owner_actor,
            idempotency_key=f"{source_prefix}:{wt_action}:{eff_key}",
            operations=ops,
        )
        if (
            wt is not None
            and not is_cross_host
            and wt.get("state") in ("orphan_unknown", "conflict")
        ):
            with write_transaction(self.db) as conn:
                worktrees.mark_resumed_conn(conn, ws, clean_tid, wt["host_id"], stamp=now)
        msg = (
            f"已将任务重派至原设备 {enrolled[target]} 续跑"
            if not is_cross_host
            else f"已将任务切换并派单至 {enrolled[target]}，将按远端分支无缝续跑"
        )
        return msg, {"task_id": clean_tid, "target_executor_id": target}

    def _execute_owner_worktree_action(
        self,
        *,
        task_id: str,
        wt_action: str,
        host_id: str = "",
        deliverable_id: str = "",
        merge_mode: str = "merge_ff",
        target_executor_id: str = "",
        allow_unpushed_reset: bool = False,
        reason: str = "",
        source_prefix: str = "owner-web",
        key: str = "",
        workspace_id: str = "",
    ) -> tuple[str, dict[str, Any]]:
        owner_actor = self._resolve_owner_actor(workspace_id)
        if owner_actor is None:
            raise InvalidOperation("workspace owner not configured", field="workspace_id")
        ws = owner_actor.workspace_id
        now = self.clock()
        eff_key = key or f"wt-{uuid.uuid4().hex[:12]}"
        req_by = f"{source_prefix}:{owner_actor.principal_id}"
        clean_tid = task_id.strip()
        clean_did = deliverable_id.strip()

        if wt_action == "accept_and_merge":
            return self._owner_wt_accept_and_merge(
                owner_actor=owner_actor,
                clean_tid=clean_tid,
                clean_did=clean_did,
                host_id=host_id,
                merge_mode=merge_mode,
                reason=reason,
                source_prefix=source_prefix,
                eff_key=eff_key,
                req_by=req_by,
                now=now,
            )

        if wt_action in ("switch_host", "resume"):
            return self._owner_wt_reassign(
                owner_actor=owner_actor,
                clean_tid=clean_tid,
                wt_action=wt_action,
                host_id=host_id,
                target_executor_id=target_executor_id,
                allow_unpushed_reset=allow_unpushed_reset,
                reason=reason,
                source_prefix=source_prefix,
                eff_key=eff_key,
                now=now,
            )

        if wt_action in ("merge_ff", "merge_squash", "prune", "discard"):
            if not clean_tid:
                raise InvalidOperation("task_id is required", field="task_id")
            wt = worktrees.request_worktree_action(
                self.db,
                ws,
                task_id=clean_tid,
                action=wt_action,
                host_id=host_id,
                requested_by=req_by,
                reason=reason or f"主人在控制台下发 {wt_action}",
                now=now,
            )
            labels = {
                "merge_ff": "快速合并 (FF)",
                "merge_squash": "Squash 合并",
                "prune": "安全清理",
                "discard": "强制丢弃工作树",
            }
            return f"已向 {wt['host_id']} 下发「{labels[wt_action]}」指令（{wt['branch_name']}）", {
                "worktree": wt,
                "task_id": clean_tid,
            }

        raise InvalidOperation(
            "wt_action must be accept_and_merge, merge_ff, merge_squash, "
            "prune, discard, resume, or switch_host",
            field="wt_action",
        )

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
        from contextlib import closing
        from .storage import connect
        action = form.get("action")
        ws = self.owner_actor.workspace_id
        if action == "device_register":
            from .devices import enroll
            selected = [k[7:] for k in form if k.startswith("enable.")] if form.get("choose") == "yes" else None
            enroll(self.db, self.owner_actor, json.loads(form.get("request", "")), label=form.get("label"),
                   selected=selected, adopt_legacy=form.get("adopt") == "yes")
            return "设备注册成功，可下载配置"
        if action == "device_revoke":
            from .devices import revoke
            revoke(self.db, self.owner_actor, form.get("device"), form.get("client"))
            return "已停用，任务历史已保留"
        if action == "device_wake_test":
            target_exec = (form.get("executor_id") or "").strip()
            with closing(connect(self.db)) as conn:
                enrolled = dict(executors.roster(conn, ws))
            if target_exec not in enrolled:
                raise InvalidOperation("请选择一位已启用的 Agent", field="executor_id")
            nonce = form.get("nonce", "")
            ref = f"owner-web:{nonce}"
            base = {"evidence_type": "explicit_user", "source_ref": ref}
            ops = [
                {"op": "create_task", "ref": "t", "title": f"自动唤醒自检 · {enrolled[target_exec]}",
                 "goal": "验证 Always-On Wake Runner 能自动认领并汇报结单。",
                 "next_action": "调用 list_agents() 确认本机在线状态，随后调用 report_progress(..., final=True) 汇报自检通过。",
                 "state": "READY", "priority": 2, **base, "reason": "主人在 Agent 指挥中心发起唤醒自检"},
                {"op": "assign_responsibility", "task_id": "$t", "executor_id": target_exec,
                 "work_class": executors.REPORT_WORK_CLASS, "autonomy_level": "agent_supervised",
                 "allowed_actions": [], **base, "reason": "唤醒自检派单"},
            ]
            self.tasks.apply(actor=self.owner_actor, idempotency_key=f"owner-web:{nonce}", operations=ops)
            return f"已向 {enrolled[target_exec]} 发送唤醒自检任务，稍后将自动执行"
        if action == "run_control":
            aid = (form.get("assignment_id") or "").strip()
            ctrl_action = (form.get("control_action") or "").strip().lower()
            reason = (form.get("reason") or "").strip()[:300]
            if not aid:
                raise InvalidOperation("assignment_id is required", field="assignment_id")
            if ctrl_action not in ("wrap_up", "kill"):
                raise InvalidOperation(
                    "control_action must be wrap_up or kill", field="control_action"
                )
            default_r = (
                "主人在 Agent 指挥中心请求优雅收尾"
                if ctrl_action == "wrap_up"
                else "主人在 Agent 指挥中心强杀进程"
            )
            ctrl = executors.issue_run_control(
                self.db,
                ws,
                assignment_id=aid,
                action=ctrl_action,
                reason=reason or default_r,
                requested_by=f"owner-web:{self.owner_actor.principal_id}",
                now=self.clock(),
            )
            verb = "优雅收尾" if ctrl["action"] == "wrap_up" else "强杀中止"
            return f"已向 {ctrl['executor_id']} 下发「{verb}」指令，将在下次心跳生效"
        if action == "worktree_action":
            msg, _ = self._execute_owner_worktree_action(
                task_id=(form.get("task_id") or "").strip(),
                wt_action=(form.get("wt_action") or "").strip().lower(),
                host_id=(form.get("host_id") or "").strip(),
                deliverable_id=(form.get("deliverable_id") or "").strip(),
                merge_mode=(form.get("merge_mode") or "merge_ff").strip().lower(),
                target_executor_id=(form.get("target_executor_id") or "").strip(),
                allow_unpushed_reset=(form.get("allow_unpushed_reset") == "yes"),
                reason=(form.get("reason") or "").strip()[:300],
                source_prefix="owner-web",
                key=(form.get("nonce") or "").strip() or f"wt-{uuid.uuid4().hex[:12]}",
            )
            return msg
        if action == "approval":
            approve_raw = form.get("approve")
            if approve_raw not in ("0", "1"):
                raise InvalidOperation("approve must be 0 or 1", field="approve")
            approve = approve_raw == "1"
            res = self.approvals.decide(
                approver=self.owner_actor, approval_id=form.get("approval_id", ""),
                approve=approve, source_ref=f"owner-web:{form.get('nonce', '')}")
            if res["status"] == "expired":
                return "该审批已过期"
            return "已批准" if approve else "已拒绝"
        if action == "reconcile_wake":
            status = form.get("status")
            if status not in ("completed", "failed", "rewake"):
                raise InvalidOperation("status must be completed, failed or rewake", field="status")
            event_id = (form.get("event_id") or "").strip()
            with closing(connect(self.db)) as conn:
                row = conn.execute("SELECT status, task_id, origin, deferred_ref FROM wake_events WHERE workspace_id=? AND id=?",
                                   (ws, event_id)).fetchone()
            if row is None:
                raise NotFound("wake event not found")
            if row["status"] != "unknown":
                raise InvalidOperation(f"wake event is already {row['status']}")
            if status == "rewake":
                if not row["task_id"]:
                    raise InvalidOperation("wake event is not linked to a task")
                self.dispatcher.settle(ws, event_id, HostOutcome("failed", f"owner-rewake:{form.get('nonce', '')}"))
                with closing(connect(self.db)) as conn:
                    trow = conn.execute("SELECT version FROM tasks WHERE workspace_id=? AND id=?",
                                        (ws, row["task_id"])).fetchone()
                if trow is None:
                    raise NotFound("task not found")
                feedback = (form.get("reason") or "").strip() or "主人核对异常运行后手动重新唤醒继续执行"
                if row["origin"] == "workbench.review" and row["deferred_ref"]:
                    self.tasks.apply(actor=self.owner_actor, idempotency_key=f"owner-rewake:{form.get('nonce', '')}", operations=[{
                        "op": "request_deliverable_review", "task_id": row["task_id"],
                        "deliverable_id": row["deferred_ref"], "expected_version": trow["version"],
                        "evidence_type": "explicit_user",
                        "source_ref": f"owner-web:{form.get('nonce', '')}", "reason": feedback,
                    }])
                    return "已标记旧审核异常并重新派给审核 Agent"
                self.tasks.apply(actor=self.owner_actor, idempotency_key=f"owner-rewake:{form.get('nonce', '')}", operations=[{
                    "op": "rework_task", "task_id": row["task_id"], "expected_version": trow["version"],
                    "feedback": feedback, "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:{form.get('nonce', '')}", "reason": feedback,
                }])
                self.sync_deliverable_decision_memory(
                    self.owner_actor,
                    task_id=row["task_id"],
                    decision="rejected",
                    reason=feedback,
                    idempotency_key=f"owner-rewake:{form.get('nonce', '')}",
                )
                return "已标记旧运行异常并重新唤醒 Agent"
            self.dispatcher.settle(ws, event_id, HostOutcome(status, f"owner-web:{form.get('nonce', '')}"))
            return "已核实完成" if status == "completed" else "已核实失败"
        if action == "reconcile_delivery":
            status = form.get("status")
            if status not in ("sent", "failed"):
                raise InvalidOperation("status must be sent or failed", field="status")
            delivery_id = (form.get("delivery_id") or "").strip()
            receipt = (form.get("receipt") or "").strip() or None
            with closing(connect(self.db)) as conn:
                row = conn.execute("SELECT status FROM delivery_outbox WHERE workspace_id=? AND id=?",
                                   (ws, delivery_id)).fetchone()
            if row is None:
                raise NotFound("delivery not found")
            if row["status"] != "unknown":
                raise InvalidOperation(f"delivery is already {row['status']}")
            self.delivery.settle(workspace_id=ws, delivery_id=delivery_id, status=status, provider_message_id=receipt)
            return "已核实发出" if status == "sent" else "已忽略归档"
        if action == "dismiss_unknown_bulk":
            nonce = (form.get("nonce") or "").strip() or "bulk"
            with closing(connect(self.db)) as conn:
                wake_ids = [r["id"] for r in conn.execute(
                    "SELECT id FROM wake_events WHERE workspace_id=? AND status='unknown'", (ws,)).fetchall()]
                deliv_ids = [r["id"] for r in conn.execute(
                    "SELECT id FROM delivery_outbox WHERE workspace_id=? AND status='unknown'", (ws,)).fetchall()]
            cleared = 0
            for wid in wake_ids:
                try:
                    self.dispatcher.settle(ws, wid, HostOutcome("failed", f"owner-web:bulk-dismiss:{nonce}"))
                    cleared += 1
                except Exception:  # noqa: BLE001
                    pass
            for did in deliv_ids:
                try:
                    self.delivery.settle(workspace_id=ws, delivery_id=did, status="failed", provider_message_id=None)
                    cleared += 1
                except Exception:  # noqa: BLE001
                    pass
            return f"已清理归档 {cleared} 条待核对记录" if cleared else "当前没有待清理的核对记录"
        if action == "request_triage":
            nonce = (form.get("nonce") or "").strip() or "triage"
            res = self.tasks.apply(
                actor=self.owner_actor,
                idempotency_key=f"owner:triage:{nonce}",
                operations=[{
                    "op": "request_deliverable_triage",
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:triage:{nonce}",
                }],
            )[0]
            if res.get("already_pending"):
                return "已有体检 Agent 正在排查中，请稍候刷新查看建议"
            return "已拉起轻量体检 Agent 独立排查待验收单，完成后会在此展示一键清理建议"
        if action == "dismiss_triage":
            rid = (form.get("report_id") or "").strip()
            nonce = (form.get("nonce") or "").strip() or "dismiss"
            self.tasks.apply(
                actor=self.owner_actor,
                idempotency_key=f"owner:triage-dismiss:{rid}:{nonce}",
                operations=[{
                    "op": "resolve_triage_report",
                    "report_id": rid,
                    "status": "dismissed",
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:triage-dismiss:{nonce}",
                }],
            )
            return "已关闭本次体检报告"
        if action == "bulk_deliverables":
            nonce = (form.get("nonce") or "").strip() or "bulk"
            mode = (form.get("bulk_mode") or "accept_done").strip()
            raw_ids = form.get("__multi__", {}).get("deliverable_ids") if isinstance(form.get("__multi__"), dict) else None
            if not raw_ids:
                single = (form.get("deliverable_ids") or "").strip()
                raw_ids = [x.strip() for x in single.split(",") if x.strip()] if single else []
            if not raw_ids:
                raise InvalidOperation("请先勾选至少一条待验收单", field="deliverable_ids")
            done_n = 0
            with closing(connect(self.db)) as conn:
                rows = [dict(r) for r in conn.execute(
                    f"""SELECT d.id, d.task_id, d.status, d.keep_open, t.version, t.state
                        FROM deliverables d JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                        WHERE d.workspace_id=? AND d.id IN ({','.join('?' * len(raw_ids))})""",
                    (ws, *raw_ids),
                )]
            for idx, r in enumerate(rows, 1):
                if r["state"] in ("DONE", "CANCELLED") or r["status"] in ("ACCEPTED", "REJECTED"):
                    continue
                if mode == "supersede":
                    self.tasks.apply(
                        actor=self.owner_actor,
                        idempotency_key=f"owner:bulk-sup:{r['id']}:{nonce}:{idx}",
                        operations=[{
                            "op": "supersede_task",
                            "task_id": r["task_id"],
                            "expected_version": r["version"],
                            "reason": (form.get("reason") or "").strip() or "批量归档：已由后续处理覆盖",
                            "evidence_type": "explicit_user",
                            "source_ref": f"owner-web:bulk:{nonce}",
                        }],
                    )
                else:
                    bulk_ops: list[dict[str, Any]] = [
                        {
                            "op": "update_deliverable",
                            "deliverable_id": r["id"],
                            "task_id": r["task_id"],
                            "expected_version": r["version"],
                            "status": "ACCEPTED",
                            "reason": "主人批量验收通过",
                            "evidence_type": "explicit_user",
                            "source_ref": f"owner-web:bulk:{nonce}",
                        },
                    ]
                    if int(r.get("keep_open") or 0) == 0:
                        bulk_ops.append({
                            "op": "transition",
                            "task_id": r["task_id"],
                            "to": "DONE",
                            "reason": "主人批量签收并结案",
                            "evidence_type": "explicit_user",
                            "source_ref": f"owner-web:bulk:{nonce}",
                        })
                    self.tasks.apply(
                        actor=self.owner_actor,
                        idempotency_key=f"owner:bulk-acc:{r['id']}:{nonce}:{idx}",
                        operations=bulk_ops,
                    )
                    self.sync_deliverable_decision_memory(
                        self.owner_actor,
                        deliverable_id=r["id"],
                        task_id=r["task_id"],
                        decision="approved",
                        reason="主人批量验收通过",
                        idempotency_key=f"owner:bulk-acc:{r['id']}:{nonce}:{idx}",
                    )
                done_n += 1
            if mode == "supersede":
                return f"已批量归档 {done_n} 条待验收单（未拉起 Agent）"
            return f"已批量签收并结案 {done_n} 条待验收单"
        if action == "apply_triage_batch":
            rid = (form.get("report_id") or "").strip()
            nonce = (form.get("nonce") or "").strip() or "apply-triage"
            raw_sel = form.get("__multi__", {}).get("triage_item") if isinstance(form.get("__multi__"), dict) else None
            if not raw_sel:
                single = (form.get("triage_item") or "").strip()
                raw_sel = [single] if single else []
            sel_set = {x.strip() for x in raw_sel if x and x.strip()}
            if not sel_set:
                raise InvalidOperation("请先勾选至少一条体检建议（若都不执行请点“忽略本次体检报告”）", field="triage_item")
            with closing(connect(self.db)) as conn:
                rep = conn.execute(
                    "SELECT recommendations_json FROM deliverable_triage_reports WHERE workspace_id=? AND id=?",
                    (ws, rid),
                ).fetchone()
            if rep is None:
                raise NotFound("体检报告不存在")
            recs = json.loads(rep["recommendations_json"] or "[]")
            applied_n = 0
            for idx, rec in enumerate(recs, 1):
                did = rec.get("deliverable_id") or ""
                if did not in sel_set:
                    continue
                act = rec.get("action") or "keep"
                if act == "keep":
                    continue
                with closing(connect(self.db)) as conn:
                    row = conn.execute(
                        """SELECT d.id, d.task_id, d.status, t.version, t.state
                           FROM deliverables d JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                           WHERE d.workspace_id=? AND d.id=?""",
                        (ws, did),
                    ).fetchone()
                if row is None or row["state"] in ("DONE", "CANCELLED") or row["status"] in ("ACCEPTED", "REJECTED"):
                    continue
                why = rec.get("reason") or "按 AI 批量体检建议收口"
                try:
                    if act == "merge" and rec.get("target_task_id") and rec["target_task_id"] != row["task_id"]:
                        self.tasks.apply(
                            actor=self.owner_actor,
                            idempotency_key=f"owner:trg-mrg:{rid}:{did}:{nonce}:{idx}",
                            operations=[{
                                "op": "merge_tasks",
                                "task_id": row["task_id"],
                                "expected_version": row["version"],
                                "target_task_id": rec["target_task_id"],
                                "retire_deliverables": True,
                                "reason": why,
                                "evidence_type": "explicit_user",
                                "source_ref": f"owner-web:triage-apply:{rid}",
                            }],
                        )
                    elif act == "supersede":
                        self.tasks.apply(
                            actor=self.owner_actor,
                            idempotency_key=f"owner:trg-sup:{rid}:{did}:{nonce}:{idx}",
                            operations=[{
                                "op": "supersede_task",
                                "task_id": row["task_id"],
                                "expected_version": row["version"],
                                "reason": why,
                                "evidence_type": "explicit_user",
                                "source_ref": f"owner-web:triage-apply:{rid}",
                            }],
                        )
                    elif act == "accept":
                        self.tasks.apply(
                            actor=self.owner_actor,
                            idempotency_key=f"owner:trg-acc:{rid}:{did}:{nonce}:{idx}",
                            operations=[
                                {
                                    "op": "update_deliverable",
                                    "deliverable_id": row["id"],
                                    "task_id": row["task_id"],
                                    "expected_version": row["version"],
                                    "status": "ACCEPTED",
                                    "reason": why,
                                    "evidence_type": "explicit_user",
                                    "source_ref": f"owner-web:triage-apply:{rid}",
                                },
                                {
                                    "op": "transition",
                                    "task_id": row["task_id"],
                                    "to": "DONE",
                                    "reason": why,
                                    "evidence_type": "explicit_user",
                                    "source_ref": f"owner-web:triage-apply:{rid}",
                                },
                            ],
                        )
                        self.sync_deliverable_decision_memory(
                            self.owner_actor,
                            deliverable_id=row["id"],
                            task_id=row["task_id"],
                            decision="approved",
                            reason=why,
                            idempotency_key=f"owner:trg-acc:{rid}:{did}:{nonce}:{idx}",
                        )
                    applied_n += 1
                except WorkbenchError:
                    pass
            self.tasks.apply(
                actor=self.owner_actor,
                idempotency_key=f"owner:trg-done:{rid}:{nonce}",
                operations=[{
                    "op": "resolve_triage_report",
                    "report_id": rid,
                    "status": "applied",
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:triage-apply:{rid}",
                }],
            )
            return f"已按体检建议批量处理 {applied_n} 条（未拉起 Agent）"
        if action == "update_deliverable_brief":
            did = (form.get("deliverable_id") or "").strip()
            nonce = (form.get("nonce") or "").strip() or "brief"
            self.tasks.apply(
                actor=self.owner_actor,
                idempotency_key=f"owner:brief:{did}:{nonce}",
                operations=[{
                    "op": "update_deliverable_brief",
                    "deliverable_id": did,
                    "boss_why": (form.get("boss_why") or "").strip(),
                    "boss_what": (form.get("boss_what") or "").strip(),
                    "boss_blocker": (form.get("boss_blocker") or "").strip(),
                    "boss_verify": (form.get("boss_verify") or "").strip(),
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:brief:{nonce}",
                }],
            )
            return "简报已保存"
        if action == "retract_source":
            # Telegram does not tell a bot about deletions in ordinary chats: the owner says it here.
            inbox_id = (form.get("inbox_id") or "").strip()
            with closing(connect(self.db)) as conn:
                msg = conn.execute("SELECT platform, bot_id, chat_id, message_id FROM inbox_messages "
                                   "WHERE workspace_id=? AND id=?", (ws, inbox_id)).fetchone()
            if msg is None:
                raise NotFound("source message not found")
            ref = f"owner-web:{form.get('nonce', '')}"
            res = record_retract(self.db, workspace_id=ws, platform=msg["platform"], bot_id=msg["bot_id"],
                                 update_id=ref, chat_id=msg["chat_id"], message_id=msg["message_id"],
                                 raw_source_ref=ref, clock=self.clock)
            if not res.get("accepted"):
                raise InvalidOperation(res.get("reason") or "could not retract")
            return "这条消息已作废，关联任务已记下" if not res.get("duplicate") else "这条消息之前已作废"
        if action == "import_csv":
            from .governance_ui import run_import_csv_form
            return run_import_csv_form(self, form)
        if action == "publish_profile":
            from .governance_ui import run_publish_profile_form
            return run_publish_profile_form(self, form)
        if action == "set_governance_mode":
            from .governance_ui import run_governance_mode_form
            return run_governance_mode_form(self, form)
        if action == "run_promotion_review":
            from .promotion import review_delegations
            res = review_delegations(self.db, now=self.clock())
            auto_cnt = sum(1 for r in res if "promoted_to" in r)
            rev_cnt = sum(1 for r in res if "review_requested" in r)
            return f"已完成委托晋级评估：自动晋级 {auto_cnt} 项，生成待批建议 {rev_cnt} 项"
        if action == "human_apply":
            from .owner_ui import apply_human_request_ops
            hid = (form.get("human_action_id") or "").strip()
            with closing(connect(self.db)) as conn:
                req_row = conn.execute("SELECT * FROM human_action_requests WHERE workspace_id=? AND id=?",
                                       (ws, hid)).fetchone()
                if req_row is None or req_row["assignee_principal_id"] != self.owner_actor.principal_id:
                    raise NotFound("human action request not found")
                task_row = (conn.execute("SELECT * FROM tasks WHERE workspace_id=? AND id=?",
                                         (ws, req_row["task_id"])).fetchone()
                            if req_row["task_id"] else None)
                resp_row = (conn.execute("SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                                         (ws, req_row["task_id"])).fetchone()
                            if req_row["task_id"] else None)
            ops, message = apply_human_request_ops(req_row, task_row, form, resp_row=resp_row)
            self.tasks.apply(actor=self.owner_actor, idempotency_key=f"owner-web:{form.get('nonce', '')}", operations=ops)
            return message
        from zoneinfo import ZoneInfo
        from .owner_ui import assignable, operations
        if action == "add_watch" and not (form.get("version") or "").isdigit() and form.get("task_id"):
            with closing(connect(self.db)) as conn:
                trow = conn.execute("SELECT version FROM tasks WHERE workspace_id=? AND id=?",
                                    (ws, form["task_id"])).fetchone()
            if trow is not None:
                form = dict(form, version=str(trow["version"]))
        if action == "deliverable_review" and form.get("accept_done") == "1" and form.get("task_id"):
            with closing(connect(self.db)) as conn:
                trow = conn.execute("SELECT state FROM tasks WHERE workspace_id=? AND id=?",
                                    (ws, form["task_id"])).fetchone()
            if trow is not None:
                form = dict(form, _task_state=trow["state"])
        with closing(connect(self.db)) as conn:
            row = conn.execute("SELECT timezone FROM workspaces WHERE id=?", (ws,)).fetchone()
            people = dict(assignable(conn, ws))
            enrolled = dict(executors.roster(conn, ws))
        ops, message = operations(form, ZoneInfo(row["timezone"] if row else "Asia/Shanghai"),
                                  people, owner_id=self.owner_actor.principal_id, executors=enrolled)
        self.tasks.apply(actor=self.owner_actor, idempotency_key=f"owner-web:{form.get('nonce', '')}", operations=ops)
        return message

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
        from contextlib import closing
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        from .insights import doing_stagnation
        from .storage import connect
        now = self.clock()
        ov = self.tasks.overview(actor=self.owner_actor, limit=100)
        ws = self.owner_actor.workspace_id
        with closing(connect(self.db)) as conn:
            tz_row = conn.execute("SELECT timezone FROM workspaces WHERE id=?", (ws,)).fetchone()
            tz_name = tz_row["timezone"] if tz_row else "Asia/Shanghai"
        stale = doing_stagnation(self.db, actor=self.owner_actor, now=now)
        tz = ZoneInfo(tz_name)

        def _fmt_due(t: dict | None) -> str:
            if not t:
                return ""
            if t.get("official_due_local"):
                return str(t["official_due_local"])
            raw = t.get("official_due_at") or t.get("soft_due_at") or t.get("planned_start_at")
            if not raw:
                return ""
            ts = raw[:-1] + "+00:00" if str(raw).endswith("Z") else str(raw)
            try:
                return datetime.fromisoformat(ts).astimezone(tz).strftime("%m-%d %H:%M")
            except ValueError:
                return str(raw)[:16]

        def _card(t: dict | None) -> dict | None:
            if not t:
                return None
            latest_lines = [
                ln.strip() for ln in latest_done_summary(t.get("done_summary")).splitlines()
                if ln.strip() and not ln.strip().startswith("来源时间")
            ]
            return {
                "id": t["id"],
                "title": t["title"],
                "state": t["state"],
                "priority": int(t.get("priority", 2)),
                "version": int(t.get("version", 1)),
                "slot": t.get("slot") or "",
                "due_label": _fmt_due(t),
                "has_soft_due": bool(t.get("soft_due_at")),
                "has_official_due": bool(t.get("official_due_at")),
                "next_action": (t.get("next_action") or "").strip()[:200],
                "last_note": latest_lines[0][:160] if latest_lines else "",
            }

        def _is_deferred(t: dict) -> bool:
            has_due = bool(t.get("official_due_at") or t.get("soft_due_at"))
            if int(t.get("priority", 2)) >= 4 and not has_due:
                return True
            if t.get("planned_start_at") and t["planned_start_at"] > now and not has_due:
                return True
            return False

        raw_next = ov.get("next_for_owner") or []
        active_next = sorted(
            [t for t in raw_next if not _is_deferred(t)],
            key=lambda t: (int(t.get("priority", 2)), t.get("soft_due_at") or "~"),
        )
        deferred_next = [t for t in raw_next if _is_deferred(t)]
        focus = ov.get("focus") or {}

        import re as _re
        url_re = _re.compile(r"https?://[^\s|<>\"')]+")

        def _extract_url(ref: str) -> str:
            m = url_re.search(ref or "")
            return m.group(0).rstrip(".,;:") if m else ""

        task_title_map: dict[str, str] = {}
        extra_tids = (
            {a.get("task_id") for a in (ov.get("my_approvals") or []) if a.get("task_id")}
            | {h.get("task_id") for h in (ov.get("my_human_actions") or []) if h.get("task_id")}
        )
        with closing(connect(self.db)) as conn:
            if extra_tids:
                ph = ",".join("?" * len(extra_tids))
                for r in conn.execute(
                    f"SELECT id, title FROM tasks WHERE workspace_id=? AND id IN ({ph})",
                    (ws, *extra_tids),
                ):
                    task_title_map[r["id"]] = r["title"]
            merge_targets = [
                {"id": r["id"], "title": r["title"], "state": r["state"]}
                for r in conn.execute(
                    """SELECT id, title, state FROM tasks
                       WHERE workspace_id=? AND state IN ('DOING','READY','WAITING','INBOX','DONE')
                       ORDER BY CASE state WHEN 'DOING' THEN 0 WHEN 'READY' THEN 1 WHEN 'WAITING' THEN 2 WHEN 'DONE' THEN 3 ELSE 4 END,
                                updated_at DESC LIMIT 25""",
                    (ws,),
                )
            ]

        pending_deliverables = []
        fleet = executors.fleet_snapshot(self.db, ws, now=now)
        wt_by_task: dict[str, dict] = {}
        for wt_item in fleet.get("worktrees") or []:
            wt_by_task.setdefault(wt_item["task_id"], wt_item)
        for d in (ov.get("deliverables_pending") or []):
            rev = d.get("latest_review") or {}
            boss_why = (rev.get("boss_why") or d.get("boss_why") or "").strip()
            boss_what = (rev.get("boss_what") or d.get("boss_what") or d.get("boss_summary") or "").strip()
            boss_blocker = (rev.get("boss_blocker") or d.get("boss_blocker") or "").strip()
            boss_verify = (rev.get("boss_verify") or d.get("boss_verify") or d.get("verify_hint") or "").strip()
            wt_d = wt_by_task.get(d["task_id"])
            entry_d = {
                "id": d["id"],
                "task_id": d["task_id"],
                "task_title": d.get("task_title") or "",
                "title": d.get("title") or "",
                "revision": int(d.get("revision") or 1),
                "status": d.get("status") or "",
                "review_status": d.get("review_status") or "",
                "review_verdict": (rev.get("verdict") or "").strip(),
                "artifact_ref": (d.get("artifact_ref") or "").strip(),
                "artifact_url": _extract_url(d.get("artifact_ref") or ""),
                "is_final": (d.get("step_kind") or "final_delivery") != "internal_step",
                "keep_open": bool(int(d.get("keep_open") or 0) == 1),
                "boss_why": boss_why,
                "boss_what": boss_what,
                "boss_blocker": boss_blocker,
                "boss_verify": boss_verify,
                "submitted_at": d.get("submitted_at") or "",
            }
            if wt_d is not None:
                entry_d["worktree"] = {
                    "host_id": wt_d["host_id"],
                    "repo_key": wt_d["repo_key"],
                    "branch_name": wt_d["branch_name"],
                    "state": wt_d["state"],
                    "head_sha": wt_d["head_sha"],
                    "remote_pushed_sha": wt_d["remote_pushed_sha"],
                    "dirty_count": wt_d["dirty_count"],
                    "diff_summary": wt_d["diff_summary"],
                    "diff_stat": wt_d["diff_stat"],
                }
            pending_deliverables.append(entry_d)

        pending_approvals = [
            {
                "id": a["id"],
                "task_id": a.get("task_id") or "",
                "task_title": task_title_map.get(a.get("task_id") or "", ""),
                "requested_by": a.get("requested_by") or "",
                "tool_name": a.get("tool_name") or "",
                "summary": (a.get("request_summary") or "").strip(),
                "details": (a.get("details_text") or "").strip()[:500],
                "created_at": a.get("created_at") or "",
            }
            for a in (ov.get("my_approvals") or [])
        ]

        def _human_question(h: dict) -> str:
            raw_j = h.get("request_json") or ""
            if isinstance(raw_j, str) and raw_j.strip():
                try:
                    parsed = json.loads(raw_j)
                    if isinstance(parsed, dict):
                        for k in ("question", "prompt", "details", "message", "summary", "body", "note"):
                            val = parsed.get(k)
                            if isinstance(val, str) and val.strip():
                                return val.strip()[:800]
                except ValueError:
                    pass
            return (h.get("title") or "").strip()[:800]

        pending_human_actions = [
            {
                "id": h["id"],
                "task_id": h.get("task_id") or "",
                "task_title": task_title_map.get(h.get("task_id") or "", ""),
                "kind": h.get("request_kind") or "",
                "urgency": h.get("urgency") or "notify",
                "summary": (h.get("title") or "").strip(),
                "question": _human_question(h),
                "created_at": h.get("created_at") or "",
            }
            for h in (ov.get("my_human_actions") or [])
        ]

        raw_triage = ov.get("triage_report")
        triage_payload = None
        if isinstance(raw_triage, dict):
            triage_payload = {
                "id": raw_triage.get("id") or "",
                "status": raw_triage.get("status") or "",
                "summary": (raw_triage.get("summary") or "").strip(),
                "recommendations": raw_triage.get("recommendations") or [],
                "created_at": raw_triage.get("created_at") or "",
                "completed_at": raw_triage.get("completed_at") or "",
            }

        unknown_n = len(ov.get("unknown_outcomes") or [])
        f_sum = fleet["summary"]
        compact_runs = []
        for r in fleet["active_runs"]:
            tel = r.get("run_telemetry") if isinstance(r.get("run_telemetry"), dict) else {}
            tail_lines = [
                ln for ln in str(r.get("live_tail") or "").splitlines() if ln.strip()
            ][-6:]
            compact_runs.append({
                "assignment_id": r["assignment_id"],
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "executor_id": r["executor_id"],
                "display_name": r["display_name"],
                "host_id": r["host_id"],
                "live_state": r["live_state"],
                "health_signal": r["health_signal"],
                "signals": r["signals"],
                "online": r["online"],
                "freshness": r["freshness"],
                "heartbeat_age_seconds": r["heartbeat_age_seconds"],
                "worker_pid": r["worker_pid"],
                "child_pid": r["child_pid"],
                "child_cmdline": r["child_cmdline"],
                "pid_alive": r["pid_alive"],
                "subproc_active": r["subproc_active"],
                "phase": tel.get("phase") or "main",
                "elapsed_seconds": int(tel.get("elapsed_seconds") or 0),
                "idle_seconds": int(tel.get("idle_seconds") or 0),
                "step_count": int(tel.get("step_count") or 0),
                "context_percent": tel.get("context_percent"),
                "focus": str(tel.get("focus") or ""),
                "last_action": str(tel.get("last_action") or ""),
                "recent_steps": str(tel.get("recent_steps") or ""),
                "branch_name": r["branch_name"],
                "head_sha": r["head_sha"],
                "dirty_count": r["dirty_count"],
                "diff_summary": r["diff_summary"],
                "live_tail_lines": tail_lines,
                "pending_control": r["pending_control"],
            })
        return {
            "ok": True,
            "now": now,
            "timezone": tz_name,
            "now_slot": _card(focus.get("NOW")),
            "next_slots": {"NEXT1": _card(focus.get("NEXT1")), "NEXT2": _card(focus.get("NEXT2"))},
            "counts": {
                "doing": len(ov.get("doing") or []),
                "needs_me": len(pending_approvals) + len(pending_human_actions),
                "stale": len(stale),
                "due_this_week": len(ov.get("due_this_week") or []),
                "active_next": len(active_next),
                "deferred": len(deferred_next),
                "pending_deliverables": len(pending_deliverables),
                "pending_approvals": len(pending_approvals),
                "pending_human_actions": len(pending_human_actions),
                "unknown_outcomes": unknown_n,
                "active_runs": f_sum["active_runs"],
                "stalled_runs": f_sum["stalled_runs"],
                "online_hosts": f_sum["hosts_online"],
                "total_hosts": f_sum["hosts_total"],
                "active_worktrees": f_sum.get("active_worktrees", 0),
                "conflict_worktrees": f_sum.get("conflict_worktrees", 0),
                "orphan_worktrees": f_sum.get("orphan_worktrees", 0),
            },
            "fleet": {
                "summary": f_sum,
                "hosts": fleet["hosts"],
            },
            "active_runs": compact_runs,
            "worktrees": fleet.get("worktrees") or [],
            "pending_deliverables": pending_deliverables,
            "pending_approvals": pending_approvals,
            "pending_human_actions": pending_human_actions,
            "triage": triage_payload,
            "merge_targets": merge_targets,
            "next_items": [_card(t) for t in active_next[:20]],
            "deferred_items": [_card(t) for t in deferred_next[:20]],
        }

    def mobile_quick_add(self, body: dict) -> dict[str, Any]:
        import uuid as _uuid
        title = str(body.get("title") or "").strip()
        if not title:
            raise InvalidOperation("title is required", field="title")
        state = str(body.get("state") or "READY").strip().upper()
        if state not in ("INBOX", "READY", "DOING"):
            state = "READY"
        priority = int(body.get("priority", 2))
        priority = max(0, min(4, priority))
        focus_now = bool(body.get("focus_now"))
        key = str(body.get("idempotency_key") or f"mobile-add:{_uuid.uuid4().hex[:16]}")
        base = {"evidence_type": "explicit_user", "source_ref": f"owner-mobile:{key}"}
        ops: list[dict[str, Any]] = [{
            "op": "create_task", "ref": "m", "title": title[:300], "state": state,
            "priority": priority, "next_action": str(body.get("next_action") or "").strip()[:400],
            **base, "reason": "主人在手机端快速记入",
        }]
        if focus_now:
            ops.append({"op": "set_focus", "slot": "NOW", "task_id": "$m", **base, "reason": "手机端记入并设为 NOW"})
        res = self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=ops)
        return {"ok": True, "task_id": res[0]["task_id"], "today": self.mobile_today()}

    def mobile_action(self, body: dict) -> dict[str, Any]:
        import uuid as _uuid
        from contextlib import closing
        from .storage import connect
        action = str(body.get("action") or "").strip()
        tid = str(body.get("task_id") or "").strip()
        reason = str(body.get("reason") or "").strip()[:300]
        key = str(body.get("idempotency_key") or f"mobile-act:{_uuid.uuid4().hex[:16]}")
        base = {"evidence_type": "explicit_user", "source_ref": f"owner-mobile:{key}"}
        ws = self.owner_actor.workspace_id
        if action == "clear_now":
            self.tasks.apply(actor=self.owner_actor, idempotency_key=key,
                             operations=[{"op": "set_focus", "slot": "NOW", "task_id": None, **base,
                                          "reason": reason or "手机端清空 NOW"}])
            return {"ok": True, "action": action, "today": self.mobile_today()}
        if action == "control_run":
            aid = str(body.get("assignment_id") or "").strip()
            ctrl_action = (
                str(body.get("control_action") or body.get("command") or "").strip().lower()
            )
            if not aid:
                raise InvalidOperation("assignment_id is required", field="assignment_id")
            if ctrl_action not in ("wrap_up", "kill"):
                raise InvalidOperation(
                    "control_action must be wrap_up or kill", field="control_action"
                )
            mob_r = "手机端请求优雅收尾" if ctrl_action == "wrap_up" else "手机端请求强杀进程"
            ctrl = executors.issue_run_control(
                self.db,
                ws,
                assignment_id=aid,
                action=ctrl_action,
                reason=reason or mob_r,
                requested_by=f"owner-mobile:{self.owner_actor.principal_id}",
                now=self.clock(),
            )
            verb = "优雅收尾" if ctrl["action"] == "wrap_up" else "强杀中止"
            return {
                "ok": True,
                "action": action,
                "message": f"已下发「{verb}」指令",
                "control": ctrl,
                "today": self.mobile_today(),
            }
        if action == "worktree_action":
            tgt_exec = str(
                body.get("target_executor_id") or body.get("executor_id") or ""
            ).strip()
            msg, detail = self._execute_owner_worktree_action(
                task_id=tid,
                wt_action=str(body.get("wt_action") or body.get("command") or "").strip().lower(),
                host_id=str(body.get("host_id") or "").strip(),
                deliverable_id=str(body.get("deliverable_id") or "").strip(),
                merge_mode=str(body.get("merge_mode") or "merge_ff").strip().lower(),
                target_executor_id=tgt_exec,
                allow_unpushed_reset=bool(body.get("allow_unpushed_reset")),
                reason=reason,
                source_prefix="owner-mobile",
                key=key,
            )
            return {
                "ok": True, "action": action, "message": msg,
                **detail, "today": self.mobile_today(),
            }
        if action == "decide_approval":
            aid = str(body.get("approval_id") or body.get("request_id") or "").strip()
            if not aid:
                raise InvalidOperation("approval_id or request_id is required", field="approval_id")
            approve = body.get("approve")
            if type(approve) is not bool:
                raise InvalidOperation("approve must be true or false", field="approve")
            source_ref = base["source_ref"]
            with closing(connect(self.db)) as conn:
                existing = conn.execute(
                    """SELECT status, decision_source_ref FROM approval_requests
                       WHERE workspace_id=? AND id=? AND approver_id=?""",
                    (ws, aid, self.owner_actor.principal_id)).fetchone()
            if existing is not None and existing["status"] != "pending" and existing["decision_source_ref"] == source_ref:
                expected_status = "approved" if approve else "denied"
                if existing["status"] in (expected_status, "expired"):
                    return {"ok": True, "action": action, "approval_id": aid, "status": existing["status"],
                            "idempotent": True, "today": self.mobile_today()}
            res = self.approvals.decide(approver=self.owner_actor, approval_id=aid, approve=approve,
                                        source_ref=source_ref)
            return {"ok": True, "action": action, "approval_id": aid, "status": res["status"],
                    "wake_event_id": res.get("wake_event_id"), "today": self.mobile_today()}
        if action == "respond_human_action":
            hid = str(body.get("human_action_id") or body.get("request_id") or "").strip()
            if not hid:
                raise InvalidOperation("human_action_id or request_id is required", field="human_action_id")
            if body.get("status") is not None:
                status = str(body.get("status")).strip()
            elif type(body.get("approve")) is bool:
                status = "completed" if body["approve"] else "declined"
            else:
                status = "completed"
            if status not in ("completed", "declined"):
                raise InvalidOperation("status must be completed or declined", field="status")
            resp_obj: dict[str, Any] = dict(body["response"]) if isinstance(body.get("response"), dict) else {}
            answer = str(body.get("answer") or body.get("reply") or "").strip()[:1000]
            decision = str(body.get("decision") or "").strip()[:80]
            if answer and "text" not in resp_obj:
                resp_obj["text"] = answer
            if decision and "decision" not in resp_obj:
                resp_obj["decision"] = decision
            why = reason or answer or ("手机端确认处理" if status == "completed" else "手机端拒绝")
            res = self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=[{
                "op": "respond_human_action", "human_action_id": hid, "status": status,
                "response": resp_obj, **base, "reason": why,
            }])[0]
            return {"ok": True, "action": action, "human_action_id": hid, "status": res["status"],
                    "task_id": res.get("task_id"),
                    "wake_event_id": res.get("resume_wake_event_id") or res.get("wake_event_id"),
                    "today": self.mobile_today()}
        if action == "confirm_deliverable_close":
            did = str(body.get("deliverable_id") or "").strip()
            if not did:
                raise InvalidOperation("deliverable_id is required", field="deliverable_id")
            with closing(connect(self.db)) as conn:
                drow = conn.execute(
                    """SELECT d.id, d.task_id, d.status, d.review_status, d.keep_open, t.version, t.state
                       FROM deliverables d JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                       WHERE d.workspace_id=? AND d.id=?""",
                    (ws, did),
                ).fetchone()
                if drow is None:
                    raise NotFound("deliverable not found")
                other_open = conn.execute(
                    """SELECT COUNT(*) FROM deliverables
                       WHERE workspace_id=? AND task_id=? AND id<>? AND status NOT IN ('ACCEPTED','REJECTED')""",
                    (ws, drow["task_id"], did),
                ).fetchone()[0]
            if drow["review_status"] == "passed":
                res = self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=[{
                    "op": "owner_confirm_and_close", "deliverable_id": did, **base,
                    "reason": reason or ("手机端确认阶段交付（保留待办）" if int(drow["keep_open"] or 0) == 1 else "手机端一键确认收货并结案"),
                }])[0]
                self.sync_deliverable_decision_memory(
                    self.owner_actor,
                    deliverable_id=did,
                    task_id=drow["task_id"],
                    decision="approved",
                    reason=reason or "验收通过并晋升项目契约",
                    idempotency_key=f"mobile-approve:{did}:{key}",
                )
                return {"ok": True, "action": action, "deliverable_id": did,
                        "task_id": res.get("task_id"), "closed": bool(res.get("closed")),
                        "kept_ready": bool(res.get("kept_ready")),
                        "task_state": res.get("task_state"), "today": self.mobile_today()}
            # Owner direct sign-off for conditional / unreviewed deliverables (parity with Web UI homepage)
            is_milestone = int(drow["keep_open"] or 0) == 1
            ops_sign: list[dict[str, Any]] = []
            if drow["status"] != "ACCEPTED":
                ops_sign.append({
                    "op": "update_deliverable",
                    "deliverable_id": did,
                    "task_id": drow["task_id"],
                    "expected_version": int(drow["version"]),
                    "status": "ACCEPTED",
                    "reason": reason or ("主人在手机端签收本阶段交付物（保留待办）" if is_milestone else "主人在手机端直接拍板签收"),
                    **base,
                })
            will_close = (not is_milestone) and drow["state"] not in ("DONE", "CANCELLED") and int(other_open or 0) == 0
            if will_close:
                ops_sign.append({
                    "op": "transition",
                    "task_id": drow["task_id"],
                    "to": "DONE",
                    "reason": reason or "主人手机端拍板签收并结案",
                    **base,
                })
            if ops_sign:
                self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=ops_sign)
            self.sync_deliverable_decision_memory(
                self.owner_actor,
                deliverable_id=did,
                task_id=drow["task_id"],
                decision="approved",
                reason=reason or "主人拍板签收并晋升项目契约",
                idempotency_key=f"mobile-signoff:{did}:{key}",
            )
            out_state = "DONE" if will_close else ("READY" if is_milestone and int(other_open or 0) == 0 and drow["state"] not in ("DONE", "CANCELLED") else drow["state"])
            return {"ok": True, "action": action, "deliverable_id": did,
                    "task_id": drow["task_id"], "closed": will_close,
                    "kept_ready": bool(is_milestone and not will_close),
                    "task_state": out_state, "today": self.mobile_today()}
        if action == "reject_deliverable":
            did = str(body.get("deliverable_id") or "").strip()
            if not did:
                raise InvalidOperation("deliverable_id is required", field="deliverable_id")
            with closing(connect(self.db)) as conn:
                drow = conn.execute(
                    """SELECT d.id, d.task_id, t.version FROM deliverables d
                       JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                       WHERE d.workspace_id=? AND d.id=?""",
                    (ws, did),
                ).fetchone()
            if drow is None:
                raise NotFound("deliverable not found")
            feedback = reason or "手机端打回返工"
            ops_rej: list[dict[str, Any]] = [
                {
                    "op": "update_deliverable",
                    "deliverable_id": did,
                    "task_id": drow["task_id"],
                    "expected_version": int(drow["version"]),
                    "status": "REJECTED",
                    "reason": feedback,
                    **base,
                },
                {
                    "op": "rework_task",
                    "task_id": drow["task_id"],
                    "feedback": feedback,
                    "reason": feedback,
                    **base,
                },
            ]
            self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=ops_rej)
            self.sync_deliverable_decision_memory(
                self.owner_actor,
                deliverable_id=did,
                task_id=drow["task_id"],
                decision="rejected",
                reason=feedback,
                idempotency_key=f"mobile-reject:{did}:{key}",
            )
            return {"ok": True, "action": action, "deliverable_id": did,
                    "task_id": drow["task_id"], "today": self.mobile_today()}
        if action == "supersede_task":
            if not tid:
                raise InvalidOperation("task_id is required", field="task_id")
            with closing(connect(self.db)) as conn:
                trow = conn.execute("SELECT version FROM tasks WHERE workspace_id=? AND id=?", (ws, tid)).fetchone()
            if trow is None:
                raise NotFound("task not found")
            self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=[{
                "op": "supersede_task", "task_id": tid, "expected_version": int(trow["version"]),
                "reason": reason or "手机端归档：已由后续处理覆盖", **base,
            }])
            return {"ok": True, "action": action, "task_id": tid, "today": self.mobile_today()}

        if action == "merge_tasks":
            target_tid = str(body.get("target_task_id") or "").strip()
            if not tid or not target_tid:
                raise InvalidOperation("task_id and target_task_id are required", field="target_task_id")
            if tid == target_tid:
                raise InvalidOperation("cannot merge task into itself", field="target_task_id")
            with closing(connect(self.db)) as conn:
                trow = conn.execute("SELECT version FROM tasks WHERE workspace_id=? AND id=?", (ws, tid)).fetchone()
            if trow is None:
                raise NotFound("task not found")
            self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=[{
                "op": "merge_tasks", "task_id": tid, "expected_version": int(trow["version"]),
                "target_task_id": target_tid, "retire_deliverables": True,
                "reason": reason or "手机端合流至目标任务并关闭本单", **base,
            }])
            return {"ok": True, "action": action, "task_id": tid, "target_task_id": target_tid,
                    "today": self.mobile_today()}
        if action == "bulk_deliverables":
            raw_ids = body.get("deliverable_ids")
            if not isinstance(raw_ids, list) or not [x for x in raw_ids if str(x).strip()]:
                raise InvalidOperation("请先勾选至少一条待验收单", field="deliverable_ids")
            dids = [str(x).strip() for x in raw_ids if str(x).strip()]
            mode = str(body.get("bulk_mode") or "accept_done").strip()
            msg = self.owner_form({
                "action": "bulk_deliverables",
                "nonce": key,
                "bulk_mode": mode,
                "reason": reason,
                "__multi__": {"deliverable_ids": dids},
            })
            return {"ok": True, "action": action, "message": msg, "today": self.mobile_today()}
        if action == "request_triage":
            msg = self.owner_form({"action": "request_triage", "nonce": key})
            return {"ok": True, "action": action, "message": msg, "today": self.mobile_today()}
        if action == "dismiss_triage":
            rid = str(body.get("report_id") or "").strip()
            if not rid:
                raise InvalidOperation("report_id is required", field="report_id")
            msg = self.owner_form({"action": "dismiss_triage", "report_id": rid, "nonce": key})
            return {"ok": True, "action": action, "message": msg, "today": self.mobile_today()}
        if action == "apply_triage_batch":
            rid = str(body.get("report_id") or "").strip()
            raw_ids = body.get("deliverable_ids")
            if not rid:
                raise InvalidOperation("report_id is required", field="report_id")
            if not isinstance(raw_ids, list) or not [x for x in raw_ids if str(x).strip()]:
                raise InvalidOperation("请先勾选至少一条体检建议", field="deliverable_ids")
            dids = [str(x).strip() for x in raw_ids if str(x).strip()]
            msg = self.owner_form({
                "action": "apply_triage_batch",
                "report_id": rid,
                "nonce": key,
                "__multi__": {"triage_item": dids},
            })
            return {"ok": True, "action": action, "message": msg, "today": self.mobile_today()}
        if action == "dismiss_unknown_bulk":
            msg = self.owner_form({"action": "dismiss_unknown_bulk", "nonce": key})
            return {"ok": True, "action": action, "message": msg, "today": self.mobile_today()}
        if action == "reopen_interactive":
            if not tid:
                raise InvalidOperation("task_id is required", field="task_id")
            to_state = str(body.get("to_state") or "READY").strip().upper()
            reason = str(body.get("reason") or "老板撤销现场确认结单，重新打开核查").strip()[:400]
            res = self.tasks.apply(
                actor=self.owner_actor,
                idempotency_key=f"mob:reopen:{tid}:{key}",
                operations=[{
                    "op": "reopen_interactive_close",
                    "task_id": tid,
                    "to_state": to_state,
                    "reason": reason,
                    "evidence_type": "explicit_user",
                }],
            )[0]
            return {"ok": True, "action": action, "message": "已撤销现场确认并重新打开任务", "result": res, "today": self.mobile_today()}
        if action in ("dismiss_blocker", "dismiss_all_blockers"):
            wid = str(body.get("wake_id") or "").strip()
            now_ts = utc_now()
            cleared = 0
            with closing(connect(self.db)) as conn:
                if action == "dismiss_all_blockers":
                    cur = conn.execute(
                        "UPDATE wake_events SET status='canceled', updated_at=? WHERE workspace_id=? AND status IN ('failed','unknown')",
                        (now_ts, ws),
                    )
                    cleared = int(cur.rowcount or 0)
                elif wid:
                    cur = conn.execute(
                        "UPDATE wake_events SET status='canceled', updated_at=? WHERE workspace_id=? AND id=? AND status IN ('failed','unknown')",
                        (now_ts, ws, wid),
                    )
                    cleared = int(cur.rowcount or 0)
                elif tid:
                    cur = conn.execute(
                        "UPDATE wake_events SET status='canceled', updated_at=? WHERE workspace_id=? AND task_id=? AND status IN ('failed','unknown')",
                        (now_ts, ws, tid),
                    )
                    cleared = int(cur.rowcount or 0)
                conn.commit()
            msg = f"已处理并忽略 {cleared} 条异常卡点" if cleared > 0 else "该卡点已处理"
            return {"ok": True, "action": action, "message": msg, "cleared": cleared, "today": self.mobile_today()}
        if not tid:
            raise InvalidOperation("task_id is required", field="task_id")
        with closing(connect(self.db)) as conn:
            row = conn.execute("SELECT id, state, version, soft_due_at FROM tasks WHERE workspace_id=? AND id=?",
                               (ws, tid)).fetchone()
            if row is None:
                raise NotFound("task not found")
            slot_row = conn.execute("SELECT slot FROM task_focus WHERE workspace_id=? AND task_id=?",
                                    (ws, tid)).fetchone()
        ver = int(row["version"])
        slot = slot_row["slot"] if slot_row else ""
        ops: list[dict[str, Any]]
        if action == "set_now":
            ops = [{"op": "set_focus", "slot": "NOW", "task_id": tid, **base, "reason": reason or "手机端设为 NOW"}]
        elif action == "defer_later":
            why = reason or "手机端标记为之后做"
            fields: dict[str, Any] = {"priority": 4}
            patch_op: dict[str, Any] = {"op": "patch_task", "task_id": tid, "expected_version": ver,
                                        "fields": fields, **base, "reason": why}
            if row["soft_due_at"]:
                fields["soft_due_at"] = None
                patch_op["delay_kind"] = "reprioritized"
            ops = [patch_op]
            if slot in ("NOW", "NEXT1", "NEXT2"):
                ops.append({"op": "set_focus", "slot": slot, "task_id": None, **base, "reason": why})
            if row["state"] == "DOING":
                ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": why})
        elif action == "restore_later":
            ops = [{"op": "patch_task", "task_id": tid, "expected_version": ver,
                    "fields": {"priority": 2}, **base, "reason": reason or "手机端恢复待办"}]
        elif action == "done":
            op = {"op": "transition", "task_id": tid, "expected_version": ver, "to": "DONE",
                  **base, "reason": reason or "手机端一键完成"}
            raw_waiver = body.get("waive_acceptance")
            if raw_waiver is not None and not isinstance(raw_waiver, str):
                raise InvalidOperation("waive_acceptance must be the reason text", field="waive_acceptance")
            waiver = (raw_waiver or "").strip()[:300]
            if waiver:  # the owner closes it in person although deliverables are not accepted
                op["waive_acceptance"] = waiver
            ops = [op]
        else:
            raise InvalidOperation(f"unsupported mobile action: {action}", field="action")
        self.tasks.apply(actor=self.owner_actor, idempotency_key=key, operations=ops)
        return {"ok": True, "action": action, "task_id": tid, "today": self.mobile_today()}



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
        now = self.clock()
        sha_hex = hashlib.sha256(raw_bytes).hexdigest()

        sender_label = getattr(executor, "display_name", None) or executor.principal_id
        text = clean_caption or f"{safe_name}（来自 {sender_label}，{len(raw_bytes) / (1024 * 1024):.2f} MB）"
        dedupe_suffix = (idempotency_key or "").strip()[:80] or f"{sha_hex[:16]}:{uuid.uuid4().hex[:8]}"
        dedupe_key = f"owner-file:{executor.principal_id}:{dedupe_suffix}"

        with closing(connect(self.db)) as conn:
            since_1h = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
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
        from .executors import roster_details
        from .insights import doing_stagnation

        now = self.clock()
        ws = self.owner_actor.workspace_id
        ov = self.tasks.overview(actor=self.owner_actor, limit=100)
        stale = doing_stagnation(self.db, actor=self.owner_actor, now=now)
        roster = roster_details(self.db, self.owner_actor, now=now).get("agents") or []

        now_dt = datetime.fromisoformat(now[:-1] + "+00:00") if now.endswith("Z") else datetime.fromisoformat(now)
        since_24h = (now_dt - timedelta(hours=24)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_7d = (now_dt - timedelta(days=7)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with closing(connect(self.db)) as conn:
            task_titles = {
                r["id"]: r["title"]
                for r in conn.execute("SELECT id, title FROM tasks WHERE workspace_id=?", (ws,))
            }
            inbox_ready_n = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND state IN ('INBOX','READY')", (ws,)
            ).fetchone()[0]
            doing_n = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND state='DOING'", (ws,)
            ).fetchone()[0]
            done_24h_n = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND state='DONE' AND updated_at>=?",
                (ws, since_24h),
            ).fetchone()[0]
            active_wakes = [dict(r) for r in conn.execute(
                """SELECT id, task_id, origin, status, host_run_ref, updated_at
                   FROM wake_events WHERE workspace_id=? AND status IN ('pending','leased')
                   ORDER BY updated_at DESC LIMIT 40""",
                (ws,),
            )]
            recent_failed_wakes = [dict(r) for r in conn.execute(
                """SELECT w.id, w.task_id, w.origin, w.status, w.host_run_ref, w.updated_at,
                          (SELECT e.reason FROM task_events e
                           WHERE e.workspace_id=w.workspace_id AND e.task_id=w.task_id
                             AND e.kind IN ('executor_run_failed','executor_unavailable_fallback','review_failed')
                           ORDER BY e.recorded_at DESC LIMIT 1) AS last_err_reason,
                          (SELECT e.after_json FROM task_events e
                           WHERE e.workspace_id=w.workspace_id AND e.task_id=w.task_id
                             AND e.kind IN ('executor_run_failed','executor_unavailable_fallback','review_failed')
                           ORDER BY e.recorded_at DESC LIMIT 1) AS last_err_json
                   FROM wake_events w
                   LEFT JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
                   WHERE w.workspace_id=? AND w.status IN ('failed','unknown') AND w.updated_at>=?
                     AND COALESCE(t.state, 'READY') NOT IN ('DONE','CANCELED','ARCHIVED')
                     AND NOT EXISTS (
                         SELECT 1 FROM wake_events w2
                         WHERE w2.workspace_id=w.workspace_id AND w2.task_id=w.task_id
                           AND w2.origin=w.origin AND w2.updated_at>w.updated_at
                           AND w2.status IN ('done','pending','leased','canceled')
                     )
                   ORDER BY w.updated_at DESC LIMIT 12""",
                (ws, since_24h),
            )]
            review_rows = conn.execute(
                """SELECT verdict, COUNT(*) AS cnt FROM deliverable_reviews
                   WHERE workspace_id=? AND created_at>=? GROUP BY verdict""",
                (ws, since_7d),
            ).fetchall()
            latest_rev_at = conn.execute(
                "SELECT MAX(created_at) FROM deliverable_reviews WHERE workspace_id=?", (ws,)
            ).fetchone()[0] or ""

        review_counts = {r["verdict"]: int(r["cnt"]) for r in review_rows}
        pending_review_wakes = [w for w in active_wakes if w.get("origin") in ("workbench.review", "workbench.triage")]
        running_exec_wakes = [w for w in active_wakes if w.get("origin") not in ("workbench.review", "workbench.triage")]

        def _device_group(label: str, pid: str, name: str) -> str:
            clean_label = str(label or "").strip()
            raw = f"{clean_label} {pid} {name}".lower()
            if "nas" in raw and not clean_label:
                return "NAS"
            if clean_label:
                return clean_label
            return "其他节点"

        devices_map: dict[str, list[dict[str, Any]]] = {}
        deskflow_by_device: dict[str, dict[str, Any]] = {}
        reviewer_agents: list[dict[str, Any]] = []
        for ag in roster:
            pid = ag.get("principal_id") or ""
            dname = ag.get("display_name") or pid
            dlabel = ag.get("device_label") or ""
            grp = _device_group(dlabel, pid, dname)
            is_rev = ("review" in pid.lower()) or ("reviewer" in dname.lower())
            active_tid = ag.get("active_task_id") or ""
            recent_run = ag.get("recent_run") or {}
            df = ag.get("deskflow")
            if isinstance(df, dict) and ag.get("online"):
                prev = deskflow_by_device.get(grp)
                if prev is None or (df.get("peer_connected") and not prev.get("peer_connected")):
                    deskflow_by_device[grp] = {
                        "device": grp,
                        "core_up": bool(df.get("core_up")),
                        "daemon_up": bool(df.get("daemon_up")),
                        "bridge_up": bool(df.get("bridge_up")),
                        "peer_connected": bool(df.get("peer_connected")),
                        "role": str(df.get("role") or ""),
                        "peer_ip": str(df.get("peer_ip") or ""),
                        "version": str(df.get("version") or ""),
                    }
            last_note = ""
            if isinstance(recent_run, dict):
                err = str(recent_run.get("error") or recent_run.get("summary") or "").strip()
                if err:
                    last_note = err[:160]
            item = {
                "principal_id": pid,
                "display_name": dname,
                "client": ag.get("client") or "",
                "device": grp,
                "online": bool(ag.get("online")),
                "runner_status": ag.get("runner_status") or "offline",
                "wake_enabled": bool(ag.get("wake_enabled")),
                "last_seen_at": ag.get("last_seen_at") or "",
                "active_task_id": active_tid,
                "active_task_title": task_titles.get(active_tid, ""),
                "is_reviewer": is_rev,
                "last_note": last_note,
            }
            devices_map.setdefault(grp, []).append(item)
            if is_rev:
                reviewer_agents.append(item)

        devices_list = [
            {
                "name": grp,
                "online_count": sum(1 for x in ags if x["online"]),
                "total_count": len(ags),
                "agents": ags,
            }
            for grp, ags in sorted(
                devices_map.items(),
                key=lambda kv: (1 if kv[0].upper() == "NAS" else 0, kv[0].lower()),
            )
        ]

        blockers: list[dict[str, Any]] = []
        seen_blocker_keys: set[str] = set()
        for w in recent_failed_wakes:
            tid = w.get("task_id") or ""
            key_b = f"wake:{tid}:{w.get('origin')}"
            if key_b in seen_blocker_keys:
                continue
            seen_blocker_keys.add(key_b)
            why = (w.get("last_err_reason") or "").strip()[:160] or "自动执行异常退出或结果待核对"
            raw_err = w.get("last_err_json")
            if raw_err and why == "自动执行异常退出或结果待核对":
                try:
                    pe = json.loads(raw_err)
                    reason_txt = str(pe.get("reason") or pe.get("error") or pe.get("summary") or "").strip()
                    if reason_txt:
                        why = reason_txt[:160]
                except ValueError:
                    pass
            if "coordinator_wrap_up" in why.lower():
                continue
            where = "独立审单" if w.get("origin") in ("workbench.review", "workbench.triage") else "自动执行"
            blockers.append({
                "wake_id": w.get("id") or "",
                "kind": w.get("status") or "failed",
                "where": where,
                "task_id": tid,
                "title": task_titles.get(tid, tid or "未知任务"),
                "reason": why,
                "at": w.get("updated_at") or "",
            })
        for st in stale[:5]:
            tid = st.get("id") or st.get("task_id") or ""
            if tid and f"stale:{tid}" not in seen_blocker_keys:
                seen_blocker_keys.add(f"stale:{tid}")
                blockers.append({
                    "kind": "stale",
                    "where": "执行停滞",
                    "task_id": tid,
                    "title": st.get("title") or task_titles.get(tid, tid),
                    "reason": "处于 DOING 但较久无进展更新",
                    "at": st.get("updated_at") or "",
                })

        dlv_pending_n = len(ov.get("deliverables_pending") or [])
        needs_me_n = len(ov.get("my_approvals") or []) + len(ov.get("my_human_actions") or [])
        rev_online = any(r["online"] for r in reviewer_agents)
        exec_online = any(x["online"] and not x["is_reviewer"] for d in devices_list for x in d["agents"])

        loop_stages = [
            {
                "id": "intake",
                "title": "1. 下单与排期",
                "owner": f"主人 / {os.environ.get('WORKBENCH_ASSISTANT_NAME') or '助手'}",
                "count": int(inbox_ready_n),
                "status": "ok",
                "detail": f"待开始队列 {inbox_ready_n} 项",
            },
            {
                "id": "execute",
                "title": "2. 双机执行",
                "owner": "多机执行 Agent",
                "count": int(doing_n),
                "status": "error" if not exec_online else ("busy" if running_exec_wakes else "ok"),
                "detail": f"进行中 {doing_n} · 活跃唤醒 {len(running_exec_wakes)}" + ("" if exec_online else " · 无在线执行器"),
            },
            {
                "id": "review",
                "title": "3. 独立审单",
                "owner": "Auto-Reviewer",
                "count": len(pending_review_wakes),
                "status": "warn" if (not rev_online and dlv_pending_n > 0) else ("busy" if pending_review_wakes else "ok"),
                "detail": ("在线" if rev_online else "离线") + f" · 排队 {len(pending_review_wakes)} · 近7日通过 {review_counts.get('approved', 0)} / 有条件 {review_counts.get('conditional', 0)}",
            },
            {
                "id": "boss",
                "title": "4. 老板拍板",
                "owner": "中枢 / 工作台",
                "count": dlv_pending_n + needs_me_n,
                "status": "warn" if (dlv_pending_n + needs_me_n) > 0 else "ok",
                "detail": f"待验收 {dlv_pending_n} · 待答复/审批 {needs_me_n}",
            },
            {
                "id": "memory",
                "title": "5. 结案与记忆沉淀",
                "owner": "MR-Mem / Statebar",
                "count": int(done_24h_n),
                "status": "ok",
                "detail": f"近 24 小时结案 {done_24h_n} 项",
            },
        ]

        deskflow_nodes = [
            deskflow_by_device[k]
            for k in sorted(deskflow_by_device.keys(), key=lambda x: x.lower())
        ]
        df_available = bool(deskflow_nodes)
        df_linked = any(n["peer_connected"] for n in deskflow_nodes)
        df_all_core = df_available and all(n["core_up"] for n in deskflow_nodes)
        df_online_count = sum(
            1 for d in devices_list if d["name"] in deskflow_by_device and d["online_count"] > 0
        )
        pair_label = (
            " ⇄ ".join(n["device"] for n in deskflow_nodes[:2])
            if len(deskflow_nodes) >= 2
            else (deskflow_nodes[0]["device"] if deskflow_nodes else "双机")
        )
        if not df_available:
            df_status = "unknown"
            df_summary = "等待双机上报 Deskflow 状态"
        elif df_linked and df_all_core:
            df_status = "ok"
            ver_tag = next((n["version"] for n in deskflow_nodes if n["version"]), "")
            df_summary = f"{pair_label} 已直连 (:24800)" + (f" · {ver_tag}" if ver_tag else "")
        elif df_all_core:
            df_status = "warn"
            df_summary = "Deskflow 进程在线但双机未建立 :24800 连接"
        else:
            df_status = "error"
            down_devs = [n["device"] for n in deskflow_nodes if not n["core_up"]]
            df_summary = f"Deskflow 异常：{'/'.join(down_devs)} 核心未运行"
        if df_available and df_online_count >= 2 and (not df_linked or not df_all_core):
            blockers.append({
                "wake_id": "",
                "kind": "deskflow",
                "where": "Deskflow 管路",
                "task_id": "",
                "title": f"{pair_label} Deskflow 直连异常",
                "reason": df_summary,
                "at": now,
            })

        return {
            "ok": True,
            "now": now,
            "devices": devices_list,
            "deskflow": {
                "available": df_available,
                "linked": df_linked,
                "status": df_status,
                "summary": df_summary,
                "nodes": deskflow_nodes,
            },
            "loop_stages": loop_stages,
            "blockers": blockers[:10],
            "reviewer": {
                "online": rev_online,
                "pending_queue": len(pending_review_wakes),
                "passed_7d": review_counts.get("approved", 0),
                "conditional_7d": review_counts.get("conditional", 0),
                "rejected_7d": review_counts.get("rejected", 0),
                "latest_at": latest_rev_at,
                "agents": reviewer_agents,
            },
        }

_PWA_ICON_CACHE: dict[int, bytes] = {}
_PWA_ICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    b'<rect width="512" height="512" rx="108" fill="#1F3A6B"/>'
    b'<rect x="74" y="92" width="364" height="328" rx="34" fill="#F8F7F3"/>'
    b'<rect x="74" y="92" width="28" height="328" rx="14" fill="#B1452E"/>'
    b'<rect x="138" y="152" width="246" height="34" rx="12" fill="#1F3A6B"/>'
    b'<rect x="138" y="218" width="196" height="26" rx="10" fill="#8A857A"/>'
    b'<rect x="138" y="274" width="224" height="26" rx="10" fill="#B9B1A0"/>'
    b'<circle cx="356" cy="348" r="34" fill="#B1452E"/>'
    b'</svg>'
)


def _pwa_icon_png(size: int) -> bytes:
    """Pure-Python crisp WorkBench PNG icon (navy badge + warm paper card + vermilion accent)."""
    if size in _PWA_ICON_CACHE:
        return _PWA_ICON_CACHE[size]
    import struct, zlib
    bg = (0x1F, 0x3A, 0x6B)
    paper = (0xF8, 0xF7, 0xF3)
    mark = (0xB1, 0x45, 0x2E)
    ink = (0x1F, 0x3A, 0x6B)
    muted = (0x8A, 0x85, 0x7A)
    rows = []
    for y in range(size):
        fy = y / size
        row = bytearray([0])
        for x in range(size):
            fx = x / size
            in_card = 0.14 <= fx <= 0.86 and 0.18 <= fy <= 0.82
            if not in_card:
                rgb = bg
            elif fx <= 0.21:
                rgb = mark
            elif 0.28 <= fx <= 0.76 and 0.29 <= fy <= 0.36:
                rgb = ink
            elif 0.28 <= fx <= 0.66 and 0.43 <= fy <= 0.48:
                rgb = muted
            elif 0.28 <= fx <= 0.72 and 0.54 <= fy <= 0.59:
                rgb = muted
            elif (fx - 0.70) ** 2 + (fy - 0.69) ** 2 <= 0.065 ** 2:
                rgb = mark
            else:
                rgb = paper
            row.extend(rgb)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")
    _PWA_ICON_CACHE[size] = png
    return png


def _event_dict(event):
    if event is None:
        return None
    return {k: getattr(event, k) for k in ("workspace_id", "event_id", "origin", "origin_event_id", "kind",
                                           "source_ref", "created_at", "task_id")}


MAX_OWNER_FILE_BYTES = 50 * 1024 * 1024  # Telegram Bot API sendDocument hard limit (50 MB)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


def _safe_upload_filename(raw: str) -> str:
    base = Path(str(raw or "").replace("\\", "/")).name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "file.bin"
    if len(cleaned) > 120:
        stem, suf = os.path.splitext(cleaned)
        cleaned = stem[: max(1, 120 - len(suf))] + suf
    return cleaned


def _sanitize_executor_attachments(raw: Any) -> list[dict]:
    """HTTP /v1/executor/* callers must never pass host filesystem paths; keep only inline bytes_b64."""
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict) and item.get("bytes_b64"):
            clean = {k: item[k] for k in ("kind", "name", "bytes_b64") if k in item}
            out.append(clean)
    return out


def _strip_base(raw_path: str) -> tuple[str, str]:
    """Strip WORKBENCH_BASE_PATH prefix if present; returns (internal_route, query)."""
    route, _, query = raw_path.partition("?")
    bp = base_path()
    if bp:
        if route == bp:
            route = "/"
        elif route.startswith(bp + "/"):
            route = route[len(bp):]
    return route, query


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
                app._emit_human_presence(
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
                    app._emit_human_presence(
                        event_id=f"mobile:{body.get('action') or 'quick_add'}:{body.get('idempotency_key') or app.clock()}",
                        activity="work",
                        focus_title=str(body.get("title") or ""),
                        is_headless=False,
                    )
                    return self._send(200, res)
                except WorkbenchError as exc:
                    status = {"NOT_FOUND": 404, "FORBIDDEN": 403, "VERSION_CONFLICT": 409,
                              "IDEMPOTENCY_CONFLICT": 409}.get(exc.code, 400)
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
                                app._emit_human_presence(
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
                status = {"NOT_FOUND": 404, "FORBIDDEN": 403, "VERSION_CONFLICT": 409,
                          "IDEMPOTENCY_CONFLICT": 409, "CONFLICT": 409,
                          "delivery_dedupe_conflict": 409}.get(exc.code, 422)
                return self._send(status, {"ok": False, "error": exc.to_dict()})
            except (ValueError, TypeError) as exc:
                return self._send(422, {"ok": False, "error": {"code": "INVALID", "message": str(exc)[:300]}})
            except sqlite3.OperationalError as exc:
                return self._send(503, {"ok": False, "error": {"code": "BUSY", "message": str(exc)[:200]}})
            except sqlite3.Error as exc:
                return self._send(409, {"ok": False, "error": {"code": "CONSTRAINT", "message": str(exc)[:200]}})

    return Handler


def _status_reply(handler, app: "WorkbenchApp") -> None:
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
