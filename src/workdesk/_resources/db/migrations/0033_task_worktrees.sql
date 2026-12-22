-- 0033: Per-(task, host) git worktree metadata and SQL intent ledger (ADR-0008 Phase B).
-- Strict boundary: SQL stores state, git evidence, and owner intents only; zero local FS I/O.

CREATE TABLE IF NOT EXISTS task_worktrees (
  workspace_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  host_id TEXT NOT NULL,
  executor_id TEXT NOT NULL DEFAULT '',
  repo_key TEXT NOT NULL,
  branch_name TEXT NOT NULL,
  worktree_path TEXT NOT NULL DEFAULT '',
  base_ref TEXT NOT NULL DEFAULT '',
  base_sha TEXT NOT NULL DEFAULT '',
  head_sha TEXT NOT NULL DEFAULT '',
  remote_pushed_sha TEXT NOT NULL DEFAULT '',
  dirty_count INTEGER NOT NULL DEFAULT 0,
  diff_summary TEXT NOT NULL DEFAULT '',
  diff_stat_json TEXT NOT NULL DEFAULT '{}'
    CHECK(json_valid(diff_stat_json) AND json_type(diff_stat_json)='object'),
  state TEXT NOT NULL DEFAULT 'active'
    CHECK(state IN ('active','awaiting_review','merge_requested','merged','prune_requested','pruned','orphan_unknown','conflict')),
  last_error TEXT NOT NULL DEFAULT '',
  requested_action TEXT NOT NULL DEFAULT ''
    CHECK(requested_action IN ('','merge_ff','merge_squash','prune','discard')),
  requested_by TEXT NOT NULL DEFAULT '',
  requested_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (workspace_id, task_id, host_id),
  FOREIGN KEY (workspace_id, task_id) REFERENCES tasks(workspace_id, id)
);

CREATE INDEX IF NOT EXISTS idx_task_worktrees_host_state
  ON task_worktrees(workspace_id, host_id, state, updated_at);
CREATE INDEX IF NOT EXISTS idx_task_worktrees_task
  ON task_worktrees(workspace_id, task_id, updated_at);
