"""Built-in delivery outbox dispatcher (Telegram carrier + transactional MR callback flush).

Zero direct SQLite access for identity lookup: `/v1/delivery/claim` returns
`recipient_binding` from the WorkBench server, `/v1/delivery/settle` records
the UTC `delivered_at` and atomically enqueues any Mind-Runtime proactive
callback in `delivery_callbacks`, and `/v1/delivery/callbacks/flush` (or direct
`flush_delivery_callbacks`) reconciles callbacks across restarts.
"""
from __future__ import annotations

import base64
import inspect
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .storage import utc_now

TG_CHUNK = 3900
_TG_CAPTION = 1000
DEFAULT_OUTBOX_MAX_AGE_SECONDS = 86400


def classify_telegram_error(exc: Exception) -> tuple[str, str, int]:
    """Classify a Telegram delivery error into (settle_action, fail_reason, retry_after_seconds).

    - Permanent 400/403 -> ('failed', ...)
    - Definite pre-delivery / retryable errors (HTTP 429/5xx, ConnectionRefused, DNS, ConnectionReset, proxy connect) -> ('retry', ...)
    - Ambiguous read timeout after sending -> ('unknown', ...) so the lease expires to unknown without double-sending.
    """
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        if code in (400, 403):
            return ("failed", f"telegram_http_{code}", 0)
        if code == 429:
            retry_after = 30
            try:
                hdr = exc.headers.get("Retry-After") if exc.headers else None
                if hdr and str(hdr).strip().isdigit():
                    retry_after = max(5, min(600, int(str(hdr).strip())))
            except Exception:  # noqa: BLE001
                pass
            return ("retry", "telegram_http_429", retry_after)
        if 500 <= code <= 599:
            return ("retry", f"telegram_http_{code}", 30)
        return ("unknown", f"telegram_http_{code}", 0)
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, socket.gaierror)):
            return ("retry", f"telegram_transport_{type(reason).__name__}", 30)
        msg = str(reason or exc).lower()
        if any(k in msg for k in ("connection refused", "tunnel connection failed", "proxy", "name or service not known", "temporary failure in name resolution", "network is unreachable")):
            return ("retry", "telegram_proxy_or_connect_error", 30)
        return ("unknown", f"telegram_url_error_{type(reason).__name__ if reason else 'unknown'}", 0)
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, socket.gaierror)):
        return ("retry", f"telegram_transport_{type(exc).__name__}", 30)
    return ("unknown", f"telegram_{type(exc).__name__}", 0)


def _split_for_telegram(text: str) -> list[str]:
    if len(text) <= TG_CHUNK:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > TG_CHUNK:
        window = remaining[:TG_CHUNK]
        cut = window.rfind("\n\n")
        if cut < TG_CHUNK // 2:
            cut = window.rfind("\n")
        if cut < TG_CHUNK // 2:
            cut = TG_CHUNK
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _tg_opener(proxy: str = "") -> urllib.request.OpenerDirector:
    clean_proxy = (proxy or "").strip()
    handlers = (
        [urllib.request.ProxyHandler({"https": clean_proxy, "http": clean_proxy})]
        if clean_proxy
        else [urllib.request.ProxyHandler({})]
    )
    return urllib.request.build_opener(*handlers)


def _build_worktree_decision_markup(tid: str, fold_btn: dict) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "重派续跑", "callback_data": f"wb:wt:rs:{tid}"},
                {"text": "丢弃工作树", "callback_data": f"wb:wt:dc:{tid}"},
            ],
            [
                {"text": "详情", "callback_data": f"wb:t:{tid}"},
                fold_btn,
            ],
        ]
    }


def _append_worktree_merge_row(
    rows: list, payload: dict, did: str, tid: str, tid_ok: bool, *, escalated: bool = False
) -> None:
    if not payload.get("worktree_branch"):
        return
    wt_row: list[dict] = []
    if not escalated and len(f"wb:wt:am:{did}") <= 64:
        wt_row.append({"text": "签收并合并", "callback_data": f"wb:wt:am:{did}"})
    if tid_ok and len(f"wb:wt:dc:{tid}") <= 64:
        wt_row.append({"text": "丢弃工作树", "callback_data": f"wb:wt:dc:{tid}"})
    if wt_row:
        rows.append(wt_row)


