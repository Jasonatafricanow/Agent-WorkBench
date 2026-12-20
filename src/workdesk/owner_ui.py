"""The owner's own write path on the dashboard: create tasks and move them along without the work bot.

Design (DEV_LOG §2.3 rule 9, corrected 11-18): the owner manages their own work directly; requesters come
in through the work bot. Signing in to the dashboard with the OWNER token (not the read-only dashboard
password) adds these forms. Each POST must carry the page's CSRF value and, when the browser sends one, an
Origin of this same host. The owner's direct action is itself the evidence: operations go to TaskService
as the owner with actor source "owner", recorded as explicit_user with source_ref "owner-web:<nonce>" and a
reason, so the event trail still says who did what, where and why. The nonce is the idempotency key, so a
resubmitted form replays its receipt instead of acting twice.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from html import escape
from zoneinfo import ZoneInfo

from .errors import InvalidOperation
from .panel_base import url_for
from .task_service import DELAY_KINDS, TRANSITIONS

STATE_LABELS = {"INBOX": "收件箱", "READY": "待开工", "DOING": "进行中", "WAITING": "等待", "BLOCKED": "阻塞",
                "DONE": "完成", "CANCELLED": "取消"}
PROJECT_STATE_LABELS = {"active": "进行中", "paused": "暂停", "done": "完成", "cancelled": "取消"}
DELAY_LABELS = {"external_wait": "等外部", "reprioritized": "调整优先级", "underestimated": "低估了工作量",
                "blocked": "被阻塞", "unavailable": "没空", "scope_changed": "范围变了", "other": "其他"}
REMINDER_KIND_LABELS = {"followup": "跟进催促", "official_due": "官方截止前", "soft_due": "内部节点前", "checkin": "进展确认"}
FREQ_LABELS = {"daily": "每天", "weekly": "每周", "monthly": "每月"}
WATCH_KIND_LABELS = {"github_ci": "GitHub CI", "github_pr": "GitHub PR"}
STEP_KIND_LABELS = {
    "deliverable": "最终交付任务（需老板最终签收）",
    "internal_step": "内部子步骤（合规通过后自动解锁下游）",
}


def e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def csrf_value(owner_token: str) -> str:
    return hmac.new(owner_token.encode(), b"workbench-owner-form", hashlib.sha256).hexdigest()


def _hidden(csrf: str, back: str, **extra) -> str:
    fields = {"csrf": csrf, "nonce": secrets.token_hex(12), "back": back, **extra}
    return "".join(f"<input type=hidden name={k} value='{e(v)}'>" for k, v in fields.items())


def _local_input_to_utc(value: str, tz: ZoneInfo) -> str | None:
    """'2026-11-20' (end of that day) or '2026-11-20T15:00' in the workspace's timezone -> UTC instant."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        moment = (datetime.fromisoformat(value + "T23:59") if len(value) == 10 else datetime.fromisoformat(value))
    except ValueError as exc:
        raise InvalidOperation("日期格式不对", field="due") from exc
    return moment.replace(tzinfo=tz).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_to_input(value: str | None, tz: ZoneInfo) -> str:
    if not value:
        return ""
    return datetime.fromisoformat(value[:-1] + "+00:00").astimezone(tz).strftime("%Y-%m-%dT%H:%M")


FORM_CSS = """
.owner{border-color:var(--accent)}.owner h2{color:var(--accent)}
.owner form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:6px 0}
.owner input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]),.owner select,.owner textarea,.owner button{font:inherit;font-size:14px;padding:6px 8px;min-height:36px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:6px}
.owner input[type=checkbox],.owner input[type=radio]{width:auto;min-height:auto;padding:0;margin:0 4px 0 0;vertical-align:middle}
.owner input[type=file]{max-width:100%;min-height:auto;padding:4px 6px;font-size:13px}
.owner input[type=text],.owner textarea{flex:1 1 220px;min-width:0}.owner button{cursor:pointer}.owner button.primary{background:var(--accent);color:var(--pb-accent-ink);border-color:var(--accent)}
.owner button.danger{color:var(--warn);border-color:var(--warn)}.owner .row{display:flex;flex-wrap:wrap;gap:6px}
form.inline-act{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:6px 0 0}
form.inline-act input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]){font:inherit;font-size:13px;padding:3px 8px;min-height:28px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:5px;flex:1 1 160px;min-width:0}
form.inline-act select{font:inherit;font-size:12px;padding:3px 6px;min-height:28px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:5px}
form.inline-act button{font:inherit;font-size:12px;padding:3px 10px;min-height:28px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:5px;cursor:pointer}
form.inline-act button.primary{background:var(--accent);color:var(--pb-accent-ink);border-color:var(--accent)}
form.inline-act button.danger{color:var(--warn);border-color:var(--warn)}
details.inline-confirm{display:inline-block;margin:4px 0 0}
details.inline-confirm>summary{cursor:pointer;font-size:12px;color:var(--warn);padding:3px 9px;border:1px solid var(--line);border-radius:5px;list-style:none;display:inline-block}
details.inline-confirm>summary::-webkit-details-marker{display:none}
details.inline-confirm[open]>summary{margin-bottom:4px;border-color:var(--warn)}
.owner details.edit{margin-top:8px}
.notice{padding:8px 12px;border-radius:8px;margin-bottom:12px;border:1px solid var(--line)}.notice.bad{color:var(--warn);border-color:var(--warn)}.notice.good{color:var(--ok);border-color:var(--ok)}
"""


def assignable(conn, workspace_id: str) -> list[tuple[str, str]]:
    """People the owner can hand a new task to: the workspace's other active human members."""
    return [(r[0], r[1]) for r in conn.execute(
        """SELECT p.id, p.display_name FROM memberships m JOIN principals p ON p.id=m.principal_id
           WHERE m.workspace_id=? AND m.active=1 AND p.active=1 AND p.kind='human' AND m.role!='owner'
           ORDER BY p.display_name""", (workspace_id,))]


def _who_input(people, recent, placeholder: str, *, list_id: str = "wb-holders") -> str:
    names = list(dict.fromkeys([n for _, n in people] + list(recent)))
    options = "".join(f"<option value='{e(n)}'>" for n in names)
    return (f"<input type=text name=holder list={e(list_id)} maxlength=80 placeholder='{e(placeholder)}' aria-label='谁来做'>"
            f"<datalist id={e(list_id)}>{options}</datalist>")


def _executor_select(executors, heartbeats: dict | None = None) -> str:
    if not executors:
        return ""
    hbs = heartbeats or {}
    opts = []
    for pid, name in executors:
        hb = hbs.get(pid)
        tag = ""
        if hb:
            if hb.get("online"):
                if hb.get("runner_status") == "busy":
                    tag = " [⚡执行中]"
                elif hb.get("wake_enabled"):
                    tag = " [●在线·自动唤醒]"
                else:
                    tag = " [●在线]"
            else:
                tag = " [○离线]"
        opts.append(f"<option value='{e(pid)}'>{e(name)}{tag}</option>")
    return f"<select name=executor_id aria-label='指派给 Agent'><option value=''>选择执行 Agent</option>{''.join(opts)}</select>"


def _project_select(projects: list[tuple[str, str]], selected: str | None = None, empty: str = "不归入项目") -> str:
    options = "".join(
        f"<option value='{e(pid)}'{' selected' if selected == pid else ''}>{e(title)}</option>"
        for pid, title in projects)
    return f"<select name=project_id aria-label='所属项目'><option value=''>{empty}</option>{options}</select>"


def _delay_options() -> str:
    return "".join(f"<option value={k}>{DELAY_LABELS[k]}</option>" for k in sorted(DELAY_KINDS))


def _ops_action() -> str:
    return e(url_for("/owner/ops"))


def event_redact_form(csrf: str, event_id: str, task_id: str, back: str = "/") -> str:
    """One-line redact: a reason is required so the audit entry explains why. The original row is
    kept, just marked redacted; progress events also trigger a recompute of done_summary."""
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='redact_event', event_id=event_id, task_id=task_id)}"
            "<input type=text name=reason placeholder='删除理由（必填，便于日后回溯）' required maxlength=400>"
            "<button class=danger>删除这条</button></form>")


def event_revise_form(csrf: str, event_id: str, task_id: str, current_text: str, back: str = "/") -> str:
    """Rewrite a progress note. The original payload is saved into revised_from_json so the
    history page can still show "edited from …"."""
    return (f"<details class=edit style='margin-top:4px'><summary>编辑这条进展</summary>"
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='revise_event', event_id=event_id, task_id=task_id)}"
            f"<textarea name=text rows=3 required maxlength=4000 placeholder='改后的进展'>{e(current_text)}</textarea>"
            "<input type=text name=reason placeholder='修改原因（必填）' required maxlength=400>"
            "<button class=primary>保存编辑</button></form></details>")


def merge_duplicate_progress_form(csrf: str, task_id: str, back: str = "/") -> str:
    """Scan this task's progress events and redact consecutive duplicates in one click."""
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='merge_duplicate_progress', task_id=task_id)}"
            "<button>合并连续重复的进展</button></form>")


