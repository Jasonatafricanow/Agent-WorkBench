"""Shared dashboard CSS, label maps, chrome layout, attachments, and Markdown helpers."""

from __future__ import annotations

import base64
import json
import re
import uuid
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from html import escape
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import views
from .errors import NotFound
from .owner_ui import FORM_CSS
from .panel_base import PB_CSS, hub, url_for
from .storage import connect

CSS = """

:root{--bg:var(--pb-bg);--card:var(--pb-panel);--ink:var(--pb-ink);
  --muted:var(--pb-muted);--line:var(--pb-line);--accent:var(--pb-accent);
  --warn:var(--pb-warn);--ok:var(--pb-ok);--soft:var(--pb-warn)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
  font:var(--pb-fs)/1.55 var(--pb-font)}
main{max-width:1100px;margin:0 auto;padding:16px}h1{font-size:20px;
  margin:4px 0 2px}h2{font-size:15px;margin:0 0 8px;color:var(--muted);
  font-weight:600}
nav{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 12px;border-bottom:1px solid var(--line)}
  nav a{padding:6px 12px;border:0;border-bottom:2px solid transparent;
  color:var(--muted);text-decoration:none}
nav a.on{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
.sub{color:var(--muted);font-size:13px;margin-bottom:12px}.grid{
  display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(360px,1fr))}
section{background:var(--card);border:1px solid var(--line);
  border-radius:var(--pb-r);padding:16px 18px}
section.proj-card{position:relative;padding:14px 16px 14px 20px;
  overflow:hidden;display:flex;flex-direction:column;gap:4px;
  background:var(--pb-panel);border:1px solid var(--pb-line);
  border-radius:var(--pb-r);height:100%}
section.proj-card:before{content:"";position:absolute;left:0;
  top:0;bottom:0;width:3px;background:var(--pb-line-strong)}
section.proj-card.active:before{background:var(--pb-accent)}
section.proj-card.done:before{background:var(--pb-ok)}
section.proj-card.unassigned,section.proj-card.span-full{grid-column:1 / -1}
section.proj-card h2{display:flex;align-items:center;gap:6px;
  font-size:16px;color:var(--ink);margin:0 0 2px}
.proj-grid{display:grid;gap:16px;grid-template-columns:repeat(2,minmax(0,1fr));
  align-items:stretch}
.proj-foot{margin-top:auto;display:flex;flex-direction:column;gap:2px}
.proj-list{display:flex;flex-direction:column;border-top:1px solid var(--pb-line);
  margin-top:6px}
.proj-item{display:grid;grid-template-columns:minmax(0,1fr) auto;
  gap:10px;align-items:center;padding:8px 2px;border-bottom:1px solid var(--pb-line);
  font-size:13.5px}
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
.proj-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;
  gap:10px;margin:0 0 12px}
.proj-bar a.btn{font-size:12px;padding:4px 10px;border-radius:var(--pb-r);
  border:1px solid var(--line);background:var(--card);color:var(--ink);
  text-decoration:none}
.proj-bar a.btn:hover{border-color:var(--accent);color:var(--accent)}
@media (max-width:860px){.proj-grid{grid-template-columns:1fr}}
@media (max-width:640px){.proj-item{grid-template-columns:1fr;
  gap:4px}.proj-item-r{flex-wrap:wrap}}
section.line{position:relative;padding:16px 18px 16px 20px;overflow:hidden}
section.line:before{content:"";position:absolute;left:0;top:0;
  bottom:0;width:3px;background:var(--pb-accent)}
.task-card{background:var(--card);border:1px solid var(--line);
  border-radius:var(--pb-r-lg);padding:24px 28px;min-width:0;
  max-width:100%;overflow-wrap:anywhere}
.focus{display:grid;gap:8px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));
  margin-bottom:12px}
.slot{background:var(--card);border:1px solid var(--line);border-radius:var(--pb-r-lg);
  padding:10px 12px}.slot b{display:block;font-size:12px;color:var(--accent);
  letter-spacing:.04em}
ul{list-style:none;margin:0;padding:0}li{padding:6px 0;border-top:1px solid var(--line)}
  li:first-child{border-top:0}
.meta{color:var(--muted);font-size:12px}a{color:inherit;text-decoration:none;
  border-bottom:1px solid transparent}a:hover{border-bottom-color:var(--pb-line-strong)}
  .warn{color:var(--warn)}.ok{color:var(--ok)}.empty{color:var(--muted);
  font-size:13px}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:3px;
  border:1px solid var(--line);background:var(--pb-surface-alt);
  margin-right:4px;color:var(--muted)}
.tag.official{color:var(--warn);border-color:var(--warn);background:var(--pb-warn-soft)}
  .tag.soft{color:var(--soft);border-color:var(--soft)}.tag.follow{
  color:var(--accent);border-color:var(--accent);background:var(--pb-accent-soft)}
.pills{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
  .pills a{padding:4px 12px;border:1px solid var(--line);border-radius:4px;
  font-size:13px;background:var(--card);color:var(--muted)}.pills a.on{
  border-color:var(--accent);color:var(--accent);background:var(--pb-accent-soft);
  font-weight:500}
form.filters{display:flex;gap:8px;flex-wrap:wrap;align-items:center;
  margin-bottom:18px;font-size:13px;color:var(--muted)}form.filters select,
  form.filters button{font:inherit;font-size:13px;padding:4px 9px;
  background:var(--card);color:var(--ink);border:1px solid var(--line);
  border-radius:4px}form.filters button{cursor:pointer}
.bar{height:6px;background:var(--pb-surface-alt);border-radius:3px;
  overflow:hidden;margin:8px 0 6px}.bar i{display:block;height:100%;
  background:var(--accent)}
table{width:100%;border-collapse:collapse;font-size:13.5px;margin-top:8px}
  td,th{padding:7px 6px;border-top:1px solid var(--line);text-align:left}
  th{color:var(--muted);font-weight:600;font-size:11.5px;letter-spacing:.04em}
.table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
table.proj-tbl th:not(:first-child),table.proj-tbl td:not(:first-child){white-space:nowrap}
table.dev-tbl th:not(:first-child),table.dev-tbl td:not(:first-child){white-space:nowrap}
table.dev-tbl td:first-child{min-width:170px}
.num{font-family:var(--pb-mono);font-variant-numeric:tabular-nums;
  text-align:right;white-space:nowrap}
.lines{display:grid;gap:12px}.line h2{display:flex;flex-wrap:wrap;
  gap:6px;align-items:baseline;color:var(--ink);font-size:16px;
  margin:0 0 2px}
.line .tag{font-weight:400}.line ol{list-style:none;margin:8px 0 0;
  padding:0 0 0 14px;border-left:2px solid var(--line)}
.line .day{position:relative;padding:2px 0 8px}.line .day:before{
  content:"";position:absolute;left:-20px;top:8px;width:10px;
  height:10px;border-radius:50%;background:var(--card);border:2px solid var(--accent)}
.line .day>b{font-size:13px;color:var(--accent)}.line .step{
  padding:3px 0 0;border:0}.line .step .when{color:var(--muted);
  font-variant-numeric:tabular-nums;margin-right:6px}
main.wide{max-width:1360px}
.rail{padding:0 0 8px;min-width:0;word-break:keep-all}
.rail h4{display:flex;justify-content:space-between;font-size:12px;
  font-weight:600;color:var(--muted);margin:14px 4px 4px}
.rail h4.bad{color:var(--pb-bad)}.rail h4 .n{font-family:var(--pb-mono);font-weight:400}
.rail details.grp{display:block;margin:6px 0}
.rail details.grp>summary{display:flex;align-items:center;gap:4px;
  cursor:pointer;list-style:none;font-size:12px;font-weight:600;
  color:var(--muted);margin:10px 2px 4px;padding:2px 0;letter-spacing:.02em}
.rail details.grp>summary::-webkit-details-marker{display:none}
.rail details.grp>summary::before{content:"▸";display:inline-block;
  transition:transform .15s;color:var(--muted)}
.rail details.grp[open]>summary::before{transform:rotate(90deg)}
.rail details.grp>summary.bad{color:var(--pb-bad)}
.rail details.grp>summary .n{margin-left:auto;font-family:var(--pb-mono);
  font-weight:400;font-size:11px}
.rail details.grp .scroll{overflow:visible}
.rail details.fold-list summary{cursor:pointer;font-size:12px;
  color:var(--muted);margin:10px 2px 4px}
.rail a.it{display:block;padding:6px 8px 6px 10px;border:0;border-left:2px solid transparent;
  border-radius:0 4px 4px 0;color:inherit;margin:1px 0}
.rail a.it:hover{background:var(--pb-hover)}
.rail a.it .t{display:block;font-size:13px;line-height:1.35;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rail a.it .m{display:block;font-size:11.5px;color:var(--muted);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  margin-top:1px}
.rail a.it.w .m{color:var(--warn)}.rail a.it.b .m{color:var(--pb-bad)}
.rail a.it.sel{background:var(--pb-accent-soft);border-left-color:var(--accent)}
.rail .none{font-size:12px;color:var(--muted);padding:2px 8px}
.rail details.done summary{cursor:pointer;font-size:12px;color:var(--muted);margin:12px 2px 4px}
.rail details.done a.it .t{color:var(--muted);text-decoration:line-through;
  text-decoration-color:var(--line)}
.quick{padding:10px;margin-bottom:10px;border:1px solid var(--line);
  border-radius:var(--pb-r);background:var(--card)}
.quick form{display:flex;flex-wrap:wrap;gap:6px;margin:0}
.quick input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]),
  .quick select,.quick textarea,.quick button{font:inherit;font-size:13px;
  height:32px;padding:0 8px;background:var(--bg);color:var(--ink);
  border:1px solid var(--line);border-radius:var(--pb-r)}
.quick textarea{height:auto;min-height:52px;padding:6px 8px;
  flex:1 1 100%;width:100%;resize:vertical}
.quick input[name=title],.quick input[name=holder],.quick select{
  flex:1 1 100%;width:100%;min-width:0}
.quick button.primary{background:var(--accent);border-color:var(--accent);
  color:var(--pb-accent-ink);font-weight:600;cursor:pointer}
.quick details{flex:1 1 100%;font-size:12px;color:var(--muted)}
  .quick details summary{cursor:pointer;padding:2px 0}
.quick details .more{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
  .quick details .more>*{flex:1 1 140px}
.quick label{display:flex;flex-direction:column;gap:2px}
.rail-filter{padding:0 0 10px;margin-bottom:6px;border-bottom:1px solid var(--line);
  display:flex;gap:5px;flex-wrap:wrap;align-items:center}
.rail-filter input,.rail-filter select,.rail-filter button{font:inherit;
  font-size:12px;height:28px;padding:0 7px;background:var(--card);
  color:var(--ink);border:1px solid var(--line);border-radius:var(--pb-r)}
.rail-filter input[type=search]{flex:1 1 100%;min-width:0}
.rail-filter select{flex:1 1 0;min-width:0}
.rail-filter a{font-size:12px;color:var(--muted)}
.pane{padding:22px 28px;border:0;border-radius:0;min-width:0}
.pane .head,.task-card .head{display:flex;justify-content:space-between;
  flex-wrap:wrap;gap:12px 16px;align-items:flex-start;margin-bottom:12px}
.pane .head>div,.task-card .head>div{min-width:0;max-width:100%}
.pane h2,.task-card .head h2{font-size:22px;color:var(--ink);margin:0 0 6px;font-weight:600}
.pane .who,.task-card .who{display:flex;flex-wrap:wrap;gap:4px 18px;
  font-size:13px;color:var(--muted)}.pane .who b,.task-card .who b{
  color:var(--ink);font-weight:600}
.chips{display:flex;gap:6px}
.chip{display:inline-block;font-size:12px;line-height:20px;padding:0 7px;
  border-radius:4px;border:1px solid var(--line);color:var(--muted);
  white-space:nowrap}
.chip.do{color:var(--accent);border-color:var(--accent)}.chip.warn{
  color:var(--warn);border-color:var(--warn)}
.chip.ok{color:var(--ok);border-color:var(--ok)}.chip.bad{color:var(--pb-bad);
  border-color:var(--pb-bad)}
.rail .chip{font-size:11px;line-height:16px;padding:0 4px;margin-right:2px}
.waitbox{display:flex;gap:14px;align-items:center;border:1px solid var(--warn);
  border-radius:var(--pb-r-lg);padding:12px 14px;margin:4px 0 18px}
.waitbox .big{font:600 22px var(--pb-mono);color:var(--warn);white-space:nowrap}
dl.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));
  gap:10px 24px;margin:0 0 18px}
dl.facts dt{font-size:12px;color:var(--muted)}dl.facts dd{margin:0}
.sub-h{font-size:13px;color:var(--muted);font-weight:600;margin:20px 0 8px}
ol.thread{list-style:none;margin:0;padding:0 0 0 22px;position:relative}
ol.thread:before{content:"";position:absolute;left:6px;top:6px;
  bottom:6px;width:2px;background:var(--line)}
ol.thread li.ev{position:relative;padding:0 0 14px;border:0}
ol.thread li.ev:before{content:"";position:absolute;left:-21px;
  top:5px;width:10px;height:10px;border-radius:50%;background:var(--card);
  border:2px solid var(--accent)}
ol.thread li.ev.w:before{border-color:var(--warn)}ol.thread li.ev.ok:before{
  border-color:var(--ok)}
ol.thread li.ev.now:before{background:var(--warn);border-color:var(--warn)}
ol.thread .when{font:12px var(--pb-mono);color:var(--muted)}ol.thread .what{font-weight:500}
.pre{white-space:pre-wrap;word-break:break-word;margin:0}
.pcard{background:var(--bg);border:1px solid var(--line);border-radius:8px;
  padding:7px 10px;margin:5px 0;font-size:13px;white-space:pre-wrap;
  word-break:break-word;line-height:1.5}
.digest{display:grid;grid-template-columns:4.5em 1fr;gap:2px 10px;
  margin:6px 0 4px;font-size:14px}.digest dt{color:var(--muted);
  font-size:12px;line-height:1.7}.digest dd{margin:0;line-height:1.6;
  overflow-wrap:anywhere}.digest-head{margin:10px 0 0;font-size:13px}
  .muted{color:var(--muted)}.story{margin:6px 0;font-size:14px;
  line-height:1.6;color:var(--ink)}.tl-topic{margin:4px 0 0;
  font-size:12px;color:var(--muted)}.tl-sum{margin:4px 0 2px;
  padding-left:10px;border-left:2px solid var(--accent);font-size:13px;
  color:var(--ink)}
.fold-list summary{cursor:pointer;font-size:12px;color:var(--muted);margin:6px 0}
a.wd-stat{display:block;color:inherit;text-decoration:none;cursor:pointer;
  transition:border-color .12s,background .12s}
a.wd-stat:hover{border-color:var(--pb-accent);background:var(--pb-hover)}
.dlv-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
details.dlv-more{display:inline-block;margin:0}
details.dlv-more[open]{display:block;width:100%}
details.dlv-more>summary{cursor:pointer;font-size:12px;color:var(--muted);
  padding:4px 6px;border:1px solid var(--line);border-radius:var(--pb-r);
  list-style:none}
details.dlv-more>summary::-webkit-details-marker{display:none}
details.dlv-more[open]>summary{color:var(--ink);border-color:var(--pb-accent)}
.dlv-more-body{display:flex;flex-direction:column;gap:8px;width:100%;
  margin-top:6px;padding:8px 10px;background:var(--pb-surface-alt);
  border:1px solid var(--line);border-radius:var(--pb-r);box-sizing:border-box}
.dlv-more-body .inline-act{display:flex;flex-wrap:wrap;align-items:center;
  gap:6px;padding:6px 8px;background:var(--pb-panel);border:1px solid var(--pb-line);
  border-radius:var(--pb-r);margin:0}
.brief-field{display:grid;grid-template-columns:5.5em minmax(0,1fr);
  gap:8px;align-items:center;font-size:12.5px}
.brief-field span{color:var(--pb-muted);font-weight:600;white-space:nowrap}
.brief-field input{width:100%;box-sizing:border-box}
.muted-btn{font-size:12px;color:var(--muted)}
a.detail-link{display:inline-flex;align-items:center;font-size:12.5px;
  padding:4px 10px;border:1px solid var(--line);border-radius:var(--pb-r);
  color:var(--muted);text-decoration:none;white-space:nowrap}
a.detail-link:hover{color:var(--pb-accent);border-color:var(--pb-accent)}
.boss-brief{margin:6px 0 2px;padding:8px 11px;background:var(--pb-bg);
  border:1px solid var(--pb-line);border-radius:var(--pb-r);
  font-size:13px;line-height:1.55;color:var(--pb-ink);display:flex;
  flex-direction:column;gap:3px}
.boss-brief .bb-line{display:grid;grid-template-columns:5.5em minmax(0,1fr);
  gap:8px;align-items:baseline}
.boss-brief .bb-k{font-size:12px;color:var(--pb-muted);font-weight:600;white-space:nowrap}
.boss-brief .bb-v{overflow-wrap:anywhere}
.boss-brief .bb-res .bb-k{color:var(--pb-accent)}
.boss-brief .bb-warn .bb-k{color:var(--pb-warn)}
.boss-brief .bb-ok .bb-k{color:var(--pb-ok)}
.bulk-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;
  margin:0 0 10px;padding:8px 11px;background:var(--pb-surface-alt);
  border:1px solid var(--pb-line);border-radius:var(--pb-r);
  font-size:12.5px}
.bulk-bar label{display:inline-flex;align-items:center;gap:5px;
  cursor:pointer;font-weight:600;color:var(--pb-ink)}
.bulk-bar button.primary,.triage-card button.primary{background:var(--accent);
  color:var(--pb-accent-ink);border-color:var(--accent);font-weight:600;
  cursor:pointer}
.triage-card{margin:0 0 12px;padding:10px 12px;background:var(--pb-panel);
  border:1px solid var(--pb-accent);border-left:3px solid var(--pb-accent);
  border-radius:var(--pb-r);font-size:13px}
.triage-card .tr-item{display:flex;align-items:flex-start;gap:7px;
  padding:5px 0;border-top:1px solid var(--pb-line)}
.triage-card .tr-item:first-of-type{border-top:0;margin-top:6px}
.dlv-chk{margin-right:6px;vertical-align:middle;cursor:pointer}
.review-bar{background:var(--bg);border:1px solid var(--line);
  border-radius:8px;padding:10px 12px;margin:10px 0}
.dlv-card{background:var(--bg);border:1px solid var(--line);
  border-radius:8px;padding:8px 10px;margin:6px 0}
.cmd-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));
  gap:10px;margin-bottom:14px}
.stat-card{background:var(--card);border:1px solid var(--line);
  border-radius:var(--pb-r-lg);padding:10px 14px}
.stat-card .k{font-size:12px;color:var(--muted)}.stat-card .v{
  font:600 22px var(--pb-mono);margin-top:2px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;
  margin-right:5px;vertical-align:middle;background:var(--muted)}
.dot.on,.dot.fresh{background:var(--ok)}
.dot.fresh{box-shadow:0 0 0 3px var(--pb-ok-soft)}
.dot.delayed{background:var(--pb-warn)}
.dot.busy{background:var(--accent)}
.dot.off{background:var(--muted);opacity:.5}
.repo-pills{display:flex;flex-wrap:wrap;gap:5px;margin:6px 0}
.repo-pill{display:inline-block;font:12px var(--pb-mono);padding:2px 8px;
  border-radius:10px;background:var(--bg);border:1px solid var(--line);
  color:var(--ink)}
.repo-pill.dirty{border-color:var(--warn)}
.card .row{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.card .row form{margin:0;display:inline-flex}
.card button{font:inherit;font-size:13px;padding:4px 10px;min-height:30px;
  background:var(--card);color:var(--ink);border:1px solid var(--line);
  border-radius:6px;cursor:pointer}
.card button.primary{background:var(--accent);color:var(--pb-accent-ink);
  border-color:var(--accent)}
.card button.danger{color:var(--warn);border-color:var(--warn)}
.card .device-form{display:flex;flex-direction:column;gap:10px;margin-top:8px}
.card .device-form label{display:flex;flex-direction:column;
  gap:4px;font-size:13px;color:var(--muted)}
.card .device-form input[type=text],.card .device-form input:not([type]),
  .card .device-form textarea{font:inherit;font-size:14px;padding:6px 8px;
  background:var(--bg);color:var(--ink);border:1px solid var(--line);
  border-radius:6px;width:100%}
.card .device-form #device-clients{display:flex;flex-wrap:wrap;gap:10px}
.card .device-form #device-clients label{flex-direction:row;align-items:center;color:var(--ink)}
.card .device-form details label{flex-direction:row;align-items:center;
  color:var(--ink);margin-top:4px}
.card .device-form button{align-self:flex-start}
.slots{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:16px}
.slots .slot{display:block;border:1px solid var(--line);border-radius:var(--pb-r);
  padding:8px 10px;color:inherit}
.slots .slot b{display:block;font-size:12px;color:var(--accent)}
  .slots .slot.none{color:var(--muted)}
.quiet{font-size:13px;color:var(--muted);border:1px dashed var(--line);
  border-radius:var(--pb-r);padding:10px 12px}
section.alert{border-color:var(--warn);margin-bottom:10px}section.alert h3{
  font-size:14px;color:var(--warn);margin:0 0 6px}
.pane section.owner h2{font-size:13px;color:var(--muted)}
.pane details.edit summary{cursor:pointer;font-size:13px;color:var(--muted);margin:10px 0 4px}
.pane section.owner{margin-top:22px;border-top:1px solid var(--line);
  border-radius:0;border-left:0;border-right:0;border-bottom:0;
  padding:16px 0 0}
.tl-day-head{display:flex;align-items:baseline;gap:10px;padding:12px 0 6px;
  margin-top:8px;border-bottom:1px solid var(--pb-line)}
.tl-day-head:first-child{margin-top:0}
.tl-day-head .tl-date{font:600 15px/1.2 var(--pb-num);color:var(--pb-ink)}
.tl-day-head .tl-dow{font-size:12px;color:var(--pb-muted)}
.tl-day-head .tl-cnt{margin-left:auto;font:11px/1 var(--pb-mono);color:var(--pb-muted)}
.tl-feed{display:flex;flex-direction:column;gap:6px;margin:8px 0 12px}
.tl-item{display:grid;grid-template-columns:46px minmax(0,1fr);gap:10px;align-items:start;
  padding:9px 12px 9px 14px;background:var(--pb-panel);border:1px solid var(--pb-line);
  border-radius:var(--pb-r);position:relative}
.tl-item:before{content:"";position:absolute;left:0;top:0;bottom:0;
  width:3px;background:var(--pb-line-strong);border-radius:var(--pb-r) 0 0 var(--pb-r)}
.tl-item.ok:before{background:var(--pb-ok)}
.tl-item.do:before{background:var(--pb-accent)}
.tl-item.warn:before{background:var(--pb-warn)}
.tl-item.bad:before{background:var(--pb-mark)}
.tl-time{font:500 11.5px/1.5 var(--pb-mono);color:var(--pb-muted);
  font-variant-numeric:tabular-nums}
.tl-main{min-width:0}
.tl-head{font-size:13.5px;line-height:1.4;color:var(--pb-ink);
  font-weight:500;overflow-wrap:anywhere}
.tl-head a{color:inherit;text-decoration:none}
.tl-head a:hover{color:var(--pb-accent)}
.tl-note{font-size:12.5px;color:var(--pb-ink-2);margin-top:3px;
  line-height:1.45;overflow-wrap:anywhere}
.tl-sub{font:11.5px/1.4 var(--pb-mono);color:var(--pb-muted);margin-top:3px}
.tl-noise{margin:2px 0 10px}
.tl-noise summary{cursor:pointer;font-size:12px;color:var(--pb-muted);padding:4px 2px}
.tl-task-fold{margin-top:6px;padding-top:5px;border-top:1px dashed var(--pb-line)}
.tl-task-fold>summary{cursor:pointer;font-size:12px;color:var(--pb-accent);
  user-select:none;padding:2px 0}
.tl-task-fold>summary:hover{text-decoration:underline}
.tl-task-fold .tl-sub-list{display:flex;flex-direction:column;
  gap:4px;margin-top:6px;padding-left:8px;border-left:2px solid var(--pb-line)}
.tl-sub-row{font-size:12px;line-height:1.45;color:var(--pb-ink-2);padding:2px 0}
.tl-sub-row .t{font:500 11px/1 var(--pb-mono);color:var(--pb-muted);
  margin-right:6px;font-variant-numeric:tabular-nums}
.tl-day-more{margin:4px 0 10px}
.tl-day-more>summary{cursor:pointer;font-size:12.5px;color:var(--pb-accent);
  padding:6px 10px;background:var(--pb-panel);border:1px dashed var(--pb-line-strong);
  border-radius:var(--pb-r);user-select:none}
.tl-day-fold{margin-top:8px}
.tl-day-fold>summary.tl-day-head{cursor:pointer;list-style:none;
  user-select:none;padding:10px 12px;background:var(--pb-panel);
  border:1px solid var(--pb-line);border-radius:var(--pb-r)}
.tl-day-fold>summary.tl-day-head::-webkit-details-marker{display:none}
.tl-day-fold>summary.tl-day-head::before{content:"▸";color:var(--pb-muted);
  margin-right:2px;transition:transform .12s}
.tl-day-fold[open]>summary.tl-day-head::before{content:"▾"}
.line-fold{margin:0}
.line-fold>summary{cursor:pointer;list-style:none;user-select:none;
  display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 8px}
.line-fold>summary::-webkit-details-marker{display:none}
.line-fold>summary::before{content:"▸";color:var(--pb-muted);font-size:13px;margin-right:2px}
.line-fold[open]>summary::before{content:"▾"}
.line-fold>summary h2{display:inline-flex;margin:0}
.line-fold .line-meta{font-size:12px;color:var(--pb-muted);margin:4px 0 6px}
.tl-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;
  gap:8px;margin-bottom:8px}
/* Unified interaction primitives across all views (buttons, disclosures, SVG charts) */
button,a.btn{transition:border-color .12s,background .12s,color .12s}
button:focus-visible,a:focus-visible,select:focus-visible,input:focus-visible,
  textarea:focus-visible{outline:2px solid var(--pb-accent);
  outline-offset:1px}
details.fold-list>summary,details.proj-fold>summary,details.owner>summary,
  details.edit>summary,details.ag-fold>summary{
  cursor:pointer;list-style:none;user-select:none;display:inline-flex;
  align-items:center;gap:5px;
  font-size:12.5px;color:var(--pb-accent);padding:3px 2px;border-radius:3px}
details.fold-list>summary::-webkit-details-marker,
  details.proj-fold>summary::-webkit-details-marker,
details.owner>summary::-webkit-details-marker,details.edit>summary::-webkit-details-marker,
details.ag-fold>summary::-webkit-details-marker{display:none}
details.fold-list>summary::before,details.proj-fold>summary::before,
  details.owner>summary::before,
details.edit>summary::before,details.ag-fold>summary::before{
  content:"▸";font-size:11px;color:var(--pb-muted)}
details.fold-list[open]>summary::before,details.proj-fold[open]>summary::before,
  details.owner[open]>summary::before,
details.edit[open]>summary::before,details.ag-fold[open]>summary::before{content:"▾"}
details.fold-list>summary:hover,details.proj-fold>summary:hover,
  details.ag-fold>summary:hover{text-decoration:underline}
.viz-grid{display:grid;grid-template-columns:1.35fr 1fr;gap:14px;margin:0 0 18px}
@media (max-width:860px){.viz-grid{grid-template-columns:1fr}}
.viz-card{background:var(--pb-panel);border:1px solid var(--pb-line);
  border-radius:var(--pb-r);padding:16px 18px;min-width:0}
.viz-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:8px;margin-bottom:10px;flex-wrap:wrap}
.viz-head h2{margin:0;font-size:15px;color:var(--pb-ink);font-weight:600}
.viz-sub{font:11.5px/1.2 var(--pb-mono);color:var(--pb-muted)}
.viz-legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;
  color:var(--pb-muted);margin-top:8px}
.viz-legend span{display:inline-flex;align-items:center;gap:5px}
.viz-legend i{display:inline-block;width:9px;height:9px;border-radius:2px}
.viz-svg{display:block;width:100%;height:auto;overflow:visible}
.viz-donut-wrap{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.viz-donut-meta{flex:1;min-width:140px;display:flex;flex-direction:column;gap:6px}
.viz-stat-row{display:flex;align-items:center;justify-content:space-between;
  gap:8px;font-size:12.5px}
.viz-stat-row .k{display:inline-flex;align-items:center;gap:6px;color:var(--pb-ink-2)}
.viz-stat-row .k i{display:inline-block;width:8px;height:8px;border-radius:50%}
.viz-stat-row .v{font:500 12.5px/1 var(--pb-mono);color:var(--pb-ink);
  font-variant-numeric:tabular-nums}
.viz-hbar-list{display:flex;flex-direction:column;gap:7px;margin-top:12px;
  padding-top:12px;border-top:1px solid var(--pb-line)}
.viz-hbar-row{display:grid;grid-template-columns:88px minmax(0,1fr) 40px;
  gap:8px;align-items:center;font-size:12px}
.viz-hbar-row .lbl{color:var(--pb-ink-2);white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.viz-hbar-row .track{height:7px;background:var(--pb-surface-alt);
  border-radius:4px;overflow:hidden}
.viz-hbar-row .track b{display:block;height:100%;border-radius:4px}
.viz-hbar-row .val{font:500 11.5px/1 var(--pb-mono);color:var(--pb-muted);
  text-align:right;font-variant-numeric:tabular-nums}
.ag-rate{display:inline-flex;align-items:center;gap:6px;font:500 12px/1 var(--pb-mono);
  font-variant-numeric:tabular-nums}
.ag-rate-bar{display:inline-block;width:54px;height:6px;background:var(--pb-surface-alt);
  border-radius:3px;overflow:hidden;vertical-align:middle}
.ag-rate-bar i{display:block;height:100%;background:var(--pb-ok)}
.ag-rate-bar.warn i{background:var(--pb-warn)}
.ag-rate-bar.bad i{background:var(--pb-bad)}
.ag-spark{display:inline-block;vertical-align:middle}
.ag-err-list{display:flex;flex-direction:column;gap:8px;margin-top:8px}
.ag-err-item{padding:10px 12px 10px 14px;background:var(--pb-bg);
  border:1px solid var(--pb-line);border-left:3px solid var(--pb-bad);
  border-radius:var(--pb-r)}
.ag-err-item.warn{border-left-color:var(--pb-warn)}
.ag-err-top{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;font-size:13px}
.ag-err-top a{font-weight:500;color:var(--pb-ink)}
.ag-err-top .when{margin-left:auto;font:11.5px/1 var(--pb-mono);color:var(--pb-muted)}
.ag-err-msg{font-size:12.5px;color:var(--pb-ink-2);margin-top:4px;
  line-height:1.45;overflow-wrap:anywhere}
.ag-sec{margin-bottom:14px}
.fleet-strip{display:grid;
  grid-template-columns:repeat(auto-fit,minmax(235px,1fr));gap:10px;margin:0 0 14px}
.fleet-host{background:var(--pb-panel);border:1px solid var(--pb-line);
  border-left:3px solid var(--pb-line-strong);border-radius:var(--pb-r);
  padding:11px 13px;display:flex;flex-direction:column;gap:6px;min-width:0}
.fleet-host.fresh{border-left-color:var(--pb-ok)}
.fleet-host.delayed{border-left-color:var(--pb-warn)}
.fleet-host.offline{opacity:.82}
.fleet-host-top{display:flex;align-items:center;justify-content:space-between;
  gap:8px;font-size:13.5px;font-weight:600;color:var(--pb-ink)}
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
.run-ctx-bar{display:inline-block;width:62px;height:6px;background:var(--pb-surface-alt);
  border-radius:3px;overflow:hidden;vertical-align:middle}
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
.cal-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));
  gap:6px;grid-template-rows:auto;grid-auto-rows:118px}
.cal-head{font-size:12px;color:var(--muted);font-weight:600;
  padding:4px 6px;text-align:center;min-height:0}
.cal-cell{position:relative;background:var(--card);border:1px solid var(--line);
  border-radius:var(--pb-r);padding:6px 7px;height:100%;min-height:0;
  min-width:0;font-size:12px;display:flex;flex-direction:column;
  gap:4px;overflow:visible;transition:border-color .12s}
.cal-cell:has(.cal-day-fold[open]){z-index:35}
.cal-cell.today{border-color:var(--accent);background:var(--pb-accent-soft);
  box-shadow:inset 0 2px 0 var(--accent)}
.cal-cell.selected{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.cal-cell.today.selected{background:var(--pb-accent-soft);box-shadow:inset 0 2px 0
  var(--accent),
  0 0 0 1px var(--accent)}
.cal-cell .d{display:flex;justify-content:space-between;align-items:center;
  gap:4px;font-weight:600;font-size:12.5px;line-height:1.25;
  flex:0 0 auto;margin-bottom:0}
.cal-cell .d a{border-bottom:0;color:var(--ink);display:inline-flex;align-items:center;gap:4px}
.cal-cell .d a:hover{color:var(--accent)}
.cal-ev-list{display:flex;flex-direction:column;gap:3px;margin:0;
  padding:0;list-style:none;flex:1;min-height:0}
.cal-ev{display:block;padding:4px 6px;border-radius:4px;background:var(--pb-surface-alt);
  border-left:2.5px solid var(--pb-accent);text-decoration:none;
  color:var(--pb-ink);font-size:11.5px;line-height:1.35;overflow:hidden;
  transition:background .12s}
.cal-ev:hover{background:var(--pb-hover)}
.cal-ev.official{border-left-color:var(--pb-mark);background:var(--pb-mark-soft)}
.cal-ev.soft{border-left-color:var(--pb-warn);background:var(--pb-warn-soft)}
.cal-ev.follow{border-left-color:var(--pb-ok);background:var(--pb-ok-soft)}
.cal-ev.sched{border-left-color:var(--pb-accent);background:var(--pb-accent-soft)}
.cal-ev.done{border-left-color:var(--pb-ok);background:var(--pb-ok-soft);opacity:.82}
.cal-ev.done .cal-ev-t{text-decoration:line-through;color:var(--pb-muted)}
.cal-ev-meta{display:flex;align-items:center;justify-content:space-between;
  gap:4px;font:10px/1.2 var(--pb-mono);color:var(--pb-muted);
  margin-bottom:2px}
.cal-ev.done .cal-ev-meta>span:first-child{color:var(--pb-ok);font-weight:600}
.cal-ev-t{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
  overflow:hidden;word-break:break-word;font-weight:500}
.cal-ev.compact{display:flex;align-items:center;gap:4px;padding:3px 6px;line-height:1.25}
.cal-ev.compact .cal-ev-t{display:block;-webkit-line-clamp:unset;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  flex:1;min-width:0;font-size:11px}
.cal-ev.compact .cal-ev-tm{flex:0 0 auto;font:10px/1 var(--pb-mono);color:var(--pb-muted)}
.cal-ev.compact .cal-ev-ok{flex:0 0 auto;color:var(--pb-ok);font-weight:700;font-size:10.5px}
.cal-done-link{text-decoration:line-through;color:var(--pb-muted)!important}
.cal-day-fold{margin-top:auto;position:relative;flex:0 0 auto}
.cal-day-fold>summary{cursor:pointer;list-style:none;user-select:none;
  display:flex;align-items:center;gap:4px;width:100%;font-size:11px;
  line-height:1.2;font-weight:500;color:var(--pb-accent);padding:3px 6px;
  border-radius:3px;background:var(--pb-accent-soft);white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis;outline:none}
.cal-day-fold>summary:focus-visible{outline:2px solid var(--pb-accent);outline-offset:1px}
.cal-day-fold>summary::-webkit-details-marker{display:none}
.cal-day-fold>summary::before{content:"▸";font-size:10px;flex:0 0 auto}
.cal-day-fold[open]>summary::before{content:"▾"}
.cal-day-fold>summary:hover{filter:brightness(.96)}
.cal-pop{position:absolute;left:0;top:calc(100% + 4px);z-index:40;
  width:320px;max-width:min(360px,85vw);max-height:340px;overflow-y:auto;
  background:var(--pb-panel);border:1px solid var(--pb-line-strong);
  border-radius:var(--pb-r-lg);box-shadow:0 10px 28px rgba(0,0,0,.14);
  padding:10px 12px}
.cal-cell.edge-r .cal-pop{left:auto;right:0}
.cal-pop-head{display:flex;align-items:center;justify-content:space-between;
  gap:8px;padding-bottom:7px;margin-bottom:7px;border-bottom:1px solid var(--pb-line);
  font-size:12px;font-weight:600;color:var(--pb-ink)}
.cal-pop-head a{font-weight:400;font-size:11.5px;color:var(--pb-accent);
  text-decoration:none;white-space:nowrap}
.cal-pop-head a:hover{text-decoration:underline}
.cal-pop-list{display:flex;flex-direction:column;gap:6px}
.cal-pop-item{display:block;padding:6px 8px;border-radius:4px;
  background:var(--pb-surface-alt);border-left:3px solid var(--pb-accent);
  text-decoration:none;color:var(--pb-ink);font-size:12.5px;
  line-height:1.45}
.cal-pop-item:hover{background:var(--pb-hover)}
.cal-pop-item.official{border-left-color:var(--pb-mark);background:var(--pb-mark-soft)}
.cal-pop-item.soft{border-left-color:var(--pb-warn);background:var(--pb-warn-soft)}
.cal-pop-item.follow{border-left-color:var(--pb-ok);background:var(--pb-ok-soft)}
.cal-pop-item.sched{border-left-color:var(--pb-accent);background:var(--pb-accent-soft)}
.cal-pop-item.done{border-left-color:var(--pb-ok);background:var(--pb-ok-soft);opacity:.85}
.cal-pop-item.done .cal-pop-t{text-decoration:line-through;color:var(--pb-muted)}
.cal-pop-meta{display:flex;align-items:center;flex-wrap:wrap;
  gap:5px;font:11px/1.2 var(--pb-mono);color:var(--pb-muted);
  margin-bottom:3px}
.cal-pop-t{font-weight:500;overflow-wrap:anywhere}
.cal-pad{border:1px dashed var(--line);border-radius:var(--pb-r);
  height:100%;min-height:0;opacity:.38}
.cal-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;
  gap:10px;margin:0 0 10px}
.cal-nav{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.cal-nav a.btn,.cal-nav button{font:inherit;font-size:12px;padding:4px 10px;
  border-radius:var(--pb-r);border:1px solid var(--line);background:var(--card);
  color:var(--ink);cursor:pointer;text-decoration:none}
.cal-nav a.btn:hover,.cal-nav button:hover{border-color:var(--accent);color:var(--accent)}
.cal-nav input[type=month],.cal-nav input[type=date]{font:inherit;
  font-size:12px;padding:3px 8px;border:1px solid var(--line);
  border-radius:var(--pb-r);background:var(--card);color:var(--ink)}
.cal-nav .cal-title{font-weight:700;font-size:15px;padding:0 4px}
.cal-actions{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));
  gap:8px;margin:8px 0 12px}
.cal-actions details.edit{background:var(--card);border:1px solid var(--line);
  border-radius:var(--pb-r);padding:7px 12px}
.cal-actions details.edit summary{cursor:pointer;font-weight:600;
  font-size:12.5px;color:var(--ink)}
.cal-actions details.edit form{display:flex;flex-wrap:wrap;gap:8px;
  align-items:center;margin-top:10px}
.cal-actions details.edit input,.cal-actions details.edit select{
  font:inherit;font-size:12px;padding:5px 8px;border:1px solid var(--line);
  border-radius:var(--pb-r);background:var(--bg);color:var(--ink)}
.cal-actions details.edit button{font:inherit;font-size:12px;
  padding:5px 12px;border-radius:var(--pb-r);border:1px solid var(--accent);
  background:var(--accent);color:#fff;cursor:pointer}
.tag.sched,.wd-chip.sched{color:var(--accent);border-color:var(--accent);
  background:var(--pb-surface-alt)}
.wd-r{display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
@media (max-width:720px){.cal-grid{grid-template-columns:1fr;
  grid-auto-rows:auto}.cal-cell{height:auto;min-height:84px}
  .cal-head,.cal-pad{display:none}.cal-pop{position:static;width:auto;
  max-width:none;max-height:none;box-shadow:none;margin-top:6px}
  }
@media (max-width:1000px){.rail{border-right:0;max-height:none;
  word-break:normal}.pane{padding:16px}.slots{grid-template-columns:1fr}
  main{padding:12px}}
@media (max-width:640px){.task-card{padding:14px}.task-card section.alert{
  padding:12px}.task-card .chip{white-space:normal;max-width:100%}
  .task-card .owner input[type=text],.task-card .owner select,
  .task-card form.inline-act
  input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]){
  flex:1 1 100%;max-width:100%}}
"""

