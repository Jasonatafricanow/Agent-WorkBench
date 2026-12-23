"""Always-On Wake Runner (Sleep -> Event -> Run -> Save State -> Sleep) for WorkBench coding agents.

Polls or receives newly arrived business/handoff assignments from `/v1/executor/inbox`,
claims the assignment idempotently, wakes the target agent CLI (`agy -p`, `claude -p`, `codex exec`)
for one bounded discrete Run with full `latest_checkpoint` context, and posts a sanitized fallback
report if the Run exits without reporting back.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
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

_ERROR_LINE_RE = re.compile(
    r"(?i)(?:\berror\b|\bfatal\b|\bexception\b|\btraceback\b|\beof\b|\bunauthorized\b|\bforbidden\b|"
    r"\b401\b|\b403\b|\b429\b|\b50[0234]\b|timed?\s*out|connection\s+(?:refused|reset|closed)|"
    r"loadcodeassist|eligibility check failed|auto-denied|permission|rate\s*limit|quota|"
    r"failed to launch|no output produced|network|ssl|tls|broken pipe|killed|aborted)"
)


def _extract_error_summary(main_output, wrap_output="", *, stop_reason=None, exit_code=None, max_chars=320):
    """Extract a concise, sanitized key error summary from main + wrap-up outputs."""
    combined_parts = []
    if main_output:
        combined_parts.append(str(main_output))
    if wrap_output and str(wrap_output).strip() != str(main_output or "").strip():
        combined_parts.append(str(wrap_output))
    raw_lines = []
    for part in combined_parts:
        for ln in part.splitlines():
            clean = ln.strip()
            if not clean:
                continue
            if clean.startswith("warning:") or clean.startswith("--- [wake_runner]"):
                continue
            raw_lines.append(clean)

    # Prioritize explicit error / network / auth / permission lines (preserve order, dedupe)
    picked = []
    seen = set()
    for ln in raw_lines:
        if _ERROR_LINE_RE.search(ln):
            key = ln.lower()
            if key not in seen:
                seen.add(key)
                picked.append(ln)
    if picked:
        # Keep the most recent high-signal error lines
        summary = " | ".join(picked[-3:])
    elif raw_lines:
        summary = " ".join(raw_lines[-4:])
    elif stop_reason:
        summary = f"stop_reason={stop_reason} (exit={exit_code})"
    else:
        summary = f"exit={exit_code}"
    return sanitize_text(summary, max_chars)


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
        summary TEXT,
        worker_pid INTEGER,
        child_pid INTEGER,
        slot_lock TEXT
    )
    """)
    cols = {r[1] for r in db.execute("PRAGMA table_info(wake_runs)").fetchall()}
    if "worker_pid" not in cols:
        db.execute("ALTER TABLE wake_runs ADD COLUMN worker_pid INTEGER")
    if "child_pid" not in cols:
        db.execute("ALTER TABLE wake_runs ADD COLUMN child_pid INTEGER")
    if "slot_lock" not in cols:
        db.execute("ALTER TABLE wake_runs ADD COLUMN slot_lock TEXT")
    db.commit()


_STRIPPED_CHILD_ENV_KEYS = frozenset({
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "XAI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "WORKBENCH_HOST_TOKEN",
    "WORKBENCH_OWNER_TOKEN",
    "WORKBENCH_DASHBOARD_TOKEN",
    "WORKBENCH_STATUS_TOKEN",
    "WORKBENCH_COMPANION_TOKEN",
    "WORKBENCH_PATROL_LLM_API_KEY",
    "MRMEM_TOKEN",
    "MRMEM_TRUESPAN_TOKEN",
    "VECTOR_TOKEN",
    "MR_HTTP_TOKEN",
    "WORKBENCH_STATEBAR_TOKEN",
    "WORKBENCH_BUS_TOKEN",
})

_SHELL_WRAPPERS = frozenset({
    "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe", "openconsole.exe",
    "sh", "bash", "zsh", "dash", "fish", "cmd", "powershell", "pwsh", "bash.exe", "sh.exe",
})
_ACTIVE_TOOL_BINARIES = frozenset({
    "pytest.exe", "pytest", "cargo.exe", "cargo", "rustc.exe", "rustc", "go.exe", "go",
    "docker.exe", "docker", "git.exe", "git", "npm.exe", "npm", "pnpm.exe", "pnpm",
    "yarn.exe", "yarn", "uv.exe", "uv", "pip.exe", "pip", "tsc.exe", "tsc", "eslint",
    "ruff.exe", "ruff", "mypy.exe", "mypy", "dotnet.exe", "dotnet", "msbuild.exe",
    "cmake.exe", "cmake", "make.exe", "make", "ninja.exe", "ninja", "gcc", "clang",
    "mvn", "gradle", "javac", "java.exe", "java",
})


def _build_child_env(agent_cfg=None, *, assignment_id="", task_id="", is_review=False, extra=None):
    """Build sanitized subprocess env, stripping paid API keys and WorkBench admin tokens."""
    env = os.environ.copy()
    allow_passthrough = {
        str(k).strip() for k in ((agent_cfg or {}).get("passthrough_env") or ()) if str(k).strip()
    }
    for key in list(env.keys()):
        if key.upper() in _STRIPPED_CHILD_ENV_KEYS and key not in allow_passthrough:
            env.pop(key, None)
    env["WORKBENCH_HEADLESS"] = "1"
    if assignment_id:
        env["WORKBENCH_ASSIGNMENT_ID"] = str(assignment_id)
    if task_id:
        env["WORKBENCH_TASK_ID"] = str(task_id)
    if is_review:
        env["WORKBENCH_READONLY"] = "1"
    env.setdefault("MCP_TIMEOUT", "60000")
    if isinstance(extra, dict):
        env.update(extra)
    return env


