"""Owner Agent Command Center: multi-machine heartbeats, repo awareness, wake tests, and device enrollment."""
from contextlib import closing
from itertools import groupby
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from .dashboard import _age, _ctx, _local, _sheet_page, _spine_totals, e
from .devices import NAMES, inventory, legacy_clients
from .executors import heartbeats_map, roster
from .owner_ui import _post
from .panel_base import url_for
from .storage import connect


def client_kit():
    root = Path(__file__).resolve().parents[2] / "host" / "coding-progress"
    files = ("device.py", "device_store.py", "bridge.py", "sources.py", "agent_mcp.py", "wake_runner.py", "install_clients.py",
             "install_schedule.ps1", "check_clients.py", "README.md")
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(root / name, arcname=name)
    return out.getvalue()


def _hb_badge(hb: dict | None, now: str, tz) -> str:
    if not hb:
        return "<span class='dot off'></span><span class=meta>未上报心跳</span>"
    if hb.get("online"):
        age = _age(hb.get("last_seen_at"), now)
        if hb.get("runner_status") == "busy":
            tlink = f" · <a href='{e(url_for('/task/' + hb['active_task_id']))}'>执行中</a>" if hb.get("active_task_id") else " · 执行中"
            return f"<span class='dot busy'></span><b>忙碌</b>{tlink}<span class=meta>（{e(age)}前）</span>"
        return f"<span class='dot on'></span><b>在线</b> <span class=meta>（{e(age)}前）</span>"
    seen = _local(hb.get("last_seen_at"), tz)
    return f"<span class='dot off'></span><span class=meta>离线 · 上次 {e(seen)}</span>"


def _wake_badge(hb: dict | None) -> str:
    if not hb:
        return "<span class=chip>未知</span>"
    if hb.get("wake_enabled"):
        return "<span class='chip ok'>⚡ 自动唤醒已开</span>"
    return "<span class=chip>仅手动接单</span>"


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


