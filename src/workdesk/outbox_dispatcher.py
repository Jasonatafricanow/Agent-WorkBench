"""Built-in delivery outbox dispatcher (Telegram carrier + transactional MR callback flush).

Zero direct SQLite access for identity lookup: `/v1/delivery/claim` returns
`recipient_binding` from the WorkBench server, `/v1/delivery/settle` records
the UTC `delivered_at` and atomically enqueues any Mind-Runtime proactive
callback in `delivery_callbacks`, and `/v1/delivery/callbacks/flush` (or direct
`flush_delivery_callbacks`) reconciles callbacks across restarts.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .storage import utc_now

TG_CHUNK = 3900
_TG_CAPTION = 1000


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


def build_telegram_reply_markup(payload: dict) -> dict | None:
    """Attach a Telegram inline sign-off button for compliance-passed deliverables."""
    if not isinstance(payload, dict):
        return None
    did = str(payload.get("deliverable_id") or "").strip()
    if payload.get("one_click_accept") and did and len(did) <= 55:
        return {"inline_keyboard": [[{"text": "✅ 确认收货并结案", "callback_data": f"accept:{did}"}]]}
    return None


def tg_send(bot_token: str, chat_id: str, text: str, *, proxy: str = "",
            reply_markup: dict | None = None) -> str:
    opener = _tg_opener(proxy)
    parts = _split_for_telegram(text)
    first_message_id = ""
    for idx, part in enumerate(parts):
        prefix = f"({idx + 1}/{len(parts)}) " if len(parts) > 1 else ""
        payload_dict: dict[str, Any] = {"chat_id": chat_id, "text": prefix + part}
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
            if not first_message_id:
                first_message_id = str(data["result"]["message_id"])
    return first_message_id


def _multipart(fields: dict[str, str], files: list[tuple[str, str, bytes, str]]) -> tuple[bytes, str]:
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


def tg_send_with_attachments(
    bot_token: str,
    chat_id: str,
    text: str,
    attachments: list[dict],
    *,
    proxy: str = "",
) -> str:
    opener = _tg_opener(proxy)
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
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/{verb}",
            data=body,
            headers={"Content-Type": content_type},
        )
        try:
            with opener.open(req, timeout=30) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if not result.get("ok"):
                    raise RuntimeError("telegram api returned ok=false")
                if not first_id:
                    first_id = str(result["result"]["message_id"])
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, OSError):
            unsent.append(att)
    tail = overflow
    if unsent:
        def _label(a: dict) -> str:
            hint = a.get("name") or (Path(a["path"]).name if a.get("path") else ("inline bytes" if a.get("bytes_b64") else "file"))
            return f"（附件未能上传：{a.get('kind', 'file')} {hint}）"
        tail = (tail + "\n" + "\n".join(_label(a) for a in unsent)).strip()
    if not first_id or tail:
        msg_id = tg_send(bot_token, chat_id, tail or text, proxy=proxy) if proxy else tg_send(bot_token, chat_id, tail or text)
        if not first_id:
            first_id = msg_id
    return first_id


def format_telegram_text(payload: dict, text: str) -> str:
    """Format outbound Telegram text; Mind-Runtime proactive messages omit the [WorkBench] prefix."""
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
) -> dict[str, Any]:
    claimed = (
        _wb_post(wb_url, wb_token, "/v1/delivery/claim", {"workspace_id": workspace, "limit": limit}).get("result") or []
        if bot_tokens
        else []
    )
    sent, failed, deferred = 0, 0, 0
    for item in claimed:
        did = item["delivery_id"]
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else json.loads(item.get("payload_json") or "{}")
        if item.get("channel") != "telegram":
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace, "delivery_id": did, "status": "failed",
                "fail_reason": "unsupported_channel",
            })
            failed += 1
            continue
        text = (payload.get("text") or "").strip() if isinstance(payload, dict) else ""
        if not text:
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace, "delivery_id": did, "status": "failed",
                "fail_reason": "empty_text",
            })
            failed += 1
            continue
        binding = item.get("recipient_binding")
        if not isinstance(binding, dict) or not binding.get("external_user_id"):
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace, "delivery_id": did, "status": "cancelled",
                "provider_message_id": "web-portal-only", "fail_reason": "no_telegram_identity",
            })
            continue
        bot_id = str(binding.get("bot_id") or "")
        chat_id = str(binding["external_user_id"])
        is_proactive = isinstance(payload, dict) and payload.get("kind") == "mr_proactive"
        token = resolve_bot_token(bot_tokens, bot_id, is_proactive=is_proactive)
        if not token:
            deferred += 1
            continue
        attachments = payload.get("attachments") if isinstance(payload, dict) and isinstance(payload.get("attachments"), list) else []
        try:
            full_text = format_telegram_text(payload, text)
            reply_markup = build_telegram_reply_markup(payload)
            if attachments:
                msg_id = tg_send_with_attachments(token, chat_id, full_text, attachments, proxy=proxy)
            elif reply_markup:
                msg_id = tg_send(token, chat_id, full_text, proxy=proxy, reply_markup=reply_markup)
            else:
                msg_id = tg_send(token, chat_id, full_text, proxy=proxy)
            delivered_at = utc_now()
            if not is_proactive:
                try:
                    card_body = build_outbound_card_payload(workspace, item, payload, bot_id, chat_id, msg_id)
                    _wb_post(wb_url, wb_token, "/v1/intake/outbound_card", card_body)
                except Exception as exc:  # noqa: BLE001
                    print(f"outbound_card registration failed for {did}: {exc}", file=sys.stderr)
            _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                "workspace_id": workspace,
                "delivery_id": did,
                "status": "sent",
                "provider_message_id": f"tg:{chat_id}:{msg_id}",
                "delivered_at": delivered_at,
            })
            sent += 1
        except Exception as exc:  # noqa: BLE001
            action, fail_reason, retry_after = classify_telegram_error(exc)
            print(f"telegram delivery error for {did}: action={action} reason={fail_reason} ({exc})", file=sys.stderr)
            if action == "failed":
                _wb_post(wb_url, wb_token, "/v1/delivery/settle", {
                    "workspace_id": workspace, "delivery_id": did, "status": "failed",
                    "fail_reason": fail_reason,
                })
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

    return {
        "claimed": len(claimed),
        "sent": sent,
        "failed": failed,
        "deferred": deferred,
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
            )
            if res["sent"] or res["failed"] or (res["callbacks"].get("sent")):
                print(json.dumps(res, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            print(f"outbox dispatch tick failed: {exc}", file=sys.stderr)
            if once:
                return 1
        if once:
            return 0
        time.sleep(max(0.5, float(interval_seconds)))
