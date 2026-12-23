"""Server-rendered dashboard: Work, Calendar, Timeline, Projects, Life.

No scripts. Signed in with the read-only dashboard password every page is a GET and nothing here writes.
Signed in with the owner token, the Work and Task pages also carry the owner's forms (owner_ui.py), which
post to /owner/ops; rendering itself still never writes. Business data comes through TaskService / `views`
(workspace + role checked); the Life view reads Facetide through `LifeStateAdapter` and is owner-only.
"""
from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timedelta
from urllib.parse import urlencode

from . import views
from .dashboard_assets import (
    CAL_TAGS,
    CSS,
    DLV_STATUS_LABELS,
    KIND_LABELS,
    NAV,
    REQ_NAV,
    REVIEW_STATUS_BADGES,
    RUN_KIND_LABELS,
    RUN_STATUS_LABELS,
    STATE_LABELS,
    STEP_KIND_BADGES,
    SYSTEM_NAMES,
    TIMELINE_KIND_FILTERS,
    _age,
    _agent_ready_for_review,
    _approval_details,
    _brief_edit_form,
    _clean_display_name,
    _clip_sentence,
    _ctx,
    _deliverable_attachments_map,
    _extract_live_url,
    _filters,
    _human_ask_block,
    _human_attachments,
    _human_detail,
    _is_standing_card,
    _list,
    _local,
    _md_inline,
    _page,
    _pills,
    _plus_seconds,
    _render_boss_deliverable_brief,
    _render_handin_card,
    _render_md,
    _resolve_boss_brief,
    _review_badge,
    _review_summary_card,
    _sheet_page,
    _short,
    _sniff_raster_mime,
    _sp,
    _spine_totals,
    _step_kind_badge,
    _story_names,
    _strip_md_plain,
    _strip_source_stamp,
    _task_meta,
    _today,
    _utc,
    _with_short_names,
    _workspace_projects,
    e,
    range_window,
    render_inline_attachments,
)
from .dashboard_views import (
    _TL_NOISE_KINDS,
    _bucket,
    _chain,
    _compact_stages,
    _day_digest,
    _day_story,
    _extract_session_repo,
    _line_card,
    _parse_day,
    _parse_month,
    _report_html,
    _row,
    _sentence,
    _shift_month,
    _stage_label,
    _timeline_feed_html,
    render_calendar,
    render_life,
    render_projects,
    render_schedules,
    render_timeline,
)
from .insights import doing_stagnation, schedule_load, stagnation
from .owner_ui import (
    REMINDER_KIND_LABELS,
    adopt_soft_due_button,
    approval_buttons,
    cancel_reminder_button,
    commitment_buttons,
    defer_later_button,
    deliverable_review_form,
    demote_doing_button,
    dismiss_unknown_bulk_form,
    human_action_form,
    reconcile_unknown_form,
    resolve_dep_button,
    restore_later_button,
    retract_source_button,
    rework_task_form,
    today_focus_button,
    watch_cancel_button,
)
from .panel_base import url_for
from .storage import connect
from .task_service import DONE_SUMMARY_HISTORY_SEP, latest_done_summary

__all__ = [
    "CAL_TAGS",
    "CSS",
    "DLV_STATUS_LABELS",
    "KIND_LABELS",
    "NAV",
    "REQ_NAV",
    "REVIEW_STATUS_BADGES",
    "RUN_KIND_LABELS",
    "RUN_STATUS_LABELS",
    "STATE_LABELS",
    "STEP_KIND_BADGES",
    "SYSTEM_NAMES",
    "TIMELINE_KIND_FILTERS",
    "_age",
    "_agent_ready_for_review",
    "_approval_details",
    "_brief_edit_form",
    "_bucket",
    "_chain",
    "_clean_display_name",
    "_clip_sentence",
    "_compact_stages",
    "_ctx",
    "_day_digest",
    "_day_story",
    "_deliverable_attachments_map",
    "_extract_live_url",
    "_extract_session_repo",
    "_filters",
    "_holder",
    "_human_ask_block",
    "_human_attachments",
    "_human_detail",
    "_is_standing_card",
    "_line_card",
    "_list",
    "_local",
    "_matches_rail",
    "_md_inline",
    "_merge_targets",
    "_page",
    "_parse_day",
    "_parse_month",
    "_pills",
    "_plus_seconds",
    "_rail",
    "_render_boss_deliverable_brief",
    "_render_handin_card",
    "_render_md",
    "_report_html",
    "_resolve_boss_brief",
    "_review_badge",
    "_review_summary_card",
    "_row",
    "_sentence",
    "_sheet_page",
    "_shift_month",
    "_short",
    "_sniff_raster_mime",
    "_source_word",
    "_sp",
    "_spine_totals",
    "_split_progress_blocks",
    "_stage_label",
    "_step_kind_badge",
    "_story_names",
    "_strip_md_plain",
    "_strip_source_stamp",
    "_task_meta",
    "_task_pane",
    "_timeline_feed_html",
    "_today",
    "_today_pane",
    "_utc",
    "_with_short_names",
    "_workspace_projects",
    "e",
    "range_window",
    "render_calendar",
    "render_dashboard",
    "render_inline_attachments",
    "render_life",
    "render_projects",
    "render_schedules",
    "render_task",
    "render_timeline",
]


def _holder(deps, actor, names) -> str | None:
    """Whose answer an open wait is for: a person's name, or None for an outside condition. Waits recorded
    before the person was a member carry no responsible id; an outcome that starts with their name still counts."""
    people = {pid: n for pid, n in names.items() if pid != actor.principal_id and n}
    for d in deps:
        if d.get("holder_name"):
            return d["holder_name"]
        who = d.get("responsible_principal_id")
        if who in people:
            return people[who]
        for n in people.values():
            if (d.get("awaited_outcome") or "").startswith(n):
                return n
    return None


def _matches_rail(t: dict, names: dict, search: str, project: str | None) -> bool:
    if project and t.get("project_id") != project:
        return False
    if not search:
        return True
    term = search.lower()
    hay = [
        t.get("title") or "", t.get("next_action") or "", t.get("done_summary") or "",
        names.get(t.get("requester_id"), ""), names.get(t.get("assignee_id"), ""),
    ]
    for dep in t.get("waiting_on") or ():
        hay.append(dep.get("holder_name") or "")
        hay.append(dep.get("awaited_outcome") or "")
    return any(term in str(piece).lower() for piece in hay if piece)


