-- 0008: "one live background Run per workspace" becomes a database constraint.
-- Until now Dispatcher.claim enforced it with check-then-act inside BEGIN IMMEDIATE,
-- which is only safe because SQLite serializes every writer. A partial unique index
-- holds under any isolation level (same DDL works on PostgreSQL). Inline chat turns
-- (host_run_ref='inline') run in their own lane and are excluded.
--
-- Pre-step: if a legacy database already holds more than one live background lease in a
-- workspace, keep the oldest and mark the rest `unknown` (the existing "outcome not
-- confirmed, a human reconciles" state). Nothing is re-dispatched automatically.
UPDATE wake_events SET status='unknown', lease_until=NULL,
       updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
 WHERE status='leased' AND COALESCE(host_run_ref,'')<>'inline'
   AND EXISTS (SELECT 1 FROM wake_events older
                WHERE older.workspace_id=wake_events.workspace_id
                  AND older.status='leased' AND COALESCE(older.host_run_ref,'')<>'inline'
                  AND (older.updated_at<wake_events.updated_at
                       OR (older.updated_at=wake_events.updated_at AND older.id<wake_events.id)));
CREATE UNIQUE INDEX IF NOT EXISTS uq_wake_one_background_lease
  ON wake_events(workspace_id)
  WHERE status='leased' AND COALESCE(host_run_ref,'')<>'inline';
