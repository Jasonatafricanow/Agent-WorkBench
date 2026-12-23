"""Pure/OS-boundary probe helpers for wake_runner: process tree, git, live transcripts, shims."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from bridge import digest
from sources import sanitize_text

_ERROR_LINE_RE = re.compile(
    r"(?i)(?:\berror\b|\bfatal\b|\bexception\b|\btraceback\b|\beof\b|\bunauthorized\b|\bforbidden\b|"
    r"\b401\b|\b403\b|\b429\b|\b50[0234]\b|timed?\s*out|connection\s+(?:refused|reset|closed)|"
    r"loadcodeassist|eligibility check failed|auto-denied|permission|rate\s*limit|quota|"
    r"failed to launch|no output produced|network|ssl|tls|broken pipe|killed|aborted)"
)

_CMD_UNSAFE_RE = re.compile(r'[\r\n\x00&|<>%^"!`]')

_STRIPPED_CHILD_ENV_KEYS = frozenset(
    {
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
    }
)

_SHELL_WRAPPERS = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "conhost.exe",
        "openconsole.exe",
        "sh",
        "bash",
        "zsh",
        "dash",
        "fish",
        "cmd",
        "powershell",
        "pwsh",
        "bash.exe",
        "sh.exe",
    }
)

_ACTIVE_TOOL_BINARIES = frozenset(
    {
        "pytest.exe",
        "pytest",
        "cargo.exe",
        "cargo",
        "rustc.exe",
        "rustc",
        "go.exe",
        "go",
        "docker.exe",
        "docker",
        "git.exe",
        "git",
        "npm.exe",
        "npm",
        "pnpm.exe",
        "pnpm",
        "yarn.exe",
        "yarn",
        "uv.exe",
        "uv",
        "pip.exe",
        "pip",
        "tsc.exe",
        "tsc",
        "eslint",
        "ruff.exe",
        "ruff",
        "mypy.exe",
        "mypy",
        "dotnet.exe",
        "dotnet",
        "msbuild.exe",
        "cmake.exe",
        "cmake",
        "make.exe",
        "make",
        "ninja.exe",
        "ninja",
        "gcc",
        "clang",
        "mvn",
        "gradle",
        "javac",
        "java.exe",
        "java",
    }
)


def _utc_now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def _extract_error_summary(
    main_output, wrap_output="", *, stop_reason=None, exit_code=None, max_chars=320
):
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

    picked = []
    seen = set()
    for ln in raw_lines:
        if _ERROR_LINE_RE.search(ln):
            key = ln.lower()
            if key not in seen:
                seen.add(key)
                picked.append(ln)
    if picked:
        summary = " | ".join(picked[-3:])
    elif raw_lines:
        summary = " ".join(raw_lines[-4:])
    elif stop_reason:
        summary = f"stop_reason={stop_reason} (exit={exit_code})"
    else:
        summary = f"exit={exit_code}"
    return sanitize_text(summary, max_chars)


def _build_child_env(
    agent_cfg=None, *, assignment_id="", task_id="", is_review=False, extra=None
):
    """Build sanitized subprocess env, stripping paid API keys and WorkBench admin tokens."""
    env = os.environ.copy()
    allow_passthrough = {
        str(k).strip()
        for k in ((agent_cfg or {}).get("passthrough_env") or ())
        if str(k).strip()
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
            process_query_limited_info = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if not handle:
                return kernel32.GetLastError() == 5  # ERROR_ACCESS_DENIED => process exists
            try:
                code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok and code.value == still_active)
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        with suppress(OSError):
            parts = proc_stat.read_text(encoding="utf-8", errors="ignore").rsplit(")", 1)
            if len(parts) == 2 and parts[1].strip().startswith("Z"):
                return False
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
                (entry / "cmdline")
                .read_bytes()
                .replace(b"\x00", b" ")
                .decode("utf-8", "replace")
                .strip()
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
            under_shell
            or low in _ACTIVE_TOOL_BINARIES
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
                    inp.get("command")
                    or inp.get("file_path")
                    or inp.get("path")
                    or inp.get("pattern")
                    or ""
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
    kw = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "timeout": 2.5,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    snap = {}
    with suppress(OSError, subprocess.SubprocessError):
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
    return snap


def _resolve_shim_target(exe, txt):
    """Parse common Windows .cmd/.bat shims (Node, Python, native .exe) to bypass cmd.exe."""
    parent = os.path.dirname(exe)

    for pat in (
        r'"(?:%~?dp0%?|%dp0%)[\\/]([^"\r\n]+?\.(?:c?m?js))"',
        r'(?:node(?:\.exe)?)\s+"([^"\r\n]+?\.(?:c?m?js))"',
    ):
        m = re.search(pat, txt, re.IGNORECASE)
        if m:
            raw_script = m.group(1).replace("\\", "/")
            script = (
                raw_script
                if os.path.isabs(raw_script)
                else os.path.normpath(os.path.join(parent, raw_script))
            )
            sibling_node = os.path.join(parent, "node.exe")
            node_bin = sibling_node if os.path.isfile(sibling_node) else shutil.which("node")
            if os.path.isfile(script) and node_bin:
                return [node_bin, script]

    for pat in (
        r'"(?:%~?dp0%?|%dp0%)[\\/]([^"\r\n]+?\.py)"',
        r'(?:python(?:\.exe)?|py(?:\.exe)?)\s+(?:-[A-Za-z0-9]+\s+)*"([^"\r\n]+?\.py)"',
    ):
        m = re.search(pat, txt, re.IGNORECASE)
        if m:
            raw_script = m.group(1).replace("\\", "/")
            script = (
                raw_script
                if os.path.isabs(raw_script)
                else os.path.normpath(os.path.join(parent, raw_script))
            )
            sibling_py = os.path.join(parent, "python.exe")
            py_bin = (
                sibling_py
                if os.path.isfile(sibling_py)
                else (shutil.which("python") or sys.executable)
            )
            if os.path.isfile(script) and py_bin:
                return [py_bin, script]

    for pat in (
        r'"(?:%~?dp0%?|%dp0%)[\\/]([^"\r\n]+?\.exe)"\s+%\*',
        r'"([A-Za-z]:[\\/][^"\r\n]+?\.exe)"\s+%\*',
    ):
        m = re.search(pat, txt, re.IGNORECASE)
        if m:
            raw_bin = m.group(1).replace("\\", "/")
            target = (
                raw_bin
                if os.path.isabs(raw_bin)
                else os.path.normpath(os.path.join(parent, raw_bin))
            )
            if os.path.isfile(target):
                return [target]
    return None


def _wrap_windows_cmd(cmd):
    """Run .cmd/.bat shims safely under CreateProcess on Windows without cmd.exe injection."""
    if os.name != "nt" or not cmd:
        return cmd
    exe = str(cmd[0])
    win_shim = PureWindowsPath(exe)
    if win_shim.suffix.lower() not in (".cmd", ".bat"):
        return cmd
    if os.path.isfile(exe):
        with suppress(OSError):
            with open(exe, encoding="utf-8", errors="ignore") as fh:
                txt = fh.read()
            resolved = _resolve_shim_target(exe, txt)
            if resolved:
                return [*resolved, *cmd[1:]]
    for arg in cmd:
        if _CMD_UNSAFE_RE.search(str(arg)):
            raise ValueError(
                f"refusing unsafe cmd.exe /c fallback for Windows shim {exe!r}: "
                "argument contains newlines or shell metacharacters; "
                "configure direct .exe or supported shim"
            )
    return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *cmd]


def humanize_wake_failure(
    agent: str, exit_code: int, error_summary: str, stop_reason: str = ""
) -> str:
    """Translate raw headless CLI exit codes / errors into concise Chinese owner guidance."""
    raw = str(error_summary or "").strip()
    low = raw.lower()
    sr = str(stop_reason or "").strip()
    ref = raw.replace("\n", " | ")[:140]

    if (
        "authentication timed out" in low
        or "authorization code" in low
        or "authentication failed" in low
    ):
        headline = (
            f"【自动执行因登录过期中断】本机 {agent} 无头 CLI 登录态已过期"
            "（等待授权码超时），尚未修改代码。"
        )
        advice = "下一步：在该设备重新登录一次 CLI 鉴权后重新派单，或改派其他在线设备。"
    elif "auto-denied" in low or (
        "permission" in low and ("read_file" in low or "headless" in low)
    ):
        headline = (
            f"【自动执行被无头权限拦截】本机 {agent} 缺少工具预授权（如 read_file），"
            "被系统自动拒绝导致零输出退出、未产生改动。"
        )
        advice = "下一步：在无头 settings.json 补齐对应工具放行规则后重新派单。"
    elif (
        "not supported when using codex" in low
        or "model is not supported" in low
        or "invalid model" in low
    ):
        headline = (
            f"【自动执行因模型不兼容中止】本机 {agent} 当前订阅账号不支持所配底层模型，"
            "启动即报错退出。"
        )
        advice = "下一步：切换为当前账号支持的可用模型后重新派单。"
    elif "unexpected argument" in low or "unrecognized arguments" in low:
        headline = (
            f"【自动执行因 CLI 参数不兼容失败】唤醒脚本传入了新版 {agent} CLI "
            "不识别的参数，尚未开始执行。"
        )
        advice = "下一步：同步更新本机 wake_runner.py 后重新派单。"
    elif exit_code == 124 or "timeout" in sr.lower() or "timed out" in low:
        headline = (
            f"【自动执行超时停下】本机 {agent} 本轮达到时间上限自动中止，任务尚未结单。"
        )
        advice = "下一步：核查当前进度后决定续跑、拆小任务或人工接手。"
    elif exit_code == 0:
        headline = (
            f"【自动执行结束但未交单】本机 {agent} 已退出，但未调用交单接口（任务仍在待办状态）。"
        )
        advice = "下一步：人工核查改动是否已完成，必要时补交单或重新派发。"
    else:
        headline = (
            f"【自动执行异常退出】本机 {agent} 无头进程异常终止（exit={exit_code}），"
            "已退回待办队列。"
        )
        advice = "下一步：查看本机日志确认原因后重派，或直接人工处理。"

    lines = [headline, advice]
    if ref and ref != f"exit={exit_code}":
        lines.append(f"技术参考：{ref}")
    return "\n".join(lines)


def _normalize_continue_stop_reason(raw):
    """Map runner stop reasons to canonical WorkBench self-loop stop reasons, or None."""
    if not isinstance(raw, str):
        return None
    low = raw.strip().lower()
    if not low:
        return None
    if low in ("time_budget", "soft_timeout") or low.startswith(
        (
            "time_budget:",
            "soft_timeout:",
            "coordinator_wrap_up:time_budget",
            "coordinator_wrap_up:soft_timeout",
        )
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
        with suppress(OSError, subprocess.SubprocessError):
            r_head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=cflags,
            )
            if r_head.returncode == 0:
                git_head = (r_head.stdout or "").strip()
        with suppress(OSError, subprocess.SubprocessError):
            r_stat = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=cflags,
            )
            if r_stat.returncode == 0:
                status_text = (r_stat.stdout or "").strip()
                changed_digest = (
                    hashlib.sha256(status_text.encode("utf-8")).hexdigest()[:32]
                    if status_text
                    else ""
                )
    err_sig = sanitize_text(str(error_signature or ""), 160).strip()
    raw = f"{git_head}|{changed_digest}|{err_sig}"
    fp = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return fp, git_head, changed_digest, err_sig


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
        with suppress(OSError):
            tmp_settings.unlink(missing_ok=True)
        if not aid_raw:
            settings_file.write_text(payload, encoding="utf-8")
    return effective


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
        with suppress(OSError):
            proc.terminate()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)
        return
    if os.name == "nt":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    else:
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        _signal_posix_group_if_isolated(proc.pid, sigkill)
    with suppress(OSError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait(timeout=3)


def _format_context_usage(ctx_tokens, inp_tokens=None, out_tokens=None, ctx_win=None):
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


def _parse_codex_usage_lines(lines):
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
        last_usage = (
            info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
        )
        if last_usage:
            total = last_usage.get("total_tokens")
            inp = last_usage.get("input_tokens")
            out = last_usage.get("output_tokens")
            if total is None and inp is not None:
                total = (
                    int(inp) + int(last_usage.get("cached_input_tokens") or 0) + int(out or 0)
                )
            win = info.get("model_context_window")
            if isinstance(total, (int, float)) and total > 0:
                return _format_context_usage(int(total), inp, out, win)
    return {}


def _extract_codex_context_usage(
    base_home, cutoff, *, transcript_path=None, cwd=None, assignment_id=None, log_path=None
):
    targets = []
    if transcript_path and Path(transcript_path).is_file():
        targets.append(Path(transcript_path))
    else:
        candidates = _scan_codex_rollouts(base_home, cutoff)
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
        usage = _parse_codex_usage_lines(lines)
        if usage:
            return usage
    return {}


def _parse_claude_usage_lines(lines):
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
        usage = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(usage, dict):
            continue
        inp = int(usage.get("input_tokens") or 0)
        cache_create = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        ctx_tokens = inp + cache_create + cache_read
        if ctx_tokens > 0:
            win = int(usage.get("context_window") or 200000)
            return _format_context_usage(ctx_tokens, ctx_tokens, out, win)
    return {}


def _extract_claude_context_usage(base_home, cutoff, *, session_id=None):
    candidates = _scan_claude_transcripts(base_home, cutoff, session_id=session_id)
    for _, path in candidates[:2]:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        usage = _parse_claude_usage_lines(lines)
        if usage:
            return usage
    return {}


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
    """Extract real context token usage from Codex rollout logs or Claude transcripts."""
    base_home = Path(home) if home is not None else Path.home()
    cutoff = started_epoch - 5.0
    if cli == "codex":
        return _extract_codex_context_usage(
            base_home,
            cutoff,
            transcript_path=transcript_path,
            cwd=cwd,
            assignment_id=assignment_id,
            log_path=log_path,
        )
    if cli == "claude":
        return _extract_claude_context_usage(base_home, cutoff, session_id=session_id)
    return {}


def _transcript_matches_assignment(tr_path, assignment_id):
    """Return True if the transcript's opening prompt belongs to `assignment_id`."""
    if not assignment_id:
        return True
    matched = False
    with suppress(OSError):
        with open(tr_path, encoding="utf-8", errors="replace") as fh:
            matched = str(assignment_id) in fh.read(65536)
    return matched