def _rail(ov, actor, names, tz, now, selected, quick_add, *, projects: list[tuple[str, str]] = (),
          search: str = "", project: str | None = None, link_suffix: str = "") -> str:
    slot_of = {t["id"]: s for s, t in ov["focus"].items() if t}
    def keep(list_items):
        return [t for t in list_items if _matches_rail(t, names, search, project)]

    def item(t, meta, cls=""):
        sel = " sel" if t["id"] == selected else ""
        slot = f"<span class='chip do'>{e(slot_of[t['id']])}</span> " if t["id"] in slot_of else ""
        sk_tag = "<span class='chip'>子步骤</span> " if t.get("step_kind") == "internal_step" else ""
        return (f"<a class='it{cls}{sel}' href='{e(url_for('/task/' + t['id']))}{link_suffix}'><span class=t>{slot}{sk_tag}{e(t['title'])}</span>"
                f"<span class=m>{meta}</span></a>")

    def due_or_age(t):
        soft = _local(t.get("soft_due_at"), tz, "%m-%d")
        due = t.get("official_due_local") or _local(t.get("official_due_at"), tz, "%m-%d")
        if due:
            return f"官方截止 {e(due)}"
        return f"期望 {e(soft)}" if soft else f"{_age(t.get('created_at'), now)}前记下"

    # Groups: (title, class suffix, rows, default open). Folding into <details> lets the owner close
    # a crowded group when scanning for the next thing to start; the list height is capped by CSS so
    # the rail fits the screen on a laptop instead of flooding it on a wide monitor.
    groups: list[tuple[str, str, list[str], bool]] = []
    all_doing = keep(ov["doing"])
    all_ready = keep(ov["ready"])
    standing_rows = [t for t in all_doing + all_ready if str(t.get("title") or "").endswith(" 开发进度")]
    doing_rows = [t for t in all_doing if not str(t.get("title") or "").endswith(" 开发进度")]
    ready_rows = [t for t in all_ready if not str(t.get("title") or "").endswith(" 开发进度")]
    groups.append(("进行中", "", [item(t, f"{STATE_LABELS.get(t['state'], '')} · {due_or_age(t)}") for t in doing_rows], True))
    groups.append(("待开工（挑一个起点）", "", [item(t, f"{STATE_LABELS.get(t['state'], '')} · {due_or_age(t)}") for t in ready_rows], True))
    by_person: dict[str, list[str]] = {}
    outside: list[str] = []
    for t in keep(ov["waiting"]):
        since = min((d.get("created_at") or "" for d in t.get("waiting_on", [])), default="") or t.get("updated_at")
        holder = _holder(t.get("waiting_on", []), actor, names)
        if holder:
            by_person.setdefault(holder, []).append(item(t, f"等{e(holder)}回复 · {_age(since, now)}", " w"))
        else:
            deps = t.get("waiting_on", [])
            if deps:
                what = "等" + "；".join(e(d["awaited_outcome"]) for d in deps)
            else:
                what = "待验收 / 等待确认"
            outside.append(item(t, f"{what} · {_age(since, now)}", " w"))
    for person, rows in by_person.items():
        groups.append((f"在{e(person)}手上", "", rows, False))
    if outside:
        groups.append(("等外部条件", "", outside, False))
    blocked = keep(ov["blocked"])
    if blocked:
        groups.append(("阻塞", " bad", [item(t, e(t.get("next_action") or "阻塞中"), " b") for t in blocked], True))
    overdue = keep(ov["overdue"])
    if overdue:
        groups.append(("逾期", " bad", [item(t, due_or_age(t), " b") for t in overdue], True))
    inbox = keep(ov["inbox"])
    groups.append(("收件箱", "", [item(t, due_or_age(t)) for t in inbox], False))
    if standing_rows:
        groups.append(("开发进度卡", "", [item(t, due_or_age(t)) for t in standing_rows], False))

    proj_opts = "".join(
        f"<option value='{e(pid)}'{' selected' if project == pid else ''}>{e(ptitle)}</option>"
        for pid, ptitle in projects)
    proj_sel = f"<select name=project aria-label='按项目筛选'><option value=''>全项目</option>{proj_opts}</select>" if projects else ""
    home_href = e(url_for("/"))
    reset = f"<a href='{home_href}'>重置</a>" if (search or project) else ""
    filter_bar = (f"<form class=rail-filter method=get action='{home_href}'>"
                  f"<input type=search name=q value='{e(search)}' placeholder='搜任务 / 经手人' aria-label='搜索任务'>"
                  f"{proj_sel}<button type=submit>筛</button>{reset}</form>")

    html = [quick_add, filter_bar]
    for title, cls, rows, default_open in groups:
        body = "".join(rows) or "<div class=none>（空）</div>"
        open_attr = " open" if default_open and rows else ""
        html.append(
            f"<details class='grp{cls}'{open_attr}><summary class='{cls.strip() or ''}'><span>{title}</span>"
            f"<span class=n>{len(rows)}</span></summary><div class=scroll>{body}</div></details>")
    done_list = keep(ov["recently_done"])
    done = "".join(item(t, "完成") for t in done_list)
    if done:
        html.append(f"<details class=done><summary>最近 7 天完成 {len(done_list)} 件</summary>{done}</details>")
    return "<aside class=rail>" + "".join(html) + "</aside>"


def _merge_targets(database: str, workspace_id: str) -> list[tuple[str, str, str]]:
    if not (database and workspace_id):
        return []
    with closing(connect(database)) as conn:
        return [(r[0], r[1], r[2]) for r in conn.execute(
            """SELECT id, title, state FROM tasks
               WHERE workspace_id=? AND state != 'CANCELLED' AND title NOT LIKE '% 开发进度'
               ORDER BY state='DONE', updated_at DESC LIMIT 60""",
            (workspace_id,),
        )]


