"""Owner Agent Command Center: live telemetry, SVG execution charts, error diagnostics, run history, and device enrollment."""
from __future__ import annotations

import json
import math
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from itertools import groupby
from pathlib import Path
from urllib.parse import urlencode
from zipfile import ZIP_DEFLATED, ZipFile

from .dashboard import _age, _clean_display_name, _ctx, _local, _sheet_page, _spine_totals, _today, e
from .devices import NAMES, inventory, legacy_clients
from .executors import fleet_snapshot, heartbeats_map, roster
from .owner_ui import _post
from .panel_base import url_for
from .storage import connect
from .views import parse_progress

_WAKE_KIND_LABELS = {
    "user_message": "收到消息",
    "responsibility_changed": "任务派单",
    "human_action_completed": "答复续跑",
    "agent_handoff": "Agent 交接",
    "approval_decided": "审批续跑",
    "timer_fired": "定时触发",
    "external_change": "外部监控",
    "delegation_review_due": "委托复核",
}

_WAKE_STATUS_META = {
    "completed": ("ok", "已完成", "var(--pb-ok)"),
    "deferred": ("warn", "已延后/待人工", "var(--pb-warn)"),
    "leased": ("do", "执行中/已租用", "var(--pb-accent)"),
    "pending": ("", "排队待认领", "var(--pb-muted)"),
    "failed": ("bad", "执行失败", "var(--pb-bad)"),
    "unknown": ("bad", "状态未知", "var(--pb-bad)"),
}


def client_kit():
    root = Path(__file__).resolve().parents[2] / "host" / "coding-progress"
    files = ("device.py", "device_store.py", "bridge.py", "sources.py", "worktree.py", "agent_mcp.py", "wake_runner.py", "install_clients.py",
             "install_schedule.ps1", "check_clients.py", "README.md")
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(root / name, arcname=name)
    return out.getvalue()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _fmt_duration(start_ts: str | None, end_ts: str | None) -> str:
    s, t = _parse_iso(start_ts), _parse_iso(end_ts)
    if not s or not t or t < s:
        return "—"
    sec = int((t - s).total_seconds())
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def _infer_executor(row: dict, known_pids: set[str]) -> str:
    ref = str(row.get("host_run_ref") or "")
    if ref.startswith("executor:"):
        parts = ref.split(":")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    assignee = str(row.get("assignee_id") or "")
    if assignee and assignee in known_pids:
        return assignee
    for pid in known_pids:
        if pid and pid in ref:
            return pid
    return assignee or "unknown"


def _classify_error_cause(text: str, status: str) -> str:
    low = (text or "").lower()
    if "超时" in text or "timeout" in low or "timed out" in low:
        return "超时未结单"
    if "权限" in text or "permission" in low or "unauthorized" in low or "forbidden" in low:
        return "权限/环境受限"
    if "租约" in text or status == "leased":
        return "租约滞留"
    if "尚未结单" in text or "没有结单" in text or "未结单" in text:
        return "运行结束未结单"
    if "exit=" in low and "exit=0" not in low or "退出码" in text or "exception" in low or "traceback" in low:
        return "异常退出"
    if status == "failed":
        return "执行失败"
    return "其他异常"


_LIVE_STATE_META = {
    "working": ("do", "执行中"),
    "subproc": ("ok", "子命令运行中"),
    "waiting_human": ("warn", "待主人确认"),
    "wrap_up": ("warn", "优雅收尾中"),
    "stalled": ("bad", "异常/卡滞"),
}

_FRESHNESS_LABELS = {
    "fresh": ("fresh", "实时在线"),
    "delayed": ("delayed", "心跳延迟"),
    "offline": ("off", "离线"),
}


def _fmt_seconds_brief(sec: int | None) -> str:
    if sec is None:
        return "—"
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def _hb_badge(hb: dict | None, now: str, tz) -> str:
    if not hb:
        return "<span class='dot off'></span><span class=meta>未上报心跳</span>"
    freshness = hb.get("freshness") or ("fresh" if hb.get("online") else "offline")
    if hb.get("online"):
        age = _age(hb.get("last_seen_at"), now)
        dot_cls = "delayed" if freshness == "delayed" else ("busy" if hb.get("runner_status") == "busy" else "fresh")
        max_c = int(hb.get("max_concurrent_runs") or 1)
        slots_html = f" <span class=wd-chip>{int(hb.get('active_slots') or 0)}/{max_c}槽</span>" if max_c > 1 else ""
        if hb.get("runner_status") == "busy":
            tlink = f" · <a href='{e(url_for('/task/' + hb['active_task_id']))}'>执行中</a>" if hb.get("active_task_id") else " · 执行中"
            label = "忙碌(延迟)" if freshness == "delayed" else "忙碌"
            return f"<span class='dot {dot_cls}'></span><b>{label}</b>{tlink}{slots_html}<span class=meta>（{e(age)}前）</span>"
        label = "在线(延迟)" if freshness == "delayed" else "在线"
        return f"<span class='dot {dot_cls}'></span><b>{label}</b>{slots_html} <span class=meta>（{e(age)}前）</span>"
    seen = _local(hb.get("last_seen_at"), tz)
    return f"<span class='dot off'></span><span class=meta>离线 · 上次 {e(seen)}</span>"


def _render_fleet_strip(fleet: dict) -> str:
    hosts = fleet.get("hosts") or []
    if not hosts:
        return ""
    cards = []
    for h in hosts:
        fr = h.get("freshness") or "offline"
        dot_cls, fr_lbl = _FRESHNESS_LABELS.get(fr, ("off", "离线"))
        age_str = f"{_fmt_seconds_brief(h.get('heartbeat_age_seconds'))}前" if h.get("heartbeat_age_seconds") is not None else "未上报"
        wake_chip = "<span class='wd-chip ok'>⚡ 自动唤醒</span>" if h.get("wake_enabled") else "<span class=wd-chip>手动</span>"
        agent_chips = []
        for ag in (h.get("agents") or []):
            ag_fr = ag.get("freshness") or "offline"
            ag_cls = "do" if ag.get("runner_status") == "busy" else ("ok" if ag_fr == "fresh" else ("warn" if ag_fr == "delayed" else ""))
            ag_lbl = f"{ag.get('client') or ag.get('executor_id')}"
            if ag.get("active_run_count"):
                ag_lbl += f" · {ag['active_run_count']}跑"
            agent_chips.append(f"<span class='wd-chip {ag_cls}'>{e(ag_lbl)}</span>")
        repo_names = [r["name"] for r in (h.get("repos") or [])[:5] if r.get("name")]
        repo_txt = ("仓库：" + "、".join(repo_names) + (f" +{len(h['repos']) - 5}" if len(h.get("repos") or []) > 5 else "")) if repo_names else "未上报本地仓库"
        cards.append(
            f"<div class='fleet-host {e(fr)}'>"
            f"<div class=fleet-host-top><span><span class='dot {dot_cls}'></span>{e(h['label'])}</span>{wake_chip}</div>"
            f"<div class=fleet-host-meta><span>{e(fr_lbl)} ({e(age_str)})</span>"
            f"<span>槽位 {int(h.get('active_slots') or 0)}/{int(h.get('max_slots') or 1)}</span>"
            f"<span>活跃 Run {int(h.get('active_runs') or 0)}</span></div>"
            f"<div class=fleet-host-agents>{''.join(agent_chips)}</div>"
            f"<div class=meta style='font-size:11.5px'>{e(repo_txt)}</div>"
            f"</div>"
        )
    return f"<div id=wb-live-fleet class=fleet-strip>{''.join(cards)}</div>"


