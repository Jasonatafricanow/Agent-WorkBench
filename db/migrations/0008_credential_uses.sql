-- 0008 (O52, 11-27): every time the companion gateway puts a vault value into a web page. Audit only: no value, just which
-- item (handle, kind, last 4, whose), where (host), which field, and the owner approval it relied on (cards; logins
-- need none, decided 11-27). Written before the value is filled: no record, no fill.
CREATE TABLE IF NOT EXISTS credential_uses (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  item_ref TEXT NOT NULL,
  item_kind TEXT NOT NULL CHECK(item_kind IN ('card','login','secret')),
  item_tail TEXT,
  item_owner TEXT,
  host TEXT NOT NULL,
  field TEXT NOT NULL,
  approval_ref TEXT,
  session_ref TEXT,
  recorded_by TEXT NOT NULL,
  used_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credential_uses ON credential_uses(workspace_id, used_at);
