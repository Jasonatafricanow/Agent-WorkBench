"""Render the four dashboard pages into standalone HTML files with sample data,
then (optionally) screenshot each with headless Chrome/Edge. Used for self-check before
submitting a UI change to the owner (owner asked for local-serve screenshots on 2026-12-06)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from workdesk import ActorContext, SqliteTaskService, init_database
from workdesk.dashboard import (
    render_calendar, render_dashboard, render_projects, render_timeline,
)


NOW = "2026-12-06T13:47:00Z"


def _seed(db: Path) -> None:
    init_database(db)
    with closing(sqlite3.connect(db)) as c, c:
        c.executemany("INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                      [("owner", "Jason", "human", NOW),
                       ("agent-claude", "派单 Claude", "agent", NOW),
                       ("agent-agy", "agy", "agent", NOW),
                       ("agent-grok", "grok", "agent", NOW)])
        c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','Jason','owner','Asia/Shanghai',?)", (NOW,))
        c.executemany("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                      [("owner", "owner"), ("agent-claude", "editor"),
                       ("agent-agy", "editor"), ("agent-grok", "editor")])
        c.execute("""INSERT INTO projects(id,workspace_id,title,goal,state,created_at,updated_at)
                     VALUES('prj-wb','ws','WorkBench UI 改进','把工作台改成报纸而不是仪表盘','active',?,?)""", (NOW, NOW))
        c.execute("""INSERT INTO projects(id,workspace_id,title,goal,state,created_at,updated_at)
                     VALUES('prj-mr','ws','MR-Mem Thread 收口','跨窗口语义切分落地','active',?,?)""", (NOW, NOW))
        c.execute("""INSERT INTO projects(id,workspace_id,title,state,created_at,updated_at)
                     VALUES('prj-stock','ws','涨停板 D123 回测','done',?,?)""", (NOW, NOW))
        tasks = [
            ("task-ui", "WorkBench 显示交互改进（派单 Claude）", "DOING", 0, "prj-wb", None, "2026-12-07T10:00:00Z", 1),
            ("task-lce", "LCE 评测开发集 dev_1105 复跑", "READY", 1, "prj-mr", None, "2026-12-06T22:00:00Z", 1),
            ("task-d123", "涨停板 D123 回测粒度确认", "DOING", 2, "prj-stock", None, "2026-12-08T09:00:00Z", 1),
            ("task-gemini", "Gemini 注册的两个小号登录确认", "DOING", 2, None, "2026-11-30T15:02:00Z", "2026-12-06T18:00:00Z", 1),
            ("task-atlas", "Atlas 微信清洗合并去重", "DOING", 2, None, "2026-12-02T10:00:00Z", "2026-12-08T18:00:00Z", 1),
            ("task-mrmem", "MR-Mem Thread 收口测试第二轮", "READY", 1, "prj-mr", None, "2026-12-07T18:00:00Z", 1),
            ("task-gw", "Provider 网关 AutoRoute 接入计费", "READY", 2, None, None, None, 1),
            ("task-overdue", "家庭健康饮食标签模板", "READY", 2, None, None, "2026-12-05T18:00:00Z", 1),
        ]
        for tid, title, state, pri, prj, created, due, ver in tasks:
            c.execute("""INSERT INTO tasks(id,workspace_id,requester_id,title,state,priority,project_id,
                           soft_due_at,official_due_at,version,created_at,updated_at)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (tid, "ws", "owner", title, state, pri, prj, None, due, ver,
                       created or NOW, NOW))
        # Focus
        c.executemany("""INSERT INTO task_focus(workspace_id,slot,task_id,actor_id,updated_at)
                         VALUES('ws',?,?, 'owner', ?)""",
                      [("NOW", "task-ui", NOW), ("NEXT1", "task-lce", NOW), ("NEXT2", "task-d123", NOW)])
        # A pending approval + ask_human. Both rely on a wake_event to anchor them (schema invariant).
        c.execute("""INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                     VALUES('wake-apr','ws','task-ui','workbench.approval','ev-apr','approval_decided',
                       'workdesk://ws/apr/apr-1','deferred',?,?)""", (NOW, NOW))
        c.execute("""INSERT INTO approval_requests(id,workspace_id,wake_event_id,task_id,requested_by,approver_id,
                        request_summary,tool_name,status,host_deferred_ref,created_at,expires_at,action_fingerprint)
                     VALUES('apr-1','ws','wake-apr','task-ui','agent-claude','owner',
                       '部署 WorkBench v4 到 NAS','deploy','pending','executor:agent-claude:aa:bb',?,'2026-12-06T20:00:00Z','abc')""", (NOW,))
        c.execute("""INSERT INTO human_action_requests(id,workspace_id,task_id,
                       requested_by_principal_id,assignee_principal_id,request_kind,title,
                       request_json,urgency,status,created_at,updated_at)
                     VALUES('hum-1','ws','task-ui','agent-claude','owner','decision',
                       '方向 B+C 组合渲染出来对味了吗','{"ask":"看截图，不对味的点告诉我","resume_executor_id":"agent-claude"}',
                       'notify','pending',?,?)""", (NOW, NOW))
        # Deliverable
        c.execute("""INSERT INTO deliverables(id,workspace_id,task_id,title,artifact_ref,revision,status,
                       submitted_at,created_at,updated_at)
                     VALUES('dlv-1','ws','task-ui','WorkBench UI 方向 B+C 组合 v5','Agent-WorkBench@HEAD on feat/full-loop-closure-20261204',
                       5,'SUBMITTED',?,?,?)""", (NOW, NOW, NOW))
        # Unknown wake events (previously showed raw 'human_action_completed · wake-xxx')
        c.execute("""INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                     VALUES('wake-abcd1234','ws','task-gemini','workbench.resume','ev-h9','human_action_completed',
                       'workdesk://ws/humans/hum-9','unknown',?,?)""", (NOW, NOW))
        c.execute("""INSERT INTO wake_events(id,workspace_id,task_id,origin,origin_event_id,kind,source_ref,status,created_at,updated_at)
                     VALUES('wake-efgh5678','ws','task-atlas','workbench.approval','ev-a9','approval_decided',
                       'workdesk://ws/apr/apr-9','unknown',?,?)""", (NOW, NOW))


