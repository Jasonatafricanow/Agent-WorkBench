-- 0024_boss_brief_fields.sql: Store full 4-item boss brief (why/what/blocker/verify) on both deliverables and deliverable_reviews.
ALTER TABLE deliverable_reviews ADD COLUMN boss_blocker TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverables ADD COLUMN boss_why TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverables ADD COLUMN boss_what TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverables ADD COLUMN boss_blocker TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverables ADD COLUMN boss_verify TEXT NOT NULL DEFAULT '';