NAV = (
    ("work", "/", "工作台"),
    ("calendar", "/calendar", "日历"),
    ("timeline", "/timeline", "时间线"),
    ("projects", "/projects", "项目池"),
    ("schedules", "/schedules", "周期与监控"),
    ("life", "/life", "生活"),
)

REQ_NAV = (
    ("work", "/", "我的派单"),
    ("calendar", "/calendar", "日历"),
    ("timeline", "/timeline", "时间线"),
)

KIND_LABELS = {
    "created": "创建",
    "patched": "修改",
    "delayed": "延期",
    "state_changed": "状态",
    "progress": "进展",
    "focus_set": "放入焦点",
    "focus_cleared": "移出焦点",
    "dependency_added": "开始等待",
    "dependency_resolved": "等待解除",
    "reminder_set": "设提醒",
    "reminder_cancelled": "取消提醒",
    "source_linked": "关联消息",
    "source_edited": "原消息被编辑",
    "source_retracted": "原消息已撤回",
    "human_action_requested": "请人处理",
    "human_action_responded": "人已回复",
    "responsibility_changed": "委托变化",
    "executor_accepted": "已接单",
    "official_due_set": "官方截止",
    "commitment_recorded": "记下承诺",
    "commitment_updated": "承诺变化",
    "deliverable_registered": "登记交付物",
    "deliverable_submitted": "交付",
    "deliverable_acknowledged": "对方已收到",
    "deliverable_accepted": "交付已验收",
    "deliverable_rejected": "交付被退回",
    "deliverable_review_required": "交付需修改",
    "checkpoint_saved": "工作书签",
    "watch_added": "外部监控",
    "watch_cancelled": "取消监控",
    "external_change": "外部变化",
    "requester_note": "请求方备注",
    "handoff": "交接",
    "approval_requested": "申请审批",
    "approval_decided": "审批结论",
    "rework_requested": "退回返工",
    "event_redacted": "记录删除",
    "event_revised": "记录编辑",
    "approved_ops_applied": "执行已批准的修改",
    "deliverable_review_requested": "派发审核",
    "deliverable_reviewed": "Agent 审核",
    "deliverable_review_escalated": "审核超限升级",
    "auto_continue_scheduled": "自动续棒",
    "loop_halted": "自 Loop 熔断",
    "loop_fallback_switched": "切换备选执行器",
    "step_verified": "子步骤合规通过",
    "dependency_auto_unlocked": "依赖自动解锁",
    "deliverable_brief_updated": "更新简报",
    "deliverable_superseded": "已覆盖归档",
    "executor_unavailable_fallback": "自动切流",
    "executor_run_failed": "执行异常",
    "executor_resumed": "交互接手",
    "session_promoted": "会话升格建单",
    "session_attached": "挂靠已有业务单",
    "subtask_linked": "关联子单",
    "linked_to_parent": "归入主线任务",
    "task_merged": "合流归档",
    "task_merged_in": "合入重复单",
    "interactive_confirmed_close": "现场确认直记结单",
    "interactive_close_reopened": "撤销现场结单重开",
}