def render(database, owner, now, csrf, notice):
    tz, _ = _ctx(owner, database)
    inv = inventory(database, owner)
    with closing(connect(database)) as conn:
        hbs = heartbeats_map(conn, owner.workspace_id, now)
        all_execs = roster(conn, owner.workspace_id)
    enrolled_pids = {r["principal_id"] for r in inv}
    legacy_execs = [(pid, name) for pid, name in all_execs if pid not in enrolled_pids]

    total_agents = len(all_execs)
    online_agents = sum(1 for pid, _ in all_execs if (hbs.get(pid) or {}).get("online"))
    wake_agents = sum(1 for pid, _ in all_execs if (hbs.get(pid) or {}).get("wake_enabled"))
    busy_agents = sum(1 for pid, _ in all_execs if (hbs.get(pid) or {}).get("online") and (hbs.get(pid) or {}).get("runner_status") == "busy")
    all_repo_names = {r["name"] for hb in hbs.values() for r in (hb.get("repos") or []) if r.get("name")}

    stats = (
        "<div class=cmd-grid>"
        f"<div class=stat-card><div class=k>在线 Agent</div><div class=v>{online_agents} / {total_agents}</div></div>"
        f"<div class=stat-card><div class=k>自动唤醒就绪</div><div class=v>{wake_agents}</div></div>"
        f"<div class=stat-card><div class=k>正在执行中</div><div class=v>{busy_agents}</div></div>"
        f"<div class=stat-card><div class=k>感知 Git 仓库</div><div class=v>{len(all_repo_names)}</div></div>"
        "</div>"
    )

    body = [notice, stats]

    # Render enrolled multi-device machines first
    for (label, identifier), group in groupby(inv, lambda row: (row["label"], row["id"])):
        rows = list(group)
        device_repos: list[dict] = []
        for r in rows:
            hb = hbs.get(r["principal_id"])
            if hb and hb.get("repos") and not device_repos:
                device_repos = hb["repos"]
        body.append(f"<section class=card style='margin-bottom:12px'><h2>{e(label)}</h2><p class=meta>{e(identifier)}</p>")
        if any(r["active"] for r in rows):
            body.append(f"<p><a download='workbench-device.json' href='{e(url_for('/devices/config'))}?device={e(identifier)}'>下载设备配置</a></p>")
        body.append("<div class=table-scroll><table class=dev-tbl><tr><th>Agent</th><th>在线心跳</th><th>唤醒模式</th><th>进度卡</th><th>操作</th></tr>")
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
                f"<td><a href='{e(url_for('/task/' + r['card_id']))}'>查看进度</a></td>"
                f"<td><div class=row>{wake_test}{revoke_btn}</div></td></tr>"
            )
        body.append("</table></div>")
        body.append(_repos_html(device_repos))
        if not rows[0]["revoked_at"]:
            body.append("<details style='margin-top:8px'><summary>停用整台设备</summary>" + _post(csrf, "/devices", "<button class=danger>确认停用这台设备的所有客户端</button>",
                        action="device_revoke", device=identifier) + "</details>")
        body.append("</section>")

    # Render legacy single-machine executors (e.g., laptop agy/claude/codex) with heartbeats & wake test
    if legacy_execs:
        legacy_repos: list[dict] = []
        for pid, _ in legacy_execs:
            hb = hbs.get(pid)
            if hb and hb.get("repos") and not legacy_repos:
                legacy_repos = hb["repos"]
        body.append("<section class=card style='margin-bottom:12px'><h2>已有单机接入 Agent</h2>")
        body.append("<div class=table-scroll><table class=dev-tbl><tr><th>Agent</th><th>在线心跳</th><th>唤醒模式</th><th>操作</th></tr>")
        for pid, name in legacy_execs:
            hb = hbs.get(pid)
            wake_test = _post(csrf, "/devices", "<button class=primary>唤醒自检</button>", action="device_wake_test", executor_id=pid)
            body.append(
                f"<tr><td><b>{e(name)}</b> <span class=meta>({e(pid)})</span>{_recent_run_html(hb, tz)}</td>"
                f"<td>{_hb_badge(hb, now, tz)}</td>"
                f"<td>{_wake_badge(hb)}</td>"
                f"<td>{wake_test}</td></tr>"
            )
        body.append("</table></div>")
        body.append(_repos_html(legacy_repos))
        old_names = legacy_clients(database, owner)
        if old_names:
            body.append("<p class=meta style='margin-top:8px'>提示：可在原设备生成设备申请并勾选“迁移已有单机配置”，为 "
                        + e("、".join(old_names)) + " 加上设备标签，原进度卡会保留。</p>")
        body.append("</section>")

    fields = """<div class=device-form><label>注册申请 JSON<textarea id=device-request name=request required rows=4></textarea></label>
    <label>设备显示名<input name=label maxlength=64 placeholder="沿用申请中的名称"></label>
    <div id=device-clients></div><input type=hidden name=choose id=device-choose value="">
    <details><summary>迁移已有单机配置</summary><label><input type=checkbox name=adopt value=yes>
    沿用指纹相同的旧执行人和进度卡</label></details><button class=primary>注册所选客户端</button></div>"""
    form = _post(csrf, "/devices", fields, action="device_register")
    body.append(f"<section class=card><h2>注册新设备</h2><p><a download href='{e(url_for('/devices/client.zip'))}'>下载设备接入工具 (含 Wake Runner)</a>。"
                "在目标设备解压，运行 <code>python device.py prepare --name 笔记本 --agents codex agy</code>。"
                "将生成的申请粘贴到下方，注册后下载该设备的配置。</p>" + form + "</section>")

    body.append("""<script>
    const field=document.getElementById('device-request'), clients=document.getElementById('device-clients'),
          choose=document.getElementById('device-choose');
    field.addEventListener('input', () => {
      clients.replaceChildren(); choose.value='';
      try {
        const keys=Object.keys(JSON.parse(field.value).clients);
        for (const key of keys) {
          const label=document.createElement('label'), input=document.createElement('input');
          input.type='checkbox'; input.name='enable.'+key; input.checked=true;
          label.append(input,document.createTextNode(' '+key)); clients.append(label);
        }
        choose.value='yes';
      } catch { /* Keep the user's input editable while they paste. */ }
    });
    </script>""")
    totals = _spine_totals([
        ("在线 Agent", f"{online_agents}/{total_agents}", ""),
        ("自动唤醒", wake_agents, ""),
        ("执行中", busy_agents, "warn" if busy_agents else ""),
        ("感知仓库", len(all_repo_names), ""),
    ])
    return _sheet_page("Agent 指挥中心", "devices", "".join(body), now, tz,
                       dek="多机在线心跳 · 仓库感知 · 唤醒自检与设备注册", owner=True, spine_extra=totals)