def build_telegram_reply_markup(
    payload: dict,
    *,
    task_id: str | None = None,
    outbox_id: str = "",
    collapsed: bool = False,
) -> dict | None:
    """Attach targeted Telegram inline controls matching the exact WorkBench notice kind.
    When `collapsed=True` and `outbox_id` is provided, replaces `折叠` with `展开详情` (`wb:u:<outbox_id>`)."""
    if not isinstance(payload, dict):
        return None
    if payload.get("kind") in ("mr_proactive", "owner_file"):
        return None
    tid = str(payload.get("task_id") or task_id or "").strip()
    tid_ok = bool(tid and len(tid) <= 55)
    did = str(payload.get("deliverable_id") or "").strip()
    verdict = str(payload.get("verdict") or "").strip().lower()
    escalated = bool(payload.get("escalated"))
    owner_decision = bool(
        payload.get("one_click_accept")
        or payload.get("owner_decision_needed")
        or verdict in ("passed", "conditional")
        or escalated
    )
    oid = str(outbox_id or "").strip()
    if collapsed and oid and len(f"wb:u:{oid}") <= 64:
        fold_btn = {"text": "展开详情", "callback_data": f"wb:u:{oid}"}
    else:
        fold_btn = {"text": "折叠", "callback_data": "wb:fold"}
    if payload.get("kind") in ("worktree_orphan", "worktree_conflict") and tid_ok:
        return _build_worktree_decision_markup(tid, fold_btn)
    if did and len(did) <= 55 and owner_decision:
        keep_open = bool(payload.get("keep_open"))
        if payload.get("one_click_accept") or verdict == "passed":
            accept_btn = {"text": "签收本阶段（保留待办）" if keep_open else "确认收货并结案", "callback_data": f"accept:{did}"}
        elif verdict == "conditional":
            accept_btn = {"text": "拍板签收（保留待办）" if keep_open else "拍板签收", "callback_data": f"accept:{did}"}
        else:
            accept_btn = {"text": "强行拍板签收（保留待办）" if keep_open else "强行拍板签收", "callback_data": f"wb:do:{did}"}
        row1 = [accept_btn]
        if tid_ok:
            row1.append({"text": "打回返工", "callback_data": f"wb:tr:{tid}"})
        rows = [row1]
        _append_worktree_merge_row(rows, payload, did, tid, tid_ok, escalated=escalated)
        if tid_ok:
            rows.append([
                {"text": "写批示", "callback_data": f"wb:tn:{tid}"},
                {"text": "详情", "callback_data": f"wb:t:{tid}"},
                fold_btn,
            ])
        else:
            rows.append([fold_btn])
        return {"inline_keyboard": rows}
    hid = str(payload.get("human_action_id") or payload.get("human_request_id") or "").strip()
    if hid and len(hid) <= 55:
        row1 = [{"text": "回复这条", "callback_data": f"wb:hr:{hid}"}]
        if tid_ok:
            row1.append({"text": "详情", "callback_data": f"wb:t:{tid}"})
        row1.append(fold_btn)
        return {"inline_keyboard": [row1]}
    aid = str(payload.get("approval_id") or "").strip()
    if aid and len(aid) <= 52:
        rows = [[
            {"text": "批准", "callback_data": f"wb:apr:1:{aid}"},
            {"text": "拒绝", "callback_data": f"wb:apr:0:{aid}"},
        ]]
        row2 = []
        if tid_ok:
            row2.append({"text": "详情", "callback_data": f"wb:t:{tid}"})
        row2.append(fold_btn)
        rows.append(row2)
        return {"inline_keyboard": rows}
    if tid_ok:
        return {"inline_keyboard": [[
            {"text": "写批示", "callback_data": f"wb:tn:{tid}"},
            {"text": "详情", "callback_data": f"wb:t:{tid}"},
            fold_btn,
        ]]}
    return {"inline_keyboard": [[fold_btn]]}


