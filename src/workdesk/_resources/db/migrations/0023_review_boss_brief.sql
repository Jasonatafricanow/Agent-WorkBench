-- 0023: Auto-Reviewer writes concise plain-Chinese boss brief (why / what / verify) in the same submit_review call.
ALTER TABLE deliverable_reviews ADD COLUMN boss_why TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverable_reviews ADD COLUMN boss_what TEXT NOT NULL DEFAULT '';
ALTER TABLE deliverable_reviews ADD COLUMN boss_verify TEXT NOT NULL DEFAULT '';
