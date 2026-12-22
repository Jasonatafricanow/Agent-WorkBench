"""Isolated collaboration portal for external/colleague requesters (e.g. external partner account).

Every query goes through SqliteTaskService / views with `role="requester"`, enforcing SQL-level
isolation: a requester only ever sees tasks where `requester_id == actor.principal_id`, never internal
soft dues, reminders, agent runs, executors, devices, or the owner's private tasks.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from contextlib import closing
from html import escape
from zoneinfo import ZoneInfo

from .errors import InvalidOperation
from .owner_ui import _local_input_to_utc
from .panel_base import url_for
from .storage import connect
from .task_service import REQUESTER_EVENT_SCOPE

REQUESTER_CSS = """
.mail{display:grid;grid-template-columns:320px minmax(0,1fr);background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r-lg);min-height:calc(100vh - 190px);overflow:hidden}
.mail .rail{padding:12px;border-right:1px solid var(--line);background:var(--pb-bg)}
.mail .rail .grp{display:flex;justify-content:space-between;font-size:12px;font-weight:600;color:var(--muted);margin:12px 4px 4px}
@media (max-width:1000px){
  .mail{display:flex;flex-direction:column;min-height:0}
  .mail .rail{border-right:0;border-bottom:1px solid var(--line);max-height:none;word-break:normal}
  .mail.has-sel .pane{order:-1;border-bottom:1px solid var(--line)}
}
"""

e = lambda v: escape("" if v is None else str(v), quote=True)

STATE_LABELS = {
    "INBOX": "待受理", "READY": "已排期", "DOING": "处理中",
    "WAITING": "等待确认", "BLOCKED": "暂停/阻塞", "DONE": "已完成", "CANCELLED": "已取消",
}
KIND_LABELS = {
    "created": "已提交派单", "state_changed": "状态更新", "official_due_set": "更新截止时间",
    "human_action_requested": "请你确认/处理", "human_action_responded": "你已回复",
    "deliverable_submitted": "已提交交付物", "deliverable_accepted": "你已验收通过",
    "deliverable_rejected": "你已退回修改", "deliverable_review_required": "你已提出修改意见",
    "requester_note": "你的补充留言",
}
REQ_KIND_LABELS = {
    "input": "需要补充信息", "decision": "请你确认决策", "review": "请你复核",
    "execution": "请你协助处理", "exception": "异常处理",
}
DLV_LABELS = {
    "DRAFT": ("准备中", ""), "SUBMITTED": ("待你验收", "warn"), "ACKNOWLEDGED": ("待你验收", "do"),
    "REVIEW_REQUIRED": ("已退回修改", "bad"), "ACCEPTED": ("已验收通过", "ok"), "REJECTED": ("已退回", "bad"),
}


def requester_csrf(token: str) -> str:
    return hmac.new(token.encode(), b"workbench-requester-form", hashlib.sha256).hexdigest()


def _hidden(csrf: str, back: str, **extra) -> str:
    fields = {"csrf": csrf, "nonce": secrets.token_hex(12), "back": back, **extra}
    return "".join(f"<input type=hidden name={k} value='{e(v)}'>" for k, v in fields.items())


def _local(ts: str | None, tz: ZoneInfo, fmt: str = "%m-%d %H:%M") -> str:
    if not ts:
        return ""
    from datetime import datetime
    return datetime.fromisoformat(ts[:-1] + "+00:00").astimezone(tz).strftime(fmt)


def render_requester_dashboard(tasks, actor, database: str, now: str, *, selected: str | None = None,
                               csrf: str = "", notice: str = "") -> str:
    from .dashboard import _ctx, _deliverable_attachments_map, _human_attachments, _page, render_inline_attachments
    tz, names = _ctx(actor, database)
    my_name = names.get(actor.principal_id, actor.principal_id)
    ov = tasks.overview(actor=actor, limit=100)
    my_tasks = ov.get("tasks", [])
    with closing(connect(database)) as conn:
        pending_actions = [dict(r) for r in conn.execute(
            """SELECT h.id, h.task_id, h.request_kind, h.title, h.request_json, h.due_at, h.created_at, t.title AS task_title
               FROM human_action_requests h
               LEFT JOIN tasks t ON t.workspace_id=h.workspace_id AND t.id=h.task_id
               WHERE h.workspace_id=? AND h.assignee_principal_id=? AND h.status IN ('pending','in_progress')
               ORDER BY h.due_at IS NULL, h.due_at, h.created_at""",
            (actor.workspace_id, actor.principal_id))]
        pending_dlvs = [dict(r) for r in conn.execute(
            """SELECT d.id, d.task_id, d.title, d.artifact_ref, d.status, d.revision, t.title AS task_title
               FROM deliverables d JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
               WHERE d.workspace_id=? AND t.requester_id=? AND d.status IN ('SUBMITTED','ACKNOWLEDGED')
               ORDER BY d.updated_at DESC""",
            (actor.workspace_id, actor.principal_id))]
        owner_row = conn.execute(
            "SELECT p.display_name FROM workspaces w JOIN principals p ON p.id=w.owner_id WHERE w.id=?",
            (actor.workspace_id,)).fetchone()
        owner_name = owner_row[0] if owner_row else "负责人"

    req_ops = e(url_for("/requester/ops"))
    back_url = f"/task/{selected}" if selected else "/"
    add_form = (
        f"<div class=quick><form method=post action='{req_ops}'>{_hidden(csrf, back_url, action='create_request')}"
        f"<input type=text name=title placeholder='向{e(owner_name)}派单：需要办什么事？' required maxlength=200>"
        "<button class=primary>提交派单</button>"
        f"<details{' open' if not selected else ''}><summary>补充说明与期望截止日期（可选）</summary><div class=more>"
        "<textarea name=goal rows=2 placeholder='详细要求、背景信息或交付标准（可空）' maxlength=2000></textarea>"
        "<label>期望/官方截止 <input type=date name=official_due></label>"
        "</div></details></form></div>"
    )

    open_list = [t for t in my_tasks if t["state"] not in ("DONE", "CANCELLED")]
    closed_list = [t for t in my_tasks if t["state"] in ("DONE", "CANCELLED")]
    pending_dlv_tids = {d["task_id"] for d in pending_dlvs}

    def rail_item(t):
        sel = " sel" if t["id"] == selected else ""
        due = t.get("official_due_local") or _local(t.get("official_due_at"), tz, "%m-%d")
        st = STATE_LABELS.get(t["state"], t["state"])
        badge = "<span class='chip warn'>待验收</span> " if t["id"] in pending_dlv_tids else ""
        meta = f"{st}{' · 截止 ' + due if due else ''}"
        return f"<a class='it{sel}' href='{e(url_for('/task/' + t['id']))}'><span class=t>{badge}{e(t['title'])}</span><span class=m>{e(meta)}</span></a>"

    rail_groups = []
    if open_list:
        rail_groups.append(f"<div class=grp>进行中 / 待办 <span>{len(open_list)}</span></div>" + "".join(rail_item(t) for t in open_list))
    if closed_list:
        rail_groups.append(f"<details class=fold-list><summary>已办结（{len(closed_list)}）</summary>"
                           + "".join(rail_item(t) for t in closed_list[:30]) + "</details>")
    if not rail_groups:
        rail_groups.append("<p class=empty style='padding:12px'>还没有派单记录，在上方可直接发一条新派单</p>")

    dlv_atts_cache: dict[str, dict[str, list[dict]]] = {}

    def _atts_for_dlv(task_id: str, dlv_id: str) -> list[dict]:
        if task_id not in dlv_atts_cache:
            dlv_atts_cache[task_id] = _deliverable_attachments_map(database, actor.workspace_id, task_id)
        return dlv_atts_cache[task_id].get(dlv_id) or []

    def action_card(h):
        req = json.loads(h.get("request_json") or "{}")
        ask = h.get("title") or req.get("ask") or req.get("question") or req.get("summary") or h["request_kind"]
        detail_txt = req.get("ask") if req.get("ask") and req.get("ask") != ask else ""
        kind_lbl = REQ_KIND_LABELS.get(h["request_kind"], h["request_kind"])
        due = f" · 截止 {_local(h['due_at'], tz)}" if h.get("due_at") else ""
        tlink = f" · <a href='{e(url_for('/task/' + h['task_id']))}'>{e(h['task_title'] or '查看任务')}</a>" if h.get("task_id") else ""
        atts_html = render_inline_attachments(_human_attachments(database, actor.workspace_id, h))
        form = (f"<form method=post action='{req_ops}' class=inline-act>"
                f"{_hidden(csrf, back_url, action='respond_human_action', human_action_id=h['id'])}"
                "<input type=text name=reply placeholder='输入你的答复或确认意见' required maxlength=1000>"
                "<button class=primary>回复</button></form>")
        det_html = f"<div class=meta>{e(detail_txt)}</div>" if detail_txt else ""
        return f"<div><b>{e(ask)}</b>{det_html}{atts_html}<div class=meta>{e(kind_lbl)}{due}{tlink}</div>{form}</div>"

    def dlv_card(d, show_task: bool = False):
        lbl, cls = DLV_LABELS.get(d["status"], (d["status"], ""))
        ref_str = d.get("artifact_ref") or ""
        ref_html = (f"<a href='{e(ref_str)}' target=_blank rel=noopener>{e(ref_str)}</a>"
                    if ref_str.startswith(("http://", "https://")) else e(ref_str))
        tlink = f"<div class=meta>所属派单：<a href='{e(url_for('/task/' + d['task_id']))}'>{e(d.get('task_title') or '查看任务')}</a></div>" if show_task else ""
        atts_html = render_inline_attachments(_atts_for_dlv(d["task_id"], d["id"]))
        forms = ""
        if d["status"] in ("SUBMITTED", "ACKNOWLEDGED"):
            acc = (f"<form method=post action='{req_ops}' class=inline-act>"
                   f"{_hidden(csrf, back_url, action='review_deliverable', deliverable_id=d['id'], decision='ACCEPTED')}"
                   "<button class=primary>✅ 确认验收</button></form>")
            rev = (f"<form method=post action='{req_ops}' class=inline-act>"
                   f"{_hidden(csrf, back_url, action='review_deliverable', deliverable_id=d['id'], decision='REVIEW_REQUIRED')}"
                   "<input type=text name=reason placeholder='填写修改意见或退回原因' required maxlength=600>"
                   "<button class=danger>退回修改</button></form>")
            forms = acc + rev
        return (f"<div class=dlv-card><b>{e(d['title'])}</b> <span class='chip {cls}'>{e(lbl)}</span> "
                f"<span class=meta>v{d['revision']}</span>{tlink}"
                f"<div class=meta>{ref_html}</div>{atts_html}{forms}</div>")

    if selected:
        view = tasks.read(actor=actor, task_id=selected)
        t = view["task"]
        st = STATE_LABELS.get(t["state"], t["state"])
        chip = {"WAITING": "warn", "DOING": "do", "READY": "do", "DONE": "ok", "BLOCKED": "bad"}.get(t["state"], "")
        with closing(connect(database)) as conn:
            t_goal = conn.execute("SELECT goal FROM tasks WHERE workspace_id=? AND id=?", (actor.workspace_id, selected)).fetchone()
            goal_text = t_goal[0] if t_goal else ""
            dlvs = [dict(r) for r in conn.execute(
                """SELECT id, task_id, title, artifact_ref, status, revision, updated_at FROM deliverables
                   WHERE workspace_id=? AND task_id=? ORDER BY updated_at DESC""",
                (actor.workspace_id, selected))]
            evs = [dict(r) for r in conn.execute(
                f"""SELECT e.kind, e.actor_id, e.reason, e.after_json, e.occurred_at FROM task_events e JOIN tasks t ON t.workspace_id=e.workspace_id AND t.id=e.task_id
                    WHERE e.workspace_id=? AND e.task_id=?
                      AND (({REQUESTER_EVENT_SCOPE[4:]})
                           OR (t.requester_id=? AND e.kind IN ('deliverable_submitted','deliverable_accepted','deliverable_rejected','deliverable_review_required')))
                    ORDER BY e.occurred_at DESC, e.rowid DESC LIMIT 50""",
                (actor.workspace_id, selected, actor.principal_id, actor.principal_id, actor.principal_id))]
        task_actions = [h for h in pending_actions if h.get("task_id") == selected]
        act_html = (f"<section class=alert><h3>需要你回复/确认</h3><ul>"
                    + "".join(f"<li>{action_card(h)}</li>" for h in task_actions) + "</ul></section>"
                    if task_actions else "")
        due_val = t.get("official_due_local") or _local(t.get("official_due_at"), tz)
        facts = [("状态", st), ("截止时间", due_val), ("需求说明", goal_text)]
        facts_html = "".join(f"<div><dt>{k}</dt><dd class=pre>{e(v)}</dd></div>" for k, v in facts if v)
        dlv_html = (f"<h3 class=sub-h>交付物与验收</h3>" + "".join(dlv_card(d) for d in dlvs) if dlvs else "")
        steps = []
        for ev in evs:
            lbl = KIND_LABELS.get(ev["kind"], e(ev["kind"]))
            if ev["kind"] == "state_changed" and ev.get("after_json"):
                to_s = json.loads(ev["after_json"]).get("state")
                if to_s:
                    lbl = f"{lbl}：{STATE_LABELS.get(to_s, to_s)}"
            who = names.get(ev["actor_id"], ev["actor_id"])
            steps.append(f"<li class=ev><div class=when>{_local(ev['occurred_at'], tz)} · {e(who)}</div>"
                         f"<div class=what>{lbl}{'：' + e(ev['reason']) if ev.get('reason') else ''}</div></li>")
        note_form = (f"<section class=owner><h2>给{e(owner_name)}补充留言</h2>"
                     f"<form method=post action='{req_ops}'>{_hidden(csrf, back_url, action='requester_note', task_id=selected)}"
                     "<input type=text name=text placeholder='补充信息、修改意见或催办留言' required maxlength=1500>"
                     "<button class=primary>发送留言</button></form></section>")
        right = (f"<div class=head><div><h2>{e(t['title'])}</h2><div class=who><span>派单人 <b>{e(my_name)}</b></span>"
                 f"<span>承接人 <b>{e(owner_name)}</b></span></div></div>"
                 f"<div class=chips><span class='chip {chip}'>{e(st)}</span></div></div>"
                 f"{act_html}{dlv_html}{'<dl class=facts>' + facts_html + '</dl>' if facts_html else ''}"
                 f"<h3 class=sub-h>进度记录</h3>"
                 f"{'<ol class=thread>' + ''.join(steps) + '</ol>' if steps else '<p class=empty>等待受理中</p>'}{note_form}")
    else:
        act_html = (f"<section class=alert><h3>待你回复/确认（{len(pending_actions)}）</h3><ul>"
                    + "".join(f"<li>{action_card(h)}</li>" for h in pending_actions) + "</ul></section>"
                    if pending_actions else "")
        dlv_alert = (f"<section class=alert><h3>📦 待你验收的交付物（{len(pending_dlvs)}）</h3>"
                     + "".join(dlv_card(d, show_task=True) for d in pending_dlvs) + "</section>"
                     if pending_dlvs else "")
        summary_cards = (
            f"<div class=slots>"
            f"<div class=slot><b>进行中 / 待受理</b>{len(open_list)} 件</div>"
            f"<div class=slot><b>待你回复 / 验收</b>{len(pending_actions) + len(pending_dlvs)} 件</div>"
            f"<div class=slot><b>已完成</b>{len(closed_list)} 件</div></div>"
        )
        right = (f"{act_html}{dlv_alert}{summary_cards}"
                 f"<p class=quiet>在左侧点击任意一条派单查看进度与留言，或在左上角直接向 {e(owner_name)} 发送新派单。</p>")

    body = f"{notice}<div class='mail{' has-sel' if selected else ''}'><aside class=rail>{add_form}{''.join(rail_groups)}</aside><div class=pane>{right}</div></div>"
    return _page("协作工作台", "work", body, now, tz, sub=my_name, requester=True, wide=True)


def run_requester_form(app, actor, form: dict) -> str:
    """Execute one authenticated requester form action via TaskService + wake/outbox notice."""
    from .runtime_bridge import WakeEvent, WakeEventStore
    action = form.get("action")
    nonce = (form.get("nonce") or secrets.token_hex(8))[:40]
    ws = actor.workspace_id
    src = f"requester-web:{actor.principal_id}:{nonce}"
    with closing(connect(app.db)) as conn:
        tz_row = conn.execute("SELECT timezone, owner_id FROM workspaces WHERE id=?", (ws,)).fetchone()
        tz = ZoneInfo(tz_row[0])
        owner_id = tz_row[1]
        req_name_row = conn.execute("SELECT display_name FROM principals WHERE id=?", (actor.principal_id,)).fetchone()
        req_name = req_name_row[0] if req_name_row else actor.principal_id

    if action == "create_request":
        title = (form.get("title") or "").strip()
        if not title:
            raise InvalidOperation("请填写需要办理的事项标题", field="title")
        goal = (form.get("goal") or "").strip()
        due_raw = (form.get("official_due") or "").strip()
        op = {
            "op": "create_task",
            "title": title,
            "goal": goal,
            "evidence_type": "explicit_user",
            "reason": f"{req_name} 通过协作工作台派单",
            "source_ref": src,
        }
        if due_raw:
            op["official_due_at"] = _local_input_to_utc(due_raw, tz)
        res = app.tasks.apply(actor=actor, idempotency_key=f"req:{actor.principal_id}:{nonce}", operations=[op])[0]
        tid = res["task_id"]
        now = app.clock()
        WakeEventStore(app.db).enqueue(WakeEvent(
            ws, f"wake-{secrets.token_hex(16)}", f"workbench.requester:{actor.principal_id}",
            f"create:{tid}", "user_message", src, now, task_id=tid))
        app.delivery.enqueue(
            workspace_id=ws, task_id=tid, recipient_id=owner_id, channel="telegram",
            payload={"kind": "requester_task", "text": f"收到 {req_name} 新派单：{title}"},
            dedupe_key=f"req:create:{tid}")
        return "已提交派单，对方将会收到提醒"

    if action == "requester_note":
        tid = (form.get("task_id") or "").strip()
        text = (form.get("text") or "").strip()
        if not tid or not text:
            raise InvalidOperation("请填写留言内容", field="text")
        res = app.tasks.apply(actor=actor, idempotency_key=f"req:{actor.principal_id}:{nonce}", operations=[{
            "op": "append_progress", "task_id": tid, "text": text,
            "evidence_type": "explicit_user", "source_ref": src,
        }])[0]
        now = app.clock()
        WakeEventStore(app.db).enqueue(WakeEvent(
            ws, f"wake-{secrets.token_hex(16)}", f"workbench.requester:{actor.principal_id}",
            f"note:{res['event_id']}", "user_message", src, now, task_id=tid))
        app.delivery.enqueue(
            workspace_id=ws, task_id=tid, recipient_id=owner_id, channel="telegram",
            payload={"kind": "requester_note", "text": f"{req_name} 留言：{text[:200]}"},
            dedupe_key=f"req:note:{res['event_id']}")
        return "留言已发送"

    if action == "respond_human_action":
        hid = (form.get("human_action_id") or "").strip()
        reply = (form.get("reply") or "").strip()
        if not hid or not reply:
            raise InvalidOperation("请填写回复内容", field="reply")
        res = app.tasks.apply(actor=actor, idempotency_key=f"req:{actor.principal_id}:{nonce}", operations=[{
            "op": "respond_human_action", "human_action_id": hid,
            "response": {"reply": reply}, "reason": reply,
            "evidence_type": "explicit_user", "source_ref": src,
        }])[0]
        app.delivery.enqueue(
            workspace_id=ws, task_id=res.get("task_id"), recipient_id=owner_id, channel="telegram",
            payload={"kind": "requester_reply", "text": f"{req_name} 已回复问题：{reply[:200]}"},
            dedupe_key=f"req:reply:{hid}")
        return "已发送回复"

    if action == "review_deliverable":
        did = (form.get("deliverable_id") or "").strip()
        decision = (form.get("decision") or "").strip()
        reason = (form.get("reason") or "").strip()
        if decision not in ("ACCEPTED", "REVIEW_REQUIRED", "REJECTED"):
            raise InvalidOperation("不支持的验收操作", field="decision")
        if decision in ("REVIEW_REQUIRED", "REJECTED") and not reason:
            raise InvalidOperation("退回修改时请填写意见", field="reason")
        res = app.tasks.apply(actor=actor, idempotency_key=f"req:{actor.principal_id}:{nonce}", operations=[{
            "op": "update_deliverable", "deliverable_id": did, "status": decision,
            "reason": reason or f"{req_name} 验收通过",
            "evidence_type": "explicit_user", "source_ref": src,
        }])[0]
        app.delivery.enqueue(
            workspace_id=ws, task_id=res.get("task_id"), recipient_id=owner_id, channel="telegram",
            payload={"kind": "requester_review",
                     "text": f"{req_name} 交付物验收结论：{decision}" + (f"（{reason[:160]}）" if reason else "")},
            dedupe_key=f"req:review:{did}:{nonce}")
        return "已确认验收通过" if decision == "ACCEPTED" else "已退回修改，对方将收到提醒并继续处理"

    raise InvalidOperation("不支持的操作", field="action")
