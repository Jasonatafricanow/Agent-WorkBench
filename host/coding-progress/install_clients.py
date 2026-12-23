"""Install scoped WorkBench stdio tools via the three local clients' own configuration commands."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from bridge import AGENTS, principals, settings, state_dir


def read_entry(agent, server_name="workbench-dev"):
    home = Path.home()
    if agent == "codex":
        path = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
        return tomllib.loads(path.read_text("utf-8-sig")).get("mcp_servers", {}).get(server_name) if path.exists() else None
    paths = ([home / ".claude.json"] if agent == "claude" else
             [home / ".gemini" / part / "mcp_config.json" for part in ("config", "antigravity-cli", "antigravity", "antigravity-ide")])
    for path in paths:
        if path.exists():
            raw = path.read_text("utf-8-sig").strip()
            entry = (json.loads(raw) if raw else {}).get("mcpServers", {}).get(server_name)
            if entry:
                return entry
    return None


def install(clients):
    dest = state_dir()
    if not (dest / "settings.json").is_file():
        raise RuntimeError("configure the WorkBench reporting cards first")
    src = Path(__file__).resolve().parent
    for name in (
        "device_store.py", "sources.py", "worktree.py",
        "bridge.py", "agent_mcp.py", "wake_probes.py", "wake_runner.py",
    ):
        target = dest / name
        if src != dest and (not target.exists() or (src / name).read_bytes() != target.read_bytes()):
            tmp = target.with_suffix(".installing")
            shutil.copyfile(src / name, tmp)
            os.replace(tmp, target)
    for agent, exe in clients.items():
        if agent not in principals(settings()):
            raise ValueError(agent + " is not enabled on this device")
        expected = [str(dest / "agent_mcp.py"), agent]
        def matches(entry):
            return entry and Path(entry.get("command", "")) == Path(sys.executable) and entry.get("args") == expected
        entry = read_entry(agent)
        if entry and not matches(entry):
            raise RuntimeError("existing workbench-dev configuration differs for " + agent)
        if not entry:
            args = (["mcp", "add", "--scope", "user", "workbench-dev", "--"] if agent == "claude" else
                    ["mcp", "add", "workbench-dev", "--"] if agent == "codex" else ["mcp", "add", "--type", "stdio", "workbench-dev"])
            proc = subprocess.run([str(exe), *args, sys.executable, *expected], capture_output=True, timeout=120)
            if proc.returncode:
                raise RuntimeError(agent + " MCP registration failed (exit " + str(proc.returncode) + ")")
        if not matches(read_entry(agent)):
            raise RuntimeError("could not verify the native workbench-dev entry for " + agent)
        print(agent + " registered", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in AGENTS:
        parser.add_argument("--" + name, type=Path)
    install({k: v for k, v in vars(parser.parse_args()).items() if v is not None})
