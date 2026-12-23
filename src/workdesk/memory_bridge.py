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
    r"((?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{20,}|(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{20,}|(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_EMPTY_META_ID = "meta:no_recorded_evidence"
_GLOBAL_SB_ID_RE = re.compile(r"^N\d+$", re.IGNORECASE)
_TRUESPAN_VALID_SOURCE_KINDS = frozenset({
    "user_authored",
    "pasted_external",
    "tool_log",
    "longform_essay",
})
_ISO_DATE_OR_DT_RE = re.compile(
    r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?$"
)
_EXTRACT_ISO_DATE_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))(?!\d)"
)
_TS_ISO_DT_SCRUB_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])"
    r"(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?(?!\d)"
)
_TS_CURRENCY_RE = re.compile(r"[$€£¥]\s*\d+(?:,\d{3})*(?:\.\d+)?")
_TS_CLOCK_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")
_TS_PERCENT_RE = re.compile(r"(?<!\d)\d+(?:\.\d+)?\s*%")
_TS_CN_DATE_RE = re.compile(r"(?:(?:19|20)\d{2}\s*年\s*)?(?<!\d)\d{1,2}\s*月\s*\d{1,2}\s*[日号]")
_TS_EN_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,\s*(?:19|20)\d{2})?(?!\d)",
    re.IGNORECASE,
)
_TS_YEAR_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:19|20)\d{2}\s*年?(?!\d)")
_TS_MEASURE_RE = re.compile(
    r"(?<!\d)\d+(?:\.\d+)?\s*(?:ms|msec|sec|seconds|MB|GB|KB|chars|tokens|毫秒|秒|字符)(?![a-zA-Z])",
    re.IGNORECASE,
)
_TS_LINENO_RE = re.compile(
    r"(?:\b(?:L\d{2,5}(?:\s*[-–~]\s*L?\d{1,5})?|lines?\s+\d{1,5}(?:\s*[-–~]\s*\d{1,5})?)\b|第\s*\d{1,5}\s*行)",
    re.IGNORECASE,
)
_TS_SHA_RE = re.compile(
    r"(?<![0-9a-zA-Z_])(?=[0-9a-f]{7,40}(?![0-9a-zA-Z_]))(?:[0-9]+[a-f]|[a-f]+[0-9])[0-9a-f]*"
)
_TS_VER_RE = re.compile(r"\b([vV]\d+(?:\.\d+)+)\b")
_TS_DECIMAL_RE = re.compile(r"(?<!\d)\d+(?:\.\d+)+(?!\d)")
_TS_BIG_NUM_RE = re.compile(r"(?<![A-Za-z0-9_-])\d{5,}(?![A-Za-z0-9_-])")


def _scan_secrets_in_value(value: Any) -> bool:
    """Recursively scan all string values in a payload for potential secrets/credentials."""
    if isinstance(value, str):
        return bool(_SECRET_RE.search(value))
    if isinstance(value, dict):
        return any(_scan_secrets_in_value(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_scan_secrets_in_value(item) for item in value)
    return False


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def _normalize_truespan_source_kind(source_kind: str | None) -> str:
    raw = (source_kind or "").strip().lower()
    if raw in _TRUESPAN_VALID_SOURCE_KINDS:
        return raw
    return "user_authored"


_BRANCH_CTRL_PREFIXES = ("br:t:", "branch:tentative:")
_BRANCH_ABANDONED_TAGS = frozenset({"br:x", "branch:abandoned"})


def is_branch_control_facet(facet: str) -> bool:
    """Return True iff `facet` is a ProjectTree v2 branch control tag (`br:t:*` / `br:x`)."""
    low = str(facet or "").strip().lower()
    return low in _BRANCH_ABANDONED_TAGS or low.startswith(_BRANCH_CTRL_PREFIXES)


def normalize_branch_run_key(run_id: str) -> str:
    """Compact deterministic run key (<= 12 chars) matching MR-Mem `_utils.normalize_branch_run_key`."""
    clean = str(run_id or "").strip()
    if not clean:
        return ""
    if len(clean) <= 12 and re.fullmatch(r"[A-Za-z0-9_-]+", clean):
        return clean.lower()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:10]


def format_tentative_branch_facet(run_id: str) -> str:
    """Format a compact tentative branch control facet (`br:t:<key>`, `<= 17` chars)."""
    key = normalize_branch_run_key(run_id)
    return f"br:t:{key}" if key else ""


def _normalize_truespan_facets(facets: list[str] | tuple[str, ...] | None) -> list[str]:
    """Preserve up to 2 business facets (`<= 32` chars) plus up to 1 branch control tag (`<= 48` chars)."""
    if not facets:
        return []
    biz: list[str] = []
    ctrl: list[str] = []
    for item in facets:
        s = str(item or "").strip()
        if not s:
            continue
        if is_branch_control_facet(s):
            if len(s) <= 48 and not ctrl:
                ctrl.append(s)
            continue
        if len(s) <= 32 and s not in biz and len(biz) < 2:
            biz.append(s)
    return [*biz, *ctrl]


def _normalize_occurred_at_hint(hint: str | None, *, fallback_text: str = "") -> str | None:
    if hint is not None and str(hint).strip():
        cand = str(hint).strip()
        if _ISO_DATE_OR_DT_RE.match(cand):
            return cand.replace(" ", "T")
        return None
    if fallback_text:
        m = _EXTRACT_ISO_DATE_RE.search(fallback_text)
        if m:
            cand = m.group(1)
            if _ISO_DATE_OR_DT_RE.match(cand):
                return cand
    return None


