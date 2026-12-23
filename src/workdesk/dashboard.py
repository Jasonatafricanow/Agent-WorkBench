"""Server-rendered dashboard: Work, Calendar, Timeline, Projects, Life.

No scripts. Signed in with the read-only dashboard password every page is a GET and nothing here writes.
Signed in with the owner token, the Work and Task pages also carry the owner's forms (owner_ui.py), which
post to /owner/ops; rendering itself still never writes. Business data comes through TaskService / `views` (workspace + role checked);
the Life view reads Facetide through `LifeStateAdapter` and is shown to the workspace owner only.
"""
from __future__ import annotations

import re

import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from html import escape
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import views
from .errors import Forbidden, NotFound
from .insights import doing_stagnation, schedule_load, stagnation
from .storage import connect
from .task_service import DONE_SUMMARY_HISTORY_SEP, latest_done_summary
from .owner_ui import (
    FORM_CSS, FREQ_LABELS, PROJECT_STATE_LABELS, REMINDER_KIND_LABELS, WATCH_KIND_LABELS,
    adopt_soft_due_button, approval_buttons, calendar_event_form, cancel_reminder_button, commitment_buttons,
    defer_later_button, deliverable_review_form, demote_doing_button, dismiss_unknown_bulk_form, human_action_form, project_create_form,
    project_edit_form, reconcile_unknown_form, resolve_dep_button, restore_later_button, retract_source_button,
    rework_task_form, schedule_create_form, schedule_toggle_button, today_focus_button, watch_cancel_button,
    watch_create_form,
)
from .panel_base import PB_CSS, hub, url_for
from .task_service import SqliteTaskService