def _today_pane(ov, recent, stuck, load, tz, names, *, owner_csrf: str = "", task_meta: dict | None = None,
                back: str = "/", agent_reviews: list[dict] = (),
                doing_stale: list[dict] = (),
                companion_pending: list[dict] = (),
                now: str = "", database: str = "", workspace_id: str = "") -> str:
    task_meta = task_meta or {}
    dlv_atts_cache: dict[str, dict[str, list[dict]]] = {}
    merge_candidates = _merge_targets(database, workspace_id) if (owner_csrf and ov.get("deliverables_pending")) else []

    def _task_href(tid: str) -> str:
        return e(url_for(f"/task/{tid}"))

    def _atts_for_dlv(tid: str, did: str) -> list[dict]:
        if not (database and workspace_id and tid):
            return []
        if tid not in dlv_atts_cache:
            dlv_atts_cache[tid] = _deliverable_attachments_map(database, workspace_id, tid)
        return dlv_atts_cache[tid].get(did) or []

    focus = [(s, ov["focus"].get(s)) for s in ("NOW", "NEXT1", "NEXT2")]
    if any(t for _, t in focus):
        def _focus_row(slot: str, t) -> str:
            cls = " now" if slot == "NOW" else ""
            label = {"NOW": "NOW", "NEXT1": "NEXT ·1", "NEXT2": "NEXT ·2"}.get(slot, slot)
            if not t:
                return (f"<div class='wd-focus-row{cls}'><span class=wd-fk>{label}</span>"
                        f"<div class=wd-ft><span class=muted>空</span></div><span class=wd-fm></span></div>")
            pri = ("最高", "高", "普通", "低", "最低")[min(t.get("priority", 2), 4)]
            due = (t.get("official_due_local") or _local(t.get("official_due_at"), tz, "%m-%d %H:%M")
                   or _local(t.get("soft_due_at"), tz, "%m-%d %H:%M"))
            m = f"{pri} · {due}" if due else pri
            return (f"<div class='wd-focus-row{cls}'><span class=wd-fk>{label}</span>"
                    f"<div class=wd-ft><a href='{_task_href(t['id'])}'>{e(t['title'])}</a></div>"
                    f"<span class=wd-fm>{e(m)}</span></div>")
        focus_html = "<div class=wd-focus>" + "".join(_focus_row(s, t) for s, t in focus) + "</div>"
    else:
        focus_html = "<div class=wd-focus-empty>还没有放进 NOW 的事。从左边点开一件，在下面设为 NOW。</div>"

    agent_reviews_list = list(agent_reviews)
    doing_stale_list = list(doing_stale)
    companion_pending_list = list(companion_pending)
    needs_me_n = len(ov["my_approvals"]) + len(ov["my_human_actions"])
    review_pending_n = len(ov["deliverables_pending"]) + len(agent_reviews_list)
    stale_n = len(doing_stale_list)
    unknown_n = len(ov["unknown_outcomes"])
    summary_cells = [
        ("待验收", review_pending_n, "点此直达拍板区", "warn" if review_pending_n else "", "#sec-review"),
        ("待我处理", needs_me_n, "审批 / 待回复", "warn" if needs_me_n else "", "#sec-action"),
        ("DOING", len(ov.get("doing") or []), "正在被推动", "", "#sec-focus"),
        ("三天没动", stale_n, "进行中但停滞", "alert" if stale_n else "", "#sec-stale"),
        ("需核对", unknown_n, "异常运行 / 外发", "warn" if unknown_n else "", "#sec-unknown"),
    ]
    summary_html = "<div class=wd-summary>" + "".join(
        f"<a class='wd-stat{(' ' + sev) if sev else ''}' href='{href}'><span class=wd-k>{e(k)}</span>"
        f"<div class=wd-n>{n}</div><div class=wd-s>{e(s)}</div></a>"
        for k, n, s, sev, href in summary_cells) + "</div>"
    mob_quick = ""
    if owner_csrf:
        import uuid as _uuid
        mob_quick = (
            f"<form method=post action='{e(url_for('/owner/ops'))}' class=mob-quick-add>"
            f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
            f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
            f"<input type=hidden name=back value='{e(back)}'>"
            f"<input type=hidden name=action value=create>"
            f"<input type=hidden name=state value=READY>"
            f"<input type=text name=title placeholder='快速记一条待办…' required maxlength=200>"
            f"<button type=submit>记下</button></form>"
        )

    def _row(cls: str, title_html: str, meta_html: str = "", action_html: str = "", detail_html: str = "",
             *, stacked: bool = False) -> str:
        r = f"<div class=wd-r>{action_html}</div>" if action_html else ""
        m = f"<div class=wd-m>{meta_html}</div>" if meta_html else ""
        full_cls = f"{cls} stacked".strip() if stacked else cls
        return (f"<div class='wd-row {full_cls}'>"
                f"<div class=wd-body><div class=wd-t>{title_html}</div>{m}{detail_html}</div>{r}</div>")

    def next_item(t, *, deferred: bool = False):
        pri = ("最高", "高", "普通", "低", "最低")[min(t.get("priority", 2), 4)]
        due = (t.get("official_due_local") or _local(t.get("official_due_at"), tz, "%m-%d %H:%M")
               or _local(t.get("soft_due_at"), tz, "%m-%d %H:%M"))
        planned_lbl = _local(t.get("planned_start_at"), tz, "%m-%d %H:%M") if t.get("planned_start_at") else ""
        row_cls = "" if deferred else ("do" if t.get("priority", 2) <= 1 else "")
        meta_parts = [f"优先级 {pri}"]
        if due:
            meta_parts.append(f"截止 {due}")
        elif planned_lbl:
            meta_parts.append(f"计划 {planned_lbl}")
        latest_lines = [
            ln.strip() for ln in latest_done_summary(t.get("done_summary")).splitlines()
            if ln.strip() and not ln.strip().startswith("来源时间")
        ]
        detail = f"<div class=wd-m>上次记下：{e(latest_lines[0])}</div>" if latest_lines else ""
        act = ""
        if owner_csrf:
            now_btn = today_focus_button(owner_csrf, t["id"], back=back)
            if deferred:
                rest_btn = restore_later_button(owner_csrf, t["id"], t.get("version", 1), back=back)
                act = rest_btn + now_btn
            else:
                later_btn = defer_later_button(
                    owner_csrf, t["id"], t.get("version", 1),
                    state=t.get("state", "READY"),
                    has_soft_due=bool(t.get("soft_due_at")),
                    slot=t.get("slot") or "", back=back,
                )
                act = later_btn + now_btn
        return _row(row_cls, f"<a href='{_task_href(t['id'])}'>{e(t['title'])}</a>",
                    " · ".join(e(x) for x in meta_parts), act, detail)

    def _is_deferred(t) -> bool:
        has_due = bool(t.get("official_due_at") or t.get("soft_due_at"))
        if t.get("priority", 2) >= 4 and not has_due:
            return True
        if now and t.get("planned_start_at") and t["planned_start_at"] > now and not has_due:
            return True
        return False

    next_items = ov.get("next_for_owner") or []
    active_next = [t for t in next_items if not _is_deferred(t)]
    deferred_next = [t for t in next_items if _is_deferred(t)]
    # Priority-sorted: p<=1 shows the accent stripe first; otherwise keep the overview's order
    sorted_next = sorted(active_next[:8], key=lambda t: (t.get("priority", 2), t.get("soft_due_at") or "~"))
    deferred_drawer = ""
    if deferred_next:
        deferred_drawer = (
            f"<details class=fold-list style='margin-top:10px'>"
            f"<summary>之后再做 / 未来排期（{len(deferred_next)} 项，已收起不干扰）</summary>"
            + "".join(next_item(t, deferred=True) for t in deferred_next[:20])
            + "</details>"
        )
    if sorted_next or deferred_drawer:
        next_html = (f"<section class=wd-section><div class=wd-sec-head>"
                     f"<span class='wd-n{' zero' if not sorted_next else ''}'>{len(sorted_next):02d}</span><h3>接下来</h3>"
                     f"<span class=wd-hint>按优先级与紧迫度排 · 可点「之后做」暂移收起</span></div>"
                     + ("".join(next_item(t) for t in sorted_next) if sorted_next else "<p class=wd-empty>当前没有急着挑的事</p>")
                     + deferred_drawer + "</section>")
    else:
        next_html = ""

    def approval_item(a):
        auto = " <span class='wd-chip do'>⚡ 审批后自动唤醒</span>" if str(a.get("host_deferred_ref") or "").startswith("executor:") else ""
        who_req = f"申请方 {e(names.get(a.get('requested_by'), a.get('requested_by')))}" if a.get("requested_by") else ""
        exp = f"到期 {_local(a['expires_at'], tz)}" if a["expires_at"] else ""
        tlink = f"<a href='{_task_href(a['task_id'])}'>查看任务</a>" if a.get("task_id") else ""
        meta = " <span class=sep>·</span> ".join(e(x) for x in filter(None, [a.get("tool_name") or "action", who_req, exp])) + (
            (" <span class=sep>·</span> " + tlink) if tlink else "")
        act = approval_buttons(owner_csrf, a["id"], back=back) if owner_csrf else ""
        return _row("warn", f"{e(a['request_summary'])}{auto}{_approval_details(a)}", meta, act)

    def human_item(h):
        try:
            rj = json.loads(h.get("request_json") or "{}")
        except ValueError:
            rj = {}
        auto = " <span class='wd-chip do'>⚡ 回复后自动唤醒</span>" if rj.get("resume_executor_id") else ""
        detail, can_apply, needs_delay = _human_detail(h, names)
        atts_html = render_inline_attachments(_human_attachments(database, workspace_id, h) if database and workspace_id else rj.get("attachments"))
        meta_task = task_meta.get(h.get("task_id") or "")
        parts = [e(h["request_kind"]), e(h["urgency"])]
        if h.get("due_at"):
            parts.append(f"截止 {e(_local(h['due_at'], tz))}")
        if h.get("task_id"):
            parts.append(f"<a href='{_task_href(h['task_id'])}'>查看任务</a>")
        act = (human_action_form(owner_csrf, h["id"], back=back, can_apply=can_apply,
                                 task_version=meta_task["version"] if meta_task else None, needs_delay_kind=needs_delay)
               if owner_csrf else "")
        return _row("", f"{e(h['title'])}{auto}", " <span class=sep>·</span> ".join(parts), act, detail + atts_html, stacked=True)

    def deliverable_item(d):
        meta = task_meta.get(d["task_id"])
        href = _task_href(d["task_id"])
        act = (deliverable_review_form(owner_csrf, d["id"], d["task_id"], meta["version"], back=back,
                                       task_state=meta.get("state", ""), draft=d["status"] == "DRAFT",
                                       review_status=d.get("review_status") or "none",
                                       keep_open=bool(int(d.get("keep_open") or 0) == 1),
                                       compact=True, detail_href=url_for(f"/task/{d['task_id']}"),
                                       merge_targets=merge_candidates)
               if owner_csrf and meta and d["status"] in ("SUBMITTED", "ACKNOWLEDGED", "DRAFT") else "")
        clean_title = (d.get("task_title") or d.get("title") or "未命名任务").strip()
        badge = _review_badge(d, "wd-chip")
        if not badge:
            lbl, cls = DLV_STATUS_LABELS.get(d["status"], (d["status"], ""))
            badge = f" <span class='wd-chip {cls}'>{e(lbl)}</span>"
        if int(d.get("keep_open") or 0) == 1:
            badge += " <span class='wd-chip'>阶段交单 · 保留待办</span>"
        chk = (f"<input type=checkbox class=dlv-chk name=deliverable_ids value='{e(d['id'])}' form=wb-bulk-dlv aria-label='勾选此项'>"
               if owner_csrf and meta and d["status"] in ("SUBMITTED", "ACKNOWLEDGED", "DRAFT") else "")
        title = f"{chk}<a href='{href}'>{e(clean_title)}</a>{badge}"
        brief_html = _render_boss_deliverable_brief(d, clean_title)
        return _row("ok" if d.get("review_status") == "passed" else "", title, "", act, brief_html, stacked=bool(act))

    def companion_pending_item(m):
        when = _local(m.get("received_at"), tz)
        sender = m.get("sender_name") or m.get("sender_id") or ""
        rev = f" · 已编辑 v{m.get('revision')}" if (m.get("revision") or 1) > 1 else ""
        meta = f"消息编号 {e(m.get('message_id'))} <span class=sep>·</span> 来源 {e(m.get('raw_source_ref'))}{e(rev)}"
        detail = "<div class=wd-m>同伴接下了这条但没写进任务——打开收件箱消息对账，或新建任务时填入该来源。</div>"
        act = ""
        if owner_csrf and m.get("inbox_id"):
            import uuid as _uuid
            act = (
                f"<form method=post action='{e(url_for('/owner/ops'))}' class=inline-act>"
                f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
                f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
                f"<input type=hidden name=back value='{e(back)}'>"
                f"<input type=hidden name=action value=retract_source>"
                f"<input type=hidden name=inbox_id value='{e(m['inbox_id'])}'>"
                "<button type=submit>忽略（非任务）</button></form>"
            )
        return _row("warn", f"{e(sender)} 于 {e(when)} 的消息", meta, act, detail)

    def doing_stale_item(d):
        last = _local(d.get("last_moved_at"), tz)
        hint = f"上次动它是 {e(last)}" if last else "一直没有新进展"
        meta = f"停滞 {d['stagnant_days']} 天 <span class=sep>·</span> {hint}"
        detail = f"<div class=wd-m>下一步：{e(d['next_action'])}</div>" if d.get("next_action") else ""
        act = demote_doing_button(owner_csrf, d["task_id"], d["version"], d["stagnant_days"], back=back) if owner_csrf else ""
        return _row("alert", f"<a href='{_task_href(d['task_id'])}'>{e(d['title'])}</a>", meta, act, detail)

    def agent_review_item(item):
        clean_title = (item.get("title") or "未命名任务").strip()
        blocks = _split_progress_blocks(item.get("done_summary") or "")
        detail = _render_handin_card(blocks[0]) if blocks else ""
        act = (rework_task_form(owner_csrf, item["id"], item["version"], back=back, task_state=item["state"])
               if owner_csrf else "")
        title = f"<a href='{_task_href(item['id'])}'>{e(clean_title)}</a> <span class='wd-chip ok'>已汇报待验收</span>"
        return _row("ok", title, "", act, detail, stacked=True)

    # Humanize wake_events whose auto-wake did not confirm: show actual task title + cause, never raw wake-xxx
    def unknown_item(u):
        kind = (u.get("kind") or "").strip()
        if kind == "delivery":
            label = "一条外发消息发出后没有回执"
            hint = "核实是不是发出去了"
        else:
            label = {
                "human_action_completed": "你答复过后的自动续跑",
                "approval_decided": "审批有结论后的自动续跑",
                "agent_handoff": "交接之后的自动续跑",
                "responsibility_changed": "委托变化之后的自动续跑",
                "user_message": "收到消息后的自动续跑",
                "delegation_review_due": "子任务到期后的续跑",
            }.get(kind, "一次自动续跑")
            hint = "没有确认是否结单，核实它完成没有"
        task_title = (u.get("task_title") or "").strip()
        if u.get("task_id") and task_title:
            title_html = f"<a href='{_task_href(u['task_id'])}'>{e(task_title)}</a> <span class='wd-chip warn'>{e(label)}</span>"
        elif u.get("task_id"):
            title_html = f"{e(label)} <a href='{_task_href(u['task_id'])}'>查看任务</a>"
        else:
            title_html = e(label)
        exec_id = (u.get("control_executor_id") or "").strip()
        exec_name = _clean_display_name(names.get(exec_id, exec_id)) if exec_id else ""
        detail = (u.get("detail") or "").strip()
        parts = [_local(u['updated_at'], tz)]
        if exec_name:
            parts.append(f"执行器 {exec_name}")
        if detail:
            parts.append(detail)
        parts.append(hint)
        meta = " <span class=sep>·</span> ".join(e(p) for p in parts if p)
        if u.get("task_id") and not task_title:
            meta += f" <span class=sep>·</span> <a href='{_task_href(u['task_id'])}'>查看任务</a>"
        act = reconcile_unknown_form(owner_csrf, u, back=back) if owner_csrf else ""
        return _row("warn", title_html, meta, act, stacked=bool(act))

    def commitment_item(c):
        who = (f"我欠 {e(names.get(c['promisee_id'], c['promisee_id']))}" if c["direction"] == "owner_owes" and c.get("promisee_id")
               else "我欠" if c["direction"] == "owner_owes"
               else f"{e(names.get(c['promisor_id'], c['promisor_id']))} 欠我" if c["direction"] == "owed_to_owner"
               else "他人承诺")
        tlink = f"<a href='{_task_href(c['task_id'])}'>{e((task_meta.get(c['task_id']) or {}).get('title') or '任务')}</a>" if c.get("task_id") else ""
        meta = task_meta.get(c.get("task_id") or "")
        act = (commitment_buttons(owner_csrf, c["id"], c["task_id"], meta["version"], back=back)
               if owner_csrf and meta else "")
        title_bits = ([tlink] if tlink else []) + [e(c['promise_text'])]
        return _row("", " <span class=sep>·</span> ".join(title_bits),
                    f"{who} <span class=sep>·</span> {e(c.get('due_local') or _local(c['due_at'], tz))}", act)

    def followup_item(r):
        meta = task_meta.get(r["task_id"])
        act = (cancel_reminder_button(owner_csrf, r["id"], r["task_id"], meta["version"], back=back)
               if owner_csrf and meta else "")
        return _row("", f"<a href='{_task_href(r['task_id'])}'>{e(r['title'])}</a>",
                    f"{e(_local(r['due_at'], tz))} <span class=sep>·</span> 给 {e(names.get(r['recipient_principal_id'], ''))}",
                    act)

    def suggestion_item(s):
        meta = task_meta.get(s["task_id"])
        act = ""
        if owner_csrf and meta:
            hhmm = _local(meta.get("soft_due_at"), tz, "%H:%M") or "18:00"
            act = adopt_soft_due_button(owner_csrf, s["task_id"], meta["version"], f"{s['to']}T{hhmm}", s["to"], back=back)
        return _row("hollow", f"<a href='{_task_href(s['task_id'])}'>{e(s['title'])}</a>",
                    f"{e(s['from'])} → {e(s['to'])} <span class=sep>·</span> {e(s['basis'])}", act)

    passed_ready_dlvs = [
        d for d in (ov.get("deliverables_pending") or [])
        if d.get("review_status") == "passed" and d.get("status") in ("SUBMITTED", "ACKNOWLEDGED")
    ]
    passed_ready_ids = {d["id"] for d in passed_ready_dlvs}
    other_pending_dlvs = [d for d in (ov.get("deliverables_pending") or []) if d["id"] not in passed_ready_ids]

    # Boss-first priority zone: review/sign-off and owner decisions always appear ABOVE focus/next
    top_attention = [
        ("合规已过 · 待最终确认", "合规审核通过，可一键确认收货并结案", passed_ready_dlvs, deliverable_item, "ok", "sec-review-passed", ""),
        ("交付物待验收", "含审核有条件通过与待拍板交付物，可直接拍板签收或打回返工", other_pending_dlvs, deliverable_item, "warn", "sec-review-pending", ""),
        ("Agent 已汇报待验收", "已完成汇报，可验收完结或追加指令", agent_reviews_list, agent_review_item, "ok", "sec-review-agent", ""),
        ("待审批", "批准、延后或拒绝", ov["my_approvals"], approval_item, "warn", "sec-action-apr", ""),
        ("需要我处理", "待你答复的提问或人工决策", ov["my_human_actions"], human_item, "warn", "sec-action-hum", ""),
    ]
    # Secondary operational & hygiene alerts: below focus/next so they never bury owner review
    secondary_attention = [
        ("结果不明、需要核对", "已自动隐藏已结单与被新续跑覆盖的历史记录；无需逐条深究可直接一键清理",
         ov["unknown_outcomes"], unknown_item, "warn", "sec-unknown",
         dismiss_unknown_bulk_form(owner_csrf, len(ov["unknown_outcomes"]), back=back)),
        ("同伴收到但没写进任务的消息", "补关联或新建任务", companion_pending_list, companion_pending_item, "warn", "sec-companion", ""),
        ("进行中但三天没动", "归位到待开工就行，不丢", doing_stale_list, doing_stale_item, "alert", "sec-stale", ""),
        ("承诺", "", ov["commitments_open"], commitment_item, "", "sec-commit", ""),
        ("即将催促 / 提醒", "", ov["upcoming_followups"], followup_item, "", "sec-followup", ""),
        ("停滞与反复延期", "",
         stuck,
         lambda s: _row("warn", f"<a href='{_task_href(s['task_id'])}'>{e(s['title'])}</a>", f"延期 {len(s['delays'])} 次"),
         "warn", "sec-stuck", ""),
        ("排期过载的日子", "",
         [d for d in load["days"] if d["overloaded"]],
         lambda d: _row("warn", f"{e(d['date'])}", f"工作量 {d['load']} 项"),
         "warn", "sec-overload", ""),
        ("排期建议", "只动期望完成，官方 DDL 不碰", load.get("suggestions", []), suggestion_item, "", "sec-suggest", ""),
    ]
    all_attention = top_attention + secondary_attention
    top_full = [row for row in top_attention if row[2]]
    sec_full = [row for row in secondary_attention if row[2]]
    quiet = [row[0] for row in all_attention if not row[2]]

    def _render_section(title, hint, items, render, sev, sec_id="", head_extra=""):
        hint_html = f"<span class=wd-hint>{e(hint)}</span>" if hint else ""
        count_cls = f" {sev}" if sev else ""
        id_attr = f" id='{e(sec_id)}'" if sec_id else ""
        if sec_id == "sec-unknown" and len(items) > 3:
            body_html = (
                "".join(render(it) for it in items[:3])
                + f"<details class=fold-list style='margin-top:8px'><summary>展开其余 {len(items) - 3} 条较早待核对记录</summary>"
                + "".join(render(it) for it in items[3:])
                + "</details>"
            )
        else:
            body_html = "".join(render(it) for it in items)
        return (f"<section class=wd-section{id_attr}><div class=wd-sec-head>"
                f"<span class='wd-n{count_cls}'>{len(items):02d}</span>"
                f"<h3>{e(title)}</h3>{hint_html}{head_extra}</div>"
                f"{body_html}</section>")

    review_sections = [r for r in top_full if r[5].startswith("sec-review-")]
    action_sections = [r for r in top_full if r[5].startswith("sec-action-")]

    # Bulk acceptance bar + AI triage button + AI triage recommendation card
    bulk_and_triage_html = ""
    if owner_csrf and (ov.get("deliverables_pending") or ov.get("triage_report")):
        import uuid as _uuid
        tr = ov.get("triage_report")
        dlv_by_id = {d["id"]: d for d in (ov.get("deliverables_pending") or [])}
        tgt_titles = {cid: title for cid, title, _ in merge_candidates}
        if ov.get("deliverables_pending"):
            triage_btn = (
                ("<span class='wd-chip do'>AI 体检 Agent 排查中，稍候刷新</span>"
                 f"<form method=post action='{e(url_for('/owner/ops'))}' class=inline-act>"
                 f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
                 f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
                 f"<input type=hidden name=back value='{e(back)}'>"
                 "<input type=hidden name=action value=dismiss_triage>"
                 f"<input type=hidden name=report_id value='{e(tr['id'])}'>"
                 "<button type=submit>取消体检</button></form>")
                if (tr and tr.get("status") == "pending") else
                (f"<form method=post action='{e(url_for('/owner/ops'))}' class=inline-act>"
                 f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
                 f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
                 f"<input type=hidden name=back value='{e(back)}'>"
                 "<input type=hidden name=action value=request_triage>"
                 "<button type=submit>AI 体检过时/可合流单</button></form>")
            )
            bulk_and_triage_html += (
                f"<form id=wb-bulk-dlv method=post action='{e(url_for('/owner/ops'))}' style='display:none'>"
                f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
                f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
                f"<input type=hidden name=back value='{e(back)}'>"
                "<input type=hidden name=action value=bulk_deliverables></form>"
                "<div class=bulk-bar>"
                "<label><input type=checkbox onclick=\"document.querySelectorAll('.dlv-chk').forEach(function(c){c.checked=this.checked;}.bind(this))\"> 全选待验收</label>"
                "<button type=submit form=wb-bulk-dlv name=bulk_mode value=accept_done class=primary>批量签收并结案</button>"
                "<button type=submit form=wb-bulk-dlv name=bulk_mode value=supersede>批量归档（已覆盖）</button>"
                f"{triage_btn}</div>"
            )
        if tr and tr.get("status") == "open":
            recs = tr.get("recommendations") or []
            act_labels = {"merge": ("合流归档", "warn"), "supersede": ("过时归档", "warn"),
                          "accept": ("推荐签收", "ok"), "keep": ("建议保留核对", "")}
            items_html: list[str] = []
            for rec in recs:
                did = rec.get("deliverable_id") or ""
                act = rec.get("action") or "keep"
                lbl, cls = act_labels.get(act, ("核对", ""))
                d_info = dlv_by_id.get(did) or {}
                d_name = d_info.get("task_title") or d_info.get("title") or did
                tgt_txt = ""
                if act == "merge" and rec.get("target_task_id"):
                    tgt_name = tgt_titles.get(rec["target_task_id"], rec["target_task_id"])
                    tgt_txt = f" → 并入「{e(tgt_name[:32])}」"
                chk_html = (
                    f"<input type=checkbox name=triage_item value='{e(did)}' checked style='margin-top:3px'>"
                    if act in ("merge", "supersede", "accept") else "<span class=meta style='min-width:14px'>·</span>"
                )
                items_html.append(
                    f"<label class=tr-item>{chk_html}<div><span class='wd-chip {cls}'>{e(lbl)}</span> "
                    f"<b>{e(d_name)}</b>{tgt_txt}"
                    f"<div class=meta>{e(rec.get('reason') or '')}</div></div></label>"
                )
            apply_btn = ("<button type=submit class=primary>一键执行已选清理（不拉起 Agent）</button>"
                         if any((r.get("action") in ("merge", "supersede", "accept")) for r in recs) else "")
            bulk_and_triage_html += (
                "<div class=triage-card>"
                f"<div><b>AI 批量体检建议</b> <span class=meta>{e(tr.get('summary') or '')}</span></div>"
                f"<form method=post action='{e(url_for('/owner/ops'))}'>"
                f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
                f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
                f"<input type=hidden name=back value='{e(back)}'>"
                "<input type=hidden name=action value=apply_triage_batch>"
                f"<input type=hidden name=report_id value='{e(tr['id'])}'>"
                f"{''.join(items_html)}"
                f"<div style='margin-top:8px;display:flex;gap:8px;flex-wrap:wrap'>{apply_btn}"
                f"<button type=submit name=action value=dismiss_triage>忽略本次体检报告</button></div>"
                "</form></div>"
            )

    review_wrap = (
        f"<div id=sec-review>{bulk_and_triage_html}{''.join(_render_section(*r) for r in review_sections)}</div>"
        if (review_sections or bulk_and_triage_html) else "<div id=sec-review></div>"
    )
    action_wrap = (
        f"<div id=sec-action>{''.join(_render_section(*r) for r in action_sections)}</div>"
        if action_sections else "<div id=sec-action></div>"
    )
    secondary_alerts = "".join(_render_section(*r) for r in sec_full)
    calm = f"<p class=wd-quiet>今天没有：{e('、'.join(quiet))}。</p>" if quiet else ""

    def _recent_note(ev) -> str:
        kind = ev.get("kind") or ""
        reason = (ev.get("reason") or "").strip()
        if kind == "state_changed":
            to_st = STATE_LABELS.get(ev.get("to_state") or "", ev.get("to_state") or "")
            parts = [f"→ {to_st}" if to_st else "", reason]
            return " · ".join(p for p in parts if p)[:120]
        if kind == "progress":
            handin = ev.get("handin") or {}
            if handin:
                return (handin.get("done") or handin.get("did") or reason)[:120]
            pr = ev.get("progress")
            if isinstance(pr, dict) and pr.get("text"):
                return pr["text"].strip()[:120]
            return (ev.get("summary") or reason).strip()[:120]
        if kind.startswith("deliverable_") or kind in ("dependency_added", "dependency_resolved"):
            return " · ".join(p for p in (ev.get("awaited") or "", reason) if p)[:120]
        if kind == "responsibility_changed":
            who_to = _clean_display_name(names.get(ev.get("to_actor"), ev.get("to_actor") or ""))
            head = f"派给 {who_to}" if who_to else ""
            return " · ".join(p for p in (head, reason) if p)[:120]
        if kind == "handoff":
            f_who = _clean_display_name(names.get(ev.get("from_actor"), ev.get("from_actor") or ""))
            t_who = _clean_display_name(names.get(ev.get("to_actor"), ev.get("to_actor") or ""))
            head = f"{f_who} → {t_who}" if (f_who or t_who) else ""
            return " · ".join(p for p in (head, reason) if p)[:120]
        return (reason or (ev.get("summary") or "")).strip()[:120]

    # Deduplicate by task_id and suppress noisy housekeeping events so Today's recent feed stays crisp.
    _recent_skip = _TL_NOISE_KINDS | {"checkpoint_saved"}
    filtered_recent: list[dict] = []
    seen_recent_tasks: set[str] = set()
    for ev in recent:
        if ev.get("kind") in _recent_skip:
            continue
        if str(ev.get("title") or "").endswith(" 开发进度"):
            continue
        tid = ev.get("task_id") or ""
        if tid and tid in seen_recent_tasks:
            continue
        if tid:
            seen_recent_tasks.add(tid)
        filtered_recent.append(ev)
        if len(filtered_recent) >= 12:
            break
    if not filtered_recent and recent:
        for ev in recent:
            if str(ev.get("title") or "").endswith(" 开发进度"):
                continue
            tid = ev.get("task_id") or ""
            if tid and tid in seen_recent_tasks:
                continue
            if tid:
                seen_recent_tasks.add(tid)
            filtered_recent.append(ev)
            if len(filtered_recent) >= 12:
                break

    def _recent_row(ev):
        kind_label = KIND_LABELS.get(ev["kind"], ev["kind"])
        note = _recent_note(ev)
        meta = _local(ev['at'], tz) + (f" <span class=sep>·</span> {e(note)}" if note else "")
        return _row("", f"<a href='{_task_href(ev['task_id'])}'>{e(ev['title'])}</a> <span class=wd-chip>{e(kind_label)}</span>", meta)
    recent_n = len(filtered_recent)
    changes_body = "".join(_recent_row(ev) for ev in filtered_recent) if filtered_recent else "<p class=wd-empty>三天里没有新变化</p>"
    changes_html = (f"<section class=wd-section><div class=wd-sec-head>"
                    f"<span class='wd-n{' zero' if not recent_n else ''}'>{recent_n:02d}</span>"
                    f"<h3>最近三天的变化</h3></div>{changes_body}</section>")

    return f"{mob_quick}{summary_html}{review_wrap}{action_wrap}<div id=sec-focus>{focus_html}</div>{next_html}{secondary_alerts}{calm}{changes_html}"


