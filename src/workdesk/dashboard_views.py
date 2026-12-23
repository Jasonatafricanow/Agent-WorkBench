"""Secondary dashboard page renderers: Calendar, Timeline, Projects, Schedules, and Life."""

from __future__ import annotations

import re
from contextlib import closing
from datetime import date, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import views
from .dashboard_assets import (
    _PROJ_STATE_CHIP,
    _PROJ_STATE_ORDER,
    _PROJ_VISIBLE_CAP,
    CAL_TAGS,
    KIND_LABELS,
    RUN_KIND_LABELS,
    RUN_STATUS_LABELS,
    STATE_LABELS,
    SYSTEM_NAMES,
    TIMELINE_KIND_FILTERS,
    _clean_display_name,
    _clip_sentence,
    _ctx,
    _filters,
    _list,
    _local,
    _md_inline,
    _pills,
    _sheet_page,
    _short,
    _sp,
    _spine_totals,
    _story_names,
    _today,
    _utc,
    _with_short_names,
    _workspace_projects,
    e,
    range_window,
)
from .errors import Forbidden
from .insights import schedule_load
from .owner_ui import (
    FREQ_LABELS,
    PROJECT_STATE_LABELS,
    WATCH_KIND_LABELS,
    calendar_event_form,
    project_create_form,
    project_edit_form,
    schedule_create_form,
    schedule_toggle_button,
    watch_cancel_button,
    watch_create_form,
)
from .panel_base import url_for
from .storage import connect
from .views import _merge_facts

# ------------------------------------------------------------------------------- Calendar
_CAL_CELL_CAP = 2


def _parse_month(value: str | None, fallback: date) -> date:
    if (
        value
        and len(value) == 7
        and value.isascii()
        and value[4] == "-"
        and value[:4].isdigit()
        and value[5:7].isdigit()
    ):
        y, m = int(value[:4]), int(value[5:7])
        if 1970 <= y <= 2100 and 1 <= m <= 12:
            return date(y, m, 1)
    return fallback.replace(day=1)


def _parse_day(value: str | None) -> date | None:
    if value and len(value) == 10:
        try:
            d = date.fromisoformat(value)
        except ValueError:
            d = None
        if d is not None and 1970 <= d.year <= 2100:
            return d
    return None