def merge_task_form(csrf: str, task_id: str, version: int,
                    candidates: list[tuple[str, str, str]], back: str = "/") -> str:
    """Merge this task into another non-cancelled task in the workspace."""
    others = [(cid, title, state) for cid, title, state in candidates if cid != task_id]
    if not others:
        return ""
    opts = "".join(
        f"<option value='{e(cid)}'>[{e(STATE_LABELS.get(state, state))}] {e(title[:60])}</option>"
        for cid, title, state in others
    )
    return ("<details class=edit><summary>将本任务合并到另一任务</summary>"
            + _post(
                csrf, back,
                f"<select name=target_task_id required aria-label='目标任务'><option value=''>选择要并入的目标任务…</option>{opts}</select>"
                "<input type=text name=reason placeholder='合并说明（可选）' maxlength=300>"
                "<label class=meta style='display:flex;align-items:center;gap:4px'>"
                "<input type=checkbox name=retire_deliverables value=1 checked> 同时归档旧待验收交付物（支持并入已完结任务，不拉起 Agent）</label>"
                "<button class=danger>确认合并并关闭当前任务</button>",
                action="merge_task", task_id=task_id, version=version,
            ) + "</details>")


def today_focus_button(csrf: str, task_id: str, back: str = "/") -> str:
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='focus', slot='NOW', task_id=task_id)}"
            "<button>设为 NOW</button></form>")


def defer_later_button(csrf: str, task_id: str, version: int, state: str = "READY",
                       has_soft_due: bool = False, slot: str = "", back: str = "/") -> str:
    """Demote a task out of the immediate Next queue: lower priority to 4 (later), clear
    non-binding soft_due (never touches official DDL), clear NEXT focus, and move DOING->READY."""
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='defer_later', task_id=task_id, version=version, state=state, has_soft_due='1' if has_soft_due else '0', slot=slot or '')}"
            "<button title='降级到之后做，暂移出当前干扰列表'>之后做</button></form>")


def restore_later_button(csrf: str, task_id: str, version: int, back: str = "/") -> str:
    """Pull a deferred task back into the regular Next queue (priority=2)."""
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='restore_later', task_id=task_id, version=version)}"
            "<button>恢复待办</button></form>")


def demote_doing_button(csrf: str, task_id: str, version: int, stagnant_days: int,
                        back: str = "/") -> str:
    """One click to move a stale DOING task back to READY; the reason names the stagnation so the
    history explains why it slid, and the regular transition path records the state change."""
    reason = f"已停滞 {stagnant_days} 天，主人确认归位到待开工，等主动挑选"
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='move', task_id=task_id, version=version, to='READY', reason=reason)}"
            "<button class=primary>同意归位待开工</button></form>")


def approval_buttons(csrf: str, approval_id: str, back: str = "/") -> str:
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='approval', approval_id=approval_id)}"
            "<button class=primary name=approve value=1>批准</button>"
            "<button class=danger name=approve value=0>拒绝</button></form>")


def adopt_soft_due_button(csrf: str, task_id: str, version: int, soft_due_local: str,
                          target_date: str, back: str = "/") -> str:
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='adopt_soft_due', task_id=task_id, version=version, soft_due=soft_due_local, target_date=target_date)}"
            f"<button class=primary>采纳：改为 {e(target_date)}</button></form>")


def human_action_form(csrf: str, request_id: str, back: str = "/", *, can_apply: bool = False,
                      task_version: int | None = None, needs_delay_kind: bool = False) -> str:
    base_form = (f"<form method=post action='{_ops_action()}' class=inline-act>"
                 f"{_hidden(csrf, back, action='human_reply', human_action_id=request_id)}"
                 "<input type=text name=reply placeholder='答复说明（可选）' maxlength=400>"
                 "<button class=primary name=status value=completed>确认处理</button>"
                 "<button class=danger name=status value=declined>拒绝</button></form>")
    if not can_apply:
        return base_form
    ver_field = {"version": task_version} if task_version is not None else {}
    delay = f"<select name=delay_kind aria-label='延期原因'>{_delay_options()}</select>" if needs_delay_kind else ""
    apply_form = (f"<form method=post action='{_ops_action()}' class=inline-act>"
                  f"{_hidden(csrf, back, action='human_apply', human_action_id=request_id, **ver_field)}"
                  f"{delay}<button class=primary>同意并应用修改</button></form>")
    return apply_form + base_form


def retract_source_button(csrf: str, inbox_id: str, back: str = "/") -> str:
    """Telegram tells a bot nothing when a message is deleted in an ordinary chat, so the owner marks it here."""
    return (f"<details class=inline-confirm><summary>这条消息作废</summary>"
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='retract_source', inbox_id=inbox_id)}"
            "<button class=danger>确认作废这条消息</button></form></details>")


def commitment_buttons(csrf: str, commitment_id: str, task_id: str, version: int, back: str = "/") -> str:
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='commitment_status', commitment_id=commitment_id, task_id=task_id, version=version)}"
            "<button class=primary name=status value=kept>已履约</button>"
            "<button class=danger name=status value=broken>未履约</button>"
            "<button name=status value=withdrawn>撤回</button></form>")


def cancel_reminder_button(csrf: str, reminder_id: str, task_id: str, version: int, back: str = "/") -> str:
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='cancel_reminder', reminder_id=reminder_id, task_id=task_id, version=version)}"
            "<button>取消提醒</button></form>")


def resolve_dep_button(csrf: str, dependency_id: str, task_id: str, version: int,
                       *, auto_ready: bool = False, back: str = "/") -> str:
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='resolve_dep', dependency_id=dependency_id, task_id=task_id, version=version, auto_ready=('1' if auto_ready else '0'))}"
            "<input type=text name=reason placeholder='解决说明（可选）' maxlength=400>"
            "<button class=primary>已解决</button></form>")


def reconcile_unknown_form(csrf: str, item: dict, back: str = "/") -> str:
    if item.get("kind") == "delivery":
        quick_ignore = (
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='reconcile_delivery', delivery_id=item['id'])}"
            "<button name=status value=failed>忽略（无需补发）</button></form>"
        )
        manual_sent = (
            "<details class=dlv-more><summary>已确认发出（补录回执）</summary>"
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='reconcile_delivery', delivery_id=item['id'])}"
            "<input type=text name=receipt placeholder='回执编号（确认已发时必填）' maxlength=120>"
            "<button class=primary name=status value=sent>核实已发出</button></form></details>"
        )
        return quick_ignore + manual_sent
    rewake = ("<button name=status value=rewake>重新唤醒 Agent</button>" if item.get("task_id") else "")
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='reconcile_wake', event_id=item['id'])}"
            "<button name=status value=failed>忽略归档</button>"
            f"{rewake}"
            "<button class=primary name=status value=completed>核实已完成</button></form>")


def dismiss_unknown_bulk_form(csrf: str, count: int, back: str = "/") -> str:
    if not csrf or count <= 0:
        return ""
    return (f"<form method=post action='{_ops_action()}' class=inline-act style='margin-left:auto'>"
            f"{_hidden(csrf, back, action='dismiss_unknown_bulk')}"
            f"<button class=muted-btn>一键清理全部（{int(count)} 条）</button></form>")


def project_create_form(csrf: str, back: str = "/projects") -> str:
    return (f"<section class=owner style='margin-bottom:12px'><h2>新建项目</h2>"
            f"{_post(csrf, back, '<input type=text name=title placeholder=项目名称 required maxlength=200><input type=text name=goal placeholder=项目目标（可选） maxlength=400><button class=primary>新建项目</button>', action='create_project')}"
            "</section>")


def project_edit_form(csrf: str, project: dict, back: str = "/projects") -> str:
    opts = "".join(
        f"<option value={k}{' selected' if project.get('state') == k else ''}>{label}</option>"
        for k, label in PROJECT_STATE_LABELS.items())
    inner = (f"<input type=text name=title value='{e(project['title'])}' required maxlength=200>"
             f"<input type=text name=goal value='{e(project.get('goal'))}' placeholder='项目目标' maxlength=400>"
             f"<select name=state aria-label='项目状态'>{opts}</select>"
             "<button>保存项目</button>")
    return (f"<div class=owner><details class=edit><summary>编辑项目 / 改状态</summary>"
            f"{_post(csrf, back, inner, action='update_project', project_id=project['id'])}</details></div>")