STEP_KIND_BADGES = {
    "deliverable": ("最终交付任务", "do"),
    "internal_step": ("内部子步骤", ""),
}

REVIEW_STATUS_BADGES = {
    "in_review": ("Agent 审核中", "do"),
    "passed": ("Agent 审核通过", "ok"),
    "conditional": ("Agent 有条件通过", "warn"),
    "failed": ("Agent 审核退回", "bad"),
}

DLV_STATUS_LABELS = {
    "DRAFT": ("草稿", ""),
    "SUBMITTED": ("待验收", "warn"),
    "ACKNOWLEDGED": ("已收到", "do"),
    "REVIEW_REQUIRED": ("待返工", "bad"),
    "ACCEPTED": ("已验收", "ok"),
    "REJECTED": ("已退回", "bad"),
}

STATE_LABELS = {
    "INBOX": "收件箱",
    "READY": "待开工",
    "DOING": "进行中",
    "WAITING": "等待",
    "BLOCKED": "阻塞",
    "DONE": "完成",
    "CANCELLED": "取消",
}

TIMELINE_KIND_FILTERS = (
    ("", "全部"),
    ("progress", "进展"),
    ("state", "状态/创建"),
    ("handoff", "交接/人工"),
    ("deliverable", "交付"),
    ("waiting", "等待/提醒"),
    ("run", "执行记录"),
)

