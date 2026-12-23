"""workbench.status.v1 — a tiny read-only status for a desktop indicator (the LiteMonitor plugin).

Why a separate endpoint: the indicator runs on another computer and only needs a few numbers and one
line of text. It gets its own read-only token (`WORKBENCH_STATUS_TOKEN`), never the Host token (which
can write) or the dashboard password (which can read everything, the Life view included), and it can be
served on its own listener so that only this route is reachable from the network.

"Process monitoring" lands here as Host liveness: the Agent Host polls WorkBench every few seconds, so
the time since its last authenticated call tells whether the Host process is alive. The indicator only
shows it; restarting or routing Agents stays with the Host.
"""
from __future__ import annotations

import time

CONTRACT = "workbench.status.v1"
HOST_OK_SECONDS = 120    # polled within 2 minutes: alive
HOST_LATE_SECONDS = 600  # silent for over 10 minutes: treated as down


def host_state(seen_at: float | None, now: float) -> tuple[int | None, int]:
    """(age in seconds or None, 0 ok / 1 late / 2 down-or-never-seen)."""
    if seen_at is None:
        return None, 2
    age = max(0, int(now - seen_at))
    return age, 0 if age <= HOST_OK_SECONDS else 1 if age <= HOST_LATE_SECONDS else 2


def _short(title: str, width: int) -> str:
    title = " ".join((title or "").split())
    return title[:width] + ("…" if len(title) > width else "")


def _titles(rows, width: int = 10, most: int = 1) -> str:
    """A few task titles for the indicator, never descriptions or notes; '+N' counts the rest."""
    shown = [_short(r.get("title") or "", width) for r in rows[:most]]
    rest = len(rows) - len(shown)
    return " / ".join(shown) + (f" +{rest}" if rest > 0 else "")


def build_status(tasks, actor, *, generated_at: str, host_seen_at: float | None,
                 now: float | None = None, database=None) -> dict:
    overview = tasks.overview(actor=actor, limit=200)
    now_task = overview["focus"].get("NOW")
    counts = {"approvals": len(overview["my_approvals"]), "human_actions": len(overview["my_human_actions"]),
              "overdue": len(overview["overdue"]), "unknown": len(overview["unknown_outcomes"]),
              "waiting": len(overview["waiting"]), "inbox": len(overview["inbox"]),
              "doing": len(overview["doing"])}
    fleet_counts = {
        "active_runs": 0,
        "stalled_runs": 0,
        "online_hosts": 0,
        "total_hosts": 0,
        "busy_agents": 0,
        "conflict_worktrees": 0,
        "orphan_worktrees": 0,
    }
    if database is not None:
        try:
            from .executors import fleet_snapshot
            fs = fleet_snapshot(database, actor.workspace_id, now=generated_at)["summary"]
            fleet_counts["active_runs"] = int(fs.get("active_runs") or 0)
            fleet_counts["stalled_runs"] = int(fs.get("stalled_runs") or 0)
            fleet_counts["online_hosts"] = int(fs.get("hosts_online") or 0)
            fleet_counts["total_hosts"] = int(fs.get("hosts_total") or 0)
            fleet_counts["busy_agents"] = int(fs.get("busy_agents") or 0)
            fleet_counts["conflict_worktrees"] = int(fs.get("conflict_worktrees") or 0)
            fleet_counts["orphan_worktrees"] = int(fs.get("orphan_worktrees") or 0)
        except Exception:  # noqa: BLE001
            pass
    age, host = host_state(host_seen_at, time.time() if now is None else now)
    wt_alerts = fleet_counts["conflict_worktrees"] + fleet_counts["orphan_worktrees"]
    attention = (
        1
        if (
            counts["overdue"]
            or counts["unknown"]
            or counts["approvals"]
            or fleet_counts["stalled_runs"]
            or wt_alerts
        )
        else 0
    )
    title = (now_task or {}).get("title") or ""
    parts = [_short(title, 14) if title else "无焦点"]
    if counts["approvals"]:
        parts.append(f"审批{counts['approvals']}")
    if counts["overdue"]:
        parts.append(f"逾期{counts['overdue']}")
    if counts["human_actions"]:
        parts.append(f"待办{counts['human_actions']}")
    if fleet_counts["stalled_runs"]:
        parts.append(f"卡滞{fleet_counts['stalled_runs']}")
    if wt_alerts:
        parts.append(f"工作树异常{wt_alerts}")
    brief = " · ".join(parts)  # without the Host part: the indicator shows Host on its own row
    if host == 2:
        parts.append("Host离线")
    elif host == 1:
        parts.append("Host迟")
    return {
        "contract": CONTRACT,
        "generated_at": generated_at,
        "now": title,
        **counts,
        **fleet_counts,
            "host_age_seconds": age, "host_state": host, "level": max(host, attention),
            "line": " · ".join(parts), "brief": brief, "attention": attention,
            # Titles only: what is being worked on and what comes next for the owner.
            "doing_line": _titles(overview["doing"]) or "无",
            "todo_line": _titles(overview["next_for_owner"]) or "无"}
