-- 0032: Multi-concurrent active executor Run telemetry (`executor_active_runs`)
-- and exclude `review:%` leases from `uq_wake_one_background_lease` (ADR-0008 Phase A).

DROP INDEX IF EXISTS uq_wake_one_background_lease;
CREATE UNIQUE INDEX IF NOT EXISTS uq_wake_one_background_lease
  ON wake_events(workspace_id)
  WHERE status='leased'
    AND COALESCE(host_run_ref,'')<>'inline'
    AND COALESCE(host_run_ref,'') NOT LIKE 'executor:%'
    AND COALESCE(host_run_ref,'') NOT LIKE 'review:%';

CREATE TABLE IF NOT EXISTS executor_active_runs (
  workspace_id TEXT NOT NULL,
  assignment_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  executor_id TEXT NOT NULL,
  host_id TEXT NOT NULL DEFAULT '',
  worker_pid INTEGER,
  child_pid INTEGER,
  child_cmdline TEXT NOT NULL DEFAULT '',
  phase TEXT NOT NULL DEFAULT 'main' CHECK(phase IN ('main','wrap_up')),
  live_state TEXT NOT NULL DEFAULT 'working'
    CHECK(live_state IN ('starting','working','subproc','waiting_human','wrap_up','stalled','exited','dead_unexpected')),
  health_signal TEXT NOT NULL DEFAULT 'healthy',
  signals_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(signals_json) AND json_type(signals_json)='array'),
  pid_alive INTEGER NOT NULL DEFAULT 1 CHECK(pid_alive IN (0,1)),
  subproc_active INTEGER NOT NULL DEFAULT 0 CHECK(subproc_active IN (0,1)),
  has_real_activity INTEGER NOT NULL DEFAULT 0 CHECK(has_real_activity IN (0,1)),
  elapsed_seconds INTEGER NOT NULL DEFAULT 0,
  idle_seconds INTEGER NOT NULL DEFAULT 0,
  step_count INTEGER NOT NULL DEFAULT 0,
  repeat_count INTEGER NOT NULL DEFAULT 0,
  context_tokens INTEGER,
  context_window INTEGER,
  context_percent REAL,
  focus TEXT NOT NULL DEFAULT '',
  last_action TEXT NOT NULL DEFAULT '',
  recent_steps TEXT NOT NULL DEFAULT '',
  live_tail TEXT NOT NULL DEFAULT '',
  branch_name TEXT NOT NULL DEFAULT '',
  head_sha TEXT NOT NULL DEFAULT '',
  dirty_count INTEGER NOT NULL DEFAULT 0,
  diff_summary TEXT NOT NULL DEFAULT '',
  telemetry_json TEXT NOT NULL DEFAULT '{}'
    CHECK(json_valid(telemetry_json) AND json_type(telemetry_json)='object'),
  started_at TEXT NOT NULL,
  last_heartbeat_at TEXT NOT NULL,
  last_activity_at TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (workspace_id, assignment_id),
  FOREIGN KEY (workspace_id, executor_id) REFERENCES executor_bindings(workspace_id, principal_id)
);

CREATE INDEX IF NOT EXISTS idx_executor_active_runs_exec
  ON executor_active_runs(workspace_id, executor_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_executor_active_runs_task
  ON executor_active_runs(workspace_id, task_id);
