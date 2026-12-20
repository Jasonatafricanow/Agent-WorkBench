-- 0030_milestone_handin_keep_ready.sql: Support milestone hand-in on timeline tasks
-- that records a stage deliverable while keeping the task READY (待办) with updated next_action.
ALTER TABLE deliverables ADD COLUMN keep_open INTEGER NOT NULL DEFAULT 0
  CHECK (keep_open IN (0, 1));
