-- 0012: Durable MR-Mem write retry queue and default memory_context_grants for workspace owners and enrolled executors.

CREATE TABLE IF NOT EXISTS memory_write_retry (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  actor_principal_id TEXT NOT NULL REFERENCES principals(id),
  memory_user_id TEXT NOT NULL,
  payload_json TEXT NOT NULL
    CHECK(json_valid(payload_json) AND json_type(payload_json)='object'),
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_write_retry_pending
  ON memory_write_retry(status, created_at);

INSERT OR IGNORE INTO memory_context_grants(
  workspace_id, actor_principal_id, memory_user_id, capability,
  granted_by_principal_id, grant_source_ref, created_at
)
SELECT w.id, w.owner_id, 'workbench:' || w.id, 'memory.read',
       w.owner_id, 'migration:0012', strftime('%Y-%m-%dT%H:%M:%SZ','now')
FROM workspaces w
JOIN memberships m ON m.workspace_id=w.id AND m.principal_id=w.owner_id AND m.active=1;

INSERT OR IGNORE INTO memory_context_grants(
  workspace_id, actor_principal_id, memory_user_id, capability,
  granted_by_principal_id, grant_source_ref, created_at
)
SELECT w.id, w.owner_id, 'workbench:' || w.id, 'memory.write',
       w.owner_id, 'migration:0012', strftime('%Y-%m-%dT%H:%M:%SZ','now')
FROM workspaces w
JOIN memberships m ON m.workspace_id=w.id AND m.principal_id=w.owner_id AND m.active=1;

INSERT OR IGNORE INTO memory_context_grants(
  workspace_id, actor_principal_id, memory_user_id, capability,
  granted_by_principal_id, grant_source_ref, created_at
)
SELECT b.workspace_id, b.principal_id, 'workbench:' || b.workspace_id, 'memory.read',
       w.owner_id, 'migration:0012:executor', strftime('%Y-%m-%dT%H:%M:%SZ','now')
FROM executor_bindings b
JOIN workspaces w ON w.id=b.workspace_id
JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id AND m.active=1 AND m.role='editor'
JOIN principals p ON p.id=b.principal_id AND p.active=1 AND p.kind='agent';

INSERT OR IGNORE INTO memory_context_grants(
  workspace_id, actor_principal_id, memory_user_id, capability,
  granted_by_principal_id, grant_source_ref, created_at
)
SELECT b.workspace_id, b.principal_id, 'workbench:' || b.workspace_id, 'memory.write',
       w.owner_id, 'migration:0012:executor', strftime('%Y-%m-%dT%H:%M:%SZ','now')
FROM executor_bindings b
JOIN workspaces w ON w.id=b.workspace_id
JOIN memberships m ON m.workspace_id=b.workspace_id AND m.principal_id=b.principal_id AND m.active=1 AND m.role='editor'
JOIN principals p ON p.id=b.principal_id AND p.active=1 AND p.kind='agent';
