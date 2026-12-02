CREATE TABLE executor_heartbeats (
  workspace_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'idle' CHECK(status IN ('idle','busy','offline')),
  wake_enabled INTEGER NOT NULL DEFAULT 0 CHECK(wake_enabled IN (0,1)),
  active_assignment_id TEXT,
  active_task_id TEXT,
  hostname TEXT NOT NULL DEFAULT '',
  repos_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(repos_json) AND json_type(repos_json)='array'),
  capabilities_json TEXT NOT NULL DEFAULT '{}'
    CHECK(json_valid(capabilities_json) AND json_type(capabilities_json)='object'),
  PRIMARY KEY (workspace_id, principal_id),
  FOREIGN KEY (workspace_id, principal_id) REFERENCES executor_bindings(workspace_id, principal_id)
);
