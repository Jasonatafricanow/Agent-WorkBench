#!/usr/bin/env python3
"""Drain WorkBench delivery_outbox via /v1/delivery/claim -> Telegram Bot API -> /v1/delivery/settle."""
import fcntl
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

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


def tg_send(bot_token: str, chat_id: str, text: str) -> str:
    handlers = [urllib.request.ProxyHandler({"https": PROXY, "http": PROXY})] if PROXY else [urllib.request.ProxyHandler({})]
    opener = urllib.request.build_opener(*handlers)
    body = json.dumps({"chat_id": chat_id, "text": text[:4000]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with opener.open(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise RuntimeError("telegram api returned ok=false")
        return str(data["result"]["message_id"])


def main() -> int:
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    wb_env = read_env(WB_ENV)
    tg_env = read_env(TG_ENV)
    wb_token = os.environ.get("WORKBENCH_HOST_TOKEN") or wb_env.get("WORKBENCH_HOST_TOKEN")
    companion_bot_token = os.environ.get("XIYUE_BOT_TOKEN") or tg_env.get("XIYUE_BOT_TOKEN")
    workbot_token = os.environ.get("WORKBOT_TELEGRAM_TOKEN") or wb_env.get("WORKBOT_TELEGRAM_TOKEN") or tg_env.get("WORKBOT_TELEGRAM_TOKEN")
    if not wb_token or not (companion_bot_token or workbot_token):
        print("missing required env tokens", file=sys.stderr)
        return 1
    workspace = os.environ.get("WORKBENCH_WORKSPACE") or wb_env.get("WORKBENCH_DASHBOARD_WORKSPACE") or "work"
    claimed = wb_post("/v1/delivery/claim", wb_token, {"workspace_id": workspace, "limit": 10}).get("result") or []
    sent, failed, deferred = 0, 0, 0
    for item in claimed:
        did = item["delivery_id"]
        if item.get("channel") != "telegram":
            wb_post("/v1/delivery/settle", wb_token, {"workspace_id": workspace, "delivery_id": did, "status": "failed"})
            failed += 1
            continue
        ident = tg_identity(item["recipient_id"])
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else json.loads(item.get("payload_json") or "{}")
        text = (payload.get("text") or "").strip()
        if not text:
            wb_post("/v1/delivery/settle", wb_token, {"workspace_id": workspace, "delivery_id": did, "status": "failed"})
            failed += 1
            continue
        if not ident:
            # Recipient has no Telegram binding (uses fnOS Web Requester Portal); settle cleanly as cancelled
            wb_post("/v1/delivery/settle", wb_token, {
                "workspace_id": workspace, "delivery_id": did,
                "status": "cancelled", "provider_message_id": "web-portal-only",
            })
            continue
        bot_id, chat_id = ident
        token = workbot_token if (bot_id != "xiyue" and workbot_token) else companion_bot_token
        if not token:
            deferred += 1
            continue
        try:
            msg_id = tg_send(token, chat_id, f"[WorkBench]\n{text}")
            wb_post("/v1/delivery/settle", wb_token, {
                "workspace_id": workspace, "delivery_id": did, "status": "sent",
                "provider_message_id": f"tg:{chat_id}:{msg_id}",
            })
            sent += 1
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 403):
                wb_post("/v1/delivery/settle", wb_token, {"workspace_id": workspace, "delivery_id": did, "status": "failed"})
            failed += 1
    if sent or failed:
        print(json.dumps({"claimed": len(claimed), "sent": sent, "failed": failed, "deferred": deferred}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
