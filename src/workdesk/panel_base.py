"""Shared look of the home panels. The 2026-12-06 rework lifts B's masthead + 5-stat summary
and C's spine/no-card agenda flow into the shared base so every WorkBench page reads as the same
designed sheet (/, /calendar, /timeline, /projects). Each panel still sets its own --pb-* vars."""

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

/* --------------- Shared WorkBench sheet (panels 2026-12-06 rework) --------------- */
.wd-sheet{max-width:1180px;margin:0 auto;padding:36px 32px 80px;color:var(--pb-ink);
  font:var(--pb-fs)/1.55 var(--pb-font);-webkit-font-smoothing:antialiased}
body{background:var(--pb-bg)}
/* Masthead */
.wd-mast{display:grid;grid-template-columns:1fr auto;align-items:end;gap:20px;
  padding:0 0 18px;border-bottom:1px solid var(--pb-line-strong)}
.wd-mast .wd-eyebrow{font:600 11px/1 var(--pb-mono);letter-spacing:.14em;
  color:var(--pb-muted);text-transform:uppercase;display:block;margin-bottom:10px}
.wd-mast h1{font:500 30px/1.1 var(--pb-font);letter-spacing:-.015em;margin:0 0 4px}
.wd-mast .wd-dek{color:var(--pb-muted);font-size:14px;margin:0}
.wd-mast .wd-mast-r{text-align:right}
.wd-mast .wd-mast-d{font:400 30px/1 var(--pb-num);color:var(--pb-ink);font-feature-settings:"ss01"}
.wd-mast .wd-mast-sub{font:11.5px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.08em;margin-top:6px;text-transform:uppercase}

/* Panel tabs */
.wd-tabs{display:flex;flex-wrap:wrap;gap:24px;padding:18px 0;margin:0 0 12px;border-bottom:1px solid var(--pb-line)}
.wd-tabs a{padding:4px 0;color:var(--pb-muted);font-size:14px;border-bottom:2px solid transparent;text-decoration:none}
.wd-tabs a:hover{color:var(--pb-ink-2)}
.wd-tabs a[aria-current],.wd-tabs a.on{color:var(--pb-ink);border-bottom-color:var(--pb-accent);font-weight:500}

/* 5-stat summary (large numbers) */
.wd-summary{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:1px;background:var(--pb-line);
  border:1px solid var(--pb-line);border-radius:var(--pb-r);overflow:hidden;margin:22px 0 28px}
.wd-summary .wd-stat{background:var(--pb-panel);padding:16px 20px}
.wd-summary .wd-stat .wd-k{font:600 11px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.1em;text-transform:uppercase;display:block;margin-bottom:8px}
.wd-summary .wd-stat .wd-n{font:500 32px/1 var(--pb-num);color:var(--pb-ink);font-feature-settings:"ss01";font-variant-numeric:tabular-nums}
.wd-summary .wd-stat .wd-s{font-size:12.5px;color:var(--pb-muted);margin-top:4px}
.wd-summary .wd-stat.warn .wd-n{color:var(--pb-warn)}
.wd-summary .wd-stat.alert .wd-n{color:var(--pb-mark)}
@media (max-width:900px){.wd-summary{grid-template-columns:repeat(2,1fr)}.wd-summary .wd-stat:last-child:nth-child(odd){grid-column:1 / -1}}
@media (max-width:520px){.wd-summary{grid-template-columns:1fr}}

/* Spine + agenda two-column layout */
.wd-cols{display:grid;grid-template-columns:240px 1fr;gap:48px;align-items:start}
.wd-spine{position:sticky;top:60px;align-self:start;min-width:0}
.wd-spine .wd-nav{display:flex;flex-direction:column;gap:2px;margin:4px 0 0}
.wd-spine .wd-nav a{padding:5px 0;color:var(--pb-muted);font-size:14.5px;display:flex;align-items:baseline;justify-content:space-between;text-decoration:none;border:0}
.wd-spine .wd-nav a:hover{color:var(--pb-ink)}
.wd-spine .wd-nav a[aria-current]{color:var(--pb-ink);font-weight:500}
.wd-spine .wd-nav a .n{font:12px/1 var(--pb-mono);color:var(--pb-muted-2);font-variant-numeric:tabular-nums;margin-left:12px;white-space:nowrap}
.wd-spine .wd-totals{margin-top:28px;padding-top:16px;border-top:1px solid var(--pb-line)}
.wd-spine .wd-totals .wd-trow{display:flex;justify-content:space-between;padding:5px 0;font-size:13.5px}
.wd-spine .wd-totals .wd-trow .k{color:var(--pb-muted)}
.wd-spine .wd-totals .wd-trow .v{font:500 14px/1 var(--pb-mono);color:var(--pb-ink);font-variant-numeric:tabular-nums;white-space:nowrap}
.wd-spine .wd-totals .wd-trow .v.alert{color:var(--pb-mark)}
.wd-spine .wd-totals .wd-trow .v.warn{color:var(--pb-warn)}

