-- 0026_executor_pin.sql: Allow explicitly pinning an executor (default 0 = auto-fallback to healthy executor when unavailable).
ALTER TABLE task_responsibilities ADD COLUMN pin_executor INTEGER NOT NULL DEFAULT 0
  CHECK (pin_executor IN (0, 1));
