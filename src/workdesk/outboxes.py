"""Delivery outbox (messages to people), transactional callbacks, and memory pointer queue.

Delivery: a send whose result is unclear is `unknown`, never `sent`, and is not
retried automatically. Before a message is handed to the carrier it is
re-checked: a stale follow-up (task closed, dependency resolved) is cancelled,
and quiet hours postpone it without dropping it.

Deduplication is workspace-scoped (`UNIQUE(workspace_id, dedupe_key)`) and
content-verified (`request_sha256`): reusing a dedupe_key with a different
recipient, channel, or payload raises `ConflictError` (HTTP 409).

Settling a Mind-Runtime proactive delivery writes its callback row into
`delivery_callbacks` in the SAME SQLite transaction, so process crashes between
carrier send and MR callback never lose reconciliation.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .errors import ConflictError, InvalidOperation
from .storage import read_snapshot, utc_now, write_transaction


def _plus(now: str, seconds: int) -> str:
    return (datetime.fromisoformat(now[:-1]) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _delivery_request_sha256(
    *,
    recipient_id: str,
    channel: str,
    payload: dict,
    task_id: str | None,
    reminder_id: str | None,
) -> str:
    canonical = json.dumps(
        {
            "recipient_id": recipient_id,
            "channel": channel,
            "payload": payload,
            "task_id": task_id,
            "reminder_id": reminder_id,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def quiet_until(now: str, prefs: dict, tz_name: str) -> str | None:
    """If `now` is inside the recipient's quiet hours, return the UTC time they end."""
    quiet = prefs.get("quiet_hours") or {}
    start, end = quiet.get("start"), quiet.get("end")
    if not start or not end:
        return None
    zone = ZoneInfo(tz_name)
    local = datetime.fromisoformat(now[:-1] + "+00:00").astimezone(zone)
    s = local.replace(hour=int(start[:2]), minute=int(start[3:]), second=0, microsecond=0)
    e = local.replace(hour=int(end[:2]), minute=int(end[3:]), second=0, microsecond=0)
    if s <= e:
        inside, ends = s <= local < e, e
    else:  # spans midnight, e.g. 23:00-08:00
        inside = local >= s or local < e
        ends = e if local < e else e + timedelta(days=1)
    if not inside:
        return None
    return ends.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DeliveryOutbox:
    def __init__(self, database: str | Path, *, clock: Callable[[], str] = utc_now):
        self._db, self._clock = str(database), clock

    def enqueue(self, *, workspace_id: str, recipient_id: str, channel: str, payload: dict,
                dedupe_key: str, task_id: str | None = None, reminder_id: str | None = None) -> dict:
        now = self._clock()
        if not dedupe_key:
            raise InvalidOperation("dedupe_key is required")
        req_sha = _delivery_request_sha256(
            recipient_id=recipient_id,
            channel=channel,
            payload=payload,
            task_id=task_id,
            reminder_id=reminder_id,
        )
        payload_json = json.dumps(payload, ensure_ascii=False)
        with write_transaction(self._db) as conn:
            existing = conn.execute(
                """SELECT id, status, recipient_principal_id, channel, payload_json,
                          task_id, reminder_id, request_sha256
                   FROM delivery_outbox WHERE workspace_id=? AND dedupe_key=?""",
                (workspace_id, dedupe_key),
            ).fetchone()
            if existing:
                stored_sha = existing["request_sha256"]
                if stored_sha is not None:
                    matched = stored_sha == req_sha
                else:
                    matched = (
                        existing["recipient_principal_id"] == recipient_id
                        and existing["channel"] == channel
                        and existing["task_id"] == task_id
                        and existing["reminder_id"] == reminder_id
                        and json.loads(existing["payload_json"]) == payload
                    )
                if not matched:
                    raise ConflictError(
                        "dedupe_key already used with a different recipient, channel, or payload",
                        code="delivery_dedupe_conflict",
                    )
                return {"delivery_id": existing["id"], "status": existing["status"], "duplicate": True}
            delivery_id = f"dlv-out-{uuid.uuid4().hex}"
            conn.execute(
                """INSERT INTO delivery_outbox(id,workspace_id,task_id,reminder_id,recipient_principal_id,channel,
                     payload_json,dedupe_key,request_sha256,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (delivery_id, workspace_id, task_id, reminder_id, recipient_id, channel,
                 payload_json, dedupe_key, req_sha, now, now))
            return {"delivery_id": delivery_id, "status": "pending"}

    def claim(self, *, workspace_id: str, limit: int = 10, lease_seconds: int = 120) -> list[dict]:
        now = self._clock()
        out = []
        with write_transaction(self._db) as conn:
            conn.execute("""UPDATE delivery_outbox SET status='unknown', lease_until=NULL, updated_at=?
                            WHERE workspace_id=? AND status='leased' AND lease_until<=?""", (now, workspace_id, now))
            rows = conn.execute(
                """SELECT o.*, t.state AS task_state, r.status AS reminder_status, d.status AS dep_status,
                          p.work_preferences_json AS prefs, COALESCE(p.timezone, w.timezone) AS tz
                   FROM delivery_outbox o JOIN workspaces w ON w.id=o.workspace_id
                   LEFT JOIN tasks t ON t.workspace_id=o.workspace_id AND t.id=o.task_id
                   LEFT JOIN reminders r ON r.workspace_id=o.workspace_id AND r.id=o.reminder_id
                   LEFT JOIN dependencies d ON d.workspace_id=o.workspace_id AND d.id=r.dependency_id
                   LEFT JOIN user_profiles p ON p.workspace_id=o.workspace_id AND p.principal_id=o.recipient_principal_id
                   WHERE o.workspace_id=? AND o.status='pending' AND (o.not_before IS NULL OR o.not_before<=?)
                   ORDER BY o.created_at LIMIT ?""", (workspace_id, now, limit)).fetchall()
            for row in rows:
                # Only follow-ups go stale; a report such as "task X is done" must still reach the person.
                stale = row["reminder_id"] is not None and (
                    row["task_state"] in ("DONE", "CANCELLED") or row["reminder_status"] == "cancelled"
                    or row["dep_status"] in ("resolved", "cancelled"))
                if stale:
                    conn.execute("UPDATE delivery_outbox SET status='cancelled', updated_at=? WHERE id=? AND status='pending'",
                                 (now, row["id"]))
                    continue
                later = quiet_until(now, json.loads(row["prefs"] or "{}"), row["tz"])
                if later:
                    conn.execute("UPDATE delivery_outbox SET not_before=?, updated_at=? WHERE id=? AND status='pending'",
                                 (later, now, row["id"]))
                    continue
                # `AND status='pending'` + rowcount: without SQLite's global write lock two claimers can select
                # the same row; only the one whose UPDATE still matches may send it (ADR-0004).
                if not conn.execute("""UPDATE delivery_outbox SET status='leased', attempts=attempts+1, lease_until=?,
                                updated_at=? WHERE id=? AND status='pending'""",
                                    (_plus(now, lease_seconds), now, row["id"])).rowcount:
                    continue
                binding_row = conn.execute(
                    """SELECT provider, bot_id, external_user_id FROM external_identities
                       WHERE provider='telegram' AND principal_id=? LIMIT 1""",
                    (row["recipient_principal_id"],),
                ).fetchone()
                binding = (
                    {
                        "provider": str(binding_row["provider"]),
                        "bot_id": str(binding_row["bot_id"]),
                        "external_user_id": str(binding_row["external_user_id"]),
                    }
                    if binding_row is not None
                    else None
                )
                out.append({
                    "delivery_id": row["id"],
                    "recipient_id": row["recipient_principal_id"],
                    "channel": row["channel"],
                    "payload": json.loads(row["payload_json"]),
                    "task_id": row["task_id"],
                    "recipient_binding": binding,
                })
        return out

    def settle(self, *, workspace_id: str, delivery_id: str, status: str,
               provider_message_id: str | None = None,
               delivered_at: str | None = None,
               fail_reason: str | None = None,
               retry_after_seconds: int | None = None,
               max_retries: int = 5,
               consume_attempt: bool = True) -> None:
        # "simulated": a local CLI run printed it; nothing was delivered, so it can never serve as a receipt.
        # "retry": definite pre-delivery failure (e.g. proxy refused / HTTP 429/5xx); re-queue with backoff up to max_retries.
        if status not in ("sent", "failed", "unknown", "simulated", "cancelled", "retry"):
            raise InvalidOperation("status must be sent, failed, unknown, simulated, cancelled or retry")
        if status == "simulated":
            status, provider_message_id = "cancelled", "cli-simulated"
        if status == "sent" and not provider_message_id:
            raise InvalidOperation("sent needs the provider message id")
        now = self._clock()
        with write_transaction(self._db) as conn:
            row = conn.execute(
                """SELECT channel, payload_json, status, attempts FROM delivery_outbox
                   WHERE workspace_id=? AND id=?""",
                (workspace_id, delivery_id),
            ).fetchone()
            if status == "retry":
                if row is None or row["status"] != "leased":
                    return
                attempts = int(row["attempts"] or 0)
                if not consume_attempt or attempts < max(1, int(max_retries)):
                    delay_s = max(5, min(3600, int(retry_after_seconds if retry_after_seconds is not None else 30)))
                    if not consume_attempt:
                        conn.execute(
                            """UPDATE delivery_outbox
                               SET status='pending', attempts=MAX(0, attempts-1), lease_until=NULL, not_before=?, updated_at=?
                               WHERE workspace_id=? AND id=? AND status='leased'""",
                            (_plus(now, delay_s), now, workspace_id, delivery_id),
                        )
                    else:
                        conn.execute(
                            """UPDATE delivery_outbox
                               SET status='pending', lease_until=NULL, not_before=?, updated_at=?
                               WHERE workspace_id=? AND id=? AND status='leased'""",
                            (_plus(now, delay_s), now, workspace_id, delivery_id),
                        )
                    return
                status = "failed"
            effective_delivered_at = (delivered_at or now) if status == "sent" else None
            updated = conn.execute(
                """UPDATE delivery_outbox
                   SET status=?, provider_message_id=?, delivered_at=COALESCE(?, delivered_at),
                       lease_until=NULL, updated_at=?
                   WHERE workspace_id=? AND id=? AND status IN ('leased','unknown')""",
                (status, provider_message_id, effective_delivered_at, now, workspace_id, delivery_id),
            ).rowcount
            if updated and row is not None and status in ("sent", "failed", "cancelled"):
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except ValueError:
                    payload = {}
                mr_meta = payload.get("mr_proactive") if isinstance(payload, dict) else None
                if isinstance(mr_meta, dict):
                    agent_id = str(mr_meta.get("agent_id") or "").strip()
                    wake_id = str(mr_meta.get("wake_id") or "").strip()
                    if agent_id and wake_id:
                        if status == "sent":
                            outcome = "commit"
                            receipt_id: str | None = f"wb:{delivery_id}:{provider_message_id}"
                            cb_delivered_at = effective_delivered_at
                            cb_fail_reason: str | None = None
                        else:
                            outcome = "abort"
                            receipt_id = None
                            cb_delivered_at = None
                            cb_fail_reason = fail_reason or status
                        conn.execute(
                            """INSERT OR IGNORE INTO delivery_callbacks(
                                 delivery_id, workspace_id, target_kind, agent_id, wake_id,
                                 outcome, receipt_id, channel, delivered_at, fail_reason,
                                 status, attempts, next_retry_at, last_error, created_at, updated_at
                               ) VALUES(?,?,'mind_runtime_proactive',?,?,?,?,?,?,?,'pending',0,?,NULL,?,?)""",
                            (
                                delivery_id,
                                workspace_id,
                                agent_id,
                                wake_id,
                                outcome,
                                receipt_id,
                                str(row["channel"]),
                                cb_delivered_at,
                                cb_fail_reason,
                                now,
                                now,
                                now,
                            ),
                        )

    def get_item(self, *, workspace_id: str, delivery_id: str) -> dict | None:
        """Read-only lookup of a persisted delivery_outbox entry by ID (used by Telegram unfold callbacks)."""
        did = str(delivery_id or "").strip()
        if not did:
            return None
        with read_snapshot(self._db) as conn:
            row = conn.execute(
                """SELECT id, workspace_id, task_id, recipient_principal_id, channel,
                          payload_json, status, created_at, updated_at
                   FROM delivery_outbox WHERE workspace_id=? AND id=?""",
                (workspace_id, did),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            payload = {}
        return {
            "delivery_id": row["id"],
            "workspace_id": row["workspace_id"],
            "task_id": row["task_id"],
            "recipient_principal_id": row["recipient_principal_id"],
            "channel": row["channel"],
            "status": row["status"],
            "payload": payload if isinstance(payload, dict) else {},
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def report(self, *, workspace_id: str) -> dict:
        with write_transaction(self._db) as conn:
            counts = {r["status"]: r["n"] for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM delivery_outbox WHERE workspace_id=? GROUP BY status", (workspace_id,))}
            unknown = [dict(r) for r in conn.execute(
                """SELECT id,recipient_principal_id,channel,task_id,updated_at FROM delivery_outbox
                   WHERE workspace_id=? AND status='unknown' ORDER BY updated_at""", (workspace_id,))]
        return {"counts": counts, "needs_human_check": unknown}


def flush_delivery_callbacks(
    database: str | Path,
    *,
    mr_url: str,
    mr_token: str | None = None,
    limit: int = 20,
    clock: Callable[[], str] = utc_now,
    timeout_seconds: float = 15.0,
    max_attempts: int = 20,
    ignore_schedule: bool = False,
) -> dict[str, Any]:
    """Flush pending Mind-Runtime proactive receipt callbacks durably without re-sending carrier messages."""
    clean_url = (mr_url or "").strip().rstrip("/")
    if not clean_url:
        return {"sent": [], "still_pending": [], "dead": []}
    now = clock()
    with read_snapshot(database) as conn:
        if ignore_schedule:
            rows = [dict(r) for r in conn.execute(
                """SELECT * FROM delivery_callbacks
                   WHERE status='pending' ORDER BY created_at LIMIT ?""",
                (limit,),
            ).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                """SELECT * FROM delivery_callbacks
                   WHERE status='pending' AND (next_retry_at IS NULL OR next_retry_at<=?)
                   ORDER BY created_at LIMIT ?""",
                (now, limit),
            ).fetchall()]

    sent: list[str] = []
    still_pending: list[str] = []
    dead: list[str] = []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    for row in rows:
        did = str(row["delivery_id"])
        outcome = str(row["outcome"])
        if outcome == "commit":
            path = "/v1/proactive/commit"
            body: dict[str, Any] = {
                "agent_id": row["agent_id"],
                "wake_id": row["wake_id"],
                "delivery_receipt_id": row["receipt_id"],
                "channel": row["channel"],
            }
            if row.get("delivered_at"):
                body["delivered_at"] = row["delivered_at"]
        else:
            path = "/v1/proactive/abort"
            body = {
                "agent_id": row["agent_id"],
                "wake_id": row["wake_id"],
                "reason": row.get("fail_reason") or "delivery_failed",
            }
        headers = {"Content-Type": "application/json"}
        if mr_token:
            headers["Authorization"] = f"Bearer {mr_token}"
        req = urllib.request.Request(
            clean_url + path,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        ok = False
        permanent = False
        err_msg = ""
        try:
            with opener.open(req, timeout=timeout_seconds) as resp:
                resp.read()
                ok = 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            err_msg = f"HTTP {exc.code}"
            permanent = exc.code in (400, 404, 422)
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)[:200]

        now_after = clock()
        with write_transaction(database) as conn:
            if ok:
                conn.execute(
                    """UPDATE delivery_callbacks
                       SET status='sent', attempts=attempts+1, next_retry_at=NULL,
                           last_error=NULL, updated_at=?
                       WHERE delivery_id=?""",
                    (now_after, did),
                )
                sent.append(did)
            else:
                new_attempts = int(row["attempts"]) + 1
                if permanent or new_attempts >= max_attempts:
                    conn.execute(
                        """UPDATE delivery_callbacks
                           SET status='dead', attempts=?, next_retry_at=NULL,
                               last_error=?, updated_at=?
                           WHERE delivery_id=?""",
                        (new_attempts, err_msg, now_after, did),
                    )
                    dead.append(did)
                else:
                    backoff = min(300, 2 ** min(new_attempts, 8))
                    conn.execute(
                        """UPDATE delivery_callbacks
                           SET attempts=?, next_retry_at=?, last_error=?, updated_at=?
                           WHERE delivery_id=?""",
                        (new_attempts, _plus(now_after, backoff), err_msg, now_after, did),
                    )
                    still_pending.append(did)
    return {"sent": sent, "still_pending": still_pending, "dead": dead}


class MemoryPointerQueue:
    def __init__(self, database: str | Path, *, clock: Callable[[], str] = utc_now):
        self._db, self._clock = str(database), clock

    def enqueue(self, *, workspace_id: str, task_event_id: str, scope: str, source_ref: str) -> dict:
        now = self._clock()
        with write_transaction(self._db) as conn:
            # Insert first and let task_event_id UNIQUE arbitrate (ADR-0004): a SELECT-then-INSERT gives the
            # loser an IntegrityError instead of "duplicate" once writers are not globally serialized.
            pointer_id = f"mem-{uuid.uuid4().hex}"
            if conn.execute(
                """INSERT INTO memory_outbox(id,task_event_id,workspace_id,scope,source_ref,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_event_id) DO NOTHING""",
                    (pointer_id, task_event_id, workspace_id, scope, source_ref, now, now)).rowcount:
                return {"pointer_id": pointer_id}
            existing = conn.execute("SELECT id FROM memory_outbox WHERE task_event_id=?", (task_event_id,)).fetchone()
            return {"pointer_id": existing["id"], "duplicate": True}

    def claim(self, *, workspace_id: str, limit: int = 20, lease_seconds: int = 300) -> list[dict[str, Any]]:
        now = self._clock()
        with write_transaction(self._db) as conn:
            conn.execute("""UPDATE memory_outbox SET status='pending', lease_until=NULL WHERE workspace_id=?
                            AND status='leased' AND lease_until<=?""", (workspace_id, now))
            rows = conn.execute(
                """SELECT m.id, m.task_event_id, m.scope, m.source_ref, e.task_id, e.kind, e.reason, e.after_json,
                          e.occurred_at FROM memory_outbox m JOIN task_events e
                     ON e.workspace_id=m.workspace_id AND e.id=m.task_event_id
                   WHERE m.workspace_id=? AND m.status='pending' ORDER BY m.created_at LIMIT ?""",
                (workspace_id, limit)).fetchall()
            claimed = []
            for row in rows:
                if conn.execute("""UPDATE memory_outbox SET status='leased', attempts=attempts+1, lease_until=?,
                                   updated_at=? WHERE id=? AND status='pending'""",
                                (_plus(now, lease_seconds), now, row["id"])).rowcount:
                    claimed.append(dict(row))
            return claimed

    def settle(self, *, workspace_id: str, pointer_id: str, status: str) -> None:
        if status not in ("sent", "failed", "dead"):
            raise InvalidOperation("status must be sent, failed or dead")
        with write_transaction(self._db) as conn:
            conn.execute("""UPDATE memory_outbox SET status=?, lease_until=NULL, updated_at=?
                            WHERE workspace_id=? AND id=?""",
                         ("pending" if status == "failed" else status, self._clock(), workspace_id, pointer_id))
