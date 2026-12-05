# ADR-0004 — Concurrency invariants are enforced by the database, not by SQLite's write lock

- Status: **ACCEPTED** (implemented on `fix/db-enforced-concurrency-invariants`)
- Date: 2026-12-05
- Applies to: `dispatcher.py`, `runtime_bridge.py`, `task_service.py`, `outboxes.py`, migration `0008`

## Context

Every WorkBench write runs inside `BEGIN IMMEDIATE`, so SQLite serializes all writers for the whole
database. Four rules were written as *check, then act* and were only correct because of that lock:

1. **One live background Run per workspace.** `Dispatcher.claim` asks "is any background event
   `leased`?" and, if not, leases the oldest `pending` one.
2. **An idempotency key runs its batch once.** `apply` looks for a `command_receipts` row and, if
   none, runs the batch and inserts the receipt at the end.
3. **An outbox message is leased once.** The claim selects pending rows, then updates them by id only.
4. **Wake-event dedupe.** `enqueue` selects by `(origin, origin_event_id)` before inserting.

`docs/IMPLEMENTATION_PLAN.md` names PostgreSQL as the migration path once one SQLite writer is not
enough. Under PostgreSQL's default READ COMMITTED there is no global lock. Rules 1 and 2 were raised in a
design review ("what breaks when you move to Postgres?"); rule 3 was found while checking the rest of the
code for the same pattern.

### Reproduction (PostgreSQL 16, READ COMMITTED)

`scripts/pg_write_skew_repro.py` runs two workers that both pass the check before either acts. It uses a
cut-down schema and copies the relevant SQL by hand; it does not execute WorkBench's own code.

```text
1a dispatch, old code, no index : {'e2': 'leased', 'e1': 'leased'} -> live background leases = 2
1b dispatch, old code + index   : {'e1': 'leased', 'e2': 'rejected by unique index'} -> live background leases = 1
1c lane busy, no SAVEPOINT       : expired lease is now leased
1d lane busy, with SAVEPOINT     : expired lease is now unknown
2a apply, check-then-insert      : {'B': 'created {"task":1}', 'A': 'ERROR unique_violation (caller sees a failure, not the result)'} -> tasks = 1
2b apply, claim receipt first    : {'B': 'created {"task":1}', 'A': 'replayed {"task":1}'} -> tasks = 1
3a outbox, UPDATE WHERE id       : {'B': ['msg1'], 'A': ['msg1']} -> workers that will send msg1 = 2
3b outbox, + AND status='pending': {'A': ['msg1'], 'B': []} -> workers that will send msg1 = 1
```

- **1a is classic write skew**: each worker updates a *different* row, so row locks never meet.
- **1c** shows a PostgreSQL-specific trap in the obvious fix: a unique violation aborts the whole
  transaction, so the claim's earlier "expired lease → unknown" update is lost unless the lease attempt
  runs inside a `SAVEPOINT` (1d).
