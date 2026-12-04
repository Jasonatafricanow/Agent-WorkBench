"""Manual owner enrollment of locally generated device/client credentials."""
import json
import re
from uuid import UUID

from .errors import Forbidden, InvalidOperation, NotFound
from .executors import REPORT_WORK_CLASS, register_digest
from .profiles import DelegationProfileAdmin
from .storage import read_snapshot, utc_now, write_transaction
from .task_service import SqliteTaskService

FORMAT = "workbench-device-v1"
NAMES = {"codex": "Codex", "claude": "Claude Code", "agy": "Antigravity (agy)"}


def _owner(conn, actor):
    row = conn.execute("""SELECT 1 FROM workspaces w JOIN memberships m ON m.workspace_id=w.id AND m.principal_id=w.owner_id
        JOIN principals p ON p.id=w.owner_id WHERE w.id=? AND w.owner_id=? AND m.role='owner' AND m.active=1
        AND p.kind='human' AND p.active=1""", (actor.workspace_id, actor.principal_id)).fetchone()
    if not row or actor.source not in ("owner", "cli"):
        raise Forbidden("设备注册需要工作台主人权限")


def _receipt(conn, ws, key):
    row = conn.execute("SELECT result_json FROM command_receipts WHERE workspace_id=? AND idempotency_key=?", (ws, key)).fetchone()
    return json.loads(row[0]) if row else None


def _project(conn, tasks, owner, evidence):
    key = "coding-progress:project:v1"
    receipt = _receipt(conn, owner.workspace_id, key)
    if not receipt:
        receipt = tasks.apply(actor=owner, idempotency_key=key, _connection=conn, operations=[
            dict(op="create_project", title="开发进度", goal="汇总 Codex、Claude Code 和 agy 的开发进展", **evidence)])
    return receipt[0]["project_id"]