def calendar_event_form(csrf: str, projects: list[tuple[str, str]] = (),
                        default_date: str = "", back: str = "/calendar") -> str:
    """Create a dated future event/task right on the calendar page (planned start, soft due, or official DDL)."""
    proj = _project_select(projects) if projects else ""
    priorities = "".join(f"<option value={p}{' selected' if p == 2 else ''}>优先级 {p}</option>" for p in range(5))
    inner = (f"<input type=text name=title placeholder='未来日程 / 待办名称' required maxlength=200>"
             f"<label class=meta>日期 <input type=date name=event_date value='{e(default_date)}' required></label>"
             "<label class=meta>时间 <input type=time name=event_time value='09:00'></label>"
             "<select name=event_kind aria-label='日程类型'>"
             "<option value=planned>计划日程（到点开始）</option>"
             "<option value=official>重要截止（官方 DDL）</option>"
             "<option value=soft>期望完成（Soft Due）</option>"
             "</select>"
             f"{proj}<select name=priority>{priorities}</select>"
             "<input type=text name=next_action placeholder='备注 / 下一步（可选）' maxlength=400>"
             "<label class=meta><input type=checkbox name=with_reminder value=1> 到点发提醒</label>"
             "<button class=primary>添加到日历</button>")
    return _post(csrf, back, inner, action="create_calendar_event")


def schedule_create_form(csrf: str, projects: list[tuple[str, str]] = (), back: str = "/schedules",
                         *, default_start_date: str = "", compact: bool = False) -> str:
    proj = _project_select(projects) if projects else ""
    priorities = "".join(f"<option value={p}{' selected' if p == 2 else ''}>优先级 {p}</option>" for p in range(5))
    # 间隔语义："每 N 个（天/周/月）"，N=1 就是每一个；"每天+2" 读作 "每 2 天一次"。
    cadence_block = (
        "<label class=meta>每"
        "<input type=number name=interval min=1 max=365 value=1 style='width:72px' aria-label='间隔数'>"
        "<select name=frequency aria-label='频率单位'>"
        "<option value=daily>天</option><option value=weekly>周</option><option value=monthly>月</option>"
        "</select>一次</label>")
    inner = (f"<input type=text name=title placeholder='固定周期日程名称（如每周例会、每月缴费）' required maxlength=200>"
             f"{cadence_block}"
             f"<label class=meta>开始日期 <input type=date name=start_local_date value='{e(default_start_date)}' required></label>"
             "<label class=meta>时间 <input type=time name=local_time value='09:00' required></label>"
             f"{proj}<input type=text name=next_action placeholder='默认下一步（可选）' maxlength=400>"
             f"<input type=text name=goal placeholder='默认目标（可选）' maxlength=400>"
             f"<select name=priority>{priorities}</select>"
             "<label class=meta>总次数上限（空=不限）<input type=number name=max_occurrences min=1 max=500 style='width:96px' placeholder='不限'></label>"
             "<label class=meta><input type=checkbox name=due_at_occurrence value=1 checked> 触发时刻记为期望完成</label>"
             "<button class=primary>新建固定日程</button>"
             "<div class=meta style='flex:1 1 100%'>举例：间隔填 2、单位选 周、开始 2026-12-08、时间 09:00，就是从 12 月 8 日起 <b>每 2 周一</b>早上 9 点触发一次。</div>")
    if compact:
        return _post(csrf, back, inner, action="create_schedule")
    return f"<section class=owner style='margin-bottom:12px'><h2>新建周期任务</h2>{_post(csrf, back, inner, action='create_schedule')}</section>"


def schedule_toggle_button(csrf: str, schedule_id: str, active_now: bool, back: str = "/schedules") -> str:
    label = "停用" if active_now else "恢复启用"
    target = "0" if active_now else "1"
    cls = "danger" if active_now else "primary"
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='toggle_schedule', schedule_id=schedule_id, active=target)}"
            f"<button class={cls}>{label}</button></form>")


def watch_create_form(csrf: str, tasks: list[tuple[str, str]], back: str = "/schedules") -> str:
    task_opts = "".join(f"<option value='{e(tid)}'>{e(title)}</option>" for tid, title in tasks)
    kinds = "".join(f"<option value={k}>{lbl}</option>" for k, lbl in WATCH_KIND_LABELS.items())
    inner = (f"<select name=task_id required aria-label='关联任务'><option value=''>选择关联任务</option>{task_opts}</select>"
             f"<select name=source_kind aria-label='监控类型'>{kinds}</select>"
             "<input type=text name=target_ref placeholder='owner/repo@ref 或 owner/repo#123' required maxlength=200>"
             "<input type=text name=expected_value placeholder='期望状态（如 success / merged）' required maxlength=80>"
             "<button class=primary>添加监控</button>")
    return f"<section class=owner style='margin-bottom:12px'><h2>添加外部监控</h2>{_post(csrf, back, inner, action='add_watch')}</section>"


def watch_cancel_button(csrf: str, watch_id: str, task_id: str | None, version: int | None, back: str = "/schedules") -> str:
    extra = {"task_id": task_id, **({"version": version} if version is not None else {})} if task_id else {}
    return (f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='cancel_watch', watch_id=watch_id, **extra)}"
            "<button>停止监控</button></form>")


def deliverable_review_form(csrf: str, deliverable_id: str, task_id: str, version: int, back: str = "/",
                            *, task_state: str = "", draft: bool = False, review_status: str = "none",
                            keep_open: bool = False,
                            compact: bool = False, detail_href: str = "",
                            merge_targets: list[tuple[str, str, str]] = ()) -> str:
    if draft:  # the owner's own draft: accept it, or discard it (no Agent to send back to)
        done_btn = ("<button class=primary name=accept_done value=1>拍板签收并结案</button>"
                    if task_state != "DONE" else "")
        accept_only = (f"<form method=post action='{_ops_action()}' class=inline-act>"
                       f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version)}"
                       f"{done_btn}<button name=status value=ACCEPTED>仅验收通过</button></form>")
        discard = (f"<form method=post action='{_ops_action()}' class=inline-act>"
                   f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, status='REJECTED', discard_draft='1')}"
                   "<input type=text name=reason placeholder='作废原因' required maxlength=500>"
                   "<button class=danger>作废草稿</button></form>")
        return accept_only + discard

    secondary_forms: list[str] = []
    if review_status == "passed" and task_state != "DONE":
        confirm_lbl = "签收本阶段（保留待办）" if keep_open else "确认收货并结案"
        primary_accept = (
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='confirm_deliverable_close', deliverable_id=deliverable_id, task_id=task_id, version=version)}"
            f"<button class=primary>{confirm_lbl}</button></form>"
        )
        if not keep_open:
            secondary_forms.append(
                f"<form method=post action='{_ops_action()}' class=inline-act>"
                f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, _task_state=task_state)}"
                "<button name=status value=ACCEPTED>仅验收通过（不结案）</button></form>"
            )
    elif task_state != "DONE":
        if keep_open:
            primary_accept = (
                f"<form method=post action='{_ops_action()}' class=inline-act>"
                f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, _task_state=task_state)}"
                "<button class=primary name=status value=ACCEPTED>签收本阶段（保留待办）</button></form>"
            )
            secondary_forms.append(
                f"<form method=post action='{_ops_action()}' class=inline-act>"
                f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, _task_state=task_state)}"
                "<button name=accept_done value=1>拍板签收并结案</button></form>"
            )
        else:
            primary_label = "拍板签收并结案" if review_status in ("conditional", "failed") else "验收并完结任务"
            primary_accept = (
                f"<form method=post action='{_ops_action()}' class=inline-act>"
                f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, _task_state=task_state)}"
                f"<button class=primary name=accept_done value=1>{primary_label}</button></form>"
            )
            secondary_forms.append(
                f"<form method=post action='{_ops_action()}' class=inline-act>"
                f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, _task_state=task_state)}"
                "<button name=status value=ACCEPTED>仅验收通过（不结案）</button></form>"
            )
    else:
        primary_accept = (
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version)}"
            "<button class=primary name=status value=ACCEPTED>验收通过</button></form>"
        )

    if review_status != "in_review":
        label = "重新请 Agent 审核" if review_status in ("passed", "conditional", "failed") else "请 Agent 审核"
        secondary_forms.append(
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='request_review', deliverable_id=deliverable_id, task_id=task_id, version=version)}"
            f"<button>{label}</button></form>"
        )
    rework = (f"<form method=post action='{_ops_action()}' class=inline-act>"
              f"{_hidden(csrf, back, action='deliverable_review', deliverable_id=deliverable_id, task_id=task_id, version=version, status='REVIEW_REQUIRED')}"
              "<input type=text name=reason placeholder='打回原因（留空不发）' required maxlength=500>"
              "<button class=danger>打回返工</button></form>")
    detail_link = f"<a class='btn detail-link' href='{e(detail_href)}'>看详情</a>" if detail_href else ""

    # Zero-wake closeout options: merge into a follow-up task OR archive as superseded without waking Agent
    supersede_parts: list[str] = [
        (f"<form method=post action='{_ops_action()}' class=inline-act>"
         f"{_hidden(csrf, back, action='supersede_task', task_id=task_id, version=version)}"
         "<input type=text name=reason placeholder='后续处理说明（可选，例如：已在后续升级覆盖）' maxlength=300>"
         "<button>已由后续处理 · 归档（不拉起 Agent）</button></form>")
    ]
    others = [(cid, title, state) for cid, title, state in (merge_targets or ()) if cid != task_id]
    if others:
        opts = "".join(
            f"<option value='{e(cid)}'>[{e(STATE_LABELS.get(state, state))}] {e(title[:48])}</option>"
            for cid, title, state in others
        )
        supersede_parts.append(
            f"<form method=post action='{_ops_action()}' class=inline-act>"
            f"{_hidden(csrf, back, action='merge_task', task_id=task_id, version=version, retire_deliverables='1')}"
            f"<select name=target_task_id required aria-label='合流目标任务'><option value=''>合流到其他任务…</option>{opts}</select>"
            "<input type=text name=reason placeholder='合流说明（可选）' maxlength=300>"
            "<button>合流并关闭本单</button></form>"
        )
    merge_fold = (
        "<details class=dlv-more><summary>合流 / 已覆盖</summary>"
        f"<div class=dlv-more-body>{''.join(supersede_parts)}</div></details>"
    )
    if compact:
        return f"<div class=dlv-actions>{primary_accept}{rework}{detail_link}{merge_fold}</div>"
    all_more = secondary_forms + supersede_parts
    more_html = (f"<details class=dlv-more><summary>更多操作 / 合流</summary><div class=dlv-more-body>{''.join(all_more)}</div></details>"
                 if all_more else "")
    return f"<div class=dlv-actions>{primary_accept}{rework}{more_html}</div>"