CSS = """
:root{--bg:var(--pb-bg);--card:var(--pb-panel);--ink:var(--pb-ink);--muted:var(--pb-muted);--line:var(--pb-line);--accent:var(--pb-accent);--warn:var(--pb-warn);--ok:var(--pb-ok);--soft:var(--pb-warn)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:var(--pb-fs)/1.55 var(--pb-font)}
main{max-width:1100px;margin:0 auto;padding:16px}h1{font-size:20px;margin:4px 0 2px}h2{font-size:15px;margin:0 0 8px;color:var(--muted);font-weight:600}
nav{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 12px;border-bottom:1px solid var(--line)}nav a{padding:6px 12px;border:0;border-bottom:2px solid transparent;color:var(--muted);text-decoration:none}
nav a.on{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
.sub{color:var(--muted);font-size:13px;margin-bottom:12px}.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(360px,1fr))}
section{background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r);padding:16px 18px}
section.proj-card{position:relative;padding:14px 16px 14px 20px;overflow:hidden;display:flex;flex-direction:column;gap:4px;background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r);height:100%}
section.proj-card:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--pb-line-strong)}
section.proj-card.active:before{background:var(--pb-accent)}
section.proj-card.done:before{background:var(--pb-ok)}
section.proj-card.unassigned,section.proj-card.span-full{grid-column:1 / -1}
section.proj-card h2{display:flex;align-items:center;gap:6px;font-size:16px;color:var(--ink);margin:0 0 2px}
.proj-grid{display:grid;gap:16px;grid-template-columns:repeat(2,minmax(0,1fr));align-items:stretch}
.proj-foot{margin-top:auto;display:flex;flex-direction:column;gap:2px}
.proj-list{display:flex;flex-direction:column;border-top:1px solid var(--pb-line);margin-top:6px}
.proj-item{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;padding:8px 2px;border-bottom:1px solid var(--pb-line);font-size:13.5px}
.proj-item:last-child{border-bottom:0}
.proj-item-t{min-width:0;line-height:1.45;overflow-wrap:anywhere}
.proj-item-t a{color:var(--pb-ink);text-decoration:none;border-bottom:1px solid transparent}
.proj-item-t a:hover{color:var(--pb-accent);border-bottom-color:var(--pb-accent)}
.proj-item-r{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.proj-item-r .wd-chip{margin-right:0;min-width:44px;text-align:center}
.proj-exec{font-size:12px;color:var(--pb-muted)}
.proj-fold{margin-top:6px;border-top:1px dashed var(--line);padding-top:6px}
.proj-fold summary{cursor:pointer;font-size:12px;color:var(--muted);user-select:none}
.proj-fold summary:hover{color:var(--ink)}
.proj-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin:0 0 12px}
.proj-bar a.btn{font-size:12px;padding:4px 10px;border-radius:var(--pb-r);border:1px solid var(--line);background:var(--card);color:var(--ink);text-decoration:none}
.proj-bar a.btn:hover{border-color:var(--accent);color:var(--accent)}
@media (max-width:860px){.proj-grid{grid-template-columns:1fr}}
@media (max-width:640px){.proj-item{grid-template-columns:1fr;gap:4px}.proj-item-r{flex-wrap:wrap}}
section.line{position:relative;padding:16px 18px 16px 20px;overflow:hidden}
section.line:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--pb-accent)}
.task-card{background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r-lg);padding:24px 28px;min-width:0;max-width:100%;overflow-wrap:anywhere}
.focus{display:grid;gap:8px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));margin-bottom:12px}
.slot{background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r-lg);padding:10px 12px}.slot b{display:block;font-size:12px;color:var(--accent);letter-spacing:.04em}
ul{list-style:none;margin:0;padding:0}li{padding:6px 0;border-top:1px solid var(--line)}li:first-child{border-top:0}
.meta{color:var(--muted);font-size:12px}a{color:inherit;text-decoration:none;border-bottom:1px solid transparent}a:hover{border-bottom-color:var(--pb-line-strong)}.warn{color:var(--warn)}.ok{color:var(--ok)}.empty{color:var(--muted);font-size:13px}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:3px;border:1px solid var(--line);background:var(--pb-surface-alt);margin-right:4px;color:var(--muted)}
.tag.official{color:var(--warn);border-color:var(--warn);background:var(--pb-warn-soft)}.tag.soft{color:var(--soft);border-color:var(--soft)}.tag.follow{color:var(--accent);border-color:var(--accent);background:var(--pb-accent-soft)}
.pills{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}.pills a{padding:4px 12px;border:1px solid var(--line);border-radius:4px;font-size:13px;background:var(--card);color:var(--muted)}.pills a.on{border-color:var(--accent);color:var(--accent);background:var(--pb-accent-soft);font-weight:500}
form.filters{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:18px;font-size:13px;color:var(--muted)}form.filters select,form.filters button{font:inherit;font-size:13px;padding:4px 9px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:4px}form.filters button{cursor:pointer}
.bar{height:6px;background:var(--pb-surface-alt);border-radius:3px;overflow:hidden;margin:8px 0 6px}.bar i{display:block;height:100%;background:var(--accent)}
table{width:100%;border-collapse:collapse;font-size:13.5px;margin-top:8px}td,th{padding:7px 6px;border-top:1px solid var(--line);text-align:left}th{color:var(--muted);font-weight:600;font-size:11.5px;letter-spacing:.04em}
.table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
table.proj-tbl th:not(:first-child),table.proj-tbl td:not(:first-child){white-space:nowrap}
table.dev-tbl th:not(:first-child),table.dev-tbl td:not(:first-child){white-space:nowrap}
table.dev-tbl td:first-child{min-width:170px}
.num{font-family:var(--pb-mono);font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.lines{display:grid;gap:12px}.line h2{display:flex;flex-wrap:wrap;gap:6px;align-items:baseline;color:var(--ink);font-size:16px;margin:0 0 2px}
.line .tag{font-weight:400}.line ol{list-style:none;margin:8px 0 0;padding:0 0 0 14px;border-left:2px solid var(--line)}
.line .day{position:relative;padding:2px 0 8px}.line .day:before{content:"";position:absolute;left:-20px;top:8px;width:10px;height:10px;border-radius:50%;background:var(--card);border:2px solid var(--accent)}
.line .day>b{font-size:13px;color:var(--accent)}.line .step{padding:3px 0 0;border:0}.line .step .when{color:var(--muted);font-variant-numeric:tabular-nums;margin-right:6px}
main.wide{max-width:1360px}
.rail{padding:0 0 8px;min-width:0;word-break:keep-all}
.rail h4{display:flex;justify-content:space-between;font-size:12px;font-weight:600;color:var(--muted);margin:14px 4px 4px}
.rail h4.bad{color:var(--pb-bad)}.rail h4 .n{font-family:var(--pb-mono);font-weight:400}
.rail details.grp{display:block;margin:6px 0}
.rail details.grp>summary{display:flex;align-items:center;gap:4px;cursor:pointer;list-style:none;font-size:12px;font-weight:600;color:var(--muted);margin:10px 2px 4px;padding:2px 0;letter-spacing:.02em}
.rail details.grp>summary::-webkit-details-marker{display:none}
.rail details.grp>summary::before{content:"▸";display:inline-block;transition:transform .15s;color:var(--muted)}
.rail details.grp[open]>summary::before{transform:rotate(90deg)}
.rail details.grp>summary.bad{color:var(--pb-bad)}
.rail details.grp>summary .n{margin-left:auto;font-family:var(--pb-mono);font-weight:400;font-size:11px}
.rail details.grp .scroll{overflow:visible}
.rail details.fold-list summary{cursor:pointer;font-size:12px;color:var(--muted);margin:10px 2px 4px}
.rail a.it{display:block;padding:6px 8px 6px 10px;border:0;border-left:2px solid transparent;border-radius:0 4px 4px 0;color:inherit;margin:1px 0}
.rail a.it:hover{background:var(--pb-hover)}
.rail a.it .t{display:block;font-size:13px;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rail a.it .m{display:block;font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:1px}
.rail a.it.w .m{color:var(--warn)}.rail a.it.b .m{color:var(--pb-bad)}
.rail a.it.sel{background:var(--pb-accent-soft);border-left-color:var(--accent)}
.rail .none{font-size:12px;color:var(--muted);padding:2px 8px}
.rail details.done summary{cursor:pointer;font-size:12px;color:var(--muted);margin:12px 2px 4px}
.rail details.done a.it .t{color:var(--muted);text-decoration:line-through;text-decoration-color:var(--line)}
.quick{padding:10px;margin-bottom:10px;border:1px solid var(--line);border-radius:var(--pb-r);background:var(--card)}
.quick form{display:flex;flex-wrap:wrap;gap:6px;margin:0}
.quick input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]),.quick select,.quick textarea,.quick button{font:inherit;font-size:13px;height:32px;padding:0 8px;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:var(--pb-r)}
.quick textarea{height:auto;min-height:52px;padding:6px 8px;flex:1 1 100%;width:100%;resize:vertical}
.quick input[name=title],.quick input[name=holder],.quick select{flex:1 1 100%;width:100%;min-width:0}
.quick button.primary{background:var(--accent);border-color:var(--accent);color:var(--pb-accent-ink);font-weight:600;cursor:pointer}
.quick details{flex:1 1 100%;font-size:12px;color:var(--muted)}.quick details summary{cursor:pointer;padding:2px 0}
.quick details .more{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}.quick details .more>*{flex:1 1 140px}
.quick label{display:flex;flex-direction:column;gap:2px}
.rail-filter{padding:0 0 10px;margin-bottom:6px;border-bottom:1px solid var(--line);display:flex;gap:5px;flex-wrap:wrap;align-items:center}
.rail-filter input,.rail-filter select,.rail-filter button{font:inherit;font-size:12px;height:28px;padding:0 7px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:var(--pb-r)}
.rail-filter input[type=search]{flex:1 1 100%;min-width:0}
.rail-filter select{flex:1 1 0;min-width:0}
.rail-filter a{font-size:12px;color:var(--muted)}
.pane{padding:22px 28px;border:0;border-radius:0;min-width:0}
.pane .head,.task-card .head{display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px 16px;align-items:flex-start;margin-bottom:12px}
.pane .head>div,.task-card .head>div{min-width:0;max-width:100%}
.pane h2,.task-card .head h2{font-size:22px;color:var(--ink);margin:0 0 6px;font-weight:600}
.pane .who,.task-card .who{display:flex;flex-wrap:wrap;gap:4px 18px;font-size:13px;color:var(--muted)}.pane .who b,.task-card .who b{color:var(--ink);font-weight:600}
.chips{display:flex;gap:6px}
.chip{display:inline-block;font-size:12px;line-height:20px;padding:0 7px;border-radius:4px;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.chip.do{color:var(--accent);border-color:var(--accent)}.chip.warn{color:var(--warn);border-color:var(--warn)}
.chip.ok{color:var(--ok);border-color:var(--ok)}.chip.bad{color:var(--pb-bad);border-color:var(--pb-bad)}
.rail .chip{font-size:11px;line-height:16px;padding:0 4px;margin-right:2px}
.waitbox{display:flex;gap:14px;align-items:center;border:1px solid var(--warn);border-radius:var(--pb-r-lg);padding:12px 14px;margin:4px 0 18px}
.waitbox .big{font:600 22px var(--pb-mono);color:var(--warn);white-space:nowrap}
dl.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px 24px;margin:0 0 18px}
dl.facts dt{font-size:12px;color:var(--muted)}dl.facts dd{margin:0}
.sub-h{font-size:13px;color:var(--muted);font-weight:600;margin:20px 0 8px}
ol.thread{list-style:none;margin:0;padding:0 0 0 22px;position:relative}
ol.thread:before{content:"";position:absolute;left:6px;top:6px;bottom:6px;width:2px;background:var(--line)}
ol.thread li.ev{position:relative;padding:0 0 14px;border:0}
ol.thread li.ev:before{content:"";position:absolute;left:-21px;top:5px;width:10px;height:10px;border-radius:50%;background:var(--card);border:2px solid var(--accent)}
ol.thread li.ev.w:before{border-color:var(--warn)}ol.thread li.ev.ok:before{border-color:var(--ok)}
ol.thread li.ev.now:before{background:var(--warn);border-color:var(--warn)}
ol.thread .when{font:12px var(--pb-mono);color:var(--muted)}ol.thread .what{font-weight:500}
.pre{white-space:pre-wrap;word-break:break-word;margin:0}
.pcard{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:7px 10px;margin:5px 0;font-size:13px;white-space:pre-wrap;word-break:break-word;line-height:1.5}
.digest{display:grid;grid-template-columns:4.5em 1fr;gap:2px 10px;margin:6px 0 4px;font-size:14px}.digest dt{color:var(--muted);font-size:12px;line-height:1.7}.digest dd{margin:0;line-height:1.6;overflow-wrap:anywhere}.digest-head{margin:10px 0 0;font-size:13px}.muted{color:var(--muted)}.story{margin:6px 0;font-size:14px;line-height:1.6;color:var(--ink)}.tl-topic{margin:4px 0 0;font-size:12px;color:var(--muted)}.tl-sum{margin:4px 0 2px;padding-left:10px;border-left:2px solid var(--accent);font-size:13px;color:var(--ink)}
.fold-list summary{cursor:pointer;font-size:12px;color:var(--muted);margin:6px 0}
a.wd-stat{display:block;color:inherit;text-decoration:none;cursor:pointer;transition:border-color .12s,background .12s}
a.wd-stat:hover{border-color:var(--pb-accent);background:var(--pb-hover)}
.dlv-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
details.dlv-more{display:inline-block;margin:0}
details.dlv-more[open]{display:block;width:100%}
details.dlv-more>summary{cursor:pointer;font-size:12px;color:var(--muted);padding:4px 6px;border:1px solid var(--line);border-radius:var(--pb-r);list-style:none}
details.dlv-more>summary::-webkit-details-marker{display:none}
details.dlv-more[open]>summary{color:var(--ink);border-color:var(--pb-accent)}
.dlv-more-body{display:flex;flex-direction:column;gap:8px;width:100%;margin-top:6px;padding:8px 10px;background:var(--pb-surface-alt);border:1px solid var(--line);border-radius:var(--pb-r);box-sizing:border-box}
.dlv-more-body .inline-act{display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:6px 8px;background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r);margin:0}
.brief-field{display:grid;grid-template-columns:5.5em minmax(0,1fr);gap:8px;align-items:center;font-size:12.5px}
.brief-field span{color:var(--pb-muted);font-weight:600;white-space:nowrap}
.brief-field input{width:100%;box-sizing:border-box}
.muted-btn{font-size:12px;color:var(--muted)}
a.detail-link{display:inline-flex;align-items:center;font-size:12.5px;padding:4px 10px;border:1px solid var(--line);border-radius:var(--pb-r);color:var(--muted);text-decoration:none;white-space:nowrap}
a.detail-link:hover{color:var(--pb-accent);border-color:var(--pb-accent)}
.boss-brief{margin:6px 0 2px;padding:8px 11px;background:var(--pb-bg);border:1px solid var(--pb-line);border-radius:var(--pb-r);font-size:13px;line-height:1.55;color:var(--pb-ink);display:flex;flex-direction:column;gap:3px}
.boss-brief .bb-line{display:grid;grid-template-columns:5.5em minmax(0,1fr);gap:8px;align-items:baseline}
.boss-brief .bb-k{font-size:12px;color:var(--pb-muted);font-weight:600;white-space:nowrap}
.boss-brief .bb-v{overflow-wrap:anywhere}
.boss-brief .bb-res .bb-k{color:var(--pb-accent)}
.boss-brief .bb-warn .bb-k{color:var(--pb-warn)}
.boss-brief .bb-ok .bb-k{color:var(--pb-ok)}
.bulk-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 10px;padding:8px 11px;background:var(--pb-surface-alt);border:1px solid var(--pb-line);border-radius:var(--pb-r);font-size:12.5px}
.bulk-bar label{display:inline-flex;align-items:center;gap:5px;cursor:pointer;font-weight:600;color:var(--pb-ink)}
.bulk-bar button.primary,.triage-card button.primary{background:var(--accent);color:var(--pb-accent-ink);border-color:var(--accent);font-weight:600;cursor:pointer}
.triage-card{margin:0 0 12px;padding:10px 12px;background:var(--pb-panel);border:1px solid var(--pb-accent);border-left:3px solid var(--pb-accent);border-radius:var(--pb-r);font-size:13px}
.triage-card .tr-item{display:flex;align-items:flex-start;gap:7px;padding:5px 0;border-top:1px solid var(--pb-line)}
.triage-card .tr-item:first-of-type{border-top:0;margin-top:6px}
.dlv-chk{margin-right:6px;vertical-align:middle;cursor:pointer}
.review-bar{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:10px 0}
.dlv-card{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin:6px 0}
.cmd-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:14px}
.stat-card{background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r-lg);padding:10px 14px}
.stat-card .k{font-size:12px;color:var(--muted)}.stat-card .v{font:600 22px var(--pb-mono);margin-top:2px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;vertical-align:middle;background:var(--muted)}
.dot.on,.dot.fresh{background:var(--ok)}
.dot.fresh{box-shadow:0 0 0 3px var(--pb-ok-soft)}
.dot.delayed{background:var(--pb-warn)}
.dot.busy{background:var(--accent)}
.dot.off{background:var(--muted);opacity:.5}
.repo-pills{display:flex;flex-wrap:wrap;gap:5px;margin:6px 0}
.repo-pill{display:inline-block;font:12px var(--pb-mono);padding:2px 8px;border-radius:10px;background:var(--bg);border:1px solid var(--line);color:var(--ink)}
.repo-pill.dirty{border-color:var(--warn)}
.card .row{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.card .row form{margin:0;display:inline-flex}
.card button{font:inherit;font-size:13px;padding:4px 10px;min-height:30px;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:6px;cursor:pointer}
.card button.primary{background:var(--accent);color:var(--pb-accent-ink);border-color:var(--accent)}
.card button.danger{color:var(--warn);border-color:var(--warn)}
.card .device-form{display:flex;flex-direction:column;gap:10px;margin-top:8px}
.card .device-form label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--muted)}
.card .device-form input[type=text],.card .device-form input:not([type]),.card .device-form textarea{font:inherit;font-size:14px;padding:6px 8px;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:6px;width:100%}
.card .device-form #device-clients{display:flex;flex-wrap:wrap;gap:10px}
.card .device-form #device-clients label{flex-direction:row;align-items:center;color:var(--ink)}
.card .device-form details label{flex-direction:row;align-items:center;color:var(--ink);margin-top:4px}
.card .device-form button{align-self:flex-start}
.slots{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:16px}
.slots .slot{display:block;border:1px solid var(--line);border-radius:var(--pb-r);padding:8px 10px;color:inherit}
.slots .slot b{display:block;font-size:12px;color:var(--accent)}.slots .slot.none{color:var(--muted)}
.quiet{font-size:13px;color:var(--muted);border:1px dashed var(--line);border-radius:var(--pb-r);padding:10px 12px}
section.alert{border-color:var(--warn);margin-bottom:10px}section.alert h3{font-size:14px;color:var(--warn);margin:0 0 6px}
.pane section.owner h2{font-size:13px;color:var(--muted)}
.pane details.edit summary{cursor:pointer;font-size:13px;color:var(--muted);margin:10px 0 4px}
.pane section.owner{margin-top:22px;border-top:1px solid var(--line);border-radius:0;border-left:0;border-right:0;border-bottom:0;padding:16px 0 0}
.tl-day-head{display:flex;align-items:baseline;gap:10px;padding:12px 0 6px;margin-top:8px;border-bottom:1px solid var(--pb-line)}
.tl-day-head:first-child{margin-top:0}
.tl-day-head .tl-date{font:600 15px/1.2 var(--pb-num);color:var(--pb-ink)}
.tl-day-head .tl-dow{font-size:12px;color:var(--pb-muted)}
.tl-day-head .tl-cnt{margin-left:auto;font:11px/1 var(--pb-mono);color:var(--pb-muted)}
.tl-feed{display:flex;flex-direction:column;gap:6px;margin:8px 0 12px}
.tl-item{display:grid;grid-template-columns:46px minmax(0,1fr);gap:10px;align-items:start;
  padding:9px 12px 9px 14px;background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r);position:relative}
.tl-item:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--pb-line-strong);border-radius:var(--pb-r) 0 0 var(--pb-r)}
.tl-item.ok:before{background:var(--pb-ok)}
.tl-item.do:before{background:var(--pb-accent)}
.tl-item.warn:before{background:var(--pb-warn)}
.tl-item.bad:before{background:var(--pb-mark)}
.tl-time{font:500 11.5px/1.5 var(--pb-mono);color:var(--pb-muted);font-variant-numeric:tabular-nums}
.tl-main{min-width:0}
.tl-head{font-size:13.5px;line-height:1.4;color:var(--pb-ink);font-weight:500;overflow-wrap:anywhere}
.tl-head a{color:inherit;text-decoration:none}
.tl-head a:hover{color:var(--pb-accent)}
.tl-note{font-size:12.5px;color:var(--pb-ink-2);margin-top:3px;line-height:1.45;overflow-wrap:anywhere}
.tl-sub{font:11.5px/1.4 var(--pb-mono);color:var(--pb-muted);margin-top:3px}
.tl-noise{margin:2px 0 10px}
.tl-noise summary{cursor:pointer;font-size:12px;color:var(--pb-muted);padding:4px 2px}
.tl-task-fold{margin-top:6px;padding-top:5px;border-top:1px dashed var(--pb-line)}
.tl-task-fold>summary{cursor:pointer;font-size:12px;color:var(--pb-accent);user-select:none;padding:2px 0}
.tl-task-fold>summary:hover{text-decoration:underline}
.tl-task-fold .tl-sub-list{display:flex;flex-direction:column;gap:4px;margin-top:6px;padding-left:8px;border-left:2px solid var(--pb-line)}
.tl-sub-row{font-size:12px;line-height:1.45;color:var(--pb-ink-2);padding:2px 0}
.tl-sub-row .t{font:500 11px/1 var(--pb-mono);color:var(--pb-muted);margin-right:6px;font-variant-numeric:tabular-nums}
.tl-day-more{margin:4px 0 10px}
.tl-day-more>summary{cursor:pointer;font-size:12.5px;color:var(--pb-accent);padding:6px 10px;background:var(--pb-panel);border:1px dashed var(--pb-line-strong);border-radius:var(--pb-r);user-select:none}
.tl-day-fold{margin-top:8px}
.tl-day-fold>summary.tl-day-head{cursor:pointer;list-style:none;user-select:none;padding:10px 12px;background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r)}
.tl-day-fold>summary.tl-day-head::-webkit-details-marker{display:none}
.tl-day-fold>summary.tl-day-head::before{content:"▸";color:var(--pb-muted);margin-right:2px;transition:transform .12s}
.tl-day-fold[open]>summary.tl-day-head::before{content:"▾"}
.line-fold{margin:0}
.line-fold>summary{cursor:pointer;list-style:none;user-select:none;display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 8px}
.line-fold>summary::-webkit-details-marker{display:none}
.line-fold>summary::before{content:"▸";color:var(--pb-muted);font-size:13px;margin-right:2px}
.line-fold[open]>summary::before{content:"▾"}
.line-fold>summary h2{display:inline-flex;margin:0}
.line-fold .line-meta{font-size:12px;color:var(--pb-muted);margin:4px 0 6px}
.tl-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
/* Unified interaction primitives across all views (buttons, disclosures, SVG charts) */
button,a.btn{transition:border-color .12s,background .12s,color .12s}
button:focus-visible,a:focus-visible,select:focus-visible,input:focus-visible,textarea:focus-visible{outline:2px solid var(--pb-accent);outline-offset:1px}
details.fold-list>summary,details.proj-fold>summary,details.owner>summary,details.edit>summary,details.ag-fold>summary{
  cursor:pointer;list-style:none;user-select:none;display:inline-flex;align-items:center;gap:5px;
  font-size:12.5px;color:var(--pb-accent);padding:3px 2px;border-radius:3px}
details.fold-list>summary::-webkit-details-marker,details.proj-fold>summary::-webkit-details-marker,
details.owner>summary::-webkit-details-marker,details.edit>summary::-webkit-details-marker,
details.ag-fold>summary::-webkit-details-marker{display:none}
details.fold-list>summary::before,details.proj-fold>summary::before,details.owner>summary::before,
details.edit>summary::before,details.ag-fold>summary::before{content:"▸";font-size:11px;color:var(--pb-muted)}
details.fold-list[open]>summary::before,details.proj-fold[open]>summary::before,details.owner[open]>summary::before,
details.edit[open]>summary::before,details.ag-fold[open]>summary::before{content:"▾"}
details.fold-list>summary:hover,details.proj-fold>summary:hover,details.ag-fold>summary:hover{text-decoration:underline}
.viz-grid{display:grid;grid-template-columns:1.35fr 1fr;gap:14px;margin:0 0 18px}
@media (max-width:860px){.viz-grid{grid-template-columns:1fr}}
.viz-card{background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r);padding:16px 18px;min-width:0}
.viz-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap}
.viz-head h2{margin:0;font-size:15px;color:var(--pb-ink);font-weight:600}
.viz-sub{font:11.5px/1.2 var(--pb-mono);color:var(--pb-muted)}
.viz-legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:var(--pb-muted);margin-top:8px}
.viz-legend span{display:inline-flex;align-items:center;gap:5px}
.viz-legend i{display:inline-block;width:9px;height:9px;border-radius:2px}
.viz-svg{display:block;width:100%;height:auto;overflow:visible}
.viz-donut-wrap{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.viz-donut-meta{flex:1;min-width:140px;display:flex;flex-direction:column;gap:6px}
.viz-stat-row{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12.5px}
.viz-stat-row .k{display:inline-flex;align-items:center;gap:6px;color:var(--pb-ink-2)}
.viz-stat-row .k i{display:inline-block;width:8px;height:8px;border-radius:50%}
.viz-stat-row .v{font:500 12.5px/1 var(--pb-mono);color:var(--pb-ink);font-variant-numeric:tabular-nums}
.viz-hbar-list{display:flex;flex-direction:column;gap:7px;margin-top:12px;padding-top:12px;border-top:1px solid var(--pb-line)}
.viz-hbar-row{display:grid;grid-template-columns:88px minmax(0,1fr) 40px;gap:8px;align-items:center;font-size:12px}
.viz-hbar-row .lbl{color:var(--pb-ink-2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.viz-hbar-row .track{height:7px;background:var(--pb-surface-alt);border-radius:4px;overflow:hidden}
.viz-hbar-row .track b{display:block;height:100%;border-radius:4px}
.viz-hbar-row .val{font:500 11.5px/1 var(--pb-mono);color:var(--pb-muted);text-align:right;font-variant-numeric:tabular-nums}
.ag-rate{display:inline-flex;align-items:center;gap:6px;font:500 12px/1 var(--pb-mono);font-variant-numeric:tabular-nums}
.ag-rate-bar{display:inline-block;width:54px;height:6px;background:var(--pb-surface-alt);border-radius:3px;overflow:hidden;vertical-align:middle}
.ag-rate-bar i{display:block;height:100%;background:var(--pb-ok)}
.ag-rate-bar.warn i{background:var(--pb-warn)}
.ag-rate-bar.bad i{background:var(--pb-bad)}
.ag-spark{display:inline-block;vertical-align:middle}
.ag-err-list{display:flex;flex-direction:column;gap:8px;margin-top:8px}
.ag-err-item{padding:10px 12px 10px 14px;background:var(--pb-bg);border:1px solid var(--pb-line);border-left:3px solid var(--pb-bad);border-radius:var(--pb-r)}
.ag-err-item.warn{border-left-color:var(--pb-warn)}
.ag-err-top{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;font-size:13px}
.ag-err-top a{font-weight:500;color:var(--pb-ink)}
.ag-err-top .when{margin-left:auto;font:11.5px/1 var(--pb-mono);color:var(--pb-muted)}
.ag-err-msg{font-size:12.5px;color:var(--pb-ink-2);margin-top:4px;line-height:1.45;overflow-wrap:anywhere}
.ag-sec{margin-bottom:14px}
.fleet-strip{display:grid;
  grid-template-columns:repeat(auto-fit,minmax(235px,1fr));gap:10px;margin:0 0 14px}
.fleet-host{background:var(--pb-panel);border:1px solid var(--pb-line);
  border-left:3px solid var(--pb-line-strong);border-radius:var(--pb-r);
  padding:11px 13px;display:flex;flex-direction:column;gap:6px;min-width:0}
.fleet-host.fresh{border-left-color:var(--pb-ok)}
.fleet-host.delayed{border-left-color:var(--pb-warn)}
.fleet-host.offline{opacity:.82}
.fleet-host-top{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:13.5px;font-weight:600;color:var(--pb-ink)}
.fleet-host-meta{display:flex;flex-wrap:wrap;gap:6px 10px;
  font:11.5px/1.35 var(--pb-mono);color:var(--pb-muted)}
.fleet-host-agents{display:flex;flex-wrap:wrap;gap:5px}
.live-board{display:flex;flex-direction:column;gap:10px;margin-top:8px}
.run-card{background:var(--pb-bg);border:1px solid var(--pb-line);
  border-left:3.5px solid var(--pb-accent);border-radius:var(--pb-r);
  padding:11px 14px;display:flex;flex-direction:column;gap:7px}
.run-card.state-working{border-left-color:var(--pb-accent)}
.run-card.state-subproc{border-left-color:var(--pb-ok)}
.run-card.state-waiting_human,.run-card.state-wrap_up{border-left-color:var(--pb-warn)}
.run-card.state-stalled{border-left-color:var(--pb-bad)}
.run-head{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px}
.run-title{font-size:14px;font-weight:600;color:var(--pb-ink);text-decoration:none}
.run-title:hover{color:var(--pb-accent)}
.run-meta{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;
  font:11.5px/1.35 var(--pb-mono);color:var(--pb-muted)}
.run-ctx{display:inline-flex;align-items:center;gap:5px}
.run-ctx-bar{display:inline-block;width:62px;height:6px;background:var(--pb-surface-alt);border-radius:3px;overflow:hidden;vertical-align:middle}
.run-ctx-bar i{display:block;height:100%;background:var(--pb-accent)}
.run-ctx-bar.warn i{background:var(--pb-warn)}
.run-ctx-bar.bad i{background:var(--pb-bad)}
.run-focus{font-size:12.5px;color:var(--pb-ink-2);line-height:1.45;overflow-wrap:anywhere}
.run-tail{margin:6px 0 0;padding:8px 10px;background:var(--pb-panel);
  border:1px solid var(--pb-line);border-radius:6px;font:11.5px/1.45 var(--pb-mono);
  color:var(--pb-ink-2);white-space:pre-wrap;overflow-x:auto;max-height:220px;overflow-y:auto}
.run-actions{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-left:auto}
.run-actions form{margin:0;display:inline-flex}
.run-actions button{font:inherit;font-size:12px;padding:3px 9px;min-height:26px;
  background:var(--pb-panel);color:var(--pb-ink);border:1px solid var(--pb-line);
  border-radius:6px;cursor:pointer}
.run-actions button.danger{color:var(--pb-bad);border-color:var(--pb-bad)}
.live-toolbar{display:flex;align-items:center;gap:8px;
  font:11.5px/1 var(--pb-mono);color:var(--pb-muted)}
.live-toolbar button{font:11.5px/1 var(--pb-mono);padding:3px 8px;min-height:24px;
  border-radius:4px;border:1px solid var(--pb-line);background:var(--pb-bg);
  color:var(--pb-ink-2);cursor:pointer}
.cal-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px;grid-template-rows:auto;grid-auto-rows:118px}
.cal-head{font-size:12px;color:var(--muted);font-weight:600;padding:4px 6px;text-align:center;min-height:0}
.cal-cell{position:relative;background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r);padding:6px 7px;height:100%;min-height:0;min-width:0;font-size:12px;display:flex;flex-direction:column;gap:4px;overflow:visible;transition:border-color .12s}
.cal-cell:has(.cal-day-fold[open]){z-index:35}
.cal-cell.today{border-color:var(--accent);background:var(--pb-accent-soft);box-shadow:inset 0 2px 0 var(--accent)}
.cal-cell.selected{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.cal-cell.today.selected{background:var(--pb-accent-soft);box-shadow:inset 0 2px 0 var(--accent),0 0 0 1px var(--accent)}
.cal-cell .d{display:flex;justify-content:space-between;align-items:center;gap:4px;font-weight:600;font-size:12.5px;line-height:1.25;flex:0 0 auto;margin-bottom:0}
.cal-cell .d a{border-bottom:0;color:var(--ink);display:inline-flex;align-items:center;gap:4px}
.cal-cell .d a:hover{color:var(--accent)}
.cal-ev-list{display:flex;flex-direction:column;gap:3px;margin:0;padding:0;list-style:none;flex:1;min-height:0}
.cal-ev{display:block;padding:4px 6px;border-radius:4px;background:var(--pb-surface-alt);border-left:2.5px solid var(--pb-accent);text-decoration:none;color:var(--pb-ink);font-size:11.5px;line-height:1.35;overflow:hidden;transition:background .12s}
.cal-ev:hover{background:var(--pb-hover)}
.cal-ev.official{border-left-color:var(--pb-mark);background:var(--pb-mark-soft)}
.cal-ev.soft{border-left-color:var(--pb-warn);background:var(--pb-warn-soft)}
.cal-ev.follow{border-left-color:var(--pb-ok);background:var(--pb-ok-soft)}
.cal-ev.sched{border-left-color:var(--pb-accent);background:var(--pb-accent-soft)}
.cal-ev.done{border-left-color:var(--pb-ok);background:var(--pb-ok-soft);opacity:.82}
.cal-ev.done .cal-ev-t{text-decoration:line-through;color:var(--pb-muted)}
.cal-ev-meta{display:flex;align-items:center;justify-content:space-between;gap:4px;font:10px/1.2 var(--pb-mono);color:var(--pb-muted);margin-bottom:2px}
.cal-ev.done .cal-ev-meta>span:first-child{color:var(--pb-ok);font-weight:600}
.cal-ev-t{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word;font-weight:500}
.cal-ev.compact{display:flex;align-items:center;gap:4px;padding:3px 6px;line-height:1.25}
.cal-ev.compact .cal-ev-t{display:block;-webkit-line-clamp:unset;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0;font-size:11px}
.cal-ev.compact .cal-ev-tm{flex:0 0 auto;font:10px/1 var(--pb-mono);color:var(--pb-muted)}
.cal-ev.compact .cal-ev-ok{flex:0 0 auto;color:var(--pb-ok);font-weight:700;font-size:10.5px}
.cal-done-link{text-decoration:line-through;color:var(--pb-muted)!important}
.cal-day-fold{margin-top:auto;position:relative;flex:0 0 auto}
.cal-day-fold>summary{cursor:pointer;list-style:none;user-select:none;display:flex;align-items:center;gap:4px;width:100%;font-size:11px;line-height:1.2;font-weight:500;color:var(--pb-accent);padding:3px 6px;border-radius:3px;background:var(--pb-accent-soft);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;outline:none}
.cal-day-fold>summary:focus-visible{outline:2px solid var(--pb-accent);outline-offset:1px}
.cal-day-fold>summary::-webkit-details-marker{display:none}
.cal-day-fold>summary::before{content:"▸";font-size:10px;flex:0 0 auto}
.cal-day-fold[open]>summary::before{content:"▾"}
.cal-day-fold>summary:hover{filter:brightness(.96)}
.cal-pop{position:absolute;left:0;top:calc(100% + 4px);z-index:40;width:320px;max-width:min(360px,85vw);max-height:340px;overflow-y:auto;background:var(--pb-panel);border:1px solid var(--pb-line-strong);border-radius:var(--pb-r-lg);box-shadow:0 10px 28px rgba(0,0,0,.14);padding:10px 12px}
.cal-cell.edge-r .cal-pop{left:auto;right:0}
.cal-pop-head{display:flex;align-items:center;justify-content:space-between;gap:8px;padding-bottom:7px;margin-bottom:7px;border-bottom:1px solid var(--pb-line);font-size:12px;font-weight:600;color:var(--pb-ink)}
.cal-pop-head a{font-weight:400;font-size:11.5px;color:var(--pb-accent);text-decoration:none;white-space:nowrap}
.cal-pop-head a:hover{text-decoration:underline}
.cal-pop-list{display:flex;flex-direction:column;gap:6px}
.cal-pop-item{display:block;padding:6px 8px;border-radius:4px;background:var(--pb-surface-alt);border-left:3px solid var(--pb-accent);text-decoration:none;color:var(--pb-ink);font-size:12.5px;line-height:1.45}
.cal-pop-item:hover{background:var(--pb-hover)}
.cal-pop-item.official{border-left-color:var(--pb-mark);background:var(--pb-mark-soft)}
.cal-pop-item.soft{border-left-color:var(--pb-warn);background:var(--pb-warn-soft)}
.cal-pop-item.follow{border-left-color:var(--pb-ok);background:var(--pb-ok-soft)}
.cal-pop-item.sched{border-left-color:var(--pb-accent);background:var(--pb-accent-soft)}
.cal-pop-item.done{border-left-color:var(--pb-ok);background:var(--pb-ok-soft);opacity:.85}
.cal-pop-item.done .cal-pop-t{text-decoration:line-through;color:var(--pb-muted)}
.cal-pop-meta{display:flex;align-items:center;flex-wrap:wrap;gap:5px;font:11px/1.2 var(--pb-mono);color:var(--pb-muted);margin-bottom:3px}
.cal-pop-t{font-weight:500;overflow-wrap:anywhere}
.cal-pad{border:1px dashed var(--line);border-radius:var(--pb-r);height:100%;min-height:0;opacity:.38}
.cal-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin:0 0 10px}
.cal-nav{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.cal-nav a.btn,.cal-nav button{font:inherit;font-size:12px;padding:4px 10px;border-radius:var(--pb-r);border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer;text-decoration:none}
.cal-nav a.btn:hover,.cal-nav button:hover{border-color:var(--accent);color:var(--accent)}
.cal-nav input[type=month],.cal-nav input[type=date]{font:inherit;font-size:12px;padding:3px 8px;border:1px solid var(--line);border-radius:var(--pb-r);background:var(--card);color:var(--ink)}
.cal-nav .cal-title{font-weight:700;font-size:15px;padding:0 4px}
.cal-actions{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:8px;margin:8px 0 12px}
.cal-actions details.edit{background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r);padding:7px 12px}
.cal-actions details.edit summary{cursor:pointer;font-weight:600;font-size:12.5px;color:var(--ink)}
.cal-actions details.edit form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px}
.cal-actions details.edit input,.cal-actions details.edit select{font:inherit;font-size:12px;padding:5px 8px;border:1px solid var(--line);border-radius:var(--pb-r);background:var(--bg);color:var(--ink)}
.cal-actions details.edit button{font:inherit;font-size:12px;padding:5px 12px;border-radius:var(--pb-r);border:1px solid var(--accent);background:var(--accent);color:#fff;cursor:pointer}
.tag.sched,.wd-chip.sched{color:var(--accent);border-color:var(--accent);background:var(--pb-surface-alt)}
.wd-r{display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
@media (max-width:720px){.cal-grid{grid-template-columns:1fr;grid-auto-rows:auto}.cal-cell{height:auto;min-height:84px}.cal-head,.cal-pad{display:none}.cal-pop{position:static;width:auto;max-width:none;max-height:none;box-shadow:none;margin-top:6px}}
@media (max-width:1000px){.rail{border-right:0;max-height:none;word-break:normal}.pane{padding:16px}.slots{grid-template-columns:1fr}main{padding:12px}}
@media (max-width:640px){.task-card{padding:14px}.task-card section.alert{padding:12px}.task-card .chip{white-space:normal;max-width:100%}.task-card .owner input[type=text],.task-card .owner select,.task-card form.inline-act input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]){flex:1 1 100%;max-width:100%}}
"""