CAL_TAGS = {
    "official_due": ("official", "官方 DDL"),
    "soft_due": ("soft", "Soft Due"),
    "planned": ("", "计划"),
    "follow_up": ("follow", "跟进"),
    "human_action": ("", "待人处理"),
    "schedule": ("sched", "固定日程"),
}

RUN_KIND_LABELS = {
    "agent_handoff": "交接后自动执行",
    "responsibility_changed": "指派后自动执行",
    "human_action_completed": "答复后续跑",
    "approval_decided": "审批后续跑",
    "user_message": "收到消息后执行",
}

RUN_STATUS_LABELS = {
    "completed": "已结单",
    "unknown": "没有结单，待核对",
    "failed": "失败",
}

SYSTEM_NAMES = {
    "workbench-system": "工作台系统",
    "agent-run": "Agent",
}

_PROJ_VISIBLE_CAP = 6
_PROJ_STATE_ORDER = {
    "BLOCKED": 0,
    "DOING": 1,
    "WAITING": 2,
    "READY": 3,
    "INBOX": 4,
    "DONE": 5,
    "CANCELLED": 6,
}
_PROJ_STATE_CHIP = {
    "BLOCKED": "bad",
    "DOING": "do",
    "READY": "do",
    "WAITING": "warn",
    "DONE": "ok",
    "CANCELLED": "",
    "INBOX": "",
}

