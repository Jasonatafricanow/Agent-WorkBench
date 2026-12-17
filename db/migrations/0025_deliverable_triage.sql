-- 0025_deliverable_triage.sql: Lightweight AI triage reports for auditing pending deliverables (obsolete/mergeable/accept).
CREATE TABLE IF NOT EXISTS deliverable_triage_reports (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  wake_event_id TEXT,
  reviewer_principal_id TEXT NOT NULL REFERENCES principals(id),
  reviewer_model TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'open', 'applied', 'dismissed')),
  summary TEXT NOT NULL DEFAULT '',
  recommendations_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(recommendations_json) AND json_type(recommendations_json) = 'array'),
  created_at TEXT NOT NULL,
  completed_at TEXT,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_triage_reports_ws
  ON deliverable_triage_reports(workspace_id, status, created_at DESC);