NAV = (("work", "/", "工作台"), ("calendar", "/calendar", "日历"), ("timeline", "/timeline", "时间线"),
       ("projects", "/projects", "项目池"), ("schedules", "/schedules", "周期与监控"), ("life", "/life", "生活"))

KIND_LABELS = {
    "created": "创建", "patched": "修改", "delayed": "延期", "state_changed": "状态", "progress": "进展",
    "focus_set": "放入焦点", "focus_cleared": "移出焦点", "dependency_added": "开始等待", "dependency_resolved": "等待解除",
    "reminder_set": "设提醒", "reminder_cancelled": "取消提醒", "source_linked": "关联消息", "source_edited": "原消息被编辑",
    "source_retracted": "原消息已撤回", "human_action_requested": "请人处理", "human_action_responded": "人已回复",
    "responsibility_changed": "委托变化", "executor_accepted": "已接单", "official_due_set": "官方截止", "commitment_recorded": "记下承诺",
    "commitment_updated": "承诺变化", "deliverable_registered": "登记交付物", "deliverable_submitted": "交付",
    "deliverable_acknowledged": "对方已收到", "deliverable_accepted": "交付已验收", "deliverable_rejected": "交付被退回",
    "deliverable_review_required": "交付需修改", "checkpoint_saved": "工作书签", "watch_added": "外部监控",
    "watch_cancelled": "取消监控", "external_change": "外部变化", "requester_note": "请求方备注", "handoff": "交接",
    "approval_requested": "申请审批", "approval_decided": "审批结论", "rework_requested": "退回返工",
    "event_redacted": "记录删除", "event_revised": "记录编辑", "approved_ops_applied": "执行已批准的修改",
    "deliverable_review_requested": "派发审核", "deliverable_reviewed": "Agent 审核",
    "deliverable_review_escalated": "审核超限升级",
    "auto_continue_scheduled": "自动续棒", "loop_halted": "自 Loop 熔断", "loop_fallback_switched": "切换备选执行器",
    "step_verified": "子步骤合规通过", "dependency_auto_unlocked": "依赖自动解锁",
    "deliverable_brief_updated": "更新简报", "deliverable_superseded": "已覆盖归档",
    "executor_unavailable_fallback": "自动切流", "executor_run_failed": "执行异常",
    "executor_resumed": "交互接手",
    "session_promoted": "会话升格建单", "session_attached": "挂靠已有业务单",
    "subtask_linked": "关联子单", "linked_to_parent": "归入主线任务",
    "task_merged": "合流归档", "task_merged_in": "合入重复单",
    "interactive_confirmed_close": "现场确认直记结单", "interactive_close_reopened": "撤销现场结单重开",
}

STEP_KIND_BADGES = {
    "deliverable": ("最终交付任务", "do"),
    "internal_step": ("内部子步骤", ""),
}


def _step_kind_badge(step_kind: str | None, chip_cls: str = "chip") -> str:
    sk = (step_kind or "deliverable").strip().lower()
    if sk not in STEP_KIND_BADGES:
        return ""
    lbl, cls = STEP_KIND_BADGES[sk]
    return f"<span class='{chip_cls}{' ' + cls if cls else ''}'>{escape(lbl)}</span>"

REVIEW_STATUS_BADGES = {
    "in_review": ("Agent 审核中", "do"),
    "passed": ("Agent 审核通过", "ok"),
    "conditional": ("Agent 有条件通过", "warn"),
    "failed": ("Agent 审核退回", "bad"),
}


def _review_badge(d: dict, chip_cls: str = "wd-chip") -> str:
    st = d.get("review_status") or "none"
    if st not in REVIEW_STATUS_BADGES:
        return ""
    lbl, cls = REVIEW_STATUS_BADGES[st]
    return f" <span class='{chip_cls} {cls}'>{escape(lbl)}</span>"


def _extract_live_url(artifact_ref: str) -> str:
    m = re.search(r"https?://[^\s|）)\"']+", str(artifact_ref or ""))
    return m.group(0).rstrip(".,;)") if m else ""


def _resolve_boss_brief(d: dict) -> dict[str, str]:
    """Read explicit structured 4-item boss brief without regex scraping or chopping.

    Priority 1: Auto-Reviewer's `boss_why / boss_what / boss_blocker / boss_verify` on `latest_review`.
    Priority 2: Deliverable's explicit `boss_why / boss_what / boss_blocker / boss_verify`
                (plus backward-compatible `boss_summary` -> what, `verify_hint` -> verify).
    """
    rev = d.get("latest_review") or {}
    return {
        "why": (rev.get("boss_why") or d.get("boss_why") or "").strip(),
        "what": (rev.get("boss_what") or d.get("boss_what") or d.get("boss_summary") or "").strip(),
        "blocker": (rev.get("boss_blocker") or d.get("boss_blocker") or "").strip(),
        "verify": (rev.get("boss_verify") or d.get("boss_verify") or d.get("verify_hint") or "").strip(),
    }


def _render_boss_deliverable_brief(d: dict, display_title: str) -> str:
    """Render the clean 4-item boss brief: 为什么做 / 做了什么 / 卡在什么点（没卡略过）/ 完成与验收."""
    del display_title
    brief = _resolve_boss_brief(d)
    rows: list[str] = []
    if brief["why"]:
        rows.append(f"<div class='bb-line'><span class=bb-k>为什么做</span><span class=bb-v>{escape(brief['why'])}</span></div>")
    if brief["what"]:
        rows.append(f"<div class='bb-line'><span class=bb-k>做了什么</span><span class=bb-v>{escape(brief['what'])}</span></div>")
    if brief["blocker"]:
        rows.append(f"<div class='bb-line bb-warn'><span class=bb-k>卡在什么点</span><span class=bb-v>{escape(brief['blocker'])}</span></div>")
    if brief["verify"]:
        rw = int(d.get("rework_count") or 0)
        rw_txt = f"（已自动返工 {rw} 轮）" if (rw > 0 and d.get("review_status") == "passed") else ""
        verify_cls = "bb-ok" if d.get("review_status") == "passed" else ("bb-warn" if d.get("review_status") == "failed" else "bb-res")
        rows.append(f"<div class='bb-line {verify_cls}'><span class=bb-k>完成与验收</span><span class=bb-v>{escape(brief['verify'] + rw_txt)}</span></div>")

    if not rows:
        st = (d.get("review_status") or "none").strip()
        rev = d.get("latest_review") or {}
        issues = rev.get("issues") or []
        if st in ("conditional", "failed") and issues:
            first_issue = str(issues[0].get("title") or "").strip()
            if first_issue:
                rows.append(f"<div class='bb-line bb-warn'><span class=bb-k>卡在什么点</span><span class=bb-v>{escape(first_issue)}</span></div>")
        rw = int(d.get("rework_count") or 0)
        rw_txt = f"（已自动返工 {rw} 轮）" if rw > 0 else ""
        live_url = _extract_live_url(d.get("artifact_ref") or "")
        url_part = f" · <a href='{escape(live_url)}' target=_blank rel=noopener>打开线上链接</a>" if live_url else ""
        if st == "in_review":
            msg, cls = "自动审核核验中，审核完成后自动生成简报", "bb-res"
        elif st == "passed":
            msg, cls = f"自动审核已通过{rw_txt}，可直接确认收货并结案，或点看详情核对", "bb-ok"
        elif st == "failed":
            msg, cls = "自动审核未通过，建议打回返工或点看详情查看具体问题", "bb-warn"
        else:
            msg, cls = "暂未生成简报，可点下方“看详情”查看完整交付记录或编辑简报", "bb-res"
        rows.append(f"<div class='bb-line {cls}'><span class=bb-k>简报状态</span><span class=bb-v>{escape(msg)}{url_part}。</span></div>")
    return f"<div class=boss-brief>{''.join(rows)}</div>"


def _brief_edit_form(owner_csrf: str, d: dict, back: str) -> str:
    """Collapsible owner form on /task/<id> to edit the 4 boss-brief fields anytime."""
    if not owner_csrf:
        return ""
    import uuid as _uuid
    brief = _resolve_boss_brief(d)
    e = escape
    return (
        "<details style='margin-top:6px'><summary class=meta style='cursor:pointer'>编辑简报（为什么做 / 做了什么 / 卡在什么点 / 完成与验收）</summary>"
        f"<form method=post action='{e(url_for('/owner/ops'))}' style='margin-top:6px;display:flex;flex-direction:column;gap:5px'>"
        f"<input type=hidden name=csrf value='{e(owner_csrf)}'>"
        f"<input type=hidden name=nonce value='{_uuid.uuid4().hex[:12]}'>"
        f"<input type=hidden name=back value='{e(back)}'>"
        f"<input type=hidden name=action value=update_deliverable_brief>"
        f"<input type=hidden name=deliverable_id value='{e(d['id'])}'>"
        f"<label class=brief-field><span>为什么做</span><input name=boss_why value='{e(brief['why'])}' placeholder='一句话背景' maxlength=160></label>"
        f"<label class=brief-field><span>做了什么</span><input name=boss_what value='{e(brief['what'])}' placeholder='一句话实际改动' maxlength=240></label>"
        f"<label class=brief-field><span>卡在什么点</span><input name=boss_blocker value='{e(brief['blocker'])}' placeholder='没卡留空，留空首页自动隐藏' maxlength=200></label>"
        f"<label class=brief-field><span>完成与验收</span><input name=boss_verify value='{e(brief['verify'])}' placeholder='10秒亲自实测动作' maxlength=240></label>"
        "<div><button type=submit>保存简报</button></div></form></details>"
    )


def _review_summary_card(d: dict, names: dict) -> str:
    """Owner-facing summary of the independent Agent review so the owner can confirm without reading raw code."""
    rev = d.get("latest_review")
    in_review = d.get("review_status") == "in_review"
    cur_rev = int(d.get("revision") or 1)
    in_review_html = ""
    if in_review:
        who_wait = names.get(d.get("review_executor_id"), d.get("review_executor_id") or "审核 Agent")
        in_review_html = f"<div class=meta style='margin-top:4px'>当前 v{cur_rev} 已派给 {escape(str(who_wait))} 独立核验，完成后通知确认</div>"
    if not rev:
        return in_review_html
    who = rev.get("reviewer_name") or names.get(rev.get("reviewer_principal_id"), rev.get("reviewer_principal_id") or "审核 Agent")
    model = f" ({escape(str(rev['reviewer_model']))})" if rev.get("reviewer_model") else ""
    c = rev.get("counts") or {}
    counts_str = f"通过 {c.get('pass', 0)} / 警示 {c.get('warn', 0)} / 失败 {c.get('fail', 0)} / 待核 {c.get('unknown', 0)}"
    issues = rev.get("issues") or []
    issues_html = ""
    if issues:
        items = "".join(
            f"<li>[{escape(str(i.get('severity', 'medium')))}] {escape(str(i.get('title', '')))}</li>"
            for i in issues[:5]
        )
        more = f"<li>…共 {len(issues)} 条问题</li>" if len(issues) > 5 else ""
        issues_html = f"<ul style='margin:4px 0 0 18px;padding:0'>{items}{more}</ul>"
    rep = f"<div class=meta>报告：{escape(str(rev['report_ref']))}</div>" if rev.get("report_ref") else ""
    rev_num = int(rev.get("deliverable_revision") or cur_rev)
    stale = rev_num < cur_rev
    prefix = f"历史版本 v{rev_num} 审核记录 · " if stale else ""
    card = (
        "<div class=rev-summary style='margin:6px 0 4px;padding:8px 10px;border-left:3px solid var(--pb-accent);"
        "background:var(--pb-surface-alt);border-radius:var(--pb-r);font-size:var(--pb-fs-sm)'>"
        f"<div><b>{prefix}审核：{escape(str(who))}{model}</b> · {counts_str} · v{rev_num}</div>"
        f"<div style='margin-top:3px'>{escape(str(rev.get('summary', '')))}</div>"
        f"{issues_html}{rep}</div>"
    )
    if stale and in_review:
        return in_review_html + f"<details class=meta style='margin-top:4px'><summary>查看上一版本 v{rev_num} 审核记录</summary>{card}</details>"
    return in_review_html + card


def _approval_details(a: dict) -> str:
    """What the approval would really do, rendered by the server from the exact action (ADR-0005): shown in
    full next to the requester's own summary so the owner never approves blind."""
    text = (a.get("details_text") or "").strip()
    if not text:
        return ""
    return ("<pre class=apr-details style='white-space:pre-wrap;margin:6px 0 0;font:inherit;font-size:var(--pb-fs-sm)'>"
            f"{escape(text)}</pre>")
DLV_STATUS_LABELS = {
    "DRAFT": ("草稿", ""), "SUBMITTED": ("待验收", "warn"), "ACKNOWLEDGED": ("已收到", "do"),
    "REVIEW_REQUIRED": ("待返工", "bad"), "ACCEPTED": ("已验收", "ok"), "REJECTED": ("已退回", "bad"),
}
STATE_LABELS = {"INBOX": "收件箱", "READY": "待开工", "DOING": "进行中", "WAITING": "等待", "BLOCKED": "阻塞",
                "DONE": "完成", "CANCELLED": "取消"}
e = lambda s: escape(str(s if s is not None else ""))


def _ctx(actor, database):
    with closing(connect(database)) as conn:
        tz = ZoneInfo(conn.execute("SELECT timezone FROM workspaces WHERE id=?", (actor.workspace_id,)).fetchone()[0])
        names = {r[0]: r[1] for r in conn.execute(
            """SELECT p.id, p.display_name FROM principals p JOIN memberships m ON m.principal_id=p.id
               WHERE m.workspace_id=?""", (actor.workspace_id,))}
    return tz, names


def _workspace_projects(database, workspace_id: str, project_id: str | None = None) -> list[tuple[str, str]]:
    with closing(connect(database)) as conn:
        if project_id is not None and not conn.execute(
                "SELECT 1 FROM projects WHERE workspace_id=? AND id=?", (workspace_id, project_id)).fetchone():
            raise NotFound("project not found")
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT id, title FROM projects WHERE workspace_id=? ORDER BY state='done', state='cancelled', title",
            (workspace_id,))]


def _task_meta(database, workspace_id: str, task_ids: set[str]) -> dict[str, dict]:
    ids = [tid for tid in task_ids if tid]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    with closing(connect(database)) as conn:
        return {r["id"]: dict(r) for r in conn.execute(
            f"""SELECT id, title, state, version, soft_due_at, official_due_at, official_due_local
                FROM tasks WHERE workspace_id=? AND id IN ({marks})""", (workspace_id, *ids))}


def _is_standing_card(database, workspace_id: str, task: dict) -> bool:
    if str(task.get("title") or "").endswith(" 开发进度"):
        return True
    with closing(connect(database)) as conn:
        return bool(conn.execute(
            "SELECT 1 FROM coding_device_clients WHERE workspace_id=? AND card_id=?",
            (workspace_id, task["id"])).fetchone())