_B64_SAFE = re.compile(r"^[A-Za-z0-9+/=\s]+$")
_DANGEROUS_INLINE_EXT = (".svg", ".svgz", ".html", ".htm", ".xhtml", ".xml", ".js", ".mjs")
_CLIENT_NAME = re.compile(
    r"^(?:.*?\(([A-Za-z][\w-]*)\)|([A-Za-z][\w-]*(?:\s+[A-Za-z][\w-]*)*))"
    r"\s*·\s*(.+?)(?:\s*\[[0-9a-f]{6,16}\])?$"
)
_FINGERPRINT_TAIL = re.compile(r"\s*\[[0-9a-f]{6,16}\]$")


def e(s: object) -> str:
    return escape(str(s if s is not None else ""))


def safe_json_dict(raw: str | None) -> dict:
    """Parse a JSON object column safely, returning an empty dict on malformed or non-dict JSON."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def _step_kind_badge(step_kind: str | None, chip_cls: str = "chip") -> str:
    sk = (step_kind or "deliverable").strip().lower()
    if sk not in STEP_KIND_BADGES:
        return ""
    lbl, cls = STEP_KIND_BADGES[sk]
    return f"<span class='{chip_cls}{' ' + cls if cls else ''}'>{escape(lbl)}</span>"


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

    Priority 1: Auto-Reviewer's `boss_why / boss_what / boss_blocker / boss_verify` on
                `latest_review`.
    Priority 2: Deliverable's explicit `boss_why / boss_what / boss_blocker / boss_verify`
                (plus backward-compatible `boss_summary` -> what, `verify_hint` -> verify).
    """
    rev = d.get("latest_review") or {}
    return {
        "why": (rev.get("boss_why") or d.get("boss_why") or "").strip(),
        "what": (rev.get("boss_what") or d.get("boss_what") or d.get("boss_summary") or "").strip(),
        "blocker": (rev.get("boss_blocker") or d.get("boss_blocker") or "").strip(),
        "verify": (
            rev.get("boss_verify") or d.get("boss_verify") or d.get("verify_hint") or ""
        ).strip(),
    }


def _brief_fallback_rows(d: dict) -> list[str]:
    rows: list[str] = []
    st = (d.get("review_status") or "none").strip()
    rev = d.get("latest_review") or {}
    issues = rev.get("issues") or []
    if st in ("conditional", "failed") and issues:
        first_issue = str(issues[0].get("title") or "").strip()
        if first_issue:
            rows.append(
                "<div class='bb-line bb-warn'><span class=bb-k>卡在什么点</span>"
                f"<span class=bb-v>{escape(first_issue)}</span></div>"
            )
    rw = int(d.get("rework_count") or 0)
    rw_txt = f"（已自动返工 {rw} 轮）" if rw > 0 else ""
    live_url = _extract_live_url(d.get("artifact_ref") or "")
    url_part = (
        f" · <a href='{escape(live_url)}' target=_blank rel=noopener>打开线上链接</a>"
        if live_url
        else ""
    )
    if st == "in_review":
        msg, cls = "自动审核核验中，审核完成后自动生成简报", "bb-res"
    elif st == "passed":
        msg, cls = f"自动审核已通过{rw_txt}，可直接确认收货并结案，或点看详情核对", "bb-ok"
    elif st == "failed":
        msg, cls = "自动审核未通过，建议打回返工或点看详情查看具体问题", "bb-warn"
    else:
        msg, cls = "暂未生成简报，可点下方“看详情”查看完整交付记录或编辑简报", "bb-res"
    rows.append(
        f"<div class='bb-line {cls}'><span class=bb-k>简报状态</span>"
        f"<span class=bb-v>{escape(msg)}{url_part}。</span></div>"
    )
    return rows


