"""Shared look of the home panels. The 2026-12-06 rework lifts B's masthead + 5-stat summary
and C's spine/no-card agenda flow into the shared base so every WorkBench page reads as the same
designed sheet (/, /calendar, /timeline, /projects). Each panel still sets its own --pb-* vars."""

import json
import os
from html import escape

PB_CSS = r"""
/* 面板底座 v2 · 方向 B 报头 + 方向 C 脊柱（2026-12-06 选定 B+C 组合）
   - 颜色含义：accent=可点/进行中，warn=要注意，ok=好转/完成，bad=出错
   - mark（朱砂印记）保留给 NOW 槽、按钮高亮和 alert 左彩条
   - 主字体用衬线数字（Fraunces/Noto Serif SC）读大号数字，正文无衬线 */
:root{
  --pb-bg:#F8F7F3;--pb-panel:#FFFFFF;--pb-field:#FFFFFF;--pb-hover:#F2F0EA;
  --pb-surface-alt:#F2F0EA;
  --pb-ink:#1D1D1C;--pb-ink-2:#4A4A47;--pb-muted:#8A857A;--pb-muted-2:#B5B3AC;
  --pb-line:#E2DED3;--pb-line-strong:#B9B1A0;
  --pb-accent:#1F3A6B;--pb-accent-ink:#FFFFFF;--pb-accent-soft:#E7EDF7;
  --pb-warn:#8B6A14;--pb-warn-soft:#F6EDD2;
  --pb-ok:#3B6B2E;--pb-ok-soft:#E6EFE3;
  --pb-bad:#B1452E;--pb-bad-soft:#F6E5DE;
  --pb-mark:#B1452E;--pb-mark-soft:#F6E5DE;
  --pb-mkt-up:#D1242F;--pb-mkt-down:#1A7F37;
  --pb-hub-bg:#1D1D1C;--pb-hub-ink:#DEDAD0;--pb-hub-on:#2A2A28;
  --pb-font:"Inter",-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
  --pb-num:"Fraunces","Source Serif 4","Noto Serif SC",Georgia,serif;
  --pb-mono:ui-monospace,"JetBrains Mono","Cascadia Mono",Consolas,"SF Mono",Menlo,monospace;
  --pb-fs-xs:11.5px;--pb-fs-sm:12.5px;--pb-fs:14.5px;--pb-fs-md:16px;--pb-fs-lg:22px;--pb-fs-xl:32px;
  --pb-r:4px;--pb-r-lg:6px;--pb-gap:16px;
}
@media (prefers-color-scheme:dark){:root{
  --pb-bg:#111315;--pb-panel:#1A1D21;--pb-field:#14171A;--pb-hover:#23272C;
  --pb-surface-alt:#1F2225;
  --pb-ink:#E6E9EC;--pb-ink-2:#C9CDD3;--pb-muted:#9AA3AE;--pb-muted-2:#6B7380;
  --pb-line:#2D3238;--pb-line-strong:#434A52;
  --pb-accent:#4C8DFF;--pb-accent-ink:#0B1220;--pb-accent-soft:#1A2740;
  --pb-warn:#E8A15A;--pb-warn-soft:#3A2D14;
  --pb-ok:#5BC27A;--pb-ok-soft:#153218;
  --pb-bad:#F07070;--pb-bad-soft:#3B1A14;
  --pb-mark:#F07070;--pb-mark-soft:#3B1A14;
  --pb-mkt-up:#F26B6B;--pb-mkt-down:#4CC07A;
  --pb-hub-bg:#0B0D0F;--pb-hub-ink:#E6E9EC;--pb-hub-on:#23272C;
}}
.pb-hub{position:sticky;top:0;z-index:1000;display:flex;flex-wrap:nowrap;margin:0;border:0;align-items:center;gap:2px;height:38px;padding:0 24px;
  background:var(--pb-hub-bg);color:var(--pb-hub-ink);font:400 12.5px/1 var(--pb-font);overflow-x:auto;scrollbar-width:none}
.pb-hub::-webkit-scrollbar{display:none}
.pb-hub b{font-weight:600;margin-right:14px;white-space:nowrap;letter-spacing:.02em}
.pb-hub a{color:inherit!important;text-decoration:none!important;border:0!important;padding:9px 11px;border-radius:3px;opacity:.6;white-space:nowrap}
.pb-hub a:hover{opacity:.95;background:var(--pb-hub-on)}
.pb-hub a[aria-current]{opacity:1;background:var(--pb-hub-on);font-weight:500}
.pb-hub a:focus-visible{outline:2px solid var(--pb-accent);outline-offset:1px}
.pb-num{font-family:var(--pb-mono);font-variant-numeric:tabular-nums}
@media (max-width:520px){.pb-hub{padding:0 10px}.pb-hub b{display:none}.pb-hub a{padding:9px 7px}}

/* --------------- Shared WorkBench B+C sheet (2026-12-06 unified rework) --------------- */
.wd-sheet{max-width:1340px;margin:0 auto;padding:32px 32px 80px;color:var(--pb-ink);overflow-x:clip;
  font:var(--pb-fs)/1.55 var(--pb-font);-webkit-font-smoothing:antialiased}
@media (min-width:1680px){.wd-sheet{max-width:1540px}}
body{background:var(--pb-bg)}
input[type=hidden]{display:none!important}

/* Two-column C layout: left sticky date/nav spine + right borderless agenda flow */
.wd-cols{display:grid;grid-template-columns:276px minmax(0,1fr);gap:44px;align-items:start}
.wd-cols>*{min-width:0;max-width:100%}
.wd-spine{position:sticky;top:56px;align-self:start;min-width:0;max-height:calc(100vh - 76px);overflow:auto;
  padding-right:6px;scrollbar-width:thin;word-break:keep-all}
.wd-spine-date{padding:0 0 18px;border-bottom:1px solid var(--pb-line)}
.wd-spine-day{font:300 64px/0.95 var(--pb-num);letter-spacing:-.04em;color:var(--pb-ink);font-feature-settings:"ss01"}
.wd-spine-day sub{font:400 17px/1 var(--pb-mono);letter-spacing:.06em;color:var(--pb-muted);vertical-align:4px;margin-left:6px;text-transform:uppercase}
.wd-spine-month{font:11.5px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.14em;text-transform:uppercase;margin-top:10px}
.wd-spine-dow{font:400 14.5px/1.2 var(--pb-font);color:var(--pb-ink-2);margin-top:6px}
.wd-spine .wd-nav{display:flex;flex-direction:column;gap:2px;margin:18px 0 0;padding:0;border:0}
.wd-spine .wd-nav a{padding:7px 10px 7px 12px;color:var(--pb-muted);font-size:14.5px;display:flex;align-items:baseline;
  justify-content:space-between;text-decoration:none;border:0;border-left:2px solid transparent;border-radius:0 4px 4px 0;transition:background .12s,color .12s}
.wd-spine .wd-nav a:hover{color:var(--pb-ink);background:var(--pb-hover)}
.wd-spine .wd-nav a[aria-current]{color:var(--pb-ink);font-weight:600;border-left-color:var(--pb-accent);background:var(--pb-accent-soft)}
.wd-spine .wd-nav a .n{font:11.5px/1 var(--pb-mono);color:var(--pb-muted-2);font-variant-numeric:tabular-nums;margin-left:10px;white-space:nowrap}
.wd-spine .wd-totals{margin-top:20px;padding-top:14px;border-top:1px solid var(--pb-line)}
.wd-spine .wd-totals .wd-trow{display:flex;justify-content:space-between;align-items:baseline;padding:5px 2px;font-size:13px}
.wd-spine .wd-totals .wd-trow .k{color:var(--pb-muted)}
.wd-spine .wd-totals .wd-trow .v{font:500 13.5px/1 var(--pb-mono);color:var(--pb-ink);font-variant-numeric:tabular-nums;white-space:nowrap}
.wd-spine .wd-totals .wd-trow .v.alert{color:var(--pb-mark)}
.wd-spine .wd-totals .wd-trow .v.warn{color:var(--pb-warn)}
.wd-spine-rail{margin-top:18px;padding-top:14px;border-top:1px solid var(--pb-line)}

/* Right flow: borderless paper surface, always stretches full column width */
main.wd-flow,.wd-flow{min-width:0;width:100%;max-width:none;margin:0;padding:0}

/* Masthead (B style) */
.wd-mast,.wd-mast-inner{display:grid;grid-template-columns:1fr auto;align-items:end;gap:20px;
  padding:0 0 12px;margin:0 0 16px;border-bottom:1px solid var(--pb-line-strong)}
/* The spine already carries today's date: the masthead date beside it only repeated it */
.wd-cols .wd-mast-r{display:none}
.wd-cols .wd-mast{grid-template-columns:1fr}
.wd-mast .wd-eyebrow,.wd-mast-inner .wd-eyebrow{font:600 11px/1 var(--pb-mono);letter-spacing:.14em;
  color:var(--pb-muted);text-transform:uppercase;display:block;margin-bottom:8px}
.wd-mast h1,.wd-mast-inner h1,.wd-mast-inner .wd-mast-title{font:500 30px/1.15 var(--pb-font);letter-spacing:-.018em;margin:0;color:var(--pb-ink)}
.wd-mast .wd-dek,.wd-mast .wd-mast-dek,.wd-mast-inner .wd-mast-dek{color:var(--pb-muted);font-size:13.5px;margin:6px 0 0}
.wd-mast .wd-mast-r,.wd-mast-inner .wd-mast-r{text-align:right}
.wd-mast .wd-mast-d,.wd-mast-inner .wd-mast-d{font:400 28px/1 var(--pb-num);color:var(--pb-ink);font-feature-settings:"ss01";text-align:right}
.wd-mast .wd-mast-sub,.wd-mast-inner .wd-mast-sub{font:11.5px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.08em;margin-top:6px;text-transform:uppercase;text-align:right}

/* Legacy top tabs kept styled if used on sub-pages */
.wd-tabs{display:flex;flex-wrap:wrap;gap:24px;padding:14px 0;margin:0 0 18px;border-bottom:1px solid var(--pb-line)}
.wd-tabs a{padding:4px 0;color:var(--pb-muted);font-size:14px;border-bottom:2px solid transparent;text-decoration:none}
.wd-tabs a:hover{color:var(--pb-ink-2)}
.wd-tabs a[aria-current],.wd-tabs a.on{color:var(--pb-ink);border-bottom-color:var(--pb-accent);font-weight:500}

/* 5-stat summary (B large serif numbers) */
.wd-summary{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:1px;background:var(--pb-line);
  border:1px solid var(--pb-line);border-radius:var(--pb-r);overflow:hidden;margin:0 0 26px}
.wd-summary .wd-stat{background:var(--pb-panel);padding:16px 20px}
.wd-summary .wd-stat .wd-k{font:600 11px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.1em;text-transform:uppercase;display:block;margin-bottom:8px}
.wd-summary .wd-stat .wd-n{font:500 32px/1 var(--pb-num);color:var(--pb-ink);font-feature-settings:"ss01";font-variant-numeric:tabular-nums}
.wd-summary .wd-stat .wd-s{font-size:12.5px;color:var(--pb-muted);margin-top:5px}
.wd-summary .wd-stat.warn .wd-n{color:var(--pb-warn)}
.wd-summary .wd-stat.alert .wd-n{color:var(--pb-mark)}
@media (max-width:900px){.wd-summary{grid-template-columns:repeat(2,1fr)}.wd-summary .wd-stat:last-child:nth-child(odd){grid-column:1 / -1}}
@media (max-width:520px){.wd-summary{grid-template-columns:1fr}}

/* Focus trio (B 3-card grid with left vermilion/neutral stripe) */
.wd-focus{display:grid;grid-template-columns:1.35fr 1fr 1fr;gap:14px;margin:0 0 32px}
.wd-focus-row{background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r);
  padding:16px 18px 16px 20px;position:relative;overflow:hidden;display:flex;flex-direction:column;gap:8px;min-width:0}
.wd-focus-row:before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;background:var(--pb-line-strong)}
.wd-focus-row.now:before{background:var(--pb-mark)}
.wd-focus-row .wd-fk{font:600 10.5px/1 var(--pb-mono);letter-spacing:.14em;color:var(--pb-muted);text-transform:uppercase}
.wd-focus-row.now .wd-fk{color:var(--pb-mark)}
.wd-focus-row .wd-ft{font:500 16px/1.4 var(--pb-font);letter-spacing:-.005em;color:var(--pb-ink);flex:1}
.wd-focus-row .wd-ft a{color:var(--pb-ink);text-decoration:none;border-bottom:1px solid transparent}
.wd-focus-row .wd-ft a:hover{border-bottom-color:var(--pb-line-strong)}
.wd-focus-row .wd-fm{font:12px/1.4 var(--pb-mono);color:var(--pb-muted);letter-spacing:.01em}
.wd-focus-empty{padding:14px 18px;border:1px dashed var(--pb-line);border-radius:var(--pb-r);color:var(--pb-muted);font-size:13.5px;margin-bottom:28px;background:transparent}
@media (max-width:860px){.wd-focus{grid-template-columns:1fr}}

/* Agenda sections: C borderless container + B header & left-striped event cards */
section.wd-section,.wd-section{background:transparent!important;border:0!important;border-radius:0!important;padding:0!important;margin:0 0 32px}
.wd-sec-head{display:flex;align-items:baseline;flex-wrap:wrap;gap:12px;padding:0 0 9px;margin-bottom:12px;border-bottom:1px solid var(--pb-line)}
.wd-sec-head .wd-n{font:500 22px/1 var(--pb-num);color:var(--pb-ink);font-variant-numeric:tabular-nums;min-width:30px;letter-spacing:-.02em}
.wd-sec-head .wd-n.warn{color:var(--pb-warn)}
.wd-sec-head .wd-n.alert{color:var(--pb-mark)}
.wd-sec-head .wd-n.zero{color:var(--pb-muted-2)}
.wd-sec-head h3{margin:0;font:500 16px/1.2 var(--pb-font);letter-spacing:-.005em;color:var(--pb-ink);white-space:nowrap}
.wd-sec-head .wd-hint{margin-left:auto;font:11px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.05em;
  padding:3px 8px;background:var(--pb-surface-alt);border-radius:3px}

/* Event card row (B style: crisp white card with left colored bar) */
.wd-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:16px;padding:12px 16px 12px 18px;
  background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r);margin-bottom:8px;
  align-items:center;position:relative;transition:border-color .12s}
.wd-row:hover{border-color:var(--pb-line-strong)}
.wd-row:last-child{margin-bottom:0}
.wd-row:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--pb-line-strong);border-radius:var(--pb-r) 0 0 var(--pb-r)}
.wd-row.alert:before,.wd-row.now:before{background:var(--pb-mark);width:4px}
.wd-row.warn:before{background:var(--pb-warn);width:3px}
.wd-row.ok:before{background:var(--pb-ok);width:3px}
.wd-row.do:before{background:var(--pb-accent);width:3px}
.wd-row.hollow:before{background:var(--pb-muted-2);width:2px}
.wd-row.quiet-day{background:transparent;border-color:transparent;border-bottom:1px solid var(--pb-line);border-radius:0;padding:8px 12px 8px 16px;margin-bottom:0;opacity:.75}
.wd-row.quiet-day:before{background:var(--pb-line);width:2px;border-radius:0}
.wd-row .wd-body{min-width:0}
.wd-row .wd-t{font-size:14.5px;line-height:1.45;color:var(--pb-ink);font-weight:500}
.wd-row .wd-t a{color:inherit;text-decoration:none;border-bottom:1px solid transparent}
.wd-row .wd-t a:hover{border-bottom-color:var(--pb-line-strong)}
.wd-row .wd-m{font:12px/1.55 var(--pb-mono);color:var(--pb-muted);margin-top:4px;letter-spacing:.01em;overflow-wrap:anywhere}
.wd-row .wd-m .sep{color:var(--pb-muted-2);margin:0 7px}
.wd-row .wd-r{text-align:right;white-space:nowrap}
.wd-row .wd-r form.inline-act{margin:0;flex-wrap:wrap;justify-content:flex-end}
.wd-row.stacked{grid-template-columns:minmax(0,1fr);gap:10px;align-items:stretch}
.wd-row.stacked .wd-r{text-align:left;white-space:normal;display:flex;flex-wrap:wrap;align-items:center;gap:8px;
  justify-content:flex-start;padding-top:10px;border-top:1px solid var(--pb-line)}
.wd-row.stacked .wd-r form.inline-act{justify-content:flex-start;gap:8px;flex:1 1 280px}
.wd-row.stacked .wd-r form.inline-act input:not([type=checkbox]):not([type=radio]):not([type=file]):not([type=hidden]){flex:1 1 220px;min-width:180px}
.wd-row.stacked .wd-r .review-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;width:100%;
  background:transparent;border:0;padding:0;margin:0}
.wd-row.stacked .wd-r .review-bar>form.inline-act:first-child{flex:0 0 auto}
.wd-row.stacked .wd-r .review-bar>form.inline-act:last-child{flex:1 1 300px}
.md-lead{font-size:13px;line-height:1.55;color:var(--pb-ink-2);margin-top:6px;overflow-wrap:anywhere}
.md-box{background:var(--pb-bg);border:1px solid var(--pb-line);border-radius:var(--pb-r);padding:10px 12px;margin-top:6px;
  font-size:13px;line-height:1.6;color:var(--pb-ink);overflow-wrap:anywhere}
.md-box .md-h{font-weight:600;color:var(--pb-ink);margin:8px 0 4px;font-size:13.5px}
.md-box .md-h:first-child{margin-top:0}
.md-box .md-p{margin:4px 0}
.md-box .md-list{margin:4px 0 6px;padding-left:18px}
.md-box .md-list li{margin:2px 0}
.md-box code{font:12px var(--pb-mono);background:var(--pb-surface-alt);padding:1px 4px;border-radius:3px}
.md-tbl-wrap{overflow-x:auto;margin:6px 0;max-width:100%}
.md-tbl{width:100%;border-collapse:collapse;font-size:12px;line-height:1.45}
.md-tbl th,.md-tbl td{border:1px solid var(--pb-line);padding:5px 8px;text-align:left;vertical-align:top}
.md-tbl th{background:var(--pb-surface-alt);font-weight:600;white-space:nowrap}
.handin-digest{background:var(--pb-bg);border:1px solid var(--pb-line);border-radius:var(--pb-r);padding:9px 12px;margin-top:6px;
  display:flex;flex-direction:column;gap:5px;font-size:13px;line-height:1.55;color:var(--pb-ink)}
.handin-row{display:grid;grid-template-columns:4.8em minmax(0,1fr);gap:8px;align-items:baseline}
.handin-row .hk{font-size:11.5px;color:var(--pb-muted);font-weight:600;white-space:nowrap}
.handin-row .hv{overflow-wrap:anywhere}
.handin-row.hi-done .hk{color:var(--pb-ok)}
.handin-row.hi-warn .hk{color:var(--pb-warn)}

/* Small chip for inline tags */
.wd-chip{display:inline-block;font:10.5px/1 var(--pb-mono);padding:3px 7px;border-radius:3px;
  background:var(--pb-surface-alt);color:var(--pb-muted);letter-spacing:.06em;text-transform:uppercase;margin-right:4px;vertical-align:middle}
.wd-chip.ok{background:var(--pb-ok-soft);color:var(--pb-ok)}
.wd-chip.do{background:var(--pb-accent-soft);color:var(--pb-accent)}
.wd-chip.warn{background:var(--pb-warn-soft);color:var(--pb-warn)}
.wd-chip.mark,.wd-chip.bad,.wd-chip.alert{background:var(--pb-mark-soft);color:var(--pb-mark)}
.wd-chip.v{text-transform:none;letter-spacing:.02em}

.wd-quiet{font-style:italic;color:var(--pb-muted);padding:16px 0 0;border-top:1px dashed var(--pb-line);margin:20px 0 28px;font-size:13.5px}
.wd-empty{color:var(--pb-muted);font-size:13.5px;padding:12px 0;font-style:italic}
.mobile-rail-fold>summary{display:none;cursor:pointer;font-size:13px;font-weight:600;color:var(--pb-accent);padding:8px 10px;
  border:1px solid var(--pb-line);border-radius:var(--pb-r);background:var(--pb-panel);margin-bottom:10px}
.att-grid{display:flex;flex-wrap:wrap;gap:10px;margin:8px 0}
.att-card{display:inline-flex;flex-direction:column;gap:4px;padding:6px;background:var(--pb-panel);
  border:1px solid var(--pb-line);border-radius:var(--pb-r);max-width:220px}
.att-card a{border:0}
.att-thumb{display:block;max-width:200px;max-height:150px;width:auto;height:auto;border-radius:3px;object-fit:contain;background:var(--pb-bg)}
.att-cap{font-size:11.5px;color:var(--pb-muted);word-break:break-all}
.att-doc{display:inline-flex;align-items:center;gap:4px;font-size:12.5px;padding:4px 9px;border:1px solid var(--pb-line);
  border-radius:var(--pb-r);background:var(--pb-panel);color:var(--pb-ink)}

/* Narrow screens (<=1000px): stack spine cleanly above flow, except task detail goes on top */
@media (max-width:1000px){
  .wd-sheet{padding:22px 18px 60px}
  .wd-cols{grid-template-columns:1fr;gap:14px}
  .wd-cols.has-sel{display:flex;flex-direction:column}
  .wd-cols.has-sel main.wd-flow{order:-1}
  .wd-cols.has-sel .wd-spine{border-bottom:0;border-top:1px solid var(--pb-line-strong);padding-top:14px}
  .mobile-rail-fold>summary{display:block}
  .wd-spine{position:static;max-height:none;overflow:visible;padding-right:0;padding-bottom:10px;border-bottom:1px solid var(--pb-line-strong)}
  .wd-spine-date{display:flex;align-items:baseline;gap:12px;padding-bottom:8px}
  .wd-spine-day{font-size:28px}
  .wd-spine-day sub{font-size:13px;vertical-align:2px}
  .wd-mast .wd-eyebrow{display:none}
  .wd-mast h1{font-size:24px}
  .wd-spine-month,.wd-spine-dow{margin-top:0}
  .wd-spine .wd-nav{flex-direction:row;flex-wrap:wrap;gap:4px 12px;margin-top:12px}
  .wd-spine .wd-nav a{padding:5px 10px;border-left:0;border-bottom:2px solid transparent;border-radius:3px}
  .wd-spine .wd-nav a[aria-current]{border-bottom-color:var(--pb-accent)}
  .wd-spine .wd-totals{display:flex;flex-wrap:wrap;gap:8px 20px;margin-top:12px;padding-top:10px}
  .wd-spine .wd-totals .wd-trow{gap:8px}
}
@media (max-width:640px){
  .wd-mast,.wd-mast-inner{grid-template-columns:1fr;gap:10px}
  .wd-mast .wd-mast-r,.wd-mast-inner .wd-mast-r,.wd-mast .wd-mast-d,.wd-mast .wd-mast-sub,.wd-mast-inner .wd-mast-d,.wd-mast-inner .wd-mast-sub{text-align:left}
  .wd-row{grid-template-columns:1fr;gap:10px;align-items:start}
  .wd-row .wd-r{text-align:left;justify-content:flex-start}
  .wd-sheet{padding:14px 12px 92px}
  .wd-summary{grid-template-columns:repeat(2,minmax(0,1fr))}
  .wd-summary .wd-stat{padding:12px 14px}
  .wd-summary .wd-stat .wd-n{font-size:24px}
  .wd-summary .wd-stat:last-child:nth-child(odd){grid-column:1 / -1}
}
/* Mobile PWA bottom tab bar & touch-first ordering */
.wb-mob-nav{display:none}
.mob-quick-add{display:none}
@media (max-width:760px){
  .wd-cols{display:flex;flex-direction:column;gap:16px}
  .wd-cols main.wd-flow{order:-1}
  .wd-cols .wd-spine{border-bottom:0;border-top:1px solid var(--pb-line-strong);padding-top:14px}
  .wd-spine .wd-nav{display:none}
  .wd-sheet{padding-bottom:92px}
  .mob-quick-add{display:flex;gap:8px;align-items:center;margin:0 0 16px;padding:10px 12px;
    background:var(--pb-panel);border:1px solid var(--pb-line);border-radius:var(--pb-r-lg)}
  .mob-quick-add input[type=text]{flex:1;min-width:0;font-size:16px;padding:8px 10px;
    border:1px solid var(--pb-line);border-radius:var(--pb-r);background:var(--pb-bg);color:var(--pb-ink)}
  .mob-quick-add button{min-height:40px;padding:0 14px;font-size:14px;font-weight:600;border-radius:var(--pb-r);
    border:1px solid var(--pb-accent);background:var(--pb-accent);color:var(--pb-accent-ink);white-space:nowrap}
  .wd-row .wd-r button{min-height:38px;padding:6px 12px;font-size:13px}
  .wb-mob-nav{display:grid;grid-template-columns:repeat(4,1fr);position:fixed;left:0;right:0;bottom:0;z-index:950;
    background:var(--pb-panel);border-top:1px solid var(--pb-line-strong);
    padding:6px 6px calc(6px + env(safe-area-inset-bottom));box-shadow:0 -2px 10px rgba(0,0,0,.06)}
  .wb-mob-nav a{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;
    padding:6px 4px;border:0;border-radius:var(--pb-r);color:var(--pb-muted);text-decoration:none;font-size:11.5px;font-weight:500}
  .wb-mob-nav a .mi{font-size:16px;line-height:1}
  .wb-mob-nav a[aria-current]{color:var(--pb-accent);background:var(--pb-accent-soft);font-weight:600}
}
"""