def _render_live_run_card(run: dict, csrf: str, exec_name_map: dict[str, str]) -> str:
    lstate = run.get("live_state") or "working"
    st_cls, st_lbl = _LIVE_STATE_META.get(lstate, ("do", lstate))
    aid = run["assignment_id"]
    tid = run.get("task_id") or ""
    tlink = f"<a class=run-title href='{e(url_for('/task/' + tid))}'>{e(run.get('task_title') or tid)}</a>" if tid else f"<span class=run-title>{e(run.get('task_title') or aid)}</span>"
    ag_lbl = exec_name_map.get(run.get("executor_id") or "", run.get("display_name") or run.get("executor_id") or "")
    host_lbl = run.get("host_id") or ""
    host_chip = f"<span class=wd-chip>{e(host_lbl)}</span>" if host_lbl else ""
    pid = run.get("worker_pid")
    pid_alive = run.get("pid_alive", True)
    if pid:
        pid_chip = f"<span class='wd-chip {'ok' if pid_alive else 'bad'}'>PID {int(pid)}{' · 存活' if pid_alive else ' · 失联'}</span>"
    elif not pid_alive:
        pid_chip = "<span class='wd-chip bad'>PID 失联</span>"
    else:
        pid_chip = ""
    subproc_chip = (
        f"<span class='wd-chip ok'>⚙ {e(run['child_cmdline'][:48])}</span>"
        if run.get("subproc_active") and run.get("child_cmdline")
        else ("<span class='wd-chip ok'>⚙ 子命令执行中</span>" if run.get("subproc_active") else "")
    )
    branch_chip = ""
    if run.get("branch_name") or run.get("diff_summary"):
        btxt = run.get("branch_name") or ""
        dtxt = run.get("diff_summary") or (f"{run['dirty_count']} dirty" if run.get("dirty_count") else "")
        lbl = f"⎇ {btxt}{(' · ' + dtxt) if dtxt else ''}".strip()
        branch_chip = f"<span class=wd-chip>{e(lbl)}</span>"

    tel = run.get("run_telemetry") if isinstance(run.get("run_telemetry"), dict) else {}
    elapsed_s = _fmt_seconds_brief(tel.get("elapsed_seconds"))
    idle_s = _fmt_seconds_brief(tel.get("idle_seconds"))
    hb_age = _fmt_seconds_brief(run.get("heartbeat_age_seconds"))
    steps_n = int(tel.get("step_count") or 0)
    ctx_pct = tel.get("context_percent")
    ctx_html = ""
    if isinstance(ctx_pct, (int, float)):
        bar_cls = "bad" if ctx_pct >= 90 else ("warn" if ctx_pct >= 75 else "")
        ctx_html = (
            f"<span class=run-ctx>ctx {ctx_pct:.0f}%"
            f"<span class='run-ctx-bar {bar_cls}'><i style='width:{min(100, max(0, int(round(ctx_pct))))}%'></i></span></span>"
        )

    pending_ctrl = run.get("pending_control")
    if isinstance(pending_ctrl, dict):
        ctrl_html = f"<div class=run-actions><span class='wd-chip warn'>已下发 {e(pending_ctrl.get('action') or '')}，等待生效</span></div>"
    else:
        wrap_btn = _post(
            csrf, "/devices", "<button type=submit>优雅收尾</button>",
            action="run_control", assignment_id=aid, control_action="wrap_up",
        )
        kill_btn = (
            "<details class=inline-confirm><summary>强杀</summary>"
            + _post(csrf, "/devices", "<button type=submit class=danger>确认强杀</button>",
                    action="run_control", assignment_id=aid, control_action="kill")
            + "</details>"
        )
        ctrl_html = f"<div class=run-actions>{wrap_btn}{kill_btn}</div>"

    focus_parts = []
    if tel.get("focus"):
        focus_parts.append(f"焦点：{e(tel['focus'])}")
    if tel.get("last_action"):
        focus_parts.append(f"最近动作：<code>{e(tel['last_action'][:120])}</code>")
    if tel.get("recent_steps"):
        focus_parts.append(f"<span class=meta>轨迹：{e(tel['recent_steps'][:180])}</span>")
    if run.get("signals"):
        focus_parts.append(f"<span class='wd-chip bad'>信号：{e(', '.join(run['signals']))}</span>")
    focus_html = f"<div class=run-focus>{' · '.join(focus_parts)}</div>" if focus_parts else ""

    tail_txt = str(run.get("live_tail") or "").strip()
    tail_html = (
        f"<details class='ag-fold wb-tail-fold'><summary>查看实时输出片段（已脱敏）</summary>"
        f"<pre class=run-tail>{e(tail_txt)}</pre></details>"
        if tail_txt else ""
    )

    return (
        f"<div class='run-card state-{e(lstate)}'>"
        f"<div class=run-head>"
        f"<span class='wd-chip {st_cls}'>{e(st_lbl)}</span>"
        f"{tlink}{host_chip}<span class=wd-chip>{e(ag_lbl)}</span>{pid_chip}{subproc_chip}{branch_chip}{ctrl_html}"
        f"</div>"
        f"<div class=run-meta>"
        f"<span>耗时 {e(elapsed_s)}</span><span>静默 {e(idle_s)}</span><span>步数 {steps_n}</span>"
        f"<span>心跳 {e(hb_age)}前 ({e(run.get('freshness') or 'offline')})</span>{ctx_html}"
        f"</div>"
        f"{focus_html}{tail_html}"
        f"</div>"
    )


def _render_live_runs_section(fleet: dict, csrf: str, exec_name_map: dict[str, str], tz) -> str:
    runs = fleet.get("active_runs") or []
    gen_local = _local(fleet.get("generated_at"), tz, "%H:%M:%S")
    cards_html = (
        "".join(_render_live_run_card(r, csrf, exec_name_map) for r in runs)
        if runs else "<p class=empty style='margin:0'>当前没有正在执行的活跃 Run，各机空闲待命中。</p>"
    )
    return (
        f"<section class='viz-card ag-sec'>"
        f"<div class=viz-head>"
        f"<h2>实时进程与活跃 Run 看板</h2>"
        f"<div class=live-toolbar>"
        f"<span id=wb-live-ts>刷新于 {e(gen_local)}</span>"
        f"<button type=button id=wb-live-toggle>实时刷新: 开</button>"
        f"</div></div>"
        f"<div id=wb-live-runs class=live-board>{cards_html}</div>"
        f"</section>"
    )


_WORKTREE_STATE_META = {
    "active": ("do", "开发中"),
    "awaiting_review": ("ok", "待验收合并"),
    "merge_requested": ("warn", "合并排队中"),
    "merged": ("ok", "已合并"),
    "prune_requested": ("warn", "清理排队中"),
    "pruned": ("", "已清理"),
    "orphan_unknown": ("bad", "失联孤儿"),
    "conflict": ("bad", "冲突停机"),
}