def _render_boss_deliverable_brief(d: dict, display_title: str) -> str:
    """Render the clean 4-item boss brief: 为什么做 / 做了什么 / 卡在什么点 / 完成与验收."""
    del display_title
    brief = _resolve_boss_brief(d)
    rows: list[str] = []
    if brief["why"]:
        rows.append(
            "<div class='bb-line'><span class=bb-k>为什么做</span>"
            f"<span class=bb-v>{escape(brief['why'])}</span></div>"
        )
    if brief["what"]:
        rows.append(
            "<div class='bb-line'><span class=bb-k>做了什么</span>"
            f"<span class=bb-v>{escape(brief['what'])}</span></div>"
        )
    if brief["blocker"]:
        rows.append(
            "<div class='bb-line bb-warn'><span class=bb-k>卡在什么点</span>"
            f"<span class=bb-v>{escape(brief['blocker'])}</span></div>"
        )
    if brief["verify"]:
        rw = int(d.get("rework_count") or 0)
        is_passed = d.get("review_status") == "passed"
        rw_txt = f"（已自动返工 {rw} 轮）" if (rw > 0 and is_passed) else ""
        verify_cls = (
            "bb-ok"
            if is_passed
            else ("bb-warn" if d.get("review_status") == "failed" else "bb-res")
        )
        rows.append(
            f"<div class='bb-line {verify_cls}'><span class=bb-k>完成与验收</span>"
            f"<span class=bb-v>{escape(brief['verify'] + rw_txt)}</span></div>"
        )
    if not rows:
        rows = _brief_fallback_rows(d)
    return f"<div class=boss-brief>{''.join(rows)}</div>"


def _brief_edit_form(owner_csrf: str, d: dict, back: str) -> str:
    """Collapsible owner form on /task/<id> to edit the 4 boss-brief fields anytime."""
    if not owner_csrf:
        return ""
    brief = _resolve_boss_brief(d)
    esc = escape
    return (
        "<details style='margin-top:6px'><summary class=meta style='cursor:pointer'>"
        "编辑简报（为什么做 / 做了什么 / 卡在什么点 / 完成与验收）</summary>"
        f"<form method=post action='{esc(url_for('/owner/ops'))}' "
        "style='margin-top:6px;display:flex;flex-direction:column;gap:5px'>"
        f"<input type=hidden name=csrf value='{esc(owner_csrf)}'>"
        f"<input type=hidden name=nonce value='{uuid.uuid4().hex[:12]}'>"
        f"<input type=hidden name=back value='{esc(back)}'>"
        "<input type=hidden name=action value=update_deliverable_brief>"
        f"<input type=hidden name=deliverable_id value='{esc(d['id'])}'>"
        "<label class=brief-field><span>为什么做</span>"
        f"<input name=boss_why value='{esc(brief['why'])}' "
        "placeholder='一句话背景' maxlength=160></label>"
        "<label class=brief-field><span>做了什么</span>"
        f"<input name=boss_what value='{esc(brief['what'])}' "
        "placeholder='一句话实际改动' maxlength=240></label>"
        "<label class=brief-field><span>卡在什么点</span>"
        f"<input name=boss_blocker value='{esc(brief['blocker'])}' "
        "placeholder='没卡留空，留空首页自动隐藏' maxlength=200></label>"
        "<label class=brief-field><span>完成与验收</span>"
        f"<input name=boss_verify value='{esc(brief['verify'])}' "
        "placeholder='10秒亲自实测动作' maxlength=240></label>"
        "<div><button type=submit>保存简报</button></div></form></details>"
    )


def _review_summary_card(d: dict, names: dict) -> str:
    """Owner-facing summary of the independent Agent review."""
    rev = d.get("latest_review")
    in_review = d.get("review_status") == "in_review"
    cur_rev = int(d.get("revision") or 1)
    in_review_html = ""
    if in_review:
        who_wait = names.get(
            d.get("review_executor_id"), d.get("review_executor_id") or "审核 Agent"
        )
        in_review_html = (
            f"<div class=meta style='margin-top:4px'>当前 v{cur_rev} 已派给 "
            f"{escape(str(who_wait))} 独立核验，完成后通知确认</div>"
        )
    if not rev:
        return in_review_html
    who = rev.get("reviewer_name") or names.get(
        rev.get("reviewer_principal_id"), rev.get("reviewer_principal_id") or "审核 Agent"
    )
    model = f" ({escape(str(rev['reviewer_model']))})" if rev.get("reviewer_model") else ""
    c = rev.get("counts") or {}
    counts_str = (
        f"通过 {c.get('pass', 0)} / 警示 {c.get('warn', 0)} / "
        f"失败 {c.get('fail', 0)} / 待核 {c.get('unknown', 0)}"
    )
    issues = rev.get("issues") or []
    issues_html = ""
    if issues:
        items = "".join(
            f"<li>[{escape(str(i.get('severity', 'medium')))}] "
            f"{escape(str(i.get('title', '')))}</li>"
            for i in issues[:5]
        )
        more = f"<li>…共 {len(issues)} 条问题</li>" if len(issues) > 5 else ""
        issues_html = f"<ul style='margin:4px 0 0 18px;padding:0'>{items}{more}</ul>"
    rep = (
        f"<div class=meta>报告：{escape(str(rev['report_ref']))}</div>"
        if rev.get("report_ref")
        else ""
    )
    rev_num = int(rev.get("deliverable_revision") or cur_rev)
    stale = rev_num < cur_rev
    prefix = f"历史版本 v{rev_num} 审核记录 · " if stale else ""
    card = (
        "<div class=rev-summary style='margin:6px 0 4px;padding:8px 10px;"
        "border-left:3px solid var(--pb-accent);background:var(--pb-surface-alt);"
        "border-radius:var(--pb-r);font-size:var(--pb-fs-sm)'>"
        f"<div><b>{prefix}审核：{escape(str(who))}{model}</b> · {counts_str} · v{rev_num}</div>"
        f"<div style='margin-top:3px'>{escape(str(rev.get('summary', '')))}</div>"
        f"{issues_html}{rep}</div>"
    )
    if stale and in_review:
        return (
            in_review_html
            + f"<details class=meta style='margin-top:4px'>"
            f"<summary>查看上一版本 v{rev_num} 审核记录</summary>{card}</details>"
        )
    return in_review_html + card


def _approval_details(a: dict) -> str:
    """Render server-computed approval details verbatim so the owner never approves blind."""
    text = (a.get("details_text") or "").strip()
    if not text:
        return ""
    return (
        "<pre class=apr-details style='white-space:pre-wrap;margin:6px 0 0;"
        f"font:inherit;font-size:var(--pb-fs-sm)'>{escape(text)}</pre>"
    )


def _ctx(actor, database):
    with closing(connect(database)) as conn:
        tz_row = conn.execute(
            "SELECT timezone FROM workspaces WHERE id=?", (actor.workspace_id,)
        ).fetchone()
        tz = ZoneInfo(tz_row[0])
        names = {
            r[0]: r[1]
            for r in conn.execute(
                """SELECT p.id, p.display_name FROM principals p
                   JOIN memberships m ON m.principal_id=p.id
                   WHERE m.workspace_id=?""",
                (actor.workspace_id,),
            )
        }
    return tz, names


def _workspace_projects(
    database, workspace_id: str, project_id: str | None = None
) -> list[tuple[str, str]]:
    with closing(connect(database)) as conn:
        if project_id is not None and not conn.execute(
            "SELECT 1 FROM projects WHERE workspace_id=? AND id=?",
            (workspace_id, project_id),
        ).fetchone():
            raise NotFound("project not found")
        return [
            (r[0], r[1])
            for r in conn.execute(
                "SELECT id, title FROM projects WHERE workspace_id=? "
                "ORDER BY state='done', state='cancelled', title",
                (workspace_id,),
            )
        ]


def _task_meta(database, workspace_id: str, task_ids: set[str]) -> dict[str, dict]:
    ids = [tid for tid in task_ids if tid]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    with closing(connect(database)) as conn:
        return {
            r["id"]: dict(r)
            for r in conn.execute(
                f"""SELECT id, title, state, version, soft_due_at,
                           official_due_at, official_due_local
                    FROM tasks WHERE workspace_id=? AND id IN ({marks})""",
                (workspace_id, *ids),
            )
        }


def _is_standing_card(database, workspace_id: str, task: dict) -> bool:
    if str(task.get("title") or "").endswith(" 开发进度"):
        return True
    with closing(connect(database)) as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM coding_device_clients WHERE workspace_id=? AND card_id=?",
                (workspace_id, task["id"]),
            ).fetchone()
        )


def _agent_ready_for_review(database, workspace_id: str) -> list[dict]:
    """Open delegated non-standing tasks whose latest Agent dispatch completed."""
    with closing(connect(database)) as conn:
        return [
            dict(r)
            for r in conn.execute(
                """SELECT t.id, t.title, t.state, t.version, t.done_summary, t.updated_at,
                          r.current_executor_id AS executor_id, MAX(w.updated_at) AS reported_at
                   FROM tasks t
                   JOIN task_responsibilities r
                     ON r.workspace_id=t.workspace_id AND r.task_id=t.id AND r.status='active'
                   JOIN principals p ON p.id=r.current_executor_id AND p.kind='agent'
                   JOIN wake_events w
                     ON w.workspace_id=t.workspace_id AND w.task_id=t.id
                    AND w.origin IN (
                        'workbench.assignment','workbench.handoff',
                        'workbench.resume','workbench.rework','workbench.continue'
                    )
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
                         AND w2.origin IN (
                             'workbench.assignment','workbench.handoff',
                             'workbench.resume','workbench.rework','workbench.continue'
                         )
                         AND w2.status IN ('pending','leased','deferred')
                     )
                   GROUP BY t.id
                   ORDER BY reported_at DESC
                   LIMIT 20""",
                (workspace_id,),
            )
        ]


def _local(ts: str | None, tz: ZoneInfo, fmt: str = "%m-%d %H:%M") -> str:
    """UTC instant ('...Z' or '...+00:00') shown in the workspace's local time."""
    if not ts:
        return ""
    try:
        moment = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
    except ValueError:
        return str(ts)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(tz).strftime(fmt)