def nav_links() -> list[dict[str, str]]:
    """Optional cross-panel navigation links from WORKBENCH_NAV_LINKS_JSON (default empty)."""
    raw = (os.environ.get("WORKBENCH_NAV_LINKS_JSON") or "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        href = str(item.get("href") or "").strip()
        label = str(item.get("label") or "").strip()
        key = str(item.get("key") or "").strip()
        if href and label:
            out.append({"href": href, "label": label, "key": key})
    return out


def assistant_name() -> str:
    """What this deployment calls its assistant (WORKBENCH_ASSISTANT_NAME, default 助手)."""
    name = os.environ.get("WORKBENCH_ASSISTANT_NAME", "").strip()
    return name[:20] if name else "助手"


def base_path() -> str:
    """Normalized reverse-proxy mount prefix from WORKBENCH_BASE_PATH ('' or '/app/workbench')."""
    raw = (os.environ.get("WORKBENCH_BASE_PATH") or "").strip().rstrip("/")
    if not raw or raw == "/":
        return ""
    return raw if raw.startswith("/") else "/" + raw


def url_for(path: str) -> str:
    """Prepend WORKBENCH_BASE_PATH to an internal path (e.g. '/', '/task/1', '/owner/ops')."""
    prefix = base_path()
    if not path:
        return prefix or "/"
    if path.startswith(("http://", "https://", "data:", "#", "//")):
        return path
    norm = path if path.startswith("/") else "/" + path
    if prefix and (norm == prefix or norm.startswith(prefix + "/")):
        return norm
    return f"{prefix}{norm}" if prefix else norm


def hub(active: str) -> str:
    """Optional cross-panel navigation bar configured via WORKBENCH_NAV_LINKS_JSON."""
    links = nav_links()
    if not links:
        return ""
    title = escape(os.environ.get("WORKBENCH_HUB_TITLE", "WorkBench").strip() or "WorkBench")
    asst = escape(assistant_name())
    anchors = []
    for item in links:
        href = escape(item["href"], quote=True)
        label = escape(item["label"].replace("{assistant}", asst))
        key = item["key"]
        curr = ' aria-current="page"' if key and key == active else ""
        k_attr = f' data-k="{escape(key, quote=True)}"' if key else ""
        anchors.append(f'<a href="{href}"{k_attr}{curr}>{label}</a>')
    return f'<nav class="pb-hub" aria-label="{title}"><b>{title}</b>{"".join(anchors)}</nav>'