def _render_worktrees_section(fleet: dict, csrf: str, exec_name_map: dict[str, str]) -> str:
    wts = fleet.get("worktrees") or []
    if not wts:
        body_html = "<p class=empty style='margin:0'>当前没有活跃或待合并的任务 Worktree。</p>"
    else:
        exec_opts = "".join(
            f"<option value='{e(pid)}'>{e(lbl)}</option>"
            for pid, lbl in sorted(exec_name_map.items(), key=lambda kv: kv[1])
        )
        cards: list[str] = []
        for wt in wts:
            st = wt.get("state") or "active"
            cls, lbl = _WORKTREE_STATE_META.get(st, ("", st))
            tid = wt["task_id"]
            hid = wt["host_id"]
            tlink = f"<a class=run-title href='{e(url_for('/task/' + tid))}'>{e(wt.get('task_title') or tid)}</a>"
            pushed_chip = "<span class='wd-chip ok'>已推远端</span>" if wt.get("remote_pushed_sha") else "<span class=wd-chip>仅本地分支</span>"
            dirty_n = int(wt.get("dirty_count") or 0)
            dirty_chip = f"<span class='wd-chip warn'>{dirty_n} 处未提交</span>" if dirty_n else "<span class='wd-chip ok'>工作树干净</span>"
            diff_sum = wt.get("diff_summary") or ""
            diff_chip = f"<span class=wd-chip>{e(diff_sum)}</span>" if diff_sum else ""

            actions: list[str] = []
            if st in ("awaiting_review", "active"):
                actions.append(
                    _post(csrf, "/devices", "<button type=submit class=primary>签收并合并</button>",
                          action="worktree_action", task_id=tid, host_id=hid, wt_action="accept_and_merge", merge_mode="merge_ff")
                )
                actions.append(
                    _post(csrf, "/devices", "<button type=submit>Squash 合并</button>",
                          action="worktree_action", task_id=tid, host_id=hid, wt_action="merge_squash")
                )
            elif st == "merged":
                actions.append(
                    _post(csrf, "/devices", "<button type=submit>立即清理</button>",
                          action="worktree_action", task_id=tid, host_id=hid, wt_action="prune")
                )
            elif st in ("orphan_unknown", "conflict") and exec_opts:
                actions.append(
                    "<details class=inline-confirm><summary>切换设备续跑</summary>"
                    + _post(
                        csrf, "/devices",
                        f"<select name=target_executor_id>{exec_opts}</select><button type=submit class=primary>重派</button>",
                        action="worktree_action", task_id=tid, host_id=hid, wt_action="switch_host",
                    )
                    + "</details>"
                )
            if st not in ("prune_requested", "pruned"):
                actions.append(
                    "<details class=inline-confirm><summary>丢弃工作树</summary>"
                    + _post(csrf, "/devices", "<button type=submit class=danger>确认丢弃</button>",
                            action="worktree_action", task_id=tid, host_id=hid, wt_action="discard")
                    + "</details>"
                )
            act_html = f"<div class=run-actions>{''.join(actions)}</div>" if actions else ""

            err_html = f"<div class=run-focus><span class='wd-chip bad'>{e(wt['last_error'])}</span></div>" if wt.get("last_error") else ""
            dstat = wt.get("diff_stat") if isinstance(wt.get("diff_stat"), dict) else {}
            stat_txt = str(dstat.get("stat_text") or "").strip()
            files_list = dstat.get("files") if isinstance(dstat.get("files"), list) else []
            drawer_body = stat_txt or ("\n".join(str(f) for f in files_list))
            drawer_html = (
                f"<details class='ag-fold wb-tail-fold'><summary>Diff 摘要抽屉{(' · ' + e(diff_sum)) if diff_sum else ''}</summary>"
                f"<pre class=run-tail>{e(drawer_body)}</pre></details>"
                if drawer_body else ""
            )
            card_cls = "state-stalled" if st in ("orphan_unknown", "conflict") else ("state-subproc" if st in ("awaiting_review", "merged") else "state-working")
            cards.append(
                f"<div class='run-card {card_cls}'>"
                f"<div class=run-head>"
                f"<span class='wd-chip {cls}'>{e(lbl)}</span>{tlink}"
                f"<span class=wd-chip>{e(hid)}</span><span class=wd-chip>{e(wt['repo_key'])}</span>"
                f"<span class=wd-chip>⎇ {e(wt['branch_name'])}</span>{pushed_chip}{dirty_chip}{diff_chip}{act_html}"
                f"</div>{err_html}{drawer_html}</div>"
            )
        body_html = "".join(cards)
    return (
        "<section class='viz-card ag-sec'>"
        "<div class=viz-head><h2>任务 Worktree 隔离与合并看板</h2>"
        f"<span class=viz-sub>共 {len(wts)} 个隔离工作树</span></div>"
        f"<div id=wb-live-worktrees class=live-board>{body_html}</div>"
        "</section>"
    )


def _wake_badge(hb: dict | None) -> str:
    if not hb:
        return "<span class=wd-chip>未知</span>"
    if hb.get("wake_enabled"):
        return "<span class='wd-chip ok'>⚡ 自动唤醒已开</span>"
    return "<span class=wd-chip>仅手动接单</span>"


def _recent_run_html(hb: dict | None, tz) -> str:
    run = (hb or {}).get("capabilities", {}).get("recent_run")
    if not isinstance(run, dict):
        return ""
    st = run.get("status") or ""
    when = _local(run.get("finished_at") or run.get("started_at"), tz)
    summary = (run.get("summary") or "")[:90]
    tlink = f"<a href='{e(url_for('/task/' + run['task_id']))}'>任务</a> · " if run.get("task_id") else ""
    return f"<div class=meta>最近 Run：{tlink}{e(st)} · {e(when)}{(' · ' + e(summary)) if summary else ''}</div>"


def _repos_html(repos: list[dict]) -> str:
    if not repos:
        return ""
    pills = []
    for r in repos[:24]:
        name = r.get("name") or ""
        br = r.get("branch") or ""
        dirty = bool(r.get("dirty"))
        cls = "repo-pill dirty" if dirty else "repo-pill"
        label = f"{name}{(' · ' + br) if br else ''}{'*' if dirty else ''}"
        pills.append(f"<span class='{cls}'>{e(label)}</span>")
    return f"<div class=meta style='margin-top:8px'>本机已感知 Git 仓库（{len(repos)}）：</div><div class=repo-pills>{''.join(pills)}</div>"


def _svg_sparkbar(counts: list[int], errs: list[int]) -> str:
    """7-day mini SVG activity sparkbar for one agent."""
    n = len(counts)
    mx = max(max(counts, default=0), 1)
    w, h = 64, 18
    bw = 6
    gap = 3
    bars = []
    for i, c in enumerate(counts):
        x = i * (bw + gap)
        bh = max(2, int(round((c / mx) * (h - 2)))) if c else 2
        y = h - bh
        fill = "var(--pb-bad)" if (i < len(errs) and errs[i] > 0) else ("var(--pb-accent)" if c else "var(--pb-line)")
        bars.append(f"<rect x='{x}' y='{y}' width='{bw}' height='{bh}' rx='1.5' fill='{fill}'><title>近第{n - i}天：{c} 次（异常 {errs[i]}）</title></rect>")
    return f"<svg class=ag-spark width='{w}' height='{h}' viewBox='0 0 {w} {h}' aria-hidden=true>{''.join(bars)}</svg>"


def _svg_daily_stacked_bars(day_keys: list[str], day_buckets: dict[str, dict[str, int]]) -> str:
    """Zero-JS responsive stacked bar chart of daily Agent runs (ok / warn / bad)."""
    w, h = 520, 176
    pad_l, pad_r, pad_t, pad_b = 30, 10, 14, 28
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    n = max(len(day_keys), 1)
    totals = [sum(day_buckets[d].values()) for d in day_keys]
    ymax = max(max(totals, default=0), 4)
    # Round ymax nicely
    step = max(1, math.ceil(ymax / 4))
    ymax = step * 4

    parts = []
    # Horizontal gridlines & Y labels
    for i in range(5):
        val = i * step
        y = pad_t + plot_h - (val / ymax) * plot_h
        parts.append(f"<line x1='{pad_l}' y1='{y:.1f}' x2='{w - pad_r}' y2='{y:.1f}' stroke='var(--pb-line)' stroke-dasharray='2 2'/>")
        parts.append(f"<text x='{pad_l - 6}' y='{y + 3.5:.1f}' text-anchor='end' font-size='10' fill='var(--pb-muted)' font-family='var(--pb-mono)'>{val}</text>")

    slot = plot_w / n
    bar_w = max(6.0, min(22.0, slot * 0.62))
    label_every = 1 if n <= 10 else (2 if n <= 18 else 4)

    for idx, d in enumerate(day_keys):
        b = day_buckets[d]
        ok_n, warn_n, bad_n = b["ok"], b["warn"], b["bad"]
        tot = ok_n + warn_n + bad_n
        cx = pad_l + idx * slot + slot / 2
        x = cx - bar_w / 2
        y_cur = pad_t + plot_h
        for cnt, color in ((ok_n, "var(--pb-ok)"), (warn_n, "var(--pb-warn)"), (bad_n, "var(--pb-bad)")):
            if cnt <= 0:
                continue
            bh = (cnt / ymax) * plot_h
            y_cur -= bh
            parts.append(
                f"<rect x='{x:.1f}' y='{y_cur:.1f}' width='{bar_w:.1f}' height='{max(bh, 1.5):.1f}' rx='1.5' fill='{color}'>"
                f"<title>{e(d)}：共 {tot} 次（成功 {ok_n} · 延后/执行 {warn_n} · 失败/异常 {bad_n}）</title></rect>"
            )
        if tot == 0:
            parts.append(f"<rect x='{x:.1f}' y='{pad_t + plot_h - 1.5:.1f}' width='{bar_w:.1f}' height='1.5' fill='var(--pb-line)'><title>{e(d)}：0 次</title></rect>")
        if idx % label_every == 0 or idx == n - 1:
            parts.append(f"<text x='{cx:.1f}' y='{h - 8}' text-anchor='middle' font-size='10' fill='var(--pb-muted)' font-family='var(--pb-mono)'>{e(d[5:])}</text>")

    return f"<svg class=viz-svg viewBox='0 0 {w} {h}' role='img' aria-label='每日执行趋势柱状图'>{''.join(parts)}</svg>"