def _utc(day: date, tz: ZoneInfo) -> str:
    return (
        datetime(day.year, day.month, day.day, tzinfo=tz)
        .astimezone(UTC)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _today(now: str, tz: ZoneInfo) -> date:
    return datetime.fromisoformat(now[:-1] + "+00:00").astimezone(tz).date()


def _plus_seconds(ts: str, seconds: int) -> str:
    return (datetime.fromisoformat(ts[:-1]) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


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


def _age(ts: str | None, now: str) -> str:
    if not ts:
        return ""
    try:
        then = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
        if then.tzinfo is None:
            then = then.replace(tzinfo=UTC)
        sec = (datetime.fromisoformat(now[:-1] + "+00:00") - then).total_seconds()
    except ValueError:
        return ""
    if sec < 3600:
        return f"{max(1, int(sec // 60))} 分钟"
    if sec < 86400 * 2:
        return f"{int(sec // 3600)} 小时"
    return f"{int(sec // 86400)} 天"


def _list(items, render, empty: str = "暂时没有") -> str:
    if not items:
        return f'<p class="empty">{empty}</p>'
    return "<ul>" + "".join(f"<li>{render(i)}</li>" for i in items) + "</ul>"


def _sniff_raster_mime(raw_bytes: bytes) -> str | None:
    """Allow only raster image formats (png/jpeg/gif/webp) for inline data: rendering."""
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
    """Render inline bytes_b64 attachments as safe raster thumbnails or download chips."""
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
        if kind == "photo":
            if name.lower().endswith(_DANGEROUS_INLINE_EXT):
                continue
            mime = _sniff_raster_mime(raw_bytes)
            if not mime:
                continue
            data_url = f"data:{mime};base64,{clean_b64}"
            items.append(
                f"<div class=att-card><a href='{data_url}' target=_blank rel=noopener "
                f"title='点击查看原图'><img class=att-thumb src='{data_url}' "
                f"alt='{e(name)}' loading=lazy></a>"
                f"<span class=att-cap>{e(name)}</span></div>"
            )
        else:
            data_url = f"data:application/octet-stream;base64,{clean_b64}"
            items.append(
                f"<a class=att-doc download='{e(name)}' href='{data_url}'>📎 {e(name)}</a>"
            )
    return f"<div class=att-grid>{''.join(items)}</div>" if items else ""


def _deliverable_attachments_map(
    database: str, workspace_id: str, task_id: str
) -> dict[str, list[dict]]:
    """Collect inline attachments per deliverable_id on demand from delivery_outbox."""
    out: dict[str, list[dict]] = {}
    with closing(connect(database)) as conn:
        for row in conn.execute(
            """SELECT dedupe_key, payload_json FROM delivery_outbox
               WHERE workspace_id=? AND task_id=? AND dedupe_key LIKE 'dlv-sub:%'
               ORDER BY created_at""",
            (workspace_id, task_id),
        ):
            pl = safe_json_dict(row["payload_json"])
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
    """Extract inline attachments on demand from delivery_outbox."""
    hid = human_row.get("id")
    if not hid:
        return []
    with closing(connect(database)) as conn:
        row = conn.execute(
            "SELECT payload_json FROM delivery_outbox WHERE workspace_id=? AND dedupe_key=?",
            (workspace_id, f"human:{hid}"),
        ).fetchone()
    if not row:
        return []
    pl = safe_json_dict(row["payload_json"])
    atts = pl.get("attachments")
    return atts if isinstance(atts, list) else []


def _nav_entries(owner: bool, requester: bool) -> tuple[tuple[str, str, str], ...]:
    if requester:
        return REQ_NAV
    if owner:
        return (
            *NAV,
            ("devices", "/devices", "设备与 Agent"),
            ("governance", "/governance", "导入与治理"),
        )
    return NAV


def _page(
    title: str,
    active: str,
    body: str,
    now: str,
    tz: ZoneInfo,
    *,
    sub: str = "",
    owner: bool = False,
    requester: bool = False,
    wide: bool = False,
) -> str:
    entries = _nav_entries(owner, requester)
    tabs = "".join(
        f"<a href='{e(url_for(href))}' class='{'on' if key == active else ''}'"
        f"{' aria-current=page' if key == active else ''}>{label}</a>"
        for key, href, label in entries
    )
    stamp = _local(now, tz, "%Y-%m-%d %H:%M")
    mode = "协作端" if requester else ("主人模式" if owner else "只读视图")
    bar = "" if requester else hub("workbench")
    req_css = ""
    if requester:
        from .requester_ui import REQUESTER_CSS

        req_css = REQUESTER_CSS
    form_css = FORM_CSS if (owner or requester) else ""
    return (
        "<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{e(title)}</title>"
        f"<style>{PB_CSS}{CSS}{form_css}{req_css}</style></head><body>{bar}"
        f"<main{' class=wide' if wide else ''}><h1>{e(title)}</h1>"
        f"<div class=sub>{mode} · {stamp}{' · ' + sub if sub else ''}</div>"
        f"<nav>{tabs}</nav>{body}</main></body></html>"
    )


def _spine_totals(rows: list[tuple[str, str | int, str]]) -> str:
    if not rows:
        return ""
    body = "".join(
        f"<div class=wd-trow><span class=k>{e(k)}</span>"
        f"<span class='v{(' ' + cls) if cls else ''}'>{e(str(v))}</span></div>"
        for k, v, cls in rows
    )
    return f"<div class=wd-totals>{body}</div>"


def _sheet_page(
    title: str,
    active: str,
    body: str,
    now: str,
    tz: ZoneInfo,
    *,
    eyebrow: str = "",
    dek: str = "",
    owner: bool = False,
    requester: bool = False,
    spine_extra: str = "",
    mast_cls: str = "wd-mast",
    has_sel: bool = False,
) -> str:
    """Unified B+C two-column sheet used across WorkBench views."""
    entries = _nav_entries(owner, requester)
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
    bar = "" if requester else hub("workbench")
    mode = "协作端" if requester else ("主人模式" if owner else "只读视图")
    eyebrow_text = eyebrow or f"WORKBENCH · {mode}"
    dek_html = f"<p class=wd-mast-dek>{e(dek)}</p>" if dek else ""
    spine = (
        "<aside class=wd-spine>"
        "<div class=wd-spine-date>"
        f"<div class=wd-spine-day>{day_num}<sub>{day_en}</sub></div>"
        f"<div class=wd-spine-month>{month_en}</div>"
        f"<div class=wd-spine-dow>{dow_zh} · {hhmm}</div>"
        "</div>"
        f"<nav class=wd-nav aria-label=板块>{nav_links}</nav>"
        f"{spine_extra}</aside>"
    )
    mast = (
        f"<header class='{mast_cls}'>"
        f"<div><span class=wd-eyebrow>{e(eyebrow_text)}</span>"
        f"<h1>{e(title)}</h1>{dek_html}</div>"
        f"<div class=wd-mast-r><div class=wd-mast-d>{e(local_date)}</div>"
        f"<div class=wd-mast-sub>{e(local_sub)}</div></div>"
        "</header>"
    )
    cols_cls = "wd-cols has-sel" if has_sel else "wd-cols"
    mob_nav = ""
    if not requester:
        last_tab = (
            ("devices", "/devices", "⚡", "Agent")
            if owner
            else ("projects", "/projects", "▤", "项目")
        )
        mob_items = (
            ("work", "/", "✦", "今日"),
            ("calendar", "/calendar", "▦", "日历"),
            ("timeline", "/timeline", "☰", "时间线"),
            last_tab,
        )
        mob_links = "".join(
            f"<a href='{e(url_for(href))}'{' aria-current=page' if key == active else ''}>"
            f"<span class=mi>{ico}</span><span>{lbl}</span></a>"
            for key, href, ico, lbl in mob_items
        )
        mob_nav = f"<nav class=wb-mob-nav aria-label=移动端导航>{mob_links}</nav>"
    pwa_head = (
        "<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
        "<meta name=theme-color content='#F8F7F3'>"
        "<meta name=mobile-web-app-capable content='yes'>"
        "<meta name=apple-mobile-web-app-capable content='yes'>"
        "<meta name=apple-mobile-web-app-title content='WorkBench'>"
        f"<link rel=manifest href='{e(url_for('/manifest.webmanifest'))}'>"
        f"<link rel=icon type='image/svg+xml' href='{e(url_for('/icon.svg'))}'>"
        f"<link rel=apple-touch-icon href='{e(url_for('/icon-192.png'))}'>"
    )
    form_css = FORM_CSS if (owner or requester) else ""
    return (
        f"<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
        f"{pwa_head}<title>{e(title)}</title>"
        f"<style>{PB_CSS}{CSS}{form_css}</style></head><body>{bar}"
        f"<div class=wd-sheet><div class='{cols_cls}'>{spine}"
        f"<main class=wd-flow>{mast}{body}</main>"
        f"</div></div>{mob_nav}</body></html>"
    )


def _pills(base: str, current: str, options, extra: dict) -> str:
    links = []
    target = url_for(base)
    for key, label in options:
        query = urlencode({"range": key, **{k: v for k, v in extra.items() if v}})
        links.append(
            f"<a href='{e(target)}?{e(query)}' class='{'on' if key == current else ''}'>{label}</a>"
        )
    return f"<div class=pills>{''.join(links)}</div>"


def _filters(
    base: str,
    actor,
    database,
    current: dict,
    extra: dict,
    *,
    kind_options: tuple | None = None,
) -> str:
    """Plain GET form; values only narrow the caller's own view (checked again in `views`)."""
    if actor.role == "requester":
        return ""
    with closing(connect(database)) as conn:
        projects = conn.execute(
            "SELECT id, title FROM projects WHERE workspace_id=? ORDER BY title",
            (actor.workspace_id,),
        ).fetchall()
        requesters = conn.execute(
            """SELECT p.id, p.display_name FROM memberships m
               JOIN principals p ON p.id=m.principal_id
               WHERE m.workspace_id=? AND m.role='requester' ORDER BY p.display_name""",
            (actor.workspace_id,),
        ).fetchall()

    def select(name: str, label: str, rows) -> str:
        opts = "".join(
            f"<option value='{e(r[0])}' {'selected' if current.get(name) == r[0] else ''}>"
            f"{e(r[1])}</option>"
            for r in rows
        )
        return (
            f"<label>{label} <select name={name}>"
            f"<option value=''>全部</option>{opts}</select></label>"
        )

    kind_html = ""
    if kind_options:
        opts = "".join(
            f"<option value='{e(k)}'{' selected' if current.get('kind') == k else ''}>"
            f"{e(lbl)}</option>"
            for k, lbl in kind_options
        )
        kind_html = f"<label>类型 <select name=kind>{opts}</select></label>"

    hidden = "".join(
        f"<input type=hidden name='{e(k)}' value='{e(v)}'>" for k, v in extra.items() if v
    )
    any_narrow = bool(current.get("project") or current.get("requester") or current.get("kind"))
    target = url_for(base)
    reset = ""
    if any_narrow:
        reset_qs = urlencode({k: v for k, v in extra.items() if v})
        reset = (
            f"<a href='{e(target)}{'?' + reset_qs if reset_qs else ''}' "
            "style='margin-left:6px'>清除筛选</a>"
        )
    return (
        f"<form class=filters method=get action='{e(target)}'>{hidden}"
        f"{select('project', '项目', projects)}{select('requester', '请求人', requesters)}"
        f"{kind_html}<button type=submit>筛选</button>{reset}</form>"
    )


def _md_inline(escaped: str) -> str:
    """Apply safe inline code and bold styling to already HTML-escaped text."""
    out = re.sub(r"`([^`\n]{1,120})`", r"<code>\1</code>", escaped)
    return re.sub(r"\*\*([^*\n]{1,120})\*\*", r"<strong>\1</strong>", out)


def _md_split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _md_is_sep(line: str) -> bool:
    s = line.strip().strip("|").strip()
    return bool(s) and "-" in s and all(ch in "-:| " for ch in s)


def _md_consume_table(lines: list[str], start: int) -> tuple[str, int]:
    headers = _md_split_row(lines[start].strip())
    i = start + 2
    body_rows: list[list[str]] = []
    while i < len(lines) and "|" in lines[i] and lines[i].strip():
        body_rows.append(_md_split_row(lines[i]))
        i += 1
    ths = "".join(f"<th>{_md_inline(e(c))}</th>" for c in headers)
    trs = "".join(
        "<tr>" + "".join(f"<td>{_md_inline(e(c))}</td>" for c in row) + "</tr>"
        for row in body_rows
    )
    html = (
        f"<div class=md-tbl-wrap><table class=md-tbl><thead><tr>{ths}</tr></thead>"
        f"<tbody>{trs}</tbody></table></div>"
    )
    return html, i


def _md_consume_list(lines: list[str], start: int) -> tuple[str, int]:
    ordered = bool(re.match(r"^\d+[.)、]\s+", lines[start].strip()))
    tag = "ol" if ordered else "ul"
    items: list[str] = []
    i = start
    while i < len(lines):
        m_item = re.match(r"^(?:[-*•]|\d+[.)、])\s+(.+)$", lines[i].strip())
        if not m_item:
            break
        items.append(f"<li>{_md_inline(e(m_item.group(1).strip()))}</li>")
        i += 1
    return f"<{tag} class=md-list>{''.join(items)}</{tag}>", i


def _md_starts_block(lines: list[str], idx: int) -> bool:
    ln = lines[idx].strip()
    if not ln:
        return True
    if re.match(r"^#{1,4}\s+", ln) or re.match(r"^(?:[-*•]|\d+[.)、])\s+", ln):
        return True
    return "|" in ln and idx + 1 < len(lines) and _md_is_sep(lines[idx + 1])


def _render_md(raw: str) -> str:
    """Pure-stdlib, XSS-safe Markdown subset renderer for human-action details and hand-ins."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    lines = text.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i].strip()
        if not ln:
            i += 1
            continue
        if "|" in ln and i + 1 < n and _md_is_sep(lines[i + 1]):
            block, i = _md_consume_table(lines, i)
            out.append(block)
            continue
        hm = re.match(r"^#{1,4}\s+(.+)$", ln)
        if hm:
            out.append(f"<div class=md-h>{_md_inline(e(hm.group(1).strip()))}</div>")
            i += 1
            continue
        if re.match(r"^(?:[-*•]|\d+[.)、])\s+", ln):
            block, i = _md_consume_list(lines, i)
            out.append(block)
            continue
        para = [ln]
        i += 1
        while i < n and not _md_starts_block(lines, i):
            para.append(lines[i].strip())
            i += 1
        out.append("<p class=md-p>" + "<br>".join(_md_inline(e(p)) for p in para) + "</p>")
    return "".join(out)


def _strip_md_plain(text: str) -> str:
    s = re.sub(r"^#{1,4}\s*", "", text or "", flags=re.M)
    s = re.sub(r"[`*]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _clip_sentence(text: str, limit: int = 180) -> tuple[str, bool]:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= limit:
        return s, False
    cut = s[:limit]
    for sep in ("。", "；", "！", "？", ". ", "; "):
        pos = cut.rfind(sep)
        if pos >= limit // 2:
            return cut[: pos + len(sep)].rstrip() + "…", True
    return cut.rstrip() + "…", True


def _human_ask_block(raw: str) -> str:
    """Format a human-action ask body cleanly, folding long details/tables."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    has_table = any(
        "|" in lines[idx]
        and idx + 1 < len(lines)
        and "-" in lines[idx + 1]
        and "|" in lines[idx + 1]
        for idx in range(len(lines))
    )
    if not has_table and len(text) <= 220 and len(lines) <= 3:
        return f"<div class=md-box>{_render_md(text)}</div>"
    lead_lines: list[str] = []
    dec_keys = ("拍板", "请确认", "待确认", "选项", "决策", "决定")
    dec_idx = next(
        (idx for idx, ln in enumerate(lines) if any(k in ln for k in dec_keys) and "|" not in ln),
        None,
    )
    for ln in lines[dec_idx:] if dec_idx is not None else lines:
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
        "<details class=fold-list style='margin-top:6px'>"
        f"<summary>展开完整说明与排查详情（共 {len(text)} 字）</summary>"
        f"<div class=md-box>{_render_md(text)}</div></details>"
    )