def enroll(database, owner, request, *, selected=None, label=None, adopt_legacy=False):
    if not isinstance(request, dict) or request.get("format") != FORMAT:
        raise InvalidOperation("请粘贴设备生成的注册申请")
    try:
        device = str(UUID(str(request["device_id"])))
    except (KeyError, ValueError):
        raise InvalidOperation("设备 ID 必须是 UUID") from None
    label = label or request.get("label")
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 64 or not label.isprintable():
        raise InvalidOperation("设备名需要 1 至 64 个可打印字符")
    label = label.strip()
    clients = request.get("clients")
    if not isinstance(clients, dict) or not 1 <= len(clients) <= 32:
        raise InvalidOperation("一份申请需要 1 至 32 个客户端")
    if any(not isinstance(k, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", k) or not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v)
           for k, v in clients.items()) or len(set(clients.values())) != len(clients):
        raise InvalidOperation("每个客户端需要独立的凭据指纹")
    chosen = set(clients) if selected is None else set(selected)
    if not chosen or not chosen <= clients.keys():
        raise InvalidOperation("请从这份申请中选择客户端")
    ws = owner.workspace_id
    tasks = SqliteTaskService(database)
    evidence = dict(evidence_type="explicit_user", reason="接入开发 Agent，在工作台同步开发进度", source_ref="workbench:coding-progress")
    with write_transaction(database) as c:
        _owner(c, owner)
        row = c.execute("SELECT workspace_id,label,revoked_at FROM coding_devices WHERE id=?", (device,)).fetchone()
        if row and (row[0] != ws or row[1] != label or row[2]):
            raise InvalidOperation("此设备 ID 已绑定其他注册信息或已停用")
        c.execute("INSERT OR IGNORE INTO coding_devices(id,workspace_id,label,created_at) VALUES(?,?,?,?)", (device, ws, label, utc_now()))
        profile = c.execute("SELECT id FROM delegation_profiles WHERE workspace_id=? AND work_class=? AND status='active'",
                            (ws, REPORT_WORK_CLASS)).fetchone()
        if not profile:
            DelegationProfileAdmin(database).publish(owner=owner, work_class=REPORT_WORK_CLASS,
                max_autonomy_level="agent_supervised", allowed_actions=[], _connection=c)
        project = _project(c, tasks, owner, evidence)
        for client in sorted(chosen):
            fingerprint = clients[client]
            bound = c.execute("SELECT workspace_id,principal_id FROM executor_bindings WHERE token_hash=?", (fingerprint,)).fetchone()
            old = c.execute("""SELECT d.principal_id,m.active FROM coding_device_clients d JOIN memberships m
                ON m.workspace_id=d.workspace_id AND m.principal_id=d.principal_id WHERE d.device_id=? AND d.client=?""",
                (device, client)).fetchone()
            if old:
                if not old[1] or not bound or tuple(bound) != (ws, old[0]):
                    raise InvalidOperation("此客户端已停用或凭据指纹不同")
                continue
            name = f"{NAMES.get(client, client)} · {label} [{device[:8]}]"
            if bound:
                legacy = _receipt(c, ws, "coding-progress:card:v1:" + client) if adopt_legacy else None
                if (not legacy or client not in NAMES or tuple(bound) != (ws, client)
                        or c.execute("SELECT 1 FROM coding_device_clients WHERE principal_id=?", (client,)).fetchone()
                        or c.execute("SELECT 1 FROM memberships WHERE principal_id=? AND workspace_id!=?", (client, ws)).fetchone()):
                    raise InvalidOperation("该凭据已绑定其他执行人")
                principal = client
                card, assignment = legacy[0]["task_id"], legacy[1]["wake_event_id"]
                c.execute("UPDATE principals SET display_name=? WHERE id=?", (name, principal))
            else:
                principal = f"device-{device}-{client}"
                if c.execute("SELECT 1 FROM principals WHERE id=?", (principal,)).fetchone():
                    raise InvalidOperation("执行人 ID 已被占用")
                register_digest(database, ws, principal, name, fingerprint, connection=c)
                result = tasks.apply(actor=owner, idempotency_key="coding-device:" + principal, _connection=c, operations=[
                    dict(op="create_task", ref="card", title=name + " 开发进度", project_id=project, state="READY", **evidence),
                    dict(op="assign_responsibility", task_id="$card", executor_id=principal, work_class=REPORT_WORK_CLASS,
                         autonomy_level="agent_supervised", allowed_actions=[], **evidence)])
                card, assignment = result[0]["task_id"], result[1]["wake_event_id"]
            c.execute("INSERT INTO coding_device_clients VALUES(?,?,?,?,?,?)", (ws, device, client, principal, card, assignment))
    return device


def inventory(database, owner):
    with read_snapshot(database) as c:
        _owner(c, owner)
        return [dict(r) for r in c.execute("""SELECT d.id,d.label,d.revoked_at,k.client,k.principal_id,k.card_id,m.active
            FROM coding_devices d JOIN coding_device_clients k ON k.device_id=d.id
            JOIN memberships m ON m.workspace_id=k.workspace_id AND m.principal_id=k.principal_id
            WHERE d.workspace_id=? ORDER BY d.label,d.id,k.client""", (owner.workspace_id,))]


def legacy_clients(database, owner):
    with read_snapshot(database) as c:
        _owner(c, owner)
        return [NAMES[r[0]] for r in c.execute("""SELECT b.principal_id FROM executor_bindings b
            JOIN command_receipts x ON x.workspace_id=b.workspace_id AND x.idempotency_key='coding-progress:card:v1:'||b.principal_id
            WHERE b.workspace_id=? AND NOT EXISTS (SELECT 1 FROM coding_device_clients k
                WHERE k.workspace_id=b.workspace_id AND k.principal_id=b.principal_id) ORDER BY b.principal_id""",
            (owner.workspace_id,)) if r[0] in NAMES]


def manifest(database, owner, device):
    with read_snapshot(database) as c:
        _owner(c, owner)
        row = c.execute("SELECT label FROM coding_devices WHERE workspace_id=? AND id=? AND revoked_at IS NULL",
                        (owner.workspace_id, device)).fetchone()
        if not row:
            raise NotFound("没有可配置的设备")
        rows = c.execute("""SELECT k.client,k.principal_id,k.card_id,k.assignment_id,b.token_hash,t.project_id
            FROM coding_device_clients k JOIN executor_bindings b ON b.workspace_id=k.workspace_id AND b.principal_id=k.principal_id
            JOIN memberships m ON m.workspace_id=k.workspace_id AND m.principal_id=k.principal_id JOIN tasks t ON t.id=k.card_id
            WHERE k.device_id=? AND k.workspace_id=? AND m.active=1 ORDER BY k.client""", (device, owner.workspace_id)).fetchall()
        if not rows:
            raise NotFound("这台设备没有已启用的客户端")
        return {"format": FORMAT, "device_id": device, "label": row[0], "workspace": owner.workspace_id,
                "project": rows[0]["project_id"], "clients": {r["client"]:
                    dict(principal=r["principal_id"], card=r["card_id"], assignment=r["assignment_id"], sha256=r["token_hash"])
                    for r in rows}}


def revoke(database, owner, device, client=None):
    with write_transaction(database) as c:
        _owner(c, owner)
        ws = owner.workspace_id
        ids = c.execute("""SELECT principal_id FROM coding_device_clients WHERE workspace_id=? AND device_id=?
            AND (? IS NULL OR client=?)""", (ws, device, client, client)).fetchall()
        if not ids:
            raise NotFound("未找到此设备或客户端")
        now = utc_now()
        c.executemany("UPDATE memberships SET active=0 WHERE workspace_id=? AND principal_id=?", [(ws, r[0]) for r in ids])
        c.executemany(
            "UPDATE memory_context_grants SET revoked_at=COALESCE(revoked_at,?) WHERE workspace_id=? AND actor_principal_id=?",
            [(now, ws, r[0]) for r in ids],
        )
        if client is None:
            c.execute("UPDATE coding_devices SET revoked_at=COALESCE(revoked_at,?) WHERE id=? AND workspace_id=?", (now, device, ws))