def _svg_status_donut(slices: list[tuple[str, int, str]], total: int, rate_text: str) -> str:
    """Zero-JS responsive donut chart with center success-rate KPI."""
    size = 128
    r = 46.0
    cx = cy = size / 2
    circ = 2 * math.pi * r
    parts = [f"<circle cx='{cx}' cy='{cy}' r='{r}' fill='none' stroke='var(--pb-surface-alt)' stroke-width='14'/>"]
    if total > 0:
        offset = 0.0
        for label, cnt, color in slices:
            if cnt <= 0:
                continue
            seg = (cnt / total) * circ
            parts.append(
                f"<circle cx='{cx}' cy='{cy}' r='{r}' fill='none' stroke='{color}' stroke-width='14' "
                f"stroke-dasharray='{seg:.2f} {circ - seg:.2f}' stroke-dashoffset='{-offset:.2f}' "
                f"transform='rotate(-90 {cx} {cy})'><title>{e(label)}：{cnt} 次（{int(round(100 * cnt / total))}%）</title></circle>"
            )
            offset += seg
    parts.append(f"<text x='{cx}' y='{cy - 2}' text-anchor='middle' font-size='18' font-weight='600' fill='var(--pb-ink)' font-family='var(--pb-num)'>{e(rate_text)}</text>")
    parts.append(f"<text x='{cx}' y='{cy + 14}' text-anchor='middle' font-size='10' fill='var(--pb-muted)' font-family='var(--pb-mono)'>共 {total} 次</text>")
    return f"<svg width='{size}' height='{size}' viewBox='0 0 {size} {size}' role='img' aria-label='执行状态分布环形图'>{''.join(parts)}</svg>"


def _hbar_rows(rows: list[tuple[str, int, str]]) -> str:
    if not rows:
        return "<div class=meta>暂无统计数据</div>"
    mx = max((v for _, v, _ in rows), default=1) or 1
    out = []
    for label, val, color in rows:
        pct = int(round(100 * val / mx))
        out.append(
            f"<div class=viz-hbar-row><span class=lbl title='{e(label)}'>{e(label)}</span>"
            f"<span class=track><b style='width:{pct}%;background:{color}'></b></span>"
            f"<span class=val>{val}</span></div>"
        )
    return "".join(out)


def _agent_health_cell(pid: str, stats_map: dict[str, dict]) -> str:
    st = stats_map.get(pid)
    if not st or st["total"] == 0:
        return "<span class=meta>近窗无执行</span>"
    finished = st["ok"] + st["err"]
    pct = int(round(100 * st["ok"] / finished)) if finished else 100
    bar_cls = "ag-rate-bar bad" if pct < 75 else ("ag-rate-bar warn" if pct < 92 else "ag-rate-bar")
    spark = _svg_sparkbar(st["spark7"], st["spark7_err"])
    err_badge = f" <span class='wd-chip bad'>异常 {st['err']}</span>" if st["err"] else ""
    return (
        f"<div class=ag-rate>{spark}"
        f"<span class='{bar_cls}'><i style='width:{pct}%'></i></span>"
        f"<span>{pct}%</span>"
        f"<span class=meta>({st['total']}次)</span>{err_badge}</div>"
    )


def _collect_telemetry(conn, workspace_id: str, now: str, tz, days: int, known_pids: set[str]):
    today = _today(now, tz)
    now_dt = _parse_iso(now) or datetime.now(timezone.utc)
    start_day = today - timedelta(days=days - 1)
    start_utc = datetime(start_day.year, start_day.month, start_day.day, tzinfo=tz).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    day_keys = [(start_day + timedelta(days=i)).isoformat() for i in range(days)]
    spark7_keys = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    spark7_idx = {d: i for i, d in enumerate(spark7_keys)}

    wake_rows = [dict(r) for r in conn.execute(
        """SELECT w.id, w.task_id, t.title AS task_title, t.assignee_id,
                  w.kind, w.status, w.attempts, w.lease_until,
                  w.host_run_ref, w.deferred_ref, w.created_at, w.updated_at
             FROM wake_events w
             LEFT JOIN tasks t ON t.workspace_id = w.workspace_id AND t.id = w.task_id
            WHERE w.workspace_id = ? AND w.created_at >= ?
            ORDER BY w.created_at DESC LIMIT 400""",
        (workspace_id, start_utc),
    ).fetchall()]

    # Pull recent auto-run progress error/end logs from task_events
    err_ev_rows = [dict(r) for r in conn.execute(
        """SELECT e.id, e.task_id, t.title AS task_title, e.actor_id, e.occurred_at, e.after_json, e.reason
             FROM task_events e
             LEFT JOIN tasks t ON t.workspace_id = e.workspace_id AND t.id = e.task_id
            WHERE e.workspace_id = ? AND e.kind = 'progress' AND e.occurred_at >= ?
              AND (e.after_json LIKE '%自动唤醒 Run 结束%' OR e.after_json LIKE '%尚未结单%'
                   OR e.after_json LIKE '%超时%' OR e.after_json LIKE '%失败%')
            ORDER BY e.occurred_at DESC LIMIT 80""",
        (workspace_id, start_utc),
    ).fetchall()]

    day_buckets = {d: {"ok": 0, "warn": 0, "bad": 0} for d in day_keys}
    status_counts: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()
    agent_stats: dict[str, dict] = {}
    errors: list[dict] = []
    runs: list[dict] = []

    def _ag(pid: str) -> dict:
        s = agent_stats.get(pid)
        if s is None:
            s = {"total": 0, "ok": 0, "err": 0, "warn": 0, "spark7": [0] * 7, "spark7_err": [0] * 7}
            agent_stats[pid] = s
        return s

    for r in wake_rows:
        st = r["status"] or "unknown"
        pid = _infer_executor(r, known_pids)
        dkey = _local(r["created_at"], tz, "%Y-%m-%d")
        # Detect stale lease (> 2 hours past lease_until or updated_at)
        stale_lease = False
        if st == "leased":
            ref_dt = _parse_iso(r.get("lease_until") or r.get("updated_at"))
            if ref_dt and (now_dt - ref_dt).total_seconds() > 7200:
                stale_lease = True
        is_err = st in ("failed", "unknown") or stale_lease
        is_ok = st == "completed"
        bucket = "bad" if is_err else ("ok" if is_ok else "warn")

        if dkey in day_buckets:
            day_buckets[dkey][bucket] += 1
        status_counts[st] += 1
        kind_counts[r["kind"] or "other"] += 1

        ag = _ag(pid)
        ag["total"] += 1
        if is_ok:
            ag["ok"] += 1
        elif is_err:
            ag["err"] += 1
        else:
            ag["warn"] += 1
        if dkey in spark7_idx:
            si = spark7_idx[dkey]
            ag["spark7"][si] += 1
            if is_err:
                ag["spark7_err"][si] += 1

        run_item = {
            "id": r["id"], "at": r["created_at"], "updated_at": r["updated_at"],
            "task_id": r["task_id"] or "", "task_title": r["task_title"] or r["task_id"] or "（无关联任务）",
            "executor_id": pid, "kind": r["kind"] or "", "status": st,
            "stale_lease": stale_lease, "is_err": is_err,
            "attempts": r["attempts"] or 0, "run_ref": r["host_run_ref"] or "",
            "duration": _fmt_duration(r["created_at"], r["updated_at"]),
        }
        runs.append(run_item)

        if is_err:
            msg = "租约超时滞留未结单" if stale_lease else f"唤醒执行状态：{st}（尝试 {r['attempts'] or 0} 次）"
            cause = _classify_error_cause(msg, st)
            errors.append({
                "at": r["updated_at"] or r["created_at"], "executor_id": pid,
                "task_id": r["task_id"] or "", "task_title": run_item["task_title"],
                "cause": cause, "severity": "bad", "summary": msg, "detail": r["host_run_ref"] or "",
            })

    # Merge explicit auto-run error / non-closing progress notes
    seen_err_keys: set[tuple[str, str]] = set()
    for ev in err_ev_rows:
        try:
            payload = json.loads(ev.get("after_json") or "{}")
        except ValueError:
            payload = {}
        raw_text = str(payload.get("summary") or payload.get("note") or ev.get("reason") or "")
        if not raw_text:
            continue
        pr = parse_progress(raw_text)
        verdict = pr.get("text") or raw_text.splitlines()[0][:140]
        detail = pr.get("detail") or (raw_text if len(raw_text) > 140 else "")
        # Skip clean successful ends
        if "没有结单" not in verdict and "异常" not in verdict and "失败" not in verdict and "超时" not in verdict and "权限" not in verdict:
            continue
        ek = (ev.get("task_id") or "", (ev.get("occurred_at") or "")[:16])
        if ek in seen_err_keys:
            continue
        seen_err_keys.add(ek)
        cause = _classify_error_cause(verdict + " " + detail, "failed")
        errors.append({
            "at": ev["occurred_at"], "executor_id": ev.get("actor_id") or "agent",
            "task_id": ev.get("task_id") or "", "task_title": ev.get("task_title") or ev.get("task_id") or "（无关联任务）",
            "cause": cause, "severity": "bad" if ("失败" in cause or "异常" in cause or "权限" in cause) else "warn",
            "summary": verdict[:180], "detail": detail[:500],
        })

    errors.sort(key=lambda x: x["at"] or "", reverse=True)
    return {
        "day_keys": day_keys, "day_buckets": day_buckets,
        "status_counts": status_counts, "kind_counts": kind_counts,
        "agent_stats": agent_stats, "runs": runs, "errors": errors,
    }