/* Agenda flow — sections without boxes, rows with left colored bar, bullet column */
.wd-flow{min-width:0}
.wd-section{margin:0 0 32px}
.wd-sec-head{display:flex;align-items:baseline;gap:14px;padding:0 0 10px;margin-bottom:10px;border-bottom:1px solid var(--pb-line)}
.wd-sec-head h3{margin:0;font:500 16px/1.2 var(--pb-font);letter-spacing:-.005em;color:var(--pb-ink)}
.wd-sec-head .wd-hint{color:var(--pb-muted);font-size:13px;font-style:italic}
.wd-sec-head .wd-n{margin-left:auto;font:500 18px/1 var(--pb-num);color:var(--pb-muted);font-variant-numeric:tabular-nums;min-width:28px;text-align:right;letter-spacing:-.01em}
.wd-sec-head .wd-n.warn{color:var(--pb-warn)}
.wd-sec-head .wd-n.alert{color:var(--pb-mark)}

/* Event row — an item in a section. Left colored bar maps to severity. No boxy card. */
.wd-row{display:grid;grid-template-columns:14px 1fr auto;gap:12px;padding:12px 2px;
  border-bottom:1px solid var(--pb-line);align-items:start}
.wd-row:last-child{border-bottom:0}
.wd-row .wd-bullet{width:7px;height:7px;border-radius:50%;margin-top:9px;background:var(--pb-muted-2);
  box-shadow:0 0 0 2px var(--pb-bg),0 0 0 3px var(--pb-muted-2);flex-shrink:0}
.wd-row.warn .wd-bullet{background:var(--pb-warn);box-shadow:0 0 0 2px var(--pb-bg),0 0 0 3px var(--pb-warn)}
.wd-row.alert .wd-bullet{background:var(--pb-mark);box-shadow:0 0 0 2px var(--pb-bg),0 0 0 3px var(--pb-mark)}
.wd-row.ok .wd-bullet{background:var(--pb-ok);box-shadow:0 0 0 2px var(--pb-bg),0 0 0 3px var(--pb-ok)}
.wd-row.do .wd-bullet{background:var(--pb-accent);box-shadow:0 0 0 2px var(--pb-bg),0 0 0 3px var(--pb-accent)}
.wd-row.hollow .wd-bullet{background:var(--pb-bg);box-shadow:0 0 0 2px var(--pb-bg),0 0 0 3px var(--pb-muted-2)}
.wd-row .wd-body{min-width:0}
.wd-row .wd-t{font-size:15px;line-height:1.5;color:var(--pb-ink)}
.wd-row .wd-t a{color:inherit;text-decoration:none;border-bottom:1px solid transparent}
.wd-row .wd-t a:hover{border-bottom-color:var(--pb-line-strong)}
.wd-row .wd-m{font:12px/1.5 var(--pb-mono);color:var(--pb-muted);margin-top:4px;letter-spacing:.01em;overflow-wrap:anywhere}
.wd-row .wd-m .sep{color:var(--pb-muted-2);margin:0 7px}
.wd-row .wd-r{text-align:right;white-space:nowrap}