def _shift_month(first_of_month: date, delta: int) -> date:
    idx = first_of_month.year * 12 + (first_of_month.month - 1) + delta
    return date(idx // 12, idx % 12 + 1, 1)


def _cal_window(
    range_kind: str, today: date, month: str | None, picked_day: date | None
) -> tuple[date, date, date, str]:
    if range_kind == "month":
        anchor_base = picked_day if (picked_day and not month) else today
        first = _parse_month(month, anchor_base)
        after = _shift_month(first, 1)
        cur_month = first.strftime("%Y-%m")
        if not picked_day or not (first <= picked_day < after):
            picked_day = today if (first <= today < after) else first
        return first, after, picked_day, cur_month
    picked = picked_day or today
    if range_kind == "today":
        return picked, picked + timedelta(days=1), picked, picked.strftime("%Y-%m")
    first = picked - timedelta(days=picked.weekday())
    return first, first + timedelta(days=7), picked, picked.strftime("%Y-%m")


def _cal_item_parts(item: dict, tz: ZoneInfo, names: dict) -> tuple:
    cls, label = CAL_TAGS.get(item["type"], ("", item["type"]))
    if item.get("task_id"):
        target = e(url_for(f"/task/{item['task_id']}"))
    elif item["type"] == "schedule":
        target = e(url_for("/schedules"))
    else:
        target = "#"
    date_only = (
        item["type"] == "official_due"
        and len(item.get("local_date") or "") == 10
        and _local(item["at"], tz, "%H:%M:%S") == "23:59:59"
    )
    when = "" if date_only else _local(item["at"], tz, "%H:%M")
    who = names.get(item.get("recipient_id"), "") if item["type"] == "follow_up" else ""
    right_meta = " · ".join(p for p in (when, f"给 {who}" if who else "") if p)
    state = item.get("state") or ""
    return cls, label, target, when, who, right_meta, state, state == "DONE"


def _cal_ev(item: dict, tz: ZoneInfo, names: dict, *, compact: bool = False) -> str:
    cls, label, target, when, _who, right_meta, _state, is_done = _cal_item_parts(item, tz, names)
    bits = ["cal-ev", cls]
    if is_done:
        bits.append("done")
    if compact:
        bits.append("compact")
    pill_cls = " ".join(b for b in bits if b)
    tip_prefix = f"已完成 · {label}" if is_done else label
    tip = " · ".join(p for p in (tip_prefix, item["title"], right_meta) if p)
    if compact:
        ok_mark = "<span class=cal-ev-ok>✓</span>" if is_done else ""
        tm_html = f"<span class=cal-ev-tm>{e(when)}</span>" if when else ""
        return (
            f"<a class='{pill_cls}' href='{target}' title='{e(tip)}'>"
            f"{ok_mark}<span class=cal-ev-t>{e(item['title'])}</span>{tm_html}</a>"
        )
    meta_lbl = "✓ 已完成" if is_done else label
    right_html = f"<span>{e(right_meta)}</span>" if right_meta else ""
    return (
        f"<a class='{pill_cls}' href='{target}' title='{e(tip)}'>"
        f"<div class=cal-ev-meta><span>{e(meta_lbl)}</span>{right_html}</div>"
        f"<div class=cal-ev-t>{e(item['title'])}</div></a>"
    )


def _cal_pop_item(item: dict, tz: ZoneInfo, names: dict) -> str:
    cls, label, target, _when, _who, right_meta, state, is_done = _cal_item_parts(item, tz, names)
    item_cls = f"cal-pop-item {cls} done" if is_done else f"cal-pop-item {cls}"
    st_chip = ""
    if is_done:
        st_chip = "<span class='wd-chip ok'>✓ 已完成</span>"
    elif state in ("DOING", "WAITING", "BLOCKED"):
        chip = _PROJ_STATE_CHIP.get(state, "")
        st_chip = f"<span class='wd-chip {chip}'>{e(STATE_LABELS.get(state, state))}</span>"
    right_html = f"<span>{e(right_meta)}</span>" if right_meta else ""
    return (
        f"<a class='{item_cls}' href='{target}'>"
        f"<div class=cal-pop-meta>{st_chip}"
        f"<span class='wd-chip {cls}'>{e(label)}</span>{right_html}</div>"
        f"<div class=cal-pop-t>{e(item['title'])}</div></a>"
    )


def _cal_cell_items(
    day: date, key: str, day_items: list[dict], day_href: str, tz: ZoneInfo, names: dict
) -> str:
    if not day_items:
        return ""
    ordered = sorted(
        day_items, key=lambda x: (1 if x.get("state") == "DONE" else 0, x.get("at") or "")
    )
    is_multi = len(ordered) >= 2
    shown = "".join(_cal_ev(i, tz, names, compact=is_multi) for i in ordered[:_CAL_CELL_CAP])
    fold = ""
    if is_multi:
        done_cnt = sum(1 for x in ordered if x.get("state") == "DONE")
        done_note = f"（含已完成 {done_cnt}）" if done_cnt else ""
        if len(ordered) > _CAL_CELL_CAP:
            sum_txt = f"+{len(ordered) - _CAL_CELL_CAP} 项 · 全部 {len(ordered)} 项"
        else:
            sum_txt = f"展开 {len(ordered)} 项详情"
        dow = "一二三四五六日"[day.weekday()]
        pop_rows = "".join(_cal_pop_item(i, tz, names) for i in ordered)
        fold = (
            "<details class=cal-day-fold>"
            f"<summary>{e(sum_txt)}</summary>"
            "<div class=cal-pop>"
            f"<div class=cal-pop-head><span>{e(key)} 周{dow} · 共 {len(ordered)} 项"
            f"{e(done_note)}</span><a href='{day_href}#day-agenda'>底部详情 ↗</a></div>"
            f"<div class=cal-pop-list>{pop_rows}</div>"
            "</div></details>"
        )
    return f"<div class=cal-ev-list>{shown}{fold}</div>"


def _cal_item_line(item: dict, tz: ZoneInfo, names: dict) -> str:
    cls, label, target, when, who, _right_meta, state, is_done = _cal_item_parts(item, tz, names)
    extra = f" · 给 {e(who)}" if who else ""
    if is_done:
        st_chip = "<span class='wd-chip ok'>✓ 已完成</span>"
        link_cls = " class=cal-done-link"
    else:
        chip = _PROJ_STATE_CHIP.get(state, "")
        st_chip = (
            f"<span class='wd-chip {chip}'>{e(STATE_LABELS.get(state, state))}</span>"
            if state in ("DOING", "WAITING", "BLOCKED")
            else ""
        )
        link_cls = ""
    when_part = f" <span class=sep>·</span> {e(when)}" if when else ""
    return (
        f"<div class=wd-m>{st_chip}<span class='wd-chip {cls}'>{e(label)}</span>"
        f"<a{link_cls} href='{target}'>{e(item['title'])}</a>{when_part}{extra}</div>"
    )


def _cal_nav_bar(
    range_kind: str,
    first: date,
    after: date,
    picked_day: date,
    today: date,
    cur_month: str,
    project: str | None,
    requester: str | None,
    cal_url,
) -> str:
    hidden_filters = "".join(
        f"<input type=hidden name={k} value='{e(v)}'>"
        for k, v in (
            ("range", range_kind),
            ("project", project or ""),
            ("requester", requester or ""),
        )
        if v
    )
    if range_kind == "month":
        prev_m = _shift_month(first, -1).strftime("%Y-%m")
        next_m = _shift_month(first, 1).strftime("%Y-%m")
        today_m = today.strftime("%Y-%m")
        return (
            "<div class=cal-bar><div class=cal-nav>"
            f"<a class=btn href='{e(cal_url(range='month', month=prev_m, day=prev_m + '-01'))}'>"
            "◀ 上个月</a>"
            f"<span class=cal-title>{first.year} 年 {first.month} 月</span>"
            f"<a class=btn href='{e(cal_url(range='month', month=next_m, day=next_m + '-01'))}'>"
            "下个月 ▶</a>"
            f"<a class=btn href='{e(cal_url(range='month', month=today_m, day=today.isoformat()))}'"
            ">回到今天</a>"
            f"</div><form method=get action='{e(url_for('/calendar'))}' class=cal-nav>"
            f"{hidden_filters}"
            f"<label class=meta>选月份 <input type=month name=month value='{e(cur_month)}'></label>"
            "<button type=submit>切换</button></form></div>"
        )
    step = 7 if range_kind == "week" else 1
    prev_d = (picked_day - timedelta(days=step)).isoformat()
    next_d = (picked_day + timedelta(days=step)).isoformat()
    title_txt = (
        f"{first.isoformat()} ~ {(after - timedelta(days=1)).isoformat()}"
        if range_kind == "week"
        else f"{picked_day.isoformat()} 周{'一二三四五六日'[picked_day.weekday()]}"
    )
    prev_lbl = "上一周" if step == 7 else "前一天"
    next_lbl = "下一周" if step == 7 else "后一天"
    return (
        "<div class=cal-bar><div class=cal-nav>"
        f"<a class=btn href='{e(cal_url(day=prev_d, month=prev_d[:7]))}'>◀ {prev_lbl}</a>"
        f"<span class=cal-title>{e(title_txt)}</span>"
        f"<a class=btn href='{e(cal_url(day=next_d, month=next_d[:7]))}'>{next_lbl} ▶</a>"
        f"<a class=btn href='{e(cal_url(day=today.isoformat(), month=today.strftime('%Y-%m')))}'>"
        "回到今天</a>"
        f"</div><form method=get action='{e(url_for('/calendar'))}' class=cal-nav>"
        f"{hidden_filters}"
        f"<label class=meta>选日期 <input type=date name=day value='{e(picked_day.isoformat())}'>"
        "</label><button type=submit>跳转</button></form></div>"
    )


def _cal_fixed_drawer(
    database: str, actor, project: str | None, owner_csrf: str, cal_back: str
) -> str:
    sv = views.schedules(database, actor=actor, project_id=project)
    scheds = sv.get("schedules") or []
    if not scheds:
        return ""
    freq_zh = {"daily": "天", "weekly": "周", "monthly": "月"}
    s_rows = []
    for s in scheds[:20]:
        iv = s["interval_n"]
        unit = freq_zh.get(s["frequency"], s["frequency"])
        cad = f"每{' ' + str(iv) + ' ' if iv > 1 else ''}{unit} · {s['local_time']}"
        st = (
            "<span class='wd-chip ok'>启用</span>"
            if s["active"]
            else "<span class=wd-chip>已停用</span>"
        )
        btn = (
            schedule_toggle_button(owner_csrf, s["id"], bool(s["active"]), back=cal_back)
            if owner_csrf
            else ""
        )
        next_local = s["next_fire_local"].replace("T", " ")
        s_rows.append(
            f"<div class=wd-row><div class=wd-body><div class=wd-t>{e(s['title'])} {st}</div>"
            f"<div class=wd-m>{e(cad)} · 下次 {e(next_local)}</div></div>"
            f"<div class=wd-r>{btn}</div></div>"
        )
    return (
        "<details class=fold-list style='margin-top:14px'>"
        f"<summary>固定日程规则（{len(scheds)} 条 · 点此查看或启停）</summary>"
        + "".join(s_rows)
        + "</details>"
    )


def _render_month_grid(
    first: date,
    after: date,
    today: date,
    picked_day: date,
    cur_month: str,
    by_day: dict,
    weight: dict,
    tz: ZoneInfo,
    names: dict,
    cal_url,
) -> str:
    headers = "".join(f"<div class=cal-head>周{w}</div>" for w in "一二三四五六日")
    pads_before = "<div class=cal-pad></div>" * first.weekday()
    cells: list[str] = []
    day = first
    while day < after:
        key = day.isoformat()
        info = weight.get(key)
        badge = (
            f"<span class='{'warn' if info['overloaded'] else 'meta'}'>负荷 {info['load']}</span>"
            if info
            else ""
        )
        day_href = e(cal_url(range="month", month=cur_month, day=key))
        items_html = _cal_cell_items(day, key, by_day.get(key, []), day_href, tz, names)
        cls_bits = ["cal-cell"]
        if day == today:
            cls_bits.append("today")
        if day == picked_day:
            cls_bits.append("selected")
        if day.weekday() >= 5:
            cls_bits.append("edge-r")
        today_chip = "<span class='wd-chip do'>今天</span>" if day == today else ""
        cells.append(
            f"<div class='{' '.join(cls_bits)}'><div class=d>"
            f"<a href='{day_href}' title='选择 {e(key)}'>{day.day} 日{today_chip}</a>"
            f"{badge}</div>{items_html}</div>"
        )
        day += timedelta(days=1)
    last_wd = (after - timedelta(days=1)).weekday()
    pads_after = "<div class=cal-pad></div>" * (6 - last_wd)
    grid = f"<div class=cal-grid>{headers}{pads_before}{''.join(cells)}{pads_after}</div>"

    picked_key = picked_day.isoformat()
    picked_items = sorted(
        by_day.get(picked_key, []),
        key=lambda x: (1 if x.get("state") == "DONE" else 0, x.get("at") or ""),
    )
    picked_body = (
        "".join(_cal_item_line(i, tz, names) for i in picked_items)
        or "<div class=wd-m>这一天还没有安排，可在上方直接添加未来日程或固定日程。</div>"
    )
    dow = "一二三四五六日"[picked_day.weekday()]
    picked_card = (
        "<section id=day-agenda class=wd-section style='margin-top:14px'>"
        "<div class=wd-sec-head>"
        f"<span class='wd-n{' zero' if not picked_items else ''}'>{len(picked_items):02d}</span>"
        f"<h3>{e(picked_key)} 周{dow} 安排</h3>"
        "<span class=wd-hint>点击上方日历任意日期可切换</span></div>"
        f"<div class='wd-row {'do' if picked_day == today else ''}'>"
        f"<div class=wd-body>{picked_body}</div></div></section>"
    )
    return grid + picked_card


def _render_cal_day_row(day: date, today: date, items_html: str, info: dict | None, cal_url) -> str:
    is_today = day == today
    if info and info.get("overloaded"):
        row_cls = "warn"
    elif is_today:
        row_cls = "do"
    else:
        row_cls = "" if items_html else "quiet-day"
    if info and info.get("overloaded"):
        load_meta = f"<span class='wd-chip warn'>工作量 {info['load']}</span>"
    elif info and info.get("load"):
        load_meta = f"<span class=wd-chip>工作量 {info['load']}</span>"
    else:
        load_meta = ""
    today_tag = " <span class='wd-chip do'>今天</span>" if is_today else ""
    day_href = e(cal_url(day=day.isoformat(), month=day.strftime("%Y-%m")))
    dow = "一二三四五六日"[day.weekday()]
    key_html = (
        f"<a href='{day_href}'><b>{e(day.isoformat())}</b> 周{dow}</a>"
        f"{today_tag} {load_meta}"
    )
    body_html = items_html or "<div class=wd-m>这一天没有安排</div>"
    return (
        f"<div class='wd-row {row_cls}'>"
        f"<div class=wd-body><div class=wd-t>{key_html}</div>{body_html}</div></div>"
    )


def render_calendar(
    tasks,
    actor,
    database: str,
    now: str,
    *,
    range_kind: str = "month",
    project: str | None = None,
    requester: str | None = None,
    owner: bool = False,
    month: str | None = None,
    selected_day: str | None = None,
    owner_csrf: str = "",
    projects: list[tuple[str, str]] = (),
    notice: str = "",
) -> str:
    del tasks
    tz, names = _ctx(actor, database)
    is_req = actor.role == "requester"
    cal_sub = (
        "只显示你发起的派单截止与待你回复项"
        if is_req
        else "支持按月/按日自由翻阅，直接设定未来日程与固定周期日程"
    )
    range_kind = range_kind if range_kind in ("today", "week", "month") else "month"
    today = _today(now, tz)
    first, after, picked_day, cur_month = _cal_window(
        range_kind, today, month, _parse_day(selected_day)
    )
    cal = views.calendar(
        database,
        actor=actor,
        start=_utc(first, tz),
        end=_utc(after, tz),
        project_id=project,
        requester_id=requester,
        include_done=True,
    )
    load_days = max(1, (after - today).days + 1) if after > today else 1
    load = (
        {"days": []}
        if is_req
        else schedule_load(database, actor=actor, now=now, days=min(load_days, 120))
    )
    weight = {d["date"]: d for d in load["days"]}
    by_day = {d["date"]: d["items"] for d in cal["days"]}

    def _cal_url(**overrides) -> str:
        params = {
            "range": overrides.get("range", range_kind),
            "month": overrides.get("month", cur_month),
            "day": overrides.get("day", picked_day.isoformat()),
            "project": overrides.get("project", project or ""),
            "requester": overrides.get("requester", requester or ""),
        }
        qs = urlencode({k: v for k, v in params.items() if v})
        return url_for(f"/calendar?{qs}" if qs else "/calendar")

    base_q = {
        "project": project,
        "requester": requester,
        "month": cur_month,
        "day": picked_day.isoformat(),
    }
    head = _pills(
        "/calendar",
        range_kind,
        (("month", "月历"), ("week", "周视图"), ("today", "单日")),
        base_q,
    )
    form = _filters(
        "/calendar",
        actor,
        database,
        {"project": project, "requester": requester},
        {"range": range_kind, "month": cur_month, "day": picked_day.isoformat()},
    )
    nav_bar = _cal_nav_bar(
        range_kind, first, after, picked_day, today, cur_month, project, requester, _cal_url
    )
    cal_back = _cal_url()
    base_prefix = url_for("")
    if cal_back.startswith(base_prefix):
        cal_back = cal_back[len(base_prefix) :] or "/calendar"
    notice_html = f"<div class=notice>{notice}</div>" if notice else ""
    owner_actions = ""
    if owner and owner_csrf and not is_req:
        day_label = picked_day.isoformat()
        ev_form = calendar_event_form(
            owner_csrf, projects=projects, default_date=day_label, back=cal_back
        )
        sch_form = schedule_create_form(
            owner_csrf, projects=projects, back=cal_back, default_start_date=day_label, compact=True
        )
        owner_actions = (
            "<div class=cal-actions>"
            f"<details class=edit><summary>＋ 在 {e(day_label)} 设定未来日程</summary>"
            f"{ev_form}</details>"
            "<details class=edit><summary>＋ 设定固定日程（每日 / 每周 / 每月）</summary>"
            f"{sch_form}</details></div>"
        )
    fixed_drawer = (
        _cal_fixed_drawer(database, actor, project, owner_csrf, cal_back)
        if (not is_req and owner)
        else ""
    )
    active_days = sum(1 for d in by_day.values() if d)
    total_items = sum(len(d) for d in by_day.values())
    if range_kind == "month":
        main_body = _render_month_grid(
            first, after, today, picked_day, cur_month, by_day, weight, tz, names, _cal_url
        )
        totals = _spine_totals(
            [(f"{first.month} 月有安排", f"{active_days} 天", ""), ("事项总数", total_items, "")]
        )
    else:
        rows_html: list[str] = []
        day = first
        while day < after:
            key = day.isoformat()
            items_html = "".join(_cal_item_line(i, tz, names) for i in by_day.get(key, []))
            rows_html.append(_render_cal_day_row(day, today, items_html, weight.get(key), _cal_url))
            day += timedelta(days=1)
        range_zh = {"today": "单日", "week": "周视图", "month": "月历"}[range_kind]
        totals = _spine_totals(
            [(f"{range_zh}有安排", f"{active_days} 天", ""), ("事项总数", total_items, "")]
        )
        main_body = (
            "<section class=wd-section><div class=wd-sec-head>"
            f"<span class=wd-n>{active_days:02d}</span><h3>{range_zh}</h3>"
            f"<span class=wd-hint>{total_items} 条日程</span></div>"
            + "".join(rows_html)
            + "</section>"
            if rows_html
            else '<p class=wd-empty>这段时间没有期限和提醒</p>'
        )
    page_body = notice_html + head + nav_bar + form + owner_actions + main_body + fixed_drawer
    return _sheet_page(
        "日历", "calendar", page_body, now, tz,
        dek=cal_sub, owner=owner, requester=is_req, spine_extra=totals,
    )


# ------------------------------------------------------------------------------- Timeline
_TL_NOISE_KINDS = frozenset(
    {"focus_set", "focus_cleared", "patched", "event_redacted", "event_revised"}
)
_TL_DAY_VISIBLE_CAP = 6


def _extract_session_repo(head: str) -> str:
    raw = str(head or "").strip()
    if raw.startswith("【") and "】" in raw:
        return raw[1 : raw.index("】")].strip() or "未命名项目"
    return raw[:40] or "未命名项目"


def _classify_state_change(it: dict) -> tuple[str, str, str, bool, dict | None]:
    to_st = it.get("to_state") or ""
    reason_s = (it.get("reason") or "").strip()
    if to_st == "READY" and ("待主人验收" in reason_s or "已完成汇报" in reason_s):
        return "ok", "待验收", reason_s, False, None
    if to_st == "READY" and ("未结单" in reason_s or "人工核对" in reason_s):
        return "warn", "待核对", reason_s, False, None
    if to_st == "READY" and "归位" in reason_s:
        return "", "归位待开工", reason_s, False, None
    zh = STATE_LABELS.get(to_st, to_st or "状态")
    cls_map = {"DONE": "ok", "BLOCKED": "bad", "WAITING": "warn"}
    return cls_map.get(to_st, "do"), zh, reason_s, False, None


def _classify_progress(it: dict) -> tuple[str, str, str, bool, dict | None]:
    handin = it.get("handin") or {}
    if handin:
        summary = handin.get("done") or handin.get("did") or ""
        return "ok", "交单汇报", _clip_sentence(summary, 200)[0], False, None
    pr = it.get("progress")
    if isinstance(pr, dict) and pr.get("head") and pr.get("session"):
        facts = dict(pr.get("facts") or [])
        bits = [pr["head"]]
        if facts.get("完成步骤"):
            bits.append("完成：" + _clip_sentence("；".join(facts["完成步骤"][-2:]), 90)[0])
        elif facts.get("当前焦点"):
            bits.append(_clip_sentence(facts["当前焦点"][-1], 90)[0])
        elif facts.get("已修改"):
            bits.append(f"修改 {len(facts['已修改'])} 个文件")
        elif pr.get("topic"):
            bits.append(_clip_sentence(pr["topic"], 70)[0])
        return "do", "开发进度", _clip_sentence(" · ".join(bits), 180)[0], False, pr
    summary = (
        (pr.get("text") if isinstance(pr, dict) else "")
        or it.get("summary")
        or it.get("reason")
        or ""
    )
    return "do", "进展", _clip_sentence(summary.strip(), 200)[0], False, None


def _classify_tl_item(
    it: dict, names: dict, short_names: dict
) -> tuple[str, str, str, bool, dict | None]:
    if it.get("type") == "agent_run":
        st = it.get("status") or ""
        lbl = RUN_KIND_LABELS.get(it.get("kind") or "", "自动执行")
        st_zh = RUN_STATUS_LABELS.get(st, st)
        cls = "ok" if st == "completed" else ("bad" if st == "failed" else "warn")
        return cls, lbl, st_zh, (st == "completed"), None

    kind = it.get("kind") or ""
    if kind in _TL_NOISE_KINDS:
        return "", KIND_LABELS.get(kind, kind), (it.get("reason") or "").strip(), True, None
    if kind == "state_changed":
        return _classify_state_change(it)
    if kind == "created":
        return "do", "新建", (it.get("reason") or "").strip(), False, None
    if kind == "progress":
        return _classify_progress(it)
    if kind == "handoff":
        f_who = _clean_display_name(names.get(it.get("from_actor"), it.get("from_actor") or ""))
        t_who = _clean_display_name(names.get(it.get("to_actor"), it.get("to_actor") or ""))
        arrow = f"交接：{f_who} → {t_who}" if (f_who or t_who) else "交接"
        note = arrow + (f" · {it['reason']}" if it.get("reason") else "")
        return "warn", "交接", _clip_sentence(note.strip(), 200)[0], False, None
    if kind == "responsibility_changed":
        raw_to = it.get("to_actor")
        who_to = short_names.get(raw_to, _clean_display_name(names.get(raw_to, raw_to or "")))
        note = f"派给 {who_to}" + (f" · {it['reason']}" if it.get("reason") else "")
        return "warn", "派单", _clip_sentence(note.strip(), 180)[0], False, None
    if kind.startswith("deliverable_"):
        lbl = KIND_LABELS.get(kind, "交付")
        cls = (
            "ok"
            if kind == "deliverable_accepted"
            else ("bad" if kind == "deliverable_rejected" else "do")
        )
        note = " · ".join(x for x in (it.get("awaited") or "", it.get("reason") or "") if x)
        return cls, lbl, _clip_sentence(note, 180)[0], False, None
    if kind in ("dependency_added", "dependency_resolved"):
        cls = "ok" if kind == "dependency_resolved" else "warn"
        note = " · ".join(x for x in (it.get("awaited") or "", it.get("reason") or "") if x)
        return cls, KIND_LABELS.get(kind, kind), _clip_sentence(note, 180)[0], False, None
    if kind in (
        "approval_requested",
        "approval_decided",
        "human_action_requested",
        "human_action_responded",
    ):
        note = _clip_sentence(it.get("reason") or "", 180)[0]
        return "warn", KIND_LABELS.get(kind, kind), note, False, None
    if kind in ("reminder_set", "reminder_cancelled"):
        note = _clip_sentence(it.get("reason") or "", 140)[0]
        return "", KIND_LABELS.get(kind, kind), note, True, None
    note = _clip_sentence(it.get("reason") or it.get("summary") or "", 180)[0]
    return "", KIND_LABELS.get(kind, kind), note, False, None


def _clean_standing_title(title: str) -> str:
    if not str(title or "").endswith(" 开发进度"):
        return title
    base = re.sub(r"\s*\[[0-9a-fA-F]{6,10}\]", "", str(title)[:-5]).strip()
    return f"{_clean_display_name(base)} 开发进度"


def _render_simple_tl_entry(en: dict) -> str:
    t_title = _clean_standing_title(en["title"])
    tlink = (
        f"<a href='{e(url_for('/task/' + en['task_id']))}'>{e(t_title)}</a>"
        if en["task_id"]
        else e(t_title)
    )
    chip_cls = f" {en['cls']}" if en["cls"] else ""
    note_html = f"<div class=tl-note>{_md_inline(e(en['note']))}</div>" if en["note"] else ""
    return (
        f"<div class='tl-item{chip_cls}'>"
        f"<div class=tl-time>{e(en['hhmm'])}</div>"
        "<div class=tl-main>"
        f"<div class=tl-head><span class='wd-chip{chip_cls}'>{e(en['badge'])}</span>{tlink}</div>"
        f"{note_html}"
        f"<div class=tl-sub>{e(en['actor'])}</div>"
        "</div></div>"
    )


def _is_standing_group(grp: list[dict]) -> bool:
    return bool(grp) and str(grp[0].get("title") or "").endswith(" 开发进度")


def _render_dev_stream_card(grp: list[dict], sess_items: list[dict], tlink: str) -> str:
    head = grp[0]
    repos: dict[str, dict] = {}
    for x in sess_items:
        rep = x["sess_rep"]
        rname = _extract_session_repo(rep.get("head") or "")
        rg = repos.get(rname)
        if rg is None:
            rg = {
                "last": x["hhmm"],
                "first": x["hhmm"],
                "count": 0,
                "facts": [],
                "topic": "",
                "head": rep.get("head") or "",
                "note": x["note"],
            }
            repos[rname] = rg
        rg["first"] = x["hhmm"]
        rg["count"] += 1
        _merge_facts(rg["facts"], rep.get("facts") or [])
        if not rg["topic"] and rep.get("topic"):
            rg["topic"] = rep["topic"]
    repo_names = list(repos.keys())
    preview = "、".join(repo_names[:4]) + (
        f" 等 {len(repo_names)} 个项目" if len(repo_names) > 4 else ""
    )
    repo_rows: list[str] = []
    for rname, rg in repos.items():
        facts = dict(rg["facts"])
        span = rg["last"] if rg["first"] == rg["last"] else f"{rg['first']}–{rg['last']}"
        bits = [f"{rg['count']} 次上报"]
        files = (facts.get("已修改") or []) + (facts.get("发起文件编辑") or [])
        if files:
            bits.append(f"改 {len(files)} 处文件")
        if facts.get("完成步骤"):
            bits.append("完成：" + _clip_sentence(facts["完成步骤"][-1], 60)[0])
        elif facts.get("当前焦点"):
            bits.append(_clip_sentence(facts["当前焦点"][-1], 65)[0])
        elif rg["topic"]:
            bits.append(_clip_sentence(rg["topic"], 60)[0])
        head_lbl = re.sub(r"\s*·\s*会话\s+[0-9a-fA-F-]+", "", rg["head"] or "").strip() or rname
        repo_rows.append(
            f"<div class=tl-sub-row><span class=t>{e(span)}</span>"
            f"<b>{e(head_lbl)}</b> · {e(' · '.join(bits))}</div>"
        )
    for x in [item for item in grp if not item.get("sess_rep")][:10]:
        xc = f" {x['cls']}" if x["cls"] else ""
        repo_rows.append(
            f"<div class=tl-sub-row><span class=t>{e(x['hhmm'])}</span>"
            f"<span class='wd-chip{xc}'>{e(x['badge'])}</span>"
            f"{_md_inline(e(x['note']))}</div>"
        )
    fold_html = (
        "<details class=tl-task-fold>"
        f"<summary>按项目展开当天 {len(repo_names)} 个仓库摘要（共 {len(grp)} 次记录）</summary>"
        f"<div class=tl-sub-list>{''.join(repo_rows)}</div></details>"
    )
    return (
        "<div class='tl-item'>"
        f"<div class=tl-time>{e(head['hhmm'])}</div>"
        "<div class=tl-main>"
        f"<div class=tl-head><span class='wd-chip'>开发进度</span>{tlink}"
        f" <span class='wd-chip v'>{len(repo_names)} 个项目 · {len(grp)} 次</span></div>"
        f"<div class=tl-note>涉及：{e(preview)}</div>"
        f"<div class=tl-sub>{e(head['actor'])}</div>"
        f"{fold_html}</div></div>"
    )


def _render_tl_task_group(grp: list[dict], noise_entries: list[dict]) -> str:
    head = grp[0]
    is_stand = _is_standing_group(grp)
    clean_title = _clean_standing_title(head["title"]) if is_stand else head["title"]
    tlink = (
        f"<a href='{e(url_for('/task/' + head['task_id']))}'>{e(clean_title)}</a>"
        if head["task_id"]
        else e(clean_title)
    )
    sess_items = [x for x in grp if x.get("sess_rep")]
    is_dev_stream = bool(sess_items) and (
        is_stand or len(sess_items) >= 3 or (len(sess_items) == len(grp) and len(sess_items) >= 2)
    )
    if is_dev_stream:
        return _render_dev_stream_card(grp, sess_items, tlink)

    non_sess = [x for x in grp if not x.get("sess_rep")]
    if non_sess and len(non_sess) < len(grp):
        noise_entries.extend(sx for sx in grp if sx.get("sess_rep"))
        grp = non_sess
        head = grp[0]

    if len(grp) == 1:
        return _render_simple_tl_entry(head)

    rest = grp[1:]
    chip_cls = f" {head['cls']}" if head["cls"] else ""
    note_html = f"<div class=tl-note>{_md_inline(e(head['note']))}</div>" if head["note"] else ""
    sub_rows = []
    for x in rest[:30]:
        xc = f" {x['cls']}" if x["cls"] else ""
        sub_rows.append(
            f"<div class=tl-sub-row><span class=t>{e(x['hhmm'])}</span>"
            f"<span class='wd-chip{xc}'>{e(x['badge'])}</span>"
            f"{_md_inline(e(x['note'] or x['actor']))}</div>"
        )
    more_hint = (
        f"<div class=tl-sub-row>另有 {len(rest) - 30} 条更早记录（点标题进任务详情）</div>"
        if len(rest) > 30
        else ""
    )
    fold_html = (
        "<details class=tl-task-fold>"
        f"<summary>展开该任务当日其余 {len(rest)} 条动态</summary>"
        f"<div class=tl-sub-list>{''.join(sub_rows)}{more_hint}</div></details>"
    )
    return (
        f"<div class='tl-item{chip_cls}'>"
        f"<div class=tl-time>{e(head['hhmm'])}</div>"
        "<div class=tl-main>"
        f"<div class=tl-head><span class='wd-chip{chip_cls}'>{e(head['badge'])}</span>{tlink}"
        f" <span class='wd-chip v'>当日 {len(grp)} 条</span></div>"
        f"{note_html}"
        f"<div class=tl-sub>{e(head['actor'])}</div>"
        f"{fold_html}</div></div>"
    )


def _merge_burst_into(prev: dict, entry: dict) -> None:
    strong = ("完成", "取消", "阻塞", "交接", "待验收", "交单汇报")
    locked = ("完成", "取消", "阻塞", "待验收")
    if entry["badge"] in strong and prev["badge"] not in locked:
        prev["badge"] = entry["badge"]
        prev["cls"] = entry["cls"]
    elif entry["badge"] in ("进行中", "待开工") and prev["badge"] in ("进展", "新建"):
        prev["badge"] = entry["badge"]
        prev["cls"] = entry["cls"]
    boilerplate = "Agent 已完成汇报，待主人验收"
    if prev["note"] == boilerplate and entry["note"]:
        prev["note"] = entry["note"]
    elif entry["note"] and entry["note"] != boilerplate and entry["note"] not in prev["note"]:
        joined = (prev["note"] + " · " + entry["note"]).strip(" ·")
        prev["note"] = _clip_sentence(joined, 240)[0]


def _group_day_entries(
    day_items: list[dict], tz: ZoneInfo, names: dict, short_names: dict
) -> tuple[list[list[dict]], list[dict]]:
    burst_entries: list[dict] = []
    noise_entries: list[dict] = []
    seen_burst: dict[tuple[str, str], dict] = {}
    for it in day_items:
        cls, badge, note, is_noise, sess_rep = _classify_tl_item(it, names, short_names)
        hhmm = _local(it.get("at"), tz, "%H:%M")
        actor_raw = it.get("actor_id") or "agent-run"
        actor_lbl = short_names.get(actor_raw) or _clean_display_name(
            names.get(actor_raw, SYSTEM_NAMES.get(actor_raw, actor_raw))
        )
        entry = {
            "hhmm": hhmm,
            "task_id": it.get("task_id") or "",
            "title": it.get("title") or "",
            "cls": cls,
            "badge": badge,
            "note": note,
            "actor": actor_lbl,
            "sess_rep": sess_rep,
            "task_state": it.get("task_state") or "",
        }
        if is_noise:
            noise_entries.append(entry)
            continue
        bkey = (hhmm, entry["task_id"])
        prev = seen_burst.get(bkey)
        if prev is not None and entry["task_id"] and not entry["sess_rep"] and not prev["sess_rep"]:
            _merge_burst_into(prev, entry)
        else:
            if not entry["sess_rep"]:
                seen_burst[bkey] = entry
            burst_entries.append(entry)

    task_groups: list[list[dict]] = []
    by_tid: dict[str, list[dict]] = {}
    for en in burst_entries:
        key = en["task_id"] or f"__anon_{len(task_groups)}"
        grp = by_tid.get(key)
        if grp is None:
            grp = []
            by_tid[key] = grp
            task_groups.append(grp)
        grp.append(en)
    return task_groups, noise_entries


def _render_tl_noise(noise_entries: list[dict]) -> str:
    if not noise_entries:
        return ""
    grouped_noise: list[dict] = []
    seen_hk: dict[tuple[str, str], list] = {}
    for x in noise_entries:
        if x["badge"] in ("记录编辑", "记录删除") and x["note"]:
            hk = (x["badge"], x["note"])
            slot = seen_hk.get(hk)
            if slot is None:
                cp = dict(x)
                seen_hk[hk] = [cp, 1]
                grouped_noise.append(cp)
            else:
                slot[1] += 1
                slot[0]["title"] = f"批量{x['badge']}（共 {slot[1]} 条记录）"
        else:
            grouped_noise.append(x)
    n_rows = "".join(_render_simple_tl_entry(x) for x in grouped_noise[:30])
    return (
        "<details class=tl-noise>"
        f"<summary>后台心跳与微调记录（{len(noise_entries)} 条，已折叠）</summary>"
        f"<div class=tl-feed>{n_rows}</div></details>"
    )


def _timeline_feed_html(
    items: list[dict], tz: ZoneInfo, names: dict, owner_id: str | None, today: date
) -> str:
    """Clean chronological day-by-day timeline feed with multi-level folding."""
    if not items:
        return '<p class=wd-empty>这段时间没有记录</p>'
    short_names = _story_names(names, owner_id)
    by_day: dict[str, list[dict]] = {}
    for it in items:
        dkey = it.get("local_date") or _local(it.get("at"), tz, "%Y-%m-%d")
        by_day.setdefault(dkey, []).append(it)

    chunks: list[str] = []
    for day_idx, dkey in enumerate(sorted(by_day.keys(), reverse=True)):
        try:
            d_obj = date.fromisoformat(dkey)
            dow = "周" + "一二三四五六日"[d_obj.weekday()]
            rel = (
                " · 今天"
                if d_obj == today
                else (" · 昨天" if d_obj == today - timedelta(days=1) else "")
            )
        except ValueError:
            d_obj, dow, rel = None, "", ""

        task_groups, noise_entries = _group_day_entries(by_day[dkey], tz, names, short_names)
        if not task_groups and not noise_entries:
            continue

        biz_groups = [g for g in task_groups if not _is_standing_group(g)]
        stand_groups = [g for g in task_groups if _is_standing_group(g)]
        if biz_groups:
            visible_groups = biz_groups[:_TL_DAY_VISIBLE_CAP]
            hidden_groups = biz_groups[_TL_DAY_VISIBLE_CAP:]
        else:
            visible_groups = stand_groups[:_TL_DAY_VISIBLE_CAP]
            hidden_groups = stand_groups[_TL_DAY_VISIBLE_CAP:]
            stand_groups = []

        main_html = "".join(_render_tl_task_group(g, noise_entries) for g in visible_groups)
        overflow_html = ""
        if hidden_groups:
            hidden_cards = "".join(_render_tl_task_group(g, noise_entries) for g in hidden_groups)
            overflow_html = (
                "<details class=tl-day-more>"
                f"<summary>展开当日其余 {len(hidden_groups)} 项任务动态</summary>"
                f"<div class=tl-feed>{hidden_cards}</div></details>"
            )
        stand_html = ""
        if stand_groups:
            stand_total = sum(len(g) for g in stand_groups)
            stand_cards = "".join(_render_tl_task_group(g, noise_entries) for g in stand_groups)
            stand_html = (
                "<details class=tl-day-more>"
                f"<summary>本地代码开发进度摘要（{len(stand_groups)} 个设备 · "
                f"{stand_total} 次自动上报，已折叠）</summary>"
                f"<div class=tl-feed>{stand_cards}</div></details>"
            )
        noise_html = _render_tl_noise(noise_entries)
        day_body = (
            (f"<div class=tl-feed>{main_html}</div>" if main_html else "")
            + overflow_html
            + stand_html
            + noise_html
        )
        biz_total = sum(len(g) for g in (biz_groups or task_groups))
        biz_n = len(biz_groups) if biz_groups else len(task_groups)
        cnt_lbl = (
            f"{biz_n} 项任务 · {biz_total} 条动态" if biz_total != biz_n else f"{biz_n} 条动态"
        )
        is_recent_day = (d_obj is not None and d_obj >= today - timedelta(days=1)) or day_idx < 2
        if is_recent_day:
            chunks.append(
                "<div class=tl-day-head>"
                f"<span class=tl-date>{e(dkey)}</span><span class=tl-dow>{e(dow + rel)}</span>"
                f"<span class=tl-cnt>{e(cnt_lbl)}</span></div>{day_body}"
            )
        else:
            chunks.append(
                "<details class=tl-day-fold>"
                "<summary class=tl-day-head>"
                f"<span class=tl-date>{e(dkey)}</span><span class=tl-dow>{e(dow + rel)}</span>"
                f"<span class=tl-cnt>{e(cnt_lbl)} · 点击展开</span></summary>{day_body}</details>"
            )
    return "".join(chunks) or '<p class=wd-empty>这段时间没有记录</p>'


def render_timeline(
    tasks,
    actor,
    database: str,
    now: str,
    *,
    range_kind: str = "week",
    project: str | None = None,
    requester: str | None = None,
    kind: str | None = None,
    view_mode: str = "feed",
    owner: bool = False,
) -> str:
    del tasks
    tz, names = _ctx(actor, database)
    range_kind = range_kind if range_kind in ("today", "week", "month") else "week"
    view_mode = view_mode if view_mode in ("feed", "tasks") else "feed"
    kind_group = kind if kind in {k for k, _ in TIMELINE_KIND_FILTERS if k} else None
    first, after = range_window(range_kind, now, tz)
    tl = views.timeline(
        database,
        actor=actor,
        start=_utc(first, tz),
        end=_utc(after, tz),
        project_id=project,
        requester_id=requester,
        kind_group=kind_group,
    )
    today = _today(now, tz)
    head = _pills(
        "/timeline",
        range_kind,
        (("today", "今天"), ("week", "本周"), ("month", "本月")),
        {"project": project, "requester": requester, "kind": kind_group or "", "view": view_mode},
    )
    mode_q = {
        k: v
        for k, v in (
            ("range", range_kind),
            ("project", project or ""),
            ("requester", requester or ""),
            ("kind", kind_group or ""),
        )
        if v
    }
    mode_links = []
    for mv, ml in (("feed", "按时间流"), ("tasks", "按任务串线")):
        href = url_for("/timeline?" + urlencode({**mode_q, "view": mv}))
        mode_links.append(f"<a href='{e(href)}' class='{'on' if view_mode == mv else ''}'>{ml}</a>")
    top_bar = f"<div class=tl-bar>{head}<div class=pills>{''.join(mode_links)}</div></div>"
    form = _filters(
        "/timeline",
        actor,
        database,
        {"project": project, "requester": requester, "kind": kind_group or ""},
        {"range": range_kind, "view": view_mode},
        kind_options=TIMELINE_KIND_FILTERS,
    )
    if view_mode == "tasks":
        sections = "".join(
            _line_card(dict(line, owner_id=actor.principal_id), tz, names) for line in tl["lines"]
        )
        content = (
            f"<div class=lines>{sections}</div>"
            if sections
            else '<p class=wd-empty>这段时间没有记录</p>'
        )
        dek = "按任务归档回顾每件事的来龙去脉"
    else:
        content = _timeline_feed_html(tl["items"], tz, names, actor.principal_id, today)
        dek = "按日期与时间先后展示关键动态，自动合并同批操作并折叠后台微调"
    totals = _spine_totals([("动态数", len(tl["items"]), ""), ("涉及任务", len(tl["lines"]), "")])
    return _sheet_page(
        "时间线",
        "timeline",
        top_bar + form + content,
        now,
        tz,
        dek=dek,
        owner=owner,
        requester=(actor.role == "requester"),
        spine_extra=totals,
    )


def _stage_label(stage: dict, names=None) -> str:
    if stage.get("type") == "agent_run":
        kind = RUN_KIND_LABELS.get(stage.get("kind"), "自动执行")
        return f"{kind}：{RUN_STATUS_LABELS.get(stage.get('status'), e(stage.get('status')))}"
    label = KIND_LABELS.get(stage["kind"], e(stage["kind"]))
    if stage.get("to_state"):
        return f"{label}：{STATE_LABELS.get(stage['to_state'], e(stage['to_state']))}"
    if stage.get("kind") == "handoff" and (stage.get("from_actor") or stage.get("to_actor")):
        f_who = (names or {}).get(stage.get("from_actor"), stage.get("from_actor") or "")
        t_who = (names or {}).get(stage.get("to_actor"), stage.get("to_actor") or "")
        return f"{label}：{e(f_who)} → {e(t_who)}"
    return label


def _compact_stages(stages: list[dict], names=None) -> str:
    if len(stages) > 1:
        stages = [x for x in stages if x.get("kind") != "checkpoint_saved"] or stages
    labels = [_stage_label(x, names) for x in stages]
    out: list[list] = []
    for lbl in labels:
        if out and out[-1][0] == lbl:
            out[-1][1] += 1
        else:
            out.append([lbl, 1])
    return " → ".join(f"{lbl} × {cnt}" if cnt > 1 else lbl for lbl, cnt in out)


def _report_html(rep: dict) -> str:
    head = f"<div class=meta>{e(rep['head'])}</div>" if rep.get("head") else ""
    topic = f"<div class=tl-topic>在做：{e(rep['topic'][:120])}</div>" if rep.get("topic") else ""
    facts = []
    for action, values in rep.get("facts") or []:
        shown = "、".join(e(v) for v in values[:6])
        more = f" 等 {len(values)} 项" if len(values) > 6 else ""
        facts.append(f"<div class=tl-sum>{e(action)}：{shown}{more}</div>")
    if rep.get("text"):
        facts.append(f"<div class=tl-sum>{e(rep['text'])}</div>")
    if rep.get("commit"):
        facts.append(f"<div class=meta>最近提交：{e(rep['commit'])}</div>")
    detail = (
        f"<details class=fold-list><summary>原始输出</summary>"
        f"<div class=meta>{e(rep['detail'])}</div></details>"
        if rep.get("detail")
        else ""
    )
    return head + topic + "".join(facts) + detail


def _state_changed_sentence(st: dict, reason: str) -> str:
    to_state = st.get("to_state")
    if to_state == "DONE":
        return "完成"
    if to_state == "CANCELLED":
        return f"取消{('：' + _short(reason, 40)) if reason else ''}"
    if to_state == "BLOCKED":
        return f"卡住了：{_short(reason, 50)}"
    if to_state == "READY" and "超时" in reason:
        return "Agent 超时没汇报，退回等你核对"
    if to_state in ("READY", "WAITING") and ("完成汇报" in reason or "验收" in reason):
        return "Agent 说做完了，等你验收"
    if to_state == "READY" and "未结单" in reason:
        return "Agent 没做完就退出了，等你核对"
    return ""


def _sentence(st: dict, names) -> str:
    """One event as a plain sentence; empty for bookkeeping that the reader does not need."""
    if st.get("type") == "agent_run":
        return ""
    who = names.get(st.get("who")) or SYSTEM_NAMES.get(st.get("who"), st.get("who") or "")
    to = names.get(st.get("to_actor"), st.get("to_actor") or "")
    frm = names.get(st.get("from_actor"), st.get("from_actor") or "")
    kind, reason = st.get("kind"), st.get("reason") or ""
    if kind == "state_changed":
        return _state_changed_sentence(st, reason)
    if kind == "progress":
        return f"{_sp(who)}汇报：{_short(st.get('said'), 70)}" if st.get("said") else ""
    if kind in ("deliverable_submitted", "deliverable_registered"):
        return f"{_sp(who)}交付了「{_short(st.get('awaited') or reason, 40)}」"
    if kind in ("deliverable_rejected", "deliverable_review_required", "rework_requested"):
        return f"退回返工：{_short(reason, 50)}"
    simple = {
        "created": f"{_sp(who)}建了这张任务",
        "responsibility_changed": f"指派给 {to}" if to else "调整了委托",
        "executor_accepted": f"{_sp(who)}接单开工",
        "handoff": f"由 {frm} 交给 {to}",
        "dependency_added": f"开始等：{_short(st.get('awaited') or reason, 50)}",
        "dependency_resolved": "等的事有了结果",
        "delegate_completed": "委派出去的子任务做完了，回来继续",
        "human_action_requested": f"{_sp(who)}问你：{_short(reason, 50)}",
        "human_action_responded": f"{_sp(who)}回复了",
        "approval_requested": f"{_sp(who)}申请审批：{_short(reason, 50)}",
        "approval_decided": _short(reason, 50) or "审批有了结论",
        "deliverable_accepted": "交付验收通过",
    }
    return simple.get(kind, "")


def _collect_day_sessions(day: dict) -> dict[str, dict]:
    sessions: dict[str, dict] = {}
    for s in day["steps"]:
        for rep in s.get("reports") or []:
            if not rep.get("head"):
                continue
            proj = rep["head"].split("】")[0].lstrip("【")
            bm = re.search(r"分支 (\S+)", rep["head"])
            g = sessions.setdefault(
                proj,
                {
                    "first": s["at"],
                    "last": s.get("until") or s["at"],
                    "n": 0,
                    "facts": [],
                    "topic": "",
                    "commit": "",
                    "who": s["actor_id"],
                    "branch": "",
                },
            )
            g["branch"] = g["branch"] or (bm.group(1) if bm else "")
            g["last"] = s.get("until") or s["at"]
            g["n"] += sum(1 for x in s["stages"] if x.get("kind") == "progress") or 1
            _merge_facts(g["facts"], rep.get("facts") or [])
            g["topic"] = rep.get("topic") or g["topic"]
            g["commit"] = rep.get("commit") or g["commit"]
    return sessions


def _story_session_para(head: str, g: dict, tz: ZoneInfo) -> str:
    facts = dict(g["facts"])
    where = f"{head}（分支 {g['branch']}）" if g["branch"] else head
    span = _local(g["first"], tz, "%H:%M")
    if _local(g["last"], tz, "%H:%M") != span:
        span += f"–{_local(g['last'], tz, '%H:%M')}"
    bits = [f"<b>{e(where)}</b> {span}"]
    if g["topic"]:
        bits.append(f"在做「{e(_short(g['topic'], 50))}」")
    done = facts.get("完成步骤") or []
    if done:
        more = f" 等 {len(done)} 件" if len(done) > 3 else ""
        bits.append("做成了：" + "；".join(e(_short(x, 40)) for x in done[-3:]) + more)
    files = (facts.get("已修改") or []) + (facts.get("发起文件编辑") or [])
    if files:
        bits.append(f"动了 {len(files)} 处文件")
    checks_ok, checks_bad = facts.get("检查通过") or [], facts.get("检查失败") or []
    if checks_ok or checks_bad:
        bad_txt = f"、{len(checks_bad)} 项失败" if checks_bad else ""
        bits.append(f"检查 {len(checks_ok)} 项通过{bad_txt}")
    if facts.get("当前焦点"):
        bits.append(f"最后在：{e(_short(facts['当前焦点'][-1], 50))}")
    return "<p class=story>" + "。".join(bits) + "。</p>"


def _day_story(day: dict, full_names, tz, owner_id=None) -> str:
    """A day of one task told in a few plain sentences, plus one paragraph per coding session."""
    names = _story_names(full_names, owner_id)
    parts: list[str] = []
    last_min = None
    for s in day["steps"]:
        said: list[str] = []
        kinds = {st.get("kind") for st in s["stages"]}
        for st in s["stages"]:
            if st.get("kind") == "handoff" and "created" in kinds:
                continue
            text = _sentence(st, names)
            if st.get("kind") == "created":
                ho = next((x for x in s["stages"] if x.get("kind") == "handoff"), None)
                if ho:
                    frm = names.get(ho.get("from_actor"), ho.get("from_actor"))
                    to = names.get(ho.get("to_actor"), ho.get("to_actor"))
                    text = f"{frm} 派了这张任务给 {to}"
            if text:
                text = _with_short_names(text, full_names, names)
            if text and text not in said:
                said.append(text)
        if not said:
            continue
        when = _local(s["at"], tz, "%H:%M")
        if when == last_min and parts:
            parts[-1] += "，" + "，".join(said)
        else:
            parts.append(f"{when} " + "，".join(said))
        last_min = when
    sessions = _collect_day_sessions(day)
    paras = [_story_session_para(head, g, tz) for head, g in sessions.items()]
    events = f"<p class=story>{e('；'.join(parts))}。</p>" if parts else ""
    return events + "".join(paras)


_PROBLEM_KINDS = ("deliverable_rejected", "deliverable_review_required", "rework_requested")
_RESULT_KINDS = (
    "deliverable_submitted",
    "deliverable_registered",
    "deliverable_accepted",
    "delegate_completed",
    "dependency_resolved",
    "approval_decided",
    "human_action_responded",
)


def _bucket(st: dict, text: str) -> str:
    """Which of the five digest rows an event sentence belongs to."""
    del text
    kind, to_state, reason = st.get("kind"), st.get("to_state"), st.get("reason") or ""
    if (
        kind in _PROBLEM_KINDS
        or to_state == "BLOCKED"
        or (to_state == "READY" and ("超时" in reason or "未结单" in reason))
    ):
        return "problem"
    if kind == "progress" and (st.get("said") or "").startswith("自动执行结束"):
        return "problem" if "没有结单" in st["said"] else ""
    if (
        kind in _RESULT_KINDS
        or to_state in ("DONE", "CANCELLED")
        or (to_state in ("READY", "WAITING") and ("完成汇报" in reason or "验收" in reason))
    ):
        return "result"
    return "did"


def _row(label: str, text: str, empty: str = "") -> str:
    if not text and not empty:
        return ""
    if not text:
        body = f"<span class=muted>{e(empty)}</span>"
    elif len(text) > 260:
        body = (
            f"<details class=fold-list><summary>{e(text[:140])}…</summary>"
            f"<div>{e(text)}</div></details>"
        )
    else:
        body = e(text)
    return f"<dt>{label}</dt><dd>{body}</dd>"


def _chain(items: list[str], keep: int = 4) -> str:
    items = list(dict.fromkeys(i for i in items if i))
    if len(items) > keep:
        items = items[:1] + ["…"] + items[-(keep - 1) :]
    return " → ".join(items)


def _digest_handin_html(h: dict, line: dict, names: dict, tz: ZoneInfo, latest: bool) -> str:
    who = names.get(h.get("who")) or h.get("who") or ""
    if latest:
        state = STATE_LABELS.get(line.get("state"), line.get("state") or "")
        stop_tail = h.get("stuck") or h.get("next") or ""
        stop = f"{state}：{stop_tail}" if stop_tail else state
    else:
        stop = h.get("stuck") or h.get("next") or ""
    return (
        f"<div class=digest-head><span class=muted>{e(who)} "
        f"{_local(h['at'], tz, '%H:%M')} 交单汇报</span></div>"
        "<dl class=digest>"
        + _row("做了什么", h.get("did", ""))
        + _row("为什么", _short(h.get("why", ""), 80))
        + _row("遇到问题", h.get("trouble", ""))
        + _row("结果", h.get("done", ""), "还没有")
        + _row("停在", stop)
        + "</dl>"
    )


def _digest_session_html(proj: str, g: dict, tz: ZoneInfo) -> str:
    facts = dict(g["facts"])
    span = _local(g["first"], tz, "%H:%M")
    if _local(g["last"], tz, "%H:%M") != span:
        span += f"–{_local(g['last'], tz, '%H:%M')}"
    done = facts.get("完成步骤") or []
    files = (facts.get("已修改") or []) + (facts.get("发起文件编辑") or [])
    did_s = "；".join(_short(x, 30) for x in done[-2:]) + (
        f" 等 {len(done)} 件" if len(done) > 2 else ""
    )
    if not did_s and files:
        did_s = f"改了 {len(files)} 处文件"
    ok, bad = facts.get("检查通过") or [], facts.get("检查失败") or []
    res = [
        x
        for x in (
            f"提交 {_short(g['commit'], 60)}" if g["commit"] else "",
            f"检查 {len(ok)} 项通过" if ok else "",
            f"动了 {len(files)} 处文件" if files and done else "",
        )
        if x
    ]
    branch = f" · {g['branch']}" if g["branch"] else ""
    return (
        f"<div class=digest-head><b>{e(proj)}</b>{e(branch)} "
        f"<span class=muted>{span}</span></div>"
        "<dl class=digest>"
        + _row("做了什么", did_s)
        + _row("遇到问题", "检查失败：" + "、".join(bad[:3]) if bad else "")
        + _row("结果", "；".join(res), "还没有")
        + _row("停在", _short((facts.get("当前焦点") or [""])[-1], 80))
        + "</dl>"
    )


def _collect_digest_buckets(
    day: dict, full_names: dict, names: dict
) -> tuple[list[str], list[str], list[str], str]:
    did: list[str] = []
    problems: list[str] = []
    results: list[str] = []
    why = ""
    for s in day["steps"]:
        kinds = {st.get("kind") for st in s["stages"]}
        for st in s["stages"]:
            kind = st.get("kind")
            if kind == "handoff" and "created" in kinds:
                continue
            if (
                kind in ("created", "responsibility_changed", "handoff")
                and not why
                and st.get("reason")
            ):
                why = st["reason"].split("；")[0]
            if kind == "progress" and (st.get("said") or "").startswith("自动执行结束"):
                cause = st["said"].split("：", 1)[1] if "：" in st["said"] else ""
                if "没有结单" in st["said"]:
                    problems.append(f"自动执行没结单{('：' + cause) if cause else ''}")
                continue
            text = _sentence(st, names)
            if kind == "created":
                ho = next((x for x in s["stages"] if x.get("kind") == "handoff"), None)
                if ho:
                    frm = names.get(ho.get("from_actor"), ho.get("from_actor"))
                    to = names.get(ho.get("to_actor"), ho.get("to_actor"))
                    text = f"{frm} 派单给 {to}"
            if not text:
                continue
            text = _with_short_names(text, full_names, names)
            {"problem": problems, "result": results, "did": did}.get(_bucket(st, text), []).append(
                text
            )
    if any("：" in p for p in problems):
        problems = [p for p in problems if "没做完就退出" not in p]
    return did, problems, results, why


def _day_digest(day: dict, line: dict, full_names, tz, owner_id=None, latest: bool = False) -> str:
    """The day at a glance, five fixed rows: 做了什么 / 为什么 / 遇到问题 / 结果 / 停在."""
    names = _story_names(full_names, owner_id)
    h = day.get("handin")
    if h:
        return _digest_handin_html(h, line, names, tz, latest)
    did, problems, results, why = _collect_digest_buckets(day, full_names, names)
    if latest:
        state = STATE_LABELS.get(line.get("state"), line.get("state") or "")
        stop = f"{state}{('：' + line['next_action']) if line.get('next_action') else ''}"
    else:
        stop = (did + results + problems)[-1] if (did or results or problems) else ""
    out = ""
    if did or problems or results:
        out += (
            "<dl class=digest>"
            + _row("做了什么", _chain(did))
            + _row("为什么", _short(why, 80))
            + _row("遇到问题", "；".join(dict.fromkeys(problems)))
            + _row("结果", "；".join(dict.fromkeys(results)), "还没有")
            + _row("停在", stop)
            + "</dl>"
        )
    sessions = _collect_day_sessions(day)
    ordered_sessions = sorted(
        sessions.items(), key=lambda kv: kv[1].get("last") or "", reverse=True
    )
    for proj, g in ordered_sessions[:2]:
        out += _digest_session_html(proj, g, tz)
    if len(ordered_sessions) > 2:
        rest = ordered_sessions[2:]
        preview = "、".join(p for p, _ in rest[:4]) + (" 等" if len(rest) > 4 else "")
        rest_html = "".join(_digest_session_html(p, g, tz) for p, g in rest)
        out += (
            f"<details class=fold-list><summary>展开当日其余 {len(rest)} 个子项目"
            f"（{e(preview)}）</summary>{rest_html}</details>"
        )
    return out or "<p class=muted>只有记录性的变动，见明细</p>"


def _line_card(line: dict, tz, names) -> str:
    def step(s):
        stages = _compact_stages(s["stages"], names)
        only_progress = all(x.get("kind") == "progress" for x in s["stages"])
        if only_progress and s.get("reports"):
            n = len(s["stages"])
            stages = f"进展（{n} 次汇报）" if n > 1 else "进展"
        reasons = "；".join(e(r) for r in s["reasons"])
        who = names.get(s["actor_id"]) or SYSTEM_NAMES.get(s["actor_id"], s["actor_id"])
        ref = str(s.get("source_ref") or "")
        src = f" · 来源 {e(ref)}" if ref.startswith(("tg://", "telegram:", "http")) else ""
        reps = "".join(_report_html(r) for r in (s.get("reports") or []))
        sums = "".join(f"<div class=tl-sum>{e(m)}</div>" for m in (s.get("summaries") or [])[:3])
        if len(s.get("summaries") or []) > 3:
            extra_n = len(s["summaries"]) - 3
            sums += f"<div class=meta>另有 {extra_n} 条进展（点进任务查看详情）</div>"
        when = _local(s["at"], tz, "%H:%M")
        if s.get("until") and _local(s["until"], tz, "%H:%M") != when:
            when += f"–{_local(s['until'], tz, '%H:%M')}"
        return (
            f"<li class=step><span class=when>{when}</span>{stages}{reps}{sums}"
            f"<div class=meta>{e(who)}{' · ' + reasons if reasons else ''}{src}</div></li>"
        )

    def render_day(d):
        day_steps = list(reversed(d["steps"]))
        detail = "".join(step(x) for x in day_steps[:40])
        latest = d is line["days"][-1]
        return (
            f"<li class=day><b>{e(d['date'][5:])}</b>"
            f"{_day_digest(d, line, names, tz, line.get('owner_id'), latest)}"
            f"<details class=fold-list><summary>明细 {len(day_steps)} 步</summary>"
            f"{_day_story(d, names, tz, line.get('owner_id'))}<ul>{detail}</ul></details></li>"
        )

    rev_days = list(reversed(line["days"]))
    latest_day_html = render_day(rev_days[0]) if rev_days else ""
    earlier_days_html = ""
    if len(rev_days) > 1:
        older = rev_days[1:]
        older_span = (
            older[-1]["date"][5:]
            if len(older) == 1
            else f"{older[-1]['date'][5:]} → {older[0]['date'][5:]}"
        )
        earlier_days_html = (
            "<details class=fold-list style='margin-top:8px'>"
            f"<summary>展开更早的 {len(older)} 天记录（{e(older_span)}）</summary>"
            f"<ol>{''.join(render_day(d) for d in older)}</ol></details>"
        )
    first, last = _local(line["first_at"], tz, "%m-%d"), _local(line["last_at"], tz, "%m-%d")
    span = first if first == last else f"{first} → {last}"
    earlier = " · 接着更早的记录" if line["earlier"] else ""
    state = STATE_LABELS.get(line.get("state"), line.get("state") or "")
    total_steps = sum(len(d["steps"]) for d in line["days"])
    sub_projects = list(
        dict.fromkeys(
            _extract_session_repo(rep.get("head") or "")
            for d in line["days"]
            for s in d["steps"]
            for rep in (s.get("reports") or [])
            if rep.get("head")
        )
    )
    meta_bits = [span]
    if len(line["days"]) > 1:
        meta_bits.append(f"{len(line['days'])} 天")
    if len(sub_projects) > 1:
        sp_prev = "、".join(sub_projects[:3]) + (" 等" if len(sub_projects) > 3 else "")
        meta_bits.append(f"{len(sub_projects)} 个子项目（{sp_prev}）")
    if total_steps > 1:
        meta_bits.append(f"{total_steps} 步")
    if earlier:
        meta_bits.append("接着更早的记录")
    is_mega = (
        len(sub_projects) > 2
        or total_steps > 8
        or (len(line["days"]) > 1 and line.get("state") not in ("DONE", "CANCELLED"))
    )
    open_attr = "" if is_mega else " open"
    fold_hint = " · 点击展开" if is_mega else ""
    return (
        f"<section class=line><details class=line-fold{open_attr}>"
        f"<summary><h2><a href='{e(url_for('/task/' + line['task_id']))}'>{e(line['title'])}</a>"
        f"<span class=tag>{e(state)}</span></h2>"
        f"<span class=meta>{e(' · '.join(meta_bits) + fold_hint)}</span></summary>"
        f"<ol>{latest_day_html}</ol>{earlier_days_html}</details></section>"
    )


# ------------------------------------------------------------------------------- Projects
def _proj_task_row(t: dict, tz: ZoneInfo, names: dict) -> str:
    st = t.get("state") or ""
    st_cls = _PROJ_STATE_CHIP.get(st, "")
    st_lbl = STATE_LABELS.get(st, st)
    exec_name = _clean_display_name(names.get(t.get("executor_id"), t.get("executor_id") or ""))
    due_txt = t.get("official_due_local") or (
        _local(t["official_due_at"], tz, "%m-%d") if t.get("official_due_at") else ""
    )
    due_chip = f"<span class='wd-chip warn'>官方 {e(due_txt)}</span>" if due_txt else ""
    exec_html = f"<span class=proj-exec>{e(exec_name)}</span>" if exec_name else ""
    return (
        "<div class=proj-item>"
        f"<div class=proj-item-t><a href='{e(url_for('/task/' + t['id']))}'>"
        f"{e(t['title'])}</a></div>"
        f"<div class=proj-item-r>{due_chip}{exec_html}"
        f"<span class='wd-chip {st_cls}'>{e(st_lbl)}</span></div>"
        "</div>"
    )


def _proj_tbl(task_rows: list[dict], tz: ZoneInfo, names: dict) -> str:
    rows = "".join(_proj_task_row(t, tz, names) for t in task_rows)
    return f"<div class=proj-list>{rows}</div>"


def _proj_card(
    p: dict,
    tz: ZoneInfo,
    names: dict,
    *,
    owner_csrf: str,
    show_done: bool,
    span_full: bool = False,
) -> str:
    done, total = p["progress"]["done"], p["progress"]["total"]
    pct = int(100 * done / total) if total else 0
    counts = " · ".join(f"{STATE_LABELS.get(k, k)} {v}" for k, v in sorted(p["counts"].items()))
    due_bit = (
        f" · 最近官方期限 {_local(p['next_official_due'], tz, '%m-%d')}"
        if p["next_official_due"]
        else ""
    )
    all_tasks = list(p["tasks"])
    open_tasks = sorted(
        [t for t in all_tasks if t.get("state") not in ("DONE", "CANCELLED")],
        key=lambda t: (
            _PROJ_STATE_ORDER.get(t.get("state", ""), 9),
            t.get("official_due_at") or "9999",
            t.get("title") or "",
        ),
    )
    closed_tasks = [t for t in all_tasks if t.get("state") in ("DONE", "CANCELLED")]
    visible_open = open_tasks[:_PROJ_VISIBLE_CAP]
    overflow_open = open_tasks[_PROJ_VISIBLE_CAP:]
    if visible_open:
        table = _proj_tbl(visible_open, tz, names)
    elif closed_tasks:
        table = '<p class="empty">当前没有未完成任务</p>'
    else:
        table = '<p class="empty">没有任务</p>'
    more_html = (
        f"<details class=proj-fold><summary>展开其余 {len(overflow_open)} 条未完成任务</summary>"
        f"{_proj_tbl(overflow_open, tz, names)}</details>"
        if overflow_open
        else ""
    )
    done_html = ""
    if closed_tasks:
        open_attr = " open" if show_done else ""
        done_html = (
            f"<details class=proj-fold{open_attr}>"
            f"<summary>显示已完成 / 已取消项（{len(closed_tasks)}）</summary>"
            f"{_proj_tbl(closed_tasks, tz, names)}</details>"
        )
    blocked = f" · <span class=warn>阻塞 {p['blocked']}</span>" if p["blocked"] else ""
    goal = f"<div class=meta>目标：{e(p['goal'])}</div>" if p.get("goal") else ""
    st_lbl = PROJECT_STATE_LABELS.get(p.get("state"), p.get("state", ""))
    st_tag = f"<span class=tag>{e(st_lbl)}</span>" if p.get("id") and st_lbl else ""
    edit = (
        project_edit_form(owner_csrf, p, back="/projects")
        if (owner_csrf and p.get("id"))
        else ""
    )
    if p.get("state") in ("done", "cancelled"):
        card_cls = "proj-card done"
    elif p.get("id"):
        card_cls = "proj-card active"
    else:
        card_cls = "proj-card unassigned"
    if span_full and p.get("id"):
        card_cls += " span-full"
    foot_inner = f"{more_html}{done_html}{edit}"
    foot_html = f"<div class=proj-foot>{foot_inner}</div>" if foot_inner else ""
    return (
        f"<section class='{card_cls}'><h2>{st_tag}{e(p['title'])}</h2>{goal}"
        f"<div class=meta>进度 {done}/{total}{due_bit}{blocked}</div>"
        f"<div class=bar><i style='width:{pct}%'></i></div><div class=meta>{counts}</div>"
        f"{table}{foot_html}</section>"
    )


def _proj_card_weight(p: dict, show_done: bool) -> float:
    open_tasks = [t for t in p["tasks"] if t.get("state") not in ("DONE", "CANCELLED")]
    closed_tasks = [t for t in p["tasks"] if t.get("state") in ("DONE", "CANCELLED")]
    w = 4.5
    goal = (p.get("goal") or "").strip()
    if goal:
        w += 1.2 * max(1, (len(goal) + 27) // 28)
    vis_open = open_tasks[:_PROJ_VISIBLE_CAP]
    if vis_open:
        w += sum(1.35 + (0.65 if len(t.get("title") or "") > 26 else 0.0) for t in vis_open)
    else:
        w += 1.0
    if len(open_tasks) > _PROJ_VISIBLE_CAP:
        w += 1.0
    if closed_tasks:
        w += 1.0
        if show_done:
            w += 1.35 * len(closed_tasks)
    return w


def _is_standing_project(p: dict) -> bool:
    if not p.get("id"):
        return False
    if (p.get("title") or "").strip() == "开发进度":
        return True
    ts = p.get("tasks") or []
    return bool(ts) and all((t.get("title") or "").strip().endswith("开发进度") for t in ts)


def render_projects(
    tasks,
    actor,
    database: str,
    now: str,
    *,
    project: str | None = None,
    requester: str | None = None,
    owner: bool = False,
    owner_csrf: str = "",
    notice: str = "",
    show_done: bool = False,
) -> str:
    del tasks
    tz, names = _ctx(actor, database)
    pool = views.projects(database, actor=actor, project_id=project, requester_id=requester)[
        "projects"
    ]

    def _render_grid(items: list[dict], *, extra_style: str = "") -> str:
        named = sorted(
            [p for p in items if p.get("id")],
            key=lambda p: (-_proj_card_weight(p, show_done), p.get("title") or ""),
        )
        unassigned = [p for p in items if not p.get("id")]
        style_attr = f" style='{extra_style}'" if extra_style else ""
        odd_tail = len(named) % 2 == 1
        named_html = "".join(
            _proj_card(
                p,
                tz,
                names,
                owner_csrf=owner_csrf,
                show_done=show_done,
                span_full=(odd_tail and idx == len(named) - 1),
            )
            for idx, p in enumerate(named)
        )
        unassigned_html = "".join(
            _proj_card(p, tz, names, owner_csrf=owner_csrf, show_done=show_done)
            for p in unassigned
        )
        return f"<div class=proj-grid{style_attr}>{named_html}{unassigned_html}</div>"

    extra_q = {"show_done": "1"} if show_done else {}
    form = _filters(
        "/projects", actor, database, {"project": project, "requester": requester}, extra_q
    )
    toggle_q = {
        k: v
        for k, v in (
            ("project", project or ""),
            ("requester", requester or ""),
            ("show_done", "" if show_done else "1"),
        )
        if v
    }
    toggle_href = url_for("/projects" + (f"?{urlencode(toggle_q)}" if toggle_q else ""))
    toggle_lbl = "隐藏已完成任务" if show_done else "显示全部已完成项"
    bar = f"<div class=proj-bar>{form}<a class=btn href='{e(toggle_href)}'>{toggle_lbl}</a></div>"
    create = project_create_form(owner_csrf, back="/projects") if owner_csrf else ""

    if project:
        active_pool, standing_pool, closed_pool = pool, [], []
    else:
        closed_pool = [p for p in pool if p.get("state") in ("done", "cancelled")]
        standing_pool = [
            p
            for p in pool
            if p.get("state") not in ("done", "cancelled") and _is_standing_project(p)
        ]
        active_pool = [
            p
            for p in pool
            if p.get("state") not in ("done", "cancelled") and not _is_standing_project(p)
        ]
    active_html = (
        _render_grid(active_pool) if active_pool else '<p class="empty">没有进行中的项目</p>'
    )
    standing_html = (
        "<details class='owner' style='margin-top:12px'>"
        f"<summary>开发进度卡（{len(standing_pool)} 个项目，已折叠）</summary>"
        f"{_render_grid(standing_pool, extra_style='margin-top:8px')}</details>"
        if standing_pool
        else ""
    )
    closed_html = (
        "<details class='owner' style='margin-top:12px'>"
        f"<summary>已完成/已取消的项目（{len(closed_pool)}）</summary>"
        f"{_render_grid(closed_pool, extra_style='margin-top:8px')}</details>"
        if closed_pool
        else ""
    )
    body = notice + create + bar + active_html + standing_html + closed_html
    totals = _spine_totals(
        [("进行/活跃", len(active_pool), ""), ("已完成/取消", len(closed_pool), "")]
    )
    return _sheet_page(
        "项目池",
        "projects",
        body,
        now,
        tz,
        dek="每个项目默认只显示前 6 条未完成任务，已完成项默认折叠隐藏",
        owner=owner,
        spine_extra=totals,
    )


# ------------------------------------------------------------------------------ Schedules & Watches
def render_schedules(
    tasks,
    actor,
    database: str,
    now: str,
    *,
    project: str | None = None,
    owner: bool = False,
    owner_csrf: str = "",
    notice: str = "",
) -> str:
    del tasks
    tz, _ = _ctx(actor, database)
    data = views.schedules(database, actor=actor, project_id=project)
    projects = _workspace_projects(database, actor.workspace_id, project)
    proj_map = dict(projects)

    def sched_card(s):
        tpl = s.get("template") or {}
        n = s.get("interval_n") or 1
        unit = {"daily": "天", "weekly": "周", "monthly": "月"}.get(s["frequency"], s["frequency"])
        cadence = f"每 {n} {unit}" if n > 1 else FREQ_LABELS.get(s["frequency"], s["frequency"])
        st_tag = (
            f"<span class='tag {'ok' if s['active'] else ''}'>"
            f"{'启用' if s['active'] else '停用'}</span>"
        )
        used = s["occurrences"]
        if s.get("max_occurrences"):
            rem = max(0, s["max_occurrences"] - used)
            run_line = f" · 已触发 {used}/{s['max_occurrences']} 次（还剩 {rem} 次）"
        else:
            run_line = f" · 已触发 {used} 次"
        pid = tpl.get("project_id")
        proj_line = f" · 项目 {e(proj_map.get(pid, pid))}" if pid else ""
        btn = (
            schedule_toggle_button(owner_csrf, s["id"], bool(s["active"]), back="/schedules")
            if owner_csrf
            else ""
        )
        return (
            f"{st_tag}<b>{e(s['title'])}</b>"
            f"<div class=meta>{e(cadence)} {e(s['local_time'])} · 下次 {e(s['next_fire_local'])}"
            f"{run_line}{proj_line}</div>{btn}"
        )

    def watch_card(w):
        k = WATCH_KIND_LABELS.get(w["source_kind"], w["source_kind"])
        tlink = (
            f"<a href='{e(url_for('/task/' + w['task_id']))}'>"
            f"{e(w.get('task_title') or w['task_id'])}</a> · "
            if w.get("task_id")
            else ""
        )
        btn = (
            watch_cancel_button(
                owner_csrf, w["id"], w.get("task_id"), w.get("task_version"), back="/schedules"
            )
            if owner_csrf and w["status"] == "watching"
            else ""
        )
        obs = w.get("last_observed_value") or "未观测"
        return (
            f"{tlink}{e(k)} · {e(w['target_ref'])}"
            f"<div class=meta>期望 {e(w['expected_value'])} · 当前 {e(obs)}"
            f" · {e(w['status'])}</div>{btn}"
        )

    create_forms = ""
    if owner_csrf:
        with closing(connect(database)) as conn:
            open_tasks = [
                (r[0], r[1])
                for r in conn.execute(
                    """SELECT id, title FROM tasks
                       WHERE workspace_id=? AND state NOT IN ('DONE','CANCELLED')
                       ORDER BY updated_at DESC, title LIMIT 100""",
                    (actor.workspace_id,),
                )
            ]
        create_forms = schedule_create_form(owner_csrf, projects, back="/schedules")
        if open_tasks:
            create_forms += watch_create_form(owner_csrf, open_tasks, back="/schedules")

    proj_opts = "".join(
        f"<option value='{e(pid)}'{' selected' if project == pid else ''}>{e(pt)}</option>"
        for pid, pt in projects
    )
    filt = (
        f"<form class=filters method=get action='{e(url_for('/schedules'))}'>"
        f"<label>项目 <select name=project><option value=''>全部</option>"
        f"{proj_opts}</select></label>"
        "<button type=submit>筛选</button></form>"
    )
    body = (
        f"{notice}{create_forms}{filt}"
        f"<div class=grid><section><h2>周期任务规则</h2>"
        f"{_list(data['schedules'], sched_card, empty='还没有周期任务')}</section>"
        f"<section><h2>外部监控</h2>"
        f"{_list(data['watches'], watch_card, empty='还没有外部监控')}</section></div>"
    )
    active_sch = sum(1 for s in data["schedules"] if s.get("active"))
    active_w = sum(1 for w in data["watches"] if w.get("status") == "watching")
    totals = _spine_totals([("启用周期", active_sch, ""), ("外部监控", active_w, "")])
    return _sheet_page(
        "周期与监控",
        "schedules",
        body,
        now,
        tz,
        dek="周期规则与外部 GitHub CI/PR 监控",
        owner=owner,
        spine_extra=totals,
    )


# ----------------------------------------------------------------------------------- Life
def _require_owner_role(conn, actor) -> None:
    row = conn.execute(
        """SELECT m.role FROM memberships m JOIN principals p ON p.id=m.principal_id
           WHERE m.workspace_id=? AND m.principal_id=? AND m.active=1 AND p.active=1""",
        (actor.workspace_id, actor.principal_id),
    ).fetchone()
    if row is None or row["role"] != actor.role:
        raise Forbidden("actor is not an active member with this role")
    if row["role"] != "owner":
        raise Forbidden("the life view is for the workspace owner only")


def _fmt_score(v: float | None) -> str:
    return "—" if v is None else f"{v:g}"


def render_life(actor, database: str, now: str, adapter, *, owner: bool = False) -> str:
    """Owner only. Shows Facetide's confirmed state as Facetide reports it."""
    with closing(connect(database)) as conn:
        _require_owner_role(conn, actor)
    tz, _ = _ctx(actor, database)
    state = (
        adapter.summary()
        if adapter
        else {"status": "not_configured", "summary": None, "fetched_at": None}
    )
    status = state["status"]
    notes = {
        "fresh": "",
        "stale": f"Facetide 暂时连不上，显示 {_local(state['fetched_at'], tz)} 的数据",
        "unavailable": "Facetide 暂时连不上，还没有可显示的数据",
        "not_configured": "还没有接入 Facetide",
    }
    s = state.get("summary")
    if not s:
        body = f'<section><p class="empty">{notes[status]}</p></section>'
        return _sheet_page("生活", "life", body, now, tz, dek="来源：Facetide（只读）", owner=owner)
    latest, previous = s.get("latest"), s.get("previous")
    scale = s.get("score_scale") or {"min": 0, "max": 10}
    domain_names = {d["domain_id"]: d["name"] for d in s.get("domains", [])}

    def score_rows() -> str:
        out = []
        span = (scale["max"] - scale["min"]) or 1
        for d in s.get("domains", []):
            now_v = latest["domain_scores"].get(d["domain_id"]) if latest else None
            prev_v = previous["domain_scores"].get(d["domain_id"]) if previous else None
            if now_v is None or prev_v is None:
                delta = ""
            else:
                d_cls = "ok" if now_v > prev_v else ("warn" if now_v < prev_v else "meta")
                sign = "+" if now_v > prev_v else ""
                delta = f"<span class='{d_cls}'>{sign}{now_v - prev_v:g}</span>"
            pct = 0 if now_v is None else int(100 * (now_v - scale["min"]) / span)
            out.append(
                f"<tr><td>{e(d['name'])}</td>"
                f"<td style='width:40%'><div class=bar><i style='width:{pct}%'></i></div></td>"
                f"<td class=num>{_fmt_score(now_v)}</td>"
                f"<td class=num>{_fmt_score(prev_v)}</td><td class=num>{delta}</td></tr>"
            )
        return "".join(out)

    def period(r: dict) -> str:
        return (
            f"{e(r['period_start'])} ~ {e(r['period_end'])}"
            f"（确认于 {e(_local(r['confirmed_at'], tz))}）"
        )

    if latest:
        prev_line = f"<br>上期 {period(previous)}" if previous else "<br>上期：没有"
        wheel = (
            f"<section><h2>人生轮 · 七领域</h2>"
            f"<div class=meta>本期 {period(latest)}{prev_line}</div>"
            "<div class=table-scroll><table><tr><th>领域</th><th></th>"
            "<th class=num>本期</th><th class=num>上期</th><th class=num>变化</th></tr>"
            f"{score_rows()}</table></div>"
            f"<div class=meta>满分 {_fmt_score(scale['max'])}；没打分的领域显示 —，不做推断</div>"
            "</section>"
        )
    else:
        wheel = '<section><h2>人生轮</h2><p class="empty">还没有确认过的评估</p></section>'
    def _axis_card(key: str, title: str) -> str:
        body_part = (
            f"<p>{e(latest[key])}</p>"
            if latest and latest.get(key)
            else "<p class=empty>（本期没写）</p>"
        )
        return f"<section><h2>{title}</h2>{body_part}</section>"

    axes = "".join(
        _axis_card(key, title)
        for key, title in (("personal_growth", "成长"), ("self_realization", "自我实现"))
    )

    def _goal_row(g: dict) -> str:
        doms = "、".join(domain_names.get(d, d) for d in g["domain_ids"])
        return (
            f"{e(g['title'])}<div class=meta>{e(g['status'])} · 够了的标准："
            f"{e(g['enough_condition'])} · {e(doms)}</div>"
        )

    goals = _list(s.get("goals", []), _goal_row, empty="没有目标")
    body = f"<div class=grid>{wheel}{axes}<section><h2>长期目标</h2>{goals}</section></div>"
    sub = "来源：Facetide（只读）" + (
        f" · {notes[status]}" if notes[status] else f" · 更新于 {_local(state['fetched_at'], tz)}"
    )
    totals = _spine_totals(
        [("领域", len(s.get("domains", [])), ""), ("长期目标", len(s.get("goals", [])), "")]
    )
    return _sheet_page("生活", "life", body, now, tz, dek=sub, owner=owner, spine_extra=totals)
