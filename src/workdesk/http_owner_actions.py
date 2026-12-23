"""Owner web forms, mobile API snapshots/actions, worktree orchestration, and HTTP helpers."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import struct
import uuid
import zlib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from . import executors, worktrees
from .contracts import ActorContext
from .dashboard_assets import safe_json_dict
from .errors import Forbidden, InvalidOperation, NotFound, WorkbenchError
from .identity import record_retract
from .insights import doing_stagnation
from .panel_base import base_path
from .runtime_bridge import HostOutcome
from .storage import connect, utc_now, write_transaction
from .task_service import latest_done_summary

MAX_OWNER_FILE_BYTES = 50 * 1024 * 1024  # Telegram Bot API sendDocument hard limit (50 MB)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")
_URL_RE = re.compile(r"https?://[^\s|<>\"')]+")

_WORKTREE_ACTION_LABELS = {
    "merge_ff": "快速合并 (FF)",
    "merge_squash": "Squash 合并",
    "prune": "安全清理",
    "discard": "强制丢弃工作树",
}

_WORKBENCH_ERROR_STATUS_BASE = {
    "NOT_FOUND": 404,
    "FORBIDDEN": 403,
    "VERSION_CONFLICT": 409,
    "IDEMPOTENCY_CONFLICT": 409,
}

_WORKBENCH_ERROR_STATUS_API = {
    **_WORKBENCH_ERROR_STATUS_BASE,
    "CONFLICT": 409,
    "delivery_dedupe_conflict": 409,
}

_PWA_ICON_CACHE: dict[int, bytes] = {}
_PWA_ICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    b'<rect width="512" height="512" rx="108" fill="#1F3A6B"/>'
    b'<rect x="74" y="92" width="364" height="328" rx="34" fill="#F8F7F3"/>'
    b'<rect x="74" y="92" width="28" height="328" rx="14" fill="#B1452E"/>'
    b'<rect x="138" y="152" width="246" height="34" rx="12" fill="#1F3A6B"/>'
    b'<rect x="138" y="218" width="196" height="26" rx="10" fill="#8A857A"/>'
    b'<rect x="138" y="274" width="224" height="26" rx="10" fill="#B9B1A0"/>'
    b'<circle cx="356" cy="348" r="34" fill="#B1452E"/>'
    b"</svg>"
)


def workbench_error_http_status(
    code: str, *, default: int = 422, include_conflict: bool = True
) -> int:
    table = _WORKBENCH_ERROR_STATUS_API if include_conflict else _WORKBENCH_ERROR_STATUS_BASE
    return table.get(code, default)


def _origin_hostname(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    host = urlparse(text).hostname if "://" in text else urlparse("//" + text).hostname
    return host.lower() if host else None


def _forwarded_hosts(forwarded_header: str) -> set[str]:
    hosts: set[str] = set()
    for item in forwarded_header.split(","):
        for seg in item.split(";"):
            k, sep, v = seg.strip().partition("=")
            if sep and k.strip().lower() == "host":
                h = _origin_hostname(v.strip().strip('"'))
                if h:
                    hosts.add(h)
    return hosts


def _is_allowed_origin(headers, origin: str | None, *, require_origin: bool = False) -> bool:
    """Same-host Origin check; rejects Origin: null, trusts forwarded headers only if configured."""
    if origin is None or not str(origin).strip():
        return not require_origin
    clean_origin = str(origin).strip()
    if clean_origin.lower() == "null":
        return False
    origin_host = _origin_hostname(clean_origin)
    if not origin_host:
        return False
    allowed: set[str] = set()
    trust_proxy = os.environ.get("WORKBENCH_TRUST_PROXY") == "1"
    host_headers = ("Host", "X-Forwarded-Host") if trust_proxy else ("Host",)
    for hdr_name in host_headers:
        raw = headers.get(hdr_name)
        if raw:
            allowed.update(h for part in raw.split(",") if (h := _origin_hostname(part)))
    if trust_proxy and (fwd := headers.get("Forwarded")):
        allowed.update(_forwarded_hosts(fwd))
    extra_env = os.environ.get("WORKBENCH_ALLOWED_ORIGINS", "")
    allowed.update(h for part in extra_env.split(",") if (h := _origin_hostname(part)))
    return origin_host in allowed


def _pwa_icon_png(size: int) -> bytes:
    """Pure-Python crisp WorkBench PNG icon (navy badge + warm paper card + vermilion accent)."""
    if size in _PWA_ICON_CACHE:
        return _PWA_ICON_CACHE[size]
    bg = (0x1F, 0x3A, 0x6B)
    paper = (0xF8, 0xF7, 0xF3)
    mark = (0xB1, 0x45, 0x2E)
    ink = (0x1F, 0x3A, 0x6B)
    muted = (0x8A, 0x85, 0x7A)
    rows = []
    for y in range(size):
        fy = y / size
        row = bytearray([0])
        for x in range(size):
            fx = x / size
            in_card = 0.14 <= fx <= 0.86 and 0.18 <= fy <= 0.82
            if not in_card:
                rgb = bg
            elif fx <= 0.21:
                rgb = mark
            elif 0.28 <= fx <= 0.76 and 0.29 <= fy <= 0.36:
                rgb = ink
            elif 0.28 <= fx <= 0.66 and 0.43 <= fy <= 0.48:
                rgb = muted
            elif 0.28 <= fx <= 0.72 and 0.54 <= fy <= 0.59:
                rgb = muted
            elif (fx - 0.70) ** 2 + (fy - 0.69) ** 2 <= 0.065**2:
                rgb = mark
            else:
                rgb = paper
            row.extend(rgb)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 6))
        + _chunk(b"IEND", b"")
    )
    _PWA_ICON_CACHE[size] = png
    return png


def _event_dict(event) -> dict[str, Any] | None:
    if event is None:
        return None
    fields = (
        "workspace_id",
        "event_id",
        "origin",
        "origin_event_id",
        "kind",
        "source_ref",
        "created_at",
        "task_id",
    )
    return {k: getattr(event, k) for k in fields}


def _safe_upload_filename(raw: str) -> str:
    base = Path(str(raw or "").replace("\\", "/")).name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "file.bin"
    if len(cleaned) > 120:
        stem, suf = os.path.splitext(cleaned)
        cleaned = stem[: max(1, 120 - len(suf))] + suf
    return cleaned


def _sanitize_executor_attachments(raw: Any) -> list[dict]:
    """HTTP /v1/executor/* callers must never pass host paths; keep only inline bytes_b64."""
    if not isinstance(raw, list):
        return []
    return [
        {k: item[k] for k in ("kind", "name", "bytes_b64") if k in item}
        for item in raw
        if isinstance(item, dict) and item.get("bytes_b64")
    ]


def _strip_base(raw_path: str) -> tuple[str, str]:
    """Strip WORKBENCH_BASE_PATH prefix if present; returns (internal_route, query)."""
    route, _, query = raw_path.partition("?")
    bp = base_path()
    if bp:
        if route == bp:
            route = "/"
        elif route.startswith(bp + "/"):
            route = route[len(bp) :]
    return route, query


# ----------------------------------------------------------------- owner worktree actions
def resolve_owner_actor(app: Any, workspace_id: str = "") -> ActorContext | None:
    ws = str(workspace_id or "").strip()
    if app.owner_actor is not None and (not ws or ws == app.owner_actor.workspace_id):
        return app.owner_actor
    with closing(connect(app.db)) as conn:
        if ws:
            row = conn.execute("SELECT id, owner_id FROM workspaces WHERE id=?", (ws,)).fetchone()
        else:
            row = conn.execute(
                "SELECT id, owner_id FROM workspaces ORDER BY rowid LIMIT 1"
            ).fetchone()
    if row is None or not row["owner_id"]:
        return None
    return ActorContext(str(row["id"]), str(row["owner_id"]), "owner", "owner")


def worktrees_request(app: Any, body: dict, *, now: str) -> dict:
    ws = str(body.get("workspace_id") or "").strip()
    requested_by = str(body.get("requested_by") or "").strip()
    source_prefix = "companion"
    if body.get("identity"):
        actor = app.actor(body)
        if actor.role != "owner":
            raise Forbidden("only owner may request worktree merge or prune")
        ws = ws or actor.workspace_id
        bot_id = str((body.get("identity") or {}).get("bot_id") or "companion").strip()
        source_prefix = f"companion:{bot_id}"
        if not requested_by:
            requested_by = f"{source_prefix}:{actor.principal_id}"
    act = str(body.get("action") or body.get("wt_action") or "").strip().lower()
    if act in ("accept_and_merge", "resume", "switch_host"):
        msg, detail = execute_owner_worktree_action(
            app,
            task_id=str(body.get("task_id") or ""),
            wt_action=act,
            host_id=str(body.get("host_id") or ""),
            deliverable_id=str(body.get("deliverable_id") or ""),
            merge_mode=str(body.get("merge_mode") or "merge_ff").strip().lower(),
            target_executor_id=str(body.get("target_executor_id") or ""),
            allow_unpushed_reset=bool(body.get("allow_unpushed_reset")),
            reason=str(body.get("reason") or ""),
            source_prefix=source_prefix,
            key=str(body.get("idempotency_key") or body.get("key") or ""),
            workspace_id=ws,
        )
        return {"message": msg, **detail}
    wt = worktrees.request_worktree_action(
        app.db,
        ws,
        task_id=str(body.get("task_id") or ""),
        action=act,
        host_id=str(body.get("host_id") or ""),
        requested_by=requested_by or "owner",
        reason=str(body.get("reason") or ""),
        now=now,
    )
    lbl = _WORKTREE_ACTION_LABELS.get(act, act)
    return {
        "message": f"已向 {wt['host_id']} 下发「{lbl}」指令（{wt['branch_name']}）",
        "worktree": wt,
    }


def auto_close_task_after_worktree_merge(app: Any, wt_row: dict[str, Any]) -> None:
    if wt_row.get("state") != "merged":
        return
    owner_actor = resolve_owner_actor(app, str(wt_row.get("workspace_id") or ""))
    if owner_actor is None:
        return
    ws = owner_actor.workspace_id
    tid = str(wt_row.get("task_id") or "").strip()
    if not tid:
        return
    with closing(connect(app.db)) as conn:
        trow = conn.execute(
            "SELECT state, version FROM tasks WHERE workspace_id=? AND id=?", (ws, tid)
        ).fetchone()
        if trow is None or trow["state"] in ("DONE", "CANCELLED"):
            return
        dlvs = conn.execute(
            """SELECT status, keep_open FROM deliverables
               WHERE workspace_id=? AND task_id=?
               ORDER BY updated_at DESC, rowid DESC""",
            (ws, tid),
        ).fetchall()
    if not dlvs:
        return
    latest = dlvs[0]
    latest_closable = latest["status"] == "ACCEPTED" and int(latest["keep_open"] or 0) == 0
    has_pending = any(r["status"] not in ("ACCEPTED", "REJECTED") for r in dlvs)
    if not latest_closable or has_pending:
        return
    head_tag = (wt_row.get("head_sha") or "merged")[:12]
    try:
        app.tasks.apply(
            actor=owner_actor,
            idempotency_key=f"wt-merged-close:{tid}:{head_tag}",
            operations=[
                {
                    "op": "transition",
                    "task_id": tid,
                    "expected_version": int(trow["version"]),
                    "to": "DONE",
                    "evidence_type": "verified_tool",
                    "source_ref": (
                        f"worktree:{wt_row.get('host_id', '')}:{wt_row.get('branch_name', '')}"
                    ),
                    "reason": f"Host ({wt_row.get('host_id')}) 已完成本地主干合并，自动结案",
                }
            ],
        )
    except WorkbenchError:
        return


def owner_wt_accept_and_merge(
    app: Any,
    *,
    owner_actor: ActorContext,
    clean_tid: str,
    clean_did: str,
    host_id: str,
    merge_mode: str,
    reason: str,
    source_prefix: str,
    eff_key: str,
    req_by: str,
    now: str,
) -> tuple[str, dict[str, Any]]:
    ws = owner_actor.workspace_id
    mode = merge_mode if merge_mode in ("merge_ff", "merge_squash") else "merge_ff"
    with closing(connect(app.db)) as conn:
        if clean_did:
            drow = conn.execute(
                """SELECT d.id, d.task_id, d.status, d.keep_open, t.version, t.state
                   FROM deliverables d
                   JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                   WHERE d.workspace_id=? AND d.id=?""",
                (ws, clean_did),
            ).fetchone()
        elif clean_tid:
            drow = conn.execute(
                """SELECT d.id, d.task_id, d.status, d.keep_open, t.version, t.state
                   FROM deliverables d
                   JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                   WHERE d.workspace_id=? AND d.task_id=?
                     AND d.status NOT IN ('ACCEPTED','REJECTED')
                   ORDER BY d.updated_at DESC LIMIT 1""",
                (ws, clean_tid),
            ).fetchone()
        else:
            drow = None
    if drow is not None:
        clean_tid = clean_tid or str(drow["task_id"])
        clean_did = str(drow["id"])
        base = {"evidence_type": "explicit_user", "source_ref": f"{source_prefix}:{eff_key}"}
        if drow["status"] != "ACCEPTED":
            app.tasks.apply(
                actor=owner_actor,
                idempotency_key=f"{source_prefix}:am:{eff_key}",
                operations=[
                    {
                        "op": "update_deliverable",
                        "deliverable_id": clean_did,
                        "task_id": clean_tid,
                        "expected_version": int(drow["version"]),
                        "status": "ACCEPTED",
                        "reason": reason or "主人确认签收并授权合并工作树",
                        **base,
                    }
                ],
            )
            app.sync_deliverable_decision_memory(
                owner_actor,
                deliverable_id=clean_did,
                task_id=clean_tid,
                decision="approved",
                reason=reason or "签收并授权合并工作树",
                idempotency_key=f"{source_prefix}:am-mem:{clean_did}:{eff_key}",
            )
    if not clean_tid:
        raise InvalidOperation("task_id or deliverable_id is required", field="task_id")
    wt = worktrees.request_worktree_action(
        app.db,
        ws,
        task_id=clean_tid,
        action=mode,
        host_id=host_id,
        requested_by=req_by,
        reason=reason or "主人点击签收并合并",
        now=now,
    )
    msg = (
        f"已签收并下发合并指令（{wt['branch_name']} -> "
        f"{wt['host_id']}，待合并后自动结案）"
    )
    return msg, {
        "worktree": wt,
        "deliverable_id": clean_did or None,
        "task_id": clean_tid,
    }


def _resolve_reassign_target(
    conn, ws: str, wt: dict | None, enrolled: dict[str, str], wt_action: str, target_id: str
) -> str:
    target = target_id.strip()
    if wt_action == "resume" and not target:
        if wt and wt.get("executor_id") and wt["executor_id"] in enrolled:
            return str(wt["executor_id"])
        if wt and wt.get("host_id"):
            wt_host = str(wt["host_id"]).lower()
            for eid in enrolled:
                if worktrees.resolve_executor_host_id(conn, ws, eid).lower() == wt_host:
                    return eid
    return target


def owner_wt_reassign(
    app: Any,
    *,
    owner_actor: ActorContext,
    clean_tid: str,
    wt_action: str,
    host_id: str,
    target_executor_id: str,
    allow_unpushed_reset: bool,
    reason: str,
    source_prefix: str,
    eff_key: str,
    now: str,
) -> tuple[str, dict[str, Any]]:
    ws = owner_actor.workspace_id
    if not clean_tid:
        raise InvalidOperation("task_id is required", field="task_id")
    with closing(connect(app.db)) as conn:
        enrolled = dict(executors.roster(conn, ws))
        trow = conn.execute(
            "SELECT state, version FROM tasks WHERE workspace_id=? AND id=?", (ws, clean_tid)
        ).fetchone()
        if trow is None:
            raise NotFound("task not found")
        if trow["state"] == "CANCELLED":
            raise InvalidOperation("已取消的任务不可重派续跑", field="task_id")
        wt = None
        if host_id.strip():
            rows = worktrees.list_task_worktrees_conn(
                conn, ws, task_id=clean_tid, host_id=host_id.strip(), include_pruned=False
            )
            wt = rows[0] if rows else None
        if wt is None:
            wt = worktrees.latest_task_worktree(conn, ws, clean_tid)
        target = _resolve_reassign_target(conn, ws, wt, enrolled, wt_action, target_executor_id)
        if not target or target not in enrolled:
            raise InvalidOperation("请选择目标在线执行 Agent", field="target_executor_id")
        target_host = worktrees.resolve_executor_host_id(conn, ws, target)
        is_cross_host = bool(
            wt is not None
            and wt.get("host_id")
            and target_host.lower() != str(wt["host_id"]).lower()
        )
        has_unpushed = bool(
            wt is not None
            and (
                not wt.get("remote_pushed_sha")
                or (wt.get("head_sha") and wt["head_sha"] != wt["remote_pushed_sha"])
                or int(wt.get("dirty_count") or 0) > 0
            )
        )
        if is_cross_host and has_unpushed and not allow_unpushed_reset:
            raise InvalidOperation(
                f"工作树 {wt['branch_name']} 在 {wt['host_id']} 存在未推送提交或未提交改动"
                f"（remote_pushed_sha 不一致或脏工作树），跨设备切换至 {target_host} "
                "会丢失改动；请在原设备重派续跑或勾选放弃未推改动",
                field="target_executor_id",
            )
    base = {"evidence_type": "explicit_user", "source_ref": f"{source_prefix}:{eff_key}"}
    ops: list[dict[str, Any]] = []
    if trow["state"] in ("WAITING", "BLOCKED", "INBOX", "DONE"):
        ops.append(
            {
                "op": "transition",
                "task_id": clean_tid,
                "expected_version": int(trow["version"]),
                "to": "READY",
                "reason": reason or f"主人重派续跑至 {enrolled[target]}",
                **base,
            }
        )
    ops.append(
        {
            "op": "assign_responsibility",
            "task_id": clean_tid,
            "expected_version": int(trow["version"]),
            "executor_id": target,
            "work_class": executors.REPORT_WORK_CLASS,
            "autonomy_level": "agent_bounded",
            "allowed_actions": [],
            "reason": reason or f"主人从工作树面板重派至 {enrolled[target]}",
            **base,
        }
    )
    app.tasks.apply(
        actor=owner_actor,
        idempotency_key=f"{source_prefix}:{wt_action}:{eff_key}",
        operations=ops,
    )
    if (
        wt is not None
        and not is_cross_host
        and wt.get("state") in ("orphan_unknown", "conflict")
    ):
        with write_transaction(app.db) as conn:
            worktrees.mark_resumed_conn(conn, ws, clean_tid, wt["host_id"], stamp=now)
    msg = (
        f"已将任务重派至原设备 {enrolled[target]} 续跑"
        if not is_cross_host
        else f"已将任务切换并派单至 {enrolled[target]}，将按远端分支无缝续跑"
    )
    return msg, {"task_id": clean_tid, "target_executor_id": target}


def execute_owner_worktree_action(
    app: Any,
    *,
    task_id: str,
    wt_action: str,
    host_id: str = "",
    deliverable_id: str = "",
    merge_mode: str = "merge_ff",
    target_executor_id: str = "",
    allow_unpushed_reset: bool = False,
    reason: str = "",
    source_prefix: str = "owner-web",
    key: str = "",
    workspace_id: str = "",
) -> tuple[str, dict[str, Any]]:
    owner_actor = resolve_owner_actor(app, workspace_id)
    if owner_actor is None:
        raise InvalidOperation("workspace owner not configured", field="workspace_id")
    ws = owner_actor.workspace_id
    now = app.clock()
    eff_key = key or f"wt-{uuid.uuid4().hex[:12]}"
    req_by = f"{source_prefix}:{owner_actor.principal_id}"
    clean_tid = task_id.strip()
    clean_did = deliverable_id.strip()

    if wt_action == "accept_and_merge":
        return owner_wt_accept_and_merge(
            app,
            owner_actor=owner_actor,
            clean_tid=clean_tid,
            clean_did=clean_did,
            host_id=host_id,
            merge_mode=merge_mode,
            reason=reason,
            source_prefix=source_prefix,
            eff_key=eff_key,
            req_by=req_by,
            now=now,
        )
    if wt_action in ("switch_host", "resume"):
        return owner_wt_reassign(
            app,
            owner_actor=owner_actor,
            clean_tid=clean_tid,
            wt_action=wt_action,
            host_id=host_id,
            target_executor_id=target_executor_id,
            allow_unpushed_reset=allow_unpushed_reset,
            reason=reason,
            source_prefix=source_prefix,
            eff_key=eff_key,
            now=now,
        )
    if wt_action in _WORKTREE_ACTION_LABELS:
        if not clean_tid:
            raise InvalidOperation("task_id is required", field="task_id")
        wt = worktrees.request_worktree_action(
            app.db,
            ws,
            task_id=clean_tid,
            action=wt_action,
            host_id=host_id,
            requested_by=req_by,
            reason=reason or f"主人在控制台下发 {wt_action}",
            now=now,
        )
        lbl = _WORKTREE_ACTION_LABELS[wt_action]
        return f"已向 {wt['host_id']} 下发「{lbl}」指令（{wt['branch_name']}）", {
            "worktree": wt,
            "task_id": clean_tid,
        }
    raise InvalidOperation(
        "wt_action must be accept_and_merge, merge_ff, merge_squash, "
        "prune, discard, resume, or switch_host",
        field="wt_action",
    )


# ----------------------------------------------------------------- shared owner/mobile ops
def _dispatch_run_control(
    app: Any,
    *,
    assignment_id: str,
    ctrl_action: str,
    reason: str,
    source_prefix: str,
    default_wrap_reason: str,
    default_kill_reason: str,
) -> tuple[dict[str, Any], str]:
    aid = assignment_id.strip()
    act = ctrl_action.strip().lower()
    if not aid:
        raise InvalidOperation("assignment_id is required", field="assignment_id")
    if act not in ("wrap_up", "kill"):
        raise InvalidOperation("control_action must be wrap_up or kill", field="control_action")
    ws = app.owner_actor.workspace_id
    default_r = default_wrap_reason if act == "wrap_up" else default_kill_reason
    ctrl = executors.issue_run_control(
        app.db,
        ws,
        assignment_id=aid,
        action=act,
        reason=reason.strip()[:300] or default_r,
        requested_by=f"{source_prefix}:{app.owner_actor.principal_id}",
        now=app.clock(),
    )
    verb = "优雅收尾" if ctrl["action"] == "wrap_up" else "强杀中止"
    return ctrl, verb


# ----------------------------------------------------------------- owner web forms
def _owner_device_wake_test(app: Any, form: dict, ws: str) -> str:
    target_exec = (form.get("executor_id") or "").strip()
    with closing(connect(app.db)) as conn:
        enrolled = dict(executors.roster(conn, ws))
    if target_exec not in enrolled:
        raise InvalidOperation("请选择一位已启用的 Agent", field="executor_id")
    nonce = form.get("nonce", "")
    base = {"evidence_type": "explicit_user", "source_ref": f"owner-web:{nonce}"}
    ops = [
        {
            "op": "create_task",
            "ref": "t",
            "title": f"自动唤醒自检 · {enrolled[target_exec]}",
            "goal": "验证 Always-On Wake Runner 能自动认领并汇报结单。",
            "next_action": (
                "调用 list_agents() 确认本机在线状态，"
                "随后调用 report_progress(..., final=True) 汇报自检通过。"
            ),
            "state": "READY",
            "priority": 2,
            **base,
            "reason": "主人在 Agent 指挥中心发起唤醒自检",
        },
        {
            "op": "assign_responsibility",
            "task_id": "$t",
            "executor_id": target_exec,
            "work_class": executors.REPORT_WORK_CLASS,
            "autonomy_level": "agent_supervised",
            "allowed_actions": [],
            **base,
            "reason": "唤醒自检派单",
        },
    ]
    app.tasks.apply(actor=app.owner_actor, idempotency_key=f"owner-web:{nonce}", operations=ops)
    return f"已向 {enrolled[target_exec]} 发送唤醒自检任务，稍后将自动执行"


def _owner_reconcile_wake(app: Any, form: dict, ws: str) -> str:
    status = form.get("status")
    if status not in ("completed", "failed", "rewake"):
        raise InvalidOperation("status must be completed, failed or rewake", field="status")
    event_id = (form.get("event_id") or "").strip()
    with closing(connect(app.db)) as conn:
        row = conn.execute(
            "SELECT status, task_id, origin, deferred_ref FROM wake_events "
            "WHERE workspace_id=? AND id=?",
            (ws, event_id),
        ).fetchone()
    if row is None:
        raise NotFound("wake event not found")
    if row["status"] != "unknown":
        raise InvalidOperation(f"wake event is already {row['status']}")
    nonce = form.get("nonce", "")
    if status == "rewake":
        if not row["task_id"]:
            raise InvalidOperation("wake event is not linked to a task")
        app.dispatcher.settle(ws, event_id, HostOutcome("failed", f"owner-rewake:{nonce}"))
        with closing(connect(app.db)) as conn:
            trow = conn.execute(
                "SELECT version FROM tasks WHERE workspace_id=? AND id=?", (ws, row["task_id"])
            ).fetchone()
        if trow is None:
            raise NotFound("task not found")
        feedback = (form.get("reason") or "").strip() or "主人核对异常运行后手动重新唤醒继续执行"
        if row["origin"] == "workbench.review" and row["deferred_ref"]:
            app.tasks.apply(
                actor=app.owner_actor,
                idempotency_key=f"owner-rewake:{nonce}",
                operations=[
                    {
                        "op": "request_deliverable_review",
                        "task_id": row["task_id"],
                        "deliverable_id": row["deferred_ref"],
                        "expected_version": trow["version"],
                        "evidence_type": "explicit_user",
                        "source_ref": f"owner-web:{nonce}",
                        "reason": feedback,
                    }
                ],
            )
            return "已标记旧审核异常并重新派给审核 Agent"
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner-rewake:{nonce}",
            operations=[
                {
                    "op": "rework_task",
                    "task_id": row["task_id"],
                    "expected_version": trow["version"],
                    "feedback": feedback,
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:{nonce}",
                    "reason": feedback,
                }
            ],
        )
        app.sync_deliverable_decision_memory(
            app.owner_actor,
            task_id=row["task_id"],
            decision="rejected",
            reason=feedback,
            idempotency_key=f"owner-rewake:{nonce}",
        )
        return "已标记旧运行异常并重新唤醒 Agent"
    app.dispatcher.settle(ws, event_id, HostOutcome(status, f"owner-web:{nonce}"))
    return "已核实完成" if status == "completed" else "已核实失败"


def _owner_reconcile_delivery(app: Any, form: dict, ws: str) -> str:
    status = form.get("status")
    if status not in ("sent", "failed"):
        raise InvalidOperation("status must be sent or failed", field="status")
    delivery_id = (form.get("delivery_id") or "").strip()
    receipt = (form.get("receipt") or "").strip() or None
    with closing(connect(app.db)) as conn:
        row = conn.execute(
            "SELECT status FROM delivery_outbox WHERE workspace_id=? AND id=?", (ws, delivery_id)
        ).fetchone()
    if row is None:
        raise NotFound("delivery not found")
    if row["status"] != "unknown":
        raise InvalidOperation(f"delivery is already {row['status']}")
    app.delivery.settle(
        workspace_id=ws, delivery_id=delivery_id, status=status, provider_message_id=receipt
    )
    return "已核实发出" if status == "sent" else "已忽略归档"


def _owner_dismiss_unknown_bulk(app: Any, form: dict, ws: str) -> str:
    nonce = (form.get("nonce") or "").strip() or "bulk"
    with closing(connect(app.db)) as conn:
        wake_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM wake_events WHERE workspace_id=? AND status='unknown'", (ws,)
            ).fetchall()
        ]
        deliv_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM delivery_outbox WHERE workspace_id=? AND status='unknown'", (ws,)
            ).fetchall()
        ]
    cleared = 0
    for wid in wake_ids:
        try:
            app.dispatcher.settle(
                ws, wid, HostOutcome("failed", f"owner-web:bulk-dismiss:{nonce}")
            )
            cleared += 1
        except (WorkbenchError, sqlite3.Error, ValueError):
            continue
    for did in deliv_ids:
        try:
            app.delivery.settle(
                workspace_id=ws, delivery_id=did, status="failed", provider_message_id=None
            )
            cleared += 1
        except (WorkbenchError, sqlite3.Error, ValueError):
            continue
    return f"已清理归档 {cleared} 条待核对记录" if cleared else "当前没有待清理的核对记录"


def _owner_bulk_deliverables(app: Any, form: dict, ws: str) -> str:
    nonce = (form.get("nonce") or "").strip() or "bulk"
    mode = (form.get("bulk_mode") or "accept_done").strip()
    multi = form.get("__multi__")
    raw_ids = multi.get("deliverable_ids") if isinstance(multi, dict) else None
    if not raw_ids:
        single = (form.get("deliverable_ids") or "").strip()
        raw_ids = [x.strip() for x in single.split(",") if x.strip()] if single else []
    if not raw_ids:
        raise InvalidOperation("请先勾选至少一条待验收单", field="deliverable_ids")
    with closing(connect(app.db)) as conn:
        marks = ",".join("?" * len(raw_ids))
        rows = [
            dict(r)
            for r in conn.execute(
                f"""SELECT d.id, d.task_id, d.status, d.keep_open, t.version, t.state
                    FROM deliverables d
                    JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                    WHERE d.workspace_id=? AND d.id IN ({marks})""",
                (ws, *raw_ids),
            )
        ]
    done_n = 0
    for idx, r in enumerate(rows, 1):
        if r["state"] in ("DONE", "CANCELLED") or r["status"] in ("ACCEPTED", "REJECTED"):
            continue
        if mode == "supersede":
            app.tasks.apply(
                actor=app.owner_actor,
                idempotency_key=f"owner:bulk-sup:{r['id']}:{nonce}:{idx}",
                operations=[
                    {
                        "op": "supersede_task",
                        "task_id": r["task_id"],
                        "expected_version": r["version"],
                        "reason": (
                            (form.get("reason") or "").strip() or "批量归档：已由后续处理覆盖"
                        ),
                        "evidence_type": "explicit_user",
                        "source_ref": f"owner-web:bulk:{nonce}",
                    }
                ],
            )
        else:
            bulk_ops: list[dict[str, Any]] = [
                {
                    "op": "update_deliverable",
                    "deliverable_id": r["id"],
                    "task_id": r["task_id"],
                    "expected_version": r["version"],
                    "status": "ACCEPTED",
                    "reason": "主人批量验收通过",
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:bulk:{nonce}",
                }
            ]
            if int(r.get("keep_open") or 0) == 0:
                bulk_ops.append(
                    {
                        "op": "transition",
                        "task_id": r["task_id"],
                        "to": "DONE",
                        "reason": "主人批量签收并结案",
                        "evidence_type": "explicit_user",
                        "source_ref": f"owner-web:bulk:{nonce}",
                    }
                )
            app.tasks.apply(
                actor=app.owner_actor,
                idempotency_key=f"owner:bulk-acc:{r['id']}:{nonce}:{idx}",
                operations=bulk_ops,
            )
            app.sync_deliverable_decision_memory(
                app.owner_actor,
                deliverable_id=r["id"],
                task_id=r["task_id"],
                decision="approved",
                reason="主人批量验收通过",
                idempotency_key=f"owner:bulk-acc:{r['id']}:{nonce}:{idx}",
            )
        done_n += 1
    if mode == "supersede":
        return f"已批量归档 {done_n} 条待验收单（未拉起 Agent）"
    return f"已批量签收并结案 {done_n} 条待验收单"


def _apply_one_triage_rec(
    app: Any, rec: dict, row: Any, *, rid: str, did: str, nonce: str, idx: int
) -> bool:
    act = rec.get("action") or "keep"
    why = rec.get("reason") or "按 AI 批量体检建议收口"
    src_ref = f"owner-web:triage-apply:{rid}"
    if act == "merge" and rec.get("target_task_id") and rec["target_task_id"] != row["task_id"]:
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner:trg-mrg:{rid}:{did}:{nonce}:{idx}",
            operations=[
                {
                    "op": "merge_tasks",
                    "task_id": row["task_id"],
                    "expected_version": row["version"],
                    "target_task_id": rec["target_task_id"],
                    "retire_deliverables": True,
                    "reason": why,
                    "evidence_type": "explicit_user",
                    "source_ref": src_ref,
                }
            ],
        )
        return True
    if act == "supersede":
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner:trg-sup:{rid}:{did}:{nonce}:{idx}",
            operations=[
                {
                    "op": "supersede_task",
                    "task_id": row["task_id"],
                    "expected_version": row["version"],
                    "reason": why,
                    "evidence_type": "explicit_user",
                    "source_ref": src_ref,
                }
            ],
        )
        return True
    if act == "accept":
        ikey = f"owner:trg-acc:{rid}:{did}:{nonce}:{idx}"
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=ikey,
            operations=[
                {
                    "op": "update_deliverable",
                    "deliverable_id": row["id"],
                    "task_id": row["task_id"],
                    "expected_version": row["version"],
                    "status": "ACCEPTED",
                    "reason": why,
                    "evidence_type": "explicit_user",
                    "source_ref": src_ref,
                },
                {
                    "op": "transition",
                    "task_id": row["task_id"],
                    "to": "DONE",
                    "reason": why,
                    "evidence_type": "explicit_user",
                    "source_ref": src_ref,
                },
            ],
        )
        app.sync_deliverable_decision_memory(
            app.owner_actor,
            deliverable_id=row["id"],
            task_id=row["task_id"],
            decision="approved",
            reason=why,
            idempotency_key=ikey,
        )
        return True
    return True


def _owner_apply_triage_batch(app: Any, form: dict, ws: str) -> str:
    rid = (form.get("report_id") or "").strip()
    nonce = (form.get("nonce") or "").strip() or "apply-triage"
    multi = form.get("__multi__")
    raw_sel = multi.get("triage_item") if isinstance(multi, dict) else None
    if not raw_sel:
        single = (form.get("triage_item") or "").strip()
        raw_sel = [single] if single else []
    sel_set = {x.strip() for x in raw_sel if x and x.strip()}
    if not sel_set:
        raise InvalidOperation(
            "请先勾选至少一条体检建议（若都不执行请点“忽略本次体检报告”）",
            field="triage_item",
        )
    with closing(connect(app.db)) as conn:
        rep = conn.execute(
            "SELECT recommendations_json FROM deliverable_triage_reports "
            "WHERE workspace_id=? AND id=?",
            (ws, rid),
        ).fetchone()
    if rep is None:
        raise NotFound("体检报告不存在")
    recs = json.loads(rep["recommendations_json"] or "[]")
    applied_n = 0
    for idx, rec in enumerate(recs, 1):
        did = rec.get("deliverable_id") or ""
        if did not in sel_set or (rec.get("action") or "keep") == "keep":
            continue
        with closing(connect(app.db)) as conn:
            row = conn.execute(
                """SELECT d.id, d.task_id, d.status, t.version, t.state
                   FROM deliverables d
                   JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
                   WHERE d.workspace_id=? AND d.id=?""",
                (ws, did),
            ).fetchone()
        if (
            row is None
            or row["state"] in ("DONE", "CANCELLED")
            or row["status"] in ("ACCEPTED", "REJECTED")
        ):
            continue
        try:
            _apply_one_triage_rec(app, rec, row, rid=rid, did=did, nonce=nonce, idx=idx)
            applied_n += 1
        except WorkbenchError:
            continue
    app.tasks.apply(
        actor=app.owner_actor,
        idempotency_key=f"owner:trg-done:{rid}:{nonce}",
        operations=[
            {
                "op": "resolve_triage_report",
                "report_id": rid,
                "status": "applied",
                "evidence_type": "explicit_user",
                "source_ref": f"owner-web:triage-apply:{rid}",
            }
        ],
    )
    return f"已按体检建议批量处理 {applied_n} 条（未拉起 Agent）"


def _owner_special_action(app: Any, action: str | None, form: dict, ws: str) -> str | None:
    if action == "device_register":
        from .devices import enroll

        selected = (
            [k[7:] for k in form if k.startswith("enable.")]
            if form.get("choose") == "yes"
            else None
        )
        enroll(
            app.db,
            app.owner_actor,
            json.loads(form.get("request", "")),
            label=form.get("label"),
            selected=selected,
            adopt_legacy=form.get("adopt") == "yes",
        )
        return "设备注册成功，可下载配置"
    if action == "device_revoke":
        from .devices import revoke

        revoke(app.db, app.owner_actor, form.get("device"), form.get("client"))
        return "已停用，任务历史已保留"
    if action == "device_wake_test":
        return _owner_device_wake_test(app, form, ws)
    if action == "run_control":
        ctrl, verb = _dispatch_run_control(
            app,
            assignment_id=(form.get("assignment_id") or ""),
            ctrl_action=(form.get("control_action") or ""),
            reason=(form.get("reason") or ""),
            source_prefix="owner-web",
            default_wrap_reason="主人在 Agent 指挥中心请求优雅收尾",
            default_kill_reason="主人在 Agent 指挥中心强杀进程",
        )
        return f"已向 {ctrl['executor_id']} 下发「{verb}」指令，将在下次心跳生效"
    if action == "worktree_action":
        msg, _ = execute_owner_worktree_action(
            app,
            task_id=(form.get("task_id") or "").strip(),
            wt_action=(form.get("wt_action") or "").strip().lower(),
            host_id=(form.get("host_id") or "").strip(),
            deliverable_id=(form.get("deliverable_id") or "").strip(),
            merge_mode=(form.get("merge_mode") or "merge_ff").strip().lower(),
            target_executor_id=(form.get("target_executor_id") or "").strip(),
            allow_unpushed_reset=(form.get("allow_unpushed_reset") == "yes"),
            reason=(form.get("reason") or "").strip()[:300],
            source_prefix="owner-web",
            key=(form.get("nonce") or "").strip() or f"wt-{uuid.uuid4().hex[:12]}",
        )
        return msg
    if action == "approval":
        approve_raw = form.get("approve")
        if approve_raw not in ("0", "1"):
            raise InvalidOperation("approve must be 0 or 1", field="approve")
        approve = approve_raw == "1"
        res = app.approvals.decide(
            approver=app.owner_actor,
            approval_id=form.get("approval_id", ""),
            approve=approve,
            source_ref=f"owner-web:{form.get('nonce', '')}",
        )
        if res["status"] == "expired":
            return "该审批已过期"
        return "已批准" if approve else "已拒绝"
    if action == "reconcile_wake":
        return _owner_reconcile_wake(app, form, ws)
    if action == "reconcile_delivery":
        return _owner_reconcile_delivery(app, form, ws)
    if action == "dismiss_unknown_bulk":
        return _owner_dismiss_unknown_bulk(app, form, ws)
    return None


def _owner_governance_or_triage_action(
    app: Any, action: str | None, form: dict, ws: str
) -> str | None:
    if action == "request_triage":
        nonce = (form.get("nonce") or "").strip() or "triage"
        res = app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner:triage:{nonce}",
            operations=[
                {
                    "op": "request_deliverable_triage",
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:triage:{nonce}",
                }
            ],
        )[0]
        if res.get("already_pending"):
            return "已有体检 Agent 正在排查中，请稍候刷新查看建议"
        return "已拉起轻量体检 Agent 独立排查待验收单，完成后会在此展示一键清理建议"
    if action == "dismiss_triage":
        rid = (form.get("report_id") or "").strip()
        nonce = (form.get("nonce") or "").strip() or "dismiss"
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner:triage-dismiss:{rid}:{nonce}",
            operations=[
                {
                    "op": "resolve_triage_report",
                    "report_id": rid,
                    "status": "dismissed",
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:triage-dismiss:{nonce}",
                }
            ],
        )
        return "已关闭本次体检报告"
    if action == "bulk_deliverables":
        return _owner_bulk_deliverables(app, form, ws)
    if action == "apply_triage_batch":
        return _owner_apply_triage_batch(app, form, ws)
    if action == "update_deliverable_brief":
        did = (form.get("deliverable_id") or "").strip()
        nonce = (form.get("nonce") or "").strip() or "brief"
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner:brief:{did}:{nonce}",
            operations=[
                {
                    "op": "update_deliverable_brief",
                    "deliverable_id": did,
                    "boss_why": (form.get("boss_why") or "").strip(),
                    "boss_what": (form.get("boss_what") or "").strip(),
                    "boss_blocker": (form.get("boss_blocker") or "").strip(),
                    "boss_verify": (form.get("boss_verify") or "").strip(),
                    "evidence_type": "explicit_user",
                    "source_ref": f"owner-web:brief:{nonce}",
                }
            ],
        )
        return "简报已保存"
    if action == "retract_source":
        inbox_id = (form.get("inbox_id") or "").strip()
        with closing(connect(app.db)) as conn:
            msg = conn.execute(
                "SELECT platform, bot_id, chat_id, message_id FROM inbox_messages "
                "WHERE workspace_id=? AND id=?",
                (ws, inbox_id),
            ).fetchone()
        if msg is None:
            raise NotFound("source message not found")
        ref = f"owner-web:{form.get('nonce', '')}"
        res = record_retract(
            app.db,
            workspace_id=ws,
            platform=msg["platform"],
            bot_id=msg["bot_id"],
            update_id=ref,
            chat_id=msg["chat_id"],
            message_id=msg["message_id"],
            raw_source_ref=ref,
            clock=app.clock,
        )
        if not res.get("accepted"):
            raise InvalidOperation(res.get("reason") or "could not retract")
        return (
            "这条消息已作废，关联任务已记下"
            if not res.get("duplicate")
            else "这条消息之前已作废"
        )
    return None


def _owner_admin_or_human_action(app: Any, action: str | None, form: dict, ws: str) -> str | None:
    if action == "import_csv":
        from .governance_ui import run_import_csv_form

        return run_import_csv_form(app, form)
    if action == "publish_profile":
        from .governance_ui import run_publish_profile_form

        return run_publish_profile_form(app, form)
    if action == "set_governance_mode":
        from .governance_ui import run_governance_mode_form

        return run_governance_mode_form(app, form)
    if action == "run_promotion_review":
        from .promotion import review_delegations

        res = review_delegations(app.db, now=app.clock())
        auto_cnt = sum(1 for r in res if "promoted_to" in r)
        rev_cnt = sum(1 for r in res if "review_requested" in r)
        return f"已完成委托晋级评估：自动晋级 {auto_cnt} 项，生成待批建议 {rev_cnt} 项"
    if action == "human_apply":
        from .owner_ui import apply_human_request_ops

        hid = (form.get("human_action_id") or "").strip()
        with closing(connect(app.db)) as conn:
            req_row = conn.execute(
                "SELECT * FROM human_action_requests WHERE workspace_id=? AND id=?", (ws, hid)
            ).fetchone()
            if (
                req_row is None
                or req_row["assignee_principal_id"] != app.owner_actor.principal_id
            ):
                raise NotFound("human action request not found")
            task_row = (
                conn.execute(
                    "SELECT * FROM tasks WHERE workspace_id=? AND id=?", (ws, req_row["task_id"])
                ).fetchone()
                if req_row["task_id"]
                else None
            )
            resp_row = (
                conn.execute(
                    "SELECT * FROM task_responsibilities WHERE workspace_id=? AND task_id=?",
                    (ws, req_row["task_id"]),
                ).fetchone()
                if req_row["task_id"]
                else None
            )
        ops, message = apply_human_request_ops(req_row, task_row, form, resp_row=resp_row)
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"owner-web:{form.get('nonce', '')}",
            operations=ops,
        )
        return message
    return None


def owner_form(app: Any, form: dict) -> str:
    """Run one owner form; returns the success message (raises WorkbenchError on refusal)."""
    action = form.get("action")
    ws = app.owner_actor.workspace_id
    for handler in (
        _owner_special_action,
        _owner_governance_or_triage_action,
        _owner_admin_or_human_action,
    ):
        handled = handler(app, action, form, ws)
        if handled is not None:
            return handled

    from .owner_ui import assignable, operations

    if action == "add_watch" and not (form.get("version") or "").isdigit() and form.get("task_id"):
        with closing(connect(app.db)) as conn:
            trow = conn.execute(
                "SELECT version FROM tasks WHERE workspace_id=? AND id=?", (ws, form["task_id"])
            ).fetchone()
        if trow is not None:
            form = dict(form, version=str(trow["version"]))
    if action == "deliverable_review" and form.get("accept_done") == "1" and form.get("task_id"):
        with closing(connect(app.db)) as conn:
            trow = conn.execute(
                "SELECT state FROM tasks WHERE workspace_id=? AND id=?", (ws, form["task_id"])
            ).fetchone()
        if trow is not None:
            form = dict(form, _task_state=trow["state"])
    with closing(connect(app.db)) as conn:
        row = conn.execute("SELECT timezone FROM workspaces WHERE id=?", (ws,)).fetchone()
        people = dict(assignable(conn, ws))
        enrolled = dict(executors.roster(conn, ws))
    ops, message = operations(
        form,
        ZoneInfo(row["timezone"] if row else "Asia/Shanghai"),
        people,
        owner_id=app.owner_actor.principal_id,
        executors=enrolled,
    )
    app.tasks.apply(
        actor=app.owner_actor,
        idempotency_key=f"owner-web:{form.get('nonce', '')}",
        operations=ops,
    )
    return message


# ----------------------------------------------------------------- mobile snapshot & actions
def _mobile_fmt_due(t: dict | None, tz: ZoneInfo) -> str:
    if not t:
        return ""
    if t.get("official_due_local"):
        return str(t["official_due_local"])
    raw = t.get("official_due_at") or t.get("soft_due_at") or t.get("planned_start_at")
    if not raw:
        return ""
    ts = raw[:-1] + "+00:00" if str(raw).endswith("Z") else str(raw)
    try:
        return datetime.fromisoformat(ts).astimezone(tz).strftime("%m-%d %H:%M")
    except ValueError:
        return str(raw)[:16]


def _mobile_card(t: dict | None, tz: ZoneInfo) -> dict | None:
    if not t:
        return None
    latest_lines = [
        ln.strip()
        for ln in latest_done_summary(t.get("done_summary")).splitlines()
        if ln.strip() and not ln.strip().startswith("来源时间")
    ]
    return {
        "id": t["id"],
        "title": t["title"],
        "state": t["state"],
        "priority": int(t.get("priority", 2)),
        "version": int(t.get("version", 1)),
        "slot": t.get("slot") or "",
        "due_label": _mobile_fmt_due(t, tz),
        "has_soft_due": bool(t.get("soft_due_at")),
        "has_official_due": bool(t.get("official_due_at")),
        "next_action": (t.get("next_action") or "").strip()[:200],
        "last_note": latest_lines[0][:160] if latest_lines else "",
    }


def _mobile_is_deferred(t: dict, now: str) -> bool:
    has_due = bool(t.get("official_due_at") or t.get("soft_due_at"))
    if int(t.get("priority", 2)) >= 4 and not has_due:
        return True
    return bool(t.get("planned_start_at") and t["planned_start_at"] > now and not has_due)


def _extract_artifact_url(ref: str) -> str:
    m = _URL_RE.search(ref or "")
    return m.group(0).rstrip(".,;:") if m else ""


def _mobile_human_question(h: dict) -> str:
    parsed = safe_json_dict(h.get("request_json"))
    for k in ("question", "prompt", "details", "message", "summary", "body", "note"):
        val = parsed.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()[:800]
    return (h.get("title") or "").strip()[:800]


def _mobile_pending_deliverables(ov: dict, fleet: dict) -> list[dict[str, Any]]:
    wt_by_task: dict[str, dict] = {}
    for wt_item in fleet.get("worktrees") or []:
        wt_by_task.setdefault(wt_item["task_id"], wt_item)
    out: list[dict[str, Any]] = []
    for d in ov.get("deliverables_pending") or []:
        rev = d.get("latest_review") or {}
        boss_what = rev.get("boss_what") or d.get("boss_what") or d.get("boss_summary") or ""
        boss_verify = rev.get("boss_verify") or d.get("boss_verify") or d.get("verify_hint") or ""
        entry: dict[str, Any] = {
            "id": d["id"],
            "task_id": d["task_id"],
            "task_title": d.get("task_title") or "",
            "title": d.get("title") or "",
            "revision": int(d.get("revision") or 1),
            "status": d.get("status") or "",
            "review_status": d.get("review_status") or "",
            "review_verdict": (rev.get("verdict") or "").strip(),
            "artifact_ref": (d.get("artifact_ref") or "").strip(),
            "artifact_url": _extract_artifact_url(d.get("artifact_ref") or ""),
            "is_final": (d.get("step_kind") or "final_delivery") != "internal_step",
            "keep_open": bool(int(d.get("keep_open") or 0) == 1),
            "boss_why": (rev.get("boss_why") or d.get("boss_why") or "").strip(),
            "boss_what": boss_what.strip(),
            "boss_blocker": (rev.get("boss_blocker") or d.get("boss_blocker") or "").strip(),
            "boss_verify": boss_verify.strip(),
            "submitted_at": d.get("submitted_at") or "",
        }
        wt_d = wt_by_task.get(d["task_id"])
        if wt_d is not None:
            entry["worktree"] = {
                k: wt_d[k]
                for k in (
                    "host_id",
                    "repo_key",
                    "branch_name",
                    "state",
                    "head_sha",
                    "remote_pushed_sha",
                    "dirty_count",
                    "diff_summary",
                    "diff_stat",
                )
            }
        out.append(entry)
    return out


def _mobile_compact_runs(fleet: dict) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for r in fleet["active_runs"]:
        tel = r.get("run_telemetry") if isinstance(r.get("run_telemetry"), dict) else {}
        tail_lines = [ln for ln in str(r.get("live_tail") or "").splitlines() if ln.strip()][-6:]
        compact.append(
            {
                "assignment_id": r["assignment_id"],
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "executor_id": r["executor_id"],
                "display_name": r["display_name"],
                "host_id": r["host_id"],
                "live_state": r["live_state"],
                "health_signal": r["health_signal"],
                "signals": r["signals"],
                "online": r["online"],
                "freshness": r["freshness"],
                "heartbeat_age_seconds": r["heartbeat_age_seconds"],
                "worker_pid": r["worker_pid"],
                "child_pid": r["child_pid"],
                "child_cmdline": r["child_cmdline"],
                "pid_alive": r["pid_alive"],
                "subproc_active": r["subproc_active"],
                "phase": tel.get("phase") or "main",
                "elapsed_seconds": int(tel.get("elapsed_seconds") or 0),
                "idle_seconds": int(tel.get("idle_seconds") or 0),
                "step_count": int(tel.get("step_count") or 0),
                "context_percent": tel.get("context_percent"),
                "focus": str(tel.get("focus") or ""),
                "last_action": str(tel.get("last_action") or ""),
                "recent_steps": str(tel.get("recent_steps") or ""),
                "branch_name": r["branch_name"],
                "head_sha": r["head_sha"],
                "dirty_count": r["dirty_count"],
                "diff_summary": r["diff_summary"],
                "live_tail_lines": tail_lines,
                "pending_control": r["pending_control"],
            }
        )
    return compact


def mobile_today(app: Any) -> dict[str, Any]:
    """Compact JSON snapshot for Android app & Home Screen Widget."""
    now = app.clock()
    ov = app.tasks.overview(actor=app.owner_actor, limit=100)
    ws = app.owner_actor.workspace_id
    with closing(connect(app.db)) as conn:
        tz_row = conn.execute("SELECT timezone FROM workspaces WHERE id=?", (ws,)).fetchone()
        tz_name = tz_row["timezone"] if tz_row else "Asia/Shanghai"
        extra_tids = {
            a.get("task_id") for a in (ov.get("my_approvals") or []) if a.get("task_id")
        } | {
            h.get("task_id") for h in (ov.get("my_human_actions") or []) if h.get("task_id")
        }
        task_title_map: dict[str, str] = {}
        if extra_tids:
            ph = ",".join("?" * len(extra_tids))
            for r in conn.execute(
                f"SELECT id, title FROM tasks WHERE workspace_id=? AND id IN ({ph})",
                (ws, *extra_tids),
            ):
                task_title_map[r["id"]] = r["title"]
        merge_targets = [
            {"id": r["id"], "title": r["title"], "state": r["state"]}
            for r in conn.execute(
                """SELECT id, title, state FROM tasks
                   WHERE workspace_id=? AND state IN ('DOING','READY','WAITING','INBOX','DONE')
                   ORDER BY CASE state
                       WHEN 'DOING' THEN 0 WHEN 'READY' THEN 1
                       WHEN 'WAITING' THEN 2 WHEN 'DONE' THEN 3 ELSE 4 END,
                            updated_at DESC LIMIT 25""",
                (ws,),
            )
        ]

    stale = doing_stagnation(app.db, actor=app.owner_actor, now=now)
    tz = ZoneInfo(tz_name)
    raw_next = ov.get("next_for_owner") or []
    active_next = sorted(
        [t for t in raw_next if not _mobile_is_deferred(t, now)],
        key=lambda t: (int(t.get("priority", 2)), t.get("soft_due_at") or "~"),
    )
    deferred_next = [t for t in raw_next if _mobile_is_deferred(t, now)]
    focus = ov.get("focus") or {}
    fleet = executors.fleet_snapshot(app.db, ws, now=now)
    pending_deliverables = _mobile_pending_deliverables(ov, fleet)
    pending_approvals = [
        {
            "id": a["id"],
            "task_id": a.get("task_id") or "",
            "task_title": task_title_map.get(a.get("task_id") or "", ""),
            "requested_by": a.get("requested_by") or "",
            "tool_name": a.get("tool_name") or "",
            "summary": (a.get("request_summary") or "").strip(),
            "details": (a.get("details_text") or "").strip()[:500],
            "created_at": a.get("created_at") or "",
        }
        for a in (ov.get("my_approvals") or [])
    ]
    pending_human_actions = [
        {
            "id": h["id"],
            "task_id": h.get("task_id") or "",
            "task_title": task_title_map.get(h.get("task_id") or "", ""),
            "kind": h.get("request_kind") or "",
            "urgency": h.get("urgency") or "notify",
            "summary": (h.get("title") or "").strip(),
            "question": _mobile_human_question(h),
            "created_at": h.get("created_at") or "",
        }
        for h in (ov.get("my_human_actions") or [])
    ]
    raw_triage = ov.get("triage_report")
    triage_payload = (
        {
            "id": raw_triage.get("id") or "",
            "status": raw_triage.get("status") or "",
            "summary": (raw_triage.get("summary") or "").strip(),
            "recommendations": raw_triage.get("recommendations") or [],
            "created_at": raw_triage.get("created_at") or "",
            "completed_at": raw_triage.get("completed_at") or "",
        }
        if isinstance(raw_triage, dict)
        else None
    )
    f_sum = fleet["summary"]
    return {
        "ok": True,
        "now": now,
        "timezone": tz_name,
        "now_slot": _mobile_card(focus.get("NOW"), tz),
        "next_slots": {
            "NEXT1": _mobile_card(focus.get("NEXT1"), tz),
            "NEXT2": _mobile_card(focus.get("NEXT2"), tz),
        },
        "counts": {
            "doing": len(ov.get("doing") or []),
            "needs_me": len(pending_approvals) + len(pending_human_actions),
            "stale": len(stale),
            "due_this_week": len(ov.get("due_this_week") or []),
            "active_next": len(active_next),
            "deferred": len(deferred_next),
            "pending_deliverables": len(pending_deliverables),
            "pending_approvals": len(pending_approvals),
            "pending_human_actions": len(pending_human_actions),
            "unknown_outcomes": len(ov.get("unknown_outcomes") or []),
            "active_runs": f_sum["active_runs"],
            "stalled_runs": f_sum["stalled_runs"],
            "online_hosts": f_sum["hosts_online"],
            "total_hosts": f_sum["hosts_total"],
            "active_worktrees": f_sum.get("active_worktrees", 0),
            "conflict_worktrees": f_sum.get("conflict_worktrees", 0),
            "orphan_worktrees": f_sum.get("orphan_worktrees", 0),
        },
        "fleet": {"summary": f_sum, "hosts": fleet["hosts"]},
        "active_runs": _mobile_compact_runs(fleet),
        "worktrees": fleet.get("worktrees") or [],
        "pending_deliverables": pending_deliverables,
        "pending_approvals": pending_approvals,
        "pending_human_actions": pending_human_actions,
        "triage": triage_payload,
        "merge_targets": merge_targets,
        "next_items": [_mobile_card(t, tz) for t in active_next[:20]],
        "deferred_items": [_mobile_card(t, tz) for t in deferred_next[:20]],
    }


def mobile_quick_add(app: Any, body: dict) -> dict[str, Any]:
    title = str(body.get("title") or "").strip()
    if not title:
        raise InvalidOperation("title is required", field="title")
    state = str(body.get("state") or "READY").strip().upper()
    if state not in ("INBOX", "READY", "DOING"):
        state = "READY"
    priority = max(0, min(4, int(body.get("priority", 2))))
    focus_now = bool(body.get("focus_now"))
    key = str(body.get("idempotency_key") or f"mobile-add:{uuid.uuid4().hex[:16]}")
    base = {"evidence_type": "explicit_user", "source_ref": f"owner-mobile:{key}"}
    ops: list[dict[str, Any]] = [
        {
            "op": "create_task",
            "ref": "m",
            "title": title[:300],
            "state": state,
            "priority": priority,
            "next_action": str(body.get("next_action") or "").strip()[:400],
            **base,
            "reason": "主人在手机端快速记入",
        }
    ]
    if focus_now:
        ops.append(
            {
                "op": "set_focus",
                "slot": "NOW",
                "task_id": "$m",
                **base,
                "reason": "手机端记入并设为 NOW",
            }
        )
    res = app.tasks.apply(actor=app.owner_actor, idempotency_key=key, operations=ops)
    return {"ok": True, "task_id": res[0]["task_id"], "today": mobile_today(app)}


def _mobile_decide_approval(
    app: Any, body: dict, *, ws: str, base: dict[str, str], action: str
) -> dict[str, Any]:
    aid = str(body.get("approval_id") or body.get("request_id") or "").strip()
    if not aid:
        raise InvalidOperation("approval_id or request_id is required", field="approval_id")
    approve = body.get("approve")
    if type(approve) is not bool:
        raise InvalidOperation("approve must be true or false", field="approve")
    source_ref = base["source_ref"]
    with closing(connect(app.db)) as conn:
        existing = conn.execute(
            """SELECT status, decision_source_ref FROM approval_requests
               WHERE workspace_id=? AND id=? AND approver_id=?""",
            (ws, aid, app.owner_actor.principal_id),
        ).fetchone()
    if (
        existing is not None
        and existing["status"] != "pending"
        and existing["decision_source_ref"] == source_ref
    ):
        expected_status = "approved" if approve else "denied"
        if existing["status"] in (expected_status, "expired"):
            return {
                "ok": True,
                "action": action,
                "approval_id": aid,
                "status": existing["status"],
                "idempotent": True,
                "today": mobile_today(app),
            }
    res = app.approvals.decide(
        approver=app.owner_actor, approval_id=aid, approve=approve, source_ref=source_ref
    )
    return {
        "ok": True,
        "action": action,
        "approval_id": aid,
        "status": res["status"],
        "wake_event_id": res.get("wake_event_id"),
        "today": mobile_today(app),
    }


def _mobile_respond_human_action(
    app: Any, body: dict, *, key: str, reason: str, base: dict[str, str], action: str
) -> dict[str, Any]:
    hid = str(body.get("human_action_id") or body.get("request_id") or "").strip()
    if not hid:
        raise InvalidOperation("human_action_id or request_id is required", field="human_action_id")
    if body.get("status") is not None:
        status = str(body.get("status")).strip()
    elif type(body.get("approve")) is bool:
        status = "completed" if body["approve"] else "declined"
    else:
        status = "completed"
    if status not in ("completed", "declined"):
        raise InvalidOperation("status must be completed or declined", field="status")
    resp_obj: dict[str, Any] = (
        dict(body["response"]) if isinstance(body.get("response"), dict) else {}
    )
    answer = str(body.get("answer") or body.get("reply") or "").strip()[:1000]
    decision = str(body.get("decision") or "").strip()[:80]
    if answer and "text" not in resp_obj:
        resp_obj["text"] = answer
    if decision and "decision" not in resp_obj:
        resp_obj["decision"] = decision
    why = reason or answer or ("手机端确认处理" if status == "completed" else "手机端拒绝")
    res = app.tasks.apply(
        actor=app.owner_actor,
        idempotency_key=key,
        operations=[
            {
                "op": "respond_human_action",
                "human_action_id": hid,
                "status": status,
                "response": resp_obj,
                **base,
                "reason": why,
            }
        ],
    )[0]
    return {
        "ok": True,
        "action": action,
        "human_action_id": hid,
        "status": res["status"],
        "task_id": res.get("task_id"),
        "wake_event_id": res.get("resume_wake_event_id") or res.get("wake_event_id"),
        "today": mobile_today(app),
    }


def _mobile_confirm_deliverable_close(
    app: Any, body: dict, *, ws: str, key: str, reason: str, base: dict[str, str], action: str
) -> dict[str, Any]:
    did = str(body.get("deliverable_id") or "").strip()
    if not did:
        raise InvalidOperation("deliverable_id is required", field="deliverable_id")
    with closing(connect(app.db)) as conn:
        drow = conn.execute(
            """SELECT d.id, d.task_id, d.status, d.review_status, d.keep_open, t.version, t.state
               FROM deliverables d
               JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
               WHERE d.workspace_id=? AND d.id=?""",
            (ws, did),
        ).fetchone()
        if drow is None:
            raise NotFound("deliverable not found")
        other_open = conn.execute(
            """SELECT COUNT(*) FROM deliverables
               WHERE workspace_id=? AND task_id=? AND id<>?
                 AND status NOT IN ('ACCEPTED','REJECTED')""",
            (ws, drow["task_id"], did),
        ).fetchone()[0]
    is_milestone = int(drow["keep_open"] or 0) == 1
    if drow["review_status"] == "passed":
        default_r = "手机端确认阶段交付（保留待办）" if is_milestone else "手机端一键确认收货并结案"
        res = app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=key,
            operations=[
                {
                    "op": "owner_confirm_and_close",
                    "deliverable_id": did,
                    **base,
                    "reason": reason or default_r,
                }
            ],
        )[0]
        app.sync_deliverable_decision_memory(
            app.owner_actor,
            deliverable_id=did,
            task_id=drow["task_id"],
            decision="approved",
            reason=reason or "验收通过并晋升项目契约",
            idempotency_key=f"mobile-approve:{did}:{key}",
        )
        return {
            "ok": True,
            "action": action,
            "deliverable_id": did,
            "task_id": res.get("task_id"),
            "closed": bool(res.get("closed")),
            "kept_ready": bool(res.get("kept_ready")),
            "task_state": res.get("task_state"),
            "today": mobile_today(app),
        }
    ops_sign: list[dict[str, Any]] = []
    if drow["status"] != "ACCEPTED":
        sign_r = (
            "主人在手机端签收本阶段交付物（保留待办）"
            if is_milestone
            else "主人在手机端直接拍板签收"
        )
        ops_sign.append(
            {
                "op": "update_deliverable",
                "deliverable_id": did,
                "task_id": drow["task_id"],
                "expected_version": int(drow["version"]),
                "status": "ACCEPTED",
                "reason": reason or sign_r,
                **base,
            }
        )
    will_close = (
        (not is_milestone)
        and drow["state"] not in ("DONE", "CANCELLED")
        and int(other_open or 0) == 0
    )
    if will_close:
        ops_sign.append(
            {
                "op": "transition",
                "task_id": drow["task_id"],
                "to": "DONE",
                "reason": reason or "主人手机端拍板签收并结案",
                **base,
            }
        )
    if ops_sign:
        app.tasks.apply(actor=app.owner_actor, idempotency_key=key, operations=ops_sign)
    app.sync_deliverable_decision_memory(
        app.owner_actor,
        deliverable_id=did,
        task_id=drow["task_id"],
        decision="approved",
        reason=reason or "主人拍板签收并晋升项目契约",
        idempotency_key=f"mobile-signoff:{did}:{key}",
    )
    keep_to_ready = (
        is_milestone and int(other_open or 0) == 0 and drow["state"] not in ("DONE", "CANCELLED")
    )
    out_state = "DONE" if will_close else ("READY" if keep_to_ready else drow["state"])
    return {
        "ok": True,
        "action": action,
        "deliverable_id": did,
        "task_id": drow["task_id"],
        "closed": will_close,
        "kept_ready": bool(is_milestone and not will_close),
        "task_state": out_state,
        "today": mobile_today(app),
    }


def _mobile_reject_deliverable(
    app: Any, body: dict, *, ws: str, key: str, reason: str, base: dict[str, str], action: str
) -> dict[str, Any]:
    did = str(body.get("deliverable_id") or "").strip()
    if not did:
        raise InvalidOperation("deliverable_id is required", field="deliverable_id")
    with closing(connect(app.db)) as conn:
        drow = conn.execute(
            """SELECT d.id, d.task_id, t.version FROM deliverables d
               JOIN tasks t ON t.workspace_id=d.workspace_id AND t.id=d.task_id
               WHERE d.workspace_id=? AND d.id=?""",
            (ws, did),
        ).fetchone()
    if drow is None:
        raise NotFound("deliverable not found")
    feedback = reason or "手机端打回返工"
    app.tasks.apply(
        actor=app.owner_actor,
        idempotency_key=key,
        operations=[
            {
                "op": "update_deliverable",
                "deliverable_id": did,
                "task_id": drow["task_id"],
                "expected_version": int(drow["version"]),
                "status": "REJECTED",
                "reason": feedback,
                **base,
            },
            {
                "op": "rework_task",
                "task_id": drow["task_id"],
                "feedback": feedback,
                "reason": feedback,
                **base,
            },
        ],
    )
    app.sync_deliverable_decision_memory(
        app.owner_actor,
        deliverable_id=did,
        task_id=drow["task_id"],
        decision="rejected",
        reason=feedback,
        idempotency_key=f"mobile-reject:{did}:{key}",
    )
    return {
        "ok": True,
        "action": action,
        "deliverable_id": did,
        "task_id": drow["task_id"],
        "today": mobile_today(app),
    }


def _mobile_dismiss_blockers(
    app: Any, body: dict, *, ws: str, tid: str, action: str
) -> dict[str, Any]:
    wid = str(body.get("wake_id") or "").strip()
    now_ts = utc_now()
    cleared = 0
    with closing(connect(app.db)) as conn:
        if action == "dismiss_all_blockers":
            cur = conn.execute(
                "UPDATE wake_events SET status='canceled', updated_at=? "
                "WHERE workspace_id=? AND status IN ('failed','unknown')",
                (now_ts, ws),
            )
            cleared = int(cur.rowcount or 0)
        elif wid:
            cur = conn.execute(
                "UPDATE wake_events SET status='canceled', updated_at=? "
                "WHERE workspace_id=? AND id=? AND status IN ('failed','unknown')",
                (now_ts, ws, wid),
            )
            cleared = int(cur.rowcount or 0)
        elif tid:
            cur = conn.execute(
                "UPDATE wake_events SET status='canceled', updated_at=? "
                "WHERE workspace_id=? AND task_id=? AND status IN ('failed','unknown')",
                (now_ts, ws, tid),
            )
            cleared = int(cur.rowcount or 0)
        conn.commit()
    msg = f"已处理并忽略 {cleared} 条异常卡点" if cleared > 0 else "该卡点已处理"
    return {
        "ok": True,
        "action": action,
        "message": msg,
        "cleared": cleared,
        "today": mobile_today(app),
    }


def _mobile_delegated_owner_form_action(
    app: Any, action: str, body: dict, *, key: str, reason: str
) -> dict[str, Any] | None:
    if action == "bulk_deliverables":
        raw_ids = body.get("deliverable_ids")
        if not isinstance(raw_ids, list) or not [x for x in raw_ids if str(x).strip()]:
            raise InvalidOperation("请先勾选至少一条待验收单", field="deliverable_ids")
        dids = [str(x).strip() for x in raw_ids if str(x).strip()]
        msg = app.owner_form(
            {
                "action": "bulk_deliverables",
                "nonce": key,
                "bulk_mode": str(body.get("bulk_mode") or "accept_done").strip(),
                "reason": reason,
                "__multi__": {"deliverable_ids": dids},
            }
        )
        return {"ok": True, "action": action, "message": msg, "today": mobile_today(app)}
    if action == "request_triage":
        msg = app.owner_form({"action": "request_triage", "nonce": key})
        return {"ok": True, "action": action, "message": msg, "today": mobile_today(app)}
    if action == "dismiss_triage":
        rid = str(body.get("report_id") or "").strip()
        if not rid:
            raise InvalidOperation("report_id is required", field="report_id")
        msg = app.owner_form({"action": "dismiss_triage", "report_id": rid, "nonce": key})
        return {"ok": True, "action": action, "message": msg, "today": mobile_today(app)}
    if action == "apply_triage_batch":
        rid = str(body.get("report_id") or "").strip()
        raw_ids = body.get("deliverable_ids")
        if not rid:
            raise InvalidOperation("report_id is required", field="report_id")
        if not isinstance(raw_ids, list) or not [x for x in raw_ids if str(x).strip()]:
            raise InvalidOperation("请先勾选至少一条体检建议", field="deliverable_ids")
        dids = [str(x).strip() for x in raw_ids if str(x).strip()]
        msg = app.owner_form(
            {
                "action": "apply_triage_batch",
                "report_id": rid,
                "nonce": key,
                "__multi__": {"triage_item": dids},
            }
        )
        return {"ok": True, "action": action, "message": msg, "today": mobile_today(app)}
    if action == "dismiss_unknown_bulk":
        msg = app.owner_form({"action": "dismiss_unknown_bulk", "nonce": key})
        return {"ok": True, "action": action, "message": msg, "today": mobile_today(app)}
    return None


def _mobile_special_action(
    app: Any,
    action: str,
    body: dict,
    *,
    ws: str,
    tid: str,
    key: str,
    reason: str,
    base: dict[str, str],
) -> dict[str, Any] | None:
    if action == "clear_now":
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=key,
            operations=[
                {
                    "op": "set_focus",
                    "slot": "NOW",
                    "task_id": None,
                    **base,
                    "reason": reason or "手机端清空 NOW",
                }
            ],
        )
        return {"ok": True, "action": action, "today": mobile_today(app)}
    if action == "control_run":
        ctrl, verb = _dispatch_run_control(
            app,
            assignment_id=str(body.get("assignment_id") or ""),
            ctrl_action=str(body.get("control_action") or body.get("command") or ""),
            reason=reason,
            source_prefix="owner-mobile",
            default_wrap_reason="手机端请求优雅收尾",
            default_kill_reason="手机端请求强杀进程",
        )
        return {
            "ok": True,
            "action": action,
            "message": f"已下发「{verb}」指令",
            "control": ctrl,
            "today": mobile_today(app),
        }
    if action == "worktree_action":
        tgt_exec = str(body.get("target_executor_id") or body.get("executor_id") or "").strip()
        msg, detail = execute_owner_worktree_action(
            app,
            task_id=tid,
            wt_action=str(body.get("wt_action") or body.get("command") or "").strip().lower(),
            host_id=str(body.get("host_id") or "").strip(),
            deliverable_id=str(body.get("deliverable_id") or "").strip(),
            merge_mode=str(body.get("merge_mode") or "merge_ff").strip().lower(),
            target_executor_id=tgt_exec,
            allow_unpushed_reset=bool(body.get("allow_unpushed_reset")),
            reason=reason,
            source_prefix="owner-mobile",
            key=key,
        )
        return {"ok": True, "action": action, "message": msg, **detail, "today": mobile_today(app)}
    if action == "decide_approval":
        return _mobile_decide_approval(app, body, ws=ws, base=base, action=action)
    if action == "respond_human_action":
        return _mobile_respond_human_action(
            app, body, key=key, reason=reason, base=base, action=action
        )
    if action == "confirm_deliverable_close":
        return _mobile_confirm_deliverable_close(
            app, body, ws=ws, key=key, reason=reason, base=base, action=action
        )
    if action == "reject_deliverable":
        return _mobile_reject_deliverable(
            app, body, ws=ws, key=key, reason=reason, base=base, action=action
        )
    if action in ("dismiss_blocker", "dismiss_all_blockers"):
        return _mobile_dismiss_blockers(app, body, ws=ws, tid=tid, action=action)
    return _mobile_delegated_owner_form_action(app, action, body, key=key, reason=reason)


def _mobile_task_lifecycle_action(
    app: Any,
    action: str,
    body: dict,
    *,
    ws: str,
    tid: str,
    key: str,
    reason: str,
    base: dict[str, str],
) -> dict[str, Any] | None:
    if action == "supersede_task":
        if not tid:
            raise InvalidOperation("task_id is required", field="task_id")
        with closing(connect(app.db)) as conn:
            trow = conn.execute(
                "SELECT version FROM tasks WHERE workspace_id=? AND id=?", (ws, tid)
            ).fetchone()
        if trow is None:
            raise NotFound("task not found")
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=key,
            operations=[
                {
                    "op": "supersede_task",
                    "task_id": tid,
                    "expected_version": int(trow["version"]),
                    "reason": reason or "手机端归档：已由后续处理覆盖",
                    **base,
                }
            ],
        )
        return {"ok": True, "action": action, "task_id": tid, "today": mobile_today(app)}
    if action == "merge_tasks":
        target_tid = str(body.get("target_task_id") or "").strip()
        if not tid or not target_tid:
            raise InvalidOperation(
                "task_id and target_task_id are required", field="target_task_id"
            )
        if tid == target_tid:
            raise InvalidOperation("cannot merge task into itself", field="target_task_id")
        with closing(connect(app.db)) as conn:
            trow = conn.execute(
                "SELECT version FROM tasks WHERE workspace_id=? AND id=?", (ws, tid)
            ).fetchone()
        if trow is None:
            raise NotFound("task not found")
        app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=key,
            operations=[
                {
                    "op": "merge_tasks",
                    "task_id": tid,
                    "expected_version": int(trow["version"]),
                    "target_task_id": target_tid,
                    "retire_deliverables": True,
                    "reason": reason or "手机端合流至目标任务并关闭本单",
                    **base,
                }
            ],
        )
        return {
            "ok": True,
            "action": action,
            "task_id": tid,
            "target_task_id": target_tid,
            "today": mobile_today(app),
        }
    if action == "reopen_interactive":
        if not tid:
            raise InvalidOperation("task_id is required", field="task_id")
        to_state = str(body.get("to_state") or "READY").strip().upper()
        reopen_reason = str(
            body.get("reason") or "老板撤销现场确认结单，重新打开核查"
        ).strip()[:400]
        res = app.tasks.apply(
            actor=app.owner_actor,
            idempotency_key=f"mob:reopen:{tid}:{key}",
            operations=[
                {
                    "op": "reopen_interactive_close",
                    "task_id": tid,
                    "to_state": to_state,
                    "reason": reopen_reason,
                    "evidence_type": "explicit_user",
                }
            ],
        )[0]
        return {
            "ok": True,
            "action": action,
            "message": "已撤销现场确认并重新打开任务",
            "result": res,
            "today": mobile_today(app),
        }
    return None


def mobile_action(app: Any, body: dict) -> dict[str, Any]:
    action = str(body.get("action") or "").strip()
    tid = str(body.get("task_id") or "").strip()
    reason = str(body.get("reason") or "").strip()[:300]
    key = str(body.get("idempotency_key") or f"mobile-act:{uuid.uuid4().hex[:16]}")
    base = {"evidence_type": "explicit_user", "source_ref": f"owner-mobile:{key}"}
    ws = app.owner_actor.workspace_id

    for handler in (_mobile_special_action, _mobile_task_lifecycle_action):
        handled = handler(app, action, body, ws=ws, tid=tid, key=key, reason=reason, base=base)
        if handled is not None:
            return handled

    if not tid:
        raise InvalidOperation("task_id is required", field="task_id")
    with closing(connect(app.db)) as conn:
        row = conn.execute(
            "SELECT id, state, version, soft_due_at FROM tasks WHERE workspace_id=? AND id=?",
            (ws, tid),
        ).fetchone()
        if row is None:
            raise NotFound("task not found")
        slot_row = conn.execute(
            "SELECT slot FROM task_focus WHERE workspace_id=? AND task_id=?", (ws, tid)
        ).fetchone()
    ver = int(row["version"])
    slot = slot_row["slot"] if slot_row else ""
    ops: list[dict[str, Any]]
    if action == "set_now":
        ops = [
            {
                "op": "set_focus",
                "slot": "NOW",
                "task_id": tid,
                **base,
                "reason": reason or "手机端设为 NOW",
            }
        ]
    elif action == "defer_later":
        why = reason or "手机端标记为之后做"
        fields: dict[str, Any] = {"priority": 4}
        patch_op: dict[str, Any] = {
            "op": "patch_task",
            "task_id": tid,
            "expected_version": ver,
            "fields": fields,
            **base,
            "reason": why,
        }
        if row["soft_due_at"]:
            fields["soft_due_at"] = None
            patch_op["delay_kind"] = "reprioritized"
        ops = [patch_op]
        if slot in ("NOW", "NEXT1", "NEXT2"):
            ops.append({"op": "set_focus", "slot": slot, "task_id": None, **base, "reason": why})
        if row["state"] == "DOING":
            ops.append({"op": "transition", "task_id": tid, "to": "READY", **base, "reason": why})
    elif action == "restore_later":
        ops = [
            {
                "op": "patch_task",
                "task_id": tid,
                "expected_version": ver,
                "fields": {"priority": 2},
                **base,
                "reason": reason or "手机端恢复待办",
            }
        ]
    elif action == "done":
        op = {
            "op": "transition",
            "task_id": tid,
            "expected_version": ver,
            "to": "DONE",
            **base,
            "reason": reason or "手机端一键完成",
        }
        raw_waiver = body.get("waive_acceptance")
        if raw_waiver is not None and not isinstance(raw_waiver, str):
            raise InvalidOperation(
                "waive_acceptance must be the reason text", field="waive_acceptance"
            )
        waiver = (raw_waiver or "").strip()[:300]
        if waiver:
            op["waive_acceptance"] = waiver
        ops = [op]
    else:
        raise InvalidOperation(f"unsupported mobile action: {action}", field="action")
    app.tasks.apply(actor=app.owner_actor, idempotency_key=key, operations=ops)
    return {"ok": True, "action": action, "task_id": tid, "today": mobile_today(app)}


# ----------------------------------------------------------------- mobile architecture snapshot
def _arch_device_group(label: str, pid: str, name: str) -> str:
    clean_label = str(label or "").strip()
    raw = f"{clean_label} {pid} {name}".lower()
    if "nas" in raw and not clean_label:
        return "NAS"
    return clean_label or "其他节点"


def _arch_collect_devices(
    roster: list[dict], task_titles: dict[str, str]
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    devices_map: dict[str, list[dict[str, Any]]] = {}
    deskflow_by_device: dict[str, dict[str, Any]] = {}
    reviewer_agents: list[dict[str, Any]] = []
    for ag in roster:
        pid = ag.get("principal_id") or ""
        dname = ag.get("display_name") or pid
        grp = _arch_device_group(ag.get("device_label") or "", pid, dname)
        is_rev = ("review" in pid.lower()) or ("reviewer" in dname.lower())
        active_tid = ag.get("active_task_id") or ""
        recent_run = ag.get("recent_run") or {}
        df = ag.get("deskflow")
        if isinstance(df, dict) and ag.get("online"):
            prev = deskflow_by_device.get(grp)
            if prev is None or (df.get("peer_connected") and not prev.get("peer_connected")):
                deskflow_by_device[grp] = {
                    "device": grp,
                    "core_up": bool(df.get("core_up")),
                    "daemon_up": bool(df.get("daemon_up")),
                    "bridge_up": bool(df.get("bridge_up")),
                    "peer_connected": bool(df.get("peer_connected")),
                    "role": str(df.get("role") or ""),
                    "peer_ip": str(df.get("peer_ip") or ""),
                    "version": str(df.get("version") or ""),
                }
        last_note = ""
        if isinstance(recent_run, dict):
            err = str(recent_run.get("error") or recent_run.get("summary") or "").strip()
            if err:
                last_note = err[:160]
        item = {
            "principal_id": pid,
            "display_name": dname,
            "client": ag.get("client") or "",
            "device": grp,
            "online": bool(ag.get("online")),
            "runner_status": ag.get("runner_status") or "offline",
            "wake_enabled": bool(ag.get("wake_enabled")),
            "last_seen_at": ag.get("last_seen_at") or "",
            "active_task_id": active_tid,
            "active_task_title": task_titles.get(active_tid, ""),
            "is_reviewer": is_rev,
            "last_note": last_note,
        }
        devices_map.setdefault(grp, []).append(item)
        if is_rev:
            reviewer_agents.append(item)

    devices_list = [
        {
            "name": grp,
            "online_count": sum(1 for x in ags if x["online"]),
            "total_count": len(ags),
            "agents": ags,
        }
        for grp, ags in sorted(
            devices_map.items(),
            key=lambda kv: (1 if kv[0].upper() == "NAS" else 0, kv[0].lower()),
        )
    ]
    return devices_list, deskflow_by_device, reviewer_agents


def _arch_collect_blockers(
    recent_failed_wakes: list[dict], stale: list[dict], task_titles: dict[str, str]
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    default_why = "自动执行异常退出或结果待核对"
    for w in recent_failed_wakes:
        tid = w.get("task_id") or ""
        key_b = f"wake:{tid}:{w.get('origin')}"
        if key_b in seen_keys:
            continue
        seen_keys.add(key_b)
        why = (w.get("last_err_reason") or "").strip()[:160] or default_why
        if w.get("last_err_json") and why == default_why:
            pe = safe_json_dict(w["last_err_json"])
            reason_txt = str(
                pe.get("reason") or pe.get("error") or pe.get("summary") or ""
            ).strip()
            if reason_txt:
                why = reason_txt[:160]
        if "coordinator_wrap_up" in why.lower():
            continue
        where = (
            "独立审单"
            if w.get("origin") in ("workbench.review", "workbench.triage")
            else "自动执行"
        )
        blockers.append(
            {
                "wake_id": w.get("id") or "",
                "kind": w.get("status") or "failed",
                "where": where,
                "task_id": tid,
                "title": task_titles.get(tid, tid or "未知任务"),
                "reason": why,
                "at": w.get("updated_at") or "",
            }
        )
    for st in stale[:5]:
        tid = st.get("id") or st.get("task_id") or ""
        if tid and f"stale:{tid}" not in seen_keys:
            seen_keys.add(f"stale:{tid}")
            blockers.append(
                {
                    "kind": "stale",
                    "where": "执行停滞",
                    "task_id": tid,
                    "title": st.get("title") or task_titles.get(tid, tid),
                    "reason": "处于 DOING 但较久无进展更新",
                    "at": st.get("updated_at") or "",
                }
            )
    return blockers


def _arch_deskflow_summary(
    devices_list: list[dict],
    deskflow_by_device: dict[str, dict[str, Any]],
    now: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    deskflow_nodes = [
        deskflow_by_device[k]
        for k in sorted(deskflow_by_device.keys(), key=lambda x: x.lower())
    ]
    df_available = bool(deskflow_nodes)
    df_linked = any(n["peer_connected"] for n in deskflow_nodes)
    df_all_core = df_available and all(n["core_up"] for n in deskflow_nodes)
    df_online_count = sum(
        1 for d in devices_list if d["name"] in deskflow_by_device and d["online_count"] > 0
    )
    pair_label = (
        " ⇄ ".join(n["device"] for n in deskflow_nodes[:2])
        if len(deskflow_nodes) >= 2
        else (deskflow_nodes[0]["device"] if deskflow_nodes else "双机")
    )
    if not df_available:
        df_status, df_summary = "unknown", "等待双机上报 Deskflow 状态"
    elif df_linked and df_all_core:
        df_status = "ok"
        ver_tag = next((n["version"] for n in deskflow_nodes if n["version"]), "")
        df_summary = f"{pair_label} 已直连 (:24800)" + (f" · {ver_tag}" if ver_tag else "")
    elif df_all_core:
        df_status, df_summary = "warn", "Deskflow 进程在线但双机未建立 :24800 连接"
    else:
        df_status = "error"
        down_devs = [n["device"] for n in deskflow_nodes if not n["core_up"]]
        df_summary = f"Deskflow 异常：{'/'.join(down_devs)} 核心未运行"
    blocker = None
    if df_available and df_online_count >= 2 and (not df_linked or not df_all_core):
        blocker = {
            "wake_id": "",
            "kind": "deskflow",
            "where": "Deskflow 管路",
            "task_id": "",
            "title": f"{pair_label} Deskflow 直连异常",
            "reason": df_summary,
            "at": now,
        }
    return {
        "available": df_available,
        "linked": df_linked,
        "status": df_status,
        "summary": df_summary,
        "nodes": deskflow_nodes,
    }, blocker


def mobile_architecture(app: Any) -> dict[str, Any]:
    """Real-time loop architecture, multi-device health, Auto-Reviewer stats, and live blockers."""
    from .executors import roster_details

    now = app.clock()
    ws = app.owner_actor.workspace_id
    ov = app.tasks.overview(actor=app.owner_actor, limit=100)
    stale = doing_stagnation(app.db, actor=app.owner_actor, now=now)
    roster = roster_details(app.db, app.owner_actor, now=now).get("agents") or []

    now_dt = (
        datetime.fromisoformat(now[:-1] + "+00:00")
        if now.endswith("Z")
        else datetime.fromisoformat(now)
    )
    since_24h = (now_dt - timedelta(hours=24)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    since_7d = (now_dt - timedelta(days=7)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    with closing(connect(app.db)) as conn:
        task_titles = {
            r["id"]: r["title"]
            for r in conn.execute("SELECT id, title FROM tasks WHERE workspace_id=?", (ws,))
        }
        inbox_ready_n = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND state IN ('INBOX','READY')", (ws,)
        ).fetchone()[0]
        doing_n = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND state='DOING'", (ws,)
        ).fetchone()[0]
        done_24h_n = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE workspace_id=? AND state='DONE' AND updated_at>=?",
            (ws, since_24h),
        ).fetchone()[0]
        active_wakes = [
            dict(r)
            for r in conn.execute(
                """SELECT id, task_id, origin, status, host_run_ref, updated_at
                   FROM wake_events WHERE workspace_id=? AND status IN ('pending','leased')
                   ORDER BY updated_at DESC LIMIT 40""",
                (ws,),
            )
        ]
        recent_failed_wakes = [
            dict(r)
            for r in conn.execute(
                """SELECT w.id, w.task_id, w.origin, w.status, w.host_run_ref, w.updated_at,
                          (SELECT e.reason FROM task_events e
                           WHERE e.workspace_id=w.workspace_id AND e.task_id=w.task_id
                             AND e.kind IN (
                                 'executor_run_failed',
                                 'executor_unavailable_fallback',
                                 'review_failed'
                             )
                           ORDER BY e.recorded_at DESC LIMIT 1) AS last_err_reason,
                          (SELECT e.after_json FROM task_events e
                           WHERE e.workspace_id=w.workspace_id AND e.task_id=w.task_id
                             AND e.kind IN (
                                 'executor_run_failed',
                                 'executor_unavailable_fallback',
                                 'review_failed'
                             )
                           ORDER BY e.recorded_at DESC LIMIT 1) AS last_err_json
                   FROM wake_events w
                   LEFT JOIN tasks t ON t.workspace_id=w.workspace_id AND t.id=w.task_id
                   WHERE w.workspace_id=? AND w.status IN ('failed','unknown') AND w.updated_at>=?
                     AND COALESCE(t.state, 'READY') NOT IN ('DONE','CANCELED','ARCHIVED')
                     AND NOT EXISTS (
                         SELECT 1 FROM wake_events w2
                         WHERE w2.workspace_id=w.workspace_id AND w2.task_id=w.task_id
                           AND w2.origin=w.origin AND w2.updated_at>w.updated_at
                           AND w2.status IN ('done','pending','leased','canceled')
                     )
                   ORDER BY w.updated_at DESC LIMIT 12""",
                (ws, since_24h),
            )
        ]
        review_rows = conn.execute(
            """SELECT verdict, COUNT(*) AS cnt FROM deliverable_reviews
               WHERE workspace_id=? AND created_at>=? GROUP BY verdict""",
            (ws, since_7d),
        ).fetchall()
        latest_rev_at = (
            conn.execute(
                "SELECT MAX(created_at) FROM deliverable_reviews WHERE workspace_id=?", (ws,)
            ).fetchone()[0]
            or ""
        )

    review_counts = {r["verdict"]: int(r["cnt"]) for r in review_rows}
    rev_origins = ("workbench.review", "workbench.triage")
    pending_review_wakes = [w for w in active_wakes if w.get("origin") in rev_origins]
    running_exec_wakes = [w for w in active_wakes if w.get("origin") not in rev_origins]

    devices_list, deskflow_by_device, reviewer_agents = _arch_collect_devices(roster, task_titles)
    blockers = _arch_collect_blockers(recent_failed_wakes, stale, task_titles)
    deskflow_info, df_blocker = _arch_deskflow_summary(devices_list, deskflow_by_device, now)
    if df_blocker is not None:
        blockers.append(df_blocker)

    dlv_pending_n = len(ov.get("deliverables_pending") or [])
    needs_me_n = len(ov.get("my_approvals") or []) + len(ov.get("my_human_actions") or [])
    rev_online = any(r["online"] for r in reviewer_agents)
    exec_online = any(
        x["online"] and not x["is_reviewer"] for d in devices_list for x in d["agents"]
    )
    asst = os.environ.get("WORKBENCH_ASSISTANT_NAME") or "助手"
    rev_detail = (
        ("在线" if rev_online else "离线")
        + f" · 排队 {len(pending_review_wakes)} · 近7日通过 {review_counts.get('approved', 0)}"
        + f" / 有条件 {review_counts.get('conditional', 0)}"
    )
    loop_stages = [
        {
            "id": "intake",
            "title": "1. 下单与排期",
            "owner": f"主人 / {asst}",
            "count": int(inbox_ready_n),
            "status": "ok",
            "detail": f"待开始队列 {inbox_ready_n} 项",
        },
        {
            "id": "execute",
            "title": "2. 双机执行",
            "owner": "多机执行 Agent",
            "count": int(doing_n),
            "status": "error" if not exec_online else ("busy" if running_exec_wakes else "ok"),
            "detail": (
                f"进行中 {doing_n} · 活跃唤醒 {len(running_exec_wakes)}"
                + ("" if exec_online else " · 无在线执行器")
            ),
        },
        {
            "id": "review",
            "title": "3. 独立审单",
            "owner": "Auto-Reviewer",
            "count": len(pending_review_wakes),
            "status": (
                "warn"
                if (not rev_online and dlv_pending_n > 0)
                else ("busy" if pending_review_wakes else "ok")
            ),
            "detail": rev_detail,
        },
        {
            "id": "boss",
            "title": "4. 老板拍板",
            "owner": "中枢 / 工作台",
            "count": dlv_pending_n + needs_me_n,
            "status": "warn" if (dlv_pending_n + needs_me_n) > 0 else "ok",
            "detail": f"待验收 {dlv_pending_n} · 待答复/审批 {needs_me_n}",
        },
        {
            "id": "memory",
            "title": "5. 结案与记忆沉淀",
            "owner": "MR-Mem / Statebar",
            "count": int(done_24h_n),
            "status": "ok",
            "detail": f"近 24 小时结案 {done_24h_n} 项",
        },
    ]
    return {
        "ok": True,
        "now": now,
        "devices": devices_list,
        "deskflow": deskflow_info,
        "loop_stages": loop_stages,
        "blockers": blockers[:10],
        "reviewer": {
            "online": rev_online,
            "pending_queue": len(pending_review_wakes),
            "passed_7d": review_counts.get("approved", 0),
            "conditional_7d": review_counts.get("conditional", 0),
            "rejected_7d": review_counts.get("rejected", 0),
            "latest_at": latest_rev_at,
            "agents": reviewer_agents,
        },
    }