def _is_pid_alive(pid):
    """Cross-platform pure-stdlib OS liveness check for a PID (false for dead/zombie processes)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = kernel32.GetLastError()
                return err == 5  # ERROR_ACCESS_DENIED => process exists
            try:
                code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok and code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            parts = proc_stat.read_text(encoding="utf-8", errors="ignore").rsplit(")", 1)
            if len(parts) == 2 and parts[1].strip().startswith("Z"):
                return False
        except OSError:
            pass
    return True


def _snapshot_win32_children():
    try:
        import ctypes
        from ctypes import wintypes

        th32cs_snapprocess = 0x00000002

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if snap == wintypes.HANDLE(-1).value:
            return None, {}
        children_by_ppid = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                children_by_ppid.setdefault(ppid, []).append((pid, str(entry.szExeFile or "")))
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
        return children_by_ppid, {}
    except (AttributeError, OSError, ValueError):
        return None, {}


def _snapshot_procfs_children():
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None, {}
    children_by_ppid = {}
    cmdline_by_pid = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            lp, rp = stat_txt.find("("), stat_txt.rfind(")")
            if lp < 0 or rp <= lp:
                continue
            comm = stat_txt[lp + 1 : rp]
            rest = stat_txt[rp + 2 :].split()
            if len(rest) < 2 or rest[0] == "Z":
                continue
            ppid = int(rest[1])
            raw_cmd = (
                (entry / "cmdline").read_bytes().replace(b"\x00", b" ")
                .decode("utf-8", "replace").strip()
            )
            children_by_ppid.setdefault(ppid, []).append((pid, comm))
            if raw_cmd:
                cmdline_by_pid[pid] = raw_cmd[:160]
        except (OSError, ValueError):
            continue
    return children_by_ppid, cmdline_by_pid


def _probe_child_tree(root_pid):
    """Inspect real OS child processes of `root_pid` using pure stdlib (zero shell spawn).

    Returns `(subproc_active: bool, active_child_pid: int | None, child_cmdline: str)`.
    Skips persistent stdio MCP helpers (`agent_mcp.py`) to avoid false subproc positives.
    """
    if not isinstance(root_pid, int) or isinstance(root_pid, bool) or root_pid <= 0:
        return False, None, ""
    children_by_ppid, cmdline_by_pid = (
        _snapshot_win32_children() if os.name == "nt" else _snapshot_procfs_children()
    )
    if children_by_ppid is None:
        return False, None, ""

    queue = [(root_pid, 0, False)]
    visited = {root_pid}
    descendants = []
    while queue and len(descendants) < 64:
        cur_pid, depth, under_shell = queue.pop(0)
        if depth >= 6:
            continue
        for cpid, cname in children_by_ppid.get(cur_pid, ()):
            if cpid in visited:
                continue
            visited.add(cpid)
            cmd_full = cmdline_by_pid.get(cpid, "")
            if "agent_mcp.py" in cmd_full.lower():
                continue
            is_shell = cname.lower() in _SHELL_WRAPPERS
            descendants.append((depth + 1, under_shell, is_shell, cpid, cname, cmd_full))
            queue.append((cpid, depth + 1, under_shell or is_shell))

    if not descendants:
        return False, None, ""

    active_candidates = []
    for depth, under_shell, is_shell, cpid, cname, cmd_full in descendants:
        low = cname.lower()
        if low in ("conhost.exe", "openconsole.exe"):
            continue
        if not is_shell and (
            under_shell or low in _ACTIVE_TOOL_BINARIES
            or (cmd_full and "agent_mcp.py" not in cmd_full.lower())
        ):
            active_candidates.append((depth, cpid, sanitize_text(cmd_full or cname, 120)))
    if active_candidates:
        active_candidates.sort(key=lambda x: x[0], reverse=True)
        _, best_pid, best_cmd = active_candidates[0]
        return True, best_pid, best_cmd
    for _depth, _under_shell, is_shell, cpid, cname, cmd_full in reversed(descendants):
        if cname.lower() not in ("conhost.exe", "openconsole.exe") and is_shell:
            return True, cpid, sanitize_text(cmd_full or cname, 120)
    return False, None, ""


def _read_live_tail(log_path, *, max_lines=15, max_chars=1500):
    """Read and sanitize the tail of a run log (extracting compact summaries for JSONL streams)."""
    if not log_path:
        return ""
    p = Path(log_path)
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
        if size <= 0:
            return ""
        with open(p, "rb") as fh:
            if size > 32768:
                fh.seek(size - 32768)
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw)
    out_lines = []
    for ln in cleaned.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("{") and s.endswith("}"):
            try:
                rec = json.loads(s)
            except ValueError:
                rec = None
            if isinstance(rec, dict):
                summary = _summarize_stream_json_record(rec)
                if summary:
                    out_lines.append(sanitize_text(summary, 180))
                continue
        out_lines.append(sanitize_text(s, 180))
    if not out_lines:
        return ""
    joined = "\n".join(out_lines[-max_lines:])
    return joined[-max_chars:]


def _summarize_stream_json_record(rec):
    """Extract a concise human-readable line from a Claude stream-json or Codex JSONL event."""
    rtype = str(rec.get("type") or "").strip().lower()
    if rtype == "assistant":
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        parts = []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name"):
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                arg_hint = (
                    inp.get("command") or inp.get("file_path")
                    or inp.get("path") or inp.get("pattern") or ""
                )
                hint_bit = f": {str(arg_hint)[:80]}" if arg_hint else ""
                parts.append(f"[tool] {b['name']}{hint_bit}")
            elif b.get("type") == "text" and b.get("text"):
                first = next((x.strip() for x in str(b["text"]).splitlines() if x.strip()), "")
                if first:
                    parts.append(first[:120])
        return " | ".join(parts[:2])
    if rtype == "result" and rec.get("result"):
        return f"[result] {str(rec['result'])[:120]}"
    payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    itype = str(item.get("type") or rec.get("item_type") or "").strip()
    if itype == "CommandExecution":
        cmd = item.get("command") or ""
        ec = item.get("exit_code")
        return f"[cmd] {str(cmd)[:90]}" + (f" (exit={ec})" if ec is not None else "")
    if itype == "FileChange":
        changes = item.get("changes") or []
        paths = [str(c.get("path") if isinstance(c, dict) else c) for c in changes[:3]]
        return "[edit] " + ", ".join(Path(x).name for x in paths if x)
    if itype == "AgentMessage":
        parts = item.get("content") or []
        txt = " ".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
        if txt:
            return txt.splitlines()[0][:120]
    return ""


def _git_live_snapshot(cwd, *, base_sha=""):
    """Collect lightweight working-tree truth (branch, HEAD, dirty count, diff stat)."""
    if (
        not cwd
        or not Path(cwd).is_dir()
        or getattr(subprocess.run, "__module__", "") != "subprocess"
    ):
        return {}
    if not (Path(cwd) / ".git").exists():
        return {}
    kw = dict(
        cwd=str(cwd), capture_output=True, text=True, timeout=2.5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    snap = {}
    try:
        br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], **kw)
        if br.returncode == 0 and br.stdout.strip():
            snap["branch_name"] = br.stdout.strip()[:80]
        hd = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], **kw)
        if hd.returncode == 0 and hd.stdout.strip():
            snap["head_sha"] = hd.stdout.strip()[:40]
        st = subprocess.run(["git", "status", "--porcelain"], **kw)
        if st.returncode == 0:
            dirty_lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
            snap["dirty_count"] = len(dirty_lines)
        raw_ds = ""
        clean_base = str(base_sha or "").strip()
        diff_cmds = (
            [["git", "diff", "--shortstat", clean_base], ["git", "diff", "--shortstat"]]
            if clean_base
            else [["git", "diff", "--shortstat", "HEAD"], ["git", "diff", "--shortstat"]]
        )
        for dcmd in diff_cmds:
            ds = subprocess.run(dcmd, **kw)
            if ds.returncode == 0 and ds.stdout.strip():
                raw_ds = ds.stdout.strip()
                break
        if raw_ds:
            m_files = re.search(r"(\d+)\s+file", raw_ds)
            m_ins = re.search(r"(\d+)\s+insertion", raw_ds)
            m_del = re.search(r"(\d+)\s+deletion", raw_ds)
            ins = int(m_ins.group(1)) if m_ins else 0
            dels = int(m_del.group(1)) if m_del else 0
            files = int(m_files.group(1)) if m_files else 0
            if files or ins or dels:
                snap["diff_summary"] = f"+{ins}/-{dels} · {files} files"
    except (OSError, subprocess.SubprocessError):
        pass
    return snap


def reconcile_zombie_runs(db, config=None, call=None):
    """Detect local `wake_runs` stuck in `running` whose OS worker PID died."""
    ensure_tables(db)
    rows = db.execute(
        "SELECT assignment_id, agent, task_id, worker_pid, child_pid, slot_lock, started_at "
        "FROM wake_runs WHERE status='running'"
    ).fetchall()
    reconciled = []
    for row in rows:
        aid = row["assignment_id"]
        agent = row["agent"]
        wpid = row["worker_pid"]
        cpid = row["child_pid"]
        slot_lock = row["slot_lock"]
        alive = False
        if isinstance(wpid, int) and wpid > 0:
            alive = _is_pid_alive(wpid)
            if not alive and isinstance(cpid, int) and cpid > 0:
                alive = _is_pid_alive(cpid)
        else:
            # Legacy row without stored worker_pid: verify via slot lock file occupancy
            if slot_lock and Path(slot_lock).exists():
                probe_lk = _acquire_lock(Path(slot_lock))
                if probe_lk is None:
                    alive = True
                else:
                    _release_lock(probe_lk)
            elif config is not None:
                lim = max_concurrent_runs(config, agent)
                alive = _count_free_slots(agent, lim) < lim
        if alive:
            continue
        summary = "进程异常消失（已自动回收僵尸状态）"
        db.execute(
            "UPDATE wake_runs SET status='dead_unexpected', finished_at=?, exit_code=-9, "
            "summary=? WHERE assignment_id=? AND status='running'",
            (_utc_now(), summary, aid),
        )
        reconciled.append({
            "assignment_id": aid,
            "agent": agent,
            "task_id": row["task_id"],
            "worker_pid": wpid,
        })
        if config is not None and call is not None:
            try:
                call(config, agent, "report", {
                    "assignment_id": aid,
                    "idempotency_key": "wakerun-zombie-" + digest(aid)[:24],
                    "text": (
                        f"【自动唤醒进程异常消失】本机 {agent} worker 进程"
                        f"（PID={wpid or '未知'}）已不存在，已自动回收僵尸忙碌状态并退回待办队列。"
                    ),
                    "final": False,
                    "failed": True,
                    "exit_code": -9,
                    "stop_reason": "dead_unexpected",
                    "error_summary": summary,
                })
            except (TransportError, OSError, ValueError):
                pass
    if reconciled:
        db.commit()
    return reconciled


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


_CMD_UNSAFE_RE = re.compile(r'[\r\n\x00&|<>%^"!`]')
_FILE_TRANSFER_MCP_TOOLS = (
    "send_file_to_agent",
    "send_file_to_owner",
    "download_inbox_file",
)
_AGY_FILE_TRANSFER_DENY = tuple(f"mcp(workbench-dev/{t})" for t in _FILE_TRANSFER_MCP_TOOLS)
_CLAUDE_FILE_TRANSFER_DISALLOW = tuple(f"mcp__workbench-dev__{t}" for t in _FILE_TRANSFER_MCP_TOOLS)


def _resolve_shim_target(exe, txt):
    """Parse common Windows .cmd/.bat shims (Node, Python, native .exe) so we bypass cmd.exe completely."""
    parent = os.path.dirname(exe)

    # 1. Node.js shims (npm/pnpm/yarn: "%dp0%\..." or "%~dp0..." pointing to .js/.mjs/.cjs)
    for pat in (
        r'"(?:%~?dp0%?|%dp0%)[\\/]([^"\r\n]+?\.(?:c?m?js))"',
        r'(?:node(?:\.exe)?)\s+"([^"\r\n]+?\.(?:c?m?js))"',
    ):
        m = re.search(pat, txt, re.IGNORECASE)
        if m:
            raw_script = m.group(1).replace("\\", "/")
            script = raw_script if os.path.isabs(raw_script) else os.path.normpath(os.path.join(parent, raw_script))
            sibling_node = os.path.join(parent, "node.exe")
            node_bin = sibling_node if os.path.isfile(sibling_node) else shutil.which("node")
            if os.path.isfile(script) and node_bin:
                return [node_bin, script]

    # 2. Python shims ("%dp0%\..." or python.exe "...\.py")
    for pat in (
        r'"(?:%~?dp0%?|%dp0%)[\\/]([^"\r\n]+?\.py)"',
        r'(?:python(?:\.exe)?|py(?:\.exe)?)\s+(?:-[A-Za-z0-9]+\s+)*"([^"\r\n]+?\.py)"',
    ):
        m = re.search(pat, txt, re.IGNORECASE)
        if m:
            raw_script = m.group(1).replace("\\", "/")
            script = raw_script if os.path.isabs(raw_script) else os.path.normpath(os.path.join(parent, raw_script))
            sibling_py = os.path.join(parent, "python.exe")
            py_bin = sibling_py if os.path.isfile(sibling_py) else (shutil.which("python") or sys.executable)
            if os.path.isfile(script) and py_bin:
                return [py_bin, script]

    # 3. Native .exe wrappers ("%dp0%\...\tool.exe" %* or "C:\...\tool.exe" %*)
    for pat in (
        r'"(?:%~?dp0%?|%dp0%)[\\/]([^"\r\n]+?\.exe)"\s+%\*',
        r'"([A-Za-z]:[\\/][^"\r\n]+?\.exe)"\s+%\*',
    ):
        m = re.search(pat, txt, re.IGNORECASE)
        if m:
            raw_bin = m.group(1).replace("\\", "/")
            target = raw_bin if os.path.isabs(raw_bin) else os.path.normpath(os.path.join(parent, raw_bin))
            if os.path.isfile(target):
                return [target]
    return None


def _wrap_windows_cmd(cmd):
    """Ensure .cmd/.bat shims run safely under CreateProcess on Windows without cmd.exe injection."""
    if os.name != "nt" or not cmd:
        return cmd
    exe = str(cmd[0])
    win_shim = PureWindowsPath(exe)
    if win_shim.suffix.lower() not in (".cmd", ".bat"):
        return cmd
    if os.path.isfile(exe):
        try:
            with open(exe, encoding="utf-8", errors="ignore") as fh:
                txt = fh.read()
            resolved = _resolve_shim_target(exe, txt)
            if resolved:
                return [*resolved, *cmd[1:]]
        except OSError:
            pass
    # Fail closed before falling back to cmd.exe /d /c if any argument contains newlines or shell metacharacters.
    for arg in cmd:
        if _CMD_UNSAFE_RE.search(str(arg)):
            raise ValueError(
                f"refusing unsafe cmd.exe /c fallback for Windows shim {exe!r}: "
                "argument contains newlines or shell metacharacters; configure direct .exe or supported shim"
            )
    return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *cmd]


def _cli_for(agent, runner_cfg=None):
    return ((runner_cfg or {}).get("cli") or ("agy" if agent == "reviewer" else agent)).strip()


def select_review_model(executor_model):
    """Match server rule (workdesk.reviews): default carbon-medium; opus-5-5-high if carbon; neon-medium if unknown."""
    raw = (executor_model or "").strip().lower()
    if not raw:
        return "gemini-4-neon-medium"
    if "carbon" in raw:
        return "claude-opus-5-5-high"
    return "gemini-4-carbon-medium"


def detect_executable(agent, runner_cfg=None):
    runner_cfg = runner_cfg or {}
    explicit = (runner_cfg.get("exe") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    cli = _cli_for(agent, runner_cfg)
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
    for cand in candidates.get(cli, []):
        if cand and Path(cand).is_file():
            return cand
    return None


def build_review_prompt(agent, job):
    rc = job.get("review_context") or {}
    aid = job.get("assignment_id") or ""
    rec_model = rc.get("recommended_model") or select_review_model(rc.get("executor_model"))
    lines = [
        f"你是 WorkBench 的独立代码/交付物审核 Agent（身份 `{agent}`，推荐审核模型 `{rec_model}`）。请以严格只读方式核验以下交付物并提交结构化结论：",
        "",
        f"- **Assignment ID**: `{aid}`",
        f"- **Task ID**: `{job.get('task_id')}`",
        f"- **任务标题**: {job.get('title', '')}",
        f"- **交付物**: {rc.get('deliverable_title', '')} (v{rc.get('deliverable_revision', 1)}, kind={rc.get('deliverable_kind', 'general')})",
        f"- **产物引用 (artifact_ref)**: `{rc.get('artifact_ref', '')}`",
        f"- **提交方**: `{rc.get('submitter_id') or '未知'}`（执行模型：`{rc.get('executor_model') or '未知'}`）",
    ]
    if job.get("goal"):
        lines.append(f"- **任务目标**: {job['goal']}")
    if job.get("done_summary"):
        lines.append(f"- **执行方自述摘要**: {sanitize_text(job['done_summary'], 1200)}")
    wt = job.get("worktree") if isinstance(job.get("worktree"), dict) else None
    if wt and wt.get("branch_name"):
        wt_line = f"- **任务隔离分支**: `{wt['branch_name']}`"
        if wt.get("base_sha") and wt.get("head_sha"):
            wt_line += f"（`{wt['base_sha'][:10]}..{wt['head_sha'][:10]}`）"
        if wt.get("diff_summary"):
            wt_line += f" · {wt['diff_summary']}"
        lines.append(wt_line)
        if wt.get("worktree_path"):
            lines.append(
                f"- **Worktree 路径**: `{wt['worktree_path']}`（请在此分支/目录下只读核验）"
            )
    prev = rc.get("previous_reviews") or []
    if prev:
        last = prev[0]
        lines.append(f"- **上一轮审核（v{last.get('deliverable_revision')}）**: verdict={last.get('verdict')} — {sanitize_text(last.get('summary', ''), 300)}")
    lines.extend([
        "",
        "【严格红线与提速要求】",
        "1. 全程只读：严禁修改任何代码/配置/文件，严禁 git commit/checkout/reset/stash，严禁部署或重启服务，严禁泄露任何密钥或 Token。",
        "2. 禁止浪费时间重复查元数据：本审核单已由系统自动认领，交付物与任务目标已在上方给出，直接去本机仓库核验，不要先调多余 MCP 查元数据。",
        "3. 合并命令减少冷启动：优先用 1-2 条合并命令一次性完成 `git show --stat`、工作区检查与核心单测复跑（Python 单测加 `PYTHONDONTWRITEBYTECODE=1` 与 `-p no:cacheprovider`）。",
        "4. 面向老板写四项大白话简报（就在同一次 submit_review 里顺带填，不增加额外工具调用）：\n"
        "   - `boss_why`：为什么做这件事（起因/痛点，一句人话）\n"
        "   - `boss_what`：实际做了什么改动（一句人话，严禁内部函数名/文件路径/git hash/dlv编号）\n"
        "   - `boss_blocker`：卡在什么点或遗留风险（没卡就留空字符串 `\"\"`，首页会自动隐藏！）\n"
        "   - `boss_verify`：完成了什么 + 老板 10 秒内怎么亲自试一下就能验收（例：`已上线生图工具，给助手 Bot 发“画一张海边自拍试试”，出图正常即可点签收`）\n"
        "   - `summary` 与 `issues` 严禁写“全程保持只读 / 触发 soft_timeout / 进入收尾回合”这类内部运行流水账。",
        f"5. 核验完毕后必须调用 `submit_review(assignment_id='{aid}', verdict='passed'|'conditional'|'failed', summary='...', boss_why='...', boss_what='...', boss_blocker='', boss_verify='...', checks=[{{'item':'...','result':'pass'|'warn'|'fail'|'unknown','evidence':'...'}}], issues=[{{'severity':'high'|'medium'|'low','title':'...','detail':'...'}}], report_ref='...', reviewer_model='{rec_model}')` 结束审核。",
    ])
    return "\n".join(lines)


def humanize_wake_failure(agent: str, exit_code: int, error_summary: str, stop_reason: str = "") -> str:
    """将自动唤醒失败的原始退出码/英文报错翻译为可读中文人话，避免任务卡片被机器堆栈污染。"""
    raw = str(error_summary or "").strip()
    low = raw.lower()
    sr = str(stop_reason or "").strip()
    ref = raw.replace("\n", " | ")[:140]

    if "authentication timed out" in low or "authorization code" in low or "authentication failed" in low:
        headline = f"【自动执行因登录过期中断】本机 {agent} 无头 CLI 登录态已过期（等待授权码超时），尚未修改代码。"
        advice = "下一步：在该设备重新登录一次 CLI 鉴权后重新派单，或改派其他在线设备。"
    elif "auto-denied" in low or ("permission" in low and ("read_file" in low or "headless" in low)):
        headline = f"【自动执行被无头权限拦截】本机 {agent} 缺少工具预授权（如 read_file），被系统自动拒绝导致零输出退出、未产生改动。"
        advice = "下一步：在无头 settings.json 补齐对应工具放行规则后重新派单。"
    elif "not supported when using codex" in low or "model is not supported" in low or "invalid model" in low:
        headline = f"【自动执行因模型不兼容中止】本机 {agent} 当前订阅账号不支持所配底层模型，启动即报错退出。"
        advice = "下一步：切换为当前账号支持的可用模型后重新派单。"
    elif "unexpected argument" in low or "unrecognized arguments" in low:
        headline = f"【自动执行因 CLI 参数不兼容失败】唤醒脚本传入了新版 {agent} CLI 不识别的参数，尚未开始执行。"
        advice = "下一步：同步更新本机 wake_runner.py 后重新派单。"
    elif exit_code == 124 or "timeout" in sr.lower() or "timed out" in low:
        headline = f"【自动执行超时停下】本机 {agent} 本轮达到时间上限自动中止，任务尚未结单。"
        advice = "下一步：核查当前进度后决定续跑、拆小任务或人工接手。"
    elif exit_code == 0:
        headline = f"【自动执行结束但未交单】本机 {agent} 已退出，但未调用交单接口（任务仍在待办状态）。"
        advice = "下一步：人工核查改动是否已完成，必要时补交单或重新派发。"
    else:
        headline = f"【自动执行异常退出】本机 {agent} 无头进程异常终止（exit={exit_code}），已退回待办队列。"
        advice = "下一步：查看本机日志确认原因后重派，或直接人工处理。"

    lines = [headline, advice]
    if ref and ref != f"exit={exit_code}":
        lines.append(f"技术参考：{ref}")
    return "\n".join(lines)


def _normalize_continue_stop_reason(raw):
    """Map runner stop reasons to canonical WorkBench self-loop stop reasons, or None if not eligible."""
    if not isinstance(raw, str):
        return None
    low = raw.strip().lower()
    if not low:
        return None
    if low in ("time_budget", "soft_timeout") or low.startswith(
        ("time_budget:", "soft_timeout:", "coordinator_wrap_up:time_budget", "coordinator_wrap_up:soft_timeout")
    ):
        return "time_budget"
    if low == "context_near_limit" or low.startswith(
        ("context_near_limit:", "coordinator_wrap_up:context_near_limit")
    ):
        return "context_near_limit"
    return None


def compute_repo_progress_fingerprint(cwd, error_signature=""):
    """Compute sha256(git_head|changed_files_digest|error_signature) for zero-progress detection."""
    git_head = ""
    changed_digest = ""
    if cwd and Path(cwd).is_dir() and getattr(subprocess.run, "__module__", "") == "subprocess":
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            r_head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True,
                timeout=5, creationflags=cflags,
            )
            if r_head.returncode == 0:
                git_head = (r_head.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            r_stat = subprocess.run(
                ["git", "status", "--porcelain"], cwd=cwd, capture_output=True, text=True,
                timeout=5, creationflags=cflags,
            )
            if r_stat.returncode == 0:
                status_text = (r_stat.stdout or "").strip()
                changed_digest = hashlib.sha256(status_text.encode("utf-8")).hexdigest()[:32] if status_text else ""
        except (OSError, subprocess.SubprocessError):
            pass
    err_sig = sanitize_text(str(error_signature or ""), 160).strip()
    raw = f"{git_head}|{changed_digest}|{err_sig}"
    fp = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return fp, git_head, changed_digest, err_sig


def _should_start_fresh_session(job):
    """Force a fresh context window on self-loop continuation batons or cross-device handoffs."""
    job = job or {}
    return job.get("origin") == "workbench.continue" or bool(job.get("cross_device_handoff"))


def build_triage_prompt(agent, job):
    """Lightweight read-only prompt for auditing pending deliverables (obsolete/mergeable/accept)."""
    aid = job.get("assignment_id") or ""
    tc = job.get("triage_context") or {}
    rec_model = tc.get("recommended_model") or "gemini-4-neon-medium"
    pending = tc.get("pending_deliverables") or []
    recent = tc.get("recent_tasks") or []
    lines = [
        f"你是 WorkBench 轻量批量体检 Agent（只读，执行器 `{agent}`），老板刚在验收栏点击了“AI 体检过时/可合流单”。",
        f"- **assignment_id**: `{aid}`",
        f"- **待体检交付物共 {len(pending)} 条**：",
    ]
    for idx, d in enumerate(pending, 1):
        why = sanitize_text(d.get("boss_why") or "", 80)
        what = sanitize_text(d.get("boss_what") or d.get("boss_summary") or "", 100)
        lines.append(
            f"  {idx}. dlv=`{d.get('deliverable_id')}` | task=`{d.get('task_id')}` | 时间={d.get('submitted_at') or ''} | "
            f"审核={d.get('review_status') or 'none'} | 任务={sanitize_text(d.get('task_title') or d.get('dlv_title') or '', 70)}"
        )
        if what or why:
            lines.append(f"     简报：{why} / {what}")
        if d.get("artifact_ref"):
            lines.append(f"     产物：{sanitize_text(d.get('artifact_ref') or '', 120)}")
    if recent:
        lines.append("")
        lines.append("近期可作为合流目标的活跃/已完结任务（供 action='merge' 选 target_task_id）：")
        for t in recent[:35]:
            lines.append(f"  - task=`{t.get('task_id')}` [{t.get('state')}] {sanitize_text(t.get('title') or '', 70)}")
    lines.extend([
        "",
        "【体检原则（全程只读，快速完成，≤2 分钟）】",
        "1. 严禁修改任何文件、代码或数据库，不要调用多余工具；仅凭上方清单即可完成大部分判断（极少数不确定的可用 1 条只读 git log 核对版本先后）。",
        "2. 逐条给出分类 action：",
        "   - `merge`：属于同一项目/功能的旧版本修复或前置子单，已被清单中更新的某条大单覆盖（必须填 `target_task_id`）。",
        "   - `supersede`：已过时、属于早期历史里程碑、跨设备同步子单，或已在后续直接处理完毕无需再验收。",
        "   - `accept`：已是最新有效版本且信息清楚、无明显风险，推荐老板一键签收。",
        "   - `keep`：存在真实卡点、待老板人工实测或重要决策，建议保留单独看。",
        "3. `summary` 用一句大白话汇总（例：`共体检 8 条：2 条已被新版本覆盖建议合流，4 条最新可一键签收，2 条需重点核对`），每条 `reason` 控制在 30 字以内大白话（零路径/零代码名/零 emoji）。",
        f"4. 最后必须调用 `submit_triage(assignment_id='{aid}', summary='...', recommendations=[{{'deliverable_id':'...','task_id':'...','action':'merge'|'supersede'|'accept'|'keep','target_task_id':'...','reason':'...'}}], reviewer_model='{rec_model}')` 结束体检。",
    ])
    return "\n".join(lines)


def build_prompt(agent, job, config):
    if job.get("origin") == "workbench.triage" or job.get("triage_context"):
        return build_triage_prompt(agent, job)
    if job.get("origin") == "workbench.review" or job.get("review_context"):
        return build_review_prompt(agent, job)
    chk = job.get("latest_checkpoint") or {}
    is_continue = job.get("origin") == "workbench.continue"
    is_cross_device = bool(job.get("cross_device_handoff"))
    if is_cross_device:
        prev_who = job.get("previous_executor_id") or job.get("fallback_from") or "另一台设备"
        intro = (
            f"你被 WorkBench 跨设备动态路由唤醒（从 `{prev_who}` 跨机接棒至本机 `{agent}` · 强制全新上下文窗口）。"
            f"请务必先阅读下方 `latest_checkpoint`，并在本地仓库检查 `git status` 与 `git log -n 5` 后无缝续跑："
        )
    elif is_continue:
        intro = (
            f"你被 WorkBench 自 Loop 接力引擎自动唤醒（新一棒 · 全新上下文窗口），接力本机 `{agent}` 的开发任务。"
            f"请先阅读下方 `latest_checkpoint` 并检查 `git status` / `git log -n 5` 后继续推进："
        )
    else:
        intro = (
            f"你被 WorkBench 自动唤醒，接手一项指派/交接给本机 `{agent}` 的开发任务。"
            f"请作为一个离散的 Always-On Run 独立完成并汇报："
        )
    lines = [
        intro,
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
    wt = job.get("worktree") if isinstance(job.get("worktree"), dict) else None
    if wt and wt.get("branch_name"):
        lines.append(
            f"- **隔离分支 (Worktree)**: `{wt['branch_name']}`"
            f"（工作目录 `{wt.get('worktree_path', '')}`）"
        )
        lines.append(
            "  - 所有代码改动必须留在当前隔离分支内，交单（`submit_deliverable` / "
            "`report_progress(final=True)`）前务必 `git commit` 清理干净工作树；"
            "严禁直接合并或推送 `main`。"
        )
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
        raw_ds = str(job["done_summary"]).strip()
        excerpt = raw_ds[:1000] if "---\n【历史记录】" in raw_ds else raw_ds[-1000:]
        lines.append("")
        lines.append("### 已有进展摘录")
        lines.append(excerpt)
    roots = ", ".join(config.get("roots") or [])
    lines.extend([
        "",
        "### 执行协议（必须遵守）",
        f"1. 本机授权项目目录：{roots}",
        f"2. 该任务已自动认领（assignment_id=`{job.get('assignment_id')}`）。请直接执行任务目标并做真实验证。",
        "3. 完成后务必调用 `workbench-dev` MCP 工具：",
        f"   - 若产出了具体交付物（代码提交/PR/文档/构建包）：先调用 `submit_deliverable(assignment_id='{job.get('assignment_id')}', title='...', artifact_ref='...')`（返工重提可传原 `deliverable_id` 自动升级版本号）；",
        "   - 汇报以交单为界：本轮只在结单、或交出去/挂起之前（ask_human、request_approval、handoff_task、delegate_task）调用一次 `report_progress`，不要每个小步骤都汇报。"
        "交单前务必先替主人梳理总结一遍（严禁贴原始长日志、英文报错堆栈或退出码）：done=先用 1-3 句中文大白话给出最终结论与已验证结果；"
        "summary=按编号简明梳理每一步在干嘛（如「1) 定位原因… 2) 修改方案… 3) 实测验证…」，控制在 300 字内）；"
        "why=一句话说明为什么做；difficulties=遇到的关键问题；blocker=卡在哪；next_step=下一步建议；严禁往设备聚合卡交单；"
        "若主人就方案取舍、方向边界或暂缓条件做了重要决策，务必在摘要中以「【主人决策】…」显式落盘到任务状态，避免后续遗忘；",
        f"   - 若任务全部完成并验证通过：调用 `report_progress(checkpoint_id='...', summary='...', why='...', done='...', difficulties='...', assignment_id='{job.get('assignment_id')}', final=True)` 结单；",
        f"   - 若需要主人确认/补充信息：调用 `ask_human(assignment_id='{job.get('assignment_id')}', question='一句话说清要拍板的事', details='用精简编号列出选项与推荐方案，不超过 6 行，禁止粘贴大段原始表格或长日志')` 挂起等待（人类答复后会自动再次唤醒你）；",
        f"   - 若需要主人显式审批高风险操作：调用 `request_approval(assignment_id='{job.get('assignment_id')}', summary='...', tool_name='...')` 挂起等待审批；",
        f"   - 若需要转交给另一台机器或另一个 Agent：先 `list_agents()`（查看各机在线状态和本地 git 仓库）再调用 `handoff_task(...)` 整单交接；",
        f"   - 若要别的 Agent 先做一部分、做完你再继续：调用 `delegate_task(..., parent_assignment_id='{job.get('assignment_id')}')`，然后结束本轮；对方结单后你会被自动唤醒，结果在上方「委派的子任务」里；",
        "   - 若这张任务是别人委派给你的：做完后用 `report_progress(final=True)` 结单就是回复，派单方会自动被唤醒；不要另建回执任务派回去。",
        "   - 可按需调用 `work_memory_search(query='...')` 检索历史语义上下文，并在结单前用 `work_memory_write(summary='...', task_id=..., assignment_id=...)` 沉淀关键事实结论。",
        "4. 若任务耗时较长临近软超时，请主动调用 `save_checkpoint(...)` 与 `report_progress(..., final=False)` 保存已完成项、待验证项与下一步，便于无缝续跑；被主脑或超时切入收尾回合时禁止再跑构建/改代码，只做现场保存与交接。",
        "5. 严禁泄露任何密码、Token 或私钥到汇报中。",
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


def _claude_session(task_id, cwd, *, force_fresh=False):
    """One Claude conversation per task; starts a brand-new context window when `force_fresh=True`
    (self-loop `workbench.continue` batons or cross-device handoffs)."""
    if not task_id:
        return [], cwd
    import uuid
    path = state_dir() / "claude-sessions.json"
    try:
        sessions = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sessions = {}
    known = sessions.get(task_id) or {}
    if not force_fresh and known.get("session") and _claude_transcript_exists(known["session"]):
        # --resume finds the transcript through the project folder of its original cwd
        return ["--resume", known["session"]], known.get("cwd") or cwd
    session = str(uuid.uuid4())
    sessions[task_id] = {"session": session, "cwd": cwd, "started_at": _utc_now()}
    path.write_text(json.dumps(sessions, ensure_ascii=False, indent=2), encoding="utf-8")
    return ["--session-id", session], cwd


def compute_time_budget(config, agent_cfg):
    """Split total timeout into (soft_timeout_s, grace_seconds, total_timeout_s)."""
    wr = config.get("wake_runner") or {}
    total_s = max(30, int(agent_cfg.get("timeout_seconds") or wr.get("timeout_seconds") or 900))
    raw_grace = agent_cfg.get("grace_seconds") if agent_cfg.get("grace_seconds") is not None else wr.get("grace_seconds")
    if raw_grace is None:
        grace_s = min(180, max(0, total_s // 6)) if total_s > 60 else 0
    else:
        grace_s = max(0, int(raw_grace))
    if total_s > 60:
        grace_s = min(grace_s, max(0, total_s - 60))
    else:
        grace_s = min(grace_s, max(0, total_s - 10))
    soft_s = max(10, total_s - grace_s)
    return soft_s, grace_s, total_s


def compute_three_stage_timeouts(config, agent_cfg, job=None):
    """Resolve three-stage timeouts (queue / idle / total + soft/grace) honoring review budgets."""
    wr = (config or {}).get("wake_runner") or {}
    acfg = agent_cfg or {}
    job = job or {}
    is_triage = (job.get("origin") == "workbench.triage") or bool(job.get("triage_context"))
    is_review = is_triage or (job.get("origin") == "workbench.review") or bool(job.get("review_context"))
    rc_budget = (job.get("review_context") or {}).get("review_budget") or {}

    if is_triage and acfg.get("timeout_seconds") is None:
        eff_acfg = dict(acfg, timeout_seconds=180)
    elif is_review and acfg.get("timeout_seconds") is None and rc_budget.get("total_timeout_s"):
        eff_acfg = dict(acfg, timeout_seconds=int(rc_budget["total_timeout_s"]))
    else:
        eff_acfg = acfg
    soft_s, grace_s, total_s = compute_time_budget(config, eff_acfg)

    if acfg.get("queue_timeout_seconds") is not None:
        queue_s = max(0, int(acfg["queue_timeout_seconds"]))
    elif is_review and rc_budget.get("queue_timeout_s") is not None:
        queue_s = max(0, int(rc_budget["queue_timeout_s"]))
    elif wr.get("queue_timeout_seconds") is not None:
        queue_s = max(0, int(wr["queue_timeout_seconds"]))
    else:
        queue_s = 180

    if acfg.get("idle_timeout_seconds") is not None:
        idle_s = max(0, int(acfg["idle_timeout_seconds"]))
    elif is_review and rc_budget.get("idle_timeout_s") is not None:
        idle_s = max(0, int(rc_budget["idle_timeout_s"]))
    elif wr.get("idle_timeout_seconds") is not None:
        idle_s = max(0, int(wr["idle_timeout_seconds"]))
    else:
        idle_s = 120 if is_review else 900

    return {
        "queue_timeout_s": queue_s,
        "idle_timeout_s": idle_s,
        "soft_timeout_s": soft_s,
        "grace_seconds": grace_s,
        "total_timeout_s": total_s,
    }


def _extract_cli_context_usage(
    cli,
    started_epoch,
    *,
    log_path=None,
    session_id=None,
    home=None,
    transcript_path=None,
    cwd=None,
    assignment_id=None,
):
    """Extract real context token usage from Codex rollout logs or Claude main-turn transcripts."""
    base_home = Path(home) if home is not None else Path.home()
    cutoff = started_epoch - 5.0

    def _finish(ctx_tokens, inp_tokens=None, out_tokens=None, ctx_win=None):
        if ctx_tokens is None or ctx_tokens <= 0:
            return {}
        res = {"context_tokens": int(ctx_tokens)}
        if inp_tokens is not None and inp_tokens >= 0:
            res["input_tokens"] = int(inp_tokens)
        if out_tokens is not None and out_tokens >= 0:
            res["output_tokens"] = int(out_tokens)
        if ctx_win and ctx_win > 0:
            res["context_window"] = int(ctx_win)
            res["context_percent"] = round(min(100.0, (ctx_tokens / float(ctx_win)) * 100.0), 2)
        return res

    if cli == "codex":
        targets = []
        if transcript_path and Path(transcript_path).is_file():
            targets.append(Path(transcript_path))
        else:
            candidates = []
            sess_root = base_home / ".codex" / "sessions"
            if sess_root.is_dir():
                for path in sess_root.glob("*/*/*/rollout-*.jsonl"):
                    try:
                        st = path.stat()
                        if st.st_mtime >= cutoff:
                            candidates.append((st.st_mtime, path))
                    except OSError:
                        continue
            candidates.sort(key=lambda item: item[0], reverse=True)
            picked = _select_codex_rollout(
                candidates, cwd=cwd, assignment_id=assignment_id, log_path=log_path
            )
            if picked is not None:
                targets.append(picked)
            elif log_path and Path(log_path).is_file():
                targets.append(Path(log_path))
        for path in targets:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for ln in reversed(lines[-80:]):
                if "token" not in ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
                info = payload.get("info") if isinstance(payload.get("info"), dict) else payload
                last_usage = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
                if last_usage:
                    total = last_usage.get("total_tokens")
                    inp = last_usage.get("input_tokens")
                    out = last_usage.get("output_tokens")
                    if total is None and inp is not None:
                        total = int(inp) + int(last_usage.get("cached_input_tokens") or 0) + int(out or 0)
                    win = info.get("model_context_window")
                    if isinstance(total, (int, float)) and total > 0:
                        return _finish(int(total), inp, out, win)
        return {}

    if cli == "claude":
        proj_root = base_home / ".claude" / "projects"
        candidates = []
        if proj_root.is_dir():
            pattern = f"*/{session_id}.jsonl" if session_id else "*/*.jsonl"
            for path in proj_root.glob(pattern):
                try:
                    st = path.stat()
                    if session_id or st.st_mtime >= cutoff:
                        candidates.append((st.st_mtime, path))
                except OSError:
                    continue
        candidates.sort(key=lambda item: item[0], reverse=True)
        for _, path in candidates[:2]:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for ln in reversed(lines[-100:]):
                if "usage" not in ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("isSidechain"):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                inp = int(usage.get("input_tokens") or 0)
                cache_create = int(usage.get("cache_creation_input_tokens") or 0)
                cache_read = int(usage.get("cache_read_input_tokens") or 0)
                out = int(usage.get("output_tokens") or 0)
                ctx_tokens = inp + cache_create + cache_read
                if ctx_tokens > 0:
                    win = int(usage.get("context_window") or 200000)
                    return _finish(ctx_tokens, ctx_tokens, out, win)
        return {}

    return {}


def _is_full_access_enabled(config, agent_cfg, *, is_review):
    """Return True only when full_access is explicitly enabled AND the run is NOT a read-only review."""
    if is_review:
        return False
    if "full_access" in (agent_cfg or {}):
        return bool(agent_cfg.get("full_access"))
    wr = (config or {}).get("wake_runner") or {}
    return bool(wr.get("full_access", False))


def _write_agy_settings(sd: Path, settings_file: Path, payload: str, aid_raw: str, role_tag: str):
    """Write isolated per-assignment agy settings and best-effort atomic legacy mirror."""
    if aid_raw:
        safe_aid = re.sub(r"[^A-Za-z0-9_.-]+", "_", aid_raw)[:64]
        run_settings_dir = sd / "run-settings"
        run_settings_dir.mkdir(parents=True, exist_ok=True)
        effective = run_settings_dir / f"agy-{role_tag}-{safe_aid}.json"
        effective.write_text(payload, encoding="utf-8")
    else:
        effective = settings_file
    tmp_settings = settings_file.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        tmp_settings.write_text(payload, encoding="utf-8")
        os.replace(tmp_settings, settings_file)
    except OSError:
        try:
            tmp_settings.unlink(missing_ok=True)
        except OSError:
            pass
        if not aid_raw:
            settings_file.write_text(payload, encoding="utf-8")
    return effective


def build_command(
    agent, exe, prompt, config, job, agent_cfg, *, timeout_override=None, cwd_override=None
):
    roots = [str(Path(r)) for r in (config.get("roots") or []) if Path(r).is_dir()]
    matched_repo = _match_repo_from_job(job, roots) if roots else None
    if cwd_override and Path(cwd_override).is_dir():
        cwd = str(Path(cwd_override))
    else:
        cwd = matched_repo or (roots[0] if roots else str(Path.home()))
    timeout_s = int(timeout_override) if timeout_override is not None else int(
        agent_cfg.get("timeout_seconds") or config.get("wake_runner", {}).get("timeout_seconds") or 900
    )
    cli = _cli_for(agent, agent_cfg)
    is_triage = (job.get("origin") == "workbench.triage") or bool(job.get("triage_context"))
    is_review = is_triage or (job.get("origin") == "workbench.review") or bool(job.get("review_context")) or (agent == "reviewer")
    full_access = _is_full_access_enabled(config, agent_cfg, is_review=is_review)
    assert not (is_review and full_access), "review runs must never enable full_access"
    if cli == "agy":
        sd = state_dir()
        sd_reads = [f"read_file({p})" for p in dict.fromkeys((str(sd), sd.as_posix()))]
        if is_review:
            settings_file = sd / f"agy-review-{agent}-settings.json"
            read_roots = list(dict.fromkeys([*roots, *([cwd] if cwd_override else [])]))
            scoped_read = [
                f"read_file({p})"
                for r in read_roots
                for p in dict.fromkeys((r, Path(r).as_posix()))
            ]
            mcp_allow = "mcp(workbench-review/*)" if agent == "reviewer" else "mcp(workbench-dev/*)"
            mcp_deny = ["mcp(workbench-dev/*)"] if agent == "reviewer" else []
            allow = agent_cfg.get("allow") or [mcp_allow, "command(*)", *scoped_read, *sd_reads]
            base_deny = [*mcp_deny, "write_file(*)", "read_file(*.dpapi)", "write_file(*.dpapi)", *_AGY_FILE_TRANSFER_DENY]
            custom_deny = list(agent_cfg.get("deny") or [])
            deny = list(dict.fromkeys([*base_deny, *custom_deny]))
        elif full_access:
            settings_file = sd / "agy-wake-settings.json"
            allow = agent_cfg.get("allow") or ["mcp(workbench-dev/*)", "mcp(*)", "command(*)", "read_file(*)", "write_file(*)"]
            base_deny = ["mcp(workbench-review/*)", "read_file(*.dpapi)", "write_file(*.dpapi)"]
            custom_deny = list(agent_cfg.get("deny") or [])
            deny = list(dict.fromkeys([*base_deny, *custom_deny]))
        else:
            settings_file = sd / "agy-wake-settings.json"
            # Headless agy cannot ask, so anything not allowed here is silently denied: file reads/writes are allowed
            # inside the authorized project roots only (both path spellings, since agy matches the literal prefix).
            rw_roots = list(dict.fromkeys([*roots, *([cwd] if cwd_override else [])]))
            scoped = [
                f"{tool}({p})"
                for r in rw_roots
                for p in dict.fromkeys((r, Path(r).as_posix()))
                for tool in ("read_file", "write_file")
            ]
            allow = agent_cfg.get("allow") or ["mcp(workbench-dev/*)", "mcp(*)", "command(*)", *scoped, *sd_reads]
            deny = agent_cfg.get("deny") or ["mcp(workbench-review/*)", "read_file(*.dpapi)", "write_file(*.dpapi)"]
        # Windows terminal sandbox in headless agy adds ~90s latency per run_command; disable by default unless opted in.
        sandbox_enabled = bool(agent_cfg.get("enable_terminal_sandbox", False))
        settings_payload = json.dumps(
            {
                "enableTerminalSandbox": sandbox_enabled,
                "permissions": {"allow": allow, "deny": deny},
            },
            ensure_ascii=False,
            indent=2,
        )
        aid_raw = str(job.get("assignment_id") or "").strip()
        role_tag = f"review-{agent}" if is_review else "wake"
        effective_settings_file = _write_agy_settings(
            sd, settings_file, settings_payload, aid_raw, role_tag
        )
        if agent_cfg.get("protocol") == "acp" or agent_cfg.get("use_acp"):
            cmd = [exe, "acp", "--settings", str(effective_settings_file)]
            if full_access and not is_review:
                cmd += ["--dangerously-skip-permissions"]
            return cmd, cwd, timeout_s
        # Give agy --print-timeout +60s headroom above soft_timeout_s so wake_runner's soft_timeout
        # fires first and reliably enters the read-only wrap_up grace turn instead of dying with exit=3.
        agy_print_timeout_s = timeout_s + 60
        cmd = [
            exe, "-p", prompt, "--output-format", "text",
            "--print-timeout", f"{agy_print_timeout_s}s",
            "--settings", str(effective_settings_file),
        ]
        if full_access and not is_review:
            cmd += ["--dangerously-skip-permissions"]
            mode = agent_cfg.get("mode")
        else:
            mode = agent_cfg.get("mode") if is_review else agent_cfg.get("mode", "accept-edits")
        if mode:
            cmd += ["--mode", mode]
        if is_review:
            if is_triage:
                tc = job.get("triage_context") or {}
                model = agent_cfg.get("triage_model") or tc.get("recommended_model") or "gemini-4-neon-medium"
            else:
                rc = job.get("review_context") or {}
                model = (agent_cfg.get("force_model") or rc.get("recommended_model")
                         or select_review_model(rc.get("executor_model")) or agent_cfg.get("model"))
        else:
            model = agent_cfg.get("model")
        if model:
            cmd += ["--model", model]
        primary_dir = cwd if cwd_override else matched_repo
        add_dirs = (
            [primary_dir]
            if (primary_dir and not agent_cfg.get("include_all_roots"))
            else roots[:4]
        )
        for r in add_dirs:
            cmd += ["--add-dir", r]
        return cmd, cwd, timeout_s
    if cli == "claude":
        if is_review:
            cmode = _normalize_claude_mode(agent_cfg.get("mode"))
            mcp_tool = "mcp__workbench-review" if agent == "reviewer" else "mcp__workbench-dev"
            allow = agent_cfg.get("allow") or [mcp_tool, "Bash", "Read", "Glob", "Grep"]
            rc = job.get("review_context") or {}
            model = (agent_cfg.get("force_model") or rc.get("recommended_model")
                     or select_review_model(rc.get("executor_model")) or agent_cfg.get("model"))
            cmd = [exe, "-p", prompt, "--output-format", "text", "--permission-mode", cmode,
                   "--allowedTools", *allow, "--disallowedTools", *_CLAUDE_FILE_TRANSFER_DISALLOW]
            strict_default = True
        elif full_access:
            cmode = "bypassPermissions"
            model = agent_cfg.get("model")
            cmd = [exe, "-p", prompt, "--output-format", "text", "--permission-mode", cmode]
            if agent_cfg.get("allow"):
                cmd += ["--allowedTools", *agent_cfg["allow"]]
            strict_default = False
        else:
            cmode = _normalize_claude_mode(agent_cfg.get("mode"))
            # Same scope as agy: headless -p cannot ask, so unlisted tools are denied. Edits stay inside cwd + the
            # authorized roots (--add-dir); commands and the workbench-dev MCP are pre-allowed.
            allow = agent_cfg.get("allow") or ["mcp__workbench-dev", "Bash", "Read", "Edit", "Write", "Glob", "Grep", "Skill"]
            model = agent_cfg.get("model")
            cmd = [exe, "-p", prompt, "--output-format", "text", "--permission-mode", cmode, "--allowedTools", *allow]
            strict_default = True
        session_args, cwd = _claude_session(
            job.get("task_id"), cwd, force_fresh=_should_start_fresh_session(job)
        )
        cmd += session_args
        add_claude_dirs = list(dict.fromkeys([*([cwd] if cwd_override else []), *roots[:4]]))[:5]
        for r in add_claude_dirs:
            cmd += ["--add-dir", r]
        if model:
            cmd += ["--model", model]
        if agent_cfg.get("strict_mcp", strict_default):
            mcp_cfg = _claude_mcp_config()
            if mcp_cfg:
                cmd += ["--mcp-config", mcp_cfg, "--strict-mcp-config"]
        return _wrap_windows_cmd(cmd), cwd, timeout_s
    if cli == "codex":
        if is_review:
            cmd = [exe, "exec", "-C", cwd, prompt]
        elif full_access:
            cmd = [exe, "exec", "--dangerously-bypass-approvals-and-sandbox", "-C", cwd, prompt]
        else:
            cmd = [exe, "exec", "--full-auto", "-C", cwd, prompt]
        return _wrap_windows_cmd(cmd), cwd, timeout_s
    raise ValueError(f"unsupported wake runner agent: {agent}")


def build_wrapup_prompt(agent, job, stop_reason, grace_seconds, log_tail=""):
    aid = job.get("assignment_id") or ""
    if job.get("origin") == "workbench.triage" or job.get("triage_context"):
        tc = job.get("triage_context") or {}
        rec_model = tc.get("recommended_model") or "gemini-4-neon-medium"
        return "\n".join([
            f"【收尾通知】轻量批量体检已触发 {stop_reason}，请在 {grace_seconds} 秒内直接调用 submit_triage 输出结论。",
            f"立刻调用 `submit_triage(assignment_id='{aid}', summary='...', recommendations=[...], reviewer_model='{rec_model}')` 结束体检。",
        ])
    if job.get("origin") == "workbench.review" or job.get("review_context"):
        rc = job.get("review_context") or {}
        rec_model = rc.get("recommended_model") or select_review_model(rc.get("executor_model"))
        lines = [
            f"【审核收尾回合 · 仅剩 {grace_seconds}s】",
            f"你的审核回合因 `{stop_reason}` 被暂停（assignment_id=`{aid}`，交付物=`{rc.get('deliverable_title', '')}`）。",
            "严禁再跑测试或命令！请立刻根据目前已核验的证据调用 `submit_review` 提交阶段性结论（未核验项标为 `unknown`），`summary` 与 `issues` 必须用中文大白话说明实际查到的情况与需老板确认的具体点，不要写“触发 soft_timeout / 强制收尾回合”等内部术语：",
            f"`submit_review(assignment_id='{aid}', verdict='conditional'|'failed', summary='...', checks=[...], issues=[...], reviewer_model='{rec_model}')`",
        ]
        if log_tail:
            lines.extend(["", "最近输出摘录：", sanitize_text(log_tail, 600)])
        return "\n".join(lines)
    lines = [
        f"【收尾保存回合 · 仅剩 {grace_seconds}s】",
        f"你的主执行回合因 `{stop_reason}` 被暂停（assignment_id=`{aid}`，task=`{job.get('title') or job.get('task_id')}`）。",
        "严禁再执行新的构建、测试、网络请求或代码修改！请立刻只做两件事：",
        f"1. 调用 `save_checkpoint(assignment_id='{aid}', next_action='...', completed_steps=[...], unverified=[...], blockers=[...])` 保存完整断点；",
        f"2. 调用 `report_progress(checkpoint_id='wrapup-{aid[:12]}', summary='...', why='...', done='...', difficulties='...', blocker='...', next_step='...', assignment_id='{aid}', final=False)` 汇报当前已完成项、卡点与下一棒建议。",
        "完成后直接结束回复。",
    ]
    if log_tail:
        lines.extend(["", "最近输出摘录：", sanitize_text(log_tail, 600)])
    return "\n".join(lines)


def build_wrapup_command(agent, exe, wrapup_prompt, config, job, agent_cfg, cwd, grace_seconds, session_id=None):
    """Build a strictly read-only + workbench-dev MCP command for the short wrap-up grace turn.

    Hardcoded invariant (ADR-0006): wrap-up commands ALWAYS ignore `full_access` and stay read-only.
    """
    roots = [str(Path(r)) for r in (config.get("roots") or []) if Path(r).is_dir()]
    cli = _cli_for(agent, agent_cfg)
    is_triage = (job.get("origin") == "workbench.triage") or bool(job.get("triage_context"))
    is_review = is_triage or (job.get("origin") == "workbench.review") or bool(job.get("review_context")) or (agent == "reviewer")
    full_access = False  # Hardcoded: wrap-up turns must never elevate permissions
    assert not full_access
    if cli == "agy":
        sd = state_dir()
        settings_file = sd / (
            f"agy-review-{agent}-wrapup-settings.json" if is_review else "agy-wrapup-settings.json"
        )
        read_roots = list(dict.fromkeys([*roots, *([str(cwd)] if cwd else [])]))
        scoped_read = [
            f"read_file({p})"
            for r in read_roots
            for p in dict.fromkeys((r, Path(r).as_posix()))
        ]
        sd_reads = [f"read_file({p})" for p in dict.fromkeys((str(sd), sd.as_posix()))]
        if is_review and agent == "reviewer":
            allow = ["mcp(workbench-review/*)", *scoped_read, *sd_reads]
            deny = [
                "mcp(workbench-dev/*)", "write_file(*)",
                "read_file(*.dpapi)", "write_file(*.dpapi)", *_AGY_FILE_TRANSFER_DENY,
            ]
        else:
            allow = ["mcp(workbench-dev/*)", "mcp(*)", *scoped_read, *sd_reads]
            deny = [
                "mcp(workbench-review/*)", "write_file(*)",
                "read_file(*.dpapi)", "write_file(*.dpapi)", *_AGY_FILE_TRANSFER_DENY,
            ]
        payload = json.dumps(
            {"enableTerminalSandbox": False, "permissions": {"allow": allow, "deny": deny}},
            ensure_ascii=False,
            indent=2,
        )
        aid_raw = str(job.get("assignment_id") or "").strip()
        role_tag = f"review-{agent}-wrapup" if is_review else "wrapup"
        eff_wrap_settings = _write_agy_settings(sd, settings_file, payload, aid_raw, role_tag)
        cmd = [
            exe, "-p", wrapup_prompt, "--output-format", "text",
            "--print-timeout", f"{grace_seconds + 30}s", "--settings", str(eff_wrap_settings),
        ]
        if session_id:
            cmd += ["--resume", str(session_id)]
        if is_review:
            if is_triage:
                tc = job.get("triage_context") or {}
                model = agent_cfg.get("triage_model") or tc.get("recommended_model") or "gemini-4-neon-medium"
            else:
                rc = job.get("review_context") or {}
                model = (agent_cfg.get("force_model") or rc.get("recommended_model")
                         or select_review_model(rc.get("executor_model")) or agent_cfg.get("model"))
        else:
            model = agent_cfg.get("model")
        if model:
            cmd += ["--model", model]
        if cwd and Path(cwd).is_dir():
            cmd += ["--add-dir", cwd]
        return cmd, cwd
    if cli == "claude":
        mcp_tool = "mcp__workbench-review" if (is_review and agent == "reviewer") else "mcp__workbench-dev"
        allow = [mcp_tool, "Read", "Glob", "Grep"]
        cmd = [exe, "-p", wrapup_prompt, "--output-format", "text",
               "--permission-mode", "acceptEdits", "--allowedTools", *allow,
               "--disallowedTools", *_CLAUDE_FILE_TRANSFER_DISALLOW]
        session_args, resume_cwd = _claude_session(job.get("task_id"), cwd)
        cmd += session_args
        model = agent_cfg.get("model")
        if model:
            cmd += ["--model", model]
        if agent_cfg.get("strict_mcp", True):
            mcp_cfg = _claude_mcp_config()
            if mcp_cfg:
                cmd += ["--mcp-config", mcp_cfg, "--strict-mcp-config"]
        return _wrap_windows_cmd(cmd), resume_cwd
    if cli == "codex":
        return _wrap_windows_cmd([exe, "exec", "-C", cwd, wrapup_prompt]), cwd
    raise ValueError(f"unsupported wake runner agent: {agent}")


def _signal_posix_group_if_isolated(pid: int, sig: int) -> bool:
    """Signal process group only when child runs in its own PGID (never self-kill caller)."""
    if os.name == "nt" or not (hasattr(os, "killpg") and hasattr(os, "getpgid")):
        return False
    try:
        pgid = os.getpgid(pid)
        if pgid == os.getpgrp():
            return False
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _terminate_process(proc):
    if proc is None or proc.poll() is not None:
        return
    if not _signal_posix_group_if_isolated(proc.pid, signal.SIGTERM):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        _signal_posix_group_if_isolated(proc.pid, sigkill)
    try:
        proc.kill()
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _transcript_matches_assignment(tr_path, assignment_id):
    """Return True if the transcript's opening prompt belongs to `assignment_id`."""
    if not assignment_id:
        return True
    try:
        with open(tr_path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(65536)
        return str(assignment_id) in head
    except OSError:
        return False


def _discover_agy_session(started_epoch, assignment_id=None):
    """Locate the headless agy conversation created after `started_epoch` for `assignment_id`."""
    brain_root = Path.home() / ".gemini" / "antigravity-cli" / "brain"
    if not brain_root.is_dir():
        return None, None
    cutoff = started_epoch - 5.0
    candidates = []
    try:
        for entry in brain_root.iterdir():
            if not entry.is_dir():
                continue
            tr = entry / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                has_tr = tr.is_file()
                st = tr.stat() if has_tr else entry.stat()
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                candidates.append((st.st_mtime, entry.name, tr if has_tr else None))
    except OSError:
        return None, None
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, sid, tr in candidates:
        if assignment_id:
            if tr is not None and _transcript_matches_assignment(tr, assignment_id):
                return sid, tr
        else:
            return sid, tr
    return None, None


def _read_jsonl_tail_records(target: Path, limit: int = 120):
    try:
        tr_size = target.stat().st_size
        raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, []
    records = []
    for ln in raw_lines[-limit:]:
        if not ln.startswith("{"):
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return tr_size, records


def _summarize_action_streak(
    target, tr_size, step_count, focus, fingerprints, display_actions, summaries
):
    repeat_count = 0
    last_action = ""
    if fingerprints:
        last_action = display_actions[-1][:180]
        streak = 1
        for prev_fp in reversed(fingerprints[:-1]):
            if prev_fp == fingerprints[-1]:
                streak += 1
            else:
                break
        repeat_count = streak if streak >= 2 else 0
    return {
        "transcript_path": str(target),
        "transcript_size": tr_size,
        "step_count": max(step_count, len(summaries)),
        "focus": focus,
        "last_action": last_action,
        "recent_steps": " -> ".join(summaries[-6:])[:360] if summaries else "",
        "repeat_count": repeat_count,
    }


def _collect_claude_blocks(records):
    step_count = 0
    fingerprints, display_actions, summaries = [], [], []
    focus = ""
    for rec in records:
        if rec.get("isSidechain"):
            continue
        step_count += 1
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name"):
                name = str(b["name"])
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if name == "TodoWrite":
                    for td in (inp.get("todos") or []):
                        if (
                            isinstance(td, dict)
                            and td.get("status") == "in_progress"
                            and td.get("content")
                        ):
                            focus = sanitize_text(str(td["content"]), 160)
                raw_args = json.dumps(inp, sort_keys=True, ensure_ascii=False)
                fingerprints.append(f"{name}:{digest(raw_args)}")
                display_actions.append(f"{name}:{sanitize_text(raw_args, 120)}")
                summaries.append(name)
            elif b.get("type") == "text" and b.get("text") and not focus:
                first = next((x.strip() for x in str(b["text"]).splitlines() if x.strip()), "")
                if first:
                    focus = sanitize_text(first, 140)
    return step_count, focus, fingerprints, display_actions, summaries


def _parse_claude_live_progress(started_epoch, *, log_path=None, session_id=None, home=None):
    """Extract live tool steps, focus, repeat streaks, and transcript size for Claude Code runs."""
    base_home = Path(home) if home is not None else Path.home()
    cutoff = started_epoch - 5.0
    candidates = []
    proj_root = base_home / ".claude" / "projects"
    if proj_root.is_dir():
        pattern = f"*/{session_id}.jsonl" if session_id else "*/*.jsonl"
        for path in proj_root.glob(pattern):
            try:
                st = path.stat()
                if session_id or st.st_mtime >= cutoff:
                    candidates.append((st.st_mtime, path))
            except OSError:
                continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    target = candidates[0][1] if candidates else None
    if target is None and log_path and Path(log_path).is_file():
        target = Path(log_path)
    if target is None or not target.is_file():
        return {}
    tr_size, records = _read_jsonl_tail_records(target)
    if tr_size is None:
        return {}
    step_count, focus, fps, actions, summaries = _collect_claude_blocks(records)
    return _summarize_action_streak(target, tr_size, step_count, focus, fps, actions, summaries)


def _codex_rollout_meta_match(path, *, cwd=None, assignment_id=None):
    """Return ('match' | 'mismatch' | 'unknown') by inspecting a Codex rollout header."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            head = fh.read(8192)
    except OSError:
        return "unknown"
    if assignment_id and str(assignment_id) in head:
        return "match"
    found_cwd = ""
    for ln in head.splitlines()[:8]:
        if not ln.startswith("{"):
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
        cand_cwd = payload.get("cwd") or rec.get("cwd")
        if isinstance(cand_cwd, str) and cand_cwd.strip():
            found_cwd = cand_cwd.strip()
            break
    if not cwd:
        return "unknown"
    norm_want = os.path.normcase(os.path.normpath(str(cwd).strip()))
    if found_cwd:
        norm_got = os.path.normcase(os.path.normpath(found_cwd))
        return "match" if norm_got == norm_want else "mismatch"
    return "unknown"


def _collect_codex_events(records):
    step_count = 0
    fingerprints, display_actions, summaries = [], [], []
    focus = ""
    for rec in records:
        step_count += 1
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
        item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
        itype = str(item.get("type") or payload.get("type") or "")
        if itype == "CommandExecution":
            cmd_txt = str(item.get("command") or "")
            fingerprints.append(f"cmd:{digest(cmd_txt)}")
            display_actions.append(f"Command:{sanitize_text(cmd_txt, 120)}")
            summaries.append("Command")
        elif itype == "FileChange":
            changes = item.get("changes") or []
            pstr = ",".join(
                str(c.get("path") if isinstance(c, dict) else c) for c in changes[:4]
            )
            fingerprints.append(f"edit:{digest(pstr)}")
            display_actions.append(f"FileChange:{sanitize_text(pstr, 120)}")
            summaries.append("FileChange")
        elif itype == "AgentMessage":
            parts = item.get("content") or []
            txt = " ".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")
            )
            if txt:
                focus = sanitize_text(txt.splitlines()[0], 140)
        elif payload.get("type") == "function_call" and payload.get("name"):
            fname = str(payload["name"])
            fargs = str(payload.get("arguments") or "")
            fingerprints.append(f"{fname}:{digest(fargs)}")
            display_actions.append(f"{fname}:{sanitize_text(fargs, 120)}")
            summaries.append(fname)
    return step_count, focus, fingerprints, display_actions, summaries


def _select_codex_rollout(candidates, *, cwd=None, assignment_id=None, log_path=None):
    target = None
    if cwd or assignment_id:
        fallback_unknown = None
        for _, cand in candidates:
            verdict = _codex_rollout_meta_match(cand, cwd=cwd, assignment_id=assignment_id)
            if verdict == "match":
                target = cand
                break
            if verdict == "unknown" and fallback_unknown is None:
                fallback_unknown = cand
        target = target or fallback_unknown
    elif candidates:
        target = candidates[0][1]
    if target is None and log_path and Path(log_path).is_file():
        return Path(log_path)
    return target if (target is not None and target.is_file()) else None


def _parse_codex_live_progress(
    started_epoch, *, log_path=None, cwd=None, assignment_id=None, home=None
):
    """Extract live tool steps, focus, repeat streaks, and rollout size for Codex runs."""
    base_home = Path(home) if home is not None else Path.home()
    cutoff = started_epoch - 5.0
    candidates = []
    sess_root = base_home / ".codex" / "sessions"
    if sess_root.is_dir():
        for path in sess_root.glob("*/*/*/rollout-*.jsonl"):
            try:
                st = path.stat()
                if st.st_mtime >= cutoff:
                    candidates.append((st.st_mtime, path))
            except OSError:
                continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    target = _select_codex_rollout(
        candidates, cwd=cwd, assignment_id=assignment_id, log_path=log_path
    )
    if target is None:
        return {}
    tr_size, records = _read_jsonl_tail_records(target)
    if tr_size is None:
        return {}
    step_count, focus, fps, actions, summaries = _collect_codex_events(records)
    return _summarize_action_streak(target, tr_size, step_count, focus, fps, actions, summaries)


def _inspect_run_progress(
    agent, log_path, started_epoch, prev_state, *, cwd=None, proc_pid=None, home=None
):
    """Read local log/transcript, child process tree, and Git status for Run telemetry."""
    now_mono = time.monotonic()
    state = dict(prev_state or {})
    last_log_size = int(state.get("log_size") or 0)
    last_steps = int(state.get("step_count") or 0)
    last_tr_size = int(state.get("transcript_size") or 0)
    last_progress_mono = float(state.get("last_progress_mono") or now_mono)
    last_activity_at = state.get("last_activity_at")
    assignment_id = state.get("assignment_id")
    session_id = state.get("session_id")
    transcript_path = state.get("transcript_path")

    log_size = 0
    try:
        if log_path and Path(log_path).is_file():
            log_size = Path(log_path).stat().st_size
    except OSError:
        log_size = last_log_size

    step_count = last_steps
    tr_size = last_tr_size
    focus = str(state.get("focus") or "")
    last_action = str(state.get("last_action") or "")
    recent_steps = str(state.get("recent_steps") or "")
    repeat_count = int(state.get("repeat_count") or 0)
    subproc_active = False

    cli = str(state.get("cli") or ("agy" if agent == "reviewer" else agent))
    if cli == "agy":
        if not transcript_path:
            sid, tr = _discover_agy_session(started_epoch, assignment_id=assignment_id)
            if sid:
                session_id = sid
            if tr:
                transcript_path = str(tr)
        if transcript_path and Path(transcript_path).is_file():
            try:
                tr_file = Path(transcript_path)
                tr_size = tr_file.stat().st_size
                raw_lines = tr_file.read_text(encoding="utf-8", errors="replace").splitlines()
                step_count = len(raw_lines)
                fingerprints = []
                display_actions = []
                summaries = []
                for ln in raw_lines[-12:]:
                    try:
                        rec = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    tcs = rec.get("tool_calls") or []
                    for tc in tcs:
                        name = str(tc.get("name") or "")
                        args = tc.get("args") or {}
                        if name == "update_focus" and isinstance(args, dict) and args.get("focus"):
                            focus = sanitize_text(str(args["focus"]).strip('"'), 160)
                        elif name:
                            raw_args = json.dumps(args, sort_keys=True, ensure_ascii=False)
                            fingerprints.append(f"{name}:{digest(raw_args)}")
                            arg_sig = sanitize_text(raw_args, 120)
                            display_actions.append(f"{name}:{arg_sig}")
                            summaries.append(name)
                    if rec.get("status") in ("RUNNING", "IN_PROGRESS", "PENDING"):
                        subproc_active = True
                    else:
                        subproc_active = False
                if fingerprints:
                    last_action = display_actions[-1][:180]
                    streak = 1
                    for prev_fp in reversed(fingerprints[:-1]):
                        if prev_fp == fingerprints[-1]:
                            streak += 1
                        else:
                            break
                    repeat_count = streak if streak >= 2 else 0
                if summaries:
                    recent_steps = " -> ".join(summaries[-6:])[:360]
            except OSError:
                pass
    elif cli == "claude":
        parsed = _parse_claude_live_progress(
            started_epoch, log_path=log_path, session_id=session_id, home=home
        )
        if parsed:
            transcript_path = parsed.get("transcript_path") or transcript_path
            tr_size = int(parsed.get("transcript_size") or tr_size)
            step_count = max(step_count, int(parsed.get("step_count") or 0))
            if parsed.get("focus"):
                focus = parsed["focus"]
            if parsed.get("last_action"):
                last_action = parsed["last_action"]
            if parsed.get("recent_steps"):
                recent_steps = parsed["recent_steps"]
            repeat_count = int(parsed.get("repeat_count") or 0)
    elif cli == "codex":
        parsed = _parse_codex_live_progress(
            started_epoch, log_path=log_path, cwd=cwd, assignment_id=assignment_id, home=home
        )
        if parsed:
            transcript_path = parsed.get("transcript_path") or transcript_path
            tr_size = int(parsed.get("transcript_size") or tr_size)
            step_count = max(step_count, int(parsed.get("step_count") or 0))
            if parsed.get("focus"):
                focus = parsed["focus"]
            if parsed.get("last_action"):
                last_action = parsed["last_action"]
            if parsed.get("recent_steps"):
                recent_steps = parsed["recent_steps"]
            repeat_count = int(parsed.get("repeat_count") or 0)

    # Real OS process & child tree probe
    pid_alive = True
    child_pid = proc_pid if isinstance(proc_pid, int) and proc_pid > 0 else None
    child_cmdline = ""
    if isinstance(proc_pid, int) and proc_pid > 0:
        pid_alive = _is_pid_alive(proc_pid)
        if pid_alive:
            os_subproc, active_cpid, active_cmd = _probe_child_tree(proc_pid)
            if os_subproc:
                subproc_active = True
            if active_cpid:
                child_pid = active_cpid
            if active_cmd:
                child_cmdline = active_cmd

    # Throttled Git working tree truth snapshot (every >= 15s)
    git_snap = dict(state.get("git_snap") or {})
    last_git_mono = float(state.get("last_git_mono") or 0.0)
    if cwd and (not last_git_mono or (now_mono - last_git_mono) >= 15.0):
        fresh_git = _git_live_snapshot(cwd, base_sha=str(state.get("base_sha") or ""))
        if fresh_git:
            git_snap = fresh_git
        last_git_mono = now_mono

    last_ctx_tokens = int(state.get("context_tokens") or 0)
    usage = _extract_cli_context_usage(
        cli,
        started_epoch,
        log_path=log_path,
        session_id=session_id,
        home=home,
        transcript_path=transcript_path,
        cwd=cwd,
        assignment_id=assignment_id,
    )
    ctx_tokens = int(usage.get("context_tokens") or last_ctx_tokens)

    live_tail = _read_live_tail(log_path)

    prev_git_sig = state.get("git_sig") or ""
    cur_git_sig = (
        f"{git_snap.get('head_sha', '')}|{git_snap.get('dirty_count', 0)}"
        f"|{git_snap.get('diff_summary', '')}"
    )
    progressed = (
        log_size > last_log_size
        or step_count > last_steps
        or tr_size > last_tr_size
        or ctx_tokens > last_ctx_tokens
        or (bool(prev_git_sig) and cur_git_sig != prev_git_sig)
    )
    if progressed:
        last_progress_mono = now_mono
        last_activity_at = _utc_now()

    has_real_activity = bool(
        state.get("has_real_activity")
        or log_size > 0
        or step_count > 0
        or tr_size > 0
        or ctx_tokens > 0
        or subproc_active
    )

    idle_s = max(0, int(now_mono - last_progress_mono))
    elapsed_s = max(0, int(time.time() - started_epoch))
    new_state = {
        "assignment_id": assignment_id,
        "cli": cli,
        "log_size": log_size,
        "step_count": step_count,
        "transcript_size": tr_size,
        "context_tokens": ctx_tokens,
        "has_real_activity": has_real_activity,
        "last_progress_mono": last_progress_mono,
        "last_activity_at": last_activity_at,
        "session_id": session_id,
        "transcript_path": transcript_path,
        "focus": focus,
        "last_action": last_action,
        "recent_steps": recent_steps,
        "repeat_count": repeat_count,
        "git_snap": git_snap,
        "git_sig": cur_git_sig,
        "last_git_mono": last_git_mono,
        "base_sha": state.get("base_sha") or "",
    }
    telemetry = {
        "worker_pid": os.getpid(),
        "pid_alive": pid_alive,
        "elapsed_seconds": elapsed_s,
        "step_count": step_count,
        "idle_seconds": idle_s,
        "repeat_count": repeat_count,
        "subproc_active": subproc_active,
        "has_real_activity": has_real_activity,
        "focus": focus,
        "last_action": last_action,
        "recent_steps": recent_steps,
        **({"child_pid": child_pid} if child_pid else {}),
        **({"child_cmdline": child_cmdline} if child_cmdline else {}),
        **({"live_tail": live_tail} if live_tail else {}),
        **({"last_activity_at": last_activity_at} if last_activity_at else {}),
        **git_snap,
        **usage,
    }
    return telemetry, new_state, session_id


def _run_monitored_process(
    cmd,
    cwd,
    env,
    log_path,
    *,
    agent,
    assignment_id,
    task_id,
    config,
    call,
    soft_timeout_s,
    grace_seconds,
    poll_interval_s=30.0,
    loop_repeat_threshold=5,
    queue_timeout_s=0,
    idle_timeout_s=900,
    total_timeout_s=None,
    phase="main",
    progress_inspector=None,
    base_sha="",
):
    """Run an agent CLI process with live Popen polling, telemetry heartbeats, loop/idle watchdog, and control pull."""
    # Backwards-compatibility shim: if a legacy unit test mocks subprocess.run directly, honor it.
    if getattr(subprocess.run, "__module__", "") != "subprocess":
        try:
            proc = subprocess.run(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=soft_timeout_s + 30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = ((proc.stdout or "") + ("\n[stderr]\n" + proc.stderr if proc.stderr else "")).strip()
            log_path.write_text(out, encoding="utf-8", errors="replace")
            return {
                "exit_code": proc.returncode,
                "output_text": out,
                "stop_reason": None,
                "allow_wrap_up": False,
                "session_id": None,
            }
        except subprocess.TimeoutExpired as exc:
            out = f"Wake Runner timed out after {soft_timeout_s}s\n" + str(exc.stdout or "")
            log_path.write_text(out, encoding="utf-8", errors="replace")
            return {
                "exit_code": 124,
                "output_text": out,
                "stop_reason": "soft_timeout",
                "allow_wrap_up": (phase == "main" and grace_seconds > 0),
                "session_id": None,
            }
        except OSError as exc:
            out = f"Failed to launch {agent}: {exc}"
            log_path.write_text(out, encoding="utf-8", errors="replace")
            return {
                "exit_code": 127,
                "output_text": out,
                "stop_reason": "launch_error",
                "allow_wrap_up": False,
                "session_id": None,
            }

    started_epoch = time.time()
    started_mono = time.monotonic()
    inspector = progress_inspector or _inspect_run_progress
    watch_state = {
        "assignment_id": assignment_id,
        "cli": _cli_for(agent, ((config or {}).get("wake_runner", {}).get("agents") or {}).get(agent)),
        "last_progress_mono": started_mono,
        "log_size": 0,
        "step_count": 0,
        "transcript_size": 0,
        "base_sha": str(base_sha or ""),
    }
    if watch_state["cli"] == "claude" and isinstance(cmd, (list, tuple)):
        for flag in ("--session-id", "--resume"):
            if flag in cmd:
                idx = cmd.index(flag)
                if idx + 1 < len(cmd):
                    watch_state["session_id"] = str(cmd[idx + 1])
                    break
    stop_reason = None
    allow_wrap_up = False
    session_id = watch_state.get("session_id")
    exit_code = -1

    log_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if phase == "wrap_up" and log_path.exists() else "wb"
    try:
        with open(log_path, mode) as log_fp:
            if phase == "wrap_up":
                log_fp.write(b"\n--- [wake_runner] entering wrap_up grace turn ---\n")
                log_fp.flush()
            popen_kw = {
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": log_fp,
                "stderr": subprocess.STDOUT,
                "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
            }
            if os.name != "nt":
                popen_kw["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kw)
            try:
                with database(state_dir() / "outbox.sqlite") as _pid_db:
                    ensure_tables(_pid_db)
                    _pid_db.execute(
                        "UPDATE wake_runs SET worker_pid=?, child_pid=? WHERE assignment_id=?",
                        (os.getpid(), int(proc.pid), assignment_id),
                    )
                    _pid_db.commit()
            except (sqlite3.Error, OSError):
                pass
            step_sleep = max(0.05, float(poll_interval_s))
            while True:
                rc = proc.poll()
                if rc is not None:
                    exit_code = rc
                    break

                elapsed = time.monotonic() - started_mono
                if inspector is _inspect_run_progress:
                    telemetry, watch_state, discovered_sid = _inspect_run_progress(
                        agent, log_path, started_epoch, watch_state, cwd=cwd, proc_pid=proc.pid,
                    )
                else:
                    telemetry, watch_state, discovered_sid = inspector(
                        agent, log_path, started_epoch, watch_state
                    )
                if discovered_sid:
                    session_id = discovered_sid
                telemetry["phase"] = phase
                telemetry["grace_seconds"] = grace_seconds
                if queue_timeout_s > 0:
                    telemetry["queue_timeout_s"] = int(queue_timeout_s)
                if idle_timeout_s > 0:
                    telemetry["idle_timeout_s"] = int(idle_timeout_s)
                if total_timeout_s is not None:
                    telemetry["total_timeout_s"] = int(total_timeout_s)

                # Send busy heartbeat with live telemetry and pull server control directives
                control = {"action": "continue"}
                try:
                    remaining = max(60, int(soft_timeout_s - elapsed))
                    renew_s = None if int(telemetry.get("repeat_count") or 0) >= loop_repeat_threshold else (remaining + grace_seconds + 300)
                    _, resps = send_heartbeats(
                        config,
                        call=call,
                        agent_filter=agent,
                        status_override="busy",
                        active_assignment_id=assignment_id,
                        active_task_id=task_id,
                        run_telemetry=telemetry,
                        renew_lease_seconds=renew_s,
                        return_responses=True,
                    )
                    hb_resp = resps.get(agent) or {}
                    if isinstance(hb_resp.get("control"), dict):
                        control = hb_resp["control"]
                except Exception:
                    pass

                ctrl_action = str(control.get("action") or "continue").lower()
                ctrl_reason = str(control.get("reason") or "")
                if ctrl_action == "kill":
                    try:
                        send_heartbeats(
                            config, call=call, agent_filter=agent, status_override="busy",
                            active_assignment_id=assignment_id, active_task_id=task_id,
                            ack_control_assignment_id=assignment_id,
                        )
                    except Exception:
                        pass
                    _terminate_process(proc)
                    exit_code = 137
                    stop_reason = f"coordinator_kill:{ctrl_reason or 'aborted'}"
                    allow_wrap_up = False
                    break

                if ctrl_action == "wrap_up" and phase == "main":
                    try:
                        send_heartbeats(
                            config, call=call, agent_filter=agent, status_override="busy",
                            active_assignment_id=assignment_id, active_task_id=task_id,
                            ack_control_assignment_id=assignment_id,
                        )
                    except Exception:
                        pass
                    _terminate_process(proc)
                    exit_code = 124
                    stop_reason = f"coordinator_wrap_up:{ctrl_reason or 'requested'}"
                    allow_wrap_up = grace_seconds > 0
                    break

                # Level-1 local watchdog (main phase only): three-stage timeout (queue -> idle -> total)
                if phase == "main":
                    rep_n = int(telemetry.get("repeat_count") or 0)
                    idle_s = int(telemetry.get("idle_seconds") or 0)
                    has_activity = telemetry.get("has_real_activity", True)
                    eff_idle_limit = idle_timeout_s * 2 if telemetry.get("subproc_active") else idle_timeout_s
                    if loop_repeat_threshold > 0 and rep_n >= loop_repeat_threshold:
                        _terminate_process(proc)
                        exit_code = 124
                        stop_reason = f"local_loop_detected:repeat={rep_n}"
                        allow_wrap_up = grace_seconds > 0
                        break
                    if queue_timeout_s > 0 and not has_activity and elapsed >= queue_timeout_s:
                        _terminate_process(proc)
                        exit_code = 124
                        stop_reason = f"local_queue_timeout:{int(elapsed)}s"
                        allow_wrap_up = grace_seconds > 0
                        break
                    if idle_timeout_s > 0 and (has_activity or queue_timeout_s <= 0) and idle_s >= eff_idle_limit:
                        _terminate_process(proc)
                        exit_code = 124
                        stop_reason = f"local_idle_timeout:{idle_s}s"
                        allow_wrap_up = grace_seconds > 0
                        break

                if elapsed >= soft_timeout_s:
                    _terminate_process(proc)
                    exit_code = 124
                    stop_reason = "soft_timeout" if phase == "main" else "wrap_up_timeout"
                    allow_wrap_up = (phase == "main" and grace_seconds > 0)
                    break

                time.sleep(min(step_sleep, max(0.05, soft_timeout_s - elapsed)))
    except OSError as exc:
        err_msg = f"Failed to launch {agent}: {exc}"
        log_path.write_text(err_msg, encoding="utf-8", errors="replace")
        return {
            "exit_code": 127,
            "output_text": err_msg,
            "stop_reason": "launch_error",
            "allow_wrap_up": False,
            "session_id": session_id,
        }

    try:
        output_text = log_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        output_text = ""
    if (
        phase == "main"
        and not stop_reason
        and exit_code != 0
        and grace_seconds > 0
        and ("print_timeout" in output_text or "print timeout" in output_text.lower())
    ):
        stop_reason = "soft_timeout"
        allow_wrap_up = True
    return {
        "exit_code": exit_code,
        "output_text": output_text,
        "stop_reason": stop_reason,
        "allow_wrap_up": allow_wrap_up,
        "session_id": session_id,
    }


def is_runner_enabled(config, agent):
    wr = config.get("wake_runner") or {}
    if not wr.get("enabled"):
        return False
    acfg = (wr.get("agents") or {}).get(agent)
    if acfg is None:
        return False
    return bool(acfg.get("enabled", True))


def max_concurrent_runs(config, agent):
    """Return configured max concurrent Runs for one agent (default 1, clamped 1..8)."""
    wr = config.get("wake_runner") or {}
    acfg = (wr.get("agents") or {}).get(agent) or {}
    raw = acfg.get("max_concurrent")
    if raw is None:
        raw = wr.get("max_concurrent")
    if raw is None:
        return 1
    try:
        return max(1, min(8, int(raw)))
    except (TypeError, ValueError):
        return 1


def _slot_lock_paths(agent, limit=1):
    base = state_dir()
    n = max(1, int(limit or 1))
    return [base / (f"runner-{agent}.lock" if i == 0 else f"runner-{agent}-slot-{i}.lock") for i in range(n)]


def _acquire_slot_lock(agent, limit=1):
    for p in _slot_lock_paths(agent, limit):
        lock = _acquire_lock(p)
        if lock is not None:
            return lock
    return None


def _count_free_slots(agent, limit=1):
    free = 0
    for p in _slot_lock_paths(agent, limit):
        lock = _acquire_lock(p)
        if lock is not None:
            _release_lock(lock)
            free += 1
    return free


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


def _host_label(config):
    import socket
    return str((config or {}).get("label") or socket.gethostname()).strip()


def _prepare_task_worktree(config, agent, job, agent_cfg, call, *, is_review_run=False):
    """Pre-run hook: ensure `1 Task = 1 Branch = 1 Worktree` (or bind read-only review wt)."""
    wr_cfg = (config or {}).get("wake_runner") or {}
    if not wr_cfg.get("worktree_enabled", True):
        return None
    if job.get("origin") == "workbench.triage" or job.get("triage_context"):
        return None
    try:
        import worktree
    except ImportError:
        return None

    roots = [str(Path(r)) for r in ((config or {}).get("roots") or []) if Path(r).is_dir()]
    job_wt = job.get("worktree") if isinstance(job.get("worktree"), dict) else {}

    if is_review_run:
        # Read-only reviewer: if the task's worktree exists in authorized roots, bind cwd to it.
        wt_p = str(job_wt.get("worktree_path") or "").strip()
        if wt_p and Path(wt_p).is_dir() and worktree.is_real_git_repo(wt_p):
            wt_resolved = Path(wt_p).resolve()
            if not roots or any(worktree._is_within(wt_resolved, r) for r in roots):
                return {
                    "is_review_wt": True,
                    "repo_key": str(job_wt.get("repo_key") or ""),
                    "branch_name": str(job_wt.get("branch_name") or ""),
                    "worktree_path": str(wt_resolved),
                    "base_sha": str(job_wt.get("base_sha") or ""),
                    "head_sha": str(job_wt.get("head_sha") or ""),
                }
        return None

    matched_repo = _match_repo_from_job(job, roots) if roots else None
    if not matched_repo or not worktree.is_real_git_repo(matched_repo):
        return None

    host_id = _host_label(config)
    same_host = (
        str(job_wt.get("host_id") or "").strip().lower() == host_id.lower()
        if job_wt else False
    )
    expected_head = (
        str(job_wt.get("head_sha") or "")
        if same_host
        else str(job_wt.get("remote_pushed_sha") or "")
    )
    remote_sha = str(job_wt.get("remote_pushed_sha") or "")
    base_ref = str(job_wt.get("base_ref") or wr_cfg.get("worktree_base_ref") or "")
    wt_root = (
        agent_cfg.get("worktree_root")
        or wr_cfg.get("worktree_root")
        or config.get("worktree_root")
    )
    link_hooks = agent_cfg.get("worktree_link_hooks") or wr_cfg.get("worktree_link_hooks") or []

    wt_info = worktree.ensure_worktree(
        matched_repo,
        job["task_id"],
        base_ref=base_ref,
        expected_head_sha=expected_head,
        remote_pushed_sha=remote_sha,
        worktree_root=wt_root,
        roots=roots,
        link_hooks=link_hooks,
    )
    wt_info["host_id"] = host_id
    wt_info["is_review_wt"] = False
    try:
        call(config, agent, "worktree_sync", {
            "task_id": job["task_id"],
            "host_id": host_id,
            "repo_key": wt_info["repo_key"],
            "branch_name": wt_info["branch_name"],
            "worktree_path": wt_info["worktree_path"],
            "base_ref": wt_info["base_ref"],
            "base_sha": wt_info["base_sha"],
            "head_sha": wt_info["head_sha"],
            "dirty_count": 0,
            "state": "active",
        })
    except (TransportError, ValueError):
        pass
    return wt_info


def _finalize_task_worktree(config, agent, job, wt_info, final_status, call):
    """Post-run hook: capture git evidence and sync worktree state back to WorkBench SQL."""
    if not wt_info or wt_info.get("is_review_wt"):
        return None
    try:
        import worktree
    except ImportError:
        return None
    wt_path = wt_info.get("worktree_path") or ""
    if not wt_path or not worktree.is_real_git_repo(wt_path):
        return None
    wr_cfg = (config or {}).get("wake_runner") or {}
    auto_push = bool(wr_cfg.get("worktree_auto_push", False))
    try:
        snap = worktree.snapshot_evidence(
            wt_path,
            base_sha=str(wt_info.get("base_sha") or ""),
            repo_key=str(wt_info.get("repo_key") or ""),
            push_remote=(auto_push and final_status == "completed"),
        )
    except (worktree.WorktreeError, OSError, ValueError):
        return None
    next_state = (
        "awaiting_review" if (final_status == "completed" and snap.get("clean")) else "active"
    )
    try:
        call(config, agent, "worktree_sync", {
            "task_id": job["task_id"],
            "host_id": wt_info.get("host_id") or _host_label(config),
            "repo_key": snap.get("repo_key") or wt_info.get("repo_key") or "",
            "branch_name": snap.get("branch_name") or wt_info.get("branch_name") or "",
            "worktree_path": snap.get("worktree_path") or wt_path,
            "base_ref": wt_info.get("base_ref") or "",
            "base_sha": wt_info.get("base_sha") or "",
            "head_sha": snap.get("head_sha") or "",
            "remote_pushed_sha": snap.get("remote_pushed_sha") or "",
            "dirty_count": int(snap.get("dirty_count") or 0),
            "diff_summary": snap.get("diff_summary") or "",
            "diff_stat": snap.get("diff_stat") or {},
            "state": next_state,
        })
    except (TransportError, ValueError):
        pass
    return snap


def execute_assignment(agent, assignment_id, call=http_call):
    config = settings()
    if not is_runner_enabled(config, agent):
        return {"status": "disabled"}
    standing = set((config.get("assignments") or {}).values())
    if assignment_id in standing:
        return {"status": "skipped_standing"}
    slot_limit = max_concurrent_runs(config, agent)
    lock = _acquire_slot_lock(agent, slot_limit)
    if lock is None:
        return {"status": "busy"}
    try:
        with database(state_dir() / "outbox.sqlite") as db:
            ensure_tables(db)
            existing = db.execute("SELECT status FROM wake_runs WHERE assignment_id=?", (assignment_id,)).fetchone()
            if existing and existing["status"] in ("running", "completed", "wrapped_up", "reported_fallback"):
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
                err_summary = f"未找到可执行文件：{agent}"
                started = _utc_now()
                try:
                    call(config, agent, "claim", {
                        "assignment_id": assignment_id,
                        "idempotency_key": "claim-" + assignment_id,
                        "lease_seconds": 300,
                    })
                    call(config, agent, "report", {
                        "assignment_id": assignment_id,
                        "idempotency_key": "wakerun-fail-" + digest(assignment_id)[:24],
                        "text": f"【自动唤醒 Run 启动失败】{agent} · exit=127 · reason=missing_executable\n输出摘要：{err_summary}\n状态：本机缺少执行器程序，请检查配置",
                        "final": False,
                        "failed": True,
                        "exit_code": 127,
                        "stop_reason": "missing_executable",
                        "error_summary": err_summary,
                    })
                except TransportError:
                    pass
                db.execute(
                    "INSERT OR REPLACE INTO wake_runs(assignment_id,agent,task_id,status,started_at,finished_at,exit_code,summary) VALUES(?,?,?,?,?,?,?,?)",
                    (assignment_id, agent, job["task_id"], "reported_fallback", started, _utc_now(), 127, err_summary),
                )
                db.commit()
                return {"status": "missing_executable", "exit_code": 127, "summary": err_summary}

            # Claim the assignment first so no second worker claims it
            # Lease outlives the run's soft budget + wrap-up grace window.
            timeouts = compute_three_stage_timeouts(config, agent_cfg, job)
            soft_s = timeouts["soft_timeout_s"]
            grace_s = timeouts["grace_seconds"]
            total_s = timeouts["total_timeout_s"]
            queue_timeout_s = timeouts["queue_timeout_s"]
            idle_timeout_s = timeouts["idle_timeout_s"]
            call(config, agent, "claim", {"assignment_id": assignment_id, "idempotency_key": "claim-" + assignment_id,
                                          "lease_seconds": total_s + grace_s + 300})
            logs_dir = state_dir() / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / f"wake-{assignment_id}.log"
            started = _utc_now()
            db.execute(
                "INSERT OR REPLACE INTO wake_runs"
                "(assignment_id,agent,task_id,status,started_at,log_path,worker_pid,slot_lock) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    assignment_id, agent, job["task_id"], "running",
                    started, str(log_path), os.getpid(), getattr(lock, "name", None),
                ),
            )
            db.commit()

        is_review_run = (
            (job.get("origin") in ("workbench.review", "workbench.triage"))
            or bool(job.get("review_context"))
            or bool(job.get("triage_context"))
            or (agent == "reviewer")
        )
        wt_info = None
        try:
            import worktree as _wt_mod
            wt_err_types = (_wt_mod.WorktreeError, OSError, ValueError)
        except ImportError:
            wt_err_types = (OSError, ValueError)
        try:
            wt_info = _prepare_task_worktree(
                config, agent, job, agent_cfg, call, is_review_run=is_review_run
            )
        except wt_err_types as wt_exc:
            err_msg = sanitize_text(str(wt_exc), 300)
            host_id = _host_label(config)
            try:
                call(config, agent, "worktree_sync", {
                    "task_id": job["task_id"],
                    "host_id": host_id,
                    "repo_key": str(
                        (job.get("worktree") or {}).get("repo_key")
                        or job.get("project_title")
                        or "repo"
                    ),
                    "branch_name": str(
                        getattr(wt_exc, "branch_name", "") or f"wb/t-{job['task_id']}"
                    ),
                    "worktree_path": str(getattr(wt_exc, "worktree_path", "") or ""),
                    "head_sha": str(getattr(wt_exc, "actual_head_sha", "") or ""),
                    "state": "conflict",
                    "last_error": err_msg,
                })
            except (TransportError, ValueError):
                pass
            try:
                call(config, agent, "report", {
                    "assignment_id": assignment_id,
                    "idempotency_key": "wakerun-wt-conflict-" + digest(assignment_id)[:24],
                    "text": (
                        f"【Worktree 冲突已停机保护】本机 {agent} 检测到任务隔离工作树异常，"
                        f"拒绝盲目覆盖：{err_msg}"
                    ),
                    "final": False,
                    "failed": True,
                    "exit_code": 2,
                    "stop_reason": "worktree_conflict",
                    "error_summary": err_msg,
                })
            except TransportError:
                pass
            with database(state_dir() / "outbox.sqlite") as db:
                ensure_tables(db)
                db.execute(
                    "UPDATE wake_runs SET status='reported_fallback', finished_at=?, "
                    "exit_code=2, summary=? WHERE assignment_id=?",
                    (_utc_now(), err_msg, assignment_id),
                )
                db.commit()
            return {"status": "worktree_conflict", "exit_code": 2, "summary": err_msg}

        eff_job = dict(job)
        if wt_info:
            eff_job["worktree"] = {**(job.get("worktree") or {}), **wt_info}
        prompt = build_prompt(agent, eff_job, config)
        cmd, cwd, _ = build_command(
            agent, exe, prompt, config, eff_job, agent_cfg,
            timeout_override=soft_s,
            cwd_override=(wt_info["worktree_path"] if wt_info else None),
        )
        wt_env = {}
        if wt_info and not wt_info.get("is_review_wt"):
            wt_env = {
                "WORKBENCH_WORKTREE_PATH": str(wt_info["worktree_path"]),
                "WORKBENCH_WORKTREE_BRANCH": str(wt_info["branch_name"]),
                "WORKBENCH_WORKTREE_BASE_SHA": str(wt_info.get("base_sha") or ""),
                "WORKBENCH_REPO_KEY": str(wt_info.get("repo_key") or ""),
            }
        env = _build_child_env(
            agent_cfg,
            assignment_id=assignment_id,
            task_id=job["task_id"],
            is_review=is_review_run,
            extra=wt_env or None,
        )

        # Report busy heartbeat right before starting the Run
        try:
            send_heartbeats(config, call=call, agent_filter=agent, status_override="busy",
                            active_assignment_id=assignment_id, active_task_id=job["task_id"])
        except Exception:
            pass

        wr_cfg = config.get("wake_runner") or {}
        poll_interval_s = float(agent_cfg.get("poll_interval_seconds") or wr_cfg.get("poll_interval_seconds") or 30.0)
        loop_repeat_threshold = int(
            agent_cfg.get("loop_repeat_threshold")
            if agent_cfg.get("loop_repeat_threshold") is not None
            else (wr_cfg.get("loop_repeat_threshold") if wr_cfg.get("loop_repeat_threshold") is not None else 5)
        )

        run_res = _run_monitored_process(
            cmd, cwd, env, log_path,
            agent=agent, assignment_id=assignment_id, task_id=job["task_id"],
            config=config, call=call,
            soft_timeout_s=soft_s, grace_seconds=grace_s,
            poll_interval_s=poll_interval_s,
            loop_repeat_threshold=loop_repeat_threshold,
            queue_timeout_s=queue_timeout_s,
            idle_timeout_s=idle_timeout_s,
            total_timeout_s=total_s,
            phase="main",
            base_sha=str((wt_info or {}).get("base_sha") or ""),
        )
        exit_code = run_res["exit_code"]
        main_output = run_res["output_text"]
        wrap_output = ""
        output_text = main_output
        stop_reason = run_res["stop_reason"]
        allow_wrap_up = bool(run_res["allow_wrap_up"])
        session_id = run_res["session_id"]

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

        # Optional short wrap-up grace turn (read-only + workbench-dev MCP) to save checkpoint cleanly
        wrapped_up_ok = False
        wrap_up_sent_reports = 0
        if still_open and allow_wrap_up and grace_s > 0:
            wrap_prompt = build_wrapup_prompt(agent, job, stop_reason or "soft_timeout", grace_s, main_output[-800:])
            wrap_cmd, wrap_cwd = build_wrapup_command(
                agent, exe, wrap_prompt, config, job, agent_cfg, cwd, grace_s, session_id=session_id
            )
            wrap_env = dict(env, WORKBENCH_READONLY="1", WORKBENCH_WRAPUP="1")
            wrap_res = _run_monitored_process(
                wrap_cmd, wrap_cwd, wrap_env, log_path,
                agent=agent, assignment_id=assignment_id, task_id=job["task_id"],
                config=config, call=call,
                soft_timeout_s=grace_s, grace_seconds=0,
                poll_interval_s=min(poll_interval_s, 15.0),
                loop_repeat_threshold=0,
                idle_timeout_s=0,
                phase="wrap_up",
                base_sha=str((wt_info or {}).get("base_sha") or ""),
            )
            wrap_output = wrap_res["output_text"] or ""
            output_text = wrap_output or main_output
            try:
                with database(state_dir() / "outbox.sqlite") as db:
                    fl = flush(db, config, call=call)
                    wrap_up_sent_reports = int((fl or {}).get("sent") or 0)
            except Exception:
                pass
            try:
                after_jobs = call(config, agent, "inbox", {}).get("assignments") or []
                still_open = any(j.get("assignment_id") == assignment_id for j in after_jobs)
            except TransportError:
                still_open = True
            wrapped_up_ok = (wrap_res["exit_code"] == 0) or (wrap_up_sent_reports > 0) or (not still_open)

        error_summary = _extract_error_summary(
            main_output, wrap_output, stop_reason=stop_reason, exit_code=exit_code, max_chars=320
        )
        tail_lines = [ln.strip() for ln in output_text.splitlines() if ln.strip() and not ln.strip().startswith("warning:")]
        clean_tail = sanitize_text(" ".join(tail_lines[-4:]), 400) if tail_lines else f"exit={exit_code}"

        if exit_code == 0 and not still_open:
            final_status = "completed"
        elif wrapped_up_ok:
            final_status = "wrapped_up"
        else:
            final_status = "reported_fallback"

        wt_snap = _finalize_task_worktree(config, agent, job, wt_info, final_status, call)

        if still_open:
            norm_continue_stop = _normalize_continue_stop_reason(stop_reason) if wrapped_up_ok else None
            reason_tag = f" · reason={stop_reason}" if stop_reason else ""
            if norm_continue_stop:
                fp, git_head, changed_digest, err_sig = compute_repo_progress_fingerprint(cwd, error_summary)
                note = (
                    f"【自动唤醒 Run 优雅收尾 · 请求续棒评估】{agent} · exit={exit_code} · reason={norm_continue_stop}\n"
                    f"输出摘要：{error_summary}\n"
                    f"状态：已通过收尾回合保存断点，提交进度指纹供自 Loop 引擎评估下一棒"
                )
                report_payload = {
                    "assignment_id": assignment_id,
                    "idempotency_key": "wakerun-wrapup-" + digest(assignment_id)[:24],
                    "text": note,
                    "final": False,
                    "failed": False,
                    "exit_code": int(exit_code),
                    "stop_reason": norm_continue_stop,
                    "error_summary": error_summary,
                    "progress_fingerprint": fp,
                    "git_head": git_head,
                    "changed_files_digest": changed_digest,
                    "error_signature": err_sig,
                }
            else:
                if wrapped_up_ok:
                    note = (
                        f"【自动唤醒 Run 已收尾交接】{agent} · exit={exit_code}{reason_tag}\n"
                        f"输出摘要：{error_summary}\n"
                        f"状态：已通过收尾回合保存进度，待核对或继续续跑"
                    )
                else:
                    note = humanize_wake_failure(agent, int(exit_code), error_summary, stop_reason=stop_reason)
                report_payload = {
                    "assignment_id": assignment_id,
                    "idempotency_key": "wakerun-fail-" + digest(assignment_id)[:24],
                    "text": note,
                    "final": False,
                    "failed": True,
                    "exit_code": int(exit_code),
                    "error_summary": error_summary,
                }
                if stop_reason:
                    report_payload["stop_reason"] = str(stop_reason)[:160]
            try:
                call(config, agent, "report", report_payload)
            except TransportError:
                pass

        # Release our slot lock first so sibling concurrent slots accurately govern idle vs busy heartbeat.
        _release_lock(lock)
        lock = None
        next_status = "busy" if _count_free_slots(agent, slot_limit) < slot_limit else "idle"
        with database(state_dir() / "outbox.sqlite") as db:
            ensure_tables(db)
            db.execute(
                "UPDATE wake_runs SET status=?, finished_at=?, exit_code=?, summary=? WHERE assignment_id=?",
                (final_status, _utc_now(), exit_code, clean_tail, assignment_id),
            )
            db.commit()
            try:
                send_heartbeats(config, db=db, call=call, agent_filter=agent, status_override=next_status)
            except Exception:
                pass
        out_res = {
            "status": final_status,
            "exit_code": exit_code,
            "still_open": still_open,
            "stop_reason": stop_reason,
            "wrapped_up": wrapped_up_ok,
            "summary": clean_tail,
        }
        if wt_snap is not None:
            out_res["worktree"] = wt_snap
        return out_res
    finally:
        _release_lock(lock)
        try:
            safe_aid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(assignment_id or ""))[:64]
            if safe_aid:
                for p in (state_dir() / "run-settings").glob(f"agy-*-{safe_aid}.json"):
                    p.unlink(missing_ok=True)
        except OSError:
            pass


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
        reconcile_zombie_runs(conn, config=config, call=call)
        for agent in principals(config):
            if not is_runner_enabled(config, agent):
                continue
            slot_limit = max_concurrent_runs(config, agent)
            free_slots = _count_free_slots(agent, slot_limit)
            if free_slots <= 0:
                continue
            try:
                jobs = call(config, agent, "inbox", {}).get("assignments") or []
            except TransportError:
                continue
            for job in jobs:
                aid = job.get("assignment_id")
                tid = job.get("task_id")
                if not aid or aid in standing or job.get("status") != "pending":
                    continue
                seen = conn.execute("SELECT status FROM wake_runs WHERE assignment_id=?", (aid,)).fetchone()
                if seen:
                    continue
                if tid:
                    same_task_running = conn.execute(
                        "SELECT 1 FROM wake_runs WHERE task_id=? AND status='running' LIMIT 1",
                        (tid,),
                    ).fetchone()
                    if same_task_running:
                        continue
                if sync:
                    res = execute_assignment(agent, aid, call=call)
                    dispatched.append({"agent": agent, "assignment_id": aid, "result": res})
                else:
                    spawn_async(agent, aid)
                    dispatched.append({"agent": agent, "assignment_id": aid, "result": "spawned"})
                free_slots -= 1
                if free_slots <= 0:
                    break
    finally:
        if own_db:
            cm.__exit__(None, None, None)
    return dispatched


def configure(enable, agents=None, mode=None, model=None, timeout_seconds=None, full_access=None, max_concurrent=None):
    path = state_dir() / "settings.json"
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    wr = cfg.setdefault("wake_runner", {"enabled": False, "timeout_seconds": 900, "full_access": False, "agents": {}})
    wr["enabled"] = bool(enable)
    if timeout_seconds is not None:
        wr["timeout_seconds"] = int(timeout_seconds)
    if full_access is not None:
        wr["full_access"] = bool(full_access)
    target_agents = agents or list(principals(cfg).keys())
    for ag in target_agents:
        acfg = wr.setdefault("agents", {}).setdefault(ag, {})
        exe = detect_executable(ag, acfg)
        acfg["enabled"] = bool(enable and exe)
        if exe:
            acfg["exe"] = exe
        if ag == "reviewer":
            acfg["full_access"] = False
        elif full_access is not None:
            acfg["full_access"] = bool(full_access)
        if max_concurrent is not None:
            acfg["max_concurrent"] = max(1, min(8, int(max_concurrent)))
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
    en.add_argument("--mode", default=None)
    en.add_argument("--model", default="")
    en.add_argument("--timeout", type=int, default=900)
    en.add_argument("--full-access", action="store_true", default=False,
                    help="Enable full local dev access for non-review runs (ADR-0006 solo mode)")
    en.add_argument("--no-full-access", action="store_true", default=False,
                    help="Explicitly disable full_access")
    en.add_argument("--max-concurrent", type=int, default=None,
                    help="Max concurrent Runs per enabled agent (1..8, default unchanged/1)")
    sub.add_parser("disable")
    sub.add_parser("status")
    ro = sub.add_parser("run-once")
    ro.add_argument("--sync", action="store_true")
    ex = sub.add_parser("exec")
    ex.add_argument("agent")
    ex.add_argument("assignment_id")
    args = p.parse_args(argv)
    if args.cmd == "enable":
        fa = True if args.full_access else (False if args.no_full_access else None)
        eff_mode = args.mode if args.mode is not None else (None if args.full_access else "accept-edits")
        res = configure(
            True, agents=args.agents, mode=eff_mode, model=args.model or None,
            timeout_seconds=args.timeout, full_access=fa, max_concurrent=args.max_concurrent,
        )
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
