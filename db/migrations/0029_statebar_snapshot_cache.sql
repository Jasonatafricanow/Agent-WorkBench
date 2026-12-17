-- Persist pushed Statebar snapshots (/v1/statebar/push) across server restarts
-- and cross-process readers (Phase A: Solo Self-Loop Optimization).
CREATE TABLE IF NOT EXISTS statebar_snapshot_cache (
  subject_id TEXT PRIMARY KEY,
  snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json) AND json_type(snapshot_json) = 'object'),
  pushed_at REAL NOT NULL,
  expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_statebar_snapshot_cache_expires
  ON statebar_snapshot_cache(expires_at);
