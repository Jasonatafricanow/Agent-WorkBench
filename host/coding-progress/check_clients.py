"""Launch the configured native MCP commands and verify each one's live WorkBench inbox."""
import json
import queue
import subprocess
import threading

from bridge import AGENTS, settings
from install_clients import read_entry


EXPECTED_TOOLS = {
    "my_assignments",
    "list_agents",
    "accept_assignment",
    "report_progress",
    "save_checkpoint",
    "handoff_task",
    "delegate_task",
    "ask_human",
    "request_approval",
    "submit_deliverable",
    "work_memory_search",
    "work_memory_write",
}


def verify(agent, card):
    entry = read_entry(agent)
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
        tools = {t["name"] for t in send("tools/list", {}, 2)["tools"]}
        if tools != EXPECTED_TOOLS:
            raise RuntimeError(f"unexpected WorkBench tool list: {sorted(tools)}")
        result = send("tools/call", {"name": "my_assignments", "arguments": {}}, 3)
        if result.get("isError") or card not in json.dumps(result):
            raise RuntimeError("client cannot read its assigned progress card")
        print(agent, f"{len(tools)} tools, own card verified", flush=True)
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


if __name__ == "__main__":
    cards = settings()["cards"]
    for agent in cards.keys() & AGENTS.keys():
        verify(agent, cards[agent])
