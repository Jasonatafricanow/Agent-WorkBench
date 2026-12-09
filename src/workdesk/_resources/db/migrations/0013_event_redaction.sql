-- 0013: Owner-side event redaction and revision — the event row stays (for
-- audit), but a redacted event is hidden from reader views and a revised event
-- carries the previous payload so a reader can still see what changed. The
-- task's rolled-up done_summary is recomputed from the surviving progress
-- events after a redaction or revision so the task page agrees with the thread.

ALTER TABLE task_events ADD COLUMN redacted_at TEXT;
ALTER TABLE task_events ADD COLUMN redacted_by TEXT REFERENCES principals(id);
ALTER TABLE task_events ADD COLUMN redaction_reason TEXT;
ALTER TABLE task_events ADD COLUMN revised_from_json TEXT;
ALTER TABLE task_events ADD COLUMN revised_at TEXT;
ALTER TABLE task_events ADD COLUMN revised_by TEXT REFERENCES principals(id);
ALTER TABLE task_events ADD COLUMN revision_reason TEXT;