def _write(out: Path, path_name: str, html: str) -> Path:
    file_path = out / path_name
    file_path.write_text(html, encoding="utf-8")
    return file_path


def _render_all(out: Path) -> dict[str, Path]:
    tmp = Path(tempfile.mkdtemp(prefix="wb-preview-"))
    db = tmp / "preview.sqlite"
    _seed(db)
    svc = SqliteTaskService(db, clock=lambda: NOW)
    actor = ActorContext("ws", "owner", "owner", "cli")
    pages = {
        "work.html": render_dashboard(svc, actor, str(db), NOW),
        "calendar.html": render_calendar(svc, actor, str(db), NOW),
        "timeline.html": render_timeline(svc, actor, str(db), NOW),
        "projects.html": render_projects(svc, actor, str(db), NOW),
    }
    saved: dict[str, Path] = {}
    out.mkdir(parents=True, exist_ok=True)
    for name, html in pages.items():
        saved[name] = _write(out, name, html)
    shutil.rmtree(tmp, ignore_errors=True)
    return saved


def _find_browser() -> str | None:
    for p in (r"C:/Program Files/Google/Chrome/Application/chrome.exe",
              r"C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"):
        if Path(p).is_file():
            return p
    return None


def _screenshot(browser: str, html_path: Path, png_path: Path, width: int = 1280) -> None:
    """Headless Chrome/Edge screenshot. --headless=old is smaller and more reliable for static pages;
    a fresh user-data-dir avoids sharing state with the browser's default profile."""
    url = html_path.resolve().as_uri()
    with tempfile.TemporaryDirectory(prefix="wb-chrome-") as ud:
        try:
            subprocess.run(
                [browser, "--headless", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                 "--disable-extensions", "--no-first-run", "--no-default-browser-check",
                 f"--user-data-dir={ud}", "--mute-audio",
                 "--virtual-time-budget=2000", f"--window-size={width},1800",
                 f"--screenshot={png_path.resolve()}", url],
                check=False, timeout=45,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            pass


def main() -> int:
    out = Path(os.environ.get("WB_PREVIEW_DIR", str(ROOT / "dev" / "preview-out")))
    saved = _render_all(out)
    print(f"[preview] {len(saved)} pages rendered to {out}", flush=True)
    browser = _find_browser()
    if not browser:
        print("[preview] no Chrome/Edge found; skipped screenshots", flush=True)
        return 0
    widths = {"wide": 1280, "narrow": 820}
    for name, html in saved.items():
        base = html.stem
        for suffix, width in widths.items():
            png = out / f"{base}.{suffix}.png"
            _screenshot(browser, html, png, width=width)
            print(f"[preview] {png.name} ({'ok' if png.is_file() else 'MISSING'})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