def _discover_agy_session(started_epoch, assignment_id=None):
    """Locate the headless agy conversation created after `started_epoch` for `assignment_id`."""
    brain_root = Path.home() / ".gemini" / "antigravity-cli" / "brain"
    if not brain_root.is_dir():
        return None, None
    cutoff = started_epoch - 5.0
    entries = None
    with suppress(OSError):
        entries = list(brain_root.iterdir())
    if entries is None:
        return None, None
    candidates = []
    for entry in entries:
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
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, sid, tr in candidates:
        if assignment_id:
            if tr is not None and _transcript_matches_assignment(tr, assignment_id):
                return sid, tr
        else:
            return sid, tr
    return None, None


def _read_jsonl_tail_records(target: Path, limit: int = 120):
    loaded = None
    with suppress(OSError):
        loaded = (
            target.stat().st_size,
            target.read_text(encoding="utf-8", errors="replace").splitlines(),
        )
    if loaded is None:
        return None, []
    tr_size, raw_lines = loaded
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
                    for td in inp.get("todos") or []:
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


def _scan_claude_transcripts(base_home: Path, cutoff: float, *, session_id=None):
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
    return candidates


def _parse_claude_live_progress(started_epoch, *, log_path=None, session_id=None, home=None):
    """Extract live tool steps, focus, repeat streaks, and transcript size for Claude Code runs."""
    base_home = Path(home) if home is not None else Path.home()
    candidates = _scan_claude_transcripts(base_home, started_epoch - 5.0, session_id=session_id)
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


