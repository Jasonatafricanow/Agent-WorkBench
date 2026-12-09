#!/usr/bin/env python3
"""Drain WorkBench delivery_outbox via /v1/delivery/claim -> Telegram Bot API -> /v1/delivery/settle."""
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:
    import fcntl  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - only used by Linux cron; tests import helpers
    fcntl = None  # type: ignore[assignment]

WB_URL = os.environ.get("WORKBENCH_URL", "http://127.0.0.1:8790").rstrip("/")
WB_ENV = Path(os.environ.get("WORKBENCH_ENV_FILE", "/srv/example/personal-apps/workbench/workbench.env"))
TG_ENV = Path(os.environ.get("TELEGRAM_ENV_FILE", "/srv/example/xiyue-home/.env"))
WB_DB = Path(os.environ.get("WORKBENCH_DB", "/srv/example/personal-apps/workbench/data/workbench.sqlite"))
PROXY = os.environ.get("TELEGRAM_PROXY", "http://127.0.0.1:7890")
LOCK_FILE = Path(os.environ.get("WORKBENCH_OUTBOX_LOCK", "/tmp/workbench-outbox-dispatcher.lock"))


def read_env(path: Path) -> dict[str, str]:
    out = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def wb_post(path: str, token: str, payload: dict) -> dict:
    req = urllib.request.Request(
        WB_URL + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-WorkBench-Worker": "delivery-outbox",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_identity(principal_id: str) -> tuple[str, str] | None:
    """Return (bot_id, external_user_id) for a Telegram-bound principal."""
    con = sqlite3.connect(str(WB_DB), timeout=5)
    try:
        row = con.execute(
            "SELECT bot_id, external_user_id FROM external_identities WHERE provider='telegram' AND principal_id=? LIMIT 1",
            (principal_id,),
        ).fetchone()
        return (str(row[0]), str(row[1])) if row else None
    finally:
        con.close()


TG_CHUNK = 3900  # leave headroom under Telegram's 4096-char hard limit for headers


def _split_for_telegram(text: str) -> list[str]:
    """Split a long notice into Telegram-sized chunks on paragraph then line boundaries,
    so the owner reads the whole thing instead of a silent truncation mid-sentence."""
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


def _tg_opener() -> urllib.request.OpenerDirector:
    handlers = [urllib.request.ProxyHandler({"https": PROXY, "http": PROXY})] if PROXY else [urllib.request.ProxyHandler({})]
    return urllib.request.build_opener(*handlers)


def tg_send(bot_token: str, chat_id: str, text: str) -> str:
    opener = _tg_opener()
    parts = _split_for_telegram(text)
    first_message_id = ""
    for idx, part in enumerate(parts):
        prefix = f"({idx + 1}/{len(parts)}) " if len(parts) > 1 else ""
        body = json.dumps({"chat_id": chat_id, "text": prefix + part}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with opener.open(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                raise RuntimeError("telegram api returned ok=false")
            if not first_message_id:
                first_message_id = str(data["result"]["message_id"])
    return first_message_id


def _multipart(fields: dict[str, str], files: list[tuple[str, str, bytes, str]]) -> tuple[bytes, str]:
    """Build a multipart/form-data body. files: (name, filename, bytes, content_type)."""
    boundary = "----workbench-" + os.urandom(12).hex()
    out: list[bytes] = []
    for name, value in fields.items():
        out.append(f"--{boundary}\r\n".encode("utf-8"))
        out.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        out.append(str(value).encode("utf-8"))
        out.append(b"\r\n")
    for name, filename, data, ctype in files:
        out.append(f"--{boundary}\r\n".encode("utf-8"))
        out.append(f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode("utf-8"))
        out.append(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
        out.append(data)
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


_TG_CAPTION = 1000  # Telegram 1024-char caption limit, with headroom


def tg_send_with_attachments(bot_token: str, chat_id: str, text: str, attachments: list[dict]) -> str:
    """Send each attachment with Telegram's sendPhoto/sendDocument. The first one carries the text as caption;
    overflow and anything the API rejects falls back to sendMessage so the notice always lands.
    attachments[i] = {'kind': 'photo'|'document', 'name': optional, and either 'path' (readable on this host)
    or 'bytes_b64' (standard base64 of the raw bytes, for executors on other machines)}."""
    import base64
    opener = _tg_opener()
    first_id = ""
    caption, overflow = text, ""
    if len(text) > _TG_CAPTION:
        cut = text.rfind("\n", 0, _TG_CAPTION) or text.rfind(" ", 0, _TG_CAPTION) or _TG_CAPTION
        caption, overflow = text[:cut].rstrip(), text[cut:].lstrip()
    unsent: list[dict] = []
    for idx, att in enumerate(attachments):
        kind = att.get("kind") or "document"
        verb = "sendPhoto" if kind == "photo" else "sendDocument"
        field = "photo" if kind == "photo" else "document"
        filename = att.get("name") or ""
        data: bytes | None = None
        suffix = ""
        if att.get("bytes_b64"):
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
        fields = {"chat_id": chat_id}
        if idx == 0 and caption:
            fields["caption"] = caption
        ctype = ("image/" + (suffix.lstrip(".") or "jpeg")) if kind == "photo" else "application/octet-stream"
        body, content_type = _multipart(fields, [(field, filename or "attachment", data, ctype)])
        req = urllib.request.Request(f"https://api.telegram.org/bot{bot_token}/{verb}", data=body,
                                     headers={"Content-Type": content_type})
        try:
            with opener.open(req, timeout=30) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if not result.get("ok"):
                    raise RuntimeError("telegram api returned ok=false")
                if not first_id:
                    first_id = str(result["result"]["message_id"])
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, OSError):
            unsent.append(att)
    # Anything still unsent (missing file, API refused, caption overflow) goes as a plain-text notice —
    # the owner reads intent rather than a bare local path, as the owner asked on 2026-12-06.
    tail = overflow
    if unsent:
        def _label(a: dict) -> str:
            hint = a.get("name") or (Path(a["path"]).name if a.get("path") else ("inline bytes" if a.get("bytes_b64") else "file"))
            return f"（附件未能上传：{a.get('kind', 'file')} {hint}）"
        tail = (tail + "\n" + "\n".join(_label(a) for a in unsent)).strip()
    if not first_id or tail:
        msg_id = tg_send(bot_token, chat_id, tail or text)
        if not first_id:
            first_id = msg_id
    return first_id


def format_telegram_text(payload: dict, text: str) -> str:
    """Format outbound Telegram text; Mind-Runtime proactive companion messages omit the [WorkBench] prefix."""
    if isinstance(payload, dict) and payload.get("kind") == "mr_proactive":
        return text
    return f"[WorkBench]\n{text}"


def notify_mind_runtime_receipt(
    mr_url: str,
    mr_token: str | None,
    mr_meta: dict,
    *,
    ok: bool,
    receipt_id: str = "",
    fail_reason: str = "delivery_failed",
) -> None:
    """Callback Mind-Runtime /v1/proactive/commit or /v1/proactive/abort directly (bypassing HTTP proxies)."""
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
    except Exception as exc:  # noqa: BLE001 - never block outbox_dispatcher settle
        print(f"mind_runtime receipt callback failed ({path} wake={wake_id}): {exc}", file=sys.stderr)


def build_outbound_card_payload(workspace: str, item: dict, payload: dict,
                                bot_id: str, chat_id: str, msg_id: str) -> dict:
    """Build /v1/intake/outbound_card registration body for a sent Telegram delivery."""
    human_id = payload.get("human_action_id") or payload.get("human_request_id")
    approval_id = payload.get("approval_id")
    if human_id:
        kind = "ask_human"
    elif approval_id:
        kind = "approval"
    else:
        kind = "report"
    card: dict = {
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
    return card


def main() -> int:
    with open(LOCK_FILE, "w") as lock:
        if fcntl is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
        wb_env = read_env(WB_ENV)
        tg_env = read_env(TG_ENV)
        wb_token = os.environ.get("WORKBENCH_HOST_TOKEN") or wb_env.get("WORKBENCH_HOST_TOKEN")
        companion_bot_token = os.environ.get("XIYUE_BOT_TOKEN") or tg_env.get("XIYUE_BOT_TOKEN")
        workbot_token = os.environ.get("WORKBOT_TELEGRAM_TOKEN") or wb_env.get("WORKBOT_TELEGRAM_TOKEN") or tg_env.get("WORKBOT_TELEGRAM_TOKEN")
        mr_url = (os.environ.get("MR_HTTP_URL") or wb_env.get("MR_HTTP_URL") or tg_env.get("MR_HTTP_URL") or "").strip()
        mr_token = (os.environ.get("MR_HTTP_TOKEN") or wb_env.get("MR_HTTP_TOKEN") or tg_env.get("MR_HTTP_TOKEN") or "").strip() or None
        if not wb_token or not (companion_bot_token or workbot_token):
            print("missing required env tokens", file=sys.stderr)
            return 1
        workspace = os.environ.get("WORKBENCH_WORKSPACE") or wb_env.get("WORKBENCH_DASHBOARD_WORKSPACE") or "work"
        claimed = wb_post("/v1/delivery/claim", wb_token, {"workspace_id": workspace, "limit": 10}).get("result") or []
        sent, failed, deferred = 0, 0, 0
        for item in claimed:
            did = item["delivery_id"]
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else json.loads(item.get("payload_json") or "{}")
            mr_meta = payload.get("mr_proactive") if isinstance(payload, dict) and isinstance(payload.get("mr_proactive"), dict) else None
            if item.get("channel") != "telegram":
                wb_post("/v1/delivery/settle", wb_token, {"workspace_id": workspace, "delivery_id": did, "status": "failed"})
                if mr_meta is not None:
                    notify_mind_runtime_receipt(mr_url, mr_token, mr_meta, ok=False, fail_reason="unsupported_channel")
                failed += 1
                continue
            ident = tg_identity(item["recipient_id"])
            text = (payload.get("text") or "").strip() if isinstance(payload, dict) else ""
            if not text:
                wb_post("/v1/delivery/settle", wb_token, {"workspace_id": workspace, "delivery_id": did, "status": "failed"})
                if mr_meta is not None:
                    notify_mind_runtime_receipt(mr_url, mr_token, mr_meta, ok=False, fail_reason="empty_text")
                failed += 1
                continue
            if not ident:
                # Recipient has no Telegram binding (uses fnOS Web Requester Portal); settle cleanly as cancelled
                wb_post("/v1/delivery/settle", wb_token, {
                    "workspace_id": workspace, "delivery_id": did,
                    "status": "cancelled", "provider_message_id": "web-portal-only",
                })
                if mr_meta is not None:
                    notify_mind_runtime_receipt(mr_url, mr_token, mr_meta, ok=False, fail_reason="no_telegram_identity")
                continue
            bot_id, chat_id = ident
            if isinstance(payload, dict) and payload.get("kind") == "mr_proactive":
                token = companion_bot_token
            else:
                token = workbot_token if (bot_id != "xiyue" and workbot_token) else companion_bot_token
            if not token:
                deferred += 1
                continue
            attachments = payload.get("attachments") if isinstance(payload, dict) and isinstance(payload.get("attachments"), list) else []
            try:
                full_text = format_telegram_text(payload, text)
                if attachments:
                    msg_id = tg_send_with_attachments(token, chat_id, full_text, attachments)
                else:
                    msg_id = tg_send(token, chat_id, full_text)
                if not (isinstance(payload, dict) and payload.get("kind") == "mr_proactive"):
                    try:
                        card_body = build_outbound_card_payload(workspace, item, payload, bot_id, chat_id, msg_id)
                        wb_post("/v1/intake/outbound_card", wb_token, card_body)
                    except Exception as exc:  # noqa: BLE001 - never block settle after Telegram send
                        print(f"outbound_card registration failed for {did}: {exc}", file=sys.stderr)
                wb_post("/v1/delivery/settle", wb_token, {
                    "workspace_id": workspace, "delivery_id": did, "status": "sent",
                    "provider_message_id": f"tg:{chat_id}:{msg_id}",
                })
                if mr_meta is not None:
                    notify_mind_runtime_receipt(
                        mr_url, mr_token, mr_meta,
                        ok=True, receipt_id=f"wb:{did}:tg:{chat_id}:{msg_id}",
                    )
                sent += 1
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 403):
                    wb_post("/v1/delivery/settle", wb_token, {"workspace_id": workspace, "delivery_id": did, "status": "failed"})
                    if mr_meta is not None:
                        notify_mind_runtime_receipt(
                            mr_url, mr_token, mr_meta,
                            ok=False, fail_reason=f"telegram_http_{exc.code}",
                        )
                failed += 1
        if sent or failed:
            print(json.dumps({"claimed": len(claimed), "sent": sent, "failed": failed, "deferred": deferred}))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
