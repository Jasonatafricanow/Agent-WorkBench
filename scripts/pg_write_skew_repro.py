"""Reproduce Agent-WorkBench's check-then-act races on a real PostgreSQL server (READ COMMITTED),
then show the constraint-based fix holding. Synthetic data only; needs `pip install "psycopg[binary]"`.

    python scripts/pg_write_skew_repro.py "host=localhost user=postgres dbname=scratch"

It DROPs and recreates three tables, so point it at a throwaway database. See ADR-0004."""
import sys, threading, time
import psycopg

DSN = sys.argv[1] if len(sys.argv) > 1 else "host=/tmp/pg port=5544 user=postgres dbname=postgres"

def conn():
    return psycopg.connect(DSN, autocommit=False)

def reset(with_fix: bool):
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS wake_events, command_receipts, tasks, delivery_outbox")
        c.execute("CREATE TABLE delivery_outbox(id text primary key, status text not null)")
        c.execute("INSERT INTO delivery_outbox VALUES('msg1','pending')")
        c.execute("""CREATE TABLE wake_events(id text primary key, workspace_id text not null,
                     status text not null, host_run_ref text, created_at text not null)""")
        c.execute("CREATE TABLE command_receipts(workspace_id text, idempotency_key text, payload_hash text,"
                  " result_json text not null, PRIMARY KEY(workspace_id, idempotency_key))")
        c.execute("CREATE TABLE tasks(id serial primary key, title text)")
        c.execute("INSERT INTO wake_events VALUES('e1','ws','pending',NULL,'1'),('e2','ws','pending',NULL,'2')")
        if with_fix:
            c.execute("""CREATE UNIQUE INDEX uq_wake_one_background_lease ON wake_events(workspace_id)
                         WHERE status='leased' AND COALESCE(host_run_ref,'')<>'inline'""")

def claim_old(c, event_id, barrier):
    """Dispatcher.claim as written today: check 'any live lease?', then lease one."""
    live = c.execute("SELECT 1 FROM wake_events WHERE workspace_id='ws' AND status='leased'"
                     " AND COALESCE(host_run_ref,'')<>'inline'").fetchone()
    barrier.wait()  # both workers have now seen 'no live lease'
    if live:
        return "skipped"
    c.execute("UPDATE wake_events SET status='leased' WHERE id=%s AND status='pending'", (event_id,))
    return "leased"

def race_dispatch(with_fix):
    reset(with_fix)
    barrier, out = threading.Barrier(2), {}
    def worker(eid):
        c = conn()
        try:
            out[eid] = claim_old(c, eid, barrier); c.commit()
        except psycopg.errors.UniqueViolation:
            c.rollback(); out[eid] = "rejected by unique index"
        finally:
            c.close()
    ts = [threading.Thread(target=worker, args=(e,)) for e in ("e1", "e2")]
    [t.start() for t in ts]; [t.join() for t in ts]
    with psycopg.connect(DSN) as c:
        n = c.execute("SELECT count(*) FROM wake_events WHERE status='leased'").fetchone()[0]
    return out, n

def lane_busy_keeps_earlier_writes(use_savepoint):
    """Dispatcher.claim marks expired leases unknown, then tries to lease. On PostgreSQL a unique
    violation aborts the transaction, so without a SAVEPOINT the earlier expiry update is lost."""
    reset(True)
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("UPDATE wake_events SET status='leased' WHERE id='e1'")
        c.execute("INSERT INTO wake_events VALUES('stale','ws2','leased',NULL,'0')")
    c = conn()
    try:
        c.execute("UPDATE wake_events SET status='unknown' WHERE id='stale'")  # expiry step
        if use_savepoint:
            c.execute("SAVEPOINT lease")
        try:
            c.execute("UPDATE wake_events SET status='leased' WHERE id='e2'")
        except psycopg.errors.UniqueViolation:
            if use_savepoint:
                c.execute("ROLLBACK TO SAVEPOINT lease")
        c.commit()
    finally:
        c.close()
    with psycopg.connect(DSN) as c:
        return c.execute("SELECT status FROM wake_events WHERE id='stale'").fetchone()[0]

