-- 0030_task_memory_links.sql: Persist WorkBench task <-> MR-Mem TrueSpan SB (N<k>) provenance,
-- offline retry task metadata, and cross-merge lineage for causal chaining and dual-stream timeline export.
ALTER TABLE memory_write_retry ADD COLUMN task_id TEXT;
ALTER TABLE memory_write_retry ADD COLUMN origin_task_id TEXT;
ALTER TABLE memory_write_retry ADD COLUMN note_kind TEXT NOT NULL DEFAULT 'agent_note';
ALTER TABLE memory_write_retry ADD COLUMN artifact_slot TEXT;

CREATE TABLE IF NOT EXISTS task_memory_links (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  task_id TEXT NOT NULL,
  origin_task_id TEXT NOT NULL,
  entry_id TEXT NOT NULL,
  memory_user_id TEXT NOT NULL,
  sb_global_id TEXT NOT NULL,
  seq_in_entry INTEGER NOT NULL DEFAULT 0 CHECK (seq_in_entry >= 0),
  note_kind TEXT NOT NULL DEFAULT 'agent_note',
  artifact_slot TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(workspace_id, memory_user_id, sb_global_id)
);

CREATE INDEX IF NOT EXISTS idx_task_memory_links_task
  ON task_memory_links(workspace_id, task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_memory_links_origin
  ON task_memory_links(workspace_id, origin_task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_memory_links_slot
  ON task_memory_links(workspace_id, task_id, artifact_slot, note_kind, created_at);
CREATE INDEX IF NOT EXISTS idx_task_memory_links_entry
  ON task_memory_links(entry_id);