def _agent_ready_for_review(database, workspace_id: str) -> list[dict]:
    """Open delegated non-standing tasks whose latest Agent dispatch completed (reported final=True) and await owner review."""
    with closing(connect(database)) as conn:
        return [dict(r) for r in conn.execute(
            """SELECT t.id, t.title, t.state, t.version, t.done_summary, t.updated_at,
                      r.current_executor_id AS executor_id, MAX(w.updated_at) AS reported_at
               FROM tasks t
               JOIN task_responsibilities r
                 ON r.workspace_id=t.workspace_id AND r.task_id=t.id AND r.status='active'
               JOIN principals p ON p.id=r.current_executor_id AND p.kind='agent'
               JOIN wake_events w
                 ON w.workspace_id=t.workspace_id AND w.task_id=t.id
                AND w.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
                AND w.status='completed'
               WHERE t.workspace_id=?
                 AND t.state NOT IN ('DONE','CANCELLED')
                 AND t.title NOT LIKE '% 开发进度'
                 AND NOT EXISTS (
                   SELECT 1 FROM coding_device_clients c
                   WHERE c.workspace_id=t.workspace_id AND c.card_id=t.id
                 )
                 AND NOT EXISTS (
                   SELECT 1 FROM wake_events w2
                   WHERE w2.workspace_id=t.workspace_id AND w2.task_id=t.id
                     AND w2.origin IN ('workbench.assignment','workbench.handoff','workbench.resume','workbench.rework','workbench.continue')
                     AND w2.status IN ('pending','leased','deferred')
                 )
               GROUP BY t.id
               ORDER BY reported_at DESC
               LIMIT 20""",
            (workspace_id,))]


def _local(ts: str | None, tz: ZoneInfo, fmt="%m-%d %H:%M") -> str:
    """UTC instant ('...Z' or '...+00:00', as Facetide writes it) shown in the workspace's local time."""
    if not ts:
        return ""
    try:
        moment = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
    except ValueError:
        return str(ts)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).strftime(fmt)


def _utc(day: date, tz: ZoneInfo) -> str:
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today(now: str, tz: ZoneInfo) -> date:
    return datetime.fromisoformat(now[:-1] + "+00:00").astimezone(tz).date()


def _plus_seconds(ts: str, seconds: int) -> str:
    return (datetime.fromisoformat(ts[:-1]) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def range_window(kind: str, now: str, tz: ZoneInfo) -> tuple[date, date]:
    """Local [first day, day after last) for today / week (Mon-Sun) / month."""
    today = _today(now, tz)
    if kind == "today":
        return today, today + timedelta(days=1)
    if kind == "month":
        first = today.replace(day=1)
        return first, (first + timedelta(days=32)).replace(day=1)
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=7)


def _list(items, render, empty="暂时没有") -> str:
    if not items:
        return f'<p class="empty">{empty}</p>'
    return "<ul>" + "".join(f"<li>{render(i)}</li>" for i in items) + "</ul>"


REQ_NAV = (("work", "/", "我的派单"), ("calendar", "/calendar", "日历"), ("timeline", "/timeline", "时间线"))


_B64_SAFE = re.compile(r"^[A-Za-z0-9+/=\s]+$")
_DANGEROUS_INLINE_EXT = (".svg", ".svgz", ".html", ".htm", ".xhtml", ".xml", ".js", ".mjs")


def _sniff_raster_mime(raw_bytes: bytes) -> str | None:
    """Strictly allow only raster image formats (png/jpeg/gif/webp) for inline data: rendering; never svg/html."""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def render_inline_attachments(attachments: list[dict] | None) -> str:
    """Render inline bytes_b64 attachments as safe raster thumbnails (png/jpeg/gif/webp only) or download chips."""
    import base64
    if not attachments:
        return ""
    items: list[str] = []
    for idx, att in enumerate(attachments):
        if not isinstance(att, dict):
            continue
        raw_b64 = str(att.get("bytes_b64") or "").strip()
        if not raw_b64 or not _B64_SAFE.match(raw_b64):
            continue
        clean_b64 = "".join(raw_b64.split())
        try:
            raw_bytes = base64.b64decode(clean_b64, validate=True)
        except (ValueError, TypeError):
            continue
        kind = str(att.get("kind") or "document").lower()
        name = str(att.get("name") or f"attachment-{idx + 1}").strip()[:120]
        lower_name = name.lower()
        if kind == "photo":
            if lower_name.endswith(_DANGEROUS_INLINE_EXT):
                continue
            mime = _sniff_raster_mime(raw_bytes)
            if not mime:
                continue
            data_url = f"data:{mime};base64,{clean_b64}"
            items.append(
                f"<div class=att-card><a href='{data_url}' target=_blank rel=noopener title='点击查看原图'>"
                f"<img class=att-thumb src='{data_url}' alt='{e(name)}' loading=lazy></a>"
                f"<span class=att-cap>{e(name)}</span></div>"
            )
        else:
            data_url = f"data:application/octet-stream;base64,{clean_b64}"
            items.append(f"<a class=att-doc download='{e(name)}' href='{data_url}'>📎 {e(name)}</a>")
    return f"<div class=att-grid>{''.join(items)}</div>" if items else ""


def _deliverable_attachments_map(database: str, workspace_id: str, task_id: str) -> dict[str, list[dict]]:
    """Collect inline attachments per deliverable_id on demand from delivery_outbox (keeping task_events lean)."""
    out: dict[str, list[dict]] = {}
    with closing(connect(database)) as conn:
        for row in conn.execute(
            """SELECT dedupe_key, payload_json FROM delivery_outbox
               WHERE workspace_id=? AND task_id=? AND dedupe_key LIKE 'dlv-sub:%'
               ORDER BY created_at""", (workspace_id, task_id)
        ):
            try:
                pl = json.loads(row["payload_json"] or "{}")
            except ValueError:
                continue
            atts = pl.get("attachments")
            if not (isinstance(atts, list) and atts):
                continue
            did = pl.get("deliverable_id")
            if not did:
                parts = str(row["dedupe_key"] or "").split(":")
                did = parts[1] if len(parts) >= 2 else None
            if did:
                out[did] = atts
    return out


def _human_attachments(database: str, workspace_id: str, human_row: dict) -> list[dict]:
    """Extract inline attachments on demand from delivery_outbox (keeping human_action_requests lean)."""
    hid = human_row.get("id")
    if not hid:
        return []
    with closing(connect(database)) as conn:
        row = conn.execute(
            "SELECT payload_json FROM delivery_outbox WHERE workspace_id=? AND dedupe_key=?",
            (workspace_id, f"human:{hid}"),
        ).fetchone()
    if row:
        try:
            pl = json.loads(row["payload_json"] or "{}")
            if isinstance(pl.get("attachments"), list):
                return pl["attachments"]
        except ValueError:
            pass
    return []


def _page(title: str, active: str, body: str, now: str, tz: ZoneInfo, *, sub: str = "", owner: bool = False,
          requester: bool = False, wide: bool = False) -> str:
    entries = (REQ_NAV if requester
               else ((*NAV, ("devices", "/devices", "设备与 Agent"), ("governance", "/governance", "导入与治理"))
                     if owner else NAV))
    tabs = "".join(f"<a href='{e(url_for(href))}' class='{'on' if key == active else ''}'{' aria-current=page' if key == active else ''}>{label}</a>" for key, href, label in entries)
    stamp = _local(now, tz, "%Y-%m-%d %H:%M")
    mode = "协作端" if requester else ("主人模式" if owner else "只读视图")
    bar = "" if requester else hub('workbench')
    req_css = ""
    if requester:
        from .requester_ui import REQUESTER_CSS
        req_css = REQUESTER_CSS
    return (f"<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{e(title)}</title>"
            f"<style>{PB_CSS}{CSS}{FORM_CSS if (owner or requester) else ''}{req_css}</style></head><body>{bar}<main{' class=wide' if wide else ''}><h1>{e(title)}</h1>"
            f"<div class=sub>{mode} · {stamp}{' · ' + sub if sub else ''}</div><nav>{tabs}</nav>{body}</main></body></html>")


def _spine_totals(rows: list[tuple[str, str | int, str]]) -> str:
    if not rows:
        return ""
    body = "".join(
        f"<div class=wd-trow><span class=k>{e(k)}</span><span class='v{(' ' + cls) if cls else ''}'>{e(str(v))}</span></div>"
        for k, v, cls in rows
    )
    return f"<div class=wd-totals>{body}</div>"


def _sheet_page(title: str, active: str, body: str, now: str, tz: ZoneInfo, *,
                eyebrow: str = "", dek: str = "", owner: bool = False, requester: bool = False,
                spine_extra: str = "", mast_cls: str = "wd-mast", has_sel: bool = False) -> str:
    """Unified B+C two-column sheet: C left date/nav spine + B masthead + borderless right flow.
    Used consistently across all owner views (/, /calendar, /timeline, /projects, /schedules, /life, /devices, /governance)."""
    entries = (REQ_NAV if requester
               else ((*NAV, ("devices", "/devices", "设备与 Agent"), ("governance", "/governance", "导入与治理"))
                     if owner else NAV))
    nav_links = "".join(
        f"<a href='{e(url_for(href))}'{' aria-current=page' if key == active else ''}>{label}</a>"
        for key, href, label in entries
    )
    local_dt = datetime.fromisoformat(now[:-1] + "+00:00").astimezone(tz)
    day_num = local_dt.strftime("%d")
    day_en = local_dt.strftime("%a").upper()
    month_en = local_dt.strftime("%b · %Y").upper()
    dow_zh = "星期" + "一二三四五六日"[local_dt.weekday()]
    hhmm = local_dt.strftime("%H:%M")
    local_date = local_dt.strftime("%Y/%m/%d")
    local_sub = f"{day_en} · {hhmm}"
    bar = "" if requester else hub('workbench')
    mode = "协作端" if requester else ("主人模式" if owner else "只读视图")
    eyebrow_text = eyebrow or f"WORKBENCH · {mode}"
    dek_html = f"<p class=wd-mast-dek>{e(dek)}</p>" if dek else ""
    spine = (f"<aside class=wd-spine>"
             f"<div class=wd-spine-date>"
             f"<div class=wd-spine-day>{day_num}<sub>{day_en}</sub></div>"
             f"<div class=wd-spine-month>{month_en}</div>"
             f"<div class=wd-spine-dow>{dow_zh} · {hhmm}</div>"
             f"</div>"
             f"<nav class=wd-nav aria-label=板块>{nav_links}</nav>"
             f"{spine_extra}</aside>")
    mast = (f"<header class='{mast_cls}'>"
            f"<div><span class=wd-eyebrow>{e(eyebrow_text)}</span>"
            f"<h1>{e(title)}</h1>{dek_html}</div>"
            f"<div class=wd-mast-r><div class=wd-mast-d>{e(local_date)}</div>"
            f"<div class=wd-mast-sub>{e(local_sub)}</div></div>"
            f"</header>")
    cols_cls = "wd-cols has-sel" if has_sel else "wd-cols"
    mob_nav = ""
    if not requester:
        mob_items = (("work", "/", "✦", "今日"), ("calendar", "/calendar", "▦", "日历"),
                     ("timeline", "/timeline", "☰", "时间线"),
                     ("devices", "/devices", "⚡", "Agent") if owner else ("projects", "/projects", "▤", "项目"))
        mob_links = "".join(
            f"<a href='{e(url_for(href))}'{' aria-current=page' if key == active else ''}>"
            f"<span class=mi>{ico}</span><span>{lbl}</span></a>"
            for key, href, ico, lbl in mob_items
        )
        mob_nav = f"<nav class=wb-mob-nav aria-label=移动端导航>{mob_links}</nav>"
    pwa_head = (
        f"<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
        f"<meta name=theme-color content='#F8F7F3'>"
        f"<meta name=mobile-web-app-capable content='yes'>"
        f"<meta name=apple-mobile-web-app-capable content='yes'>"
        f"<meta name=apple-mobile-web-app-title content='WorkBench'>"
        f"<link rel=manifest href='{e(url_for('/manifest.webmanifest'))}'>"
        f"<link rel=icon type='image/svg+xml' href='{e(url_for('/icon.svg'))}'>"
        f"<link rel=apple-touch-icon href='{e(url_for('/icon-192.png'))}'>"
    )
    return (f"<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
            f"{pwa_head}<title>{e(title)}</title>"
            f"<style>{PB_CSS}{CSS}{FORM_CSS if (owner or requester) else ''}</style></head><body>{bar}"
            f"<div class=wd-sheet><div class='{cols_cls}'>{spine}"
            f"<main class=wd-flow>{mast}{body}</main>"
            f"</div></div>{mob_nav}</body></html>")


def _pills(base: str, current: str, options, extra: dict) -> str:
    links = []
    target = url_for(base)
    for key, label in options:
        query = urlencode({"range": key, **{k: v for k, v in extra.items() if v}})
        links.append(f"<a href='{e(target)}?{e(query)}' class='{'on' if key == current else ''}'>{label}</a>")
    return f"<div class=pills>{''.join(links)}</div>"


TIMELINE_KIND_FILTERS = (("", "全部"), ("progress", "进展"), ("state", "状态/创建"), ("handoff", "交接/人工"),
                         ("deliverable", "交付"), ("waiting", "等待/提醒"), ("run", "执行记录"))


def _filters(base: str, actor, database, current: dict, extra: dict, *, kind_options: tuple | None = None) -> str:
    """Plain GET form; the values only narrow the caller's own view (checked again in `views`)."""
    if actor.role == "requester":
        return ""
    with closing(connect(database)) as conn:
        projects = conn.execute("SELECT id, title FROM projects WHERE workspace_id=? ORDER BY title",
                                (actor.workspace_id,)).fetchall()
        requesters = conn.execute(
            """SELECT p.id, p.display_name FROM memberships m JOIN principals p ON p.id=m.principal_id
               WHERE m.workspace_id=? AND m.role='requester' ORDER BY p.display_name""", (actor.workspace_id,)).fetchall()

    def select(name, label, rows):
        opts = "".join(f"<option value='{e(r[0])}' {'selected' if current.get(name) == r[0] else ''}>{e(r[1])}</option>"
                       for r in rows)
        return f"<label>{label} <select name={name}><option value=''>全部</option>{opts}</select></label>"

    def select_kind():
        opts = "".join(f"<option value='{e(k)}'{' selected' if current.get('kind') == k else ''}>{e(lbl)}</option>"
                       for k, lbl in kind_options)
        return f"<label>类型 <select name=kind>{opts}</select></label>"

    kind_html = select_kind() if kind_options else ""
    hidden = "".join(f"<input type=hidden name='{e(k)}' value='{e(v)}'>" for k, v in extra.items() if v)
    any_narrow = bool(current.get("project") or current.get("requester") or current.get("kind"))
    target = url_for(base)
    # Reset keeps the current range (extra passthrough) but drops every narrowing choice.
    reset = ""
    if any_narrow:
        reset_qs = urlencode({k: v for k, v in extra.items() if v})
        reset = f"<a href='{e(target)}{'?' + reset_qs if reset_qs else ''}' style='margin-left:6px'>清除筛选</a>"
    return (f"<form class=filters method=get action='{e(target)}'>{hidden}{select('project', '项目', projects)}"
            f"{select('requester', '请求人', requesters)}{kind_html}<button type=submit>筛选</button>{reset}</form>")


# ----------------------------------------------------------------------------------- Work
# Direction C「往来」(2026-11-22): like a mail client. Left, every open task grouped by whose hands it is in
# (me / a person / an outside condition / the inbox); right, the selected task's whole line and what can be done
# with it, or, with nothing selected, what needs attention today. /task/<id> is the same page with that task open.
def _age(ts: str | None, now: str) -> str:
    if not ts:
        return ""
    try:
        then = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        sec = (datetime.fromisoformat(now[:-1] + "+00:00") - then).total_seconds()
    except ValueError:
        return ""
    if sec < 3600:
        return f"{max(1, int(sec // 60))} 分钟"
    if sec < 86400 * 2:
        return f"{int(sec // 3600)} 小时"
    return f"{int(sec // 86400)} 天"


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
    keep = lambda list_items: [t for t in list_items if _matches_rail(t, names, search, project)]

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


def _md_inline(escaped: str) -> str:
    """Apply safe inline code and bold styling to already HTML-escaped text."""
    out = re.sub(r"`([^`\n]{1,120})`", r"<code>\1</code>", escaped)
    out = re.sub(r"\*\*([^*\n]{1,120})\*\*", r"<strong>\1</strong>", out)
    return out


def _render_md(raw: str) -> str:
    """Pure-stdlib, XSS-safe Markdown subset renderer for human-action details and Agent hand-ins."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    lines = text.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)

    def _split_row(line: str) -> list[str]:
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip() for c in s.split("|")]

    def _is_sep(line: str) -> bool:
        s = line.strip().strip("|").strip()
        if not s or "-" not in s:
            return False
        return all(ch in "-:| " for ch in s)

    while i < n:
        ln = lines[i].strip()
        if not ln:
            i += 1
            continue
        # Pipe table
        if "|" in ln and i + 1 < n and _is_sep(lines[i + 1]):
            headers = _split_row(ln)
            i += 2
            body_rows = []
            while i < n and "|" in lines[i] and lines[i].strip():
                body_rows.append(_split_row(lines[i]))
                i += 1
            ths = "".join(f"<th>{_md_inline(e(c))}</th>" for c in headers)
            trs = "".join(
                "<tr>" + "".join(f"<td>{_md_inline(e(c))}</td>" for c in row) + "</tr>"
                for row in body_rows
            )
            out.append(f"<div class=md-tbl-wrap><table class=md-tbl><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>")
            continue
        # Heading
        hm = re.match(r"^#{1,4}\s+(.+)$", ln)
        if hm:
            out.append(f"<div class=md-h>{_md_inline(e(hm.group(1).strip()))}</div>")
            i += 1
            continue
        # Bullet or numbered list
        if re.match(r"^(?:[-*•]|\d+[.)、])\s+", ln):
            ordered = bool(re.match(r"^\d+[.)、]\s+", ln))
            tag = "ol" if ordered else "ul"
            items = []
            while i < n:
                cur = lines[i].strip()
                m_item = re.match(r"^(?:[-*•]|\d+[.)、])\s+(.+)$", cur)
                if not m_item:
                    break
                items.append(f"<li>{_md_inline(e(m_item.group(1).strip()))}</li>")
                i += 1
            out.append(f"<{tag} class=md-list>{''.join(items)}</{tag}>")
            continue
        # Paragraph
        para = [ln]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (not nxt or re.match(r"^#{1,4}\s+", nxt) or re.match(r"^(?:[-*•]|\d+[.)、])\s+", nxt)
                    or ("|" in nxt and i + 1 < n and _is_sep(lines[i + 1]))):
                break
            para.append(nxt)
            i += 1
        out.append("<p class=md-p>" + "<br>".join(_md_inline(e(p)) for p in para) + "</p>")
    return "".join(out)


def _strip_md_plain(text: str) -> str:
    s = re.sub(r"^#{1,4}\s*", "", text or "", flags=re.M)
    s = re.sub(r"[`*]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _clip_sentence(text: str, limit: int = 180) -> tuple[str, bool]:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= limit:
        return s, False
    cut = s[:limit]
    for sep in ("。", "；", "！", "？", ". ", "; "):
        pos = cut.rfind(sep)
        if pos >= limit // 2:
            return cut[:pos + len(sep)].rstrip() + "…", True
    return cut.rstrip() + "…", True


def _human_ask_block(raw: str) -> str:
    """Format a human-action ask body cleanly, folding long details/tables so Today stays scannable."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    has_table = any("|" in lines[idx] and idx + 1 < len(lines) and "-" in lines[idx + 1] and "|" in lines[idx + 1]
                    for idx in range(len(lines)))
    if not has_table and len(text) <= 220 and len(lines) <= 3:
        return f"<div class=md-box>{_render_md(text)}</div>"
    # Extract a decision-first preview (prefer lines after 拍板/确认/选项/决定, else first non-table lines).
    lead_lines: list[str] = []
    dec_idx = next((idx for idx, ln in enumerate(lines)
                    if any(k in ln for k in ("拍板", "请确认", "待确认", "选项", "决策", "决定")) and "|" not in ln), None)
    scan_from = lines[dec_idx:] if dec_idx is not None else lines
    for ln in scan_from:
        if "|" in ln:
            continue
        plain = _strip_md_plain(ln)
        if plain:
            lead_lines.append(plain)
        if len(" ".join(lead_lines)) >= 170 or len(lead_lines) >= 3:
            break
    if not lead_lines:
        lead_lines = [_strip_md_plain(lines[0])]
    lead, _ = _clip_sentence(" · ".join(lead_lines), 190)
    return (
        f"<div class=md-lead>{e(lead)}</div>"
        f"<details class=fold-list style='margin-top:6px'>"
        f"<summary>展开完整说明与排查详情（共 {len(text)} 字）</summary>"
        f"<div class=md-box>{_render_md(text)}</div></details>"
    )


