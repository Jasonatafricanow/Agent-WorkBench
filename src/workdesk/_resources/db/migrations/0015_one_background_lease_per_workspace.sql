-- 0015: "one live background Run per workspace" becomes a database constraint
-- (renumbered from main's 0008 to preserve feat branch migrations 0008..0014).
-- Inline chat turns (host_run_ref='inline') and dedicated coding executors
-- (host_run_ref LIKE 'executor:%') run in their own lanes and are excluded.
-- Also idempotently ensures `credential_uses` exists for DBs upgrading from main v8.

CREATE TABLE IF NOT EXISTS credential_uses (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  item_ref TEXT NOT NULL,
  item_kind TEXT NOT NULL CHECK(item_kind IN ('card','login','secret')),
  item_tail TEXT, item_owner TEXT,
  host TEXT NOT NULL, field TEXT NOT NULL,
  approval_ref TEXT, session_ref TEXT,
  recorded_by TEXT NOT NULL, used_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credential_uses ON credential_uses(workspace_id, used_at);

DROP INDEX IF EXISTS uq_wake_one_background_lease;
UPDATE wake_events SET status='unknown', lease_until=NULL,
       updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
 WHERE status='leased'
   AND COALESCE(host_run_ref,'')<>'inline'
   AND COALESCE(host_run_ref,'') NOT LIKE 'executor:%'
   AND EXISTS (SELECT 1 FROM wake_events older
                WHERE older.workspace_id=wake_events.workspace_id
                  AND older.status='leased'
                  AND COALESCE(older.host_run_ref,'')<>'inline'
                  AND COALESCE(older.host_run_ref,'') NOT LIKE 'executor:%'
                  AND (older.updated_at<wake_events.updated_at
                       OR (older.updated_at=wake_events.updated_at AND older.id<wake_events.id)));
CREATE UNIQUE INDEX IF NOT EXISTS uq_wake_one_background_lease
  ON wake_events(workspace_id)
  WHERE status='leased'
    AND COALESCE(host_run_ref,'')<>'inline'
    AND COALESCE(host_run_ref,'') NOT LIKE 'executor:%';
