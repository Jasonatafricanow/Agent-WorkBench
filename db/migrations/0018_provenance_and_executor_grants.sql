-- 0018: Write-path provenance and scoped read grants for executors.
-- task_events.channel records which authenticated transport wrote the event
-- (owner console, cli, telegram host, executor, companion, requester), so an
-- audit can tell "the owner clicked it" from "something with shell access wrote it".
ALTER TABLE task_events ADD COLUMN channel TEXT;

-- Capabilities the owner grants to a single executor principal beyond its own assignments.
-- audit_read: read any task, its events and deliverables through /v1/executor/task_query.
CREATE TABLE IF NOT EXISTS executor_grants (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  principal_id TEXT NOT NULL REFERENCES principals(id),
  capability TEXT NOT NULL CHECK (capability IN ('audit_read')),
  granted_by TEXT NOT NULL REFERENCES principals(id),
  grant_source_ref TEXT NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT,
  PRIMARY KEY (workspace_id, principal_id, capability)
);

-- What an approval would really do, rendered by the server from the exact action details (e.g. every
-- operation of a workbench.apply_ops batch), so every approval surface shows it, not only the requester's summary.
ALTER TABLE approval_requests ADD COLUMN details_text TEXT;