def _strip_source_stamp(raw: str) -> str:
    lines = (raw or "").replace("\r\n", "\n").splitlines()
    while lines and (not lines[0].strip() or lines[0].strip().startswith("来源时间")):
        lines.pop(0)
    return "\n".join(lines).strip()


def _render_handin_card(raw_block: str) -> str:
    """Render an Agent hand-in summary cleanly: outcome first, step summary second, full text foldable."""
    clean = _strip_source_stamp(raw_block)
    if not clean:
        return ""
    hi = views.parse_handin(clean)
    rows: list[str] = []
    any_clipped = False
    if hi:
        spec = (
            ("done", "结果", "hi-done", 220),
            ("did", "步骤", "", 220),
            ("stuck", "卡点", "hi-warn", 160),
            ("trouble", "问题", "hi-warn", 160),
            ("next", "下一步", "", 160),
        )
        for key, label, cls, cap in spec:
            val = (hi.get(key) or "").strip()
            if not val:
                continue
            clipped, was_cut = _clip_sentence(val, cap)
            any_clipped = any_clipped or was_cut
            row_cls = f"handin-row {cls}".strip()
            rows.append(f"<div class='{row_cls}'><span class=hk>{e(label)}</span><span class=hv>{e(clipped)}</span></div>")
    if rows:
        digest_html = f"<div class=handin-digest>{''.join(rows)}</div>"
        if any_clipped or len(clean) > 260:
            digest_html += (
                f"<details class=fold-list style='margin-top:6px'>"
                f"<summary>展开完整交单汇报（共 {len(clean)} 字）</summary>"
                f"<div class=md-box>{_render_md(clean)}</div></details>"
            )
        return digest_html
    lead, was_cut = _clip_sentence(_strip_md_plain(clean), 220)
    html = f"<div class=md-lead>{e(lead)}</div>"
    if was_cut or "\n" in clean:
        html += (
            f"<details class=fold-list style='margin-top:6px'>"
            f"<summary>展开完整交单汇报（共 {len(clean)} 字）</summary>"
            f"<div class=md-box>{_render_md(clean)}</div></details>"
        )
    return html


def _human_detail(h: dict, names: dict) -> tuple[str, bool, bool]:
    """Return (summary HTML, can_apply_proposal, needs_delay_kind)."""
    try:
        payload = json.loads(h.get("request_json") or "{}")
    except ValueError:
        payload = {}
    kind = payload.get("kind")
    bits: list[str] = []
    ask_html = ""
    can_apply, needs_delay = False, False
    if payload.get("ask"):
        ask_html = _human_ask_block(str(payload["ask"]))
    if kind == "proposed_change":
        fields = payload.get("fields") or {}
        curr = payload.get("current") or {}
        diffs = []
        for k, v in fields.items():
            old_v = curr.get("official_due_local") or curr.get(k) if k == "official_due_local" else curr.get(k)
            diffs.append(f"{e(k)}: {e(old_v if old_v not in (None, '') else '无')} → {e(v)}")
            if k in ("official_due_local", "official_due_at", "soft_due_at"):
                needs_delay = True
        if diffs:
            bits.append("提议变更：" + "；".join(diffs))
        if payload.get("reason"):
            bits.append(f"理由：{e(payload['reason'])}")
        can_apply = bool(h.get("task_id") and fields)
    elif kind == "import_due_changed":
        bits.append(f"导入对比（{e(payload.get('external_key'))}）：{e(payload.get('current') or '无')} → {e(payload.get('imported'))}")
        can_apply, needs_delay = bool(h.get("task_id") and payload.get("imported")), True
    elif kind == "import_missing":
        bits.append(f"导入表未再出现（{e(payload.get('external_key'))}），确认是否已结案")
        can_apply = bool(h.get("task_id"))
    elif kind == "promotion_review":
        ev = payload.get("evidence") or {}
        bits.append(f"建议升到 {e(payload.get('target_level'))}（成功 {ev.get('verified_successes', 0)}/{ev.get('completed_runs', 0)}，返工 {ev.get('rework_count', 0)}）")
        can_apply = bool(h.get("task_id") and payload.get("target_level"))
    meta_part = f"<div class=meta>{' · '.join(bits)}</div>" if bits else ""
    return meta_part + ask_html, can_apply, needs_delay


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
    title = "工作台"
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


# ------------------------------------------------------------------------------- Calendar
CAL_TAGS = {"official_due": ("official", "官方 DDL"), "soft_due": ("soft", "Soft Due"), "planned": ("", "计划"),
            "follow_up": ("follow", "跟进"), "human_action": ("", "待人处理"), "schedule": ("sched", "固定日程")}


def _parse_month(value: str | None, fallback: date) -> date:
    if value and len(value) == 7 and value[4] == "-":
        try:
            y, m = int(value[:4]), int(value[5:7])
            if 1970 <= y <= 2100 and 1 <= m <= 12:
                return date(y, m, 1)
        except ValueError:
            pass
    return fallback.replace(day=1)


def _parse_day(value: str | None) -> date | None:
    if value and len(value) == 10:
        try:
            d = date.fromisoformat(value)
            if 1970 <= d.year <= 2100:
                return d
        except ValueError:
            pass
    return None


