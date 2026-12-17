"""Bidirectional WorkBench <-> Statebar / External Bus bridge (Phase 4).

Design invariants:
1. WorkBench -> Bus/Statebar (outbound human activity probe):
   - ONLY genuine human interactive actions (owner dashboard/mobile clicks, Telegram owner replies,
     explicitly non-headless interactive coding sessions) may emit `probe_kind='workbench_human'`
     signals to `POST /v1/signals` (or external bus `WORKBENCH_BUS_URL`).
   - Background/headless Agent runs (`is_headless=True` or `actor_kind != 'human'`) are HARD BLOCKED
     from emitting human activity signals.
2. Statebar/Bus -> WorkBench (inbound DND throttling):
   - Reads live Statebar snapshot (via external bus push cache or `GET /v1/snapshot`), checking
     active `sleeping`, `meeting`, `driving` states.
   - Defers routine notices/digests/batch summaries during DND; allows P0/urgent/escalated/approval/
     official-due-today items to break through.
   - Fails open cleanly when Statebar/Bus is unconfigured or unreachable (falls back to static quiet_hours).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .storage import read_snapshot, utc_now, write_transaction

DND_STATE_KEYS = frozenset({"sleeping", "meeting", "driving"})
BREAKTHROUGH_KINDS = frozenset({
    "approval_request",
    "deliverable_review_escalated",
    "due_today",
    "human_action_urgent",
    "owner_file",
    "mr_proactive",
})


def _extract_active_dnd_keys(snapshot: dict[str, Any] | None) -> list[str]:
    if not isinstance(snapshot, dict):
        return []
    found: list[str] = []
    for item in (snapshot.get("items") or []):
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        key = str(item.get("key") or "").strip().lower()
        if status in ("active", "in_progress") and key in DND_STATE_KEYS and key not in found:
            found.append(key)
    return found


def should_defer_notice(payload: dict[str, Any], dnd_state: dict[str, Any] | None) -> tuple[bool, str]:
    """Determine whether an outbound Telegram notice should be deferred due to Statebar DND.

    Returns `(defer: bool, reason: str)`.
    """
    if not isinstance(dnd_state, dict) or not dnd_state.get("dnd_active"):
        return False, "not_dnd"
    if not isinstance(payload, dict):
        return False, "invalid_payload"
    kind = str(payload.get("kind") or "").strip().lower()
    urgency = str(payload.get("urgency") or "").strip().lower()
    bucket = str(payload.get("acceptance_bucket") or "").strip().lower()
    if (
        kind in BREAKTHROUGH_KINDS
        or urgency in ("urgent", "p0", "high", "critical")
        or bool(payload.get("escalated"))
        or bucket == "p0_pinned"
    ):
        return False, "p0_breakthrough"
    keys = ",".join(dnd_state.get("active_dnd_keys") or ["dnd"])
    return True, f"statebar_dnd_deferred:{keys}"


class StatebarBridge:
    """Thin stdlib HTTP client + push cache bridging WorkBench with Statebar / HomeHub Bus."""

    def __init__(
        self,
        *,
        statebar_url: str | None = None,
        statebar_token: str | None = None,
        bus_url: str | None = None,
        bus_token: str | None = None,
        subject_id: str | None = None,
        database: str | Path | None = None,
        clock: Callable[[], str] = utc_now,
        timeout_seconds: float = 2.0,
        cache_ttl_seconds: float = 30.0,
    ):
        self._statebar_url = (
            statebar_url if statebar_url is not None else os.environ.get("WORKBENCH_STATEBAR_URL", "")
        ).strip().rstrip("/")
        self._statebar_token = (
            statebar_token if statebar_token is not None else os.environ.get("WORKBENCH_STATEBAR_TOKEN", "")
        ).strip()
        self._bus_url = (
            bus_url if bus_url is not None else os.environ.get("WORKBENCH_BUS_URL", "")
        ).strip().rstrip("/")
        self._bus_token = (
            bus_token if bus_token is not None else os.environ.get("WORKBENCH_BUS_TOKEN", "")
        ).strip()
        self._subject_id = (
            subject_id if subject_id is not None else os.environ.get("WORKBENCH_STATEBAR_SUBJECT", "default-user")
        ).strip() or "default-user"
        self._db = str(database) if database is not None else None
        self._clock = clock
        self._timeout = float(timeout_seconds)
        self._cache_ttl = float(cache_ttl_seconds)
        self._lock = threading.Lock()
        self._cached_snapshot: dict[str, Any] | None = None
        self._cached_at: float = 0.0
        self._pushed_snapshot: dict[str, Any] | None = None
        self._pushed_at: float = 0.0
        self._pushed_ttl: float = 180.0

    @property
    def configured(self) -> bool:
        return bool(self._statebar_url or self._bus_url)

    def _persist_pushed_snapshot(self, snapshot: dict[str, Any], ttl_seconds: float) -> None:
        if not self._db:
            return
        now_epoch = time.time()
        expires_at = now_epoch + ttl_seconds
        payload_json = json.dumps(snapshot, ensure_ascii=False)
        try:
            with write_transaction(self._db) as conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS statebar_snapshot_cache (
                         subject_id TEXT PRIMARY KEY,
                         snapshot_json TEXT NOT NULL,
                         pushed_at REAL NOT NULL,
                         expires_at REAL NOT NULL
                       )"""
                )
                conn.execute(
                    """INSERT INTO statebar_snapshot_cache(subject_id, snapshot_json, pushed_at, expires_at)
                       VALUES(?, ?, ?, ?)
                       ON CONFLICT(subject_id) DO UPDATE SET
                         snapshot_json=excluded.snapshot_json,
                         pushed_at=excluded.pushed_at,
                         expires_at=excluded.expires_at""",
                    (self._subject_id, payload_json, now_epoch, expires_at),
                )
        except sqlite3.Error:
            pass

    def _load_persisted_pushed_snapshot(self) -> tuple[dict[str, Any], float] | None:
        if not self._db:
            return None
        now_epoch = time.time()
        try:
            with read_snapshot(self._db) as conn:
                row = conn.execute(
                    """SELECT snapshot_json, expires_at
                       FROM statebar_snapshot_cache
                       WHERE subject_id=? AND expires_at>=?""",
                    (self._subject_id, now_epoch),
                ).fetchone()
            if row is None:
                return None
            data = json.loads(row["snapshot_json"] or "{}")
            remaining = max(0.0, float(row["expires_at"]) - now_epoch)
            if isinstance(data, dict) and remaining > 0.0:
                return data, remaining
        except (sqlite3.Error, ValueError, TypeError):
            return None
        return None

    def set_pushed_snapshot(self, snapshot: dict[str, Any], *, ttl_seconds: float = 180.0) -> dict[str, Any]:
        """Accept a live Statebar snapshot pushed from HomeHub / external bus (`POST /v1/statebar/push`)."""
        if not isinstance(snapshot, dict):
            raise ValueError("snapshot must be an object")
        clean_ttl = max(10.0, min(3600.0, float(ttl_seconds)))
        with self._lock:
            self._pushed_snapshot = dict(snapshot)
            self._pushed_at = time.monotonic()
            self._pushed_ttl = clean_ttl
        self._persist_pushed_snapshot(snapshot, clean_ttl)
        dnd_keys = _extract_active_dnd_keys(snapshot)
        return {"ok": True, "dnd_active": bool(dnd_keys), "active_dnd_keys": dnd_keys}

    def fetch_snapshot(self, query: str = "", *, force_refresh: bool = False) -> dict[str, Any] | None:
        """Read current Statebar snapshot (prefers fresh bus push cache, else SQLite cache, else Statebar REST)."""
        now_mono = time.monotonic()
        with self._lock:
            if (
                not force_refresh
                and not query
                and self._pushed_snapshot is not None
                and (now_mono - self._pushed_at) <= self._pushed_ttl
            ):
                return dict(self._pushed_snapshot)
            if (
                not force_refresh
                and not query
                and self._cached_snapshot is not None
                and (now_mono - self._cached_at) <= self._cache_ttl
            ):
                return dict(self._cached_snapshot)

        if not force_refresh and not query:
            persisted = self._load_persisted_pushed_snapshot()
            if persisted is not None:
                snap_data, remaining_ttl = persisted
                with self._lock:
                    self._pushed_snapshot = dict(snap_data)
                    self._pushed_at = time.monotonic()
                    self._pushed_ttl = remaining_ttl
                return dict(snap_data)

        if not self._statebar_url:
            return None
        qs = urllib.parse.urlencode(
            {"subject_id": self._subject_id, **({"query": query[:200]} if query else {})}
        )
        headers = {"Accept": "application/json"}
        if self._statebar_token:
            headers["Authorization"] = f"Bearer {self._statebar_token}"
        req = urllib.request.Request(f"{self._statebar_url}/v1/snapshot?{qs}", headers=headers, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
                if isinstance(data, dict):
                    if not query:
                        with self._lock:
                            self._cached_snapshot = dict(data)
                            self._cached_at = time.monotonic()
                    return data
        except Exception:  # noqa: BLE001
            return None
        return None

    def read_dnd_state(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Return structured DND summary `{available, dnd_active, active_dnd_keys, snapshot}`."""
        snap = self.fetch_snapshot("", force_refresh=force_refresh)
        if snap is None:
            return {"available": False, "dnd_active": False, "active_dnd_keys": [], "snapshot": None}
        keys = _extract_active_dnd_keys(snap)
        return {
            "available": True,
            "dnd_active": bool(keys),
            "active_dnd_keys": keys,
            "snapshot": snap,
        }

    def emit_human_activity(
        self,
        *,
        event_id: str,
        actor_kind: str = "human",
        is_headless: bool = False,
        activity: str | None = "work",
        focus_title: str = "",
        ttl_seconds: int = 1800,
        observed_at: str | None = None,
    ) -> dict[str, Any]:
        """Emit genuine human interactive presence/work activity to external bus or Statebar `/v1/signals`.

        HARD INVARIANT: headless/background Agents are strictly blocked from emitting human signals.
        Pass `activity=None` (or `""`) for awake-only presence signals (e.g. casual companion messages).
        """
        if is_headless or str(actor_kind or "").strip().lower() != "human":
            return {"emitted": False, "reason": "headless_or_non_human_blocked"}

        target_url = (
            f"{self._bus_url}/v1/signals"
            if self._bus_url
            else (f"{self._statebar_url}/v1/signals" if self._statebar_url else "")
        )
        target_token = self._bus_token if self._bus_url else self._statebar_token
        if not target_url:
            return {"emitted": False, "reason": "not_configured"}

        obs_ts = observed_at or self._clock()
        signals: list[dict[str, Any]] = [
            {"category": "sleep", "key": "awake", "ttl_seconds": 3600},
        ]
        raw_act = "" if activity is None else str(activity).strip().lower()
        if raw_act:
            clean_act = raw_act if raw_act in ("work", "coding", "meeting", "reading", "studying") else "work"
            clean_ttl = max(300, min(7200, int(ttl_seconds or 1800)))
            sig_meta: dict[str, Any] = {}
            if str(focus_title or "").strip():
                sig_meta["focus_title"] = str(focus_title).strip()[:80]
            signals.append({
                "category": "activity",
                "key": clean_act,
                "status": "in_progress",
                "ttl_seconds": clean_ttl,
                **({"meta": sig_meta} if sig_meta else {}),
            })
        payload = {
            "subject_id": self._subject_id,
            "event_id": str(event_id).strip()[:120],
            "probe_id": "workbench-server",
            "probe_kind": "workbench_human",
            "observed_at": obs_ts,
            "signals": signals,
        }
        headers = {"Content-Type": "application/json"}
        if target_token:
            headers["Authorization"] = f"Bearer {target_token}"
        req = urllib.request.Request(
            target_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                resp_data = json.loads(resp.read().decode("utf-8") or "{}")
                return {"emitted": True, "status": resp.status, "response": resp_data}
        except Exception as exc:  # noqa: BLE001
            return {"emitted": False, "reason": f"transport_error:{str(exc)[:120]}"}
