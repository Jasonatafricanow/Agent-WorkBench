-- 0017: Coordinator run control commands (wrap_up / kill) delivered via executor heartbeat responses.
CREATE TABLE IF NOT EXISTS executor_run_controls (
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  assignment_id TEXT NOT NULL,
  executor_id TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('wrap_up', 'kill')),
  reason TEXT NOT NULL DEFAULT '',
  requested_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'acked', 'expired')),
  created_at TEXT NOT NULL,
  acked_at TEXT,
  PRIMARY KEY (workspace_id, assignment_id)
);

CREATE INDEX IF NOT EXISTS idx_executor_run_controls_pending
  ON executor_run_controls(workspace_id, executor_id, status, created_at);