def _scan_codex_rollouts(base_home: Path, cutoff: float):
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
    return candidates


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
    candidates = _scan_codex_rollouts(base_home, started_epoch - 5.0)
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


def _parse_agy_transcript(tr_file: Path, cur_focus: str):
    tr_size = tr_file.stat().st_size
    raw_lines = tr_file.read_text(encoding="utf-8", errors="replace").splitlines()
    step_count = len(raw_lines)
    focus = cur_focus
    fingerprints, display_actions, summaries = [], [], []
    subproc_active = False
    for ln in raw_lines[-12:]:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        for tc in rec.get("tool_calls") or []:
            name = str(tc.get("name") or "")
            args = tc.get("args") or {}
            if name == "update_focus" and isinstance(args, dict) and args.get("focus"):
                focus = sanitize_text(str(args["focus"]).strip('"'), 160)
            elif name:
                raw_args = json.dumps(args, sort_keys=True, ensure_ascii=False)
                fingerprints.append(f"{name}:{digest(raw_args)}")
                display_actions.append(f"{name}:{sanitize_text(raw_args, 120)}")
                summaries.append(name)
        subproc_active = rec.get("status") in ("RUNNING", "IN_PROGRESS", "PENDING")
    res = _summarize_action_streak(
        tr_file, tr_size, step_count, focus, fingerprints, display_actions, summaries
    )
    res["step_count"] = step_count
    res["subproc_active"] = subproc_active
    return res