# The companion-* prefixes are fixed source ids written by the companion assistant's gateway; the label uses
# whatever the workspace calls that assistant (panel_base.assistant_name), not a hardcoded name in code.
SOURCE_WORDS = (("tg://", "Telegram"), ("owner-web:", "网页工作台"), ("claude-code:", "Claude Code"),
                ("companion-automation:", "{assistant}定时任务"), ("companion_todo", "{assistant}旧待办"))


def _source_word(ref: str | None) -> str:
    from .panel_base import assistant_name
    for prefix, word in SOURCE_WORDS:
        word = word.replace("{assistant}", assistant_name())
        if ref and ref.startswith(prefix):
            return word
    return ""


def _split_progress_blocks(raw: str) -> list[str]:
    """Split concatenated progress logs into newest-first readable entries."""
    text = (raw or "").strip()
    if not text:
        return []
    if DONE_SUMMARY_HISTORY_SEP in text:
        latest, history = text.split(DONE_SUMMARY_HISTORY_SEP, 1)
        blocks = [latest.strip()] if latest.strip() else []
        blocks.extend(b.strip() for b in history.split("\n\n") if b.strip())
        return blocks
    if "\n\n" in text:
        blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    else:
        # Legacy single-newline blocks start with "<project> · 会话 ..." or "来源时间 ..." or "【"
        blocks, cur = [], []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            starts_new = (" · 会话 " in s or s.startswith("【") or (s.startswith("来源时间 ") and cur and not (" · 会话 " in cur[-1] or cur[-1].startswith("【"))))
            if starts_new and cur:
                blocks.append("\n".join(cur))
                cur = [s]
            else:
                cur.append(s)
        if cur:
            blocks.append("\n".join(cur))
    return list(reversed(blocks))


