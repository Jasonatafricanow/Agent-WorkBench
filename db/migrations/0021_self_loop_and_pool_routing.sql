-- 0021: Always-On self-loop engine (LoopPolicy, auto-continue & circuit breakers),
-- dependency-driven internal steps, and logical capability pool / cross-device handoff (ADR-0007).
ALTER TABLE workspaces ADD COLUMN loop_policy_json TEXT NOT NULL DEFAULT '{}'
  CHECK (json_valid(loop_policy_json) AND json_type(loop_policy_json) = 'object');

ALTER TABLE tasks ADD COLUMN step_kind TEXT NOT NULL DEFAULT 'deliverable'
  CHECK (step_kind IN ('deliverable', 'internal_step'));
ALTER TABLE tasks ADD COLUMN auto_continue_count INTEGER NOT NULL DEFAULT 0
  CHECK (auto_continue_count >= 0);
ALTER TABLE tasks ADD COLUMN stuck_repeat_count INTEGER NOT NULL DEFAULT 0
  CHECK (stuck_repeat_count >= 0);
ALTER TABLE tasks ADD COLUMN last_progress_fingerprint TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN loop_started_at TEXT;

ALTER TABLE wake_events ADD COLUMN available_at TEXT;
ALTER TABLE wake_events ADD COLUMN target_pool TEXT;
ALTER TABLE wake_events ADD COLUMN cross_device_handoff INTEGER NOT NULL DEFAULT 0
  CHECK (cross_device_handoff IN (0, 1));
