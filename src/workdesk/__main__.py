"""Operator CLI: `python -m workdesk <command>`.

Trusted bootstrap only (identities, owner profiles); the Agent never reaches it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .contracts import ActorContext
from .identity import bind_identity
from .profiles import DelegationProfileAdmin
from .scheduler import fire_due
from .storage import migrate, utc_now, write_transaction


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="workdesk")
    p.add_argument("--db", default=os.environ.get("WORKBENCH_DB", "workbench.sqlite"))
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate")
    m.add_argument("--backup")
    b = sub.add_parser("bootstrap", help="create workspace, owner and agent principals")
    b.add_argument("--workspace", required=True)
    b.add_argument("--title", required=True)
    b.add_argument("--timezone", default="Asia/Shanghai")
    b.add_argument("--mode", choices=["solo", "team", "org"], default="org",
                   help="workspace governance mode (solo, team, or org)")
    b.add_argument("--owner", required=True)
    b.add_argument("--owner-name", required=True)
    b.add_argument("--agent", required=True)
    b.add_argument("--agent-name", required=True)
    sm = sub.add_parser("set-mode", help="switch workspace governance mode and/or review/loop policy")
    sm.add_argument("--workspace", required=True)
    sm.add_argument("--mode", choices=["solo", "team", "org"], default=None)
    sm.add_argument("--review-policy-json", default=None, help="JSON object overriding review_policy fields")
    sm.add_argument("--loop-policy-json", default=None, help="JSON object overriding loop_policy fields")
    mem = sub.add_parser("add-member")
    mem.add_argument("--workspace", required=True)
    mem.add_argument("--principal", required=True)
    mem.add_argument("--name", required=True)
    mem.add_argument("--kind", choices=["human", "agent", "service"], default="human")
    mem.add_argument("--role", choices=["owner", "editor", "requester", "viewer", "scheduler"], required=True)
    ex = sub.add_parser("register-executor", help="bind a dedicated agent runtime to its task inbox")
    for flag in ("--workspace", "--principal", "--name", "--token-file"):
        ex.add_argument(flag, required=True)
    i = sub.add_parser("bind-identity")
    for flag in ("--provider", "--bot-id", "--external-user-id", "--principal"):
        i.add_argument(flag, required=True)
    pr = sub.add_parser("publish-profile", help="owner publishes a delegation profile from a JSON file")
    pr.add_argument("--workspace", required=True)
    pr.add_argument("--owner", required=True)
    pr.add_argument("--file", required=True)
    g = sub.add_parser("grant-memory", help="owner grants a member read/write on the workspace's work memory")
    g.add_argument("--workspace", required=True)
    g.add_argument("--principal", required=True)
    g.add_argument("--by", required=True, help="granting owner principal")
    g.add_argument("--capability", choices=["memory.read", "memory.write"], action="append", required=True)
    ge = sub.add_parser("grant-executor", help="owner grants (or revokes) an executor a capability such as audit_read")
    ge.add_argument("--workspace", required=True)
    ge.add_argument("--principal", required=True)
    ge.add_argument("--by", required=True, help="granting owner principal")
    ge.add_argument("--capability", choices=["audit_read"], required=True)
    ge.add_argument("--revoke", action="store_true")
    sub.add_parser("fire-timers")
    ic = sub.add_parser("import-csv", help="import a monthly export (CSV) and reconcile it with the task pool")
    ic.add_argument("--workspace", required=True)
    ic.add_argument("--principal", required=True)
    ic.add_argument("--source", required=True)
    ic.add_argument("--period", required=True)
    ic.add_argument("--file", required=True)
    ic.add_argument("--map", default="{}", help='column renames, e.g. {"案号":"external_key","官方期限":"official_due_local"}')
    sb = sub.add_parser("set-briefs", help="owner batch-updates 4-item boss briefs on deliverables from a JSON file")
    sb.add_argument("--workspace", required=True)
    sb.add_argument("--principal", required=True)
    sb.add_argument("--file", required=True)
    ro = sub.add_parser("retire-obsolete", help="owner batch-merges/supersedes obsolete pending tasks without waking Agents")
    ro.add_argument("--workspace", required=True)
    ro.add_argument("--principal", required=True)
    ro.add_argument("--file", required=True)
    ra = sub.add_parser("reassign-executor", help="owner reassigns a task to another active executor and dispatches wake")
    ra.add_argument("--workspace", required=True)
    ra.add_argument("--principal", required=True)
    ra.add_argument("--task-id", required=True)
    ra.add_argument("--executor-id", required=True)
    ra.add_argument("--reason", default="原执行器不可用，切流至可用执行器继续执行")
    bk = sub.add_parser("backup")
    bk.add_argument("--to", required=True)
    sub.add_parser("verify", help="integrity/restore check of a database file")
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8790)
    disp = sub.add_parser("dispatch-outbox", help="drain delivery_outbox and flush Mind-Runtime callbacks")
    disp.add_argument("--once", action="store_true", help="run a single claim/settle/flush cycle and exit")
    disp.add_argument("--interval-seconds", type=float, default=5.0, help="poll interval when running continuously")
    disp.add_argument("--workspace", default=None)
    disp.add_argument("--url", default=None)
    pat = sub.add_parser("patrol", help="patrol active executor runs and intervene on loops/stalls")
    pat.add_argument("--workspace", default=None)
    pat.add_argument("--dry-run", action="store_true")
    pat.add_argument("--idle-seconds", type=int, default=900)
    pat.add_argument("--repeat-threshold", type=int, default=5)
    cp = sub.add_parser("cred-proxy", help="run NAS-side credential-injecting reverse proxy for executors")
    cp.add_argument("--config", required=True, help="path to 0600 JSON route config")
    cp.add_argument("--bind", default="127.0.0.1:8795", help="bind address host:port (default 127.0.0.1:8795)")
    a = p.parse_args(argv)

    if a.cmd == "migrate":
        print(json.dumps({"applied": migrate(a.db, backup_to=a.backup)}))
    elif a.cmd == "bootstrap":
        migrate(a.db)
        now = utc_now()
        with write_transaction(a.db) as c:
            c.execute("INSERT OR IGNORE INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                      (a.owner, a.owner_name, "human", now))
            c.execute("INSERT OR IGNORE INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                      (a.agent, a.agent_name, "agent", now))
            c.execute(
                "INSERT OR IGNORE INTO workspaces(id,title,owner_id,timezone,created_at,governance_mode) VALUES(?,?,?,?,?,?)",
                (a.workspace, a.title, a.owner, a.timezone, now, a.mode),
            )
            c.execute("UPDATE workspaces SET governance_mode=? WHERE id=?", (a.mode, a.workspace))
            c.executemany("INSERT OR IGNORE INTO memberships(workspace_id,principal_id,role) VALUES(?,?,?)",
                          [(a.workspace, a.owner, "owner"), (a.workspace, a.agent, "editor")])
            # Owner and the work Agent may use the workspace's work memory; nobody else by default.
            for who in (a.owner, a.agent):
                for cap in ("memory.read", "memory.write"):
                    c.execute("""INSERT OR IGNORE INTO memory_context_grants(workspace_id,actor_principal_id,memory_user_id,
                                   capability,granted_by_principal_id,grant_source_ref,created_at) VALUES(?,?,?,?,?,?,?)""",
                              (a.workspace, who, f"workbench:{a.workspace}", cap, a.owner, "bootstrap", now))
        print("ok")
    elif a.cmd == "set-mode":
        from .policy import set_workspace_policy
        migrate(a.db)
        pol = set_workspace_policy(
            a.db, a.workspace, governance_mode=a.mode, review_policy=a.review_policy_json,
            loop_policy=a.loop_policy_json,
        )
        print(json.dumps(pol.to_dict(), ensure_ascii=False, indent=2))
    elif a.cmd == "add-member":
        with write_transaction(a.db) as c:
            c.execute("INSERT OR IGNORE INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                      (a.principal, a.name, a.kind, utc_now()))
            c.execute("INSERT OR REPLACE INTO memberships(workspace_id,principal_id,role,active) VALUES(?,?,?,1)",
                      (a.workspace, a.principal, a.role))
        print("ok")
    elif a.cmd == "register-executor":
        from pathlib import Path
        from .executors import register
        register(a.db, a.workspace, a.principal, a.name, Path(a.token_file).read_text(encoding="utf-8").strip())
        print("ok")
    elif a.cmd == "bind-identity":
        bind_identity(a.db, provider=a.provider, bot_id=a.bot_id, external_user_id=a.external_user_id,
                      principal_id=a.principal)
        print("ok")
    elif a.cmd == "publish-profile":
        spec = json.loads(open(a.file, encoding="utf-8").read())
        owner = ActorContext(a.workspace, a.owner, "owner", "cli")
        print(json.dumps(DelegationProfileAdmin(a.db).publish(owner=owner, **spec), ensure_ascii=False))
    elif a.cmd == "grant-memory":
        with write_transaction(a.db) as c:
            role = c.execute("SELECT role FROM memberships WHERE workspace_id=? AND principal_id=? AND active=1",
                             (a.workspace, a.by)).fetchone()
            if role is None or role[0] != "owner":
                print("only the workspace owner may grant memory access", file=sys.stderr)
                return 2
            for cap in a.capability:
                c.execute("""INSERT OR REPLACE INTO memory_context_grants(workspace_id,actor_principal_id,memory_user_id,
                               capability,granted_by_principal_id,grant_source_ref,created_at,revoked_at)
                             VALUES(?,?,?,?,?,?,?,NULL)""",
                          (a.workspace, a.principal, f"workbench:{a.workspace}", cap, a.by, "cli", utc_now()))
        print("ok")
    elif a.cmd == "grant-executor":
        from .audit_query import grant
        print(json.dumps(grant(a.db, workspace=a.workspace, principal=a.principal, capability=a.capability,
                               granted_by=a.by, source_ref="cli", now=utc_now(), revoke=a.revoke)))
    elif a.cmd == "import-csv":
        from .imports import import_rows, rows_from_csv
        rows = rows_from_csv(open(a.file, encoding="utf-8-sig").read(), json.loads(a.map))
        actor = ActorContext(a.workspace, a.principal, "owner", "cli")
        print(json.dumps(import_rows(a.db, actor=actor, source_name=a.source, period=a.period, rows=rows),
                         ensure_ascii=False, indent=1))
    elif a.cmd == "set-briefs":
        from .task_service import SqliteTaskService
        migrate(a.db)
        entries = json.loads(open(a.file, encoding="utf-8").read())
        actor = ActorContext(a.workspace, a.principal, "owner", "cli")
        svc = SqliteTaskService(a.db)
        updated = []
        for idx, item in enumerate(entries, 1):
            did = str(item["deliverable_id"]).strip()
            res = svc.apply(
                actor=actor,
                idempotency_key=f"cli:set-brief:{did}:{utc_now()}:{idx}",
                operations=[{
                    "op": "update_deliverable_brief",
                    "deliverable_id": did,
                    "boss_why": str(item.get("boss_why") or "").strip(),
                    "boss_what": str(item.get("boss_what") or "").strip(),
                    "boss_blocker": str(item.get("boss_blocker") or "").strip(),
                    "boss_verify": str(item.get("boss_verify") or "").strip(),
                    "reason": str(item.get("reason") or "手工补全老板简报").strip(),
                    "evidence_type": "explicit_user",
                    "source_ref": "cli:set-briefs",
                }],
            )[0]
            updated.append(res["deliverable_id"])
        print(json.dumps({"updated_count": len(updated), "deliverable_ids": updated}, ensure_ascii=False))
    elif a.cmd == "retire-obsolete":
        from .storage import connect
        from .task_service import SqliteTaskService
        migrate(a.db)
        entries = json.loads(open(a.file, encoding="utf-8").read())
        actor = ActorContext(a.workspace, a.principal, "owner", "cli")
        svc = SqliteTaskService(a.db)
        retired = []
        for idx, item in enumerate(entries, 1):
            tid = str(item["task_id"]).strip()
            mode = str(item.get("action") or "supersede").strip()
            reason = str(item.get("reason") or "已由后续版本覆盖归档").strip()
            with connect(a.db) as conn:
                trow = conn.execute(
                    "SELECT version, state FROM tasks WHERE workspace_id=? AND id=?", (a.workspace, tid)
                ).fetchone()
            if trow is None or trow["state"] in ("DONE", "CANCELLED"):
                continue
            if mode == "merge" and item.get("target_task_id"):
                op_item = {
                    "op": "merge_tasks", "task_id": tid, "expected_version": trow["version"],
                    "target_task_id": str(item["target_task_id"]).strip(), "retire_deliverables": True,
                    "reason": reason, "evidence_type": "explicit_user", "source_ref": "cli:retire-obsolete",
                }
            else:
                op_item = {
                    "op": "supersede_task", "task_id": tid, "expected_version": trow["version"],
                    "reason": reason, "evidence_type": "explicit_user", "source_ref": "cli:retire-obsolete",
                }
            svc.apply(actor=actor, idempotency_key=f"cli:retire:{tid}:{utc_now()}:{idx}", operations=[op_item])
            retired.append({"task_id": tid, "action": mode})
        print(json.dumps({"retired_count": len(retired), "items": retired}, ensure_ascii=False))
    elif a.cmd == "reassign-executor":
        from .executors import REPORT_WORK_CLASS
        from .storage import connect
        from .task_service import SqliteTaskService
        migrate(a.db)
        with connect(a.db) as conn:
            trow = conn.execute("SELECT version, state FROM tasks WHERE workspace_id=? AND id=?", (a.workspace, a.task_id)).fetchone()
        if trow is None:
            print("task not found", file=sys.stderr)
            return 2
        actor = ActorContext(a.workspace, a.principal, "owner", "cli")
        svc = SqliteTaskService(a.db)
        res = svc.apply(
            actor=actor,
            idempotency_key=f"cli:reassign:{a.task_id}:{a.executor_id}:{utc_now()}",
            operations=[{
                "op": "assign_responsibility",
                "task_id": a.task_id,
                "expected_version": trow["version"],
                "executor_id": a.executor_id,
                "work_class": REPORT_WORK_CLASS,
                "autonomy_level": "agent_supervised",
                "allowed_actions": [],
                "reason": a.reason,
                "evidence_type": "explicit_user",
                "source_ref": "cli:reassign-executor",
            }],
        )[0]
        print(json.dumps(res, ensure_ascii=False))
    elif a.cmd == "backup":
        from .storage import backup
        print(backup(a.db, a.to))
    elif a.cmd == "verify":
        from .storage import verify
        print(json.dumps(verify(a.db), ensure_ascii=False, indent=1))
    elif a.cmd == "fire-timers":
        print(json.dumps(fire_due(a.db, now=utc_now()), ensure_ascii=False))
    elif a.cmd == "serve":
        from .http_api import WorkbenchApp, serve
        from .life import LifeStateAdapter
        migrate(a.db)
        req_tokens = {}
        for item in os.environ.get("WORKBENCH_REQUESTER_TOKENS", "").split(","):
            pid, sep, tok = item.partition(":")
            if sep and pid.strip() and tok.strip():
                req_tokens[pid.strip()] = tok.strip()
        _mrmem_mode = os.environ.get("WORKBENCH_MRMEM_API_MODE", "").strip().lower()
        _is_truespan = _mrmem_mode in ("truespan_v41", "truespan", "v4.1", "v41")
        _mrmem_url = (
            os.environ.get("MRMEM_TRUESPAN_URL") or os.environ.get("MRMEM_URL")
            if _is_truespan
            else os.environ.get("MRMEM_URL")
        )
        _mrmem_token = (
            os.environ.get("MRMEM_TRUESPAN_TOKEN")
            or os.environ.get("MRMEM_TOKEN")
            or os.environ.get("VECTOR_TOKEN")
            if _is_truespan
            else (os.environ.get("MRMEM_TOKEN") or os.environ.get("VECTOR_TOKEN"))
        )
        app = WorkbenchApp(a.db, host_token=os.environ.get("WORKBENCH_HOST_TOKEN", ""),
                           dashboard_token=os.environ.get("WORKBENCH_DASHBOARD_TOKEN"),
                           dashboard_workspace=os.environ.get("WORKBENCH_DASHBOARD_WORKSPACE"),
                           dashboard_principal=os.environ.get("WORKBENCH_DASHBOARD_PRINCIPAL"),
                           life_adapter=LifeStateAdapter.from_env(a.db),
                           status_token=os.environ.get("WORKBENCH_STATUS_TOKEN"),
                           owner_token=os.environ.get("WORKBENCH_OWNER_TOKEN"),
                           companion_token=os.environ.get("WORKBENCH_COMPANION_TOKEN"),
                           companion_bot_id=os.environ.get("WORKBENCH_COMPANION_BOT_ID", "companion"),
                           requester_tokens=req_tokens,
                           mrmem_url=_mrmem_url,
                           mrmem_token=_mrmem_token)
        serve(app, host=a.host, port=a.port)
    elif a.cmd == "dispatch-outbox":
        from .outbox_dispatcher import run_dispatcher
        return run_dispatcher(
            once=bool(a.once),
            interval_seconds=a.interval_seconds,
            wb_url=a.url,
            workspace=a.workspace,
        )
    elif a.cmd == "patrol":
        from .patrol import patrol_all_workspaces, patrol_workspace
        if a.workspace:
            res = patrol_workspace(
                a.db, a.workspace, now=utc_now(),
                idle_threshold_s=a.idle_seconds,
                repeat_threshold=a.repeat_threshold,
                auto_intervene=not a.dry_run,
            )
        else:
            res = patrol_all_workspaces(
                a.db, now=utc_now(),
                idle_threshold_s=a.idle_seconds,
                repeat_threshold=a.repeat_threshold,
                auto_intervene=not a.dry_run,
            )
        print(json.dumps(res, ensure_ascii=False, indent=1))
    elif a.cmd == "cred-proxy":
        from .cred_proxy import serve_cred_proxy
        migrate(a.db)
        serve_cred_proxy(a.db, a.config, bind=a.bind)
    return 0


if __name__ == "__main__":
    sys.exit(main())
