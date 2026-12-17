-- 0027_handin_merge_and_pipeline.sql: Phase 2/3 schema extensions for controlled hand-in/merge,
-- interactive on-the-spot confirmation, risk-tiered Auto-Reviewer, and full-domain triage.
ALTER TABLE tasks ADD COLUMN close_mode TEXT NOT NULL DEFAULT 'standard'
  CHECK (close_mode IN ('standard', 'interactive_confirmed', 'internal_step'));
ALTER TABLE tasks ADD COLUMN confirmed_context_ref TEXT;

ALTER TABLE deliverables ADD COLUMN risk_tier TEXT NOT NULL DEFAULT 'standard'
  CHECK (risk_tier IN ('low', 'standard', 'high'));
ALTER TABLE deliverables ADD COLUMN acceptance_bucket TEXT NOT NULL DEFAULT 'standard'
  CHECK (acceptance_bucket IN ('p0_pinned', 'batch_bucket', 'timeline_only', 'standard'));
ALTER TABLE deliverables ADD COLUMN artifact_slot TEXT;
CREATE INDEX IF NOT EXISTS idx_deliverables_slot
  ON deliverables(workspace_id, task_id, artifact_slot);

ALTER TABLE deliverable_reviews ADD COLUMN review_tier TEXT NOT NULL DEFAULT 'deep'
  CHECK (review_tier IN ('light', 'deep'));
ALTER TABLE deliverable_reviews ADD COLUMN blocking_issues_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE deliverable_reviews ADD COLUMN evidence_cmds_json TEXT NOT NULL DEFAULT '[]'
  CHECK (json_valid(evidence_cmds_json) AND json_type(evidence_cmds_json) = 'array');

ALTER TABLE deliverable_triage_reports ADD COLUMN report_scope TEXT NOT NULL DEFAULT 'deliverables'
  CHECK (report_scope IN ('deliverables', 'full_domain'));