def tg_send(bot_token: str, chat_id: str, text: str, *, proxy: str = "",
            reply_markup: dict | None = None, disable_web_page_preview: bool = True,
            sent_ids: list[str] | None = None) -> str:
    opener = _tg_opener(proxy)
    parts = _split_for_telegram(text)
    first_message_id = ""
    for idx, part in enumerate(parts):
        prefix = f"({idx + 1}/{len(parts)}) " if len(parts) > 1 else ""
        payload_dict: dict[str, Any] = {"chat_id": chat_id, "text": prefix + part}
        if disable_web_page_preview:
            payload_dict["disable_web_page_preview"] = True
        if reply_markup and idx == len(parts) - 1:
            payload_dict["reply_markup"] = reply_markup
        body = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with opener.open(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                raise RuntimeError("telegram api returned ok=false")
            mid = str(data["result"]["message_id"])
            if sent_ids is not None:
                sent_ids.append(mid)
            if not first_message_id:
                first_message_id = mid
    return first_message_id


def _sanitize_multipart_param(value: str, *, fallback: str = "") -> str:
    clean = str(value or "").replace("\r", "").replace("\n", "").replace('"', "").replace("\\", "")
    return clean or fallback


def _multipart(fields: dict[str, str], files: list[tuple[str, str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "----workbench-" + os.urandom(12).hex()
    out: list[bytes] = []
    for name, value in fields.items():
        safe_name = _sanitize_multipart_param(name, fallback="field")
        out.append(f"--{boundary}\r\n".encode("utf-8"))
        out.append(f'Content-Disposition: form-data; name="{safe_name}"\r\n\r\n'.encode("utf-8"))
        out.append(str(value).encode("utf-8"))
        out.append(b"\r\n")
    for name, filename, data, ctype in files:
        safe_name = _sanitize_multipart_param(name, fallback="file")
        safe_filename = _sanitize_multipart_param(filename, fallback="attachment")
        safe_ctype = str(ctype or "application/octet-stream").replace("\r", "").replace("\n", "")
        out.append(f"--{boundary}\r\n".encode("utf-8"))
        out.append(f'Content-Disposition: form-data; name="{safe_name}"; filename="{safe_filename}"\r\n'.encode("utf-8"))
        out.append(f"Content-Type: {safe_ctype}\r\n\r\n".encode("utf-8"))
        out.append(data)
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def _safe_outbox_file(relpath: str, outbox_files_dir: Path | None) -> Path | None:
    if not relpath or outbox_files_dir is None:
        return None
    name = str(relpath).strip()
    if not name or "/" in name or "\\" in name or ".." in name or name in (".", ".."):
        return None
    try:
        root = outbox_files_dir.resolve()
        target = (root / name).resolve()
        if target.parent != root or not target.is_file():
            return None
        return target
    except (OSError, ValueError, RuntimeError):
        return None


def _resolve_outbox_files_dir(outbox_files_dir: Path | str | None = None) -> Path | None:
    raw = outbox_files_dir or os.environ.get("WORKBENCH_OUTBOX_FILES_DIR", "").strip()
    if raw:
        return Path(raw)
    db_env = os.environ.get("WORKBENCH_DB", "").strip()
    return (Path(db_env).resolve().parent / "outbox_files") if db_env else None


def cleanup_outbox_files(
    attachments: list[dict],
    outbox_files_dir: Path | str | None,
    *,
    max_age_seconds: int = DEFAULT_OUTBOX_MAX_AGE_SECONDS,
) -> int:
    """Remove delivered/failed disk-backed attachment files and opportunistically sweep stale files."""
    if not outbox_files_dir:
        return 0
    outbox_dir = Path(outbox_files_dir)
    removed = 0
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        p = _safe_outbox_file(str(att.get("disk_relpath") or ""), outbox_dir)
        if p is not None:
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                print(f"outbox file cleanup failed ({p}): {exc}", file=sys.stderr)
    try:
        if outbox_dir.is_dir():
            cutoff = time.time() - max(0, int(max_age_seconds))
            for entry in outbox_dir.iterdir():
                try:
                    if entry.is_file() and entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                        removed += 1
                except OSError as exc:
                    print(f"outbox file sweep failed ({entry}): {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"outbox dir sweep failed ({outbox_dir}): {exc}", file=sys.stderr)
    return removed


def tg_send_with_attachments(
    bot_token: str,
    chat_id: str,
    text: str,
    attachments: list[dict],
    *,
    proxy: str = "",
    reply_markup: dict | None = None,
    sent_ids: list[str] | None = None,
    outbox_files_dir: Path | None = None,
) -> str:
    opener = _tg_opener(proxy)
    first_id = ""
    caption, overflow = text, ""
    if len(text) > _TG_CAPTION:
        cut = text.rfind("\n", 0, _TG_CAPTION) or text.rfind(" ", 0, _TG_CAPTION) or _TG_CAPTION
        caption, overflow = text[:cut].rstrip(), text[cut:].lstrip()
    unsent: list[dict] = []
    prepared: list[tuple[dict, str, str, str, bytes, str]] = []
    for idx, att in enumerate(attachments):
        kind = att.get("kind") or "document"
        verb = "sendPhoto" if kind == "photo" else "sendDocument"
        field = "photo" if kind == "photo" else "document"
        filename = att.get("name") or ""
        data: bytes | None = None
        suffix = ""
        if att.get("disk_relpath"):
            resolved = _safe_outbox_file(str(att["disk_relpath"]), outbox_files_dir)
            if resolved is not None:
                try:
                    data = resolved.read_bytes()
                    if not filename:
                        filename = resolved.name
                    suffix = Path(filename).suffix.lower() or resolved.suffix.lower()
                except OSError:
                    data = None
        if data is None and att.get("bytes_b64"):
            try:
                data = base64.b64decode(att["bytes_b64"], validate=True)
                if not filename:
                    filename = f"attachment{idx}.{'jpg' if kind == 'photo' else 'bin'}"
                suffix = Path(filename).suffix.lower()
            except (ValueError, TypeError):
                data = None
        if data is None and att.get("path"):
            root_env = (os.environ.get("WORKBENCH_ATTACHMENT_ROOT") or "").strip()
            if root_env:
                try:
                    allowed_root = Path(root_env).resolve()
                    resolved = Path(att["path"]).resolve(strict=True)
                    if resolved.is_relative_to(allowed_root) and resolved.is_file():
                        data = resolved.read_bytes()
                        if not filename:
                            filename = resolved.name
                        suffix = resolved.suffix.lower()
                except (OSError, ValueError, RuntimeError):
                    data = None
        if data is None:
            unsent.append(att)
            continue
        ctype = ("image/" + (suffix.lstrip(".") or "jpeg")) if kind == "photo" else "application/octet-stream"
        prepared.append((att, verb, field, filename or "attachment", data, ctype))
    will_send_tail = bool(overflow or unsent or not prepared)
    for idx, (att, verb, field, filename, data, ctype) in enumerate(prepared):
        fields = {"chat_id": chat_id}
        if idx == 0 and caption:
            fields["caption"] = caption
        if reply_markup and not will_send_tail and idx == len(prepared) - 1:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        body, content_type = _multipart(fields, [(field, filename, data, ctype)])
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/{verb}",
            data=body,
            headers={"Content-Type": content_type},
        )
        try:
            with opener.open(req, timeout=120 if len(data) > 512_000 else 30) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if not result.get("ok"):
                    raise RuntimeError("telegram api returned ok=false")
                mid = str(result["result"]["message_id"])
                if sent_ids is not None:
                    sent_ids.append(mid)
                if not first_id:
                    first_id = mid
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, OSError):
            unsent.append(att)
    tail = overflow
    if unsent:
        def _label(a: dict) -> str:
            hint = a.get("name") or (Path(a["path"]).name if a.get("path") else ("inline bytes" if a.get("bytes_b64") else "file"))
            return f"（附件未能上传：{a.get('kind', 'file')} {hint}）"
        tail = (tail + "\n" + "\n".join(_label(a) for a in unsent)).strip()
    if not first_id or tail:
        kwargs: dict[str, Any] = {}
        if proxy:
            kwargs["proxy"] = proxy
        if reply_markup:
            kwargs["reply_markup"] = reply_markup
        if sent_ids is not None:
            kwargs["sent_ids"] = sent_ids
        msg_id = tg_send(bot_token, chat_id, tail or text, **kwargs)
        if not first_id:
            first_id = msg_id
    return first_id


def format_telegram_text(payload: dict, text: str) -> str:
    """Format outbound Telegram text; Mind-Runtime proactive messages and direct owner files omit the [WorkBench] prefix."""
    if isinstance(payload, dict) and payload.get("kind") in ("mr_proactive", "owner_file"):
        return text
    return f"[WorkBench]\n{text}"


def should_collapse_telegram_notice(payload: dict, text: str) -> bool:
    """True when an outbound WorkBench Telegram notification should be sent collapsed by default
    (owner preference: compact 2-3 line summary card by default, expand details only on demand)."""
    if not isinstance(payload, dict):
        return False
    if payload.get("kind") in ("mr_proactive", "owner_file"):
        return False
    if "default_collapsed" in payload:
        return bool(payload["default_collapsed"])
    if os.environ.get("WORKBENCH_TG_DEFAULT_COLLAPSE", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if len(lines) <= 2 and len(str(text or "").strip()) <= 140:
        return False
    return True


def _clean_summary_line(line: str, limit: int = 84) -> str:
    flat = " ".join(str(line or "").split()).strip()
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def build_collapsed_telegram_text(payload: dict, text: str) -> str:
    """Distill a WorkBench Telegram notification into a crisp 2-3 line collapsed summary card."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return "[WorkBench] 通知（已折叠）"
    head = _clean_summary_line(lines[0], 72)
    task_line = next((ln for ln in lines[1:] if ln.startswith(("任务：", "任务:"))), "")
    takeaway = ""
    for prefix in ("卡点：", "卡在：", "结论：", "问题：", "做了什么：", "待你验证：", "说明：", "原因：", "退出码：", "报错摘要："):
        hit = next((ln for ln in lines[1:] if ln.startswith(prefix)), "")
        if hit:
            takeaway = _clean_summary_line(hit, 96)
            break
    if not takeaway:
        fallback = next((ln for ln in lines[1:] if ln != task_line and not ln.startswith("——")), "")
        if fallback:
            takeaway = _clean_summary_line(fallback, 96)
    parts = [f"[WorkBench] {head}"]
    if task_line and task_line != lines[0]:
        parts.append(_clean_summary_line(task_line, 76))
    if takeaway:
        parts.append(takeaway)
    return "\n".join(parts)


def notify_mind_runtime_receipt(
    mr_url: str,
    mr_token: str | None,
    mr_meta: dict,
    *,
    ok: bool,
    receipt_id: str = "",
    delivered_at: str | None = None,
    fail_reason: str = "delivery_failed",
) -> None:
    """Direct callback helper (includes exact UTC delivered_at on commit)."""
    if not mr_url or not isinstance(mr_meta, dict):
        return
    agent_id = str(mr_meta.get("agent_id") or "").strip()
    wake_id = str(mr_meta.get("wake_id") or "").strip()
    if not agent_id or not wake_id:
        return
    if ok:
        path = "/v1/proactive/commit"
        body: dict[str, object] = {
            "agent_id": agent_id,
            "wake_id": wake_id,
            "delivery_receipt_id": receipt_id,
            "channel": "telegram",
            "delivered_at": delivered_at or utc_now(),
        }
    else:
        path = "/v1/proactive/abort"
        body = {
            "agent_id": agent_id,
            "wake_id": wake_id,
            "reason": fail_reason or "delivery_failed",
        }
    headers = {"Content-Type": "application/json"}
    if mr_token:
        headers["Authorization"] = f"Bearer {mr_token}"
    req = urllib.request.Request(
        mr_url.rstrip("/") + path,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=15) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001
        print(f"mind_runtime receipt callback failed ({path} wake={wake_id}): {exc}", file=sys.stderr)


def build_outbound_card_payload(
    workspace: str,
    item: dict,
    payload: dict,
    bot_id: str,
    chat_id: str,
    msg_id: str,
) -> dict:
    human_id = payload.get("human_action_id") or payload.get("human_request_id")
    approval_id = payload.get("approval_id")
    if human_id:
        kind = "ask_human"
    elif approval_id:
        kind = "approval"
    else:
        kind = "report"
    card: dict[str, Any] = {
        "workspace_id": workspace,
        "platform": "telegram",
        "bot_id": str(bot_id),
        "chat_id": str(chat_id),
        "message_id": str(msg_id),
        "kind": kind,
        "delivery_id": item.get("delivery_id"),
    }
    task_id = item.get("task_id") or payload.get("task_id")
    if task_id:
        card["task_id"] = task_id
    if human_id:
        card["human_request_id"] = human_id
    if approval_id:
        card["approval_id"] = approval_id
    if payload.get("assignment_id"):
        card["assignment_id"] = payload["assignment_id"]
    if payload.get("deliverable_id"):
        card["deliverable_id"] = payload["deliverable_id"]
    return card


def load_bot_tokens(env: dict[str, str] | None = None) -> dict[str, str]:
    """Load bot_id -> token mapping from WORKBENCH_BOT_TOKENS_JSON and fallback env vars."""
    src = env if env is not None else dict(os.environ)
    tokens: dict[str, str] = {}
    raw_json = (src.get("WORKBENCH_BOT_TOKENS_JSON") or "").strip()
    if raw_json:
        parsed = json.loads(raw_json)
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                    tokens[k.strip()] = v.strip()
    for bot_key, env_key in (
        ("default", "WORKBOT_TELEGRAM_TOKEN"),
        ("default", "TG_BOT_TOKEN"),
        ("default", "TELEGRAM_BOT_TOKEN"),
        ("companion", "COMPANION_BOT_TOKEN"),
    ):
        val = (src.get(env_key) or "").strip()
        if val and bot_key not in tokens:
            tokens[bot_key] = val
    return tokens


def resolve_bot_token(tokens: dict[str, str], bot_id: str, *, is_proactive: bool = False) -> str | None:
    if bot_id in tokens:
        return tokens[bot_id]
    if is_proactive:
        return tokens.get("companion") or tokens.get("default")
    return tokens.get("default") or tokens.get("companion")


_DEFAULT_STATEBAR_LOCK = threading.Lock()
_DEFAULT_STATEBAR_CACHE: tuple[tuple[str, str, str, str, str], Any] | None = None


def _get_shared_statebar_bridge() -> Any | None:
    """Return a process-wide reused StatebarBridge matching current env vars (preserves 30s local TTL cache)."""
    sb_url = os.environ.get("WORKBENCH_STATEBAR_URL", "").strip()
    bus_url = os.environ.get("WORKBENCH_BUS_URL", "").strip()
    if not sb_url and not bus_url:
        return None
    key = (
        sb_url,
        os.environ.get("WORKBENCH_STATEBAR_TOKEN", "").strip(),
        bus_url,
        os.environ.get("WORKBENCH_BUS_TOKEN", "").strip(),
        os.environ.get("WORKBENCH_STATEBAR_SUBJECT", "default-user").strip() or "default-user",
    )
    global _DEFAULT_STATEBAR_CACHE
    with _DEFAULT_STATEBAR_LOCK:
        if _DEFAULT_STATEBAR_CACHE is not None and _DEFAULT_STATEBAR_CACHE[0] == key:
            return _DEFAULT_STATEBAR_CACHE[1]
        from .statebar_bridge import StatebarBridge
        bridge = StatebarBridge()
        _DEFAULT_STATEBAR_CACHE = (key, bridge)
        return bridge


def _wb_post(wb_url: str, token: str, path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        wb_url.rstrip("/") + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-WorkBench-Worker": "delivery-outbox",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _filter_kwargs(fn: Any, candidates: dict[str, Any]) -> dict[str, Any]:
    params = inspect.signature(fn).parameters
    return {k: v for k, v in candidates.items() if k in params}


def dispatch_once(
    *,
    wb_url: str,
    wb_token: str,
    workspace: str,
    bot_tokens: dict[str, str],
    mr_url: str = "",
    mr_token: str | None = None,
    proxy: str = "",
    limit: int = 10,
    statebar_bridge: Any | None = None,
    outbox_files_dir: Path | str | None = None,
    outbox_max_age_seconds: int = DEFAULT_OUTBOX_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    eff_outbox_dir = _resolve_outbox_files_dir(outbox_files_dir)
    settled_attachments: list[dict] = []
    claimed = (
        _wb_post(wb_url, wb_token, "/v1/delivery/claim", {"workspace_id": workspace, "limit": limit}).get("result") or []
        if bot_tokens
        else []
    )
    eff_statebar = statebar_bridge
    dnd_state: dict[str, Any] | None = None
    if eff_statebar is not None and claimed:
        try:
            dnd_state = eff_statebar.read_dnd_state()
        except Exception:  # noqa: BLE001
            dnd_state = None
    elif claimed:
        # Query the WorkBench server first so pushed snapshots (/v1/statebar/push) are visible across containers/processes.
        try:
            dnd_resp = _wb_post(wb_url, wb_token, "/v1/statebar/dnd", {"workspace_id": workspace})
            res_dnd = dnd_resp.get("result") if isinstance(dnd_resp, dict) else None
            if isinstance(res_dnd, dict) and res_dnd.get("available"):
                dnd_state = res_dnd
        except Exception:  # noqa: BLE001
            dnd_state = None
        if dnd_state is None:
            shared_sb = _get_shared_statebar_bridge()
            if shared_sb is not None:
                try:
                    dnd_state = shared_sb.read_dnd_state()
                except Exception:  # noqa: BLE001
                    dnd_state = None
    sent, failed, deferred = 0, 0, 0
    for item in claimed:
        did = item["delivery_id"]
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else json.loads(item.get("payload_json") or "{}")
        attachments = payload.get("attachments") if isinstance(payload, dict) and isinstance(payload.get("attachments"), list) else []
        if item.get("channel") != "telegram":
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace, "delivery_id": did, "status": "failed",
                "fail_reason": "unsupported_channel",
            })
            settled_attachments.extend(attachments)
            failed += 1
            continue
        text = (payload.get("text") or "").strip() if isinstance(payload, dict) else ""
        if not text:
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace, "delivery_id": did, "status": "failed",
                "fail_reason": "empty_text",
            })
            settled_attachments.extend(attachments)
            failed += 1
            continue
        if dnd_state is not None:
            from .statebar_bridge import should_defer_notice
            defer, defer_reason = should_defer_notice(payload, dnd_state)
            if defer:
                _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                    "workspace_id": workspace,
                    "delivery_id": did,
                    "status": "retry",
                    "fail_reason": defer_reason,
                    "retry_after_seconds": 600,
                    "consume_attempt": False,
                })
                deferred += 1
                continue
        binding = item.get("recipient_binding")
        if not isinstance(binding, dict) or not binding.get("external_user_id"):
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace, "delivery_id": did, "status": "cancelled",
                "provider_message_id": "web-portal-only", "fail_reason": "no_telegram_identity",
            })
            settled_attachments.extend(attachments)
            continue
        bot_id = str(binding.get("bot_id") or "")
        chat_id = str(binding["external_user_id"])
        is_proactive = isinstance(payload, dict) and payload.get("kind") == "mr_proactive"
        token = resolve_bot_token(bot_tokens, bot_id, is_proactive=is_proactive)
        if not token:
            deferred += 1
            continue
        try:
            collapse_default = should_collapse_telegram_notice(payload, text)
            full_text = (
                build_collapsed_telegram_text(payload, text)
                if collapse_default
                else format_telegram_text(payload, text)
            )
            reply_markup = build_telegram_reply_markup(
                payload,
                task_id=item.get("task_id"),
                outbox_id=did,
                collapsed=collapse_default,
            )
            sent_ids: list[str] = []
            if attachments:
                att_kwargs: dict[str, Any] = {
                    "proxy": proxy,
                    **_filter_kwargs(
                        tg_send_with_attachments,
                        {"reply_markup": reply_markup, "sent_ids": sent_ids, "outbox_files_dir": eff_outbox_dir},
                    ),
                }
                msg_id = tg_send_with_attachments(token, chat_id, full_text, attachments, **att_kwargs)
            else:
                send_kwargs: dict[str, Any] = {
                    "proxy": proxy,
                    **_filter_kwargs(tg_send, {"reply_markup": reply_markup, "sent_ids": sent_ids}),
                }
                msg_id = tg_send(token, chat_id, full_text, **send_kwargs)
            delivered_at = utc_now()
            if not is_proactive:
                for registered_mid in (sent_ids or [msg_id]):
                    try:
                        card_body = build_outbound_card_payload(workspace, item, payload, bot_id, chat_id, registered_mid)
                        _wb_post(wb_url, wb_token, "/v1/intake/outbound_card", card_body)
                    except Exception as exc:  # noqa: BLE001
                        print(f"outbound_card registration failed for {did} ({registered_mid}): {exc}", file=sys.stderr)
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace,
                "delivery_id": did,
                "status": "sent",
                "provider_message_id": f"tg:{chat_id}:{msg_id}",
                "delivered_at": delivered_at,
            })
            settled_attachments.extend(attachments)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            action, fail_reason, retry_after = classify_telegram_error(exc)
            print(f"telegram delivery error for {did}: action={action} reason={fail_reason} ({exc})", file=sys.stderr)
            if action == "failed":
                _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                    "workspace_id": workspace, "delivery_id": did, "status": "failed",
                    "fail_reason": fail_reason,
                })
                settled_attachments.extend(attachments)
            elif action == "retry":
                _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                    "workspace_id": workspace, "delivery_id": did, "status": "retry",
                    "fail_reason": fail_reason,
                    "retry_after_seconds": retry_after,
                })
            failed += 1

    callbacks_res: dict[str, Any] = {"sent": [], "still_pending": [], "dead": []}
    if mr_url:
        try:
            resp = _wb_post(wb_url, wb_token, "/v1/delivery/callbacks/flush", {
                "workspace_id": workspace,
                "mr_url": mr_url,
                "mr_token": mr_token,
            })
            callbacks_res = resp.get("result") or callbacks_res
        except Exception as exc:  # noqa: BLE001
            print(f"delivery callbacks flush failed: {exc}", file=sys.stderr)

    cleaned_files = 0
    try:
        cleaned_files = cleanup_outbox_files(
            settled_attachments,
            eff_outbox_dir,
            max_age_seconds=outbox_max_age_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"outbox file cleanup failed: {exc}", file=sys.stderr)

    return {
        "claimed": len(claimed),
        "sent": sent,
        "failed": failed,
        "deferred": deferred,
        "cleaned_files": cleaned_files,
        "callbacks": callbacks_res,
    }


def run_dispatcher(
    *,
    once: bool = True,
    interval_seconds: float = 5.0,
    wb_url: str | None = None,
    wb_token: str | None = None,
    workspace: str | None = None,
    mr_url: str | None = None,
    mr_token: str | None = None,
    proxy: str | None = None,
) -> int:
    url = (wb_url or os.environ.get("WORKBENCH_URL", "http://127.0.0.1:8790")).rstrip("/")
    token = (wb_token or os.environ.get("WORKBENCH_HOST_TOKEN") or "").strip()
    ws = (workspace or os.environ.get("WORKBENCH_WORKSPACE") or os.environ.get("WORKBENCH_DASHBOARD_WORKSPACE") or "work").strip()
    bot_tokens = load_bot_tokens()
    eff_mr_url = (mr_url if mr_url is not None else os.environ.get("MR_HTTP_URL", "")).strip()
    eff_mr_token = (mr_token if mr_token is not None else os.environ.get("MR_HTTP_TOKEN", "")).strip() or None
    eff_proxy = (proxy if proxy is not None else os.environ.get("TELEGRAM_PROXY", "")).strip()
    eff_outbox_dir = _resolve_outbox_files_dir()
    eff_max_age = int(os.environ.get("WORKBENCH_OUTBOX_MAX_AGE_SECONDS", "").strip() or DEFAULT_OUTBOX_MAX_AGE_SECONDS)
    if not token:
        print("missing required WORKBENCH_HOST_TOKEN", file=sys.stderr)
        return 1
    if not bot_tokens:
        print(
            "no Telegram bot token configured; skipping /v1/delivery/claim and flushing callbacks only",
            file=sys.stderr,
        )
    while True:
        try:
            res = dispatch_once(
                wb_url=url,
                wb_token=token,
                workspace=ws,
                bot_tokens=bot_tokens,
                mr_url=eff_mr_url,
                mr_token=eff_mr_token,
                proxy=eff_proxy,
                outbox_files_dir=eff_outbox_dir,
                outbox_max_age_seconds=eff_max_age,
            )
            if res["sent"] or res["failed"] or res.get("cleaned_files") or (res["callbacks"].get("sent")):
                print(json.dumps(res, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            print(f"outbox dispatch tick failed: {exc}", file=sys.stderr)
            if once:
                return 1
        if once:
            return 0
        time.sleep(max(0.5, float(interval_seconds)))