def _shift_month(first_of_month: date, delta: int) -> date:
    idx = first_of_month.year * 12 + (first_of_month.month - 1) + delta
    return date(idx // 12, idx % 12 + 1, 1)


def render_calendar(tasks, actor, database: str, now: str, *, range_kind: str = "month",
                    project: str | None = None, requester: str | None = None, owner: bool = False,
                    month: str | None = None, selected_day: str | None = None,
                    owner_csrf: str = "", projects: list[tuple[str, str]] = (), notice: str = "") -> str:
    tz, names = _ctx(actor, database)
    is_req = actor.role == "requester"
    cal_sub = "只显示你发起的派单截止与待你回复项" if is_req else "支持按月/按日自由翻阅，直接设定未来日程与固定周期日程"
    range_kind = range_kind if range_kind in ("today", "week", "month") else "month"
    today = _today(now, tz)
    picked_day = _parse_day(selected_day)

    if range_kind == "month":
        anchor_base = picked_day if (picked_day and not month) else today
        first = _parse_month(month, anchor_base)
        after = _shift_month(first, 1)
        cur_month = first.strftime("%Y-%m")
        if not picked_day or not (first <= picked_day < after):
            picked_day = today if (first <= today < after) else first
    elif range_kind == "today":
        picked_day = picked_day or today
        first = picked_day
        after = first + timedelta(days=1)
        cur_month = picked_day.strftime("%Y-%m")
    else:
        picked_day = picked_day or today
        first = picked_day - timedelta(days=picked_day.weekday())
        after = first + timedelta(days=7)
        cur_month = picked_day.strftime("%Y-%m")

    cal = views.calendar(database, actor=actor, start=_utc(first, tz), end=_utc(after, tz),
                         project_id=project, requester_id=requester, include_done=True)
    load_days = max(1, (after - today).days + 1) if after > today else 1
    load = {"days": []} if is_req else schedule_load(database, actor=actor, now=now, days=min(load_days, 120))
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

    _CAL_CELL_CAP = 2

    def _cal_item_parts(i):
        cls, label = CAL_TAGS.get(i["type"], ("", i["type"]))
        if i.get("task_id"):
            target = e(url_for(f"/task/{i['task_id']}"))
        elif i["type"] == "schedule":
            target = e(url_for("/schedules"))
        else:
            target = "#"
        date_only = i["type"] == "official_due" and len(i.get("local_date") or "") == 10 and \
            _local(i["at"], tz, "%H:%M:%S") == "23:59:59"
        when = "" if date_only else _local(i["at"], tz, "%H:%M")
        who = names.get(i.get("recipient_id"), "") if i["type"] == "follow_up" else ""
        right_meta = " · ".join(p for p in (when, f"给 {who}" if who else "") if p)
        state = i.get("state") or ""
        is_done = state == "DONE"
        return cls, label, target, when, who, right_meta, state, is_done

    def _cal_ev(i, *, compact: bool = False):
        cls, label, target, when, _who, right_meta, _state, is_done = _cal_item_parts(i)
        bits = ["cal-ev", cls]
        if is_done:
            bits.append("done")
        if compact:
            bits.append("compact")
        pill_cls = " ".join(b for b in bits if b)
        tip_prefix = f"已完成 · {label}" if is_done else label
        tip = " · ".join(p for p in (tip_prefix, i["title"], right_meta) if p)
        if compact:
            ok_mark = "<span class=cal-ev-ok>✓</span>" if is_done else ""
            tm_html = f"<span class=cal-ev-tm>{e(when)}</span>" if when else ""
            return (
                f"<a class='{pill_cls}' href='{target}' title='{e(tip)}'>"
                f"{ok_mark}<span class=cal-ev-t>{e(i['title'])}</span>{tm_html}</a>"
            )
        meta_lbl = "✓ 已完成" if is_done else label
        right_html = f"<span>{e(right_meta)}</span>" if right_meta else ""
        return (
            f"<a class='{pill_cls}' href='{target}' title='{e(tip)}'>"
            f"<div class=cal-ev-meta><span>{e(meta_lbl)}</span>{right_html}</div>"
            f"<div class=cal-ev-t>{e(i['title'])}</div></a>"
        )

    def _cal_pop_item(i):
        cls, label, target, _when, _who, right_meta, state, is_done = _cal_item_parts(i)
        item_cls = f"cal-pop-item {cls} done" if is_done else f"cal-pop-item {cls}"
        st_chip = ""
        if is_done:
            st_chip = "<span class='wd-chip ok'>✓ 已完成</span>"
        elif state in ("DOING", "WAITING", "BLOCKED"):
            st_chip = f"<span class='wd-chip {_PROJ_STATE_CHIP.get(state, '')}'>{e(STATE_LABELS.get(state, state))}</span>"
        right_html = f"<span>{e(right_meta)}</span>" if right_meta else ""
        return (
            f"<a class='{item_cls}' href='{target}'>"
            f"<div class=cal-pop-meta>{st_chip}<span class='wd-chip {cls}'>{e(label)}</span>{right_html}</div>"
            f"<div class=cal-pop-t>{e(i['title'])}</div></a>"
        )

    def _cal_cell_items(day, key, day_items, day_href):
        if not day_items:
            return ""
        ordered = sorted(day_items, key=lambda x: (1 if x.get("state") == "DONE" else 0, x.get("at") or ""))
        is_multi = len(ordered) >= 2
        shown = "".join(_cal_ev(i, compact=is_multi) for i in ordered[:_CAL_CELL_CAP])
        fold = ""
        if is_multi:
            done_cnt = sum(1 for x in ordered if x.get("state") == "DONE")
            done_note = f"（含已完成 {done_cnt}）" if done_cnt else ""
            if len(ordered) > _CAL_CELL_CAP:
                sum_txt = f"+{len(ordered) - _CAL_CELL_CAP} 项 · 全部 {len(ordered)} 项"
            else:
                sum_txt = f"展开 {len(ordered)} 项详情"
            dow = "一二三四五六日"[day.weekday()]
            pop_rows = "".join(_cal_pop_item(i) for i in ordered)
            fold = (
                f"<details class=cal-day-fold>"
                f"<summary>{e(sum_txt)}</summary>"
                f"<div class=cal-pop>"
                f"<div class=cal-pop-head><span>{e(key)} 周{dow} · 共 {len(ordered)} 项{e(done_note)}</span>"
                f"<a href='{day_href}#day-agenda'>底部详情 ↗</a></div>"
                f"<div class=cal-pop-list>{pop_rows}</div>"
                f"</div></details>"
            )
        return f"<div class=cal-ev-list>{shown}{fold}</div>"

    def _cal_item_line(i):
        cls, label, target, when, who, _right_meta, state, is_done = _cal_item_parts(i)
        extra = f" · 给 {e(who)}" if who else ""
        if is_done:
            st_chip = "<span class='wd-chip ok'>✓ 已完成</span>"
            link_cls = " class=cal-done-link"
        else:
            st_chip = (f"<span class='wd-chip {_PROJ_STATE_CHIP.get(state, '')}'>{e(STATE_LABELS.get(state, state))}</span>"
                       if state in ("DOING", "WAITING", "BLOCKED") else "")
            link_cls = ""
        return (f"<div class=wd-m>{st_chip}<span class='wd-chip {cls}'>{e(label)}</span>"
                f"<a{link_cls} href='{target}'>{e(i['title'])}</a>"
                + (f" <span class=sep>·</span> {e(when)}" if when else "")
                + f"{extra}</div>")

    base_q = {"project": project, "requester": requester, "month": cur_month, "day": picked_day.isoformat()}
    head = _pills("/calendar", range_kind, (("month", "月历"), ("week", "周视图"), ("today", "单日")), base_q)
    form = _filters("/calendar", actor, database, {"project": project, "requester": requester},
                    {"range": range_kind, "month": cur_month, "day": picked_day.isoformat()})

    # Interactive month / date selector bar
    hidden_filters = "".join(
        f"<input type=hidden name={k} value='{e(v)}'>"
        for k, v in (("range", range_kind), ("project", project or ""), ("requester", requester or "")) if v
    )
    if range_kind == "month":
        prev_m = _shift_month(first, -1).strftime("%Y-%m")
        next_m = _shift_month(first, 1).strftime("%Y-%m")
        nav_bar = (
            f"<div class=cal-bar><div class=cal-nav>"
            f"<a class=btn href='{e(_cal_url(range='month', month=prev_m, day=prev_m + '-01'))}'>◀ 上个月</a>"
            f"<span class=cal-title>{first.year} 年 {first.month} 月</span>"
            f"<a class=btn href='{e(_cal_url(range='month', month=next_m, day=next_m + '-01'))}'>下个月 ▶</a>"
            f"<a class=btn href='{e(_cal_url(range='month', month=today.strftime('%Y-%m'), day=today.isoformat()))}'>回到今天</a>"
            f"</div><form method=get action='{e(url_for('/calendar'))}' class=cal-nav>"
            f"{hidden_filters}"
            f"<label class=meta>选月份 <input type=month name=month value='{e(cur_month)}'></label>"
            f"<button type=submit>切换</button></form></div>"
        )
    else:
        step = 7 if range_kind == "week" else 1
        prev_d = (picked_day - timedelta(days=step)).isoformat()
        next_d = (picked_day + timedelta(days=step)).isoformat()
        title_txt = (f"{first.isoformat()} ~ {(after - timedelta(days=1)).isoformat()}"
                     if range_kind == "week"
                     else f"{picked_day.isoformat()} 周{'一二三四五六日'[picked_day.weekday()]}")
        nav_bar = (
            f"<div class=cal-bar><div class=cal-nav>"
            f"<a class=btn href='{e(_cal_url(day=prev_d, month=prev_d[:7]))}'>◀ {'上一周' if step == 7 else '前一天'}</a>"
            f"<span class=cal-title>{e(title_txt)}</span>"
            f"<a class=btn href='{e(_cal_url(day=next_d, month=next_d[:7]))}'>{'下一周' if step == 7 else '后一天'} ▶</a>"
            f"<a class=btn href='{e(_cal_url(day=today.isoformat(), month=today.strftime('%Y-%m')))}'>回到今天</a>"
            f"</div><form method=get action='{e(url_for('/calendar'))}' class=cal-nav>"
            f"{hidden_filters}"
            f"<label class=meta>选日期 <input type=date name=day value='{e(picked_day.isoformat())}'></label>"
            f"<button type=submit>跳转</button></form></div>"
        )

    # Owner quick creation drawers (future event + fixed recurring schedule) pre-filled with picked_day
    cal_back = _cal_url()
    if cal_back.startswith(url_for("")):
        cal_back = cal_back[len(url_for("")):] or "/calendar"
    notice_html = f"<div class=notice>{notice}</div>" if notice else ""
    owner_actions = ""
    if owner and owner_csrf and not is_req:
        day_label = picked_day.isoformat()
        owner_actions = (
            "<div class=cal-actions>"
            f"<details class=edit><summary>＋ 在 {e(day_label)} 设定未来日程</summary>"
            f"{calendar_event_form(owner_csrf, projects=projects, default_date=day_label, back=cal_back)}"
            "</details>"
            f"<details class=edit><summary>＋ 设定固定日程（每日 / 每周 / 每月）</summary>"
            f"{schedule_create_form(owner_csrf, projects=projects, back=cal_back, default_start_date=day_label, compact=True)}"
            "</details></div>"
        )

    # Compact active fixed schedules drawer for owner convenience
    fixed_drawer = ""
    if not is_req and owner:
        sv = views.schedules(database, actor=actor, project_id=project)
        scheds = sv.get("schedules") or []
        if scheds:
            freq_zh = {"daily": "天", "weekly": "周", "monthly": "月"}
            s_rows = []
            for s in scheds[:20]:
                iv = s["interval_n"]
                unit = freq_zh.get(s["frequency"], s["frequency"])
                cad = f"每{' ' + str(iv) + ' ' if iv > 1 else ''}{unit} · {s['local_time']}"
                st = "<span class='wd-chip ok'>启用</span>" if s["active"] else "<span class=wd-chip>已停用</span>"
                btn = schedule_toggle_button(owner_csrf, s["id"], bool(s["active"]), back=cal_back) if owner_csrf else ""
                s_rows.append(
                    f"<div class=wd-row><div class=wd-body><div class=wd-t>{e(s['title'])} {st}</div>"
                    f"<div class=wd-m>{e(cad)} · 下次 {e(s['next_fire_local'].replace('T', ' '))}</div></div>"
                    f"<div class=wd-r>{btn}</div></div>"
                )
            fixed_drawer = (
                f"<details class=fold-list style='margin-top:14px'>"
                f"<summary>固定日程规则（{len(scheds)} 条 · 点此查看或启停）</summary>"
                + "".join(s_rows) + "</details>"
            )

    if range_kind == "month":
        headers = "".join(f"<div class=cal-head>周{w}</div>" for w in "一二三四五六日")
        pads_before = "<div class=cal-pad></div>" * first.weekday()
        cells, day = [], first
        while day < after:
            key = day.isoformat()
            info = weight.get(key)
            badge = (f"<span class='{'warn' if info['overloaded'] else 'meta'}'>负荷 {info['load']}</span>" if info else "")
            day_href = e(_cal_url(range="month", month=cur_month, day=key))
            items_html = _cal_cell_items(day, key, by_day.get(key, []), day_href)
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

        # Selected day focused agenda card right below the monthly grid
        picked_key = picked_day.isoformat()
        picked_items = sorted(by_day.get(picked_key, []), key=lambda x: (1 if x.get("state") == "DONE" else 0, x.get("at") or ""))
        picked_body = "".join(_cal_item_line(i) for i in picked_items) or "<div class=wd-m>这一天还没有安排，可在上方直接添加未来日程或固定日程。</div>"
        picked_card = (
            f"<section id=day-agenda class=wd-section style='margin-top:14px'><div class=wd-sec-head>"
            f"<span class='wd-n{' zero' if not picked_items else ''}'>{len(picked_items):02d}</span>"
            f"<h3>{e(picked_key)} 周{'一二三四五六日'[picked_day.weekday()]} 安排</h3>"
            f"<span class=wd-hint>点击上方日历任意日期可切换</span></div>"
            f"<div class='wd-row {'do' if picked_day == today else ''}'><div class=wd-body>{picked_body}</div></div></section>"
        )

        active_days = sum(1 for d in by_day.values() if d)
        total_items = sum(len(d) for d in by_day.values())
        totals = _spine_totals([(f"{first.month} 月有安排", f"{active_days} 天", ""), ("事项总数", total_items, "")])
        return _sheet_page("日历", "calendar", notice_html + head + nav_bar + form + owner_actions + grid + picked_card + fixed_drawer,
                           now, tz, dek=cal_sub, owner=owner, requester=is_req, spine_extra=totals)

    def _day_row(day, items_html, info):
        is_today = day == today
        has_items = bool(items_html)
        row_cls = ("warn" if info and info.get("overloaded")
                   else ("do" if is_today else ("" if has_items else "quiet-day")))
        load_meta = (f"<span class='wd-chip warn'>工作量 {info['load']}</span>" if info and info.get("overloaded")
                     else (f"<span class=wd-chip>工作量 {info['load']}</span>" if info and info.get("load") else ""))
        today_tag = " <span class='wd-chip do'>今天</span>" if is_today else ""
        day_href = e(_cal_url(day=day.isoformat(), month=day.strftime("%Y-%m")))
        key_html = f"<a href='{day_href}'><b>{e(day.isoformat())}</b> 周{'一二三四五六日'[day.weekday()]}</a>{today_tag} {load_meta}"
        body_html = items_html or "<div class=wd-m>这一天没有安排</div>"
        return (f"<div class='wd-row {row_cls}'>"
                f"<div class=wd-body><div class=wd-t>{key_html}</div>{body_html}</div></div>")

    rows_html = []
    day = first
    while day < after:
        key = day.isoformat()
        items_html = "".join(_cal_item_line(i) for i in by_day.get(key, []))
        rows_html.append(_day_row(day, items_html, weight.get(key)))
        day += timedelta(days=1)
    active_days = sum(1 for d in by_day.values() if d)
    total_items = sum(len(d) for d in by_day.values())
    range_zh = {"today": "单日", "week": "周视图", "month": "月历"}[range_kind]
    totals = _spine_totals([(f"{range_zh}有安排", f"{active_days} 天", ""), ("事项总数", total_items, "")])
    content = (f"<section class=wd-section><div class=wd-sec-head>"
               f"<span class=wd-n>{active_days:02d}</span><h3>{range_zh}</h3>"
               f"<span class=wd-hint>{total_items} 条日程</span></div>"
               + "".join(rows_html) + "</section>"
               if rows_html else '<p class=wd-empty>这段时间没有期限和提醒</p>')
    return _sheet_page("日历", "calendar", notice_html + head + nav_bar + form + owner_actions + content + fixed_drawer,
                       now, tz, dek=cal_sub, owner=owner, requester=is_req, spine_extra=totals)


# ------------------------------------------------------------------------------- Timeline
_TL_NOISE_KINDS = frozenset({"focus_set", "focus_cleared", "patched", "event_redacted", "event_revised"})


_TL_DAY_VISIBLE_CAP = 6


def _extract_session_repo(head: str) -> str:
    raw = str(head or "").strip()
    if raw.startswith("【") and "】" in raw:
        return raw[1:raw.index("】")].strip() or "未命名项目"
    return raw[:40] or "未命名项目"


def _timeline_feed_html(items: list[dict], tz: ZoneInfo, names: dict, owner_id: str | None, today: date) -> str:
    """Clean chronological day-by-day timeline feed with multi-level folding:
    1) Coding-progress heartbeats of a task on the same day collapse into 1 repo-grouped foldable card.
    2) Repeated updates of the same task/work-order on the same day fold under 1 card (latest on top).
    3) Busy days (>6 tasks) fold older tasks; days older than yesterday collapse by default."""
    if not items:
        return '<p class=wd-empty>这段时间没有记录</p>'
    short_names = _story_names(names, owner_id)

    def _classify(it: dict) -> tuple[str, str, str, bool, dict | None]:
        """Return (stripe_cls, badge_label, summary_line, is_noise, session_report_dict_or_None)."""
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
            to_st = it.get("to_state") or ""
            reason_s = (it.get("reason") or "").strip()
            if to_st == "READY" and ("待主人验收" in reason_s or "已完成汇报" in reason_s):
                return "ok", "待验收", reason_s, False, None
            if to_st == "READY" and ("未结单" in reason_s or "人工核对" in reason_s):
                return "warn", "待核对", reason_s, False, None
            if to_st == "READY" and "归位" in reason_s:
                return "", "归位待开工", reason_s, False, None
            zh = STATE_LABELS.get(to_st, to_st or "状态")
            cls = "ok" if to_st == "DONE" else ("bad" if to_st == "BLOCKED" else ("warn" if to_st == "WAITING" else "do"))
            return cls, zh, reason_s, False, None
        if kind == "created":
            return "do", "新建", (it.get("reason") or "").strip(), False, None
        if kind == "progress":
            handin = it.get("handin") or {}
            if handin:
                summary = handin.get("done") or handin.get("did") or ""
                return "ok", "交单汇报", _clip_sentence(summary, 200)[0], False, None
            pr = it.get("progress")
            if isinstance(pr, dict) and pr.get("head") and pr.get("session"):
                facts = dict((a, v) for a, v in (pr.get("facts") or []))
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
            summary = (pr.get("text") if isinstance(pr, dict) else "") or it.get("summary") or it.get("reason") or ""
            return "do", "进展", _clip_sentence(summary.strip(), 200)[0], False, None
        if kind == "handoff":
            f_who = _clean_display_name(names.get(it.get("from_actor"), it.get("from_actor") or ""))
            t_who = _clean_display_name(names.get(it.get("to_actor"), it.get("to_actor") or ""))
            arrow = f"交接：{f_who} → {t_who}" if (f_who or t_who) else "交接"
            note = arrow + (f" · {it['reason']}" if it.get("reason") else "")
            return "warn", "交接", _clip_sentence(note.strip(), 200)[0], False, None
        if kind == "responsibility_changed":
            who_to = short_names.get(it.get("to_actor"), _clean_display_name(names.get(it.get("to_actor"), it.get("to_actor") or "")))
            note = f"派给 {who_to}" + (f" · {it['reason']}" if it.get("reason") else "")
            return "warn", "派单", _clip_sentence(note.strip(), 180)[0], False, None
        if kind.startswith("deliverable_"):
            lbl = KIND_LABELS.get(kind, "交付")
            cls = "ok" if kind == "deliverable_accepted" else ("bad" if kind == "deliverable_rejected" else "do")
            note = " · ".join(x for x in (it.get("awaited") or "", it.get("reason") or "") if x)
            return cls, lbl, _clip_sentence(note, 180)[0], False, None
        if kind in ("dependency_added", "dependency_resolved"):
            cls = "ok" if kind == "dependency_resolved" else "warn"
            note = " · ".join(x for x in (it.get("awaited") or "", it.get("reason") or "") if x)
            return cls, KIND_LABELS.get(kind, kind), _clip_sentence(note, 180)[0], False, None
        if kind in ("approval_requested", "approval_decided", "human_action_requested", "human_action_responded"):
            return "warn", KIND_LABELS.get(kind, kind), _clip_sentence(it.get("reason") or "", 180)[0], False, None
        if kind in ("reminder_set", "reminder_cancelled"):
            return "", KIND_LABELS.get(kind, kind), _clip_sentence(it.get("reason") or "", 140)[0], True, None
        return "", KIND_LABELS.get(kind, kind), _clip_sentence(it.get("reason") or it.get("summary") or "", 180)[0], False, None

    # Group by local_date preserving newest-first order
    by_day: dict[str, list[dict]] = {}
    for it in items:
        dkey = it.get("local_date") or _local(it.get("at"), tz, "%Y-%m-%d")
        by_day.setdefault(dkey, []).append(it)

    chunks: list[str] = []
    sorted_days = sorted(by_day.keys(), reverse=True)
    for day_idx, dkey in enumerate(sorted_days):
        day_items = by_day[dkey]
        try:
            d_obj = date.fromisoformat(dkey)
            dow = "周" + "一二三四五六日"[d_obj.weekday()]
            rel = " · 今天" if d_obj == today else (" · 昨天" if d_obj == today - timedelta(days=1) else "")
        except ValueError:
            d_obj, dow, rel = None, "", ""

        # Step 1: Merge same-minute same-task bursts; collect noise & coding-progress session reports
        burst_entries: list[dict] = []
        noise_entries: list[dict] = []
        seen_burst: dict[tuple[str, str], dict] = {}
        for it in day_items:
            cls, badge, note, is_noise, sess_rep = _classify(it)
            hhmm = _local(it.get("at"), tz, "%H:%M")
            actor_raw = it.get("actor_id") or "agent-run"
            actor = short_names.get(actor_raw) or _clean_display_name(names.get(actor_raw, SYSTEM_NAMES.get(actor_raw, actor_raw)))
            entry = {
                "hhmm": hhmm, "task_id": it.get("task_id") or "", "title": it.get("title") or "",
                "cls": cls, "badge": badge, "note": note, "actor": actor,
                "sess_rep": sess_rep, "task_state": it.get("task_state") or "",
            }
            if is_noise:
                noise_entries.append(entry)
                continue
            bkey = (hhmm, entry["task_id"])
            prev = seen_burst.get(bkey)
            if prev is not None and entry["task_id"] and not entry["sess_rep"] and not prev["sess_rep"]:
                if entry["badge"] in ("完成", "取消", "阻塞", "交接", "待验收", "交单汇报") and prev["badge"] not in ("完成", "取消", "阻塞", "待验收"):
                    prev["badge"] = entry["badge"]
                    prev["cls"] = entry["cls"]
                elif entry["badge"] in ("进行中", "待开工") and prev["badge"] in ("进展", "新建"):
                    prev["badge"] = entry["badge"]
                    prev["cls"] = entry["cls"]
                # Drop redundant boilerplate "Agent 已完成汇报，待主人验收" when real hand-in summary is present.
                if prev["note"] == "Agent 已完成汇报，待主人验收" and entry["note"]:
                    prev["note"] = entry["note"]
                elif entry["note"] and entry["note"] != "Agent 已完成汇报，待主人验收" and entry["note"] not in prev["note"]:
                    prev["note"] = _clip_sentence((prev["note"] + " · " + entry["note"]).strip(" ·"), 240)[0]
            else:
                if not entry["sess_rep"]:
                    seen_burst[bkey] = entry
                burst_entries.append(entry)

        # Step 2: Group same-day entries by task_id (newest-first by latest event per task)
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

        def _clean_standing_title(title: str) -> str:
            if not str(title or "").endswith(" 开发进度"):
                return title
            base = re.sub(r"\s*\[[0-9a-fA-F]{6,10}\]", "", str(title)[:-5]).strip()
            return f"{_clean_display_name(base)} 开发进度"

        def _render_simple_entry(en: dict) -> str:
            t_title = _clean_standing_title(en["title"])
            tlink = f"<a href='{e(url_for('/task/' + en['task_id']))}'>{e(t_title)}</a>" if en["task_id"] else e(t_title)
            chip_cls = f" {en['cls']}" if en["cls"] else ""
            note_html = f"<div class=tl-note>{_md_inline(e(en['note']))}</div>" if en["note"] else ""
            return (
                f"<div class='tl-item{chip_cls}'>"
                f"<div class=tl-time>{e(en['hhmm'])}</div>"
                f"<div class=tl-main>"
                f"<div class=tl-head><span class='wd-chip{chip_cls}'>{e(en['badge'])}</span>{tlink}</div>"
                f"{note_html}"
                f"<div class=tl-sub>{e(en['actor'])}</div>"
                f"</div></div>"
            )

        def _is_standing_group(grp: list[dict]) -> bool:
            return bool(grp) and str(grp[0].get("title") or "").endswith(" 开发进度")

        def _render_task_group(grp: list[dict]) -> str:
            head = grp[0]
            is_stand = _is_standing_group(grp)
            clean_title = _clean_standing_title(head["title"]) if is_stand else head["title"]
            tlink = f"<a href='{e(url_for('/task/' + head['task_id']))}'>{e(clean_title)}</a>" if head["task_id"] else e(clean_title)
            sess_items = [x for x in grp if x.get("sess_rep")]
            # Pure or dominant coding-progress heartbeat stream -> fold by repo into 1 compact card
            is_dev_stream = bool(sess_items) and (is_stand or len(sess_items) >= 3 or (len(sess_items) == len(grp) and len(sess_items) >= 2))
            if is_dev_stream:
                repos: dict[str, dict] = {}
                for x in sess_items:
                    rep = x["sess_rep"]
                    rname = _extract_session_repo(rep.get("head") or "")
                    rg = repos.get(rname)
                    if rg is None:
                        rg = {"last": x["hhmm"], "first": x["hhmm"], "count": 0, "facts": [], "topic": "", "head": rep.get("head") or "", "note": x["note"]}
                        repos[rname] = rg
                    rg["first"] = x["hhmm"]
                    rg["count"] += 1
                    views._merge_facts(rg["facts"], rep.get("facts") or [])
                    if not rg["topic"] and rep.get("topic"):
                        rg["topic"] = rep["topic"]
                repo_names = list(repos.keys())
                preview = "、".join(repo_names[:4]) + (f" 等 {len(repo_names)} 个项目" if len(repo_names) > 4 else "")
                repo_rows = []
                for rname, rg in repos.items():
                    facts = dict((a, v) for a, v in rg["facts"])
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
                    # Clean repo header: drop ugly "· 会话 xxxxxxxx" noise on standing cards.
                    head_lbl = re.sub(r"\s*·\s*会话\s+[0-9a-fA-F-]+", "", rg["head"] or "").strip() or rname
                    repo_rows.append(
                        f"<div class=tl-sub-row><span class=t>{e(span)}</span>"
                        f"<b>{e(head_lbl)}</b> · {e(' · '.join(bits))}</div>"
                    )
                other_events = [x for x in grp if not x.get("sess_rep")]
                for x in other_events[:10]:
                    repo_rows.append(
                        f"<div class=tl-sub-row><span class=t>{e(x['hhmm'])}</span>"
                        f"<span class='wd-chip{' ' + x['cls'] if x['cls'] else ''}'>{e(x['badge'])}</span>"
                        f"{_md_inline(e(x['note']))}</div>"
                    )
                fold_html = (
                    f"<details class=tl-task-fold>"
                    f"<summary>按项目展开当天 {len(repo_names)} 个仓库摘要（共 {len(grp)} 次记录）</summary>"
                    f"<div class=tl-sub-list>{''.join(repo_rows)}</div></details>"
                )
                return (
                    f"<div class='tl-item'>"
                    f"<div class=tl-time>{e(head['hhmm'])}</div>"
                    f"<div class=tl-main>"
                    f"<div class=tl-head><span class='wd-chip'>开发进度</span>{tlink}"
                    f" <span class='wd-chip v'>{len(repo_names)} 个项目 · {len(grp)} 次</span></div>"
                    f"<div class=tl-note>涉及：{e(preview)}</div>"
                    f"<div class=tl-sub>{e(head['actor'])}</div>"
                    f"{fold_html}</div></div>"
                )

            # For real business tasks that already have business milestones, move raw auto-scraped session heartbeats into noise.
            non_sess = [x for x in grp if not x.get("sess_rep")]
            if non_sess and len(non_sess) < len(grp):
                for sx in grp:
                    if sx.get("sess_rep"):
                        noise_entries.append(sx)
                grp = non_sess
                head = grp[0]

            if len(grp) == 1:
                return _render_simple_entry(head)

            # Multi-update task on the same day: latest entry on top, remaining folded inside the card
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
            more_hint = f"<div class=tl-sub-row>另有 {len(rest) - 30} 条更早记录（点标题进任务详情）</div>" if len(rest) > 30 else ""
            fold_html = (
                f"<details class=tl-task-fold>"
                f"<summary>展开该任务当日其余 {len(rest)} 条动态</summary>"
                f"<div class=tl-sub-list>{''.join(sub_rows)}{more_hint}</div></details>"
            )
            return (
                f"<div class='tl-item{chip_cls}'>"
                f"<div class=tl-time>{e(head['hhmm'])}</div>"
                f"<div class=tl-main>"
                f"<div class=tl-head><span class='wd-chip{chip_cls}'>{e(head['badge'])}</span>{tlink}"
                f" <span class='wd-chip v'>当日 {len(grp)} 条</span></div>"
                f"{note_html}"
                f"<div class=tl-sub>{e(head['actor'])}</div>"
                f"{fold_html}</div></div>"
            )

        if not task_groups and not noise_entries:
            continue

        # Keep real business tasks front-and-center; fold standing dev-progress cards into their own drawer when business tasks exist.
        biz_groups = [g for g in task_groups if not _is_standing_group(g)]
        stand_groups = [g for g in task_groups if _is_standing_group(g)]
        if biz_groups:
            visible_groups = biz_groups[:_TL_DAY_VISIBLE_CAP]
            hidden_groups = biz_groups[_TL_DAY_VISIBLE_CAP:]
        else:
            visible_groups = stand_groups[:_TL_DAY_VISIBLE_CAP]
            hidden_groups = stand_groups[_TL_DAY_VISIBLE_CAP:]
            stand_groups = []

        main_html = "".join(_render_task_group(g) for g in visible_groups)
        overflow_html = ""
        if hidden_groups:
            overflow_html = (
                f"<details class=tl-day-more>"
                f"<summary>展开当日其余 {len(hidden_groups)} 项任务动态</summary>"
                f"<div class=tl-feed>{''.join(_render_task_group(g) for g in hidden_groups)}</div></details>"
            )
        stand_html = ""
        if stand_groups:
            stand_total = sum(len(g) for g in stand_groups)
            stand_html = (
                f"<details class=tl-day-more>"
                f"<summary>本地代码开发进度摘要（{len(stand_groups)} 个设备 · {stand_total} 次自动上报，已折叠）</summary>"
                f"<div class=tl-feed>{''.join(_render_task_group(g) for g in stand_groups)}</div></details>"
            )
        noise_html = ""
        if noise_entries:
            # Collapse repeated identical housekeeping audit entries (e.g. bulk record revisions/redactions).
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
            n_rows = "".join(_render_simple_entry(x) for x in grouped_noise[:30])
            noise_html = (
                f"<details class=tl-noise>"
                f"<summary>后台心跳与微调记录（{len(noise_entries)} 条，已折叠）</summary>"
                f"<div class=tl-feed>{n_rows}</div></details>"
            )
        day_body = (f"<div class=tl-feed>{main_html}</div>" if main_html else "") + overflow_html + stand_html + noise_html
        biz_total = sum(len(g) for g in (biz_groups or task_groups))
        biz_n = len(biz_groups) if biz_groups else len(task_groups)
        cnt_lbl = f"{biz_n} 项任务 · {biz_total} 条动态" if biz_total != biz_n else f"{biz_n} 条动态"
        is_recent_day = (d_obj is not None and d_obj >= today - timedelta(days=1)) or day_idx < 2
        if is_recent_day:
            chunks.append(
                f"<div class=tl-day-head>"
                f"<span class=tl-date>{e(dkey)}</span><span class=tl-dow>{e(dow + rel)}</span>"
                f"<span class=tl-cnt>{e(cnt_lbl)}</span></div>"
                f"{day_body}"
            )
        else:
            chunks.append(
                f"<details class=tl-day-fold>"
                f"<summary class=tl-day-head>"
                f"<span class=tl-date>{e(dkey)}</span><span class=tl-dow>{e(dow + rel)}</span>"
                f"<span class=tl-cnt>{e(cnt_lbl)} · 点击展开</span></summary>"
                f"{day_body}</details>"
            )
    return "".join(chunks) or '<p class=wd-empty>这段时间没有记录</p>'


def render_timeline(tasks, actor, database: str, now: str, *, range_kind: str = "week",
                    project: str | None = None, requester: str | None = None,
                    kind: str | None = None, view_mode: str = "feed", owner: bool = False) -> str:
    tz, names = _ctx(actor, database)
    range_kind = range_kind if range_kind in ("today", "week", "month") else "week"
    view_mode = view_mode if view_mode in ("feed", "tasks") else "feed"
    kind_group = kind if kind in {k for k, _ in TIMELINE_KIND_FILTERS if k} else None
    first, after = range_window(range_kind, now, tz)
    tl = views.timeline(database, actor=actor, start=_utc(first, tz), end=_utc(after, tz),
                        project_id=project, requester_id=requester, kind_group=kind_group)
    today = _today(now, tz)
    head = _pills("/timeline", range_kind, (("today", "今天"), ("week", "本周"), ("month", "本月")),
                  {"project": project, "requester": requester, "kind": kind_group or "", "view": view_mode})
    mode_q = {k: v for k, v in (("range", range_kind), ("project", project or ""),
                                ("requester", requester or ""), ("kind", kind_group or "")) if v}
    mode_links = []
    for mv, ml in (("feed", "按时间流"), ("tasks", "按任务串线")):
        href = url_for("/timeline?" + urlencode({**mode_q, "view": mv}))
        mode_links.append(f"<a href='{e(href)}' class='{'on' if view_mode == mv else ''}'>{ml}</a>")
    mode_bar = f"<div class=pills>{''.join(mode_links)}</div>"
    top_bar = f"<div class=tl-bar>{head}{mode_bar}</div>"
    form = _filters("/timeline", actor, database,
                    {"project": project, "requester": requester, "kind": kind_group or ""},
                    {"range": range_kind, "view": view_mode}, kind_options=TIMELINE_KIND_FILTERS)
    if view_mode == "tasks":
        sections = "".join(_line_card(dict(line, owner_id=actor.principal_id), tz, names) for line in tl["lines"])
        content = f"<div class=lines>{sections}</div>" if sections else '<p class=wd-empty>这段时间没有记录</p>'
        dek = "按任务归档回顾每件事的来龙去脉"
    else:
        content = _timeline_feed_html(tl["items"], tz, names, actor.principal_id, today)
        dek = "按日期与时间先后展示关键动态，自动合并同批操作并折叠后台微调"
    body = top_bar + form + content
    is_req = actor.role == "requester"
    totals = _spine_totals([("动态数", len(tl["items"]), ""), ("涉及任务", len(tl["lines"]), "")])
    return _sheet_page("时间线", "timeline", body, now, tz, dek=dek,
                       owner=owner, requester=is_req, spine_extra=totals)


RUN_KIND_LABELS = {"agent_handoff": "交接后自动执行", "responsibility_changed": "指派后自动执行",
                   "human_action_completed": "答复后续跑", "approval_decided": "审批后续跑", "user_message": "收到消息后执行"}
RUN_STATUS_LABELS = {"completed": "已结单", "unknown": "没有结单，待核对", "failed": "失败"}
SYSTEM_NAMES = {"workbench-system": "工作台系统", "agent-run": "Agent"}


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
    if len(stages) > 1:  # a bookmark saved alongside another change is part of that change
        stages = [x for x in stages if x.get("kind") != "checkpoint_saved"] or stages
    labels = [_stage_label(x, names) for x in stages]
    out = []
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
    detail = (f"<details class=fold-list><summary>原始输出</summary><div class=meta>{e(rep['detail'])}</div></details>"
              if rep.get("detail") else "")
    return head + topic + "".join(facts) + detail


def _short(text: str, n: int = 60) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n] + "…"


