"""Two-stage deliverable acceptance: policy-driven independent Auto-Reviewer before owner confirmation (ADR-0006).

Rules enforced here:
- Separation of duties: the executor who produced a deliverable cannot review it.
- Policy-driven model routing (defaults from `ReviewPolicy`): default `gemini-4-carbon-medium`;
  if the producing session ran on the same model family (`carbon`), switch to `claude-opus-5-5-high`;
  if the producing model is unknown, fall back to `gemini-4-neon-medium`.
- Configured `auto_review_kinds` (default `code`, `deploy`) auto-dispatch to the registered
  `reviewer` executor; other kinds wait for manual owner trigger.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from .errors import Forbidden, InvalidOperation
from .policy import ReviewPolicy, load_workspace_policy

_DEFAULT_POLICY = ReviewPolicy()

DELIVERABLE_KINDS = ("code", "deploy", "device", "general")
AUTO_REVIEW_KINDS = _DEFAULT_POLICY.auto_review_kinds
REVIEW_VERDICTS = ("passed", "conditional", "failed")
REVIEW_TIERS = ("light", "deep")
CHECK_RESULTS = ("pass", "warn", "fail", "unknown")
ISSUE_SEVERITIES = ("high", "medium", "low")
DEFAULT_REVIEWER_ID = "reviewer"
MAX_REVIEW_ITEMS = 40


def resolve_review_tier(kind: str, risk_tier: str = "standard") -> str:
    """Risk-tiered review selector (Phase 3): low-risk non-deploy work uses `light`,
    while core/standard/high/deploy deliverables require `deep` read-only verification."""
    k = (kind or "general").strip().lower()
    r = (risk_tier or "standard").strip().lower()
    if r == "low" and k != "deploy":
        return "light"
    return "deep"


def normalize_evidence_cmds(raw: Any) -> list[dict[str, str]]:
    """Normalize structured read-only verification command proofs [{cmd, result, excerpt?}]."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 20:
        raise InvalidOperation("evidence_cmds must be a list of at most 20 items", field="evidence_cmds")
    out: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, str):
            cmd = entry.strip()[:240]
            if cmd:
                out.append({"cmd": cmd, "result": "pass", "excerpt": ""})
            continue
        if not isinstance(entry, dict):
            raise InvalidOperation("each evidence_cmd must be {cmd, result, excerpt?}", field="evidence_cmds")
        cmd = str(entry.get("cmd") or "").strip()[:240]
        res = str(entry.get("result") or "pass").strip().lower()
        excerpt = str(entry.get("excerpt") or "").strip()[:400]
        if not cmd:
            raise InvalidOperation("evidence_cmd.cmd is required", field="evidence_cmds")
        if res not in CHECK_RESULTS:
            raise InvalidOperation(f"evidence_cmd.result must be one of {', '.join(CHECK_RESULTS)}", field="evidence_cmds")
        out.append({"cmd": cmd, "result": res, "excerpt": excerpt})
    return out


def has_real_verification_evidence(checks: list[dict[str, str]], evidence_cmds: list[dict[str, str]]) -> bool:
    """True when at least one concrete command proof or evidenced passing check is attached."""
    if any(e.get("cmd") and e.get("result") == "pass" for e in (evidence_cmds or [])):
        return True
    if any(c.get("result") == "pass" and (c.get("evidence") or "").strip() for c in (checks or [])):
        return True
    return False


def count_blocking_issues(issues: list[dict[str, str]], checks: list[dict[str, str]]) -> int:
    """Count blocking defects (severity == 'high' or check result == 'fail')."""
    hi = sum(1 for i in (issues or []) if i.get("severity") == "high")
    fl = sum(1 for c in (checks or []) if c.get("result") == "fail")
    return hi + fl

REVIEW_MODEL_DEFAULT = _DEFAULT_POLICY.default_model
REVIEW_MODEL_WHEN_CARBON = _DEFAULT_POLICY.resolve_fallback_when_same_family()
REVIEW_MODEL_WHEN_UNKNOWN = _DEFAULT_POLICY.fallback_when_unknown


def workspace_review_policy(conn, workspace_id: str) -> ReviewPolicy:
    """Resolve the active `ReviewPolicy` for `workspace_id`."""
    return load_workspace_policy(conn, workspace_id).review_policy


