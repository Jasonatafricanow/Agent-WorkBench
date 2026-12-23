"""Extract semantic development milestones from local client events with strict secret redaction."""
import hashlib
import json
import re
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID


AGENTS = {"codex": "Codex", "claude": "Claude Code", "agy": "Antigravity (agy)"}
CODE = set(".py .pyi .js .jsx .ts .tsx .mjs .cjs .vue .svelte .html .css .scss .go .rs .c .h .cpp .hpp .cs .java .kt .swift .rb .php .sql .sh .ps1 .toml .yaml .yml .json .md .dart .gd .lua .proto .xml".split())
EXCLUDED = {
    ".git", ".ssh", ".claude", ".codex", ".gemini", ".venv", "node_modules", ".aws",
    "secrets", "credentials", "__pycache__",
    # 屏蔽临时草稿、worktree 容器目录与非仓库杂项目录，防止在设备聚合卡里刷出无效标签
    "_scratch", "_archive", "local", "tmp", "temp", "w", ".wb-worktrees",
}
NON_REPO_NAMES = {"仓库与分支", "任务目标", "交单", "最后一舞"}
PRIVATE = re.compile(r"(^\.|secret|credential|passwd|password|api[_-]?key|token|^auth\.json$|\.env($|\.))", re.I)
CHECK = re.compile(r"^(?:(?:py(?:thon(?:3(?:\.\d+)?)?)?(?:\.exe)?\s+-m\s+)?(pytest|unittest)|(?:npm|pnpm|yarn)(?:\.cmd)?\s+(?:run\s+)?(test|lint|typecheck|build)|(?:cargo|go|dotnet)\s+(test|check|build)|node(?:\.exe)?\s+(--test)|(?:npx\s+)?(tsc)\s+--noEmit)(?:\s|$)", re.I)
SECRET_VAL = re.compile(r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]{8,}|(?:sk|ghp|gho|glpat|xox[baprs])-[A-Za-z0-9_-]{10,}|(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+|https?://[^/\s:@]+:[^/\s@]+@\S+)")


def digest(*items):
    return hashlib.sha256(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def sanitize_text(text, limit=120):
    if not isinstance(text, str):
        return ""
    cleaned = SECRET_VAL.sub("[REDACTED]", text)
    cleaned = re.sub(r"<[^>]{1,40}>", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit - 1].rstrip() + "…"
    return cleaned


def _unquote(val):
    if isinstance(val, str) and len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            out = json.loads(val)
            return out if isinstance(out, str) else val
        except ValueError:
            return val
    return val


def instant(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds") if dt.tzinfo else None
    except (ValueError, AttributeError, TypeError):
        return None


def check_name(command):
    if isinstance(command, list):
        if len(command) >= 3 and command[-2].lower() in ("-command", "-c", "/c", "-lc"):
            command = command[-1]
        else:
            command = " ".join(command)
    if not isinstance(command, str) or re.search(r"[;&|\x60$<>\r\n]", command):
        return None
    command = command.strip()
    if re.search(r"(?:^|\s)(?:--(?:version|help|collect-only|dry-run|listTests|list-only)|-h|-list)(?:=|\s|$)", command, re.I):
        return None
    match = CHECK.match(command)
    return match.group(0).strip() if match else None


def find_repo_dir(project_name, roots):
    for root in roots:
        cand = Path(root) / project_name
        if cand.is_dir() and (cand / ".git").exists():
            return cand
        if Path(root).name == project_name and (Path(root) / ".git").exists():
            return Path(root)
    return None


def git_info(repo_dir):
    if not repo_dir or not (Path(repo_dir) / ".git").exists():
        return {}
    info = {}
    kw = dict(cwd=str(repo_dir), capture_output=True, text=True, timeout=3,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], **kw)
        if br.returncode == 0 and br.stdout.strip():
            info["branch"] = br.stdout.strip()[:60]
        lg = subprocess.run(["git", "log", "-1", "--format=%ct\t%h %s"], **kw)
        if lg.returncode == 0 and "\t" in lg.stdout:
            ts_s, subj = lg.stdout.strip().split("\t", 1)
            if time.time() - int(ts_s) <= 7200:
                info["recent_commit"] = sanitize_text(subj, 120)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return info


def discover_repos(roots, limit=40):
    """Discover local git repositories under configured roots (name, branch, dirty flag)."""
    found = []
    seen = set()
    kw_base = dict(capture_output=True, text=True, timeout=2,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def inspect(repo_path: Path):
        key = str(repo_path.resolve()).casefold()
        if key in seen or len(found) >= limit:
            return
        seen.add(key)
        branch, dirty = "", False
        try:
            br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo_path), **kw_base)
            if br.returncode == 0:
                branch = br.stdout.strip()[:60]
            st = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=str(repo_path), **kw_base)
            if st.returncode == 0:
                dirty = bool(st.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
        found.append({
            "name": repo_path.name[:100],
            "branch": branch,
            "git_branch": branch,
            "dirty": dirty,
            "path_ok": repo_path.is_dir(),
        })

    for raw_root in roots or ():
        root = Path(raw_root)
        if not root.is_dir():
            continue
        if (root / ".git").exists():
            inspect(root)
            continue
        try:
            for child in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
                if len(found) >= limit:
                    break
                if not child.is_dir() or child.name.casefold() in EXCLUDED or child.name.startswith("."):
                    continue
                if (child / ".git").exists():
                    inspect(child)
        except OSError:
            continue
    return found


def _unwrap_worktree_rel(root: Path, relative: Path, *, directory: bool = False):
    parts = relative.parts
    if not parts or parts[0].casefold() != ".wb-worktrees":
        return None
    if len(parts) >= 4 and parts[2].startswith("t-"):
        return parts[1], parts[3:]
    if directory and len(parts) == 3 and parts[2].startswith("t-"):
        return parts[1], ()
    if len(parts) >= 3 and parts[1].startswith("t-"):
        return root.name, parts[2:]
    if directory and len(parts) == 2 and parts[1].startswith("t-"):
        return root.name, ()
    return None


def project_file(value, cwd, roots, *, directory=False):
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value)
    if not path.is_absolute():
        if not cwd or not Path(cwd).is_absolute():
            return None
        path = Path(cwd) / path
    try:
        path = path.resolve()
        root = next((r for r in roots if path.is_relative_to(r)), None)
        if not root:
            return None
        relative = path.relative_to(root)
        unwrapped = _unwrap_worktree_rel(root, relative, directory=directory)
        check_parts = unwrapped[1] if unwrapped else relative.parts
        if any(p.casefold() in EXCLUDED or PRIVATE.search(p) for p in check_parts):
            return None
        if not directory and path.suffix.lower() not in CODE and path.name not in (
            "Makefile", "Dockerfile", "CMakeLists.txt"
        ):
            return None
        if unwrapped:
            wt_repo = unwrapped[0]
            if wt_repo in NON_REPO_NAMES or wt_repo.casefold() in EXCLUDED:
                return None
            return wt_repo, ("/".join(check_parts) if check_parts else ".")
        repo = path if directory else path.parent
        while repo != root and not (repo / ".git").exists():
            repo = repo.parent
        if repo == root and not (root / ".git").exists():
            if not relative.parts or (len(relative.parts) < 2 and not directory):
                return None
            top = relative.parts[0]
            if len(top) < 2 or top.startswith("_") or top.casefold() in EXCLUDED or top in NON_REPO_NAMES:
                return None
            repo = root / top
        if repo.name in NON_REPO_NAMES or repo.name.casefold() in EXCLUDED:
            return None
        return repo.name, path.relative_to(repo).as_posix()
    except (OSError, ValueError, RuntimeError):
        return None