_CLIENT_NAME = re.compile(
    r"^(?:.*?\(([A-Za-z][\w-]*)\)|([A-Za-z][\w-]*(?:\s+[A-Za-z][\w-]*)*))\s*·\s*(.+?)(?:\s*\[[0-9a-f]{6,16}\])?$"
)
_FINGERPRINT_TAIL = re.compile(r"\s*\[[0-9a-f]{6,16}\]$")


def _clean_display_name(name: str | None) -> str:
    """Strip trailing '[8-hex]' device fingerprint noise for table/card display."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    m = _CLIENT_NAME.match(raw)
    if m:
        client = m.group(1) or m.group(2)
        return f"{m.group(3)} 的 {client}"
    return _FINGERPRINT_TAIL.sub("", raw)


def _story_names(names: dict, owner_id: str | None) -> dict:
    """Short names for prose: 'Antigravity (agy) · WorkstationA [a1b2c3d4]' -> 'WorkstationA 的 agy',
    'Claude Code · Desktop [b9a11526]' -> 'Desktop 的 Claude Code', the owner -> '你'."""
    out = {}
    for pid, name in names.items():
        name = str(name or pid)
        m = _CLIENT_NAME.match(name)
        if m:
            client = m.group(1) or m.group(2)
            out[pid] = f"{m.group(3)} 的 {client}"
        else:
            m2 = re.match(r"^.+\(([A-Za-z][\w-]*)\)$", name)
            out[pid] = m2.group(1) if m2 else _FINGERPRINT_TAIL.sub("", name)
    if owner_id:
        out[owner_id] = "你"
    return out


def _with_short_names(text: str, names: dict, short: dict) -> str:
    for pid, full in sorted(names.items(), key=lambda kv: -len(str(kv[1] or ""))):
        if full and short.get(pid) and full != short[pid]:
            text = text.replace(str(full), short[pid])
    return text


def _sp(name: str) -> str:
    """"agy 接单" but "你接单": a space only after a Latin-script name."""
    return f"{name} " if name and name[-1].isascii() else name


def _sentence(st: dict, names) -> str:
    """One event as a plain sentence; empty for bookkeeping that the reader does not need."""
    who = names.get(st.get("who")) or SYSTEM_NAMES.get(st.get("who"), st.get("who") or "")
    to = names.get(st.get("to_actor"), st.get("to_actor") or "")
    frm = names.get(st.get("from_actor"), st.get("from_actor") or "")
    kind, reason = st.get("kind"), st.get("reason") or ""
    if st.get("type") == "agent_run":
        return ""
    if kind == "created":
        return f"{_sp(who)}建了这张任务"
    if kind == "responsibility_changed":
        return f"指派给 {to}" if to else "调整了委托"
    if kind == "executor_accepted":
        return f"{_sp(who)}接单开工"
    if kind == "handoff":
        return f"由 {frm} 交给 {to}"
    if kind == "dependency_added":
        return f"开始等：{_short(st.get('awaited') or reason, 50)}"
    if kind == "dependency_resolved":
        return "等的事有了结果"
    if kind == "delegate_completed":
        return "委派出去的子任务做完了，回来继续"
    if kind == "human_action_requested":
        return f"{_sp(who)}问你：{_short(reason, 50)}"
    if kind == "human_action_responded":
        return f"{_sp(who)}回复了"
    if kind == "approval_requested":
        return f"{_sp(who)}申请审批：{_short(reason, 50)}"
    if kind == "approval_decided":
        return _short(reason, 50) or "审批有了结论"
    if kind in ("deliverable_submitted", "deliverable_registered"):
        return f"{_sp(who)}交付了「{_short(st.get('awaited') or reason, 40)}」"
    if kind == "deliverable_accepted":
        return "交付验收通过"
    if kind in ("deliverable_rejected", "deliverable_review_required", "rework_requested"):
        return f"退回返工：{_short(reason, 50)}"
    if kind == "progress":
        return f"{_sp(who)}汇报：{_short(st.get('said'), 70)}" if st.get("said") else ""
    if kind == "state_changed":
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
    return ""


def _day_story(day: dict, full_names, tz, owner_id=None) -> str:
    """A day of one task told in a few plain sentences (events), plus one paragraph per coding session."""
    names = _story_names(full_names, owner_id)
    parts, last_min = [], None
    for s in day["steps"]:
        said = []
        kinds = {st.get("kind") for st in s["stages"]}
        for st in s["stages"]:
            if st.get("kind") == "handoff" and "created" in kinds:
                continue  # folded into "X 派给 Y" below
            text = _sentence(st, names)
            if st.get("kind") == "created":
                ho = next((x for x in s["stages"] if x.get("kind") == "handoff"), None)
                if ho:
                    text = f"{names.get(ho.get('from_actor'), ho.get('from_actor'))} 派了这张任务给 "                            f"{names.get(ho.get('to_actor'), ho.get('to_actor'))}"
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
    sessions: dict = {}
    for s in day["steps"]:
        for rep in s.get("reports") or []:
            if not rep.get("head"):
                continue
            proj = rep["head"].split("】")[0].lstrip("【")
            bm = re.search(r"分支 (\S+)", rep["head"])
            g = sessions.setdefault(proj, {"first": s["at"], "last": s.get("until") or s["at"], "n": 0,
                                           "facts": [], "topic": "", "who": s["actor_id"], "branch": ""})
            g["branch"] = g["branch"] or (bm.group(1) if bm else "")
            g["last"] = s.get("until") or s["at"]
            g["n"] += sum(1 for x in s["stages"] if x.get("kind") == "progress") or 1
            from .views import _merge_facts
            _merge_facts(g["facts"], rep.get("facts") or [])
            g["topic"] = rep.get("topic") or g["topic"]
    paras = []
    for head, g in sessions.items():
        facts = dict((a, v) for a, v in g["facts"])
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
            bits.append(f"检查 {len(checks_ok)} 项通过" + (f"、{len(checks_bad)} 项失败" if checks_bad else ""))
        if facts.get("当前焦点"):
            bits.append(f"最后在：{e(_short(facts['当前焦点'][-1], 50))}")
        paras.append("<p class=story>" + "。".join(bits) + "。</p>")
    events = f"<p class=story>{e('；'.join(parts))}。</p>" if parts else ""
    return events + "".join(paras)


_PROBLEM_KINDS = ("deliverable_rejected", "deliverable_review_required", "rework_requested")
_RESULT_KINDS = ("deliverable_submitted", "deliverable_registered", "deliverable_accepted",
                 "delegate_completed", "dependency_resolved", "approval_decided", "human_action_responded")


def _bucket(st: dict, text: str) -> str:
    """Which of the five digest rows an event sentence belongs to."""
    kind, to_state, reason = st.get("kind"), st.get("to_state"), st.get("reason") or ""
    if kind in _PROBLEM_KINDS or to_state == "BLOCKED" or (to_state == "READY" and ("超时" in reason or "未结单" in reason)):
        return "problem"
    if kind == "progress" and (st.get("said") or "").startswith("自动执行结束"):
        return "problem" if "没有结单" in st["said"] else ""
    if kind in _RESULT_KINDS or to_state in ("DONE", "CANCELLED") or (
            to_state in ("READY", "WAITING") and ("完成汇报" in reason or "验收" in reason)):
        return "result"
    return "did"


def _row(label: str, text: str, empty: str = "") -> str:
    if not text and not empty:
        return ""
    if not text:
        body = f"<span class=muted>{e(empty)}</span>"
    elif len(text) > 260:
        body = f"<details class=fold-list><summary>{e(text[:140])}…</summary><div>{e(text)}</div></details>"
    else:
        body = e(text)
    return f"<dt>{label}</dt><dd>{body}</dd>"


def _chain(items: list[str], keep: int = 4) -> str:
    items = list(dict.fromkeys(i for i in items if i))
    if len(items) > keep:
        items = items[:1] + ["…"] + items[-(keep - 1):]
    return " → ".join(items)


def _day_digest(day: dict, line: dict, full_names, tz, owner_id=None, latest: bool = False) -> str:
    """The day at a glance, five fixed rows: 做了什么 / 为什么 / 遇到问题 / 结果 / 停在. Coding sessions
    get the same five rows per project. Everything else lives in the folded detail."""
    names = _story_names(full_names, owner_id)
    h = day.get("handin")
    if h:  # the Agent's own hand-in report: shown as written, the rules below are only the fallback
        who = names.get(h.get("who")) or h.get("who") or ""
        if latest:
            state = STATE_LABELS.get(line.get("state"), line.get("state") or "")
            stop = h.get("stuck") or h.get("next") or ""
            stop = f"{state}：{stop}" if stop else state
        else:
            stop = h.get("stuck") or h.get("next") or ""
        return (f"<div class=digest-head><span class=muted>{e(who)} {_local(h['at'], tz, '%H:%M')} 交单汇报</span></div>"
                "<dl class=digest>" + _row("做了什么", h.get("did", "")) + _row("为什么", _short(h.get("why", ""), 80))
                + _row("遇到问题", h.get("trouble", "")) + _row("结果", h.get("done", ""), "还没有")
                + _row("停在", stop) + "</dl>")
    did, problems, results, why = [], [], [], ""
    for s in day["steps"]:
        kinds = {st.get("kind") for st in s["stages"]}
        for st in s["stages"]:
            if st.get("kind") == "handoff" and "created" in kinds:
                continue
            if st.get("kind") in ("created", "responsibility_changed", "handoff") and not why and st.get("reason"):
                why = st["reason"].split("；")[0]
            if st.get("kind") == "progress" and (st.get("said") or "").startswith("自动执行结束"):
                cause = st["said"].split("：", 1)[1] if "：" in st["said"] else ""
                if "没有结单" in st["said"]:
                    problems.append(f"自动执行没结单{('：' + cause) if cause else ''}")
                continue
            text = _sentence(st, names)
            if st.get("kind") == "created":
                ho = next((x for x in s["stages"] if x.get("kind") == "handoff"), None)
                if ho:
                    text = f"{names.get(ho.get('from_actor'), ho.get('from_actor'))} 派单给 {names.get(ho.get('to_actor'), ho.get('to_actor'))}"
            if not text:
                continue
            text = _with_short_names(text, full_names, names)
            {"problem": problems, "result": results, "did": did}.get(_bucket(st, text), []).append(text)
    if any("：" in p for p in problems):  # a concrete cause makes the generic note redundant
        problems = [p for p in problems if "没做完就退出" not in p]
    if latest:
        state = STATE_LABELS.get(line.get("state"), line.get("state") or "")
        stop = f"{state}{('：' + line['next_action']) if line.get('next_action') else ''}"
    else:
        stop = (did + results + problems)[-1] if (did or results or problems) else ""
    out = ""
    if did or problems or results:
        out += ("<dl class=digest>" + _row("做了什么", _chain(did)) + _row("为什么", _short(why, 80))
                + _row("遇到问题", "；".join(dict.fromkeys(problems))) + _row("结果", "；".join(dict.fromkeys(results)), "还没有")
                + _row("停在", stop) + "</dl>")
    sessions: dict = {}
    for s in day["steps"]:
        for rep in s.get("reports") or []:
            if not rep.get("head"):
                continue
            proj = rep["head"].split("】")[0].lstrip("【")
            bm = re.search(r"分支 (\S+)", rep["head"])
            g = sessions.setdefault(proj, {"first": s["at"], "last": s.get("until") or s["at"], "facts": [],
                                           "topic": "", "commit": "", "branch": ""})
            g["branch"] = g["branch"] or (bm.group(1) if bm else "")
            g["last"] = s.get("until") or s["at"]
            views._merge_facts(g["facts"], rep.get("facts") or [])
            g["topic"] = rep.get("topic") or g["topic"]
            g["commit"] = rep.get("commit") or g["commit"]
    def _render_session(proj: str, g: dict) -> str:
        facts = dict((a, v) for a, v in g["facts"])
        span = _local(g["first"], tz, "%H:%M")
        if _local(g["last"], tz, "%H:%M") != span:
            span += f"–{_local(g['last'], tz, '%H:%M')}"
        done = facts.get("完成步骤") or []
        files = (facts.get("已修改") or []) + (facts.get("发起文件编辑") or [])
        did_s = "；".join(_short(x, 30) for x in done[-2:]) + (f" 等 {len(done)} 件" if len(done) > 2 else "")
        if not did_s and files:
            did_s = f"改了 {len(files)} 处文件"
        ok, bad = facts.get("检查通过") or [], facts.get("检查失败") or []
        res = [x for x in (f"提交 {_short(g['commit'], 60)}" if g["commit"] else "",
                           f"检查 {len(ok)} 项通过" if ok else "",
                           f"动了 {len(files)} 处文件" if files and done else "") if x]
        branch = f" · {g['branch']}" if g["branch"] else ""
        return (f"<div class=digest-head><b>{e(proj)}</b>{e(branch)} <span class=muted>{span}</span></div>"
                "<dl class=digest>" + _row("做了什么", did_s)
                + _row("遇到问题", "检查失败：" + "、".join(bad[:3]) if bad else "")
                + _row("结果", "；".join(res), "还没有")
                + _row("停在", _short((facts.get("当前焦点") or [""])[-1], 80)) + "</dl>")

    ordered_sessions = sorted(sessions.items(), key=lambda kv: kv[1].get("last") or "", reverse=True)
    for proj, g in ordered_sessions[:2]:
        out += _render_session(proj, g)
    if len(ordered_sessions) > 2:
        rest = ordered_sessions[2:]
        preview = "、".join(p for p, _ in rest[:4]) + (" 等" if len(rest) > 4 else "")
        out += (f"<details class=fold-list><summary>展开当日其余 {len(rest)} 个子项目（{e(preview)}）</summary>"
                + "".join(_render_session(p, g) for p, g in rest) + "</details>")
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
            sums += f"<div class=meta>另有 {len(s['summaries']) - 3} 条进展（点进任务查看详情）</div>"
        when = _local(s["at"], tz, "%H:%M")
        if s.get("until") and _local(s["until"], tz, "%H:%M") != when:
            when += f"–{_local(s['until'], tz, '%H:%M')}"
        return (f"<li class=step><span class=when>{when}</span>{stages}"
                f"{reps}{sums}<div class=meta>{e(who)}{' · ' + reasons if reasons else ''}{src}</div></li>")
    def render_day(d):
        day_steps = list(reversed(d["steps"]))
        detail = "".join(step(x) for x in day_steps[:40])
        latest = d is line["days"][-1]
        return (f"<li class=day><b>{e(d['date'][5:])}</b>"
                f"{_day_digest(d, line, names, tz, line.get('owner_id'), latest)}"
                f"<details class=fold-list><summary>明细 {len(day_steps)} 步</summary>"
                f"{_day_story(d, names, tz, line.get('owner_id'))}<ul>{detail}</ul></details></li>")
    rev_days = list(reversed(line["days"]))
    latest_day_html = render_day(rev_days[0]) if rev_days else ""
    earlier_days_html = ""
    if len(rev_days) > 1:
        older = rev_days[1:]
        older_span = (older[-1]["date"][5:] if len(older) == 1
                      else f"{older[-1]['date'][5:]} → {older[0]['date'][5:]}")
        earlier_days_html = (
            f"<details class=fold-list style='margin-top:8px'>"
            f"<summary>展开更早的 {len(older)} 天记录（{e(older_span)}）</summary>"
            f"<ol>{''.join(render_day(d) for d in older)}</ol></details>"
        )
    first, last = _local(line["first_at"], tz, "%m-%d"), _local(line["last_at"], tz, "%m-%d")
    span = first if first == last else f"{first} → {last}"
    earlier = " · 接着更早的记录" if line["earlier"] else ""
    state = STATE_LABELS.get(line.get("state"), line.get("state") or "")
    total_steps = sum(len(d["steps"]) for d in line["days"])
    sub_projects = list(dict.fromkeys(
        _extract_session_repo(rep.get("head") or "")
        for d in line["days"] for s in d["steps"] for rep in (s.get("reports") or []) if rep.get("head")
    ))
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
_PROJ_VISIBLE_CAP = 6
_PROJ_STATE_ORDER = {"BLOCKED": 0, "DOING": 1, "WAITING": 2, "READY": 3, "INBOX": 4, "DONE": 5, "CANCELLED": 6}
_PROJ_STATE_CHIP = {
    "BLOCKED": "bad",
    "DOING": "do",
    "READY": "do",
    "WAITING": "warn",
    "DONE": "ok",
    "CANCELLED": "",
    "INBOX": "",
}


def render_projects(tasks, actor, database: str, now: str, *, project: str | None = None,
                    requester: str | None = None, owner: bool = False,
                    owner_csrf: str = "", notice: str = "", show_done: bool = False) -> str:
    tz, names = _ctx(actor, database)
    pool = views.projects(database, actor=actor, project_id=project, requester_id=requester)["projects"]

    def _task_row(t):
        st = t.get("state") or ""
        st_cls = _PROJ_STATE_CHIP.get(st, "")
        st_lbl = STATE_LABELS.get(st, st)
        exec_name = _clean_display_name(names.get(t.get("executor_id"), t.get("executor_id") or ""))
        due_txt = t.get("official_due_local") or (_local(t["official_due_at"], tz, "%m-%d") if t.get("official_due_at") else "")
        due_chip = f"<span class='wd-chip warn'>官方 {e(due_txt)}</span>" if due_txt else ""
        exec_html = f"<span class=proj-exec>{e(exec_name)}</span>" if exec_name else ""
        return (
            f"<div class=proj-item>"
            f"<div class=proj-item-t><a href='{e(url_for('/task/' + t['id']))}'>{e(t['title'])}</a></div>"
            f"<div class=proj-item-r>{due_chip}{exec_html}<span class='wd-chip {st_cls}'>{e(st_lbl)}</span></div>"
            f"</div>"
        )

    def _tbl(task_rows):
        return "<div class=proj-list>" + "".join(_task_row(t) for t in task_rows) + "</div>"

    def card(p, *, span_full: bool = False):
        done, total = p["progress"]["done"], p["progress"]["total"]
        pct = int(100 * done / total) if total else 0
        counts = " · ".join(f"{STATE_LABELS.get(k, k)} {v}" for k, v in sorted(p["counts"].items()))
        due_bit = f" · 最近官方期限 {_local(p['next_official_due'], tz, '%m-%d')}" if p["next_official_due"] else ""

        all_tasks = list(p["tasks"])
        open_tasks = sorted(
            [t for t in all_tasks if t.get("state") not in ("DONE", "CANCELLED")],
            key=lambda t: (_PROJ_STATE_ORDER.get(t.get("state", ""), 9), t.get("official_due_at") or "9999", t.get("title") or ""),
        )
        closed_tasks = [t for t in all_tasks if t.get("state") in ("DONE", "CANCELLED")]

        visible_open = open_tasks[:_PROJ_VISIBLE_CAP]
        overflow_open = open_tasks[_PROJ_VISIBLE_CAP:]

        if visible_open:
            table = _tbl(visible_open)
        elif closed_tasks:
            table = '<p class="empty">当前没有未完成任务</p>'
        else:
            table = '<p class="empty">没有任务</p>'

        more_html = ""
        if overflow_open:
            more_html = (f"<details class=proj-fold><summary>展开其余 {len(overflow_open)} 条未完成任务</summary>"
                         f"{_tbl(overflow_open)}</details>")

        done_html = ""
        if closed_tasks:
            open_attr = " open" if show_done else ""
            done_html = (f"<details class=proj-fold{open_attr}><summary>显示已完成 / 已取消项（{len(closed_tasks)}）</summary>"
                         f"{_tbl(closed_tasks)}</details>")

        blocked = f" · <span class=warn>阻塞 {p['blocked']}</span>" if p["blocked"] else ""
        goal = f"<div class=meta>目标：{e(p['goal'])}</div>" if p.get("goal") else ""
        st_lbl = PROJECT_STATE_LABELS.get(p.get("state"), p.get("state", ""))
        st_tag = f"<span class=tag>{e(st_lbl)}</span>" if p.get("id") and st_lbl else ""
        edit = project_edit_form(owner_csrf, p, back="/projects") if (owner_csrf and p.get("id")) else ""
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
        return (f"<section class='{card_cls}'><h2>{st_tag}{e(p['title'])}</h2>{goal}"
                f"<div class=meta>进度 {done}/{total}{due_bit}{blocked}</div>"
                f"<div class=bar><i style='width:{pct}%'></i></div><div class=meta>{counts}</div>"
                f"{table}{foot_html}</section>")

    def _card_weight(p):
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
                w += sum(1.35 for _ in closed_tasks)
        return w

    def _render_grid(items, *, extra_style: str = ""):
        named = sorted(
            [p for p in items if p.get("id")],
            key=lambda p: (-_card_weight(p), p.get("title") or ""),
        )
        unassigned = [p for p in items if not p.get("id")]
        style_attr = f" style='{extra_style}'" if extra_style else ""
        # Pair similar-height projects side-by-side in equal-height rows (align-items:stretch);
        # if an odd count leaves a trailing lone project card, let it span full width cleanly.
        odd_tail = len(named) % 2 == 1
        named_html = "".join(
            card(p, span_full=(odd_tail and idx == len(named) - 1))
            for idx, p in enumerate(named)
        )
        inner = named_html + "".join(card(p) for p in unassigned)
        return f"<div class=proj-grid{style_attr}>{inner}</div>"

    extra_q = {"show_done": "1"} if show_done else {}
    form = _filters("/projects", actor, database, {"project": project, "requester": requester}, extra_q)
    toggle_q = {k: v for k, v in (("project", project or ""), ("requester", requester or ""),
                                  ("show_done", "" if show_done else "1")) if v}
    toggle_href = url_for("/projects" + (f"?{urlencode(toggle_q)}" if toggle_q else ""))
    toggle_btn = f"<a class=btn href='{e(toggle_href)}'>{'隐藏已完成任务' if show_done else '显示全部已完成项'}</a>"
    bar = f"<div class=proj-bar>{form}{toggle_btn}</div>"

    create = project_create_form(owner_csrf, back="/projects") if owner_csrf else ""
    # Default: active/paused live in the main grid; standing dev-progress and done/cancelled fold away.
    # The filter stays authoritative: if the owner has picked a specific project, show whatever matched.
    def _is_closed(p):
        return p.get("state") in ("done", "cancelled")

    def _is_standing_project(p):
        if not p.get("id"):
            return False
        if (p.get("title") or "").strip() == "开发进度":
            return True
        ts = p.get("tasks") or []
        return bool(ts) and all((t.get("title") or "").strip().endswith("开发进度") for t in ts)

    if project:
        active_pool, standing_pool, closed_pool = pool, [], []
    else:
        closed_pool = [p for p in pool if _is_closed(p)]
        standing_pool = [p for p in pool if not _is_closed(p) and _is_standing_project(p)]
        active_pool = [p for p in pool if not _is_closed(p) and not _is_standing_project(p)]
    active_html = (_render_grid(active_pool) if active_pool else '<p class="empty">没有进行中的项目</p>')
    standing_html = ""
    if standing_pool:
        standing_html = (f"<details class='owner' style='margin-top:12px'>"
                         f"<summary>开发进度卡（{len(standing_pool)} 个项目，已折叠）</summary>"
                         f"{_render_grid(standing_pool, extra_style='margin-top:8px')}</details>")
    closed_html = ""
    if closed_pool:
        closed_html = (f"<details class='owner' style='margin-top:12px'>"
                       f"<summary>已完成/已取消的项目（{len(closed_pool)}）</summary>"
                       f"{_render_grid(closed_pool, extra_style='margin-top:8px')}</details>")
    body = notice + create + bar + active_html + standing_html + closed_html
    totals = _spine_totals([("进行/活跃", len(active_pool), ""), ("已完成/取消", len(closed_pool), "")])
    return _sheet_page("项目池", "projects", body, now, tz,
                       dek="每个项目默认只显示前 6 条未完成任务，已完成项默认折叠隐藏", owner=owner, spine_extra=totals)


# ------------------------------------------------------------------------------ Schedules & Watches
def render_schedules(tasks, actor, database: str, now: str, *, project: str | None = None,
                     owner: bool = False, owner_csrf: str = "", notice: str = "") -> str:
    tz, _ = _ctx(actor, database)
    data = views.schedules(database, actor=actor, project_id=project)
    projects = _workspace_projects(database, actor.workspace_id, project)
    proj_map = dict(projects)

    def sched_card(s):
        tpl = s.get("template") or {}
        n = s.get("interval_n") or 1
        # Plain-Chinese cadence: n=1 → "每天/每周/每月 HH:MM"; n>1 → "每 N 天/周/月 HH:MM"
        unit = {"daily": "天", "weekly": "周", "monthly": "月"}.get(s["frequency"], s["frequency"])
        cadence = f"每 {n} {unit}" if n > 1 else FREQ_LABELS.get(s["frequency"], s["frequency"])
        st_tag = f"<span class='tag {'ok' if s['active'] else ''}'>{'启用' if s['active'] else '停用'}</span>"
        used = s["occurrences"]
        if s.get("max_occurrences"):
            run_line = f" · 已触发 {used}/{s['max_occurrences']} 次（还剩 {max(0, s['max_occurrences'] - used)} 次）"
        else:
            run_line = f" · 已触发 {used} 次"
        proj_line = f" · 项目 {e(proj_map.get(tpl.get('project_id'), tpl.get('project_id')))}" if tpl.get("project_id") else ""
        btn = schedule_toggle_button(owner_csrf, s["id"], bool(s["active"]), back="/schedules") if owner_csrf else ""
        return (f"{st_tag}<b>{e(s['title'])}</b>"
                f"<div class=meta>{e(cadence)} {e(s['local_time'])} · 下次 {e(s['next_fire_local'])}"
                f"{run_line}{proj_line}</div>{btn}")

    def watch_card(w):
        k = WATCH_KIND_LABELS.get(w["source_kind"], w["source_kind"])
        tlink = f"<a href='{e(url_for('/task/' + w['task_id']))}'>{e(w.get('task_title') or w['task_id'])}</a> · " if w.get("task_id") else ""
        btn = (watch_cancel_button(owner_csrf, w["id"], w.get("task_id"), w.get("task_version"), back="/schedules")
               if owner_csrf and w["status"] == "watching" else "")
        return (f"{tlink}{e(k)} · {e(w['target_ref'])}"
                f"<div class=meta>期望 {e(w['expected_value'])} · 当前 {e(w.get('last_observed_value') or '未观测')}"
                f" · {e(w['status'])}</div>{btn}")

    create_forms = ""
    if owner_csrf:
        with closing(connect(database)) as conn:
            open_tasks = [(r[0], r[1]) for r in conn.execute(
                "SELECT id, title FROM tasks WHERE workspace_id=? AND state NOT IN ('DONE','CANCELLED') ORDER BY updated_at DESC, title LIMIT 100",
                (actor.workspace_id,))]
        create_forms = schedule_create_form(owner_csrf, projects, back="/schedules")
        if open_tasks:
            create_forms += watch_create_form(owner_csrf, open_tasks, back="/schedules")

    proj_opts = "".join(f"<option value='{e(pid)}'{' selected' if project == pid else ''}>{e(pt)}</option>" for pid, pt in projects)
    filt = f"<form class=filters method=get action='{e(url_for('/schedules'))}'><label>项目 <select name=project><option value=''>全部</option>{proj_opts}</select></label><button type=submit>筛选</button></form>"
    body = (f"{notice}{create_forms}{filt}"
            f"<div class=grid><section><h2>周期任务规则</h2>{_list(data['schedules'], sched_card, empty='还没有周期任务')}</section>"
            f"<section><h2>外部监控</h2>{_list(data['watches'], watch_card, empty='还没有外部监控')}</section></div>")
    active_sch = sum(1 for s in data["schedules"] if s.get("active"))
    active_w = sum(1 for w in data["watches"] if w.get("status") == "watching")
    totals = _spine_totals([("启用周期", active_sch, ""), ("外部监控", active_w, "")])
    return _sheet_page("周期与监控", "schedules", body, now, tz,
                       dek="周期规则与外部 GitHub CI/PR 监控", owner=owner, spine_extra=totals)


# ----------------------------------------------------------------------------------- Life
def render_life(actor, database: str, now: str, adapter, *, owner: bool = False) -> str:
    """Owner only. Shows Facetide's confirmed state as Facetide reports it; WorkBench keeps no copy
    beyond the adapter's display cache."""
    with closing(connect(database)) as conn:
        if SqliteTaskService._role(conn, actor) != "owner":
            raise Forbidden("the life view is for the workspace owner only")
    tz, _ = _ctx(actor, database)
    state = adapter.summary() if adapter else {"status": "not_configured", "summary": None, "fetched_at": None}
    status = state["status"]
    notes = {"fresh": "", "stale": f"Facetide 暂时连不上，显示 {_local(state['fetched_at'], tz)} 的数据",
             "unavailable": "Facetide 暂时连不上，还没有可显示的数据", "not_configured": "还没有接入 Facetide"}
    s = state.get("summary")
    if not s:
        body = f'<section><p class="empty">{notes[status]}</p></section>'
        return _sheet_page("生活", "life", body, now, tz, dek="来源：Facetide（只读）", owner=owner)
    latest, previous = s.get("latest"), s.get("previous")
    scale = s.get("score_scale") or {"min": 0, "max": 10}
    domain_names = {d["domain_id"]: d["name"] for d in s.get("domains", [])}
    fmt = lambda v: "—" if v is None else f"{v:g}"

    def score_rows():
        out = []
        for d in s.get("domains", []):
            now_v = latest["domain_scores"].get(d["domain_id"]) if latest else None
            prev_v = previous["domain_scores"].get(d["domain_id"]) if previous else None
            delta = "" if now_v is None or prev_v is None else (
                f"<span class='{'ok' if now_v > prev_v else 'warn' if now_v < prev_v else 'meta'}'>"
                f"{'+' if now_v > prev_v else ''}{now_v - prev_v:g}</span>")
            span = (scale["max"] - scale["min"]) or 1
            pct = 0 if now_v is None else int(100 * (now_v - scale["min"]) / span)
            out.append(f"<tr><td>{e(d['name'])}</td><td style='width:40%'><div class=bar><i style='width:{pct}%'></i></div></td>"
                       f"<td class=num>{fmt(now_v)}</td><td class=num>{fmt(prev_v)}</td><td class=num>{delta}</td></tr>")
        return "".join(out)

    def period(r):
        return f"{e(r['period_start'])} ~ {e(r['period_end'])}（确认于 {e(_local(r['confirmed_at'], tz))}）"

    if latest:
        prev_line = f"<br>上期 {period(previous)}" if previous else "<br>上期：没有"
        wheel = (f"<section><h2>人生轮 · 七领域</h2><div class=meta>本期 {period(latest)}{prev_line}</div>"
                 f"<div class=table-scroll><table><tr><th>领域</th><th></th><th class=num>本期</th><th class=num>上期</th><th class=num>变化</th></tr>"
                 f"{score_rows()}</table></div><div class=meta>满分 {fmt(scale['max'])}；没打分的领域显示 —，不做推断</div></section>")
    else:
        wheel = '<section><h2>人生轮</h2><p class="empty">还没有确认过的评估</p></section>'
    axes = "".join(
        f"<section><h2>{title}</h2>"
        f"{('<p>' + e(latest[key]) + '</p>') if latest and latest.get(key) else '<p class=empty>（本期没写）</p>'}</section>"
        for key, title in (("personal_growth", "成长"), ("self_realization", "自我实现")))
    goals = _list(s.get("goals", []), lambda g: f"{e(g['title'])}<div class=meta>{e(g['status'])} · 够了的标准：{e(g['enough_condition'])}"
                                                 f" · {e('、'.join(domain_names.get(d, d) for d in g['domain_ids']))}</div>",
                  empty="没有目标")
    body = f"<div class=grid>{wheel}{axes}<section><h2>长期目标</h2>{goals}</section></div>"
    sub = "来源：Facetide（只读）" + (f" · {notes[status]}" if notes[status] else f" · 更新于 {_local(state['fetched_at'], tz)}")
    totals = _spine_totals([("领域", len(s.get("domains", [])), ""), ("长期目标", len(s.get("goals", [])), "")])
    return _sheet_page("生活", "life", body, now, tz, dek=sub, owner=owner, spine_extra=totals)