def render(database, owner, now, csrf, notice, *, days: int = 14, status_filter: str = "all", agent_filter: str = ""):
    days = days if days in (7, 14, 30) else 14
    status_filter = status_filter if status_filter in ("all", "error", "active", "completed") else "all"
    agent_filter = (agent_filter or "").strip()

    tz, names = _ctx(owner, database)
    inv = inventory(database, owner)
    fleet = fleet_snapshot(database, owner.workspace_id, now=now)
    with closing(connect(database)) as conn:
        hbs = heartbeats_map(conn, owner.workspace_id, now)
        all_execs = roster(conn, owner.workspace_id)
        known_pids = {pid for pid, _ in all_execs} | set(hbs.keys())
        tel = _collect_telemetry(conn, owner.workspace_id, now, tz, days, known_pids)

    enrolled_pids = {r["principal_id"] for r in inv}
    legacy_execs = [(pid, name) for pid, name in all_execs if pid not in enrolled_pids]
    exec_name_map = {pid: _clean_display_name(name) for pid, name in all_execs}
    for pid, name in names.items():
        exec_name_map.setdefault(pid, _clean_display_name(name))

    f_sum = fleet["summary"]
    total_agents = len(all_execs)
    online_agents = f_sum["online_agents"]
    fresh_agents = f_sum["fresh_agents"]
    delayed_agents = f_sum["delayed_agents"]
    wake_agents = f_sum["wake_agents"]
    busy_agents = f_sum["busy_agents"]
    active_runs_n = f_sum["active_runs"]
    stalled_runs_n = f_sum["stalled_runs"]
    all_repo_names = {r["name"] for hb in hbs.values() for r in (hb.get("repos") or []) if r.get("name")}

    total_runs = len(tel["runs"])
    ok_runs = tel["status_counts"].get("completed", 0)
    err_runs = sum(1 for r in tel["runs"] if r["is_err"])
    finished_runs = ok_runs + err_runs
    success_pct = int(round(100 * ok_runs / finished_runs)) if finished_runs else (100 if total_runs else 0)
    rate_str = f"{success_pct}%" if total_runs else "—"
    rate_sev = "alert" if (finished_runs and success_pct < 75) else ("warn" if (finished_runs and success_pct < 92) else "")
    err_total = len(tel["errors"])

    # 1. Unified 5-cell KPI bar (.wd-summary matching Today view)
    online_sub = f"实时 {fresh_agents}" + (f" · 延迟 {delayed_agents}" if delayed_agents else "") + f" · 唤醒 {wake_agents} · {len(all_repo_names)} 仓"
    run_sub = (f"卡滞 {stalled_runs_n} · 忙碌 {busy_agents} 机" if stalled_runs_n else f"子命令 {f_sum['subproc_runs']} · 忙碌 {busy_agents}")
    summary_cells = [
        ("在线 Agent", f"{online_agents}/{total_agents}", online_sub, "warn" if delayed_agents else ""),
        ("活跃 Run", str(active_runs_n), run_sub, "alert" if stalled_runs_n else ("warn" if active_runs_n else "")),
        (f"近 {days} 天执行", str(total_runs), f"已完成 {ok_runs} 次", ""),
        ("执行成功率", rate_str, f"成功 {ok_runs} / 终结 {finished_runs}" if finished_runs else "暂无终结记录", rate_sev),
        ("失败与异常", str(err_total), "失败 / 滞留 / 未结单", "alert" if err_total else ""),
    ]
    stats_html = "<div class=wd-summary>" + "".join(
        f"<div class='wd-stat{(' ' + sev) if sev else ''}'><span class=wd-k>{e(k)}</span>"
        f"<div class=wd-n>{e(v)}</div><div class=wd-s>{e(s)}</div></div>"
        for k, v, s, sev in summary_cells
    ) + "</div>"

    # 2. Unified time-window & filter bar
    def _dev_url(**over) -> str:
        params = {
            "days": str(over.get("days", days)),
            "status": over.get("status", status_filter),
            "agent": over.get("agent", agent_filter),
        }
        qs = urlencode({k: v for k, v in params.items() if v and not (k == "status" and v == "all")})
        return url_for(f"/devices?{qs}" if qs else "/devices")

    day_pills = "<div class=pills>" + "".join(
        f"<a href='{e(_dev_url(days=d))}' class='{'on' if days == d else ''}'>近 {d} 天</a>"
        for d in (7, 14, 30)
    ) + "</div>"
    st_pills = "<div class=pills>" + "".join(
        f"<a href='{e(_dev_url(status=sk))}' class='{'on' if status_filter == sk else ''}'>{sl}</a>"
        for sk, sl in (("all", "全部记录"), ("error", "仅异常/失败"), ("active", "进行/延后"), ("completed", "已完成"))
    ) + "</div>"
    agent_opts = "".join(
        f"<option value='{e(pid)}'{' selected' if agent_filter == pid else ''}>{e(_clean_display_name(nm))}</option>"
        for pid, nm in all_execs
    )
    filter_bar = (
        f"<div class=tl-bar>{day_pills}{st_pills}</div>"
        f"<form class=filters method=get action='{e(url_for('/devices'))}'>"
        f"<input type=hidden name=days value='{days}'>"
        f"<input type=hidden name=status value='{e(status_filter)}'>"
        f"<label>筛选 Agent <select name=agent><option value=''>全部 Agent</option>{agent_opts}</select></label>"
        f"<button type=submit>应用</button></form>"
    )

    # 3. Visual Charts Grid (Daily Stacked Bar + Status Donut & Trigger Breakdown)
    trend_svg = _svg_daily_stacked_bars(tel["day_keys"], tel["day_buckets"])
    trend_card = (
        f"<section class=viz-card><div class=viz-head><h2>每日执行趋势</h2>"
        f"<span class=viz-sub>近 {days} 天 · 按结果堆叠</span></div>"
        f"{trend_svg}"
        f"<div class=viz-legend>"
        f"<span><i style='background:var(--pb-ok)'></i>已完成 ({ok_runs})</span>"
        f"<span><i style='background:var(--pb-warn)'></i>延后/执行中 ({total_runs - ok_runs - err_runs})</span>"
        f"<span><i style='background:var(--pb-bad)'></i>失败/滞留 ({err_runs})</span>"
        f"</div></section>"
    )

    donut_slices = []
    donut_rows = []
    for sk in ("completed", "deferred", "leased", "pending", "failed", "unknown"):
        cnt = tel["status_counts"].get(sk, 0)
        if cnt <= 0:
            continue
        _, lbl, col = _WAKE_STATUS_META.get(sk, ("", sk, "var(--pb-muted)"))
        donut_slices.append((lbl, cnt, col))
        pct = int(round(100 * cnt / total_runs)) if total_runs else 0
        donut_rows.append(
            f"<div class=viz-stat-row><span class=k><i style='background:{col}'></i>{e(lbl)}</span>"
            f"<span class=v>{cnt} ({pct}%)</span></div>"
        )
    donut_svg = _svg_status_donut(donut_slices, total_runs, rate_str)
    kind_rows = [
        (_WAKE_KIND_LABELS.get(k, k), v, "var(--pb-accent)")
        for k, v in tel["kind_counts"].most_common(5)
    ]
    dist_card = (
        f"<section class=viz-card><div class=viz-head><h2>状态与触发分布</h2>"
        f"<span class=viz-sub>成功率 {e(rate_str)}</span></div>"
        f"<div class=viz-donut-wrap>{donut_svg}<div class=viz-donut-meta>"
        f"{''.join(donut_rows) or '<span class=meta>这段时间暂无唤醒执行记录</span>'}</div></div>"
        f"<div class=viz-hbar-list><div class=meta style='margin-bottom:2px'>触发来源分布</div>"
        f"{_hbar_rows(kind_rows)}</div></section>"
    )
    charts_html = f"<div class=viz-grid>{trend_card}{dist_card}</div>"

    # 4. Error Diagnostics & Cause Breakdown
    filtered_errors = [
        er for er in tel["errors"]
        if not agent_filter or er["executor_id"] == agent_filter
    ]
    cause_counts = Counter(er["cause"] for er in filtered_errors)
    cause_bars = _hbar_rows([(k, v, "var(--pb-bad)") for k, v in cause_counts.most_common(6)])

    def _err_row(er: dict) -> str:
        tlink = f"<a href='{e(url_for('/task/' + er['task_id']))}'>{e(er['task_title'])}</a>" if er["task_id"] else e(er["task_title"])
        ag_lbl = exec_name_map.get(er["executor_id"], er["executor_id"])
        when = _local(er["at"], tz, "%m-%d %H:%M")
        cls = "ag-err-item warn" if er["severity"] == "warn" else "ag-err-item"
        chip_cls = "warn" if er["severity"] == "warn" else "bad"
        det = (f"<details class=ag-fold style='margin-top:4px'><summary>查看原始详情</summary>"
               f"<div class=meta style='white-space:pre-wrap;margin-top:4px'>{e(er['detail'])}</div></details>") if er.get("detail") else ""
        return (
            f"<div class='{cls}'><div class=ag-err-top>"
            f"<span class='wd-chip {chip_cls}'>{e(er['cause'])}</span>"
            f"<span class=wd-chip>{e(ag_lbl)}</span>{tlink}"
            f"<span class=when>{e(when)}</span></div>"
            f"<div class=ag-err-msg>{e(er['summary'])}</div>{det}</div>"
        )

    if filtered_errors:
        err_top = "".join(_err_row(er) for er in filtered_errors[:5])
        err_more = (
            f"<details class=ag-fold style='margin-top:8px'><summary>展开其余 {len(filtered_errors) - 5} 条异常记录</summary>"
            f"<div class=ag-err-list>{''.join(_err_row(er) for er in filtered_errors[5:30])}</div></details>"
            if len(filtered_errors) > 5 else ""
        )
        err_card = (
            f"<section class='viz-card ag-sec'><div class=viz-head><h2>报错与异常诊断</h2>"
            f"<span class=viz-sub>近 {days} 天共 {len(filtered_errors)} 条异常</span></div>"
            f"{cause_bars}<div class=ag-err-list>{err_top}</div>{err_more}</section>"
        )
    else:
        err_card = (
            f"<section class='viz-card ag-sec'><div class=viz-head><h2>报错与异常诊断</h2>"
            f"<span class='wd-chip ok'>近 {days} 天零报错</span></div>"
            f"<p class=empty style='margin:0'>所选范围内没有失败、超时或租约滞留记录。</p></section>"
        )

    # 5. Live Multi-Device Fleet Strip + Five-State Active Runs Board + Worktrees Board + Fleet Tables
    fleet_strip_html = _render_fleet_strip(fleet)
    live_runs_html = _render_live_runs_section(fleet, csrf, exec_name_map, tz)
    live_worktrees_html = _render_worktrees_section(fleet, csrf, exec_name_map)
    body = [notice, stats_html, fleet_strip_html, live_runs_html, live_worktrees_html, filter_bar, charts_html, err_card]

    for (label, identifier), group in groupby(inv, lambda row: (row["label"], row["id"])):
        rows = list(group)
        device_repos: list[dict] = []
        for r in rows:
            hb = hbs.get(r["principal_id"])
            if hb and hb.get("repos") and not device_repos:
                device_repos = hb["repos"]
        body.append(f"<section class='card ag-sec'><h2>{e(label)}</h2><p class=meta>{e(identifier)}</p>")
        if any(r["active"] for r in rows):
            body.append(f"<p><a download='workbench-device.json' href='{e(url_for('/devices/config'))}?device={e(identifier)}'>下载设备配置</a></p>")
        body.append(f"<div class=table-scroll><table class=dev-tbl><tr><th>Agent</th><th>在线心跳</th><th>唤醒模式</th><th>近 {days} 天战绩</th><th>进度卡</th><th>操作</th></tr>")
        for r in rows:
            client = r["client"]
            pid = r["principal_id"]
            hb = hbs.get(pid)
            wake_test = (
                _post(csrf, "/devices", "<button class=primary>唤醒自检</button>", action="device_wake_test", executor_id=pid)
                if r["active"] else ""
            )
            revoke_btn = (
                "<details class=inline-confirm><summary>停用</summary>"
                + _post(csrf, "/devices", "<button class=danger>确认停用</button>", action="device_revoke", device=identifier, client=client)
                + "</details>"
                if r["active"] else "<span class=meta>已停用</span>"
            )
            body.append(
                f"<tr><td><b>{e(NAMES.get(client, client))}</b>{_recent_run_html(hb, tz)}</td>"
                f"<td>{_hb_badge(hb, now, tz)}</td>"
                f"<td>{_wake_badge(hb)}</td>"
                f"<td>{_agent_health_cell(pid, tel['agent_stats'])}</td>"
                f"<td><a href='{e(url_for('/task/' + r['card_id']))}'>查看进度</a></td>"
                f"<td><div class=row>{wake_test}{revoke_btn}</div></td></tr>"
            )
        body.append("</table></div>")
        body.append(_repos_html(device_repos))
        if not rows[0]["revoked_at"]:
            body.append("<details class=ag-fold style='margin-top:8px'><summary>停用整台设备</summary>" + _post(csrf, "/devices", "<button class=danger>确认停用这台设备的所有客户端</button>",
                        action="device_revoke", device=identifier) + "</details>")
        body.append("</section>")

    if legacy_execs:
        legacy_repos: list[dict] = []
        for pid, _ in legacy_execs:
            hb = hbs.get(pid)
            if hb and hb.get("repos") and not legacy_repos:
                legacy_repos = hb["repos"]
        body.append("<section class='card ag-sec'><h2>已有单机接入 Agent</h2>")
        body.append(f"<div class=table-scroll><table class=dev-tbl><tr><th>Agent</th><th>在线心跳</th><th>唤醒模式</th><th>近 {days} 天战绩</th><th>操作</th></tr>")
        for pid, name in legacy_execs:
            hb = hbs.get(pid)
            wake_test = _post(csrf, "/devices", "<button class=primary>唤醒自检</button>", action="device_wake_test", executor_id=pid)
            body.append(
                f"<tr><td><b>{e(name)}</b> <span class=meta>({e(pid)})</span>{_recent_run_html(hb, tz)}</td>"
                f"<td>{_hb_badge(hb, now, tz)}</td>"
                f"<td>{_wake_badge(hb)}</td>"
                f"<td>{_agent_health_cell(pid, tel['agent_stats'])}</td>"
                f"<td>{wake_test}</td></tr>"
            )
        body.append("</table></div>")
        body.append(_repos_html(legacy_repos))
        old_names = legacy_clients(database, owner)
        if old_names:
            body.append("<p class=meta style='margin-top:8px'>提示：可在原设备生成设备申请并勾选“迁移已有单机配置”，为 "
                        + e("、".join(old_names)) + " 加上设备标签，原进度卡会保留。</p>")
        body.append("</section>")

    # 6. Filterable Execution History Table (top 10 open, remainder folded)
    def _matches_run(r: dict) -> bool:
        if agent_filter and r["executor_id"] != agent_filter:
            return False
        if status_filter == "error":
            return bool(r["is_err"])
        if status_filter == "active":
            return r["status"] in ("leased", "pending", "deferred") and not r["is_err"]
        if status_filter == "completed":
            return r["status"] == "completed"
        return True

    f_runs = [r for r in tel["runs"] if _matches_run(r)]

    def _run_tr(r: dict) -> str:
        st_cls, st_lbl, _ = _WAKE_STATUS_META.get(r["status"], ("", r["status"], "var(--pb-muted)"))
        if r["stale_lease"]:
            st_cls, st_lbl = "bad", "租约滞留"
        ag_lbl = exec_name_map.get(r["executor_id"], r["executor_id"])
        k_lbl = _WAKE_KIND_LABELS.get(r["kind"], r["kind"])
        tlink = f"<a href='{e(url_for('/task/' + r['task_id']))}'>{e(r['task_title'][:44])}</a>" if r["task_id"] else e(r["task_title"])
        when = _local(r["at"], tz, "%m-%d %H:%M")
        att = f"{r['attempts']} 次" if r["attempts"] else "—"
        return (
            f"<tr><td class=num>{e(when)}</td>"
            f"<td>{e(ag_lbl)}</td>"
            f"<td>{e(k_lbl)}</td>"
            f"<td>{tlink}</td>"
            f"<td><span class='wd-chip {st_cls}'>{e(st_lbl)}</span></td>"
            f"<td class=num>{e(att)}</td>"
            f"<td class=num>{e(r['duration'])}</td></tr>"
        )

    def _runs_tbl(rows_list: list[dict]) -> str:
        return (
            "<div class=table-scroll><table class=dev-tbl>"
            "<tr><th>时间</th><th>Agent</th><th>触发源</th><th>关联任务</th><th>状态</th><th class=num>重试</th><th class=num>耗时</th></tr>"
            + "".join(_run_tr(r) for r in rows_list) + "</table></div>"
        )

    if f_runs:
        top_runs_html = _runs_tbl(f_runs[:10])
        more_runs_html = (
            f"<details class=ag-fold style='margin-top:8px'><summary>展开其余 {len(f_runs) - 10} 条执行历史</summary>"
            f"{_runs_tbl(f_runs[10:60])}</details>"
            if len(f_runs) > 10 else ""
        )
    else:
        top_runs_html = "<p class=empty>当前筛选条件下没有执行记录</p>"
        more_runs_html = ""
    body.append(
        f"<section class='viz-card ag-sec'><div class=viz-head><h2>执行历史明细</h2>"
        f"<span class=viz-sub>匹配 {len(f_runs)} 条</span></div>"
        f"{top_runs_html}{more_runs_html}</section>"
    )

    # 7. Device Enrollment Drawer (always preserves DOM bindings)
    fields = """<div class=device-form><label>注册申请 JSON<textarea id=device-request name=request required rows=4></textarea></label>
    <label>设备显示名<input name=label maxlength=64 placeholder="沿用申请中的名称"></label>
    <div id=device-clients></div><input type=hidden name=choose id=device-choose value="">
    <details><summary>迁移已有单机配置</summary><label><input type=checkbox name=adopt value=yes>
    沿用指纹相同的旧执行人和进度卡</label></details><button class=primary>注册所选客户端</button></div>"""
    form = _post(csrf, "/devices", fields, action="device_register")
    enroll_open = " open" if not inv else ""
    body.append(
        f"<section class=card><details class=ag-fold{enroll_open}><summary><b style='font-size:15px;color:var(--pb-ink)'>注册新设备 / 下载接入工具</b></summary>"
        f"<p style='margin-top:8px'><a download href='{e(url_for('/devices/client.zip'))}'>下载设备接入工具 (含 Wake Runner)</a>。"
        "在目标设备解压，运行 <code>python device.py prepare --name 笔记本 --agents codex agy</code>。"
        "将生成的申请粘贴到下方，注册后下载该设备的配置。</p>" + form + "</details></section>"
    )

    live_endpoint = url_for("/api/owner/live-fleet")
    ops_endpoint = url_for("/owner/ops")
    task_prefix = url_for("/task/")
    body.append(f"""<script>
    const field=document.getElementById('device-request'), clients=document.getElementById('device-clients'),
          choose=document.getElementById('device-choose');
    field.addEventListener('input', () => {{
      clients.replaceChildren(); choose.value='';
      try {{
        const keys=Object.keys(JSON.parse(field.value).clients);
        for (const key of keys) {{
          const label=document.createElement('label'), input=document.createElement('input');
          input.type='checkbox'; input.name='enable.'+key; input.checked=true;
          label.append(input,document.createTextNode(' '+key)); clients.append(label);
        }}
        choose.value='yes';
      }} catch {{ /* Keep the user's input editable while they paste. */ }}
    }});
    (() => {{
      const liveUrl={json.dumps(live_endpoint)};
      const opsUrl={json.dumps(ops_endpoint)};
      const taskPrefix={json.dumps(task_prefix)};
      const csrfVal={json.dumps(csrf)};
      const runsEl=document.getElementById('wb-live-runs');
      const fleetEl=document.getElementById('wb-live-fleet');
      const wtEl=document.getElementById('wb-live-worktrees');
      const tsEl=document.getElementById('wb-live-ts');
      const toggleBtn=document.getElementById('wb-live-toggle');
      if (!runsEl || !toggleBtn) return;
      let enabled=true;
      toggleBtn.addEventListener('click', () => {{
        enabled=!enabled;
        toggleBtn.textContent=enabled ? '实时刷新: 开' : '实时刷新: 暂停';
        if (enabled) pollOnce();
      }});
      const esc=(s)=>String(s||'').replace(/[&<>\"']/g,(c)=>({{'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}}[c]));
      const fmtSec=(n)=>{{
        if (n===null||n===undefined) return '—';
        const s=Math.max(0,parseInt(n,10)||0);
        if (s<60) return s+'s';
        if (s<3600) return Math.floor(s/60)+'m'+String(s%60).padStart(2,'0')+'s';
        return Math.floor(s/3600)+'h'+String(Math.floor((s%3600)/60)).padStart(2,'0')+'m';
      }};
      const stateMeta={{
        working:['do','执行中'],subproc:['ok','子命令运行中'],
        waiting_human:['warn','待主人确认'],wrap_up:['warn','优雅收尾中'],stalled:['bad','异常/卡滞']
      }};
      const frMeta={{fresh:['fresh','实时在线'],delayed:['delayed','心跳延迟'],offline:['off','离线']}};
      const ctrlForm=(aid,act,label,cls)=>
        `<form method=post action="${{esc(opsUrl)}}"><input type=hidden name=csrf value="${{esc(csrfVal)}}">`+
        `<input type=hidden name=nonce value="live-${{Date.now()}}"><input type=hidden name=back value="/devices">`+
        `<input type=hidden name=action value="run_control"><input type=hidden name=assignment_id value="${{esc(aid)}}">`+
        `<input type=hidden name=control_action value="${{esc(act)}}"><button type=submit class="${{cls||''}}">${{esc(label)}}</button></form>`;
      async function pollOnce() {{
        if (!enabled || document.hidden) return;
        if (runsEl.querySelector('details[open]') || (wtEl && wtEl.querySelector('details[open]'))) return;
        try {{
          const r=await fetch(liveUrl, {{credentials:'same-origin', headers:{{'Accept':'application/json'}}}});
          if (!r.ok) return;
          const d=await r.json();
          if (!d || !d.ok) return;
          if (fleetEl && Array.isArray(d.hosts)) {{
            fleetEl.innerHTML=d.hosts.map(h=>{{
              const [dc,fl]=frMeta[h.freshness]||['off','离线'];
              const age=h.heartbeat_age_seconds!=null ? fmtSec(h.heartbeat_age_seconds)+'前' : '未上报';
              const wk=h.wake_enabled ? '<span class="wd-chip ok">⚡ 自动唤醒</span>' : '<span class=wd-chip>手动</span>';
              const ags=(h.agents||[]).map(a=>{{
                const c=a.runner_status==='busy'?'do':(a.freshness==='fresh'?'ok':(a.freshness==='delayed'?'warn':''));
                return `<span class="wd-chip ${{c}}">${{esc(a.client||a.executor_id)}}${{a.active_run_count?(' · '+a.active_run_count+'跑'):''}}</span>`;
              }}).join('');
              const rps=(h.repos||[]).slice(0,5).map(x=>x.name).filter(Boolean);
              const rtxt=rps.length?('仓库：'+rps.join('、')+(h.repos.length>5?' +'+(h.repos.length-5):'')):'未上报本地仓库';
              return `<div class="fleet-host ${{esc(h.freshness||'offline')}}">`+
                `<div class=fleet-host-top><span><span class="dot ${{dc}}"></span>${{esc(h.label)}}</span>${{wk}}</div>`+
                `<div class=fleet-host-meta><span>${{esc(fl)}} (${{esc(age)}})</span><span>槽位 ${{h.active_slots||0}}/${{h.max_slots||1}}</span><span>活跃 Run ${{h.active_runs||0}}</span></div>`+
                `<div class=fleet-host-agents>${{ags}}</div><div class=meta style="font-size:11.5px">${{esc(rtxt)}}</div></div>`;
            }}).join('');
          }}
          const runs=Array.isArray(d.active_runs)?d.active_runs:[];
          if (!runs.length) {{
            runsEl.innerHTML='<p class=empty style="margin:0">当前没有正在执行的活跃 Run，各机空闲待命中。</p>';
          }} else {{
            runsEl.innerHTML=runs.map(run=>{{
              const ls=run.live_state||'working';
              const [sc,sl]=stateMeta[ls]||['do',ls];
              const tel=run.run_telemetry||{{}};
              const tlink=run.task_id?`<a class=run-title href="${{esc(taskPrefix+run.task_id)}}">${{esc(run.task_title||run.task_id)}}</a>`:`<span class=run-title>${{esc(run.task_title||run.assignment_id)}}</span>`;
              const hostChip=run.host_id?`<span class=wd-chip>${{esc(run.host_id)}}</span>`:'';
              const pidChip=run.worker_pid?`<span class="wd-chip ${{run.pid_alive!==false?'ok':'bad'}}">PID ${{run.worker_pid}}${{run.pid_alive!==false?' · 存活':' · 失联'}}</span>`:(run.pid_alive===false?'<span class="wd-chip bad">PID 失联</span>':'');
              const subChip=run.subproc_active?(run.child_cmdline?`<span class="wd-chip ok">⚙ ${{esc(run.child_cmdline.slice(0,48))}}</span>`:'<span class="wd-chip ok">⚙ 子命令执行中</span>'):'';
              const btxt=[run.branch_name,run.diff_summary||(run.dirty_count?(run.dirty_count+' dirty'):'')].filter(Boolean).join(' · ');
              const bChip=btxt?`<span class=wd-chip>⎇ ${{esc(btxt)}}</span>`:'';
              const ctx=typeof tel.context_percent==='number'?`<span class=run-ctx>ctx ${{Math.round(tel.context_percent)}}%<span class="run-ctx-bar ${{tel.context_percent>=90?'bad':(tel.context_percent>=75?'warn':'')}}"><i style="width:${{Math.min(100,Math.max(0,Math.round(tel.context_percent)))}}%"></i></span></span>`:'';
              const ctrl=run.pending_control?`<div class=run-actions><span class="wd-chip warn">已下发 ${{esc(run.pending_control.action||'')}}，等待生效</span></div>`:
                `<div class=run-actions>${{ctrlForm(run.assignment_id,'wrap_up','优雅收尾','')}}<details class=inline-confirm><summary>强杀</summary>${{ctrlForm(run.assignment_id,'kill','确认强杀','danger')}}</details></div>`;
              const fparts=[];
              if (tel.focus) fparts.push('焦点：'+esc(tel.focus));
              if (tel.last_action) fparts.push('最近动作：<code>'+esc(String(tel.last_action).slice(0,120))+'</code>');
              if (tel.recent_steps) fparts.push('<span class=meta>轨迹：'+esc(String(tel.recent_steps).slice(0,180))+'</span>');
              if (Array.isArray(run.signals)&&run.signals.length) fparts.push('<span class="wd-chip bad">信号：'+esc(run.signals.join(', '))+'</span>');
              const fhtml=fparts.length?`<div class=run-focus>${{fparts.join(' · ')}}</div>`:'';
              const thtml=run.live_tail?`<details class="ag-fold wb-tail-fold"><summary>查看实时输出片段（已脱敏）</summary><pre class=run-tail>${{esc(run.live_tail)}}</pre></details>`:'';
              return `<div class="run-card state-${{esc(ls)}}"><div class=run-head><span class="wd-chip ${{sc}}">${{esc(sl)}}</span>${{tlink}}${{hostChip}}<span class=wd-chip>${{esc(run.display_name||run.executor_id)}}</span>${{pidChip}}${{subChip}}${{bChip}}${{ctrl}}</div>`+
                `<div class=run-meta><span>耗时 ${{fmtSec(tel.elapsed_seconds)}}</span><span>静默 ${{fmtSec(tel.idle_seconds)}}</span><span>步数 ${{tel.step_count||0}}</span><span>心跳 ${{fmtSec(run.heartbeat_age_seconds)}}前 (${{esc(run.freshness||'offline')}})</span>${{ctx}}</div>${{fhtml}}${{thtml}}</div>`;
            }}).join('');
          }}
          if (tsEl) tsEl.textContent='刷新于 '+new Date().toLocaleTimeString('zh-CN',{{hour12:false}});
        }} catch {{ /* Ignore transient poll errors */ }}
      }}
      setInterval(pollOnce, 5000);
    }})();
    </script>""")
    totals = _spine_totals([
        ("在线 Agent", f"{online_agents}/{total_agents}", ""),
        ("自动唤醒", wake_agents, ""),
        ("执行中", busy_agents, "warn" if busy_agents else ""),
        ("成功率", rate_str, "alert" if rate_sev == "alert" else ""),
        ("异常数", err_total, "alert" if err_total else ""),
    ])
    return _sheet_page("Agent 指挥中心", "devices", "".join(body), now, tz,
                       dek="实时心跳 · 执行趋势可视化 · 报错归因诊断与设备管理", owner=True, spine_extra=totals)