def candidates(home, since, enabled=None):
    patterns = {"codex": (".codex/sessions/*/*/*/rollout-*.jsonl",),
                "claude": (".claude/projects/*/*.jsonl",),
                "agy": tuple(f".gemini/{client}/brain/*/.system_generated/logs/transcript.jsonl"
                             for client in ("antigravity", "antigravity-cli", "antigravity-ide"))}
    for agent, globs in patterns.items():
        if enabled is not None and agent not in enabled:
            continue
        for pattern in globs:
            for path in home.glob(pattern):
                try:
                    if path.stat().st_mtime >= since:
                        name = (path.stem[-36:] if agent == "codex" else path.stem if agent == "claude" else path.parents[2].name)
                        yield agent, str(UUID(name)), path
                except (OSError, ValueError):
                    continue


def parse(agent, row, context, roots):
    """Return (source time, source id, project, action, detail) and enrich `context` with topic/focus."""
    events = []
    stamp = instant(row.get("created_at") if agent == "agy" else row.get("timestamp"))
    cwd = row.get("cwd") or context.get("cwd")

    def add(key, action, location, detail=None):
        if stamp and key and location:
            project, filename = location
            context["last_project"] = project
            events.append((stamp, str(key), project, action, detail or filename))

    if agent == "codex":
        payload = row.get("payload") or {}
        if row.get("type") in ("session_meta", "turn_context") and payload.get("cwd"):
            context["cwd"] = payload["cwd"]
        item = payload.get("item") or {}
        if row.get("type") == "event_msg" and payload.get("type") == "item_completed":
            itype = item.get("type")
            if itype == "UserMessage" and not context.get("topic"):
                parts = item.get("content") or []
                raw_txt = " ".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
                if not raw_txt and isinstance(item.get("text"), str):
                    raw_txt = item["text"]
                topic = sanitize_text(raw_txt.splitlines()[0] if raw_txt else "", 90)
                if topic:
                    context["topic"] = topic
            elif itype == "FileChange" and item.get("status") == "completed":
                for field in item.get("changes") or []:
                    path = field.get("path") if isinstance(field, dict) else field
                    add(item.get("id"), "已修改", project_file(path, cwd, roots))
            elif itype == "CommandExecution" and type(item.get("exit_code")) is int:
                name = check_name(item.get("command"))
                if name:
                    add(item.get("id"), "检查通过" if item["exit_code"] == 0 else "检查失败",
                        project_file(item.get("cwd") or cwd, cwd, roots, directory=True), name)
            elif itype == "AgentMessage":
                parts = item.get("content") or []
                raw_txt = " ".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
                if not raw_txt and isinstance(item.get("text"), str):
                    raw_txt = item["text"]
                first = next((ln.strip() for ln in raw_txt.splitlines() if ln.strip() and not ln.strip().startswith("```")), "")
                if first:
                    context["last_summary"] = sanitize_text(first, 120)

    elif agent == "claude":
        if row.get("isSidechain"):
            return events
        if cwd:
            context["cwd"] = cwd
        pending = context.setdefault("pending", {})
        blocks = (row.get("message") or {}).get("content")
        if row.get("type") == "user" and not context.get("topic"):
            if isinstance(blocks, str):
                context["topic"] = sanitize_text(blocks.splitlines()[0], 90)
            elif isinstance(blocks, list):
                for b in blocks:
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                        context["topic"] = sanitize_text(b["text"].splitlines()[0], 90)
                        break
        for block in blocks if isinstance(blocks, list) else ():
            if not isinstance(block, dict):
                continue
            if row.get("type") == "assistant" and block.get("type") == "tool_use":
                name, arg, key = block.get("name"), block.get("input") or {}, block.get("id")
                if not key:
                    continue
                if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                    loc = project_file(arg.get("file_path") or arg.get("notebook_path"), cwd, roots)
                    if loc:
                        pending[key] = ("edit", loc, None)
                elif name == "Bash" and not arg.get("run_in_background"):
                    check = check_name(arg.get("command"))
                    loc = project_file(cwd, cwd, roots, directory=True)
                    if check and loc:
                        pending[key] = ("check", loc, check)
                elif name == "TodoWrite":
                    done_seen = set(context.get("done_steps") or [])
                    loc = project_file(cwd, cwd, roots, directory=True)
                    for idx, td in enumerate(arg.get("todos") or []):
                        if isinstance(td, dict) and td.get("status") == "completed":
                            title = sanitize_text(td.get("content", ""), 80)
                            if title and title not in done_seen and loc:
                                done_seen.add(title)
                                add(f"{key}.{idx}", "完成步骤", loc, title)
                    context["done_steps"] = sorted(done_seen)[-40:]
            elif row.get("type") == "user" and block.get("type") == "tool_result":
                key = block.get("tool_use_id")
                info = pending.pop(key, None)
                if info:
                    kind, loc, detail = info
                    if kind == "check":
                        add(key, "检查失败" if block.get("is_error") else "检查通过", loc, detail)
                    elif not block.get("is_error"):
                        add(key, "已修改", loc)

    elif agent == "agy":
        if row.get("source") == "USER_EXPLICIT" and row.get("type") == "USER_INPUT":
            content = row.get("content") or ""
            m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
            raw_req = m.group(1) if m else content
            first_line = next((ln.strip() for ln in raw_req.splitlines() if ln.strip()), "")
            topic = sanitize_text(first_line, 90)
            if topic and topic != "/compact" and (not context.get("topic") or len(context["topic"]) < 6) and len(topic) >= 4:
                context["topic"] = topic
        elif row.get("source") == "MODEL" and row.get("type") == "PLANNER_RESPONSE":
            for index, call in enumerate(row.get("tool_calls") or []):
                arg = call.get("args") or {}
                if isinstance(arg, str):
                    try:
                        arg = json.loads(arg)
                    except ValueError:
                        continue
                if not isinstance(arg, dict):
                    continue
                cname = call.get("name")
                if cname in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"):
                    path = _unquote(arg.get("Path") or arg.get("TargetFile"))
                    add(f"{row.get('step_index')}.{index}", "发起文件编辑", project_file(path, cwd, roots))
                elif cname == "update_focus":
                    focus = sanitize_text(_unquote(arg.get("focus")), 100)
                    if focus:
                        context["focus"] = focus
                elif cname == "update_steps":
                    raw_steps = arg.get("steps")
                    if isinstance(raw_steps, str):
                        try:
                            raw_steps = json.loads(raw_steps)
                        except ValueError:
                            raw_steps = []
                    done_seen = set(context.get("done_steps") or [])
                    proj = context.get("last_project")
                    for s_idx, st in enumerate(raw_steps if isinstance(raw_steps, list) else ()):
                        if isinstance(st, dict) and st.get("status") == "done":
                            title = sanitize_text(st.get("title", ""), 80)
                            if title and title not in done_seen:
                                done_seen.add(title)
                                if proj:
                                    add(f"{row.get('step_index')}.step.{s_idx}", "完成步骤", (proj, title), title)
                    context["done_steps"] = sorted(done_seen)[-40:]
                elif cname == "run_command":
                    tsum = sanitize_text(_unquote(arg.get("toolSummary")), 80)
                    if tsum:
                        context["last_cmd"] = tsum
    return events


