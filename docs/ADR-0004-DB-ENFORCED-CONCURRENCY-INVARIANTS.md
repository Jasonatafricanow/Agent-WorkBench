# ADR-0004 — Concurrency invariants are enforced by the database, not by SQLite's write lock

- Status: **ACCEPTED** (implemented on `fix/db-enforced-concurrency-invariants`)
- Date: 2026-12-05
- Applies to: `dispatcher.py`, `runtime_bridge.py`, `task_service.py`, migration `0008`

## Context

Every WorkBench write runs inside `BEGIN IMMEDIATE`, so SQLite serializes all writers for the whole
database. Two business rules were written as *check, then act* and were only correct because of that
global lock:

1. **One live background Run per workspace.** `Dispatcher.claim` first asks "is any background event
   `leased`?" and, if not, leases the oldest `pending` one.
2. **An idempotency key runs its batch once.** `apply` first looks for a `command_receipts` row and, if
   none, runs the batch and inserts the receipt at the end.

`docs/IMPLEMENTATION_PLAN.md` names PostgreSQL as the migration path once one SQLite writer is not
enough. Under PostgreSQL's default READ COMMITTED isolation there is no global lock: two transactions
can both read "nothing there" and both act. This was raised in a design review (the "what breaks when
you move to Postgres?" question) and then reproduced, not just argued.

### Reproduction (real PostgreSQL 16, READ COMMITTED)

`scripts/pg_write_skew_repro.py` runs two workers that both pass the check before either acts:

```text
1a dispatch, old code, no index : {'e1': 'leased', 'e2': 'leased'} -> live background leases = 2
1b dispatch, old code + index   : {'e2': 'leased', 'e1': 'rejected by unique index'} -> live background leases = 1
2a apply, check-then-insert      : {'B': 'created {"task":1}', 'A': 'ERROR unique_violation (caller sees a failure, not the result)'} -> tasks = 1
2b apply, claim receipt first    : {'B': 'created {"task":1}', 'A': 'replayed {"task":1}'} -> tasks = 1
3a outbox, UPDATE WHERE id       : {'B': ['msg1'], 'A': ['msg1']} -> workers that will send msg1 = 2
3b outbox, + AND status='pending': {'A': ['msg1'], 'B': []} -> workers that will send msg1 = 1
```

- **1a is classic write skew**: each worker updates a *different* row, so row locks never meet and the
  "one Run" rule is silently broken.
- **2a does not duplicate work** (the receipt's primary key rolls the loser back), but it breaks the
  idempotency *contract*: a client that retries with the same key gets an error instead of the stored
  result, and may then retry with a new key.
- **3a was found while checking the list below**: both outbox claimers select the same pending message
  and both lease it, so the message would be sent twice (Telegram has no idempotency key).

## Decision

State each invariant as a constraint the database enforces under any isolation level, and let the
application treat a constraint conflict as an ordinary outcome:

| Invariant | Before | After |
|---|---|---|
| One background Run per workspace | `SELECT … leased` then `UPDATE` | Partial unique index `uq_wake_one_background_lease ON wake_events(workspace_id) WHERE status='leased' AND COALESCE(host_run_ref,'')<>'inline'`. The SELECT stays as a fast path; an `IntegrityError` on the lease means "lane busy" and `claim` returns `None`. |
| Idempotency receipt | `SELECT` receipt, run batch, `INSERT` receipt | `INSERT … ON CONFLICT DO NOTHING` the receipt **first** (same transaction), run the batch, fill in the result. A second writer with the same key waits on the key, then reads the committed receipt. |
| An outbox row is leased once (`delivery_outbox`, `memory_outbox`) | `SELECT … pending` then `UPDATE … WHERE id=?` | `UPDATE … WHERE id=? AND status='pending'` and only rows whose update matched are returned. Under READ COMMITTED the second updater re-checks the row after the first commits and matches nothing. |
| Wake-event dedupe (`WakeEventStore.enqueue`) | `SELECT` then `INSERT` (UNIQUE as backstop) | `INSERT … ON CONFLICT(workspace_id,origin,origin_event_id) DO NOTHING`, compare on conflict. |

The same DDL and statements run on SQLite (≥ 3.24) and PostgreSQL. Inline chat turns
(`host_run_ref='inline'`) keep their own lane and are excluded from the index, as before.

Migration `0008` first resolves any legacy database that already holds two background leases in one
workspace: the oldest stays `leased`, the rest become `unknown` (the existing "outcome not confirmed,
a human reconciles" state). Nothing is re-dispatched automatically.

## Verification

- `tests/test_concurrency_invariants.py` (8 tests). Three of them fail on the previous code: a second
  lease written directly to the table, `WakeEventStore.claim` (which never had the lane check), and the
  legacy-data migration. The receipt tests pass on both versions under SQLite, because SQLite's lock hides
  that race; the PostgreSQL script above is the evidence for that one and for the outbox guard.
- Full suite: 191 tests pass (`python -m unittest discover -s tests`).

## Consequences

- Moving to PostgreSQL no longer silently breaks these four rules. Code that catches
  `sqlite3.IntegrityError` must map to the driver's `unique_violation` at that point.
- `WakeEventStore.claim` now also respects the one-lane rule (it used to lease a second event).

## Not covered (still rely on SQLite's global lock)

These cross-row rules remain check-then-act and are a **gate for any PostgreSQL migration**: each needs a
constraint, an explicit row lock (`SELECT … FOR UPDATE` on the owning row), or SERIALIZABLE with retry on
`40001`.

- Focus slots (`task_focus`: NOW / NEXT1 / NEXT2) and the rules that move tasks between them.
- Responsibility hand-offs and visibility checks that read one row and write another.
- Outbox claims are now correct but not concurrent-friendly: under PostgreSQL they should select with
  `FOR UPDATE SKIP LOCKED` so parallel workers take different rows instead of waiting on the same one.