def _task_pane(view, actor, names, tz, now, panel, *, owner_csrf: str = "", watches: list[dict] = (),
               back: str = "", is_standing: bool = False, database: str = "") -> str:
    t = view["task"]
    back = back or f"/task/{t['id']}"
    dlv_atts = _deliverable_attachments_map(database, actor.workspace_id, t["id"]) if database else {}
    open_deps = [d for d in view["dependencies"] if d.get("status") == "open"]
    holder = _holder(open_deps, actor, names)
    state = STATE_LABELS.get(t["state"], t["state"])
    chip = {"WAITING": "warn", "DOING": "do", "READY": "do", "DONE": "ok", "BLOCKED": "bad"}.get(t["state"], "")
    focus = f"<span class='chip do'>{e(view['focus'][0])}</span>" if view.get("focus") else ""
    step_chip = _step_kind_badge(t.get("step_kind"), "chip")
    first_src = next((ev["source_ref"] for ev in view["events"] if ev.get("source_ref")), "")
    who = [("负责", holder or "我"), ("请求", names.get(t["requester_id"], "")), ("来自", _source_word(first_src))]
    who_html = "".join(f"<span>{k} <b>{e(v)}</b></span>" for k, v in who if v)
    wait = ""
    if t["state"] == "WAITING" and open_deps:
        since = min(d["created_at"] for d in open_deps)
        what = "；".join(e(d["awaited_outcome"]) for d in open_deps)
        wait = (f"<div class=waitbox><span class=big>{_age(since, now)}</span><div><b>等{what}</b>"
                f"<div class=meta>{_local(since, tz)} 开始等{' · 工作 bot 上线后会自动提醒对方' if holder else ''}</div></div></div>")
    facts = [("下一步", t["next_action"]), ("目标", t["goal"]), ("计划开始", _local(t.get("planned_start_at"), tz)),
             ("期望完成", _local(t["soft_due_at"], tz)),
             ("官方截止", t.get("official_due_local") or _local(t["official_due_at"], tz)),
             ("优先级", t.get("priority"))]
    facts_html = "".join(f"<div><dt>{k}</dt><dd>{e(v)}</dd></div>" for k, v in facts if v not in (None, ""))
    done_html = ""
    if (t.get("done_summary") or "").strip():
        blocks = _split_progress_blocks(t["done_summary"])
        recent_blocks = "".join(_render_handin_card(b) for b in blocks[:2])
        older_blocks = (f"<details class=fold-list><summary>展开更早的 {len(blocks) - 2} 条记录</summary>"
                        + "".join(_render_handin_card(b) for b in blocks[2:20]) + "</details>"
                        if len(blocks) > 2 else "")
        done_html = f"<h3 class=sub-h>最新进展摘要</h3>{recent_blocks}{older_blocks}"

    deps_html = ""
    if open_deps:
        def dep_row(d):
            who_d = d.get("holder_name") or names.get(d.get("responsible_principal_id"), "")
            act = (resolve_dep_button(owner_csrf, d["id"], t["id"], t["version"],
                                      auto_ready=(t["state"] == "WAITING" and len(open_deps) == 1), back=back)
                   if owner_csrf else "")
            return (f"{e(d['awaited_outcome'])}"
                    f"<div class=meta>{e(d['kind'])}{' · ' + e(who_d) if who_d else ''} · {_local(d['created_at'], tz)}</div>{act}")
        deps_html = f"<h3 class=sub-h>等待与依赖</h3>{_list(open_deps, dep_row)}"

    pending_aprs = [a for a in (view.get("approvals") or []) if a.get("status") == "pending"]
    pending_hums = [h for h in (view.get("human_actions") or [])
                    if h.get("status") in ("pending", "in_progress") and h.get("assignee_principal_id") == actor.principal_id]
    hitl_html = ""
    if pending_aprs:
        def _apr_row(a):
            who_r = names.get(a.get("requested_by"), a.get("requested_by") or "")
            auto_t = " <span class='chip do'>⚡ 决定后自动唤醒 Agent</span>" if str(a.get("host_deferred_ref") or "").startswith("executor:") else ""
            act = approval_buttons(owner_csrf, a["id"], back=back) if owner_csrf else ""
            return (f"<b>{e(a['request_summary'])}</b>{auto_t}{_approval_details(a)}"
                    f"<div class=meta>申请方 {e(who_r)} · {e(a.get('tool_name') or 'action')}</div>{act}")
        hitl_html += f"<section class=alert><h3>🔐 待你审批</h3>{_list(pending_aprs, _apr_row)}</section>"
    if pending_hums:
        def _hum_row(h):
            detail, can_apply, needs_delay = _human_detail(h, names)
            try:
                rj = json.loads(h.get("request_json") or "{}")
            except ValueError:
                rj = {}
            auto_t = " <span class='chip do'>⚡ 回复后自动唤醒 Agent</span>" if rj.get("resume_executor_id") else ""
            atts_html = render_inline_attachments(_human_attachments(database, actor.workspace_id, h) if database else rj.get("attachments"))
            act = (human_action_form(owner_csrf, h["id"], back=back, can_apply=can_apply,
                                     task_version=t["version"], needs_delay_kind=needs_delay)
                   if owner_csrf else "")
            return f"<b>{e(h['title'])}</b>{auto_t}<div class=meta>{e(h['request_kind'])} · {e(h['urgency'])}</div>{detail}{atts_html}{act}"
        hitl_html += f"<section class=alert><h3>💬 需要你回复/确认</h3>{_list(pending_hums, _hum_row)}</section>"

    resp = view.get("responsibility")
    resp_html = ""
    if resp:
        r_status = {"active": "生效中", "paused": "已暂停", "revoked": "已撤回"}.get(resp["status"], resp["status"])
        resp_html = (f"<h3 class=sub-h>委托状态</h3><div class=meta>执行：{e(names.get(resp['current_executor_id'], resp['current_executor_id']))} · "
                     f"类别 {e(resp['work_class'])} · 级别 {e(resp['autonomy_level'])} · {e(r_status)}（v{resp['profile_version']}）</div>")
        if owner_csrf and resp["status"] == "active" and resp.get("autonomy_level") != "human_executes" and t["state"] != "CANCELLED" and not is_standing:
            resp_html += rework_task_form(owner_csrf, t["id"], t["version"], back=back, task_state=t["state"])

    reminders = view.get("reminders") or []
    rem_html = ""
    if reminders:
        def rem_row(r):
            r_label = REMINDER_KIND_LABELS.get(r["kind"], r["kind"])
            rep = f" · 剩余重复 {r['repeats_left']} 次" if r.get("repeats_left") else ""
            act = (cancel_reminder_button(owner_csrf, r["id"], t["id"], t["version"], back=back)
                   if owner_csrf and r["status"] == "scheduled" else "")
            return (f"{_local(r['due_at'], tz)} · {e(r_label)} · 给 {e(names.get(r['recipient_principal_id'], r['recipient_principal_id']))}"
                    f"<div class=meta>{e(r['status'])}{rep}</div>{act}")
        rem_html = f"<h3 class=sub-h>提醒</h3>{_list(reminders, rem_row)}"

    commitments = view.get("commitments") or []
    com_html = ""
    if commitments:
        def com_row(c):
            who_c = f"{e(names.get(c['promisor_id'], c['promisor_id']))} → {e(names.get(c['promisee_id'], c['promisee_id']) or '对方')}"
            due_c = c.get("due_local") or _local(c.get("due_at"), tz)
            act = (commitment_buttons(owner_csrf, c["id"], t["id"], t["version"], back=back)
                   if owner_csrf and c["status"] == "open" else "")
            return f"{e(c['promise_text'])}<div class=meta>{who_c} · {e(c['status'])}{' · 截止 ' + e(due_c) if due_c else ''}</div>{act}"
        com_html = f"<h3 class=sub-h>承诺</h3>{_list(commitments, com_row)}"

    deliverables = view.get("deliverables") or []
    dlv_html = ""
    if deliverables:
        detail_merge_targets = _merge_targets(database, actor.workspace_id) if owner_csrf else []
        def dlv_row(d):
            if d["status"] == "REJECTED" and str(d.get("acceptance_source_ref") or "").startswith("superseded:"):
                lbl, cls = "已合流/覆盖", ""
            else:
                lbl, cls = DLV_STATUS_LABELS.get(d["status"], (d["status"], ""))
            ref_str = d.get("artifact_ref") or ""
            ref_html = (f"<a href='{e(ref_str)}' target=_blank rel=noopener>{e(ref_str)}</a>"
                        if ref_str.startswith(("http://", "https://")) else e(ref_str))
            act = (deliverable_review_form(owner_csrf, d["id"], t["id"], t["version"], back=back, task_state=t["state"],
                                           draft=d["status"] == "DRAFT", review_status=d.get("review_status") or "none",
                                           keep_open=bool(int(d.get("keep_open") or 0) == 1),
                                           merge_targets=detail_merge_targets)
                   if owner_csrf and d["status"] in ("SUBMITTED", "ACKNOWLEDGED", "DRAFT") else "")
            atts_html = render_inline_attachments(dlv_atts.get(d["id"]))
            brief_html = _render_boss_deliverable_brief(d, d["title"])
            edit_brief_html = _brief_edit_form(owner_csrf, d, back) if d["status"] != "ACCEPTED" else ""
            rev_html = _review_summary_card(d, names)
            keep_chip = " <span class='chip'>阶段交单 · 保留待办</span>" if int(d.get("keep_open") or 0) == 1 else ""
            return (f"<div class=dlv-card><b>{e(d['title'])}</b> <span class='chip {cls}'>{e(lbl)}</span>{keep_chip} "
                    f"<span class=meta>v{d['revision']}</span>{_review_badge(d, 'chip')}"
                    f"<div class=meta>{ref_html}</div>{brief_html}{edit_brief_html}{rev_html}{atts_html}{act}</div>")
        dlv_html = f"<h3 class=sub-h>交付物</h3>{''.join(dlv_row(d) for d in deliverables)}"

    watch_html = ""
    if watches:
        def watch_row(w):
            act = (watch_cancel_button(owner_csrf, w["id"], t["id"], t["version"], back=back)
                   if owner_csrf and w["status"] == "watching" else "")
            return (f"{e(w['source_kind'])} · {e(w['target_ref'])}"
                    f"<div class=meta>期望 {e(w['expected_value'])} · 当前 "
                    f"{e(w.get('last_observed_value') or '未观测')} · {e(w['status'])}</div>{act}")
        watch_html = f"<h3 class=sub-h>外部监控</h3>{_list(watches, watch_row)}"

    sources = view.get("sources") or []
    src_html = ""
    if sources:
        def src_row(s):
            badge = "<span class='chip bad'>已撤回失效</span> " if s.get("retracted_at") else ""
            rev = f" · 已编辑 v{s['revision']}" if (s.get("revision") or 1) > 1 else ""
            sender = names.get(s.get("sender_principal_id"), s.get("sender_principal_id") or "")
            atts = s.get("attachments") or []
            att_list = "".join(
                f"<div class=meta>📎 {e(a['kind'])}{' · ' + e(a['file_name']) if a.get('file_name') else ''}"
                f" ({e(a['file_ref'])})</div>" for a in atts)
            act = (retract_source_button(owner_csrf, s["id"], back=back)
                   if owner_csrf and not s.get("retracted_at") else "")
            return (f"{badge}{e(s['relation'])} · {e(sender)} · <span class=meta>{e(s['raw_source_ref'])}</span>"
                    f"<div class=meta>{_local(s['received_at'], tz)}{rev}</div>{att_list}{act}")
        src_html = f"<h3 class=sub-h>关联消息与附件</h3>{_list(sources, src_row)}"

    from .owner_ui import event_redact_form, event_revise_form
    steps = []
    for ev in reversed(view["events"]):
        cls = " w" if ev["kind"] in ("dependency_added", "human_action_requested") else ""
        cls = " ok" if ev["kind"] in ("dependency_resolved", "human_action_responded", "deliverable_accepted", "handoff") else cls
        redacted = ev.get("redacted_at")
        revised_at = ev.get("revised_at")
        if redacted:
            cls += " redacted"
        src = _source_word(ev.get("source_ref"))
        after = {}
        if ev.get("after_json"):
            try:
                after = json.loads(ev["after_json"])
            except ValueError:
                after = {}
        detail = ""
        if ev["kind"] == "progress" and isinstance(after.get("progress"), str) and after["progress"].strip():
            if redacted:
                detail = (f"<details class=fold-list style='margin-top:4px'>"
                          f"<summary>已清理的旧记录 · {_local(redacted, tz)} 由 "
                          f"{e(names.get(ev.get('redacted_by'), ev.get('redacted_by') or ''))}"
                          f"{('：' + e(ev.get('redaction_reason'))) if ev.get('redaction_reason') else ''}</summary>"
                          f"<div class='pcard muted' style='text-decoration:line-through;opacity:.5'>"
                          f"{e(after['progress'].strip())}</div></details>")
            else:
                detail = _render_handin_card(after["progress"].strip())
                if revised_at:
                    prev = ""
                    if ev.get("revised_from_json"):
                        try:
                            prev_after = json.loads(ev["revised_from_json"])
                        except ValueError:
                            prev_after = {}
                        if isinstance(prev_after.get("progress"), str):
                            prev = (f"<details class=fold-list style='margin-top:4px'>"
                                    f"<summary>查看编辑前原稿（{_local(revised_at, tz)} 由 "
                                    f"{e(names.get(ev.get('revised_by'), ev.get('revised_by') or ''))}"
                                    f"{('：' + e(ev.get('revision_reason'))) if ev.get('revision_reason') else ''}）</summary>"
                                    f"<div class='pcard muted' style='opacity:.7'>{e(prev_after['progress'][:800])}</div></details>")
                    if not prev:
                        prev = (f"<div class=meta>已编辑 · {_local(revised_at, tz)} 由 "
                                f"{e(names.get(ev.get('revised_by'), ev.get('revised_by') or ''))}"
                                f"{('：' + e(ev.get('revision_reason'))) if ev.get('revision_reason') else ''}</div>")
                    detail += prev
        elif ev["kind"] == "handoff" and (after.get("from") or after.get("to")):
            f_name = names.get(after.get("from"), after.get("from") or "")
            t_name = names.get(after.get("to"), after.get("to") or "")
            detail = f"<div class=meta>{e(f_name)} → {e(t_name)}</div>"
        controls = ""
        if owner_csrf and not redacted and ev["kind"] not in ("event_redacted", "event_revised"):
            can_revise = ev["kind"] == "progress"
            inside = event_redact_form(owner_csrf, ev["id"], t["id"], back=back)
            if can_revise:
                inside += event_revise_form(
                    owner_csrf, ev["id"], t["id"],
                    after.get("progress", "") if isinstance(after.get("progress"), str) else "", back=back)
            controls = (f"<details class=fold-list style='margin-top:4px'>"
                        f"<summary>编辑 / 删除这条</summary>{inside}</details>")
        steps.append(f"<li class='ev{cls}'><div class=when>{_local(ev['occurred_at'], tz)} · "
                     f"{e(names.get(ev['actor_id'], ev['actor_id']))}{' · ' + src if src else ''}</div>"
                     f"<div class=what>{KIND_LABELS.get(ev['kind'], e(ev['kind']))}"
                     f"{'：' + e(ev['reason']) if ev['reason'] else ''}</div>{detail}{controls}</li>")
    if t["state"] == "WAITING" and open_deps:
        steps.insert(0, "<li class='ev now'><div class=when>现在</div><div class=what>还没有回音</div></li>")
    thread_html = f"<ol class=thread>{''.join(steps[:15])}</ol>"
    if len(steps) > 15:
        thread_html += (f"<details class=fold-list><summary>展开更早的 {len(steps) - 15} 条事件</summary>"
                        f"<ol class=thread>{''.join(steps[15:80])}</ol></details>")
    chk = view.get("latest_checkpoint")
    bookmark = ""
    if chk:
        c_done = ", ".join(json.loads(chk["completed_steps_json"] or "[]")) or "无"
        c_unv = ", ".join(json.loads(chk["unverified_json"] or "[]")) or "无"
        c_blk = ", ".join(json.loads(chk["blockers_json"] or "[]")) or ""
        c_repo = f" · 仓库 {e(chk['repo_ref'])}" if chk.get("repo_ref") else ""
        blk_line = f"<div class='meta warn'>阻塞：{e(c_blk)}</div>" if c_blk else ""
        bookmark = (f"<h3 class=sub-h>工作书签</h3><div class=pcard><b>下一步：</b>{e(chk['next_action'])}"
                    f"<div class=meta>已完成：{e(c_done)} · 待验证：{e(c_unv)}{c_repo}</div>{blk_line}</div>")
    return (f"<div class=head><div><h2>{e(t['title'])}</h2><div class=who>{who_html}</div></div>"
            f"<div class=chips>{focus}{step_chip}<span class='chip {chip}'>{e(state)}</span></div></div>{wait}{hitl_html}"
            f"{'<dl class=facts>' + facts_html + '</dl>' if facts_html else ''}{done_html}"
            f"{dlv_html}{resp_html}{deps_html}{rem_html}{com_html}{watch_html}{src_html}"
            f"{bookmark}<h3 class=sub-h>经过</h3>{thread_html}{panel}")