def apply_old(c, key, barrier):
    prior = c.execute("SELECT result_json FROM command_receipts WHERE workspace_id='ws' AND idempotency_key=%s",
                      (key,)).fetchone()
    barrier.wait()
    if prior:
        return "replayed " + prior[0]
    tid = c.execute("INSERT INTO tasks(title) VALUES('demo task') RETURNING id").fetchone()[0]
    c.execute("INSERT INTO command_receipts VALUES('ws',%s,'h',%s)", (key, f'{{"task":{tid}}}'))
    return f'created {{"task":{tid}}}'

def apply_new(c, key, barrier):
    barrier.wait()
    claimed = c.execute("INSERT INTO command_receipts VALUES('ws',%s,'h','null') ON CONFLICT DO NOTHING",
                        (key,)).rowcount
    if not claimed:  # the other writer committed first; read its receipt
        return "replayed " + c.execute("SELECT result_json FROM command_receipts WHERE workspace_id='ws'"
                                        " AND idempotency_key=%s", (key,)).fetchone()[0]
    tid = c.execute("INSERT INTO tasks(title) VALUES('demo task') RETURNING id").fetchone()[0]
    time.sleep(0.2)
    c.execute("UPDATE command_receipts SET result_json=%s WHERE workspace_id='ws' AND idempotency_key=%s",
              (f'{{"task":{tid}}}', key))
    return f'created {{"task":{tid}}}'

def race_apply(fn):
    reset(False)
    barrier, out = threading.Barrier(2), {}
    def worker(name):
        c = conn()
        try:
            out[name] = fn(c, "same-key", barrier); c.commit()
        except psycopg.errors.UniqueViolation:
            c.rollback(); out[name] = "ERROR unique_violation (caller sees a failure, not the result)"
        finally:
            c.close()
    ts = [threading.Thread(target=worker, args=(n,)) for n in ("A", "B")]
    [t.start() for t in ts]; [t.join() for t in ts]
    with psycopg.connect(DSN) as c:
        n = c.execute("SELECT count(*) FROM tasks").fetchone()[0]
    return out, n

def race_outbox(guarded):
    reset(False)
    barrier, out = threading.Barrier(2), {}
    def worker(name):
        c = conn()
        try:
            rows = c.execute("SELECT id FROM delivery_outbox WHERE status='pending'").fetchall()
            barrier.wait()
            sql = "UPDATE delivery_outbox SET status='leased' WHERE id=%s" + (" AND status='pending'" if guarded else "")
            out[name] = [r[0] for r in rows if c.execute(sql, (r[0],)).rowcount]
            c.commit()
        finally:
            c.close()
    ts = [threading.Thread(target=worker, args=(n,)) for n in ("A", "B")]
    [t.start() for t in ts]; [t.join() for t in ts]
    return out, sum(len(v) for v in out.values())

if __name__ == "__main__":
    print("PostgreSQL READ COMMITTED")
    out, n = race_dispatch(False); print("1a dispatch, old code, no index :", out, "-> live background leases =", n)
    out, n = race_dispatch(True);  print("1b dispatch, old code + index   :", out, "-> live background leases =", n)
    print("1c lane busy, no SAVEPOINT       : expired lease is now", lane_busy_keeps_earlier_writes(False))
    print("1d lane busy, with SAVEPOINT     : expired lease is now", lane_busy_keeps_earlier_writes(True))
    out, n = race_apply(apply_old); print("2a apply, check-then-insert      :", out, "-> tasks =", n)
    out, n = race_apply(apply_new); print("2b apply, claim receipt first    :", out, "-> tasks =", n)
    out, n = race_outbox(False);   print("3a outbox, UPDATE WHERE id       :", out, "-> workers that will send msg1 =", n)
    out, n = race_outbox(True);    print("3b outbox, + AND status='pending':", out, "-> workers that will send msg1 =", n)
