#!/usr/bin/env python3
"""Thin wrapper delegating to built-in `workdesk.outbox_dispatcher` (zero direct SQLite)."""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import workdesk.outbox_dispatcher as _impl  # noqa: E402
from workdesk.outbox_dispatcher import (  # noqa: E402, F401
    TG_CHUNK,
    _split_for_telegram,
    _tg_opener,
    build_outbound_card_payload,
    build_telegram_reply_markup,
    dispatch_once,
    format_telegram_text,
    notify_mind_runtime_receipt,
    run_dispatcher,
    tg_send,
)


def tg_send_with_attachments(
    bot_token: str,
    chat_id: str,
    text: str,
    attachments: list[dict],
    *,
    proxy: str = "",
    reply_markup: dict | None = None,
    sent_ids: list[str] | None = None,
) -> str:
    """Delegate while honoring module-level monkeypatches on `_tg_opener` / `tg_send`."""
    orig_opener = _impl._tg_opener
    orig_send = _impl.tg_send
    _impl._tg_opener = _tg_opener
    _impl.tg_send = tg_send
    try:
        return _impl.tg_send_with_attachments(
            bot_token, chat_id, text, attachments,
            proxy=proxy, reply_markup=reply_markup, sent_ids=sent_ids,
        )
    finally:
        _impl._tg_opener = orig_opener
        _impl.tg_send = orig_send


def main() -> int:
    return run_dispatcher(once=True)


if __name__ == "__main__":
    raise SystemExit(main())