def rework_task_form(csrf: str, task_id: str, version: int, back: str = "/", *, task_state: str = "") -> str:
    done_btn = (f"<form method=post action='{_ops_action()}' class=inline-act>"
                f"{_hidden(csrf, back, action='move', task_id=task_id, version=version, to='DONE', reason='主人验收完成')}"
                "<button class=primary>验收完结 (DONE)</button></form>") if task_state != "DONE" else ""
    btn_label = "重新打开并退回返工 / 唤醒 Agent" if task_state == "DONE" else "打回返工 / 唤醒 Agent"
    rework_btn = (f"<form method=post action='{_ops_action()}' class=inline-act>"
                  f"{_hidden(csrf, back, action='rework_task', task_id=task_id, version=version)}"
                  "<input type=text name=feedback placeholder='退回返工或追加指令（自动唤醒执行 Agent）' required maxlength=800>"
                  f"<button class=danger>{btn_label}</button></form>")
    return f"<div class=review-bar>{done_btn}{rework_btn}</div>"


def quick_add_form(csrf: str, back: str = "/", people: list[tuple[str, str]] = (), recent: list[str] = (),
                   projects: list[tuple[str, str]] = (), executors=(), heartbeats: dict | None = None) -> str:
    """The work page's one-line add: a title and who does it; the rest folds away. Handing it to someone works like
    sending a mail: the task stays on the owner's board in WAITING until that person answers."""
    assign = _who_input(people, recent, "交给谁（可空）", list_id="wb-holders-quick")
    priorities = "".join(f"<option value={p}{' selected' if p == 2 else ''}>优先级 {p}</option>" for p in range(5))
    ask = "<input type=text name=ask placeholder='交给别人/Agent 时：具体要求' maxlength=400>"
    proj = _project_select(projects) if projects else ""
    return (
        f"<div class=quick><form method=post action='{_ops_action()}'>{_hidden(csrf, back, action='create')}"
        "<input type=text name=title placeholder='新建或指派：要做什么' required maxlength=200 aria-label='要做什么'>"
        f"{assign}{_executor_select(executors, heartbeats=heartbeats)}<button class=primary>记下</button>"
        "<details><summary>更多：目标、下一步、截止、项目、状态、焦点</summary><div class=more>"
        f"{ask}<input type=text name=goal placeholder='目标与背景说明（可空）' maxlength=1000>"
        "<input type=text name=next_action placeholder='下一步（可空）' maxlength=400>"
        "<label>计划开始<input type=datetime-local name=planned_start></label>"
        "<label>期望完成<input type=datetime-local name=soft_due></label>"
        "<label>官方截止<input type=date name=official_due></label>"
        f"{proj}<select name=priority>{priorities}</select>"
        "<select name=state><option value=INBOX>先放收件箱</option><option value=READY>待开工</option><option value=DOING>马上做</option></select>"
        "<select name=focus><option value=''>不设焦点</option><option value=NOW>设为 NOW</option>"
        "<option value=NEXT1>设为 NEXT1</option><option value=NEXT2>设为 NEXT2</option></select>"
        "</div></details></form></div>")


def _post(csrf: str, back: str, inner: str, **fields) -> str:
    return f"<form method=post action='{_ops_action()}'>{_hidden(csrf, back, **fields)}{inner}</form>"


