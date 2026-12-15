"""Launch the configured native MCP commands and verify each one's live WorkBench inbox."""
import json
import queue
import subprocess
import threading

from bridge import AGENTS, principals, settings
from install_clients import read_entry


EXPECTED_TOOLS = {
    "my_assignments",
    "list_agents",
    "accept_assignment",
    "resume_my_task",
    "report_progress",
    "save_checkpoint",
    "handoff_task",
    "delegate_task",
    "ask_human",
    "request_approval",
    "submit_deliverable",
    "work_memory_search",
    "work_memory_write",
    "task_query",
    "propose_ops",
    "apply_approved_ops",
}

EXPECTED_REVIEWER_TOOLS = {
    "my_assignments",
    "accept_assignment",
    "task_query",
    "work_memory_search",
    "submit_review",
}


def verify(agent, card=None, *, server_name="workbench-dev"):
    entry = read_entry(agent, server_name=server_name)
    if not entry:
        raise RuntimeError(f"missing {server_name} MCP entry for {agent}")
    proc = subprocess.Popen([entry["command"], *entry["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, encoding="utf-8", text=True)
    messages = queue.Queue()

    def reader():
        for line in proc.stdout:
            messages.put(json.loads(line))
        messages.put(None)

    threading.Thread(target=reader, daemon=True).start()
    def send(method, params, number=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if number is not None:
            msg["id"] = number
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        if number is not None:
            while True:
                response = messages.get(timeout=25)
                if response is None or "error" in response:
                    raise RuntimeError("MCP failed at " + method)
                if response.get("id") == number:
                    return response["result"]
    try:
        send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "workbench-check", "version": "1"}}, 1)
        send("notifications/initialized", {})
        tool_defs = send("tools/list", {}, 2)["tools"]
        tools = {t["name"] for t in tool_defs}
        expected = EXPECTED_REVIEWER_TOOLS if agent == "reviewer" else EXPECTED_TOOLS
        if tools != expected:
            raise RuntimeError(f"unexpected WorkBench tool list for {agent}: {sorted(tools)}")
        if agent != "reviewer":
            sd_props = (next(t for t in tool_defs if t["name"] == "submit_deliverable").get("inputSchema") or {}).get("properties", {})
            for req_prop in ("kind", "executor_model"):
                if req_prop not in sd_props:
                    raise RuntimeError(f"submit_deliverable missing {req_prop!r} for {agent}")
        result = send("tools/call", {"name": "my_assignments", "arguments": {}}, 3)
        if result.get("isError") or (card and card not in json.dumps(result)):
            raise RuntimeError("client cannot read its assigned progress card")
        label = "own card verified" if card else "read-only reviewer inbox verified"
        print(agent, f"{len(tools)} tools, {label}", flush=True)
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


if __name__ == "__main__":
    cfg = settings()
    cards = cfg.get("cards") or {}
    for agent in sorted(cards.keys() & AGENTS.keys()):
        verify(agent, cards[agent])
    if "reviewer" in principals(cfg):
        verify("reviewer", None, server_name="workbench-review")