def render_dashboard(tasks, actor, database: str, now: str, *, owner_html: str = "", selected: str | None = None,
                     owner_panel=None, notice: str = "", owner_csrf: str = "",
                     search: str = "", project: str | None = None,
                     companion_bot_id: str = "") -> str:
    """owner_html: the owner's quick-add form (empty on the read-only view). With `selected`, the right pane is
    that task; owner_panel(task, focus_slot, tz) -> its owner forms, or None on the read-only view."""
    tz, names = _ctx(actor, database)
    search = (search or "").strip()
    project = project or None
    projects = _workspace_projects(database, actor.workspace_id, project)
    ov = tasks.overview(actor=actor, limit=100)
    qs = urlencode({k: v for k, v in (("q", search), ("project", project)) if v})
    link_suffix = f"?{qs}" if qs else ""
    back_url = (f"/task/{selected}{link_suffix}" if selected else f"/{link_suffix}")
    if selected:
        view = tasks.read(actor=actor, task_id=selected)
        panel = ""
        if owner_panel is not None:
            slot = view["focus"][0] if view.get("focus") else None
            opened = [d for d in view["dependencies"] if d.get("status") == "open"]
            panel = owner_panel(dict(view["task"], open_dependencies=opened,
                                     holder=_holder(opened, actor, names),
                                     responsibility=view.get("responsibility")), slot, tz)
        watches = view.get("watches") or ()
        is_standing = _is_standing_card(database, actor.workspace_id, view["task"])
        right = _task_pane(view, actor, names, tz, now, panel, owner_csrf=owner_csrf, watches=watches,
                           back=back_url, is_standing=is_standing, database=database)
    else:
        since = (datetime.fromisoformat(now[:-1]) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = [i for i in views.timeline(database, actor=actor, start=since, end=_plus_seconds(now, 1),
                                            limit=60, exclude_standing=True)["items"]
                  if i["type"] == "task_event"]
        load = schedule_load(database, actor=actor, now=now)
        need_ids = ({s["task_id"] for s in load.get("suggestions", [])}
                    | {r["task_id"] for r in ov["upcoming_followups"]}
                    | {c["task_id"] for c in ov["commitments_open"] if c.get("task_id")}
                    | {h["task_id"] for h in ov["my_human_actions"] if h.get("task_id")}
                    | {d["task_id"] for d in ov["deliverables_pending"] if d.get("task_id")})
        tmeta = _task_meta(database, actor.workspace_id, need_ids)
        agent_reviews = _agent_ready_for_review(database, actor.workspace_id)
        doing_stale = doing_stagnation(database, actor=actor, now=now) if owner_csrf else []
        comp_pending = (views.companion_pending(database, actor=actor, bot_id=companion_bot_id, now=now)
                        if owner_csrf and companion_bot_id else [])
        right = _today_pane(ov, recent, stagnation(database, actor=actor, now=now),
                            load, tz, names, owner_csrf=owner_csrf, task_meta=tmeta, back=back_url,
                            agent_reviews=agent_reviews, doing_stale=doing_stale,
                            companion_pending=comp_pending, now=now, database=database, workspace_id=actor.workspace_id)
    is_owner = bool(owner_html) or owner_panel is not None
    rail_html = _rail(ov, actor, names, tz, now, selected, owner_html,
                      projects=projects, search=search, project=project, link_suffix=link_suffix)
    if selected:
        spine_extra = (f"<div class=wd-spine-rail><details class=mobile-rail-fold open>"
                       f"<summary>切换任务 / 新建事项</summary>{rail_html}</details></div>")
    else:
        spine_extra = f"<div class=wd-spine-rail>{rail_html}</div>"
    page_title = "任务详情" if selected else "今天要动的事"
    back_bar = f"<div class=meta style='margin-bottom:8px'><a href='{e(url_for('/'))}'>← 返回工作台总览</a></div>" if selected else ""
    content = f"{notice}{back_bar}<div class=task-card>{right}</div>" if selected else f"{notice}{right}"
    mode = "主人模式" if is_owner else "只读视图"
    return _sheet_page(page_title, "work", content, now, tz,
                       eyebrow=f"WORKBENCH · {mode}", owner=is_owner,
                       spine_extra=spine_extra, mast_cls="wd-mast wd-mast-inner", has_sel=bool(selected))


# ----------------------------------------------------------------------------------- Task
def render_task(tasks, actor, database: str, task_id: str, now: str, *, owner_panel=None, notice: str = "",
                owner_html: str = "", owner_csrf: str = "", search: str = "", project: str | None = None,
                companion_bot_id: str = "") -> str:
    """The work page with this task open on the right."""
    return render_dashboard(tasks, actor, database, now, owner_html=owner_html, selected=task_id,
                            owner_panel=owner_panel, notice=notice, owner_csrf=owner_csrf,
                            search=search, project=project, companion_bot_id=companion_bot_id)
