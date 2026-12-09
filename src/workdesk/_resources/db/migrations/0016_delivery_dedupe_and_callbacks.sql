-- 0016: Workspace-scoped delivery_outbox deduplication, transactional Mind-Runtime delivery callbacks,
-- and memory_write_retry payload digest for idempotency conflict protection.

CREATE TABLE delivery_outbox_v16 (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  task_id TEXT,
  reminder_id TEXT,
  recipient_principal_id TEXT NOT NULL REFERENCES principals(id),
  channel TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','leased','sent','failed','unknown','cancelled')),
  provider_message_id TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_until TEXT,
  dedupe_key TEXT NOT NULL,
  not_before TEXT,
  request_sha256 TEXT,
  delivered_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(workspace_id, dedupe_key),
  FOREIGN KEY(workspace_id,task_id) REFERENCES tasks(workspace_id,id),
  FOREIGN KEY(workspace_id,reminder_id) REFERENCES reminders(workspace_id,id)
);

INSERT INTO delivery_outbox_v16 (
  id, workspace_id, task_id, reminder_id, recipient_principal_id, channel,
  payload_json, status, provider_message_id, attempts, lease_until,
  dedupe_key, not_before, request_sha256, delivered_at, created_at, updated_at
)
SELECT
  id, workspace_id, task_id, reminder_id, recipient_principal_id, channel,
  payload_json, status, provider_message_id, attempts, lease_until,
  dedupe_key, not_before, NULL, NULL, created_at, updated_at
FROM delivery_outbox;

DROP TABLE delivery_outbox;
ALTER TABLE delivery_outbox_v16 RENAME TO delivery_outbox;

CREATE TABLE IF NOT EXISTS delivery_callbacks (
  delivery_id TEXT PRIMARY KEY REFERENCES delivery_outbox(id),
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  target_kind TEXT NOT NULL DEFAULT 'mind_runtime_proactive',
  agent_id TEXT NOT NULL,
  wake_id TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('commit', 'abort')),
  receipt_id TEXT,
  channel TEXT NOT NULL,
  delivered_at TEXT,
  fail_reason TEXT,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'sent', 'dead')),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_delivery_callbacks_pending
  ON delivery_callbacks(status, next_retry_at, created_at);

ALTER TABLE memory_write_retry ADD COLUMN payload_sha256 TEXT;
