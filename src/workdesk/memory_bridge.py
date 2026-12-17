"""WorkBench <-> MR-Mem semantic context bridge (standard mr-mem-aml /add + /search).

- WorkBench SQL remains the sole authority for task state, deadlines, approvals, and permissions.
- Every read (`memory.read`) and wrap-up write (`memory.write`) is strictly checked against
  `memory_context_grants` via `SqlMemoryGrantChecker` before touching MR-Mem.
- Writes use MR-Mem's canonical `POST /add` contract (`request_id`, `user_id`, `session_id`,
  `messages=[{role, content, timestamp: int_ms}]`), aligned with MR-Mem v0.2 `MrMemClient`.
- Same `idempotency_key` with a different summary raises `ConflictError` (HTTP 409), and online
  200 writes immediately retire any matching pending row in `memory_write_retry` (`status='sent'`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .contracts import ActorContext
from .errors import ConflictError, Forbidden, InvalidOperation
from .storage import read_snapshot, utc_now, write_transaction
from .user_context import SqlMemoryGrantChecker

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_EMPTY_META_ID = "meta:no_recorded_evidence"


def _iso_to_unix_ms(iso_str: str) -> int:
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


def _summary_sha256(*, user_id: str, session_id: str, summary: str) -> str:
    canonical = json.dumps(
        {"user_id": user_id, "session_id": session_id, "summary": summary},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _legacy_payload_summary_sha256(row: dict[str, Any]) -> str | None:
    try:
        p = json.loads(row["payload_json"])
    except (ValueError, TypeError, KeyError):
        return None
    if isinstance(p, dict):
        if "messages" in p and isinstance(p["messages"], list) and p["messages"]:
            text = str(p["messages"][0].get("content") or "")
            sess = str(p.get("session_id") or "")
            uid = str(p.get("user_id") or row.get("memory_user_id") or "")
            return _summary_sha256(user_id=uid, session_id=sess, summary=text)
        if "text" in p:
            sources = p.get("sources") or []
            sess = str(sources[0].get("session_id") or "") if sources and isinstance(sources[0], dict) else ""
            uid = str(p.get("user_id") or row.get("memory_user_id") or "")
            return _summary_sha256(user_id=uid, session_id=sess, summary=str(p["text"]))
    return None


def _to_add_payload(payload: dict[str, Any], *, entry_id: str, user_id: str, fallback_now: str) -> dict[str, Any]:
    """Ensure a stored retry payload is in standard mr-mem-aml POST /add format."""
    if "messages" in payload and "request_id" in payload:
        return payload
    sources = payload.get("sources") or []
    sess = (
        str(sources[0].get("session_id") or "adhoc")
        if sources and isinstance(sources[0], dict)
        else "adhoc"
    )
    ts_ms = _iso_to_unix_ms(str(payload.get("occurred_at") or fallback_now))
    return {
        "request_id": entry_id,
        "user_id": str(payload.get("user_id") or user_id),
        "session_id": sess,
        "messages": [
            {
                "role": "assistant",
                "speaker": "WorkBot",
                "content": str(payload.get("text") or ""),
                "timestamp": ts_ms,
            }
        ],
    }


def _extract_search_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("data")
    if raw is None:
        raw = data.get("items")
    if raw is None:
        raw = data.get("results")
    if raw is None:
        raw = data.get("memories")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "") == _EMPTY_META_ID:
            continue
        out.append(item)
    return out


def _shape_truespan_search_result(
    data: dict[str, Any], *, limit: int, include_spans: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[Any], dict[str, int]]:
    """Rank TrueSpan v4.1 search results by z_score descending and bound payload to `limit`.

    Prevents interactive MCP callers (`work_memory_search(limit=5)`) from receiving hundreds of
    summaries and thousands of raw spans (500KB–2MB) when the store grows past 1,000+ blocks.
    """
    raw_summaries = [s for s in (data.get("summaries") or []) if isinstance(s, dict)]
    raw_spans = [sp for sp in (data.get("spans") or []) if isinstance(sp, dict)]
    raw_conflicts = list(data.get("conflict_pairs") or [])

    def _score_of(sb: dict[str, Any]) -> float:
        for k in ("z_score", "score", "relevance"):
            v = sb.get(k)
            if isinstance(v, (int, float)):
                return float(v)
        return 0.0

    # Rank non-standing query-matched blocks by z_score descending; keep standing blocks separate
    non_standing = [s for s in raw_summaries if not s.get("standing")]
    standing = [s for s in raw_summaries if s.get("standing")]
    non_standing.sort(key=_score_of, reverse=True)
    selected_summaries = non_standing[:limit]

    # Collect bound span_ids from selected summaries (if present)
    selected_gids = {str(s.get("global_id") or s.get("id") or "") for s in selected_summaries}
    bound_span_ids: list[str] = []
    seen_sids: set[str] = set()
    for sb in selected_summaries:
        for sid in (sb.get("spans") or []):
            s_str = str(sid)
            if s_str and s_str not in seen_sids:
                seen_sids.add(s_str)
                bound_span_ids.append(s_str)

    max_spans = max(limit * 3, 12)
    spans_by_id = {str(sp.get("span_id") or sp.get("id") or ""): sp for sp in raw_spans}
    if bound_span_ids:
        chosen_spans = [spans_by_id[sid] for sid in bound_span_ids if sid in spans_by_id][:max_spans]
    else:
        chosen_spans = raw_spans[:max_spans]

    # Trim oversized span text to keep MCP responses compact (omit spans unless include_spans=True)
    trimmed_spans: list[dict[str, Any]] = []
    if include_spans:
        for sp in chosen_spans:
            sp_copy = dict(sp)
            ft = sp_copy.get("full_text")
            if isinstance(ft, str) and len(ft) > 600:
                sp_copy["full_text"] = ft[:580].rstrip() + "…"
            trimmed_spans.append(sp_copy)

    # Filter conflict pairs to those involving selected blocks (preserve all when small)
    if selected_gids and len(raw_conflicts) > limit:
        chosen_conflicts = [
            pair for pair in raw_conflicts
            if isinstance(pair, (list, tuple)) and any(str(x) in selected_gids for x in pair)
        ][:limit]
    else:
        chosen_conflicts = raw_conflicts[:limit]

    # Build concise `items` without duplicating all raw spans
    items: list[dict[str, Any]] = []
    for sb in selected_summaries:
        gid = str(sb.get("global_id") or sb.get("id") or "")
        items.append(
            {
                "id": f"sb:{gid}" if gid and not gid.startswith("sb:") else gid,
                "z_score": _score_of(sb),
                "text": str(sb.get("text") or sb.get("summary") or ""),
                "facets": list(sb.get("facets") or []),
            }
        )
    if not items:
        # Fallback to raw extracted items bounded by limit (e.g. mock responses without summaries)
        items = _extract_search_items(data)[:limit]
    elif standing:
        # Include at most 2 compact standing items if caller has room (kept behind query hits)
        for sb in standing[:2]:
            gid = str(sb.get("global_id") or sb.get("id") or "")
            items.append(
                {
                    "id": f"standing:{gid}" if gid and not gid.startswith("standing:") else gid,
                    "standing": True,
                    "text": str(sb.get("text") or sb.get("summary") or ""),
                }
            )

    if include_spans:
        out_summaries = selected_summaries
    else:
        # Deduplicate text/summary already carried in `items` for compact default responses
        out_summaries = [
            {k: v for k, v in sb.items() if k not in ("text", "summary")}
            for sb in selected_summaries
        ]

    meta = {
        "total_matched_summaries": len(non_standing),
        "total_matched_spans": len(raw_spans),
    }
    return items, out_summaries, trimmed_spans, chosen_conflicts, meta


def _to_truespan_add_payload(
    payload: dict[str, Any],
    *,
    entry_id: str,
    user_id: str,
    fallback_now: str,
    compile_profile: str | None = None,
) -> dict[str, Any]:
    """Normalize a stored retry payload into MR-Mem TrueSpan v4.1.1 POST /v1/memory/add format."""
    if "messages" in payload and "window_sha256" in payload:
        return payload
    base = _to_add_payload(payload, entry_id=entry_id, user_id=user_id, fallback_now=fallback_now)
    out: dict[str, Any] = {
        "request_id": base["request_id"],
        "window_sha256": hashlib.sha256(
            json.dumps(
                {
                    "request_id": base["request_id"],
                    "user_id": user_id,
                    "session_id": base["session_id"],
                    "messages": base["messages"],
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest(),
        "user_id": user_id,
        "session_id": base["session_id"],
        "messages": base["messages"],
    }
    if compile_profile is not None:
        out["compile_profile"] = compile_profile
    return out


def _resolve_truespan_scope_user_id(workspace_id: str, *, session_kind: str | None = None) -> str:
    """Map WorkBench workspace/session type to TrueSpan v4.1.1 CompileProfile scope prefixes.

    WorkBench executors & R&D tasks route to `work:*`, personal/daily conversations to `personal:*`.
    """
    ws = (workspace_id or "default").strip()
    kind = (session_kind or "").strip().lower()
    if kind in ("personal", "companion", "life", "chat", "daily"):
        return ws if ws.startswith("personal:") else f"personal:{ws}"
    if kind in ("work", "executor", "coding", "rd", "workbench"):
        return ws if ws.startswith("work:") else f"work:{ws}"
    low_ws = ws.lower()
    if low_ws.startswith(("personal", "life", "daily", "companion", "chat")):
        return ws if low_ws.startswith("personal:") else f"personal:{ws}"
    return ws if low_ws.startswith("work:") else f"work:{ws}"


class MemoryBridge:
    def __init__(
        self,
        database: str | Path,
        *,
        mrmem_url: str | None = None,
        mrmem_token: str | None = None,
        scope: str | None = None,
        api_mode: str | None = None,
        clock: Callable[[], str] = utc_now,
        timeout_seconds: float | None = None,
    ):
        self._db = str(database)
        raw_mode = (api_mode if api_mode is not None else os.environ.get("WORKBENCH_MRMEM_API_MODE", "v2")).strip().lower()
        if raw_mode in ("truespan_v41", "truespan", "v4.1", "v41"):
            self._api_mode = "truespan_v41"
        elif raw_mode in ("legacy", "vector", "upsert"):
            self._api_mode = "legacy"
        else:
            self._api_mode = "v2"

        if mrmem_url is not None:
            resolved_url = mrmem_url
        elif self._api_mode == "truespan_v41":
            resolved_url = (
                os.environ.get("MRMEM_TRUESPAN_URL")
                or os.environ.get("MRMEM_URL")
                or "http://127.0.0.1:8882"
            )
        else:
            resolved_url = os.environ.get("MRMEM_URL", "http://127.0.0.1:8880")
        self._url = resolved_url.rstrip("/")
        if mrmem_token is not None:
            resolved_token = mrmem_token
        elif self._api_mode == "truespan_v41":
            resolved_token = (
                os.environ.get("MRMEM_TRUESPAN_TOKEN")
                or os.environ.get("MRMEM_TOKEN")
                or os.environ.get("VECTOR_TOKEN")
                or ""
            )
        else:
            resolved_token = os.environ.get("MRMEM_TOKEN") or os.environ.get("VECTOR_TOKEN") or ""
        self._token = resolved_token.strip()
        self._scope = (scope or os.environ.get("WORKBENCH_MEMORY_SCOPE") or "workbench").strip()
        self._clock = clock
        if timeout_seconds is not None:
            self._timeout = float(timeout_seconds)
        else:
            raw_to = (os.environ.get("WORKBENCH_MRMEM_TIMEOUT_SECONDS") or "").strip()
            if raw_to:
                self._timeout = float(raw_to)
            else:
                self._timeout = 30.0 if self._api_mode == "truespan_v41" else 8.0
        self._grants = SqlMemoryGrantChecker(self._db)
        self._writes_since_sleep = 0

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

    def _post(
        self,
        path: str,
        payload: dict,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> tuple[int, dict]:
        if not self._url or not self._token:
            return 503, {"error": "mrmem_not_configured"}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(
            f"{self._url}{path}",
            data=data,
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        eff_timeout = float(timeout_seconds) if timeout_seconds is not None else self._timeout
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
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

    def search(
        self,
        actor: ActorContext,
        *,
        query: str,
        limit: int = 5,
        mode: str = "auto",
        preset: str = "v4.1_interactive",
        as_of: str | None = None,
        session_kind: str | None = None,
        timeout_seconds: float | None = None,
        include_spans: bool = False,
    ) -> dict[str, Any]:
        user_id = self._authorize(actor, "memory.read")
        clean = (query or "").strip()
        if not clean or len(clean) > 2000:
            raise InvalidOperation("query must be 1..2000 characters", field="query")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise InvalidOperation("limit must be an integer 1..20", field="limit")
        if mode not in ("auto", "bm25"):
            raise InvalidOperation("mode must be auto or bm25", field="mode")
        if self._api_mode == "legacy":
            status, data = self._post(
                "/search",
                {
                    "scope": self._scope,
                    "collection": "memory",
                    "user_id": user_id,
                    "text": clean,
                    "limit": limit,
                    "mode": mode,
                },
                timeout_seconds=timeout_seconds,
            )
        elif self._api_mode == "truespan_v41":
            ts_user_id = _resolve_truespan_scope_user_id(
                actor.workspace_id, session_kind=session_kind
            )
            req_body: dict[str, Any] = {
                "user_id": ts_user_id,
                "query": clean,
                "preset": preset,
            }
            if as_of:
                req_body["as_of"] = as_of
            status, data = self._post("/v1/memory/search", req_body, timeout_seconds=timeout_seconds)
        else:
            status, data = self._post(
                "/search",
                {
                    "user_id": user_id,
                    "query": clean,
                    "top_k": limit,
                    "profile": "elastic",
                },
                extra_headers={
                    "X-MRMem-Search-Mode": "path_a",
                    "X-MRMem-Policy-Profile": "production_assistant",
                },
                timeout_seconds=timeout_seconds,
            )
        if status == 200:
            if self._api_mode == "truespan_v41":
                shaped_items, shaped_summaries, shaped_spans, shaped_conflicts, shape_meta = (
                    _shape_truespan_search_result(data, limit=limit, include_spans=include_spans)
                )
                return {
                    "executor_id": actor.principal_id,
                    "memory_user_id": user_id,
                    "mode": data.get("mode", preset),
                    "engine_mode": "truespan_v41",
                    "items": shaped_items,
                    "summaries": shaped_summaries,
                    "spans": shaped_spans,
                    "conflict_pairs": shaped_conflicts,
                    "total_matched_summaries": shape_meta["total_matched_summaries"],
                    "total_matched_spans": shape_meta["total_matched_spans"],
                }
            out: dict[str, Any] = {
                "executor_id": actor.principal_id,
                "memory_user_id": user_id,
                "mode": data.get("mode", mode),
                "items": _extract_search_items(data)[:limit],
            }
            return out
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
        session_kind: str | None = None,
        compile_profile: str | None = None,
        source_kind: str | None = None,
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
        digest_id = hashlib.sha256(
            f"{actor.workspace_id}:{actor.principal_id}:{idempotency_key.strip()}".encode("utf-8")
        ).hexdigest()[:24]
        entry_id = f"wb:{actor.workspace_id}:{actor.principal_id}:{digest_id}"
        raw_sess = (session_id or assignment_id or "adhoc").strip()
        safe_sess = re.sub(r"[^\w-]", "-", raw_sess)[:80] or "adhoc"
        current_sha = _summary_sha256(user_id=user_id, session_id=safe_sess, summary=clean)

        # Persist/anchor the initial payload_json (with first ts_ms) in memory_write_retry BEFORE sending /add,
        # and reuse stored payload_json on retries so timestamps never drift across retries.
        with write_transaction(self._db) as conn:
            existing = conn.execute(
                "SELECT status, payload_sha256, payload_json, memory_user_id, created_at "
                "FROM memory_write_retry WHERE id=?",
                (entry_id,),
            ).fetchone()
            if existing is not None:
                stored_sha = existing["payload_sha256"] or _legacy_payload_summary_sha256(dict(existing))
                if stored_sha is not None and stored_sha != current_sha:
                    raise ConflictError(
                        "idempotency_key already used with different summary",
                        code="IDEMPOTENCY_CONFLICT",
                    )
                if existing["status"] == "sent":
                    return {
                        "executor_id": actor.principal_id,
                        "id": entry_id,
                        "memory_user_id": user_id,
                        "queued": False,
                        "duplicate": True,
                    }
                if self._api_mode == "legacy":
                    add_payload = json.loads(existing["payload_json"])
                elif self._api_mode == "truespan_v41":
                    ts_user_id = _resolve_truespan_scope_user_id(
                        actor.workspace_id, session_kind=session_kind
                    )
                    add_payload = _to_truespan_add_payload(
                        json.loads(existing["payload_json"]),
                        entry_id=entry_id,
                        user_id=ts_user_id,
                        fallback_now=existing["created_at"] or now,
                        compile_profile=compile_profile,
                    )
                else:
                    add_payload = _to_add_payload(
                        json.loads(existing["payload_json"]),
                        entry_id=entry_id,
                        user_id=user_id,
                        fallback_now=existing["created_at"] or now,
                    )
            else:
                if self._api_mode == "legacy":
                    rec_id = (source_ref or task_id or assignment_id or entry_id).strip()[:200]
                    fp = hashlib.sha256(clean.encode("utf-8")).hexdigest()
                    add_payload = {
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
                elif self._api_mode == "truespan_v41":
                    ts_user_id = _resolve_truespan_scope_user_id(
                        actor.workspace_id, session_kind=session_kind
                    )
                    msg_entry: dict[str, Any] = {
                        "role": "assistant",
                        "speaker": "WorkBot",
                        "content": clean,
                        "timestamp": now,
                    }
                    if source_kind:
                        msg_entry["source_kind"] = source_kind
                    add_payload = {
                        "request_id": entry_id,
                        "window_sha256": hashlib.sha256(
                            f"{entry_id}:{current_sha}".encode("utf-8")
                        ).hexdigest(),
                        "user_id": ts_user_id,
                        "session_id": safe_sess,
                        "messages": [msg_entry],
                    }
                    if compile_profile:
                        add_payload["compile_profile"] = compile_profile
                    if source_kind:
                        add_payload["source_kind"] = source_kind
                else:
                    ts_ms = _iso_to_unix_ms(now)
                    add_payload = {
                        "request_id": entry_id,
                        "user_id": user_id,
                        "session_id": safe_sess,
                        "messages": [
                            {
                                "role": "assistant",
                                "speaker": "WorkBot",
                                "content": clean,
                                "timestamp": ts_ms,
                            }
                        ],
                    }
                conn.execute(
                    """INSERT INTO memory_write_retry(
                         id, workspace_id, actor_principal_id, memory_user_id,
                         payload_json, payload_sha256, status, attempts, last_error, created_at, updated_at
                       ) VALUES(?,?,?,?,?,?,'pending',0,NULL,?,?)""",
                    (
                        entry_id,
                        actor.workspace_id,
                        actor.principal_id,
                        user_id,
                        json.dumps(add_payload, ensure_ascii=False),
                        current_sha,
                        now,
                        now,
                    ),
                )

        endpoint = (
            "/upsert"
            if self._api_mode == "legacy"
            else ("/v1/memory/add" if self._api_mode == "truespan_v41" else "/add")
        )
        status, data = self._post(endpoint, add_payload)
        if status == 200 and data.get("success") is not False:
            self._writes_since_sleep += 1
            with write_transaction(self._db) as conn:
                conn.execute(
                    """UPDATE memory_write_retry
                       SET status='sent', attempts=attempts+1, last_error=NULL, updated_at=?
                       WHERE id=?""",
                    (now, entry_id),
                )
            out = {
                "executor_id": actor.principal_id,
                "id": entry_id,
                "memory_user_id": user_id,
                "queued": False,
            }
            if self._api_mode == "legacy":
                out["vector_indexed"] = bool(data.get("vector_indexed"))
            elif self._api_mode == "truespan_v41":
                out["engine_mode"] = "truespan_v41"
                out["window_sha256"] = data.get("window_sha256")
                out["compile_profile"] = data.get("compile_profile")
                out["touched_ids"] = data.get("touched_ids", [])
                out["blocks"] = len(data.get("touched_ids", ()))
            else:
                out["blocks"] = int(data.get("blocks", 0))
            return out
        if status in (409, 422):
            with write_transaction(self._db) as conn:
                conn.execute(
                    """UPDATE memory_write_retry
                       SET status='dead', attempts=attempts+1, last_error=?, updated_at=?
                       WHERE id=?""",
                    (str(data.get("error") or status)[:200], now, entry_id),
                )
            raise ConflictError(
                f"memory write conflict ({status}): {data.get('error', '')}",
                code="IDEMPOTENCY_CONFLICT",
            )
        if 400 <= status < 500:
            with write_transaction(self._db) as conn:
                conn.execute(
                    """UPDATE memory_write_retry
                       SET status='dead', attempts=attempts+1, last_error=?, updated_at=?
                       WHERE id=?""",
                    (str(data.get("error") or status)[:200], now, entry_id),
                )
            raise InvalidOperation(f"memory write rejected ({status}): {data.get('error', '')}")

        with write_transaction(self._db) as conn:
            conn.execute(
                """UPDATE memory_write_retry
                   SET status='pending', last_error=?, updated_at=?
                   WHERE id=?""",
                (str(data.get("error") or status)[:200], now, entry_id),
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

            raw_payload = json.loads(row["payload_json"])
            if self._api_mode == "legacy":
                add_payload = raw_payload
                endpoint = "/upsert"
            elif self._api_mode == "truespan_v41":
                ts_user_id = _resolve_truespan_scope_user_id(row["workspace_id"])
                add_payload = _to_truespan_add_payload(
                    raw_payload,
                    entry_id=rid,
                    user_id=ts_user_id,
                    fallback_now=row["created_at"] or now,
                )
                endpoint = "/v1/memory/add"
            else:
                add_payload = _to_add_payload(
                    raw_payload,
                    entry_id=rid,
                    user_id=row["memory_user_id"],
                    fallback_now=row["created_at"] or now,
                )
                endpoint = "/add"
            status, data = self._post(endpoint, add_payload)
            with write_transaction(self._db) as conn:
                if status == 200 and data.get("success") is not False:
                    self._writes_since_sleep += 1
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

    def sleep(
        self,
        actor: ActorContext | None = None,
        *,
        as_of: str | None = None,
        session_kind: str | None = None,
    ) -> dict[str, Any]:
        """Trigger zero-LLM `/v1/memory/sleep` consolidation when in `truespan_v41` mode."""
        if self._api_mode != "truespan_v41":
            return {"ok": True, "skipped": True, "reason": "mode_not_truespan_v41"}
        payload: dict[str, Any] = {}
        if actor is not None:
            self._authorize(actor, "memory.write")
            payload["user_id"] = _resolve_truespan_scope_user_id(
                actor.workspace_id, session_kind=session_kind
            )
        if as_of:
            payload["as_of"] = as_of
        status, data = self._post("/v1/memory/sleep", payload)
        if status == 200:
            self._writes_since_sleep = 0
            return {"ok": True, **data}
        return {
            "ok": False,
            "unavailable": True,
            "status": status,
            "error": data.get("error", status),
        }