def task_panel(csrf: str, task: dict, focus_slot: str | None, tz: ZoneInfo) -> str:
    """Moves allowed from the task's state (WAITING is left out: it needs a dependency, which the work bot
    or the companion records), focus slots, editing and a progress note. Closing, reopening and blocking ask for a reason."""
    tid, version, state = task["id"], task["version"], task["state"]
    back = f"/task/{tid}"
    common = {"task_id": tid, "version": version}
    moves = sorted(TRANSITIONS.get(state, ()) - {"WAITING"}, key=list(STATE_LABELS).index)
    if state == "WAITING" and task.get("open_dependencies"):
        moves = [m for m in moves if m not in ("READY", "DOING")]  # "收回自己做" also ends the wait
    closed = state in ("DONE", "CANCELLED")
    needs_reason = moves if closed else [m for m in moves if m in ("DONE", "CANCELLED", "BLOCKED")]
    plain = [m for m in moves if m not in needs_reason]

    buttons = "".join(_post(csrf, back, f"<button>改为{STATE_LABELS[m]}</button>", action="move", to=m, **common)
                      for m in plain)
    reasoned = ""
    if needs_reason:
        options = "".join(f"<option value={m}>{('重新打开为' if closed else '') + STATE_LABELS[m]}</option>"
                          for m in needs_reason)
        extra = {"reopen": "1"} if closed else {}
        waive = ("<label class=waive><input type=checkbox name=waive_acceptance value=1>"
                 "交付物未验收也直接完结（原因即豁免理由）</label>") if "DONE" in needs_reason and not closed else ""
        reasoned = _post(csrf, back, f"<select name=to>{options}</select>"
                                     "<input type=text name=reason placeholder='原因（必填）' required maxlength=400>"
                                     f"{waive}<button class=danger>确定</button>", action="move", **common, **extra)
    focus = "".join(_post(csrf, back, f"<button{' class=primary' if focus_slot == slot else ''}>{slot}</button>",
                          action="focus", slot=slot, task_id=tid) for slot in ("NOW", "NEXT1", "NEXT2"))
    if focus_slot:
        focus += _post(csrf, back, "<button>取消焦点</button>", action="unfocus", slot=focus_slot)
    if closed:
        return (f"<section class=owner><h2>我来处理</h2>{reasoned}</section>")
    priorities = "".join(f"<option value={p}{' selected' if p == task.get('priority') else ''}>优先级 {p}</option>"
                         for p in range(5))
    delay = _delay_options()
    official_val = (task.get("official_due_local") or _utc_to_input(task.get("official_due_at"), tz))[:10]
    proj_select = _project_select(task.get("projects", ()), task.get("project_id"), "未归入项目") if task.get("projects") else ""
    cur_sk = (task.get("step_kind") or "deliverable").strip().lower()
    sk_opts = "".join(
        f"<option value={k}{' selected' if cur_sk == k else ''}>{e(lbl)}</option>"
        for k, lbl in STEP_KIND_LABELS.items()
    )
    sk_select = f"<select name=step_kind aria-label='任务层级'>{sk_opts}</select>"
    extra_edit = {"has_project": "1"} if task.get("projects") else {}
    edit = "<details class=edit><summary>修改标题、下一步、计划、截止、项目、优先级</summary>" + _post(csrf, back,
                 f"<input type=text name=title value='{e(task['title'])}' required maxlength=200>"
                 f"<input type=text name=next_action value='{e(task.get('next_action'))}' placeholder='下一步' maxlength=400>"
                 f"<label class=meta>计划开始 <input type=datetime-local name=planned_start value='{_utc_to_input(task.get('planned_start_at'), tz)}'></label>"
                 f"<label class=meta>期望完成 <input type=datetime-local name=soft_due value='{_utc_to_input(task.get('soft_due_at'), tz)}'></label>"
                 f"<label class=meta>官方截止 <input type=date name=official_due value='{e(official_val)}'></label>"
                 f"{proj_select}{sk_select}<select name=priority>{priorities}</select>"
                 f"<select name=delay_kind><option value=''>（往后推时选原因）</option>{delay}</select>"
                 "<input type=text name=reason placeholder='往后推的原因' maxlength=400>"
                 "<button>保存修改</button>", action="edit", prev_official_due=official_val, **extra_edit, **common) + "</details>"
    # One form for "where it stands now": the note, the next step and (optionally) the state, as the work bot
    # does it from chat. The note doubles as the reason a close or block needs.
    state_opts = "".join(f"<option value={m}>改为{STATE_LABELS[m]}</option>" for m in moves)
    progress = _post(csrf, back,
                     "<input type=text name=text placeholder='记一笔进展（对方的回复也记在这）' required maxlength=1000>"
                     f"<input type=text name=next_action value='{e(task.get('next_action'))}' placeholder='下一步（改了就更新）' maxlength=400>"
                     f"<select name=to aria-label='状态'><option value=''>状态不变（{STATE_LABELS.get(state, state)}）</option>{state_opts}</select>"
                     "<button class=primary>记下</button>",
                     action="progress", prev_next_action=task.get("next_action") or "", **common)
    open_deps = ",".join(d["id"] for d in task.get("open_dependencies", []))
    holder = task.get("holder")
    responsibility = task.get("responsibility") or {}
    from_agent = responsibility.get("status") in ("active", "paused") and responsibility.get("current_executor_id") in dict(task.get("executors", ()))
    hand = _post(csrf, back,
                 _who_input(task.get("people", ()), task.get("recent", ()), "交给谁", list_id="wb-holders-hand") +
                 _executor_select(task.get("executors", ()), heartbeats=task.get("heartbeats")) +
                 "<label class=meta style='display:inline-flex;align-items:center;gap:4px'>"
                 "<input type=checkbox name=pin_executor value=1> 仅限该执行器（不可用时不切流）</label>" +
                 "<input type=text name=ask placeholder='要对方做什么（可空）' maxlength=400>"
                 f"<button class=primary>{'改交给他' if holder else '交给他'}</button>",
                 action="handoff", state=state, cancel=open_deps, title=task["title"], from_executor=int(from_agent), **common)
    take = (_post(csrf, back, "<button>收回自己做</button>", action="takeback", cancel=open_deps,
                  from_executor=int(from_agent), **common) if (state == "WAITING" and open_deps) or from_agent else "")
    who = (f"<div class=meta>现在在 {e(holder)} 手上</div>" if holder else "<div class=meta>交给别人（任何名字都行，不必是成员）</div>")

    team = task.get("team") or []
    owner_id = task.get("owner_id") or ""
    recips = "".join(
        f"<option value='{e(pid)}'{' selected' if pid == owner_id else ''}>{e(name)}</option>"
        for pid, name in team)
    rem_kinds = "".join(f"<option value={k}>{lbl}</option>" for k, lbl in REMINDER_KIND_LABELS.items())
    rem_form = "<details class=edit><summary>设提醒 / 定期追问</summary>" + _post(
        csrf, back,
        f"<label class=meta>提醒时间 <input type=datetime-local name=local_at required></label>"
        f"<select name=kind aria-label='提醒类型'>{rem_kinds}</select>"
        f"{f'<select name=recipient_id aria-label=提醒谁>{recips}</select>' if recips else ''}"
        "<input type=number name=repeat_every_days min=1 max=90 placeholder='每隔几天重复（可空）'>"
        "<input type=number name=max_repeats min=1 max=20 placeholder='最多次数（可空）'>"
        "<button>设提醒</button>",
        action="set_reminder", **common) + "</details>"

    all_people = task.get("all_members") or task.get("people", ())
    other_opts = "".join(
        f"<option value='{e(pid)}'>{e(name)}</option>"
        for pid, name in all_people if pid != owner_id)
    dir_opts = "<option value=owner_owes>我欠对方</option>" + ("<option value=owed_to_owner>对方欠我</option>" if other_opts else "")
    other_select = f"<select name=other_id aria-label='对方'><option value=''>对方（可空）</option>{other_opts}</select>" if other_opts else ""
    com_form = "<details class=edit><summary>记一笔承诺</summary>" + _post(
        csrf, back,
        f"<select name=direction aria-label='承诺方向'>{dir_opts}</select>{other_select}"
        "<input type=text name=promise_text placeholder='答应了什么事' required maxlength=400>"
        "<label class=meta>截止 <input type=date name=due_local></label>"
        "<button>记下承诺</button>",
        action="record_commitment", owner_id=owner_id, **common) + "</details>"

    dlv_form = "<details class=edit><summary>登记交付物</summary>" + _post(
        csrf, back,
        "<input type=text name=title placeholder='交付物名称' required maxlength=200>"
        "<input type=text name=artifact_ref placeholder='文件/链接/编号' required maxlength=400>"
        "<button>登记</button>",
        action="register_deliverable", **common) + "</details>"

    w_kinds = "".join(f"<option value={k}>{lbl}</option>" for k, lbl in WATCH_KIND_LABELS.items())
    dep_sel = ""
    if task.get("open_dependencies"):
        dep_opts = "".join(f"<option value='{e(d['id'])}'>{e(d['awaited_outcome'])}</option>"
                           for d in task["open_dependencies"])
        dep_sel = f"<select name=dependency_id aria-label='解除关联等待'><option value=''>仅记录事件（不绑等待）</option>{dep_opts}</select>"
    watch_form = "<details class=edit><summary>添加外部监控 (GitHub CI / PR)</summary>" + _post(
        csrf, back,
        f"<select name=source_kind aria-label='监控类型'>{w_kinds}</select>"
        "<input type=text name=target_ref placeholder='owner/repo@ref 或 owner/repo#123' required maxlength=200>"
        "<input type=text name=expected_value placeholder='期望值（如 success / merged）' required maxlength=80>"
        f"{dep_sel}<button>加监控</button>",
        action="add_watch", **common) + "</details>"

    resp = task.get("responsibility")
    resp_controls = ""
    if resp and resp.get("status") in ("active", "paused"):
        if resp["status"] == "active":
            resp_controls = _post(csrf, back, "<input type=text name=reason placeholder='暂停或撤回原因（可选）' maxlength=400>"
                                              "<button name=status value=paused>暂停委托</button>"
                                              "<button class=danger name=status value=revoked>撤回委托</button>",
                                  action="responsibility_status", **common)
        else:
            resp_controls = _post(csrf, back, "<input type=text name=reason placeholder='恢复或撤回原因（可选）' maxlength=400>"
                                              "<button class=primary name=status value=active>恢复委托</button>"
                                              "<button class=danger name=status value=revoked>撤回委托</button>",
                                  action="responsibility_status", **common)
        resp_controls = f"<div class=meta>委托控制</div>{resp_controls}"

    merge_btn = merge_duplicate_progress_form(csrf, tid, back=back)
    merge_task = ""
    if state != "CANCELLED":
        merge_task = merge_task_form(csrf, tid, task["version"], task.get("merge_targets") or [], back=back)
    return (f"<section class=owner><h2>处理</h2>{progress}{who}{hand}<div class=row>{take}{buttons}</div>"
            f"<div class=meta>焦点</div><div class=row>{focus}</div>{resp_controls}{edit}{rem_form}{com_form}{dlv_form}{watch_form}"
            f"<div class=meta style='margin-top:8px'>记录整理</div><div class=row>{merge_btn}</div>{merge_task}</section>")


def _holder_of(form: dict, people: dict[str, str] | None) -> tuple[str | None, str] | None:
    """(member id or None, name) from the form: `assign_to` (a member id) or `holder` (any name; a member's name
    counts as that member)."""
    people = people or {}
    to = (form.get("assign_to") or "").strip()
    if to:
        if to not in people:
            raise InvalidOperation("只能指派给工作区里的人", field="assign_to")
        return to, people[to]
    name = (form.get("holder") or "").strip()[:80]
    if not name:
        return None
    member = next((pid for pid, n in people.items() if n == name), None)
    return member, name


def _hand_to(holder, task_ref: str, title: str, ask: str, base: dict, transition_ref: str, *,
             already_waiting: bool = False) -> list[dict]:
    """Wait on `holder`. A member also gets a request (sent once a bot is connected); anyone else is just a name."""
    member, name = holder
    wait = {"op": "add_dependency", "ref": "wait", "task_id": task_ref, "kind": "external_response",
            "awaited_outcome": f"{name}{'回复' if member else '那边办好'}" + (f"：{ask}" if ask else ""),
            "holder_name": name, **base, "reason": f"交给{name}"}
    if member:
        wait["responsible_principal_id"] = member
    ops = [wait]
    if member:
        message = "\n".join(filter(None, [f"有件事想请你处理：{title}" if title else "有件事想请你处理", ask,
                                           "（直接回复这条消息就好）"]))
        ops.append({"op": "request_human_action", "task_id": task_ref, "assignee_principal_id": member,
                    "request_kind": "execution", "title": title or name, "message": message, "urgency": "notify",
                    "dependency_id": "$wait", "request": {"ask": ask} if ask else {}, **base, "reason": f"交给{name}"})
    if not already_waiting:
        ops.append({"op": "transition", "task_id": transition_ref, "to": "WAITING", **base, "reason": f"等{name}"})
    return ops


def notice(query: dict) -> str:
    if query.get("err"):
        return f"<div class='notice bad'>没有执行：{e(query['err'])}</div>"
    if query.get("ok"):
        return f"<div class='notice good'>{e(query['ok'])}</div>"
    return ""


