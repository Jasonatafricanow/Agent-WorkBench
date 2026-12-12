-- 0019: Independent Agent review for deliverables (two-stage acceptance).
-- Code/deploy deliverables auto-dispatch to a separate reviewer executor (never the submitter);
-- the owner still performs final confirmation (ACCEPTED) before a task can move to DONE.
ALTER TABLE deliverables ADD COLUMN kind TEXT NOT NULL DEFAULT 'general'
  CHECK (kind IN ('code', 'deploy', 'device', 'general'));
ALTER TABLE deliverables ADD COLUMN executor_model TEXT;
ALTER TABLE deliverables ADD COLUMN review_status TEXT NOT NULL DEFAULT 'none'
  CHECK (review_status IN ('none', 'in_review', 'passed', 'conditional', 'failed'));
ALTER TABLE deliverables ADD COLUMN review_executor_id TEXT;

CREATE TABLE IF NOT EXISTS deliverable_reviews (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  deliverable_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  deliverable_revision INTEGER NOT NULL CHECK (deliverable_revision >= 1),
  reviewer_principal_id TEXT NOT NULL REFERENCES principals(id),
  reviewer_model TEXT,
  verdict TEXT NOT NULL CHECK (verdict IN ('passed', 'conditional', 'failed')),
  summary TEXT NOT NULL,
  checks_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(checks_json) AND json_type(checks_json) = 'array'),
  issues_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(issues_json) AND json_type(issues_json) = 'array'),
  report_ref TEXT NOT NULL DEFAULT '',
  source_ref TEXT,
  created_at TEXT NOT NULL,
  FOREIGN KEY(workspace_id, deliverable_id) REFERENCES deliverables(workspace_id, id),
  FOREIGN KEY(workspace_id, task_id) REFERENCES tasks(workspace_id, id)
);

CREATE INDEX IF NOT EXISTS idx_deliverable_reviews_dlv
  ON deliverable_reviews(workspace_id, deliverable_id, deliverable_revision DESC, created_at DESC);
