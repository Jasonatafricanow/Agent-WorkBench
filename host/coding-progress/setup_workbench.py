"""Create three scoped executor identities and standing development cards in an existing WorkBench."""
import argparse
import json
import os
import secrets
import shlex
import subprocess
from pathlib import Path

from bridge import AGENTS, state_dir


def bootstrap(data):
    """Run inside the WorkBench service. Rerunning reuses the same project, cards and assignments."""
    from workdesk import ActorContext, DelegationProfileAdmin, SqliteTaskService
    from workdesk.executors import REPORT_WORK_CLASS, register
    from workdesk.storage import read_snapshot

    database, workspace = "/data/workbench.sqlite", data["workspace"]
    names = {"codex": "Codex", "claude": "Claude Code", "agy": "Antigravity (agy)"}
    if set(data["tokens"]) != set(names):
        raise ValueError("expected the three coding clients")
    with read_snapshot(database) as conn:
        owner_id = conn.execute("SELECT owner_id FROM workspaces WHERE id=?", (workspace,)).fetchone()[0]
        profile = conn.execute("SELECT max_autonomy_level,allowed_actions_json FROM delegation_profiles "
                               "WHERE workspace_id=? AND work_class=? AND status='active'", (workspace, REPORT_WORK_CLASS)).fetchone()
        for principal in names:
            existing = conn.execute("SELECT display_name,kind FROM principals WHERE id=?", (principal,)).fetchone()
            if existing and tuple(existing) != (names[principal], "agent"):
                raise ValueError("identity already in use: " + principal)
    owner = ActorContext(workspace, owner_id, "owner", "cli")
    if profile is None:
        DelegationProfileAdmin(database).publish(owner=owner, work_class=REPORT_WORK_CLASS, max_autonomy_level="agent_supervised",
                                                 allowed_actions=[])
    elif profile[0] != "agent_supervised" or json.loads(profile[1]) != []:
        raise ValueError("existing reporting profile differs")
    tasks = SqliteTaskService(database)
    evidence = dict(evidence_type="explicit_user", reason="接入开发 Agent，在工作台同步开发进度", source_ref="workbench:coding-progress")
    project = tasks.apply(actor=owner, idempotency_key="coding-progress:project:v1", operations=[
        dict(op="create_project", title="开发进度", goal="汇总 Codex、Claude Code 和 agy 的开发进展", **evidence)])[0]["project_id"]
    assignments, cards = {}, {}
    for agent, name in names.items():
        register(database, workspace, agent, name, data["tokens"][agent])
        results = tasks.apply(actor=owner, idempotency_key="coding-progress:card:v1:" + agent, operations=[
            dict(op="create_task", ref="card", title=name + " 开发进度", project_id=project, state="READY", **evidence),
            dict(op="assign_responsibility", task_id="$card", executor_id=agent, work_class=REPORT_WORK_CLASS,
                 autonomy_level="agent_supervised", allowed_actions=[], **evidence)])
        cards[agent], assignments[agent] = results[0]["task_id"], results[1]["wake_event_id"]
    return {"project": project, "cards": cards, "assignments": assignments}


def configure(target, identity, workspace, roots):
    import inspect
    import win32crypt
    base = state_dir()
    base.mkdir(exist_ok=True, parents=True)
    path = base / "settings.json"
    ssh = {"target": target, "identity_file": str(identity.resolve(strict=True)), "port": 8790}
    existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if existing.get("device_id"):
        raise ValueError("use device.py prepare/activate for an enrolled device")
    if existing and (existing.get("ssh") != ssh or existing.get("workspace") != workspace):
        raise ValueError("existing configuration belongs to a different WorkBench")
    tokens = {}
    for agent in AGENTS:
        file = base / (agent + ".dpapi")
        if not file.exists():
            secret = secrets.token_urlsafe(40).encode("ascii")
            blob = win32crypt.CryptProtectData(secret, "WorkBench " + agent, None, None, None, 0)
            with file.open("xb") as out:
                out.write(blob)
        tokens[agent] = win32crypt.CryptUnprotectData(file.read_bytes(), None, None, None, 0)[1].decode("ascii")
    code = "import json,sys\n" + inspect.getsource(bootstrap) + "\nprint(json.dumps(bootstrap(json.load(sys.stdin))))"
    command = "sudo -n docker exec -i workbench python -c " + shlex.quote(code)
    proc = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                           "-o", "ConnectTimeout=6", "-i", ssh["identity_file"], target, command], timeout=50, capture_output=True,
                          input=json.dumps({"workspace": workspace, "tokens": tokens}).encode())
    if proc.returncode:
        # Do not print transport payloads or tracebacks containing credential material.
        msg = proc.stderr.decode(errors="replace").splitlines()
        last = msg[-1][:180] if msg else "no diagnostic"
        if any(t in last for t in tokens.values()):
            last = "credential rejected"
        raise RuntimeError(last)
    result = json.loads(proc.stdout)
    doc = dict(result, ssh=ssh, workspace=workspace, roots=[str(r.resolve(strict=True)) for r in roots])
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    print(json.dumps({k: result[k] for k in ("project", "cards")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ssh-target", required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--root", type=Path, action="append", required=True)
    args = parser.parse_args()
    configure(args.ssh_target, args.identity, args.workspace, args.root)