def operations(form: dict, tz: ZoneInfo, people: dict[str, str] | None = None,
               *, owner_id: str | None = None, executors=None) -> tuple[list[dict], str]:
    """A submitted form -> (TaskService operations, message on success). `people`: assignable id -> name."""
    action = form.get("action")
    ref = f"owner-web:{form.get('nonce', '')}"
    base = {"evidence_type": "explicit_user", "source_ref": ref}
    reason = (form.get("reason") or "").strip()
    version = int(form["version"]) if form.get("version", "").isdigit() else None
    receiver = (form.get("executor_id") or "").strip()
    if action in ("create", "handoff"):
        holder_name = (form.get("holder") or "").strip()
        enrolled = executors or {}
        if not receiver and holder_name and holder_name not in (people or {}).values():
            matches = [pid for pid, name in enrolled.items() if name == holder_name]
            if len(matches) > 1:
                raise InvalidOperation("有重名的 Agent，请在执行人列表里选择")
            if matches:
                receiver = matches[0]
                form = dict(form, holder="")
        if receiver and (receiver not in enrolled or form.get("holder", "").strip() or form.get("assign_to")):
            raise InvalidOperation("请指定一位已接入的 Agent，或单独填写其他接手人")
    def delegate(task_id):
        from .executors import REPORT_WORK_CLASS
        wclass = (form.get("work_class") or "").strip() or REPORT_WORK_CLASS
        alevel = (form.get("autonomy_level") or "").strip() or "agent_supervised"
        return {"op": "assign_responsibility", "task_id": task_id, "executor_id": receiver, "work_class": wclass,
                "autonomy_level": alevel, "allowed_actions": [],
                "pin_executor": form.get("pin_executor") == "1",
                **base, "reason": "主人指派执行 Agent"}
    if action == "create":
        op = {"op": "create_task", "ref": "new", "title": form.get("title", ""), "state": form.get("state") or "READY",
              "priority": int(form.get("priority") or 2), **base, "reason": "主人在网页工作台新建"}
        if (form.get("goal") or "").strip():
            op["goal"] = form["goal"].strip()
        if form.get("next_action"):
            op["next_action"] = form["next_action"]
        if form.get("project_id"):
            op["project_id"] = form["project_id"]
        if form.get("step_kind") in STEP_KIND_LABELS:
            op["step_kind"] = form["step_kind"]
        planned = _local_input_to_utc(form.get("planned_start", ""), tz)
        if planned:
            op["planned_start_at"] = planned
        due = _local_input_to_utc(form.get("soft_due", ""), tz)
        if due:
            op["soft_due_at"] = due
        ops = [op]
        official = (form.get("official_due") or "").strip()
        if official:
            ops.append({"op": "set_official_due", "task_id": "$new", "local": official, **base,
                        "reason": "主人在网页工作台设置官方截止"})
        holder = _holder_of(form, people)
        if receiver:
            op["state"] = "READY"
            if form.get("ask", "").strip():
                op["next_action"] = "\n".join(filter(None, (op.get("next_action"), form["ask"].strip())))
            ops.append(delegate("$new"))
        if holder:
            op["state"] = "READY"
            ops += _hand_to(holder, "$new", op["title"].strip(), (form.get("ask") or "").strip(), base, "$new")
        if form.get("focus") in ("NOW", "NEXT1", "NEXT2"):
            ops.append({"op": "set_focus", "slot": form["focus"], "task_id": "$new", **base, "reason": "主人设焦点"})
        return ops, (f"已指派给{executors[receiver]}" if receiver else f"已新建，交给{holder[1]}" if holder else "已新建")
    if action in ("handoff", "takeback"):
        tid = form.get("task_id")
        active_executor = form.get("from_executor") == "1"
        cancels = [d for d in (form.get("cancel") or "").split(",") if d]
        ops = [{"op": "resolve_dependency", "dependency_id": d, "resolution": "cancelled", **base,
                "reason": "改交给别人" if action == "handoff" else "主人收回自己做"} for d in cancels]
        if receiver:
            if form.get("state") in ("DONE", "CANCELLED"):
                raise InvalidOperation("请先重新打开任务")
            if form.get("state") in ("INBOX", "WAITING"):
                ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": "交给执行 Agent"})
            if form.get("ask", "").strip():
                ops.append({"op": "patch_task", "task_id": tid, "fields": {"next_action": form["ask"].strip()}, **base})
            ops.append(delegate(tid))
            ops[0]["expected_version"] = version
            return ops, f"已指派给{executors[receiver]}"
        if active_executor:
            ops.append({"op": "set_responsibility_status", "task_id": tid, "status": "revoked", **base,
                        "reason": "主人收回或改交给其他人"})
        if action == "takeback":
            if not cancels and not active_executor:
                raise InvalidOperation("这件事没有在等别人", field="cancel")
            if cancels:
                ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": "主人收回自己做"})
            ops[0]["expected_version"] = version
            return ops, "已收回，由你自己做"
        holder = _holder_of(form, people)
        if not holder:
            raise InvalidOperation("写上交给谁", field="holder")
        state = form.get("state")
        if state == "INBOX":
            ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": f"交给{holder[1]}"})
        ops += _hand_to(holder, tid, form.get("title") or "", (form.get("ask") or "").strip(), base, tid,
                        already_waiting=(state == "WAITING"))
        ops[0]["expected_version"] = version
        return ops, f"已交给{holder[1]}"
    if action == "move":
        target = form.get("to")
        if (target in ("DONE", "CANCELLED", "BLOCKED") or form.get("reopen")) and not reason:
            raise InvalidOperation("完成、取消、阻塞或重新打开要写原因", field="reason")
        op = {"op": "transition", "task_id": form.get("task_id"), "expected_version": version, "to": target, **base,
              "reason": reason or f"主人改为 {STATE_LABELS.get(target, target)}"}
        if target == "DONE" and form.get("waive_acceptance") == "1":
            op["waive_acceptance"] = reason or "主人确认无需验收交付物"
        return [op], f"已改为{STATE_LABELS.get(target, target)}"
    if action == "focus":
        return [{"op": "set_focus", "slot": form.get("slot"), "task_id": form.get("task_id"), **base,
                 "reason": "主人设焦点"}], f"已设为 {form.get('slot')}"
    if action == "unfocus":
        return [{"op": "set_focus", "slot": form.get("slot"), "task_id": None, **base, "reason": "主人取消焦点"}], "已取消焦点"
    if action == "edit":
        tid = form.get("task_id")
        fields = {"title": form.get("title", ""), "next_action": form.get("next_action") or None,
                  "priority": int(form.get("priority") or 2),
                  "planned_start_at": _local_input_to_utc(form.get("planned_start", ""), tz),
                  "soft_due_at": _local_input_to_utc(form.get("soft_due", ""), tz)}
        if form.get("has_project") == "1" or "project_id" in form:
            fields["project_id"] = form.get("project_id") or None
        if form.get("step_kind") in STEP_KIND_LABELS:
            fields["step_kind"] = form["step_kind"]
        prev_official = (form.get("prev_official_due") or "").strip()
        new_official = (form.get("official_due") or "").strip()
        if prev_official and not new_official:
            fields["official_due_at"] = None
        op = {"op": "patch_task", "task_id": tid, "expected_version": version, "fields": fields, **base,
              "reason": reason or "主人在网页工作台修改"}
        if form.get("delay_kind"):
            op["delay_kind"] = form["delay_kind"]
        ops = [op]
        if new_official and new_official != prev_official:
            off_op = {"op": "set_official_due", "task_id": tid, "local": new_official, **base,
                      "reason": reason or "主人在网页工作台修改官方截止"}
            if form.get("delay_kind"):
                off_op["delay_kind"] = form["delay_kind"]
            ops.append(off_op)
        return ops, "已保存"
    if action == "adopt_soft_due":
        tid = form.get("task_id")
        utc = _local_input_to_utc(form.get("soft_due", ""), tz)
        if not utc:
            raise InvalidOperation("缺少目标期望时间", field="soft_due")
        target_date = (form.get("target_date") or form.get("soft_due", "")[:10]).strip()
        return [{"op": "patch_task", "task_id": tid, "expected_version": version,
                 "fields": {"soft_due_at": utc}, **base,
                 "reason": f"采纳排期建议：期望完成提前到 {target_date}"}], f"已将期望完成改到 {target_date}"
    if action == "create_project":
        op = {"op": "create_project", "title": form.get("title", ""), **base, "reason": "主人在网页工作台新建项目"}
        if form.get("goal"):
            op["goal"] = form["goal"]
        return [op], "已新建项目"
    if action == "update_project":
        return [{"op": "update_project", "project_id": form.get("project_id"), "title": form.get("title", ""),
                 "goal": form.get("goal", ""), "state": form.get("state", "active"), **base,
                 "reason": "主人在网页工作台更新项目"}], "已更新项目"
    if action == "resolve_dep":
        tid = form.get("task_id")
        why = reason or "主人在网页工作台确认等待已解决"
        ops = [{"op": "resolve_dependency", "task_id": tid, "expected_version": version,
                "dependency_id": form.get("dependency_id"), "resolution": "resolved", **base, "reason": why}]
        if form.get("auto_ready") == "1":
            ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": why})
        return ops, "等待已解决"
    if action == "set_reminder":
        local_at = (form.get("local_at") or "").strip()
        if not local_at:
            raise InvalidOperation("请选择提醒时间", field="local_at")
        op = {"op": "set_reminder", "task_id": form.get("task_id"), "expected_version": version,
              "local_at": local_at, "kind": form.get("kind") or "followup", **base,
              "reason": "主人在网页工作台设提醒"}
        if form.get("recipient_id"):
            op["recipient_principal_id"] = form["recipient_id"]
        every, repeats = (form.get("repeat_every_days") or "").strip(), (form.get("max_repeats") or "").strip()
        if every or repeats:
            if not (every.isdigit() and (not repeats or repeats.isdigit())):
                raise InvalidOperation("重复天数和次数必须是正整数", field="repeat_every_days")
            op["repeat_every_days"] = int(every)
            op["max_repeats"] = int(repeats or "3")
        return [op], "已设置提醒"
    if action == "cancel_reminder":
        return [{"op": "cancel_reminder", "task_id": form.get("task_id"), "expected_version": version,
                 "reminder_id": form.get("reminder_id"), **base, "reason": "主人在网页工作台取消提醒"}], "已取消提醒"
    if action == "record_commitment":
        owner_pid = (form.get("owner_id") or owner_id or "").strip()
        direction = form.get("direction") or "owner_owes"
        other_id = (form.get("other_id") or "").strip() or None
        if direction == "owed_to_owner":
            if not other_id:
                raise InvalidOperation("别人欠我时要选对方是谁", field="other_id")
            promisor_id, promisee_id = other_id, owner_pid
        else:
            promisor_id, promisee_id = owner_pid, other_id
        op = {"op": "record_commitment", "task_id": form.get("task_id"), "expected_version": version,
              "promisor_id": promisor_id, "promisee_id": promisee_id,
              "promise_text": form.get("promise_text", ""), **base, "reason": "主人在网页工作台记承诺"}
        if (form.get("due_local") or "").strip():
            op["due_local"] = form["due_local"].strip()
        return [op], "已记下承诺"
    if action == "commitment_status":
        status = form.get("status", "")
        return [{"op": "update_commitment", "task_id": form.get("task_id"), "expected_version": version,
                 "commitment_id": form.get("commitment_id"), "status": status, **base,
                 "reason": f"主人在网页工作台更新承诺状态：{status}"}], "已更新承诺"
    if action == "register_deliverable":
        return [{"op": "register_deliverable", "task_id": form.get("task_id"), "expected_version": version,
                 "title": form.get("title", ""), "artifact_ref": form.get("artifact_ref", ""), **base,
                 "reason": "主人在网页工作台登记交付物"}], "已登记交付物"
    if action == "confirm_deliverable_close":
        tid = form.get("task_id")
        did = (form.get("deliverable_id") or "").strip()
        op = {"op": "owner_confirm_and_close", "deliverable_id": did, **base,
              "reason": reason or "老板确认合规交付并结案"}
        if tid:
            op["task_id"] = tid
        if version is not None:
            op["expected_version"] = version
        return [op], "已确认收货并结案"
    if action == "deliverable_review":
        tid = form.get("task_id")
        did = (form.get("deliverable_id") or "").strip()
        accept_done = form.get("accept_done") == "1"
        status = "ACCEPTED" if accept_done else (form.get("status") or "").strip()
        if status not in ("ACCEPTED", "REVIEW_REQUIRED", "REJECTED", "ACKNOWLEDGED"):
            raise InvalidOperation("不支持的验收操作", field="status")
        why = reason or ("主人验收通过" if status == "ACCEPTED" else "主人退回返工")
        if status in ("REVIEW_REQUIRED", "REJECTED") and not reason:
            raise InvalidOperation("退回返工时请填写修改意见", field="reason")
        ops = [{"op": "update_deliverable", "task_id": tid, "expected_version": version,
                "deliverable_id": did, "status": status, **base, "reason": why}]
        if accept_done:
            if form.get("_task_state") == "DONE":
                return ops, "交付物已验收通过（任务已完结）"
            ops.append({"op": "transition", "task_id": tid, "to": "DONE", **base, "reason": why})
            return ops, "已验收通过并完结任务"
        if status == "ACCEPTED":
            if form.get("_task_state") == "WAITING":
                ops.append({"op": "transition", "task_id": tid, "to": "READY", **base,
                            "reason": "验收本阶段交付物，任务保留为待办"})
                return ops, "阶段交付物已验收，任务已切回待办"
            return ops, "交付物已验收通过"
        if status == "REJECTED" and form.get("discard_draft") == "1":
            return ops, "草稿已作废"
        return ops, "已退回返工，若已指派 Agent 将自动唤醒修改"
    if action == "request_review":
        tid = form.get("task_id")
        did = (form.get("deliverable_id") or "").strip()
        op = {"op": "request_deliverable_review", "task_id": tid, "expected_version": version,
              "deliverable_id": did, **base, "reason": reason or "主人手动发起独立 Agent 审核"}
        if (form.get("reviewer_id") or "").strip():
            op["reviewer_id"] = form["reviewer_id"].strip()
        return [op], "已派给审核 Agent，完成后会通知你确认"
    if action == "rework_task":
        tid = form.get("task_id")
        feedback = (form.get("feedback") or reason).strip()
        if not feedback:
            raise InvalidOperation("请填写返工意见或追加指令", field="feedback")
        return [{"op": "rework_task", "task_id": tid, "expected_version": version,
                 "feedback": feedback, **base, "reason": feedback}], "已发送返工意见并唤醒 Agent"
    if action == "redact_event":
        why = reason
        if not why:
            raise InvalidOperation("请填写删除理由", field="reason")
        return [{"op": "redact_event", "event_id": form.get("event_id", ""),
                 **base, "reason": why}], "已删除这条记录"
    if action == "revise_event":
        text = (form.get("text") or "").strip()
        if not text:
            raise InvalidOperation("编辑后的文本不能为空", field="text")
        if not reason:
            raise InvalidOperation("请填写修改原因", field="reason")
        return [{"op": "revise_event", "event_id": form.get("event_id", ""), "text": text,
                 **base, "reason": reason}], "已更新这条记录"
    if action == "merge_duplicate_progress":
        return [{"op": "merge_duplicate_progress", "task_id": form.get("task_id", ""),
                 **base, "reason": reason or "合并重复的进展记录"}], "已合并重复的进展"
    if action == "merge_task":
        target_id = (form.get("target_task_id") or "").strip()
        if not target_id:
            raise InvalidOperation("请选择要并入的目标任务", field="target_task_id")
        retire = form.get("retire_deliverables") == "1"
        op_merge: dict[str, object] = {
            "op": "merge_tasks", "task_id": form.get("task_id", ""), "expected_version": version,
            "target_task_id": target_id, **base, "reason": reason or "主人在工作台合流任务",
        }
        if retire:
            op_merge["retire_deliverables"] = True
        msg = "已合流到目标任务并归档本单（未拉起 Agent）" if retire else "已将任务合并到目标任务"
        return [op_merge], msg
    if action == "supersede_task":
        return [{"op": "supersede_task", "task_id": form.get("task_id", ""), "expected_version": version,
                 **base, "reason": reason or "已由后续处理覆盖，直接归档"}], "已归档关闭（未拉起 Agent）"
    if action == "defer_later":
        tid = form.get("task_id")
        why = reason or "主人标记为之后做，暂移出当前焦点"
        fields: dict[str, object] = {"priority": 4}
        op_patch: dict[str, object] = {"op": "patch_task", "task_id": tid, "expected_version": version,
                                       "fields": fields, **base, "reason": why}
        if form.get("has_soft_due") == "1":
            fields["soft_due_at"] = None
            op_patch["delay_kind"] = "reprioritized"
        ops: list[dict] = [op_patch]
        slot = (form.get("slot") or "").strip()
        if slot in ("NEXT1", "NEXT2"):
            ops.append({"op": "set_focus", "slot": slot, "task_id": None, **base, "reason": why})
        if form.get("state") == "DOING":
            ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": why})
        return ops, "已降级到「之后再做」"
    if action == "restore_later":
        tid = form.get("task_id")
        return [{"op": "patch_task", "task_id": tid, "expected_version": version,
                 "fields": {"priority": 2}, **base, "reason": reason or "主人恢复到待办列表"}], "已恢复到接下来列表"
    if action == "create_calendar_event":
        title = (form.get("title") or "").strip()
        ev_date = (form.get("event_date") or "").strip()
        ev_time = (form.get("event_time") or "09:00").strip() or "09:00"
        ev_kind = (form.get("event_kind") or "planned").strip()
        if not title:
            raise InvalidOperation("请填写日程名称", field="title")
        if not ev_date or len(ev_date) != 10:
            raise InvalidOperation("请选择有效日期", field="event_date")
        local_dt = f"{ev_date}T{ev_time}"
        at_utc = _local_input_to_utc(local_dt, tz)
        if not at_utc:
            raise InvalidOperation("请选择有效的日期与时间", field="event_date")
        op_create: dict[str, object] = {
            "op": "create_task", "ref": "ev", "title": title, "state": "READY",
            "priority": int(form.get("priority") or 2),
            "next_action": (form.get("next_action") or "").strip(),
            **base, "reason": f"主人在日历设定未来日程（{ev_date}）",
        }
        if (form.get("project_id") or "").strip():
            op_create["project_id"] = form["project_id"].strip()
        if ev_kind == "soft":
            op_create["soft_due_at"] = at_utc
        elif ev_kind != "official":
            op_create["planned_start_at"] = at_utc
        ops_cal: list[dict] = [op_create]
        if ev_kind == "official":
            ops_cal.append({
                "op": "set_official_due", "task_id": "$ev",
                "local": local_dt if (form.get("event_time") or "").strip() else ev_date,
                **base, "reason": f"主人在日历设定官方截止（{ev_date}）",
            })
        if form.get("with_reminder") == "1":
            ops_cal.append({
                "op": "set_reminder", "task_id": "$ev",
                "local_at": local_dt, "kind": "checkin",
                **base, "reason": f"日历日程提醒（{ev_date}）",
            })
        return ops_cal, f"已添加到日历（{ev_date}）"
    if action == "create_schedule":
        interval_raw = (form.get("interval") or "1").strip()
        if not interval_raw.isdigit() or int(interval_raw) < 1:
            raise InvalidOperation("间隔必须是正整数", field="interval")
        tpl = {"priority": int(form.get("priority") or 2),
               "due_at_occurrence": form.get("due_at_occurrence") == "1"}
        if (form.get("goal") or "").strip():
            tpl["goal"] = form["goal"].strip()
        if (form.get("next_action") or "").strip():
            tpl["next_action"] = form["next_action"].strip()
        if (form.get("project_id") or "").strip():
            tpl["project_id"] = form["project_id"].strip()
        op = {"op": "create_schedule", "title": form.get("title", ""), "frequency": form.get("frequency") or "",
              "interval": int(interval_raw), "local_time": (form.get("local_time") or "").strip(),
              "start_local_date": (form.get("start_local_date") or "").strip(), "template": tpl, **base,
              "reason": "主人在网页工作台建周期任务"}
        max_occ = (form.get("max_occurrences") or "").strip()
        if max_occ:
            if not max_occ.isdigit() or int(max_occ) < 1:
                raise InvalidOperation("总次数上限必须是正整数", field="max_occurrences")
            op["max_occurrences"] = int(max_occ)
        return [op], "已新建周期任务"
    if action == "toggle_schedule":
        active = form.get("active") == "1"
        return [{"op": "set_schedule_active", "schedule_id": form.get("schedule_id"), "active": active,
                 **base, "reason": "主人在网页工作台启用周期" if active else "主人在网页工作台停用周期"}], (
            "已启用周期任务" if active else "已停用周期任务")
    if action == "add_watch":
        op = {"op": "add_watch", "task_id": form.get("task_id"), "expected_version": version,
              "source_kind": form.get("source_kind", ""), "target_ref": form.get("target_ref", ""),
              "expected_value": form.get("expected_value", ""), **base, "reason": "主人在网页工作台加外部监控"}
        if (form.get("dependency_id") or "").strip():
            op["dependency_id"] = form["dependency_id"].strip()
        return [op], "已添加外部监控"
    if action == "cancel_watch":
        return [{"op": "cancel_watch", "watch_id": form.get("watch_id"),
                 **({"task_id": form["task_id"], "expected_version": version} if form.get("task_id") else {}),
                 **base, "reason": "主人在网页工作台停止外部监控"}], "已停止监控"
    if action == "responsibility_status":
        status = form.get("status", "")
        why = reason or {"paused": "主人在网页工作台暂停委托", "active": "主人在网页工作台恢复委托",
                         "revoked": "主人在网页工作台撤回委托"}.get(status, "主人在网页工作台更新委托")
        return [{"op": "set_responsibility_status", "task_id": form.get("task_id"), "expected_version": version,
                 "status": status, **base, "reason": why}], "已更新委托状态"
    if action == "human_reply":
        reply = (form.get("reply") or "").strip()
        status = form.get("status") or "completed"
        op = {"op": "respond_human_action", "human_action_id": form.get("human_action_id"), "status": status,
              "response": {"text": reply} if reply else {}, **base,
              "reason": reply or ("主人确认处理" if status == "completed" else "主人拒绝")}
        return [op], ("已确认处理" if status == "completed" else "已拒绝请求")
    if action == "progress":
        tid, text = form.get("task_id"), (form.get("text") or "").strip()
        ops = [{"op": "append_progress", "task_id": tid, "expected_version": version,
                "text": text, **base, "reason": "主人记进展"}]
        said = ["已记下"]
        # Fields absent from the form (older pages) mean "leave as is".
        if "next_action" in form or "prev_next_action" in form:
            new_next = (form.get("next_action") or "").strip()
            if new_next != (form.get("prev_next_action") or "").strip():
                ops.append({"op": "patch_task", "task_id": tid, "fields": {"next_action": new_next or None},
                            **base, "reason": "主人记进展时更新下一步"})
                said.append("下一步已更新")
        target = (form.get("to") or "").strip()
        if target:
            ops.append({"op": "transition", "task_id": tid, "to": target, **base, "reason": text or "主人记进展"})
            said.append(f"已改为{STATE_LABELS.get(target, target)}")
        return ops, "，".join(said)
    raise InvalidOperation("unknown action", field="action")


