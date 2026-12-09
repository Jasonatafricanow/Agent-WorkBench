CREATE TABLE executor_bindings (
  workspace_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  PRIMARY KEY (workspace_id, principal_id),
  FOREIGN KEY (workspace_id, principal_id) REFERENCES memberships(workspace_id, principal_id)
);
