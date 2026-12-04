"""WorkBench <-> MR-Mem semantic context bridge (Owner decision 11-17).

- WorkBench SQL remains the sole authority for task state, deadlines, approvals, and permissions.
- Every read (`memory.read`) and wrap-up write (`memory.write`) is strictly checked against
  `memory_context_grants` via `SqlMemoryGrantChecker` before touching MR-Mem.
- Writes use MR-Mem's canonical `aml-compiled-v1` schema (`scope="workbench"`, `collection="memory"`,
  `sources=[{store_id, source_namespace, session_id, record_id, fingerprint}]`).
- When MR-Mem is unreachable or returns 5xx, writes are persisted in `memory_write_retry` and
  replayed by `WorkbenchApp` timers after re-checking `memory_context_grants` (revoked grants never replay).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .contracts import ActorContext
from .errors import Forbidden, InvalidOperation
from .storage import read_snapshot, utc_now, write_transaction
from .user_context import SqlMemoryGrantChecker

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


class MemoryBridge:
    def __init__(
        self,
        database: str | Path,
        *,
        mrmem_url: str | None = None,
        mrmem_token: str | None = None,
        scope: str | None = None,
        clock: Callable[[], str] = utc_now,
        timeout_seconds: float = 8.0,
    ):
        self._db = str(database)
        self._url = (mrmem_url if mrmem_url is not None else os.environ.get("MRMEM_URL", "http://127.0.0.1:8880")).rstrip("/")
        self._token = (
            mrmem_token
            if mrmem_token is not None
            else (os.environ.get("MRMEM_TOKEN") or os.environ.get("VECTOR_TOKEN") or "")
        ).strip()
        self._scope = (scope or os.environ.get("WORKBENCH_MEMORY_SCOPE") or "workbench").strip()
        self._clock = clock
        self._timeout = timeout_seconds
        self._grants = SqlMemoryGrantChecker(self._db)

    def _authorize(self, actor: ActorContext, action: str) -> str:
        user_id = f"workbench:{actor.workspace_id}"
        try:
            self._grants.assert_allowed(
                principal_id=actor.principal_id,
                workspace_id=actor.workspace_id,
                user_id=user_id,
                action=action,
            )
        except PermissionError as exc:
            raise Forbidden("memory access denied") from exc
        return user_id

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        if not self._url or not self._token:
            return 503, {"error": "mrmem_not_configured"}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self._url}{path}",
            data=data,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            try:
                parsed = json.loads(detail) if detail else {"error": f"http_{exc.code}"}
            except ValueError:
                parsed = {"error": detail or f"http_{exc.code}"}
            return exc.code, parsed
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 503, {"error": str(exc)[:200]}

    def search(self, actor: ActorContext, *, query: str, limit: int = 5, mode: str = "auto") -> dict[str, Any]:
        user_id = self._authorize(actor, "memory.read")
        clean = (query or "").strip()
        if not clean or len(clean) > 2000:
            raise InvalidOperation("query must be 1..2000 characters", field="query")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise InvalidOperation("limit must be an integer 1..20", field="limit")
        if mode not in ("auto", "bm25"):
            raise InvalidOperation("mode must be auto or bm25", field="mode")
        status, data = self._post("/search", {
            "scope": self._scope,
            "collection": "memory",
            "user_id": user_id,
            "text": clean,
            "limit": limit,
            "mode": mode,
        })
        if status == 200:
            return {
                "executor_id": actor.principal_id,
                "memory_user_id": user_id,
                "mode": data.get("mode", mode),
                "items": data.get("items") or [],
            }
        if 400 <= status < 500:
            raise InvalidOperation(f"memory search rejected ({status}): {data.get('error', '')}")
        return {
            "executor_id": actor.principal_id,
            "memory_user_id": user_id,
            "unavailable": True,
            "items": [],
            "message": f"memory service unavailable ({data.get('error', status)})",
        }

    def write(
        self,
        actor: ActorContext,
        *,
        summary: str,
        idempotency_key: str,
        task_id: str | None = None,
        assignment_id: str | None = None,
        session_id: str | None = None,
        source_ref: str | None = None,
    ) -> dict[str, Any]:
        user_id = self._authorize(actor, "memory.write")
        clean = (summary or "").strip()
        if not clean or len(clean) > 2000:
            raise InvalidOperation("summary must be 1..2000 characters", field="summary")
        if _SECRET_RE.search(clean):
            raise InvalidOperation("refusing to write potential credential/secret into semantic memory", field="summary")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key.strip()) <= 180:
            raise InvalidOperation("idempotency_key is required (1..180 characters)", field="idempotency_key")

        now = self._clock()
        digest_id = hashlib.sha256(f"{actor.workspace_id}:{actor.principal_id}:{idempotency_key.strip()}".encode("utf-8")).hexdigest()[:24]
        entry_id = f"wb:{actor.workspace_id}:{actor.principal_id}:{digest_id}"
        raw_sess = (session_id or assignment_id or "adhoc").strip()
        safe_sess = re.sub(r"[^\w-]", "-", raw_sess)[:80] or "adhoc"
        rec_id = (source_ref or task_id or assignment_id or entry_id).strip()[:200]
        fp = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        payload = {
            "scope": self._scope,
            "collection": "memory",
            "user_id": user_id,
            "id": entry_id,
            "kind": "aml-compiled-v1",
            "text": clean,
            "occurred_at": now,
            "sources": [{
                "store_id": "workbench",
                "source_namespace": f"executor:{actor.principal_id}",
                "session_id": safe_sess,
                "record_id": rec_id,
                "fingerprint": fp,
            }],
        }
        status, data = self._post("/upsert", payload)
        if status == 200:
            return {
                "executor_id": actor.principal_id,
                "id": entry_id,
                "memory_user_id": user_id,
                "queued": False,
                "vector_indexed": bool(data.get("vector_indexed")),
            }
        if 400 <= status < 500:
            raise InvalidOperation(f"memory write rejected ({status}): {data.get('error', '')}")

        with write_transaction(self._db) as conn:
            conn.execute(
                """INSERT INTO memory_write_retry(
                     id, workspace_id, actor_principal_id, memory_user_id,
                     payload_json, status, attempts, last_error, created_at, updated_at
                   ) VALUES(?,?,?,?,?,'pending',0,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     updated_at=excluded.updated_at,
                     last_error=excluded.last_error""",
                (entry_id, actor.workspace_id, actor.principal_id, user_id,
                 json.dumps(payload, ensure_ascii=False), str(data.get("error") or status)[:200], now, now),
            )
        return {
            "executor_id": actor.principal_id,
            "id": entry_id,
            "memory_user_id": user_id,
            "queued": True,
            "message": "memory service unavailable; write queued for durable retry",
        }

    def replay_pending(self, *, limit: int = 20) -> dict[str, Any]:
        now = self._clock()
        with read_snapshot(self._db) as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM memory_write_retry WHERE status='pending' ORDER BY created_at LIMIT ?",
                (limit,)).fetchall()]
        sent, dead, kept = [], [], []
        for row in rows:
            rid = row["id"]
            try:
                self._grants.assert_allowed(
                    principal_id=row["actor_principal_id"],
                    workspace_id=row["workspace_id"],
                    user_id=row["memory_user_id"],
                    action="memory.write",
                )
            except PermissionError:
                with write_transaction(self._db) as conn:
                    conn.execute(
                        "UPDATE memory_write_retry SET status='dead', last_error='grant_revoked', updated_at=? WHERE id=?",
                        (now, rid),
                    )
                dead.append(rid)
                continue

            payload = json.loads(row["payload_json"])
            status, data = self._post("/upsert", payload)
            with write_transaction(self._db) as conn:
                if status == 200:
                    conn.execute(
                        "UPDATE memory_write_retry SET status='sent', attempts=attempts+1, last_error=NULL, updated_at=? WHERE id=?",
                        (now, rid),
                    )
                    sent.append(rid)
                elif (400 <= status < 500) or (row["attempts"] + 1 >= 20):
                    conn.execute(
                        "UPDATE memory_write_retry SET status='dead', attempts=attempts+1, last_error=?, updated_at=? WHERE id=?",
                        (str(data.get("error") or status)[:200], now, rid),
                    )
                    dead.append(rid)
                else:
                    conn.execute(
                        "UPDATE memory_write_retry SET attempts=attempts+1, last_error=?, updated_at=? WHERE id=?",
                        (str(data.get("error") or status)[:200], now, rid),
                    )
                    kept.append(rid)
        return {"sent": sent, "dead": dead, "still_pending": kept}