def apply_human_request_ops(req_row, task_row, form: dict, resp_row=None) -> tuple[list[dict], str]:
    """Build atomic operations to respond to a decision/import human request and apply its proposed changes."""
    if not req_row["task_id"] or task_row is None:
        raise InvalidOperation("这条待办没有关联任务，请直接点确认处理", field="human_action_id")
    payload = json.loads(req_row["request_json"] or "{}")
    kind = payload.get("kind")
    ref = f"owner-web:{form.get('nonce', '')}"
    base = {"evidence_type": "explicit_user", "source_ref": ref}
    reason = (form.get("reason") or payload.get("reason") or "主人确认应用建议修改").strip()
    delay_kind = (form.get("delay_kind") or "external_wait").strip()
    expected_version = int(form["version"]) if (form.get("version") or "").isdigit() else task_row["version"]
    tid = task_row["id"]
    mutate_ops: list[dict] = []
    if kind == "import_due_changed":
        imported = payload.get("imported")
        if not imported:
            raise InvalidOperation("导入变更缺少新日期", field="human_action_id")
        op = {"op": "set_official_due", "task_id": tid, "expected_version": expected_version,
              "local": imported, **base, "reason": reason}
        if task_row["official_due_at"]:
            op["delay_kind"] = delay_kind
        mutate_ops.append(op)
        message = "已确认并更新官方截止"
    elif kind == "proposed_change":
        fields = dict(payload.get("fields") or {})
        official_local = fields.pop("official_due_local", None)
        if official_local:
            op = {"op": "set_official_due", "task_id": tid, "expected_version": expected_version,
                  "local": official_local, **base, "reason": reason}
            if task_row["official_due_at"]:
                op["delay_kind"] = delay_kind
            mutate_ops.append(op)
        if fields:
            patch_op = {"op": "patch_task", "task_id": tid, "expected_version": expected_version,
                        "fields": fields, **base, "reason": reason}
            if any(k in fields for k in ("soft_due_at", "official_due_at")):
                patch_op["delay_kind"] = delay_kind
            mutate_ops.append(patch_op)
        if not mutate_ops:
            raise InvalidOperation("这条提议没有可应用的修改字段", field="human_action_id")
        message = "已确认并应用修改"
    elif kind == "import_missing":
        if task_row["state"] not in ("DONE", "CANCELLED"):
            mutate_ops.append({
                "op": "transition", "task_id": tid, "expected_version": expected_version,
                "to": "DONE", **base, "reason": (form.get("reason") or "").strip() or "导入对账确认该事项已结案",
            })
        message = "已确认结案并完结任务"
    elif kind == "promotion_review":
        target_lvl = (payload.get("target_level") or "").strip()
        if not target_lvl or resp_row is None:
            raise InvalidOperation("缺少当前任务委托记录或目标级别", field="human_action_id")
        mutate_ops.append({
            "op": "assign_responsibility", "task_id": tid, "expected_version": expected_version,
            "executor_id": resp_row["current_executor_id"], "work_class": resp_row["work_class"],
            "autonomy_level": target_lvl, **base,
            "reason": (form.get("reason") or "").strip() or f"主人批准委托晋级至 {target_lvl}",
        })
        message = f"已批准委托晋级至 {target_lvl}"
    else:
        raise InvalidOperation("这种待办不支持直接应用修改", field="human_action_id")
    respond_op = {"op": "respond_human_action", "human_action_id": req_row["id"], "status": "completed",
                  "response": {"applied": True}, **base, "reason": reason}
    return ([respond_op, *mutate_ops] if kind == "import_missing" else [*mutate_ops, respond_op]), message