def _compact_files(files):
    if len(files) <= 4:
        return "、".join(f[:160] for f in files)
    dirs = defaultdict(int)
    for f in files:
        parts = f.split("/")
        area = "/".join(parts[:2]) if len(parts) > 2 else parts[0]
        dirs[area] += 1
    top_areas = "、".join(f"{k}({v})" for k, v in sorted(dirs.items(), key=lambda x: (-x[1], x[0]))[:4])
    sample = "、".join(f[:120] for f in files[:3])
    return f"{top_areas}（如 {sample} 等）"


def render(session, project, rows, *, meta=None):
    meta = meta or {}
    groups = defaultdict(list)
    for stamp, action, detail in rows:
        if detail not in groups[action]:
            groups[action].append(detail)
    times = sorted(x[0] for x in rows)
    branch = f" · 分支 {meta['branch']}" if meta.get("branch") else ""
    lines = [f"【{project}】{branch} · 会话 {session[:8]}".replace("】 · ", "】")]
    if meta.get("topic"):
        lines.append(f"主题：{meta['topic']}")
    if meta.get("focus") and meta.get("focus") != meta.get("topic"):
        lines.append(f"当前焦点：{meta['focus']}")
    if meta.get("last_summary") and not meta.get("focus"):
        lines.append(f"摘要：{meta['last_summary']}")
    for action in ("完成步骤", "检查通过", "检查失败", "已修改", "发起文件编辑"):
        details = groups.pop(action, None)
        if not details:
            continue
        if action in ("已修改", "发起文件编辑"):
            lines.append(f"{action}（{len(details)}）：{_compact_files(details)}")
        else:
            lines.append(f"{action}（{len(details)}）：" + "、".join(d[:160] for d in details[:6]))
    for action, details in groups.items():
        lines.append(f"{action}（{len(details)}）：" + "、".join(d[:160] for d in details[:6]))
    if meta.get("recent_commit"):
        lines.append(f"最近提交：{meta['recent_commit']}")
    lines.append(f"来源时间 {times[-1]}")
    return "\n".join(lines)