def _merge_cli_progress(
    cli,
    started_epoch,
    *,
    log_path,
    cwd,
    home,
    assignment_id,
    session_id,
    transcript_path,
    tr_size,
    step_count,
    focus,
    last_action,
    recent_steps,
    repeat_count,
):
    subproc_active = False
    parsed = None
    if cli == "agy":
        if not transcript_path:
            sid, tr = _discover_agy_session(started_epoch, assignment_id=assignment_id)
            session_id = sid or session_id
            transcript_path = str(tr) if tr else transcript_path
        if transcript_path and Path(transcript_path).is_file():
            with suppress(OSError):
                parsed = _parse_agy_transcript(Path(transcript_path), focus)
                subproc_active = bool(parsed.get("subproc_active"))
    elif cli == "claude":
        parsed = _parse_claude_live_progress(
            started_epoch, log_path=log_path, session_id=session_id, home=home
        )
    elif cli == "codex":
        parsed = _parse_codex_live_progress(
            started_epoch, log_path=log_path, cwd=cwd, assignment_id=assignment_id, home=home
        )

    if parsed:
        transcript_path = parsed.get("transcript_path") or transcript_path
        tr_size = int(parsed.get("transcript_size") or tr_size)
        step_count = (
            int(parsed.get("step_count") or 0)
            if cli == "agy"
            else max(step_count, int(parsed.get("step_count") or 0))
        )
        focus = parsed.get("focus") or focus
        last_action = parsed.get("last_action") or last_action
        recent_steps = parsed.get("recent_steps") or recent_steps
        repeat_count = int(parsed.get("repeat_count") or 0)
    return (
        session_id,
        transcript_path,
        tr_size,
        step_count,
        focus,
        last_action,
        recent_steps,
        repeat_count,
        subproc_active,
    )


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

    log_size = 0
    try:
        if log_path and Path(log_path).is_file():
            log_size = Path(log_path).stat().st_size
    except OSError:
        log_size = last_log_size

    cli = str(state.get("cli") or ("agy" if agent == "reviewer" else agent))
    (
        session_id,
        transcript_path,
        tr_size,
        step_count,
        focus,
        last_action,
        recent_steps,
        repeat_count,
        subproc_active,
    ) = _merge_cli_progress(
        cli,
        started_epoch,
        log_path=log_path,
        cwd=cwd,
        home=home,
        assignment_id=assignment_id,
        session_id=state.get("session_id"),
        transcript_path=state.get("transcript_path"),
        tr_size=last_tr_size,
        step_count=last_steps,
        focus=str(state.get("focus") or ""),
        last_action=str(state.get("last_action") or ""),
        recent_steps=str(state.get("recent_steps") or ""),
        repeat_count=int(state.get("repeat_count") or 0),
    )

    pid_alive = True
    child_pid = proc_pid if isinstance(proc_pid, int) and proc_pid > 0 else None
    child_cmdline = ""
    if isinstance(proc_pid, int) and proc_pid > 0:
        pid_alive = _is_pid_alive(proc_pid)
        if pid_alive:
            os_subproc, active_cpid, active_cmd = _probe_child_tree(proc_pid)
            subproc_active = subproc_active or bool(os_subproc)
            child_pid = active_cpid or child_pid
            child_cmdline = active_cmd or child_cmdline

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
        "elapsed_seconds": max(0, int(time.time() - started_epoch)),
        "step_count": step_count,
        "idle_seconds": max(0, int(now_mono - last_progress_mono)),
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
