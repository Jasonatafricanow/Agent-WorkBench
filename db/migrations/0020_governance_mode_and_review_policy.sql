-- 0020: Workspace governance modes (solo/team/org), configurable Auto-Reviewer policy,
-- deliverable rework tracking, and deliverable_id on outbound_cards for Telegram /accept replies.
ALTER TABLE workspaces ADD COLUMN governance_mode TEXT NOT NULL DEFAULT 'org'
  CHECK (governance_mode IN ('solo', 'team', 'org'));
ALTER TABLE workspaces ADD COLUMN review_policy_json TEXT NOT NULL DEFAULT '{}'
  CHECK (json_valid(review_policy_json) AND json_type(review_policy_json) = 'object');
ALTER TABLE deliverables ADD COLUMN rework_count INTEGER NOT NULL DEFAULT 0
  CHECK (rework_count >= 0);
ALTER TABLE outbound_cards ADD COLUMN deliverable_id TEXT;
