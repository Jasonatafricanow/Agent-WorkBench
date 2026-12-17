-- 0022: Owner-facing plain-Chinese deliverable brief & concrete verify hint.
ALTER TABLE deliverables ADD COLUMN boss_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverables ADD COLUMN verify_hint TEXT NOT NULL DEFAULT '';