def select_review_model(
    executor_model: str | None,
    policy: ReviewPolicy | None = None,
    *,
    cooling_down_families: Iterable[str] | None = None,
) -> str:
    """Choose the reviewer model from the producing model so the same family never grades itself."""
    pol = policy or _DEFAULT_POLICY
    raw = (executor_model or "").strip().lower()
    if not raw:
        return pol.fallback_when_unknown
    marker = (pol.same_family_marker or "carbon").strip().lower()
    if marker and marker in raw:
        return pol.resolve_fallback_when_same_family(cooling_down_families)
    return pol.default_model


def deliverable_submitter(conn, workspace_id: str, deliverable_id: str, task_id: str | None = None) -> str | None:
    """Who submitted this deliverable (latest deliverable_submitted event across workspace — survives
    task merges — falling back to the current task's active executor)."""
    row = conn.execute(
        """SELECT actor_id FROM task_events
           WHERE workspace_id=? AND kind='deliverable_submitted'
             AND json_extract(after_json, '$.deliverable_id')=?
           ORDER BY recorded_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, deliverable_id)).fetchone()
    if row is not None:
        return row["actor_id"]
    if not task_id:
        return None
    resp = conn.execute(
        """SELECT current_executor_id FROM task_responsibilities
           WHERE workspace_id=? AND task_id=? AND status='active'""",
        (workspace_id, task_id)).fetchone()
    return resp["current_executor_id"] if resp else None


def latest_verdict_or_none(conn, workspace_id: str, deliverable_id: str) -> str:
    """Return the most recent recorded review verdict for `deliverable_id`, or 'none' if unreviewed."""
    row = conn.execute(
        """SELECT verdict FROM deliverable_reviews
           WHERE workspace_id=? AND deliverable_id=?
           ORDER BY deliverable_revision DESC, created_at DESC, rowid DESC LIMIT 1""",
        (workspace_id, deliverable_id)).fetchone()
    return row["verdict"] if row is not None else "none"


def _active_executor_exists(conn, workspace_id: str, principal_id: str) -> bool:
    return conn.execute(
        """SELECT 1 FROM executor_bindings b
           JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id
           JOIN principals p ON p.id=b.principal_id
           WHERE b.workspace_id=? AND b.principal_id=? AND m.active=1 AND m.role='editor'
             AND p.active=1 AND p.kind='agent'""",
        (workspace_id, principal_id)).fetchone() is not None


def pick_reviewer(conn, workspace_id: str, *, exclude_principal: str | None,
                  preferred: str | None = None,
                  priority_candidates: tuple[str, ...] | list[str] | None = None,
                  now: str | None = None) -> str | None:
    """Resolve an active registered executor (or `pool:review`) distinct from `exclude_principal`.

    When `preferred` is given, invalid or self-reviewing choices raise immediately (`pool:review`
    is accepted when at least one eligible registered executor distinct from `exclude_principal`
    exists); when omitted, checks `priority_candidates` (preferring online reviewers first) then
    falls back to `DEFAULT_REVIEWER_ID` if registered and distinct, else None (graceful no-op).
    """
    from .executors import POOL_REVIEW, heartbeats_map, roster

    pref = (preferred or "").strip()
    if pref == POOL_REVIEW:
        eligible = [pid for pid, _ in roster(conn, workspace_id) if pid != exclude_principal]
        if not eligible:
            raise InvalidOperation("还没有注册可用的独立审核 Agent", field="reviewer_id")
        return POOL_REVIEW
    if pref:
        if exclude_principal and pref == exclude_principal:
            raise Forbidden("the executor who produced a deliverable cannot review it")
        if not _active_executor_exists(conn, workspace_id, pref):
            raise InvalidOperation(f"reviewer {pref!r} is not an active registered executor", field="reviewer_id")
        return pref
    if priority_candidates:
        hbs = heartbeats_map(conn, workspace_id, now)
        valid = [
            cand for cand in priority_candidates
            if cand and cand != exclude_principal and _active_executor_exists(conn, workspace_id, cand)
        ]
        for cand in valid:
            if (hbs.get(cand) or {}).get("online"):
                return cand
        if valid:
            return valid[0]
    if exclude_principal != DEFAULT_REVIEWER_ID and _active_executor_exists(conn, workspace_id, DEFAULT_REVIEWER_ID):
        return DEFAULT_REVIEWER_ID
    return None


def normalize_checks(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_REVIEW_ITEMS:
        raise InvalidOperation(f"checks must be a list of at most {MAX_REVIEW_ITEMS} items", field="checks")
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise InvalidOperation("each check must be an object {item, result, evidence?}", field="checks")
        item = str(entry.get("item") or "").strip()[:200]
        result = str(entry.get("result") or "").strip().lower()
        evidence = str(entry.get("evidence") or "").strip()[:400]
        if not item:
            raise InvalidOperation("check.item is required", field="checks")
        if result not in CHECK_RESULTS:
            raise InvalidOperation(f"check.result must be one of {', '.join(CHECK_RESULTS)}", field="checks")
        out.append({"item": item, "result": result, "evidence": evidence})
    return out


def normalize_issues(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_REVIEW_ITEMS:
        raise InvalidOperation(f"issues must be a list of at most {MAX_REVIEW_ITEMS} items", field="issues")
    out: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, str):
            text = entry.strip()[:400]
            if text:
                out.append({"severity": "medium", "title": text, "detail": ""})
            continue
        if not isinstance(entry, dict):
            raise InvalidOperation("each issue must be a string or object {severity, title, detail?}", field="issues")
        sev = str(entry.get("severity") or "medium").strip().lower()
        if sev not in ISSUE_SEVERITIES:
            raise InvalidOperation(f"issue.severity must be one of {', '.join(ISSUE_SEVERITIES)}", field="issues")
        title = str(entry.get("title") or entry.get("summary") or "").strip()[:240]
        detail = str(entry.get("detail") or "").strip()[:500]
        if not title:
            raise InvalidOperation("issue.title is required", field="issues")
        out.append({"severity": sev, "title": title, "detail": detail})
    return out


def count_checks(checks: list[dict[str, str]]) -> dict[str, int]:
    counts = {k: 0 for k in CHECK_RESULTS}
    for c in checks:
        res = c.get("result")
        if res in counts:
            counts[res] += 1
    return counts


def parse_review_row(row) -> dict[str, Any]:
    d = dict(row)
    try:
        checks = json.loads(d.pop("checks_json") or "[]")
    except ValueError:
        checks = []
    try:
        issues = json.loads(d.pop("issues_json") or "[]")
    except ValueError:
        issues = []
    try:
        evidence_cmds = json.loads(d.pop("evidence_cmds_json", "[]") or "[]")
    except ValueError:
        evidence_cmds = []
    d["checks"] = checks if isinstance(checks, list) else []
    d["issues"] = issues if isinstance(issues, list) else []
    d["evidence_cmds"] = evidence_cmds if isinstance(evidence_cmds, list) else []
    d["counts"] = count_checks(d["checks"])
    return d


def latest_reviews_map(conn, workspace_id: str, deliverable_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not deliverable_ids:
        return {}
    marks = ",".join("?" * len(deliverable_ids))
    rows = conn.execute(
        f"""SELECT r.*, p.display_name AS reviewer_name
            FROM deliverable_reviews r
            LEFT JOIN principals p ON p.id=r.reviewer_principal_id
            WHERE r.workspace_id=? AND r.deliverable_id IN ({marks})
            ORDER BY r.deliverable_revision DESC, r.created_at DESC, r.rowid DESC""",
        (workspace_id, *deliverable_ids)).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        did = row["deliverable_id"]
        if did not in out:
            out[did] = parse_review_row(row)
    return out


def _trim_clean(text: str, limit: int) -> str:
    """Trim prose cleanly at sentence/clause boundaries without slicing mid-word."""
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) <= limit:
        return clean
    window = clean[:limit]
    for sep in ("。", "；", "！", "？", "\n", "，", "; "):
        cut = window.rfind(sep)
        if cut >= limit // 2:
            return window[: cut + (1 if sep != "\n" else 0)].rstrip()
    return window.rstrip("，,;；:： ") + "…"


def format_review_notice(
    task_title: str,
    dlv_title: str,
    revision: int,
    reviewer_name: str,
    review: dict[str, Any],
    *,
    deliverable_id: str = "",
    deliverable_summary: str = "",
    artifact_ref: str = "",
    submitter_name: str = "",
    escalated: bool = False,
    rework_count: int = 0,
    max_rework_rounds: int = 2,
    one_click_hint: bool = False,
    previous_reviews: list[dict[str, Any]] | None = None,
) -> str:
    """Format a concise, boss-first delivery card: 做了什么 / 交付了什么 / 需要你检查 (zero emoji, zero metadata clutter)."""
    del reviewer_name, submitter_name, deliverable_id, one_click_hint  # metadata lives in task detail card
    verdict = review["verdict"]
    if verdict == "failed" and escalated:
        tag = f"[返工已达上限 · 待拍板] ({rework_count}/{max_rework_rounds} 次)"
    else:
        tag = {
            "passed": "[合规已过 · 待签收]",
            "conditional": "[待拍板 · 有条件通过]",
            "failed": "[已退回返工]",
        }.get(verdict, "[审核完成]")

    clean_task = " ".join(str(task_title or "").split()).strip()
    clean_dlv = " ".join(str(dlv_title or "").split()).strip()
    header_title = clean_task or clean_dlv or "未命名任务"
    lines = [f"{tag} {header_title} (v{revision})"]

    # 0. 为什么做（优先使用独立审核员提炼的老板人话简报）
    boss_why = _trim_clean(review.get("boss_why") or "", 100)
    boss_what = _trim_clean(review.get("boss_what") or "", 160)
    boss_blocker = _trim_clean(review.get("boss_blocker") or "", 140)
    boss_verify = _trim_clean(review.get("boss_verify") or "", 160)
    if boss_why:
        lines.extend(["", f"为什么做：\n{boss_why}"])

    # 1. 做了什么
    what_done = boss_what or (
        _trim_clean(deliverable_summary, 220) if deliverable_summary else _trim_clean(review.get("summary") or "", 200)
    )
    if what_done:
        lines.extend(["", f"做了什么：\n{what_done}"])

    # 1.5 卡在什么点（没卡则略过）
    if boss_blocker:
        lines.extend(["", f"卡在什么点：\n{boss_blocker}"])

    # 2. 交付了什么
    delivered_parts: list[str] = []
    if clean_dlv and clean_dlv != clean_task and not clean_dlv.startswith(clean_task):
        delivered_parts.append(clean_dlv[:100])
    if artifact_ref:
        delivered_parts.append(str(artifact_ref).strip()[:220])
    if review.get("report_ref"):
        delivered_parts.append(f"审核报告：{str(review['report_ref']).strip()[:160]}")
    if delivered_parts:
        lines.extend(["", "交付了什么：\n" + " | ".join(delivered_parts)])

    # 3. 需要你检查
    sev_map = {"high": "高风险", "medium": "需核对", "low": "提示"}
    check_items: list[str] = []
    seen_titles: set[str] = set()
    if boss_verify:
        check_items.append(f"实测验收：{boss_verify}")
        seen_titles.add(boss_verify)
    for iss in (review.get("issues") or [])[:3]:
        sev = sev_map.get(str(iss.get("severity") or "medium").lower(), "需核对")
        t = _trim_clean(iss.get("title") or "", 90)
        if t and t not in seen_titles:
            seen_titles.add(t)
            check_items.append(f"[{sev}] {t}")
    if len(check_items) < 3 and not boss_verify:
        for chk in (review.get("checks") or []):
            res = str(chk.get("result") or "").lower()
            if res not in ("fail", "warn", "unknown"):
                continue
            item_txt = _trim_clean(chk.get("item") or "", 80)
            if not item_txt or item_txt in seen_titles:
                continue
            seen_titles.add(item_txt)
            prefix = "未通过" if res == "fail" else ("注意" if res == "warn" else "待核")
            check_items.append(f"{prefix}：{item_txt}")
            if len(check_items) >= 3:
                break

    if check_items:
        if len(check_items) == 1 and boss_verify:
            lines.extend(["", f"需要你检查：\n{boss_verify}"])
        else:
            numbered = "\n".join(f"{idx}. {item}" for idx, item in enumerate(check_items, 1))
            lines.extend(["", f"需要你检查：\n{numbered}"])
    elif verdict == "passed":
        lines.extend(["", "需要你检查：\n合规已全项复核通过，无待核风险，确认无异议直接签收即可。"])
    else:
        fallback = _trim_clean(review.get("summary") or "", 180)
        if fallback:
            lines.extend(["", f"需要你检查：\n{fallback}"])

    if escalated and previous_reviews:
        hist = " | ".join(
            f"v{pr.get('deliverable_revision', '?')}:{pr.get('verdict', '')}"
            for pr in previous_reviews[:4]
        )
        lines.extend(["", f"历次审核：{hist}"])

    return "\n".join(lines)