def _sanitize_truespan_proposal_text(text: str, *, expect_cjk: bool = False) -> str:
    """Produce a Truck-vs-Sports-Car lint-clean SB summary (`<= 340` chars, zero forbidden literals)
    so MR-Mem `:8882` admits via Tier-1 `body_inline_zero_llm` with 0 external LLM calls.
    Verbatim numbers/SHAs/line numbers remain intact in `messages[].content` evidence spans.
    """
    t = " ".join((text or "").split())
    cjk_orig = _cjk_count(t)
    use_zh = expect_cjk or cjk_orig >= 4

    t = _TS_ISO_DT_SCRUB_RE.sub("", t)
    t = _TS_CURRENCY_RE.sub("若干金额" if use_zh else "an amount", t)
    t = _TS_CLOCK_RE.sub("特定时刻" if use_zh else "a timestamp", t)
    t = _TS_PERCENT_RE.sub("一定比例" if use_zh else "a ratio", t)
    t = _TS_CN_DATE_RE.sub("", t)
    t = _TS_EN_DATE_RE.sub("", t)
    t = _TS_YEAR_RE.sub("", t)
    t = _TS_MEASURE_RE.sub("实测开销" if use_zh else "measured duration", t)
    t = _TS_LINENO_RE.sub("对应代码位置" if use_zh else "source location", t)
    t = _TS_SHA_RE.sub("目标提交" if use_zh else "target commit", t)
    t = _TS_VER_RE.sub(lambda m: m.group(1).replace(".", "_"), t)
    t = _TS_DECIMAL_RE.sub("实测指标" if use_zh else "metric value", t)
    t = _TS_BIG_NUM_RE.sub("多位数标识" if use_zh else "numeric id", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" ,;，；、:：-")

    if len(t) > 320:
        cut = t[:319]
        # Avoid slicing mid-alphanumeric token (which could turn a 64-char hash into a 7..40-char SHA)
        if len(t) > 319 and cut and cut[-1].isalnum() and t[319].isalnum():
            ws = max(cut.rfind(" "), cut.rfind("，"), cut.rfind("。"), cut.rfind(";"), cut.rfind("；"))
            if ws >= 120:
                cut = cut[:ws]
        t = cut.rstrip(" ,;，；、:：.-") + "…"

    cjk_now = _cjk_count(t)
    if expect_cjk and cjk_now < 4:
        prefix = "工作台工程记录："
        t = (prefix + t)[:320]
        cjk_now = _cjk_count(t)

    min_len = 14 if cjk_now >= 8 else 18
    if len(t) < min_len:
        prefix = "工作台工程记忆记录：" if (use_zh or cjk_now > 0) else "WorkBench engineering note: "
        t = (prefix + t) if t else (prefix + ("已沉淀记录" if use_zh else "recorded entry"))
        if len(t) < 18:
            t = t + ("（已核验记录）" if (use_zh or cjk_now > 0) else " (verified entry)")
    return t[:340]


def _chunk_truespan_messages(clean: str) -> list[str]:
    """Split long or multi-paragraph summaries into chunks guaranteed to produce `<= 12` spans
    per message under MR-Mem's pre-segmenter (strictly below `max_spans_per_sb=16`).
    """
    cjk = _cjk_count(clean) >= 8
    max_chars = 460 if cjk else 960
    max_paras = 6
    paras = [p.strip() for p in re.split(r"\n\s*\n+", clean) if p.strip()]
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    if len(clean) <= max_chars and len(paras) <= max_paras and len(lines) <= 8:
        return [clean]

    units: list[str] = []
    for para in paras:
        if len(para) <= max_chars and len(para.splitlines()) <= 6:
            units.append(para)
            continue
        p_lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
        if len(p_lines) > 1:
            for ln in p_lines:
                if len(ln) <= max_chars:
                    units.append(ln)
                else:
                    for i in range(0, len(ln), max_chars):
                        units.append(ln[i : i + max_chars].strip())
        else:
            sents = [s.strip() for s in re.split(r"(?<=[。！？；.!?])\s*", para) if s.strip()]
            for s in sents:
                if len(s) <= max_chars:
                    units.append(s)
                else:
                    for i in range(0, len(s), max_chars):
                        units.append(s[i : i + max_chars].strip())

    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for u in units:
        if not u:
            continue
        if buf and (buf_len + 1 + len(u) > max_chars or len(buf) >= max_paras):
            chunks.append("\n".join(buf))
            buf = [u]
            buf_len = len(u)
        else:
            buf.append(u)
            buf_len += (1 if buf_len else 0) + len(u)
    if buf:
        chunks.append("\n".join(buf))
    return chunks or [clean]


