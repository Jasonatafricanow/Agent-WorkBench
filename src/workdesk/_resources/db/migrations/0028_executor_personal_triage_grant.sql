-- 0028_executor_personal_triage_grant.sql: Allow owner to grant `personal_triage_read`
-- to dedicated secretary / triage specialist executors for full-domain pipeline & triage queries.
CREATE TABLE executor_grants_new (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  principal_id TEXT NOT NULL REFERENCES principals(id),
  capability TEXT NOT NULL CHECK (capability IN ('audit_read', 'personal_triage_read')),
  granted_by TEXT NOT NULL REFERENCES principals(id),
  grant_source_ref TEXT NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT,
  PRIMARY KEY (workspace_id, principal_id, capability)
);
INSERT INTO executor_grants_new(workspace_id, principal_id, capability, granted_by, grant_source_ref, created_at, revoked_at)
  SELECT workspace_id, principal_id, capability, granted_by, grant_source_ref, created_at, revoked_at FROM executor_grants;
DROP TABLE executor_grants;
ALTER TABLE executor_grants_new RENAME TO executor_grants;