def _strip_source_stamp(raw: str) -> str:
    lines = (raw or "").replace("\r\n", "\n").splitlines()
    while lines and (not lines[0].strip() or lines[0].strip().startswith("来源时间")):
        lines.pop(0)
    return "\n".join(lines).strip()


def _render_handin_card(raw_block: str) -> str:
    """Render an Agent hand-in summary cleanly: outcome first, step summary second."""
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
            rows.append(
                f"<div class='{row_cls}'><span class=hk>{e(label)}</span>"
                f"<span class=hv>{e(clipped)}</span></div>"
            )
    if rows:
        digest_html = f"<div class=handin-digest>{''.join(rows)}</div>"
        if any_clipped or len(clean) > 260:
            digest_html += (
                "<details class=fold-list style='margin-top:6px'>"
                f"<summary>展开完整交单汇报（共 {len(clean)} 字）</summary>"
                f"<div class=md-box>{_render_md(clean)}</div></details>"
            )
        return digest_html
    lead, was_cut = _clip_sentence(_strip_md_plain(clean), 220)
    html = f"<div class=md-lead>{e(lead)}</div>"
    if was_cut or "\n" in clean:
        html += (
            "<details class=fold-list style='margin-top:6px'>"
            f"<summary>展开完整交单汇报（共 {len(clean)} 字）</summary>"
            f"<div class=md-box>{_render_md(clean)}</div></details>"
        )
    return html


def _human_detail(h: dict, names: dict) -> tuple[str, bool, bool]:
    """Return (summary HTML, can_apply_proposal, needs_delay_kind)."""
    del names
    payload = safe_json_dict(h.get("request_json"))
    kind = payload.get("kind")
    bits: list[str] = []
    ask_html = _human_ask_block(str(payload["ask"])) if payload.get("ask") else ""
    can_apply, needs_delay = False, False
    if kind == "proposed_change":
        fields = payload.get("fields") or {}
        curr = payload.get("current") or {}
        diffs = []
        for k, v in fields.items():
            old_v = (
                curr.get("official_due_local") or curr.get(k)
                if k == "official_due_local"
                else curr.get(k)
            )
            shown_old = old_v if old_v not in (None, "") else "无"
            diffs.append(f"{e(k)}: {e(shown_old)} → {e(v)}")
            if k in ("official_due_local", "official_due_at", "soft_due_at"):
                needs_delay = True
        if diffs:
            bits.append("提议变更：" + "；".join(diffs))
        if payload.get("reason"):
            bits.append(f"理由：{e(payload['reason'])}")
        can_apply = bool(h.get("task_id") and fields)
    elif kind == "import_due_changed":
        bits.append(
            f"导入对比（{e(payload.get('external_key'))}）："
            f"{e(payload.get('current') or '无')} → {e(payload.get('imported'))}"
        )
        can_apply, needs_delay = bool(h.get("task_id") and payload.get("imported")), True
    elif kind == "import_missing":
        bits.append(f"导入表未再出现（{e(payload.get('external_key'))}），确认是否已结案")
        can_apply = bool(h.get("task_id"))
    elif kind == "promotion_review":
        ev = payload.get("evidence") or {}
        bits.append(
            f"建议升到 {e(payload.get('target_level'))}"
            f"（成功 {ev.get('verified_successes', 0)}/{ev.get('completed_runs', 0)}，"
            f"返工 {ev.get('rework_count', 0)}）"
        )
        can_apply = bool(h.get("task_id") and payload.get("target_level"))
    meta_part = f"<div class=meta>{' · '.join(bits)}</div>" if bits else ""
    return meta_part + ask_html, can_apply, needs_delay


def _short(text: str, n: int = 60) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n] + "…"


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
    """Short names for prose: 'Antigravity (agy) · Host [hex]' -> 'Host 的 agy'."""
    out = {}
    for pid, name in names.items():
        name_s = str(name or pid)
        m = _CLIENT_NAME.match(name_s)
        if m:
            client = m.group(1) or m.group(2)
            out[pid] = f"{m.group(3)} 的 {client}"
        else:
            m2 = re.match(r"^.+\(([A-Za-z][\w-]*)\)$", name_s)
            out[pid] = m2.group(1) if m2 else _FINGERPRINT_TAIL.sub("", name_s)
    if owner_id:
        out[owner_id] = "你"
    return out


def _with_short_names(text: str, names: dict, short: dict) -> str:
    for pid, full in sorted(names.items(), key=lambda kv: -len(str(kv[1] or ""))):
        if full and short.get(pid) and full != short[pid]:
            text = text.replace(str(full), short[pid])
    return text


def _sp(name: str) -> str:
    """Add a space only after a Latin-script name."""
    return f"{name} " if name and name[-1].isascii() else name