/* Focus trio — read as sentences not cards */
.wd-focus{display:flex;flex-direction:column;gap:12px;margin:8px 0 32px}
.wd-focus-row{display:grid;grid-template-columns:72px 1fr auto;gap:18px;align-items:baseline;padding:6px 0;border-bottom:1px solid var(--pb-line)}
.wd-focus-row:last-child{border-bottom:0}
.wd-focus-row .wd-fk{font:600 10.5px/1 var(--pb-mono);letter-spacing:.14em;color:var(--pb-muted);text-transform:uppercase;padding-top:4px}
.wd-focus-row.now .wd-fk{color:var(--pb-mark)}
.wd-focus-row .wd-ft{font:500 17px/1.4 var(--pb-font);letter-spacing:-.005em}
.wd-focus-row .wd-ft a{color:var(--pb-ink);text-decoration:none;border-bottom:1px solid transparent}
.wd-focus-row .wd-ft a:hover{border-bottom-color:var(--pb-line-strong)}
.wd-focus-row .wd-fm{font:12.5px/1 var(--pb-mono);color:var(--pb-muted);letter-spacing:.02em;white-space:nowrap}
.wd-focus-empty{padding:12px 16px;border:1px dashed var(--pb-line);border-radius:var(--pb-r);color:var(--pb-muted);font-size:13.5px;margin-bottom:28px}

/* Small chip for inline tags */
.wd-chip{display:inline-block;font:10.5px/1 var(--pb-mono);padding:3px 7px;border-radius:3px;
  background:var(--pb-surface-alt);color:var(--pb-muted);letter-spacing:.06em;text-transform:uppercase;margin-right:4px;vertical-align:middle}
.wd-chip.ok{background:var(--pb-ok-soft);color:var(--pb-ok)}
.wd-chip.do{background:var(--pb-accent-soft);color:var(--pb-accent)}
.wd-chip.warn{background:var(--pb-warn-soft);color:var(--pb-warn)}
.wd-chip.mark,.wd-chip.bad,.wd-chip.alert{background:var(--pb-mark-soft);color:var(--pb-mark)}
.wd-chip.v{text-transform:none;letter-spacing:.02em}

.wd-quiet{font-style:italic;color:var(--pb-muted);padding:18px 0 0;border-top:1px dashed var(--pb-line);margin-top:20px;font-size:14px}
.wd-empty{color:var(--pb-muted);font-size:14px;padding:20px 0;font-style:italic}

/* Narrow screens: fold spine above flow; stack the agenda rows */
@media (max-width:1000px){
  .wd-cols{grid-template-columns:1fr;gap:28px}
  .wd-spine{position:static;display:grid;grid-template-columns:1fr auto;gap:24px;padding-bottom:14px;border-bottom:1px solid var(--pb-line)}
  .wd-spine .wd-nav{flex-direction:row;flex-wrap:wrap;gap:0 16px}
  .wd-spine .wd-nav a{flex:0 0 auto}
  .wd-spine .wd-totals{margin:0;padding:0;border:0;display:flex;flex-wrap:wrap;gap:12px 20px;justify-content:flex-end}
  .wd-spine .wd-totals .wd-trow{padding:0;gap:6px}
  .wd-sheet{padding:28px 20px 60px}
}
@media (max-width:640px){
  .wd-mast{grid-template-columns:1fr}
  .wd-mast .wd-mast-r{text-align:left}
  .wd-row{grid-template-columns:14px 1fr;gap:10px}
  .wd-row .wd-r{grid-column:1 / -1;padding-left:26px;text-align:left}
  .wd-focus-row{grid-template-columns:60px 1fr;gap:12px}
  .wd-focus-row .wd-fm{grid-column:1 / -1;padding-left:72px}
  .wd-sheet{padding:22px 16px 48px}
}
"""

HUB = '<nav class="pb-hub" aria-label="家里的面板"><b>家里的面板</b><a href="/app/piweb/chat" data-k="chat">{assistant}</a><a href="/app/piweb/manage" data-k="manage">管理</a><a href="/app/piweb/manage?tab=atlas" data-k="atlas">记忆图谱</a><a href="/app/workbench/" data-k="workbench">工作台</a><a href="/app/nutrition/" data-k="nutrition">家庭健康</a><a href="/app/stock/" data-k="stock">涨停</a><a href="/app/proxypanel/" data-k="proxy">旁路代理</a></nav>'


def assistant_name() -> str:
    """What this household calls its assistant (WORKBENCH_ASSISTANT_NAME, default 助手): configuration, not code."""
    name = os.environ.get("WORKBENCH_ASSISTANT_NAME", "").strip()
    return name[:20] if name else "助手"


def hub(active: str) -> str:
    """The bar back to the other panels, with this one marked."""
    return HUB.replace("{assistant}", escape(assistant_name()), 1).replace(f'data-k="{active}"', f'data-k="{active}" aria-current="page"', 1)
