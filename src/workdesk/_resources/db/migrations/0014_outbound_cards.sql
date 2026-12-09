-- 0014: Outbound card ledger. The Host registers each Telegram message it
-- sent on the owner's behalf (an ask_human question, a report, a pumped
-- delivery) with the task/approval/human_request it represents. An inbound
-- reply carrying Telegram's native reply_to_message_id is then resolved to
-- that context without the owner typing any id.

CREATE TABLE IF NOT EXISTS outbound_cards (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  platform TEXT NOT NULL,
  bot_id TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('ask_human','approval','report','plain')),
  task_id TEXT,
  human_request_id TEXT,
  approval_id TEXT,
  assignment_id TEXT,
  delivery_id TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(platform, bot_id, chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_outbound_cards_task
  ON outbound_cards(workspace_id, task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_outbound_cards_human_req
  ON outbound_cards(workspace_id, human_request_id);
CREATE INDEX IF NOT EXISTS idx_outbound_cards_approval
  ON outbound_cards(workspace_id, approval_id);