- **2a does not duplicate work** (the receipt's primary key rolls the loser back), but it breaks the
  idempotency *contract*: a client retrying with the same key gets an error instead of the stored result.
- **3a** leases one outbox message to two workers, so it would be sent twice (Telegram has no
  idempotency key).

## Decision

State each rule as something the database enforces under any isolation level, and treat a constraint
conflict as an ordinary outcome:

| Rule | Before | After |
|---|---|---|
| One background Run per workspace | `SELECT … leased` then `UPDATE` | Partial unique index `uq_wake_one_background_lease ON wake_events(workspace_id) WHERE status='leased' AND COALESCE(host_run_ref,'')<>'inline'`. The SELECT stays as a fast path. The lease runs inside `SAVEPOINT lease`; a conflict on *that* index (`is_lane_conflict`) means "lane busy" and `claim` returns `None`; any other integrity error is re-raised. |
| Idempotency receipt | `SELECT` receipt, run batch, `INSERT` receipt | `INSERT … ON CONFLICT DO NOTHING` the receipt **first** (same transaction), run the batch, fill in the result (asserting exactly one row). A second writer with the same key waits on the key, then reads the committed receipt. An unknown workspace is checked **before** the insert and raises `Forbidden` (catching the foreign-key error afterwards would not port: PostgreSQL aborts the transaction). |
| Outbox lease (`delivery_outbox`, `memory_outbox`) | `UPDATE … WHERE id=?` | `UPDATE … WHERE id=? AND status='pending'`; only rows whose update matched are returned. The "stale → cancelled" and quiet-hours updates in the same claim carry the same guard, so they cannot overwrite a row another worker has just leased. |
| Memory pointer dedupe | `SELECT` then `INSERT` | `INSERT … ON CONFLICT(task_event_id) DO NOTHING`, then read the existing row (`duplicate: true`). |
| Wake-event dedupe | `SELECT` then `INSERT` | `INSERT … ON CONFLICT(workspace_id,origin,origin_event_id) DO NOTHING`, compare on conflict. |

Inline chat turns (`host_run_ref='inline'`) keep their own lane and are excluded from the index.

Migration `0008` first resolves any legacy database that already holds two background leases in one
workspace: the one leased earliest (`updated_at`, then id) stays `leased`, the rest become `unknown`
(the existing "outcome not confirmed, a human reconciles" state). Nothing is re-dispatched.
`migrate()` now refuses SQLite older than 3.24 (needed for `ON CONFLICT`).

## Verification

- `tests/test_concurrency_invariants.py` (12 tests). Five fail on the previous code (checked by running
  this file against commit 4ff1de8): a second lease written directly to the table,
  `WakeEventStore.claim` (which never had the lane check), the two legacy-data migration tests, and a
  lane conflict met by the lease UPDATE itself (fast path hidden), which must yield `None` and keep the
  expiry update. Another pins a round-1 fix: a non-lane integrity error is re-raised. On SQLite a failed statement does not abort the transaction, so the first of these guards
  the behaviour, and case 1c/1d of the PostgreSQL script is the evidence for the savepoint. The parallel-dispatch and receipt tests are regression guards: SQLite's lock
  hides those races, so they pass on both versions, and the PostgreSQL script is the evidence for them.
- Full suite: 195 tests pass.
- Two rounds of independent review by agents that had not seen the change.
  - Round 1 found: the lane conflict was swallowed for *any* integrity error, the PostgreSQL
    transaction-abort trap (1c), a foreign-key crash replacing `Forbidden` for unknown workspaces, and
    overstated wording in this ADR.
  - Round 2 found nothing blocking. It found: the stale/quiet-hours outbox updates could still overwrite
    a fresh lease; `MemoryPointerQueue.enqueue` was still SELECT-then-INSERT; the FK fallback would fail
    on PostgreSQL; no test covered the two round-1 fixes; the lane-conflict match was a substring.
  All of these were fixed in this branch.

## Consequences

- The receipt rule assumes READ COMMITTED: the losing writer's `ON CONFLICT DO NOTHING` waits for the
  winner, and its next `SELECT` takes a fresh snapshot. Under REPEATABLE READ that `SELECT` still reads
  the transaction's first snapshot and finds no receipt. `apply()` raises a clear error in that case;
  a connection pool must not raise the isolation level for this path (or must retry the transaction).
- Moving to PostgreSQL no longer silently breaks these four rules. What still has to change at that
  point: `sqlite3.IntegrityError` → the driver's `unique_violation` (and `is_lane_conflict`, which
  matches SQLite's exact message, → the constraint name), `?` placeholders, and the migration pre-step's `strftime(…'now')`.
- `WakeEventStore.claim` now also respects the one-lane rule (it used to lease a second event).

## Not covered (still rely on SQLite's global lock)

These cross-row rules remain check-then-act and are a **gate for any PostgreSQL migration**: each needs a
constraint, an explicit row lock (`SELECT … FOR UPDATE` on the owning row), or SERIALIZABLE with retry.

- Focus slots (`task_focus`: NOW / NEXT1 / NEXT2) and the rules that move tasks between them.
- Responsibility hand-offs and visibility checks that read one row and write another.
- Outbox claims are correct but not concurrent-friendly: under PostgreSQL they should select with
  `FOR UPDATE SKIP LOCKED` so parallel workers take different rows.
- A lease that expired becomes `unknown`, and `unknown`/`deferred` events do not hold the lane. A Run
  that outlives its lease therefore lets a second Run start. This is existing behaviour, unchanged here.
- Test suites that build their database from `db/schema.sql` alone (e.g. `test_runtime_bridge.py`) run
  without the 0008 index; production paths use `migrate()`.
