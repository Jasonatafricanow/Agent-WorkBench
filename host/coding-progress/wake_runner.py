"""Always-On Wake Runner (Sleep -> Event -> Run -> Save State -> Sleep) for WorkBench coding agents.

Polls or receives newly arrived business/handoff assignments from `/v1/executor/inbox`,
claims the assignment idempotently, wakes the target agent CLI (`agy -p`, `claude -p`, `codex exec`)
for one bounded discrete Run with full `latest_checkpoint` context, and posts a sanitized fallback
report if the Run exits without reporting back.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from bridge import database, digest, flush, http_call, principals, send_heartbeats, settings, state_dir, TransportError
from device_store import store
from sources import discover_repos, find_repo_dir, sanitize_text


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_tables(db):
    db.execute("""
    CREATE TABLE IF NOT EXISTS wake_runs(
        assignment_id TEXT PRIMARY KEY,
        agent TEXT NOT NULL,
        task_id TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        exit_code INTEGER,
        log_path TEXT,
        summary TEXT
    )
    """)
    db.commit()


def _acquire_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _release_lock(f):
    if not f:
        return
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        f.close()
    except OSError:
        pass


_CLAUDE_MODE_ALIASES = {
    "accept-edits": "acceptEdits",
    "acceptedits": "acceptEdits",
    "bypass-permissions": "bypassPermissions",
    "bypasspermissions": "bypassPermissions",
    "dont-ask": "dontAsk",
    "dontask": "dontAsk",
}


def _normalize_claude_mode(mode):
    raw = (mode or "").strip()
    if not raw:
        return "acceptEdits"
    return _CLAUDE_MODE_ALIASES.get(raw.lower(), raw)


def _wrap_windows_cmd(cmd):
    """Ensure .cmd/.bat shims work reliably under CreateProcess on Windows without cmd.exe newline mangling."""
    if os.name != "nt" or not cmd:
        return cmd
    exe = str(cmd[0])
    win_shim = PureWindowsPath(exe)
    if win_shim.suffix.lower() not in (".cmd", ".bat"):
        return cmd
    if os.path.isfile(exe):
        try:
            import re as _re
            with open(exe, encoding="utf-8", errors="ignore") as fh:
                txt = fh.read()
            m = _re.search(r'"%dp0%[\\/](node_modules[\\/][^"]+?\.m?js)"', txt, _re.IGNORECASE)
            if m:
                parent = os.path.dirname(exe)
                script = os.path.normpath(os.path.join(parent, m.group(1).replace("\\", "/")))
                sibling_node = os.path.join(parent, "node.exe")
                node_bin = sibling_node if os.path.isfile(sibling_node) else shutil.which("node")
                if os.path.isfile(script) and node_bin:
                    return [node_bin, script, *cmd[1:]]
        except OSError:
            pass
    return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *cmd]


def detect_executable(agent, runner_cfg=None):
    runner_cfg = runner_cfg or {}
    explicit = (runner_cfg.get("exe") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    npm_root = Path.home() / "AppData/Roaming/npm"
    candidates = {
        "agy": [
            str(Path.home() / "AppData/Local/agy/bin/agy.exe"),
            shutil.which("agy") or "",
        ],
        "claude": [
            str(Path.home() / ".local/bin/claude.exe"),
            str(Path.home() / "AppData/Local/Programs/claude/claude.exe"),
            shutil.which("claude") or "",
            str(npm_root / "claude.cmd"),
        ],
        "codex": [
            str(npm_root / "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"),
            str(npm_root / "node_modules/@openai/codex/node_modules/@openai/codex-win32-arm64/vendor/aarch64-pc-windows-msvc/bin/codex.exe"),
            str(Path.home() / ".codex/.sandbox-bin/codex.exe"),
            shutil.which("codex") or "",
            str(npm_root / "codex.cmd"),
        ],
    }
    for cand in candidates.get(agent, []):
        if cand and Path(cand).is_file():
            return cand
    return None


def build_prompt(agent, job, config):
    chk = job.get("latest_checkpoint") or {}
    lines = [
        f"你被 WorkBench 自动唤醒，接手一项指派/交接给本机 `{agent}` 的开发任务。请作为一个离散的 Always-On Run 独立完成并汇报：",
        "",
        f"- **Assignment ID**: `{job.get('assignment_id')}`",
        f"- **Task ID**: `{job.get('task_id')}`",
        f"- **标题**: {job.get('title', '')}",
        f"- **项目**: {job.get('project_title') or '未指定'}",
        f"- **优先级**: {job.get('priority', 2)}",
    ]
    if job.get("goal"):
        lines.append(f"- **目标与说明**: {job['goal']}")
    if job.get("next_action"):
        lines.append(f"- **下一步要求**: {job['next_action']}")
    if chk:
        lines.append("")
        lines.append("### 上一棒交接书签（latest_checkpoint）")
        if chk.get("author_id"):
            lines.append(f"- 交接人：{chk['author_id']}")
        if chk.get("next_action"):
            lines.append(f"- 交接下一步：{chk['next_action']}")
        if chk.get("completed_steps"):
            lines.append("- 已完成：" + "；".join(str(x) for x in chk["completed_steps"]))
        if chk.get("unverified"):
            lines.append("- 待验证：" + "；".join(str(x) for x in chk["unverified"]))
        if chk.get("blockers"):
            lines.append("- 阻塞项：" + "；".join(str(x) for x in chk["blockers"]))
        if chk.get("repo_ref"):
            lines.append(f"- 仓库参考：{chk['repo_ref']}")
    rctx = job.get("resume_context") or {}
    if rctx:
        lines.append("")
        lines.append("### 人类审批 / 答复 / 返工上下文（resume_context）")
        apr = rctx.get("latest_approval")
        if apr:
            lines.append(f"- 最新审批结果：**{apr.get('status')}** · {apr.get('request_summary')}（id={apr.get('id')}，决定于 {apr.get('decided_at')}）")
        hum = rctx.get("latest_human_response")
        if hum:
            resp_txt = ""
            r_obj = hum.get("response") or {}
            if isinstance(r_obj, dict):
                resp_txt = r_obj.get("reply") or r_obj.get("text") or json.dumps(r_obj, ensure_ascii=False)
            lines.append(f"- 人类最新答复（{hum.get('responder_id')} · {hum.get('status')}）：关于「{hum.get('title')}」 -> {resp_txt}")
        rew = rctx.get("latest_rework")
        if rew:
            lines.append(f"- 最新返工意见（{rew.get('actor_id')} · {rew.get('kind')}）：{rew.get('reason')}")
        dlvs = rctx.get("deliverables") or []
        if dlvs:
            lines.append("- 当前交付物列表：")
            for d in dlvs:
                lines.append(f"  - `{d.get('id')}` {d.get('title')} (v{d.get('revision')}, {d.get('status')}) -> {d.get('artifact_ref')}")
        for c in rctx.get("delegated_results") or []:
            lines.append(f"- 你委派的子任务「{c.get('title')}」（{c.get('executor')} · {c.get('state')}"
                         f"{' · 仍在等待' if c.get('waiting') else ' · 已完成'}）结果：{c.get('result') or '（无汇报）'}")
            for d in c.get("deliverables") or []:
                lines.append(f"  - 子任务交付物 `{d.get('id')}` {d.get('title')} (v{d.get('revision')}, {d.get('status')}) -> {d.get('artifact_ref')}")
    if job.get("done_summary"):
        tail = str(job["done_summary"]).strip()[-1000:]
        lines.append("")
        lines.append("### 已有进展摘录")
        lines.append(tail)
    roots = ", ".join(config.get("roots") or [])
    lines.extend([
        "",
        "### 执行协议（必须遵守）",
        f"1. 本机授权项目目录：{roots}",
        f"2. 该任务已自动认领（assignment_id=`{job.get('assignment_id')}`）。请直接执行任务目标并做真实验证。",
        "3. 完成后务必调用 `workbench-dev` MCP 工具：",
        f"   - 若产出了具体交付物（代码提交/PR/文档/构建包）：先调用 `submit_deliverable(assignment_id='{job.get('assignment_id')}', title='...', artifact_ref='...')`（返工重提可传原 `deliverable_id` 自动升级版本号）；",
        "   - 汇报以交单为界：本轮只在结单、或交出去/挂起之前（ask_human、request_approval、handoff_task、delegate_task）调用一次 `report_progress`，不要每个小步骤都汇报。"
        "汇报像下属向领导交差，覆盖领到任务以来的全过程：summary=做了什么，why=为什么做（一句话、用你自己的理解，不要把任务要求原样贴回来），done=完成了什么（已验证的结果），difficulties=遇到过的困难，blocker=卡在哪，next_step=下一步；",
        f"   - 若任务全部完成并验证通过：调用 `report_progress(checkpoint_id='...', summary='...', why='...', done='...', difficulties='...', assignment_id='{job.get('assignment_id')}', final=True)` 结单；",
        f"   - 若需要主人确认/补充信息：调用 `ask_human(assignment_id='{job.get('assignment_id')}', question='...', details='...')` 挂起等待（人类答复后会自动再次唤醒你）；",
        f"   - 若需要主人显式审批高风险操作：调用 `request_approval(assignment_id='{job.get('assignment_id')}', summary='...', tool_name='...')` 挂起等待审批；",
        f"   - 若需要转交给另一台机器或另一个 Agent：先 `list_agents()`（查看各机在线状态和本地 git 仓库）再调用 `handoff_task(...)` 整单交接；",
        f"   - 若要别的 Agent 先做一部分、做完你再继续：调用 `delegate_task(..., parent_assignment_id='{job.get('assignment_id')}')`，然后结束本轮；对方结单后你会被自动唤醒，结果在上方「委派的子任务」里；",
        "   - 若这张任务是别人委派给你的：做完后用 `report_progress(final=True)` 结单就是回复，派单方会自动被唤醒；不要另建回执任务派回去。",
        "   - 可按需调用 `work_memory_search(query='...')` 检索历史语义上下文，并在结单前用 `work_memory_write(summary='...', task_id=..., assignment_id=...)` 沉淀关键事实结论。",
        "4. 严禁泄露任何密码、Token 或私钥到汇报中。",
    ])
    return "\n".join(lines)


def _match_repo_from_job(job, roots):
    root_paths = [Path(r) for r in roots]
    if job.get("project_title"):
        repo = find_repo_dir(job["project_title"], root_paths)
        if repo:
            return str(repo)
    haystack = f"{job.get('title', '')} {job.get('goal', '')} {job.get('next_action', '')}".lower()
    if haystack.strip():
        candidates = []
        for item in discover_repos(roots):
            name = item.get("name") or ""
            if len(name) >= 3 and name.lower() in haystack:
                repo = find_repo_dir(name, root_paths)
                if repo:
                    candidates.append((len(name), str(repo)))
        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]
    return None


def _claude_transcript_exists(session_id):
    return any((Path.home() / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))


def _python_console_exe():
    """Return python.exe (never pythonw.exe) so stdio MCP servers keep working pipes on Windows."""
    py = Path(sys.executable)
    if os.name == "nt" and py.name.lower() == "pythonw.exe":
        alt = py.with_name("python.exe")
        if alt.is_file():
            return str(alt)
    return str(py)


def _claude_mcp_config():
    """Write a minimal MCP config containing only workbench-dev so headless Claude never stalls
    on broken/OAuth-gated global MCP servers (e.g. fetch or design plugins) during startup."""
    script = state_dir() / "agent_mcp.py"
    if not script.is_file():
        sibling = Path(__file__).resolve().with_name("agent_mcp.py")
        script = sibling if sibling.is_file() else script
    if not script.is_file():
        return None
    cfg_path = state_dir() / "claude-wake-mcp.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "mcpServers": {
            "workbench-dev": {
                "type": "stdio",
                "command": _python_console_exe(),
                "args": ["-u", str(script), "claude"],
                "env": {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"},
            }
        }
    }
    cfg_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(cfg_path)


def _claude_session(task_id, cwd):
    """One Claude conversation per task: a re-wake of the same task (answer, rework, a Run cut short) resumes it,
    so what the last Run read and planned is still there. Returns the CLI args and the cwd the session lives in."""
    if not task_id:
        return [], cwd
    import uuid
    path = state_dir() / "claude-sessions.json"
    try:
        sessions = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sessions = {}
    known = sessions.get(task_id) or {}
    if known.get("session") and _claude_transcript_exists(known["session"]):
        # --resume finds the transcript through the project folder of its original cwd
        return ["--resume", known["session"]], known.get("cwd") or cwd
    session = str(uuid.uuid4())
    sessions[task_id] = {"session": session, "cwd": cwd, "started_at": _utc_now()}
    path.write_text(json.dumps(sessions, ensure_ascii=False, indent=2), encoding="utf-8")
    return ["--session-id", session], cwd


def build_command(agent, exe, prompt, config, job, agent_cfg):
    roots = [str(Path(r)) for r in (config.get("roots") or []) if Path(r).is_dir()]
    matched_repo = _match_repo_from_job(job, roots) if roots else None
    cwd = matched_repo or (roots[0] if roots else str(Path.home()))
    timeout_s = int(agent_cfg.get("timeout_seconds") or config.get("wake_runner", {}).get("timeout_seconds") or 900)
    if agent == "agy":
        settings_file = state_dir() / "agy-wake-settings.json"
        # Headless agy cannot ask, so anything not allowed here is silently denied: file reads/writes are allowed
        # inside the authorized project roots only (both path spellings, since agy matches the literal prefix).
        scoped = [f"{tool}({p})" for r in roots for p in dict.fromkeys((r, Path(r).as_posix()))
                  for tool in ("read_file", "write_file")]
        allow = agent_cfg.get("allow") or ["mcp(workbench-dev:*)", "mcp(*)", "command(*)", *scoped]
        settings_file.write_text(json.dumps({"permissions": {"allow": allow}}, ensure_ascii=False, indent=2), encoding="utf-8")
        cmd = [exe, "-p", prompt, "--output-format", "text", "--print-timeout", f"{timeout_s}s", "--settings", str(settings_file)]
        mode = agent_cfg.get("mode", "accept-edits")
        if mode:
            cmd += ["--mode", mode]
        model = agent_cfg.get("model")
        if model:
            cmd += ["--model", model]
        add_dirs = [matched_repo] if (matched_repo and not agent_cfg.get("include_all_roots")) else roots[:4]
        for r in add_dirs:
            cmd += ["--add-dir", r]
        return cmd, cwd, timeout_s
    if agent == "claude":
        cmode = _normalize_claude_mode(agent_cfg.get("mode"))
        # Same scope as agy: headless -p cannot ask, so unlisted tools are denied. Edits stay inside cwd + the
        # authorized roots (--add-dir); commands and the workbench-dev MCP are pre-allowed.
        allow = agent_cfg.get("allow") or ["mcp__workbench-dev", "Bash", "Read", "Edit", "Write", "Glob", "Grep", "Skill"]
        cmd = [exe, "-p", prompt, "--output-format", "text", "--permission-mode", cmode, "--allowedTools", *allow]
        session_args, cwd = _claude_session(job.get("task_id"), cwd)
        cmd += session_args
        for r in roots[:4]:
            cmd += ["--add-dir", r]
        model = agent_cfg.get("model")
        if model:
            cmd += ["--model", model]
        if agent_cfg.get("strict_mcp", True):
            mcp_cfg = _claude_mcp_config()
            if mcp_cfg:
                cmd += ["--mcp-config", mcp_cfg, "--strict-mcp-config"]
        return _wrap_windows_cmd(cmd), cwd, timeout_s
    if agent == "codex":
        cmd = _wrap_windows_cmd([exe, "exec", "--full-auto", "-C", cwd, prompt])
        return cmd, cwd, timeout_s
    raise ValueError(f"unsupported wake runner agent: {agent}")


def is_runner_enabled(config, agent):
    wr = config.get("wake_runner") or {}
    if not wr.get("enabled"):
        return False
    acfg = (wr.get("agents") or {}).get(agent)
    if acfg is None:
        return False
    return bool(acfg.get("enabled", True))


def spawn_async(agent, assignment_id):
    """Spawn a detached worker process so bridge.py returns immediately."""
    worker = Path(__file__).resolve()
    py = sys.executable
    if os.name == "nt":
        pyw = Path(py).with_name("pythonw.exe")
        if pyw.is_file():
            py = str(pyw)
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [py, "-X", "utf8", str(worker), "exec", agent, assignment_id],
        cwd=str(worker.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        start_new_session=(os.name != "nt"),
    )


def execute_assignment(agent, assignment_id, call=http_call):
    config = settings()
    if not is_runner_enabled(config, agent):
        return {"status": "disabled"}
    standing = set((config.get("assignments") or {}).values())
    if assignment_id in standing:
        return {"status": "skipped_standing"}
    lock = _acquire_lock(state_dir() / f"runner-{agent}.lock")
    if lock is None:
        return {"status": "busy"}
    try:
        with database(state_dir() / "outbox.sqlite") as db:
            ensure_tables(db)
            existing = db.execute("SELECT status FROM wake_runs WHERE assignment_id=?", (assignment_id,)).fetchone()
            if existing and existing["status"] in ("running", "completed", "reported_fallback"):
                return {"status": "already_" + existing["status"]}

            jobs = call(config, agent, "inbox", {}).get("assignments") or []
            job = next((j for j in jobs if j.get("assignment_id") == assignment_id), None)
            if not job:
                return {"status": "not_in_inbox"}
            if job.get("status") != "pending":
                return {"status": "already_" + str(job.get("status"))}

            agent_cfg = (config.get("wake_runner", {}).get("agents") or {}).get(agent) or {}
            exe = detect_executable(agent, agent_cfg)
            if not exe:
                return {"status": "missing_executable"}

            # Claim the assignment first so no second worker claims it
            # Lease outlives the run's own timeout, or the server marks a still-running Run as lost.
            run_timeout = int(agent_cfg.get("timeout_seconds") or config.get("wake_runner", {}).get("timeout_seconds") or 900)
            call(config, agent, "claim", {"assignment_id": assignment_id, "idempotency_key": "claim-" + assignment_id,
                                          "lease_seconds": run_timeout + 300})
            logs_dir = state_dir() / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / f"wake-{assignment_id}.log"
            started = _utc_now()
            db.execute(
                "INSERT OR REPLACE INTO wake_runs(assignment_id,agent,task_id,status,started_at,log_path) VALUES(?,?,?,?,?,?)",
                (assignment_id, agent, job["task_id"], "running", started, str(log_path)),
            )
            db.commit()

        prompt = build_prompt(agent, job, config)
        cmd, cwd, timeout_s = build_command(agent, exe, prompt, config, job, agent_cfg)
        env = os.environ.copy()
        env["WORKBENCH_ASSIGNMENT_ID"] = assignment_id
        env["WORKBENCH_TASK_ID"] = job["task_id"]
        env.setdefault("MCP_TIMEOUT", "60000")

        # Report busy heartbeat right before starting the Run
        try:
            send_heartbeats(config, call=call, agent_filter=agent, status_override="busy",
                            active_assignment_id=assignment_id, active_task_id=job["task_id"])
        except Exception:
            pass

        exit_code = -1
        output_text = ""
        try:
            proc = subprocess.run(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout_s + 30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            exit_code = proc.returncode
            output_text = ((proc.stdout or "") + ("\n[stderr]\n" + proc.stderr if proc.stderr else "")).strip()
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            output_text = f"Wake Runner timed out after {timeout_s}s\n" + str(exc.stdout or "")
        except OSError as exc:
            exit_code = 127
            output_text = f"Failed to launch {agent}: {exc}"

        log_path.write_text(output_text, encoding="utf-8", errors="replace")
        tail_lines = [ln.strip() for ln in output_text.splitlines() if ln.strip() and not ln.strip().startswith("warning:")]
        clean_tail = sanitize_text(" ".join(tail_lines[-4:]), 400) if tail_lines else f"exit={exit_code}"

        # Flush any queued MCP report_progress items immediately before checking inbox state
        try:
            with database(state_dir() / "outbox.sqlite") as db:
                flush(db, config, call=call)
        except Exception:
            pass

        # Check if the agent already finalized or handed off the assignment via MCP
        still_open = False
        try:
            after_jobs = call(config, agent, "inbox", {}).get("assignments") or []
            still_open = any(j.get("assignment_id") == assignment_id for j in after_jobs)
        except TransportError:
            still_open = True

        final_status = "completed" if (exit_code == 0 and not still_open) else "reported_fallback"
        if still_open:
            # Post a sanitized progress note (NOT final=True) so WorkBench records the Run outcome
            note = (
                f"【自动唤醒 Run 结束】{agent} · exit={exit_code}\n"
                f"输出摘要：{clean_tail}\n"
                f"状态：{'任务尚未结单，请检查或继续处理' if exit_code == 0 else '执行异常退出，请查看本机日志'}"
            )
            try:
                call(config, agent, "report", {
                    "assignment_id": assignment_id,
                    "idempotency_key": "wakerun-" + digest(assignment_id, started)[:24],
                    "text": note,
                    "final": False,
                    "failed": True,
                })
            except TransportError:
                pass

        with database(state_dir() / "outbox.sqlite") as db:
            ensure_tables(db)
            db.execute(
                "UPDATE wake_runs SET status=?, finished_at=?, exit_code=?, summary=? WHERE assignment_id=?",
                (final_status, _utc_now(), exit_code, clean_tail, assignment_id),
            )
            db.commit()
            try:
                send_heartbeats(config, db=db, call=call, agent_filter=agent, status_override="idle")
            except Exception:
                pass
        return {"status": final_status, "exit_code": exit_code, "still_open": still_open, "summary": clean_tail}
    finally:
        _release_lock(lock)


def dispatch_pending(config=None, db=None, call=http_call, *, sync=False):
    """Find pending business assignments for wake-enabled agents and dispatch them."""
    config = config or settings()
    wr = config.get("wake_runner") or {}
    if not wr.get("enabled"):
        return []
    standing = set((config.get("assignments") or {}).values())
    dispatched = []
    own_db = db is None
    cm = database(state_dir() / "outbox.sqlite") if own_db else None
    conn = cm.__enter__() if own_db else db
    try:
        ensure_tables(conn)
        for agent in principals(config):
            if not is_runner_enabled(config, agent):
                continue
            try:
                jobs = call(config, agent, "inbox", {}).get("assignments") or []
            except TransportError:
                continue
            for job in jobs:
                aid = job.get("assignment_id")
                if not aid or aid in standing or job.get("status") != "pending":
                    continue
                seen = conn.execute("SELECT status FROM wake_runs WHERE assignment_id=?", (aid,)).fetchone()
                if seen:
                    continue
                if sync:
                    res = execute_assignment(agent, aid, call=call)
                    dispatched.append({"agent": agent, "assignment_id": aid, "result": res})
                else:
                    spawn_async(agent, aid)
                    dispatched.append({"agent": agent, "assignment_id": aid, "result": "spawned"})
                break  # At most one Run spawned per agent per poll cycle
    finally:
        if own_db:
            cm.__exit__(None, None, None)
    return dispatched


def configure(enable, agents=None, mode=None, model=None, timeout_seconds=None):
    path = state_dir() / "settings.json"
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    wr = cfg.setdefault("wake_runner", {"enabled": False, "timeout_seconds": 900, "agents": {}})
    wr["enabled"] = bool(enable)
    if timeout_seconds is not None:
        wr["timeout_seconds"] = int(timeout_seconds)
    target_agents = agents or list(principals(cfg).keys())
    for ag in target_agents:
        acfg = wr.setdefault("agents", {}).setdefault(ag, {})
        exe = detect_executable(ag, acfg)
        acfg["enabled"] = bool(enable and exe)
        if exe:
            acfg["exe"] = exe
        if mode and ag in ("agy", "claude"):
            acfg["mode"] = _normalize_claude_mode(mode) if ag == "claude" else mode
        if model and ag in ("agy", "claude"):
            acfg["model"] = model
    store(path, json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8"))
    return wr


def main(argv=None):
    p = argparse.ArgumentParser(description="WorkBench Always-On Wake Runner")
    sub = p.add_subparsers(dest="cmd", required=True)
    en = sub.add_parser("enable")
    en.add_argument("--agents", nargs="*")
    en.add_argument("--mode", default="accept-edits")
    en.add_argument("--model", default="")
    en.add_argument("--timeout", type=int, default=900)
    sub.add_parser("disable")
    sub.add_parser("status")
    ro = sub.add_parser("run-once")
    ro.add_argument("--sync", action="store_true")
    ex = sub.add_parser("exec")
    ex.add_argument("agent")
    ex.add_argument("assignment_id")
    args = p.parse_args(argv)
    if args.cmd == "enable":
        res = configure(True, agents=args.agents, mode=args.mode, model=args.model or None, timeout_seconds=args.timeout)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "disable":
        res = configure(False)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "status":
        cfg = settings()
        with database(state_dir() / "outbox.sqlite") as db:
            ensure_tables(db)
            runs = [dict(r) for r in db.execute("SELECT * FROM wake_runs ORDER BY started_at DESC LIMIT 10")]
        print(json.dumps({"wake_runner": cfg.get("wake_runner"), "recent_runs": runs}, ensure_ascii=False, indent=2))
    elif args.cmd == "run-once":
        print(json.dumps(dispatch_pending(sync=args.sync), ensure_ascii=False, indent=2))
    elif args.cmd == "exec":
        print(json.dumps(execute_assignment(args.agent, args.assignment_id), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