def _normalize_sb_ids(ids: list[str] | tuple[str, ...] | None) -> list[str]:
    """Normalize and deduplicate valid TrueSpan global SB identifiers (`N<k>`)."""
    if not ids:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        s = str(raw or "").strip().upper()
        if s and _GLOBAL_SB_ID_RE.match(s) and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _build_truespan_inline_proposal(
    chunks: list[str],
    *,
    facets: list[str] | None = None,
    standing: bool = False,
    occurred_at_hint: str | None = None,
    after_sb_ids: list[str] | tuple[str, ...] | None = None,
    updates_sb_ids: list[str] | tuple[str, ...] | None = None,
    contradicts_sb_ids: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    clean_facets = _normalize_truespan_facets(facets)
    clean_after = _normalize_sb_ids(after_sb_ids)
    clean_updates = _normalize_sb_ids(updates_sb_ids)
    clean_contradicts = _normalize_sb_ids(contradicts_sb_ids)
    items: list[dict[str, Any]] = []
    single = len(chunks) == 1
    for idx, chunk in enumerate(chunks):
        expect_cjk = _cjk_count(chunk) >= 12
        sb_text = _sanitize_truespan_proposal_text(chunk, expect_cjk=expect_cjk)
        occ = _normalize_occurred_at_hint(occurred_at_hint, fallback_text=chunk)
        if idx == 0 and clean_updates:
            item: dict[str, Any] = {
                "action": "updates",
                "target_id": clean_updates[0],
                "updates": list(clean_updates),
                "text": sb_text,
                "standing": bool(standing),
            }
            extra_contradicts = [cid for cid in clean_contradicts if cid not in clean_updates]
            if extra_contradicts:
                item["contradicts"] = extra_contradicts
            extra_after = [
                aid
                for aid in clean_after
                if aid not in clean_updates and aid not in extra_contradicts
            ]
            if extra_after:
                item["after"] = extra_after
        elif idx == 0 and clean_contradicts:
            item = {
                "action": "contradicts",
                "target_id": clean_contradicts[0],
                "contradicts": list(clean_contradicts),
                "text": sb_text,
                "standing": bool(standing),
            }
            extra_after = [aid for aid in clean_after if aid not in clean_contradicts]
            if extra_after:
                item["after"] = extra_after
        else:
            item = {
                "action": "new",
                "text": sb_text,
                "standing": bool(standing),
            }
            if idx == 0 and clean_after:
                item["after"] = list(clean_after)
        if single:
            item["anchors"] = ["user"]
        else:
            item["id"] = f"B{idx + 1}"
            item["message_indices"] = [idx]
            if idx > 0:
                item["after"] = [f"B{idx}"]
        if clean_facets:
            item["facets"] = list(clean_facets)
        if occ is not None:
            item["occurred_at_hint"] = occ
        items.append(item)
    return {"v": 1, "items": items}


def _build_truespan_add_payload(
    *,
    entry_id: str,
    window_sha256: str,
    user_id: str,
    session_id: str,
    clean_summary: str,
    timestamp: str,
    compile_profile: str | None = None,
    source_kind: str | None = None,
    facets: list[str] | tuple[str, ...] | None = None,
    standing: bool = False,
    occurred_at_hint: str | None = None,
    inline_proposal: dict[str, Any] | None = None,
    after_sb_ids: list[str] | tuple[str, ...] | None = None,
    updates_sb_ids: list[str] | tuple[str, ...] | None = None,
    contradicts_sb_ids: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    eff_source_kind = _normalize_truespan_source_kind(source_kind)
    chunks = _chunk_truespan_messages(clean_summary)
    messages = [
        {
            "role": "user",
            "speaker": "WorkBot",
            "content": chunk,
            "timestamp": timestamp,
            "source_kind": eff_source_kind,
        }
        for chunk in chunks
    ]
    proposal = (
        dict(inline_proposal)
        if isinstance(inline_proposal, dict) and inline_proposal
        else _build_truespan_inline_proposal(
            chunks,
            facets=list(facets) if facets else None,
            standing=standing,
            occurred_at_hint=occurred_at_hint,
            after_sb_ids=after_sb_ids,
            updates_sb_ids=updates_sb_ids,
            contradicts_sb_ids=contradicts_sb_ids,
        )
    )
    add_payload: dict[str, Any] = {
        "request_id": entry_id,
        "window_sha256": window_sha256,
        "user_id": user_id,
        "session_id": session_id,
        "source_kind": eff_source_kind,
        "messages": messages,
        "inline_proposal": proposal,
    }
    if compile_profile:
        add_payload["compile_profile"] = compile_profile
    return add_payload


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

    meta: dict[str, Any] = {
        "total_matched_summaries": len(non_standing),
        "total_matched_spans": len(raw_spans),
        "abstained": bool(data.get("abstained", False)),
    }
    if isinstance(data.get("standing_blocks"), list) and data["standing_blocks"]:
        meta["standing_blocks"] = list(data["standing_blocks"])
    if isinstance(data.get("forget_tombstones"), list) and data["forget_tombstones"]:
        meta["forget_tombstones"] = list(data["forget_tombstones"])
    if isinstance(data.get("macro_overview"), dict) and data["macro_overview"]:
        meta["macro_overview"] = dict(data["macro_overview"])
    return items, out_summaries, trimmed_spans, chosen_conflicts, meta


def _to_truespan_add_payload(
    payload: dict[str, Any],
    *,
    entry_id: str,
    user_id: str,
    fallback_now: str,
    compile_profile: str | None = None,
) -> dict[str, Any]:
    """Normalize a stored retry payload into MR-Mem TrueSpan v4.1.1+ POST /v1/memory/add format
    with valid `source_kind` and a compliant `inline_proposal` for zero-LLM admission."""
    if "messages" in payload and "window_sha256" in payload:
        out = dict(payload)
        eff_sk = _normalize_truespan_source_kind(out.get("source_kind"))
        out["source_kind"] = eff_sk
        raw_msgs = out.get("messages") or []
        norm_msgs: list[dict[str, Any]] = []
        for m in raw_msgs:
            if not isinstance(m, dict):
                continue
            mc = dict(m)
            mc["source_kind"] = _normalize_truespan_source_kind(mc.get("source_kind") or eff_sk)
            if not out.get("inline_proposal") and mc.get("role") == "assistant":
                mc["role"] = "user"
            norm_msgs.append(mc)
        if norm_msgs:
            out["messages"] = norm_msgs
        if not out.get("inline_proposal") and norm_msgs:
            chunks = [str(m.get("content") or "").strip() for m in norm_msgs if str(m.get("content") or "").strip()]
            if chunks:
                out["inline_proposal"] = _build_truespan_inline_proposal(chunks)
        if compile_profile is not None and not out.get("compile_profile"):
            out["compile_profile"] = compile_profile
        return out
    base = _to_add_payload(payload, entry_id=entry_id, user_id=user_id, fallback_now=fallback_now)
    clean_text = str((base["messages"][0] if base["messages"] else {}).get("content") or "").strip()
    win_sha = hashlib.sha256(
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
    ).hexdigest()
    return _build_truespan_add_payload(
        entry_id=base["request_id"],
        window_sha256=win_sha,
        user_id=user_id,
        session_id=base["session_id"],
        clean_summary=clean_text,
        timestamp=str(payload.get("occurred_at") or fallback_now),
        compile_profile=compile_profile,
        source_kind=payload.get("source_kind"),
    )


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

    @property
    def configured(self) -> bool:
        return bool(self._url and self._token)

    @property
    def api_mode(self) -> str:
        return self._api_mode

    @staticmethod
    def _latest_task_sb_id_conn(
        conn,
        *,
        workspace_id: str,
        task_id: str,
        memory_user_id: str | None = None,
        artifact_slot: str | None = None,
        note_kind: str | None = None,
    ) -> str | None:
        clauses = ["workspace_id=?", "task_id=?"]
        params: list[Any] = [workspace_id, task_id]
        if memory_user_id:
            clauses.append("memory_user_id=?")
            params.append(memory_user_id)
        if artifact_slot:
            clauses.append("artifact_slot=?")
            params.append(artifact_slot)
        if note_kind:
            clauses.append("note_kind=?")
            params.append(note_kind)
        rows = conn.execute(
            f"""SELECT sb_global_id FROM task_memory_links
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at DESC, seq_in_entry DESC, rowid DESC LIMIT 16""",
            tuple(params),
        ).fetchall()
        for r in rows:
            cand = str(r["sb_global_id"] or "").strip().upper()
            if _GLOBAL_SB_ID_RE.match(cand):
                return cand
        return None

    def latest_task_sb_id(
        self,
        workspace_id: str,
        task_id: str,
        *,
        memory_user_id: str | None = None,
        artifact_slot: str | None = None,
        note_kind: str | None = None,
    ) -> str | None:
        with read_snapshot(self._db) as conn:
            return self._latest_task_sb_id_conn(
                conn,
                workspace_id=workspace_id,
                task_id=task_id,
                memory_user_id=memory_user_id,
                artifact_slot=artifact_slot,
                note_kind=note_kind,
            )

    def list_task_slot_sb_ids(
        self,
        workspace_id: str,
        task_id: str,
        *,
        artifact_slot: str,
        memory_user_id: str | None = None,
        note_kind: str = "deliverable_summary",
        limit: int = 8,
    ) -> list[str]:
        """Return up to `limit` distinct valid `N<k>` SB IDs bound to `(task_id, artifact_slot, note_kind)`
        newest-first, so cross-task merge coalescing can supersede ALL prior slot conclusions together."""
        clean_slot = (artifact_slot or "").strip()
        if not clean_slot:
            return []
        clauses = ["workspace_id=?", "task_id=?", "artifact_slot=?"]
        params: list[Any] = [workspace_id, task_id, clean_slot]
        if memory_user_id:
            clauses.append("memory_user_id=?")
            params.append(memory_user_id)
        if note_kind:
            clauses.append("note_kind=?")
            params.append(note_kind)
        cap = max(1, min(32, int(limit)))
        with read_snapshot(self._db) as conn:
            rows = conn.execute(
                f"""SELECT sb_global_id FROM task_memory_links
                    WHERE {' AND '.join(clauses)}
                    ORDER BY created_at DESC, seq_in_entry DESC, rowid DESC LIMIT ?""",
                (*params, cap * 2),
            ).fetchall()
        out: list[str] = []
        seen: set[str] = set()
        for r in rows:
            cand = str(r["sb_global_id"] or "").strip().upper()
            if _GLOBAL_SB_ID_RE.match(cand) and cand not in seen:
                seen.add(cand)
                out.append(cand)
                if len(out) >= cap:
                    break
        return out

    def list_task_sb_ids(
        self,
        workspace_id: str,
        task_id: str,
        *,
        memory_user_id: str | None = None,
        note_kinds: tuple[str, ...] | list[str] | None = None,
        artifact_slot: str | None = None,
        limit: int = 8,
    ) -> list[str]:
        """Return up to `limit` distinct valid `N<k>` SB IDs bound to `task_id` newest-first."""
        clean_tid = (task_id or "").strip()
        if not clean_tid:
            return []
        clauses = ["workspace_id=?", "task_id=?"]
        params: list[Any] = [workspace_id, clean_tid]
        if memory_user_id:
            clauses.append("memory_user_id=?")
            params.append(memory_user_id)
        if artifact_slot and artifact_slot.strip():
            clauses.append("artifact_slot=?")
            params.append(artifact_slot.strip())
        clean_kinds = [str(k).strip() for k in (note_kinds or ()) if str(k).strip()]
        if clean_kinds:
            clauses.append(f"note_kind IN ({','.join('?' for _ in clean_kinds)})")
            params.extend(clean_kinds)
        cap = max(1, min(32, int(limit)))
        with read_snapshot(self._db) as conn:
            rows = conn.execute(
                f"""SELECT sb_global_id FROM task_memory_links
                    WHERE {' AND '.join(clauses)}
                    ORDER BY created_at DESC, seq_in_entry DESC, rowid DESC LIMIT ?""",
                (*params, cap * 2),
            ).fetchall()
        out: list[str] = []
        seen: set[str] = set()
        for r in rows:
            cand = str(r["sb_global_id"] or "").strip().upper()
            if _GLOBAL_SB_ID_RE.match(cand) and cand not in seen:
                seen.add(cand)
                out.append(cand)
                if len(out) >= cap:
                    break
        return out

    def list_task_memory_links(
        self,
        workspace_id: str,
        task_ids: list[str] | tuple[str, ...],
        *,
        memory_user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clean_ids = [str(t or "").strip() for t in task_ids if str(t or "").strip()]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        params: list[Any] = [workspace_id, *clean_ids, *clean_ids]
        extra = ""
        if memory_user_id:
            extra = " AND memory_user_id=?"
            params.append(memory_user_id)
        with read_snapshot(self._db) as conn:
            rows = conn.execute(
                f"""SELECT id, workspace_id, task_id, origin_task_id, entry_id, memory_user_id,
                           sb_global_id, seq_in_entry, note_kind, artifact_slot, created_at, updated_at
                    FROM task_memory_links
                    WHERE workspace_id=?
                      AND (task_id IN ({placeholders}) OR origin_task_id IN ({placeholders}))
                      {extra}
                    ORDER BY created_at ASC, seq_in_entry ASC, rowid ASC""",
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _record_task_memory_links(
        conn,
        *,
        workspace_id: str,
        task_id: str | None,
        origin_task_id: str | None,
        entry_id: str,
        memory_user_id: str,
        touched_ids: Any,
        note_kind: str,
        artifact_slot: str | None,
        now: str,
    ) -> list[str]:
        clean_tid = (task_id or "").strip()
        if not clean_tid or not isinstance(touched_ids, (list, tuple)):
            return []
        clean_origin = (origin_task_id or clean_tid).strip() or clean_tid
        clean_kind = (note_kind or "agent_note").strip() or "agent_note"
        clean_slot = (artifact_slot or "").strip() or None
        recorded: list[str] = []
        seen: set[str] = set()
        for seq, raw_sb in enumerate(touched_ids):
            sb = str(raw_sb or "").strip()
            if not sb:
                continue
            if _GLOBAL_SB_ID_RE.match(sb):
                sb = sb.upper()
            if sb in seen:
                continue
            seen.add(sb)
            link_id = hashlib.sha256(
                f"{workspace_id}:{memory_user_id}:{sb}".encode("utf-8")
            ).hexdigest()[:24]
            conn.execute(
                """INSERT INTO task_memory_links(
                     id, workspace_id, task_id, origin_task_id, entry_id, memory_user_id,
                     sb_global_id, seq_in_entry, note_kind, artifact_slot, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(workspace_id, memory_user_id, sb_global_id) DO UPDATE SET
                     task_id=excluded.task_id,
                     entry_id=excluded.entry_id,
                     seq_in_entry=excluded.seq_in_entry,
                     note_kind=excluded.note_kind,
                     artifact_slot=COALESCE(excluded.artifact_slot, task_memory_links.artifact_slot),
                     updated_at=excluded.updated_at""",
                (
                    link_id,
                    workspace_id,
                    clean_tid,
                    clean_origin,
                    entry_id,
                    memory_user_id,
                    sb,
                    seq,
                    clean_kind,
                    clean_slot,
                    now,
                    now,
                ),
            )
            recorded.append(sb)
        return recorded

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
                res_ts: dict[str, Any] = {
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
                    "abstained": bool(shape_meta.get("abstained", False)),
                }
                for opt_k in ("standing_blocks", "forget_tombstones", "macro_overview"):
                    if opt_k in shape_meta:
                        res_ts[opt_k] = shape_meta[opt_k]
                return res_ts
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
        facets: list[str] | tuple[str, ...] | None = None,
        standing: bool = False,
        occurred_at_hint: str | None = None,
        inline_proposal: dict[str, Any] | None = None,
        note_kind: str = "agent_note",
        artifact_slot: str | None = None,
        origin_task_id: str | None = None,
        after_sb_ids: list[str] | tuple[str, ...] | None = None,
        updates_sb_ids: list[str] | tuple[str, ...] | None = None,
        contradicts_sb_ids: list[str] | tuple[str, ...] | None = None,
        auto_chain_task: bool = False,
        trusted_internal: bool = False,
    ) -> dict[str, Any]:
        user_id = self._authorize(actor, "memory.write")
        is_untrusted_executor = (actor.source == "executor") and not trusted_internal
        if is_untrusted_executor:
            if inline_proposal or updates_sb_ids or contradicts_sb_ids:
                raise Forbidden(
                    "executors cannot supply inline_proposal, updates_sb_ids, or contradicts_sb_ids"
                )
            source_kind = "tool_log"
            standing = False
            inline_proposal = None
            updates_sb_ids = None
            contradicts_sb_ids = None
            if facets:
                facets = [f for f in facets if not is_branch_control_facet(str(f or ""))]
        clean = (summary or "").strip()
        if not clean or len(clean) > 2000:
            raise InvalidOperation("summary must be 1..2000 characters", field="summary")
        if _SECRET_RE.search(clean) or (inline_proposal and _scan_secrets_in_value(inline_proposal)):
            raise InvalidOperation("refusing to write potential credential/secret into semantic memory", field="summary")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key.strip()) <= 180:
            raise InvalidOperation("idempotency_key is required (1..180 characters)", field="idempotency_key")

        now = self._clock()
        clean_task_id = (task_id or "").strip() or None
        clean_origin_task_id = (origin_task_id or clean_task_id or "").strip() or None
        clean_note_kind = (note_kind or "agent_note").strip() or "agent_note"
        clean_slot = (artifact_slot or "").strip() or None
        ts_user_id_for_write = (
            _resolve_truespan_scope_user_id(actor.workspace_id, session_kind=session_kind)
            if self._api_mode == "truespan_v41"
            else user_id
        )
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
                "SELECT status, payload_sha256, payload_json, memory_user_id, created_at, "
                "task_id, origin_task_id, note_kind, artifact_slot "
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
                if existing["task_id"] and not clean_task_id:
                    clean_task_id = existing["task_id"]
                if existing["origin_task_id"]:
                    clean_origin_task_id = existing["origin_task_id"]
                if existing["note_kind"]:
                    clean_note_kind = existing["note_kind"]
                if existing["artifact_slot"] and not clean_slot:
                    clean_slot = existing["artifact_slot"]
                if self._api_mode == "legacy":
                    add_payload = json.loads(existing["payload_json"])
                elif self._api_mode == "truespan_v41":
                    ts_user_id = ts_user_id_for_write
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
                    ts_user_id = ts_user_id_for_write
                    eff_after = _normalize_sb_ids(after_sb_ids)
                    eff_updates = _normalize_sb_ids(updates_sb_ids)
                    eff_contradicts = _normalize_sb_ids(contradicts_sb_ids)
                    if (
                        auto_chain_task
                        and clean_task_id
                        and not inline_proposal
                        and not eff_after
                        and not eff_updates
                        and not eff_contradicts
                    ):
                        prev_sb = self._latest_task_sb_id_conn(
                            conn,
                            workspace_id=actor.workspace_id,
                            task_id=clean_task_id,
                            memory_user_id=ts_user_id,
                        )
                        if prev_sb:
                            eff_after = [prev_sb]
                    add_payload = _build_truespan_add_payload(
                        entry_id=entry_id,
                        window_sha256=hashlib.sha256(
                            f"{entry_id}:{current_sha}".encode("utf-8")
                        ).hexdigest(),
                        user_id=ts_user_id,
                        session_id=safe_sess,
                        clean_summary=clean,
                        timestamp=now,
                        compile_profile=compile_profile,
                        source_kind=source_kind,
                        facets=facets,
                        standing=standing,
                        occurred_at_hint=occurred_at_hint,
                        inline_proposal=inline_proposal,
                        after_sb_ids=eff_after or None,
                        updates_sb_ids=eff_updates or None,
                        contradicts_sb_ids=eff_contradicts or None,
                    )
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
                if _scan_secrets_in_value(add_payload):
                    raise InvalidOperation(
                        "refusing to write potential credential/secret into semantic memory",
                        field="summary",
                    )
                conn.execute(
                    """INSERT INTO memory_write_retry(
                         id, workspace_id, actor_principal_id, memory_user_id,
                         payload_json, payload_sha256, status, attempts, last_error, created_at, updated_at,
                         task_id, origin_task_id, note_kind, artifact_slot
                       ) VALUES(?,?,?,?,?,?,'pending',0,NULL,?,?,?,?,?,?)""",
                    (
                        entry_id,
                        actor.workspace_id,
                        actor.principal_id,
                        user_id,
                        json.dumps(add_payload, ensure_ascii=False),
                        current_sha,
                        now,
                        now,
                        clean_task_id,
                        clean_origin_task_id,
                        clean_note_kind,
                        clean_slot,
                    ),
                )

        if _scan_secrets_in_value(add_payload):
            raise InvalidOperation(
                "refusing to write potential credential/secret into semantic memory",
                field="summary",
            )
        endpoint = (
            "/upsert"
            if self._api_mode == "legacy"
            else ("/v1/memory/add" if self._api_mode == "truespan_v41" else "/add")
        )
        status, data = self._post(endpoint, add_payload)
        if status == 200 and data.get("success") is not False:
            self._writes_since_sleep += 1
            linked_sbs: list[str] = []
            with write_transaction(self._db) as conn:
                conn.execute(
                    """UPDATE memory_write_retry
                       SET status='sent', attempts=attempts+1, last_error=NULL, updated_at=?
                       WHERE id=?""",
                    (now, entry_id),
                )
                if self._api_mode == "truespan_v41" and clean_task_id:
                    linked_sbs = self._record_task_memory_links(
                        conn,
                        workspace_id=actor.workspace_id,
                        task_id=clean_task_id,
                        origin_task_id=clean_origin_task_id,
                        entry_id=entry_id,
                        memory_user_id=str(add_payload.get("user_id") or ts_user_id_for_write),
                        touched_ids=data.get("touched_ids"),
                        note_kind=clean_note_kind,
                        artifact_slot=clean_slot,
                        now=now,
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
                if linked_sbs:
                    out["linked_sb_ids"] = linked_sbs
                if "admission_path" in data:
                    out["admission_path"] = data.get("admission_path")
                if "compiler_llm_calls" in data:
                    out["compiler_llm_calls"] = int(data.get("compiler_llm_calls") or 0)
                if data.get("fallback_reason") is not None:
                    out["fallback_reason"] = data.get("fallback_reason")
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
                    if self._api_mode == "truespan_v41" and row.get("task_id"):
                        self._record_task_memory_links(
                            conn,
                            workspace_id=row["workspace_id"],
                            task_id=row.get("task_id"),
                            origin_task_id=row.get("origin_task_id") or row.get("task_id"),
                            entry_id=rid,
                            memory_user_id=str(
                                add_payload.get("user_id")
                                or _resolve_truespan_scope_user_id(row["workspace_id"])
                            ),
                            touched_ids=data.get("touched_ids"),
                            note_kind=row.get("note_kind") or "agent_note",
                            artifact_slot=row.get("artifact_slot"),
                            now=now,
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
        workspace_id: str | None = None,
        discover_tree_sops: bool = True,
        discover_inspirations: bool = False,
        inspiration_mode: str = "dream",
    ) -> dict[str, Any]:
        """Trigger `/v1/memory/sleep` consolidation & SOP induction when in `truespan_v41` mode."""
        if self._api_mode != "truespan_v41":
            return {"ok": True, "skipped": True, "reason": "mode_not_truespan_v41"}
        if actor is not None:
            self._authorize(actor, "memory.write")
            uid = _resolve_truespan_scope_user_id(actor.workspace_id, session_kind=session_kind)
        else:
            uid = _resolve_truespan_scope_user_id(
                (workspace_id or "work").strip() or "work",
                session_kind=session_kind or "work",
            )
        payload: dict[str, Any] = {
            "user_id": uid,
            "discover_tree_sops": bool(discover_tree_sops),
        }
        if discover_inspirations:
            payload["discover_inspirations"] = True
            payload["inspiration_mode"] = (inspiration_mode or "dream").strip().lower() or "dream"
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

    def maybe_idle_sleep(
        self,
        *,
        workspace_id: str = "work",
        session_kind: str = "work",
    ) -> dict[str, Any]:
        """Background timer hook: run `/v1/memory/sleep` only when new writes occurred."""
        if self._api_mode != "truespan_v41" or self._writes_since_sleep <= 0:
            return {"ok": True, "skipped": True}
        return self.sleep(
            None,
            workspace_id=workspace_id,
            session_kind=session_kind,
            discover_tree_sops=True,
        )

    def sleep_prepare(
        self,
        actor: ActorContext,
        *,
        session_kind: str | None = "work",
        as_of: str | None = None,
        discover_inspirations: bool = True,
        discover_tree_sops: bool = True,
        max_tasks: int = 1,
    ) -> dict[str, Any]:
        """Pull next agent-curated sleep packet via `/v1/memory/sleep/prepare`."""
        self._authorize(actor, "memory.write")
        if self._api_mode != "truespan_v41":
            return {"ok": True, "skipped": True, "stage": "done", "tasks": []}
        payload: dict[str, Any] = {
            "user_id": _resolve_truespan_scope_user_id(
                actor.workspace_id, session_kind=session_kind
            ),
            "discover_inspirations": bool(discover_inspirations),
            "discover_tree_sops": bool(discover_tree_sops),
            "max_tasks": max(1, min(8, int(max_tasks))),
        }
        if as_of:
            payload["as_of"] = as_of
        status, data = self._post("/v1/memory/sleep/prepare", payload)
        if status == 200:
            return {"ok": True, **data}
        return {
            "ok": False,
            "unavailable": True,
            "status": status,
            "error": data.get("error", status),
        }

    def sleep_commit(
        self,
        actor: ActorContext,
        *,
        job_id: str,
        results: list[dict[str, Any]],
        session_kind: str | None = "work",
    ) -> dict[str, Any]:
        """Commit agent-curated sleep packet decisions via `/v1/memory/sleep/commit`."""
        self._authorize(actor, "memory.write")
        if self._api_mode != "truespan_v41":
            return {"ok": True, "skipped": True}
        payload: dict[str, Any] = {
            "user_id": _resolve_truespan_scope_user_id(
                actor.workspace_id, session_kind=session_kind
            ),
            "job_id": job_id.strip(),
            "results": list(results),
        }
        status, data = self._post("/v1/memory/sleep/commit", payload)
        if status == 200:
            return {"ok": True, **data}
        return {
            "ok": False,
            "unavailable": True,
            "status": status,
            "error": data.get("error", status),
        }

    def export_timeline(
        self,
        actor: ActorContext,
        *,
        sb_ids: list[str] | tuple[str, ...] | None = None,
        tree_id: str | None = None,
        start_ts: str | None = None,
        end_ts: str | None = None,
        as_of: str | None = None,
        session_kind: str | None = "work",
        include_spans: bool = True,
        include_stretches: bool = True,
        include_project_tree: bool = True,
        expand_hops: int = 1,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Direct zero-LLM read-only lookup of exact SB blocks, raw spans, stretches, and project trees
        via MR-Mem `POST /v1/memory/export_timeline` (fail-soft when offline or unsupported)."""
        user_id = self._authorize(actor, "memory.read")
        if self._api_mode != "truespan_v41":
            return {
                "executor_id": actor.principal_id,
                "memory_user_id": user_id,
                "unavailable": True,
                "reason": "mode_not_truespan_v41",
                "blocks": [],
                "spans": [],
                "stretches": [],
                "stretch_links": [],
                "project_trees": [],
            }
        ts_user_id = _resolve_truespan_scope_user_id(
            actor.workspace_id, session_kind=session_kind
        )
        req_body: dict[str, Any] = {
            "user_id": ts_user_id,
            "include_spans": bool(include_spans),
            "include_stretches": bool(include_stretches),
            "include_project_tree": bool(include_project_tree),
            "expand_hops": max(0, min(2, int(expand_hops))),
        }
        clean_sbs = _normalize_sb_ids(sb_ids)
        if clean_sbs:
            req_body["sb_ids"] = clean_sbs
        if tree_id and str(tree_id).strip():
            req_body["tree_id"] = str(tree_id).strip()
        if start_ts and str(start_ts).strip():
            req_body["start_ts"] = str(start_ts).strip()
        if end_ts and str(end_ts).strip():
            req_body["end_ts"] = str(end_ts).strip()
        if as_of and str(as_of).strip():
            req_body["as_of"] = str(as_of).strip()
        status, data = self._post(
            "/v1/memory/export_timeline",
            req_body,
            timeout_seconds=timeout_seconds,
        )
        if status == 200 and isinstance(data, dict):
            return {
                "executor_id": actor.principal_id,
                "memory_user_id": ts_user_id,
                "engine_mode": "truespan_v41",
                "unavailable": False,
                **data,
            }
        return {
            "executor_id": actor.principal_id,
            "memory_user_id": ts_user_id,
            "unavailable": True,
            "status": status,
            "error": data.get("error", status) if isinstance(data, dict) else status,
            "blocks": [],
            "spans": [],
            "stretches": [],
            "stretch_links": [],
            "project_trees": [],
        }

    def _verify_tentative_run_owner(self, actor: ActorContext, run_id: str) -> None:
        """Ensure an executor can only mount tentative drafts belonging to its own principal."""
        clean_rid = str(run_id or "").strip()
        if not clean_rid:
            return
        pid = actor.principal_id
        ws = actor.workspace_id
        with read_snapshot(self._db) as conn:
            wrow = conn.execute(
                "SELECT id, task_id, origin, host_run_ref, deferred_ref "
                "FROM wake_events WHERE workspace_id=? AND id=?",
                (ws, clean_rid),
            ).fetchone()
            if wrow is not None:
                href = str(wrow["host_run_ref"] or "")
                if href.startswith((f"executor:{pid}:", f"review:{pid}:", f"triage:{pid}:")):
                    return
                if wrow["task_id"]:
                    rrow = conn.execute(
                        "SELECT 1 FROM task_responsibilities "
                        "WHERE workspace_id=? AND task_id=? AND current_executor_id=? AND status='active'",
                        (ws, wrow["task_id"], pid),
                    ).fetchone()
                    if rrow is not None:
                        return
                if wrow["origin"] == "workbench.review" and wrow["deferred_ref"]:
                    drow = conn.execute(
                        "SELECT 1 FROM deliverables "
                        "WHERE workspace_id=? AND id=? AND review_executor_id=?",
                        (ws, wrow["deferred_ref"], pid),
                    ).fetchone()
                    if drow is not None:
                        return
                raise Forbidden("include_tentative_run_id does not belong to calling executor")

            trow = conn.execute(
                "SELECT 1 FROM task_responsibilities "
                "WHERE workspace_id=? AND task_id=? AND current_executor_id=? AND status='active'",
                (ws, clean_rid, pid),
            ).fetchone()
            if trow is not None:
                return

            br_tag = format_tentative_branch_facet(clean_rid)
            rows = conn.execute(
                "SELECT payload_json FROM memory_write_retry "
                "WHERE workspace_id=? AND actor_principal_id=? ORDER BY created_at DESC LIMIT 100",
                (ws, pid),
            ).fetchall()
            for row in rows:
                p_txt = str(row["payload_json"] or "")
                if (
                    (br_tag and f'"{br_tag}"' in p_txt)
                    or f'"session_id": "{clean_rid}"' in p_txt
                    or f'"session_id":"{clean_rid}"' in p_txt
                ):
                    return
            raise Forbidden("include_tentative_run_id does not belong to calling executor")

    def tree_mount(
        self,
        actor: ActorContext,
        *,
        scope: str | None = None,
        profile_mode: str = "work",
        stable_key: str | None = None,
        module_hints: list[str] | tuple[str, ...] | None = None,
        query: str = "",
        include_analogies: bool = True,
        include_frontier: bool = True,
        include_tentative_run_id: str | None = None,
        max_contracts: int = 12,
        max_scars: int = 8,
        max_frontier: int = 6,
        as_of: str | None = None,
        session_kind: str | None = "work",
        timeout_seconds: float | None = 2.5,
    ) -> dict[str, Any]:
        """Mount a Prefix-Cache-aligned ProjectTree v2 subtree via MR-Mem `POST /v1/memory/tree`.

        Fail-soft when offline, timed out, or connected to an older MR-Mem server without `/v1/memory/tree`,
        so task claim/dispatch is never blocked.
        """
        user_id = self._authorize(actor, "memory.read")
        clean_profile_mode = (profile_mode or "work").strip().lower() or "work"
        if actor.source == "executor":
            if clean_profile_mode != "work":
                raise Forbidden("executors may only mount memory_tree with profile_mode='work'")
            clean_profile_mode = "work"

        clean_scope = str(scope or "").strip()
        personal_scope_authorized = False
        if clean_scope:
            low_scope = clean_scope.lower()
            ws_low = actor.workspace_id.lower()
            allowed_work_scopes = {"work", f"work:{ws_low}"}
            allowed_personal_scopes = {"personal", f"personal:{ws_low}"}
            if low_scope in allowed_work_scopes:
                pass
            elif low_scope in allowed_personal_scopes:
                if actor.source == "executor":
                    from .audit_query import PERSONAL_TRIAGE_READ, has_grant

                    with read_snapshot(self._db) as conn:
                        if not has_grant(conn, actor, PERSONAL_TRIAGE_READ):
                            raise Forbidden(
                                f"memory_tree scope {clean_scope!r} requires personal_triage_read grant"
                            )
                personal_scope_authorized = True
            else:
                raise Forbidden(
                    f"memory_tree scope {clean_scope!r} is not allowed for workspace {actor.workspace_id!r}"
                )

        clean_tentative_run_id = str(include_tentative_run_id or "").strip()
        if actor.source == "executor" and clean_tentative_run_id:
            self._verify_tentative_run_owner(actor, clean_tentative_run_id)

        empty_base: dict[str, Any] = {
            "executor_id": actor.principal_id,
            "memory_user_id": user_id,
            "unavailable": True,
            "matched": False,
            "tree_id": "",
            "stable_key": (stable_key or "").strip(),
            "root_signature": "",
            "children": [],
            "trunk_contracts": [],
            "repo_guardrails_and_analogies": {
                "repo_sops": [],
                "cross_tree_analogies": [],
            },
            "module_guardrails": {
                "sops": [],
                "scars": [],
            },
            "active_frontier": [],
            "tentative_drafts": [],
            "cache_aligned_blocks": [],
        }
        if self._api_mode != "truespan_v41":
            return {**empty_base, "reason": "mode_not_truespan_v41"}
        eff_session_kind = (
            ("personal" if personal_scope_authorized else "work")
            if actor.source == "executor"
            else (session_kind or "work")
        )
        ts_user_id = _resolve_truespan_scope_user_id(
            actor.workspace_id, session_kind=eff_session_kind
        )
        clean_hints = [str(h).strip() for h in (module_hints or ()) if str(h).strip()][:32]
        req_body: dict[str, Any] = {
            "user_id": ts_user_id,
            "profile_mode": clean_profile_mode,
            "query": str(query or "").strip()[:500],
            "include_analogies": bool(include_analogies),
            "include_frontier": bool(include_frontier),
            "max_contracts": max(0, min(64, int(max_contracts))),
            "max_scars": max(0, min(64, int(max_scars))),
            "max_frontier": max(0, min(64, int(max_frontier))),
        }
        if clean_scope:
            req_body["scope"] = clean_scope
        if stable_key and str(stable_key).strip():
            req_body["stable_key"] = str(stable_key).strip()
        if clean_hints:
            req_body["module_hints"] = clean_hints
        if clean_tentative_run_id:
            req_body["include_tentative_run_id"] = clean_tentative_run_id
        if as_of and str(as_of).strip():
            req_body["as_of"] = str(as_of).strip()

        status, data = self._post(
            "/v1/memory/tree",
            req_body,
            timeout_seconds=timeout_seconds,
        )
        if status == 200 and isinstance(data, dict):
            return {
                "executor_id": actor.principal_id,
                "memory_user_id": ts_user_id,
                "engine_mode": "truespan_v41",
                "unavailable": False,
                **data,
            }
        return {
            **empty_base,
            "memory_user_id": ts_user_id,
            "status": status,
            "error": data.get("error", status) if isinstance(data, dict) else status,
        }
