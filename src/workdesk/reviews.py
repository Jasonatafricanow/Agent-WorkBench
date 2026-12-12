"""Two-stage deliverable acceptance: independent Agent review before owner confirmation.

Rules enforced here:
- Separation of duties: the executor who produced a deliverable cannot review it.
- Model routing: default `gemini-4-carbon-medium`; if the producing session ran on carbon,
  switch to `claude-opus-5-5-high`; if the producing model is unknown, default to
  `gemini-4-neon-medium`.
- Code/deploy deliverables auto-dispatch to the configured `reviewer` executor when registered;
  device/general deliverables wait for the owner to trigger review manually if wanted.
"""
from __future__ import annotations

import json
from typing import Any

from .errors import Forbidden, InvalidOperation

DELIVERABLE_KINDS = ("code", "deploy", "device", "general")
AUTO_REVIEW_KINDS = frozenset({"code", "deploy"})
REVIEW_VERDICTS = ("passed", "conditional", "failed")
CHECK_RESULTS = ("pass", "warn", "fail", "unknown")
ISSUE_SEVERITIES = ("high", "medium", "low")
DEFAULT_REVIEWER_ID = "reviewer"
MAX_REVIEW_ITEMS = 40

REVIEW_MODEL_DEFAULT = "gemini-4-carbon-medium"
REVIEW_MODEL_WHEN_CARBON = "claude-opus-5-5-high"
REVIEW_MODEL_WHEN_UNKNOWN = "gemini-4-neon-medium"


def select_review_model(executor_model: str | None) -> str:
    """Choose the reviewer model from the producing model so the same model does not grade itself."""
    raw = (executor_model or "").strip().lower()
    if not raw:
        return REVIEW_MODEL_WHEN_UNKNOWN
    if "carbon" in raw:
        return REVIEW_MODEL_WHEN_CARBON
    return REVIEW_MODEL_DEFAULT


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
                  preferred: str | None = None) -> str | None:
    """Resolve an active registered executor distinct from `exclude_principal`.
    When `preferred` is given, invalid or self-reviewing choices raise immediately; when omitted,
    returns DEFAULT_REVIEWER_ID if registered and distinct, else None (graceful no-op)."""
    pref = (preferred or "").strip()
    if pref:
        if exclude_principal and pref == exclude_principal:
            raise Forbidden("the executor who produced a deliverable cannot review it")
        if not _active_executor_exists(conn, workspace_id, pref):
            raise InvalidOperation(f"reviewer {pref!r} is not an active registered executor", field="reviewer_id")
        return pref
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
    d["checks"] = checks if isinstance(checks, list) else []
    d["issues"] = issues if isinstance(issues, list) else []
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


def format_review_notice(task_title: str, dlv_title: str, revision: int, reviewer_name: str,
                         review: dict[str, Any]) -> str:
    verdict = review["verdict"]
    head = {
        "passed": "✅ 审核通过（待你确认验收）",
        "conditional": "🟡 有条件通过（待你确认验收）",
        "failed": "❌ 审核未通过（已自动退回返工）",
    }.get(verdict, "🔍 审核完成")
    c = review.get("counts") or {}
    model = f" · {review['reviewer_model']}" if review.get("reviewer_model") else ""
    lines = [
        f"{head}：{dlv_title} (v{revision})",
        f"任务：{task_title}",
        f"审核：{reviewer_name}{model}",
        f"核验：✅ {c.get('pass', 0)} / ⚠️ {c.get('warn', 0)} / ❌ {c.get('fail', 0)} / ❓ {c.get('unknown', 0)}",
        f"结论：{review['summary'][:240]}",
    ]
    issues = review.get("issues") or []
    if issues:
        top = "；".join(f"[{i.get('severity', 'medium')}] {i.get('title', '')[:60]}" for i in issues[:3])
        lines.append(f"问题（共 {len(issues)} 条）：{top}")
    if review.get("report_ref"):
        lines.append(f"报告：{review['report_ref'][:200]}")
    return "\n".join(lines)
