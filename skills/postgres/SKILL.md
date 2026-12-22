---
name: postgres
description: PostgreSQL behaviour that bites applications, covering transactions, isolation levels, row locks and uncommitted writes, the lock queue behind DDL, timeouts, CREATE INDEX CONCURRENTLY, and roles, users, superusers, inheritance and table or column grants. Use when creating a role or read-only user, hiding columns, or auditing access, and on "permission denied for table", "password authentication failed", "role is not permitted to log in", "role does not exist", "current transaction is aborted", "could not serialize access", "deadlock detected", "could not obtain lock on row", "canceling statement due to lock timeout" or "statement timeout", "idle-in-transaction timeout", "CREATE INDEX CONCURRENTLY cannot run inside a transaction block", an INVALID index, a COMMIT answered with ROLLBACK, sessions idle in transaction, queries piling up behind an ALTER TABLE, writes lost on close, concurrent updates that overwrite each other or update 0 rows, a stalled multi-row UPDATE, or a REVOKE that changes nothing.
---

# PostgreSQL transactions, locks, index builds and roles

Verified by experiment, with statement sequences read from the server log (`log_statement = all`) and lock modes, wait events, phases and catalog flags read from `pg_locks`, `pg_stat_activity`, `pg_stat_progress_create_index` and `pg_index` during the runs. Transactions, row locks and concurrent index builds were measured on PostgreSQL 16.15 and 18.6 with psycopg2 2.9.13, psycopg 3.3.6 and `psql`; isolation levels and the lock queue and timeouts on 18.6 with psycopg 3.3.6. Uncommitted writes, row-by-row updates and `FOR UPDATE` waits were measured on PostgreSQL 16.16 and 18.7 with psycopg 3.3.10 (`scripts/check_row_by_row_update.py`), and so were roles and privileges (`scripts/check_roles_and_privileges.py`). Details and links to the PostgreSQL docs are in `references/`.

## Transactions

1. Outside an explicit `BEGIN`, every statement is its own transaction and commits when it finishes. The client sends no `BEGIN` or `COMMIT` for it.
2. Drivers that follow PEP 249 (psycopg2, psycopg 3) start with autocommit **off**: they send `BEGIN` before the first statement, even a `SELECT`, and the transaction stays open until you call `commit()` or `rollback()`. Closing the connection rolls it back, so a forgotten `commit()` silently loses the writes.
3. A query string holding several statements separated by `;` runs as **one** implicit transaction. If a later statement fails, the earlier ones are rolled back too, and statements that refuse transaction blocks fail, such as `CREATE INDEX CONCURRENTLY` and `DROP INDEX CONCURRENTLY`. Send those one per `execute()`.
4. After any error inside a transaction, the transaction is aborted. Every later statement fails with `current transaction is aborted, commands ignored until end of transaction block`, `pg_stat_activity.state` shows `idle in transaction (aborted)`, and `COMMIT` is answered with `ROLLBACK`. The statements that succeeded earlier in it are lost.
5. Catching the error in application code changes nothing on the server. Only `ROLLBACK`, or `ROLLBACK TO SAVEPOINT`, ends the aborted state.
6. To keep the work done before a risky statement, run `SAVEPOINT s1` before it and `ROLLBACK TO SAVEPOINT s1` when it fails. The transaction is then usable again, and `COMMIT` saves what came before the savepoint.
7. Don't leave sessions idle in a transaction. One that read a table blocks any `ALTER TABLE` on it (rule 29), one that wrote to a table keeps its row locks, and one in `REPEATABLE READ` keeps its snapshot, until it ends. Bound them with `idle_in_transaction_session_timeout`.

## Isolation levels

08. `READ COMMITTED`, the default, takes a new snapshot for every statement. `REPEATABLE READ` and `SERIALIZABLE` take one at the first query after `BEGIN` (`SHOW` and `SET` don't count) and keep it for the whole transaction. `SET TRANSACTION ISOLATION LEVEL` after a query fails with `SET TRANSACTION ISOLATION LEVEL must be called before any query`.
09. At `REPEATABLE READ` and `SERIALIZABLE`, an `UPDATE`, `DELETE` or `SELECT ... FOR UPDATE` of a row another transaction changed after the snapshot fails with `could not serialize access due to concurrent update` (SQLSTATE 40001). At `READ COMMITTED` the write goes ahead and re-checks its `WHERE` against the new row version, so a compare-and-set such as `UPDATE orders SET status = 'cancelled' WHERE id = 1 AND status = 'pending'` can wait and then return `UPDATE 0`; check the row count.
10. Write skew (two transactions each check a condition, then write different rows) commits at `READ COMMITTED` and `REPEATABLE READ`. Only `SERIALIZABLE` stops it, with `could not serialize access due to read/write dependencies among transactions`, unless you lock every row the check reads with `FOR UPDATE`.
11. Retry the **whole** transaction on SQLSTATE 40001 and 40P01: re-read everything, back off briefly, cap the attempts. `ROLLBACK TO SAVEPOINT` keeps the old snapshot, so retrying one statement fails again, and at `SERIALIZABLE` the error can come from `COMMIT` itself, so the retry must include the commit.

## Row locks

12. A row lock (`SELECT ... FOR UPDATE`) belongs to its transaction: it is held until `COMMIT` or `ROLLBACK`, not until the `SELECT` finishes. With autocommit on, the statement is its own transaction, so the lock is gone before your next line of code runs. PostgreSQL accepts that silently; take row locks inside `BEGIN … COMMIT`.
13. A row held `FOR UPDATE` makes `UPDATE`, `DELETE`, `FOR UPDATE` and `FOR SHARE` of that row wait until the holder's transaction ends. Plain `SELECT`s never wait, and other rows are unaffected.
14. At `READ COMMITTED`, reading, computing in the application, then writing, with no lock, loses concurrent updates. Either compute in SQL (`UPDATE t SET balance = balance - 30 WHERE id = 2`), or lock the row with `FOR UPDATE` in a short transaction, and do no slow I/O while holding it: every other writer of the row waits. At `REPEATABLE READ` and `SERIALIZABLE` the second writer gets 40001 instead (rule 9), even for the single-statement `UPDATE`, so retry.
15. `FOR UPDATE NOWAIT` fails at once with `could not obtain lock on row in relation "<table>"`; `FOR UPDATE SKIP LOCKED` leaves locked rows out, which is how to build a work queue on a table.
16. `FOR UPDATE` on a join locks the matching rows of every joined table. Name the table you mean with `FOR UPDATE OF <table>`. Use `FOR NO KEY UPDATE` when you won't change the row's key; unlike `FOR UPDATE`, it doesn't block inserts of child rows that reference it.
17. Two transactions locking the same rows in opposite order deadlock; after `deadlock_timeout` (1 s by default) PostgreSQL aborts one with `deadlock detected`. Lock rows in a consistent order (`ORDER BY id ... FOR UPDATE`), and retry the aborted side.

## Uncommitted writes and waits

18. One statement outside `BEGIN` is all or nothing: if it fails at row 600, no row changes. A failed `INSERT` still consumes its sequence value.
19. A transaction sees its own writes from its next statement; other sessions see none of them until `COMMIT`, which flips one transaction status and rewrites nothing. A statement that finished long ago is still invisible to others.
20. A plain `SELECT` never waits for an open writer and returns the old committed version. `SELECT ... FOR UPDATE` waits for it, then returns the **newest** version and re-checks its `WHERE`, so it can return no row. At `REPEATABLE READ` that wait ends in `40001`; `NOWAIT` fails at once with `55P03`.
21. An `UPDATE` or `DELETE` of a row another transaction has written waits until that transaction ends, however long ago its statement finished. After a commit it re-evaluates the `WHERE` on the newest row version: `UPDATE ... WHERE id = 5 AND x = 0` returns `UPDATE 0` if the other transaction changed `x`.
22. A multi-row `UPDATE` works one row at a time in scan order, not "lock everything, then write". It writes and locks each free row, waits at the first held row, and does not reach the rows after it until the wait ends. The rows already written stay locked, and invisible to others, for as long as it waits.
23. After a wait, the recheck applies only to rows another transaction changed after the statement's snapshot, and it evaluates the whole `WHERE`: with `x = 0 OR tag = 'hot'`, a row whose `x` changed still matches by `tag`. A commit after the snapshot triggers the recheck even if the statement never waited.
24. If the holder rolls back, the waiter updates the original row with no recheck. If the waiter is cancelled (`lock_timeout`, `statement_timeout`, deadlock victim), the statement's writes to earlier rows are discarded; the holder is unaffected.
25. Whoever reaches a row first holds it. A `FOR UPDATE` on row 5 taken before a multi-row `UPDATE` reaches it makes the `UPDATE` wait there, after it has written the rows before it.
26. A row lock lasts until the end of the transaction that took it, not of the statement. A lock taken by statement 12 of 40 blocks writers until the `COMMIT`. A `ROLLBACK TO SAVEPOINT` that undoes the statement releases its locks at once; `RELEASE SAVEPOINT` does not.
27. `UPDATE` has no `SKIP LOCKED`. To update only the rows nobody holds, use `WHERE id IN (SELECT id ... FOR UPDATE SKIP LOCKED)`.
28. A transaction can insert a child of a parent it inserted and has not committed. Another session's child insert does **not** wait for that parent; it fails at once with `23503`, even if the parent commits a moment later.

## Lock queue and timeouts

29. An `ALTER TABLE` waiting for `AccessExclusiveLock`, even behind an idle transaction that only read the table, makes every later `SELECT` and `INSERT` on that table queue behind it until the holder's transaction ends. Run DDL on a busy table as `BEGIN; SET LOCAL lock_timeout = '200ms'; <DDL>; COMMIT` and retry on `canceling statement due to lock timeout` (SQLSTATE 55P03).
30. "Fast" DDL still takes `AccessExclusiveLock`: `ADD COLUMN` with a constant default, `SET DEFAULT`, widening a `varchar`, `ADD CONSTRAINT ... NOT VALID`. Only `VALIDATE CONSTRAINT`, `ANALYZE`, `VACUUM` and `CREATE INDEX CONCURRENTLY` (`ShareUpdateExclusiveLock`) let reads and writes continue. Commit DDL in its own short transaction: the lock lasts until `COMMIT`, not until the statement returns.
31. `lock_timeout` (55P03) and `statement_timeout` (`canceling statement due to statement timeout`, 57014) cancel only the statement. `idle_in_transaction_session_timeout` (`terminating connection due to idle-in-transaction timeout`, 25P03) and `transaction_timeout` (PostgreSQL 17 and later, 25P04) end the session, and the client finds out only on its next statement.
32. `SET LOCAL` works only inside a transaction block; in autocommit mode it just emits `WARNING: SET LOCAL can only be used in transaction blocks`. A plain `SET` lasts for the rest of the session, and a `SET` inside a transaction that rolls back is undone.
33. End an idle lock holder with `pg_terminate_backend(pid)`; `pg_cancel_backend(pid)` returns true but leaves an `idle in transaction` session and its locks in place.
34. `ADD CONSTRAINT ... NOT NULL col NOT VALID` exists only from PostgreSQL 18 (on 16 it is a `syntax error at or near "NOT"`). On 16 and 17, add `CHECK (col IS NOT NULL) NOT VALID`, then `VALIDATE CONSTRAINT`.

## Concurrent index builds

35. A plain `CREATE INDEX` takes a `ShareLock` on the table: reads continue, but every write waits until the build finishes. `CREATE INDEX CONCURRENTLY` takes a `ShareUpdateExclusiveLock`, so writes continue, but it can't run inside a transaction block and it takes longer.
36. A concurrent build waits for older transactions in the same database. In phase `waiting for writers before build` it waits for transactions that wrote to the table; in `waiting for old snapshots`, for transactions holding a snapshot, such as `REPEATABLE READ`. `pg_stat_progress_create_index.current_locker_pid` names the session it is waiting for. Read-only `READ COMMITTED` sessions, writes to other tables and other databases don't block it.
37. A failed or cancelled concurrent build leaves an **invalid** index (`indisvalid = false`) that queries never use. If it failed after being marked ready (`indisready = true`), writes still maintain it and a unique one still enforces uniqueness; if it failed earlier, it does neither. A `statement_timeout` that cancels the wait counts as a failure.
38. `CREATE INDEX ... IF NOT EXISTS` skips a same-named invalid index with only a notice. After any failed build, check `indisvalid` before trusting a rerun.
39. Repair an invalid index once the cause is gone (duplicates removed, blocker ended): `REINDEX INDEX CONCURRENTLY <name>`, or `DROP INDEX CONCURRENTLY <name>` and build it again. Run each as its own statement.

## Roles and privileges

40. A user is a role with `LOGIN`, and a group is a role with members; there is one kind of object. Roles are shared by the whole server, while table and schema grants belong to one database, so connect to the right database before running `GRANT`.
41. A superuser skips every check except `LOGIN`. Test grants by logging in as the role itself: a superuser session hides missing grants, and it can `SET ROLE` into anything.
42. `GRANT` only adds and `REVOKE` removes only the grant it names; there is no deny. Access that comes from a group, `pg_read_all_data` or `PUBLIC` survives a `REVOKE` from the member. To match a list exactly, run `REVOKE ALL ON ALL TABLES IN SCHEMA public FROM <role>` and the grants in one transaction.
43. To hide columns, grant only the allowed ones: `GRANT SELECT (id, name) ON t TO r`. `GRANT SELECT ON t` followed by `REVOKE SELECT (secret) ON t` silently leaves `secret` readable. A table grant also covers columns added later; a column grant does not, and makes `SELECT *` fail.
44. Members inherit privileges and owner's rights, never attributes (`SUPERUSER`, `CREATEDB`), which need `SET ROLE`. `ALTER ROLE ... SET` values apply only when that role itself logs in, not by inheritance or `SET ROLE`.
45. Build a read-only role from an allowlist of `SELECT` grants and let it own nothing. `default_transaction_read_only = on` is only a default the session can turn off, and a table's owner can always grant itself back what you revoke; move ownership with `ALTER TABLE ... OWNER TO`.
46. Do not judge a role by its name (`_ro`, `admin`). Check `pg_roles`, memberships, ownership and `has_table_privilege()`.
47. `password authentication failed for user "x"` also means the role does not exist or its password expired; the server log says which. `role "x" is not permitted to log in` means the password was right and `LOGIN` is missing.

## Debug procedure

01. Find sessions holding a transaction open, oldest first:
    `SELECT pid, usename, state, backend_xmin, xact_start, left(query, 60) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%' ORDER BY xact_start;`
02. Find sessions waiting for a lock, and who blocks them (a row-lock wait shows as `Lock` / `transactionid`, a table-lock wait as `Lock` / `relation`):
    `SELECT pid, wait_event_type, wait_event, pg_blocking_pids(pid) AS blocked_by, left(query, 60) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0;`
03. Find the root blocker of a queue: a session that blocks others but is not blocked itself. Queued readers name the waiting `ALTER`, not the idle session behind it:
    `SELECT a.pid, a.state, now() - a.xact_start AS xact_age, left(a.query, 60) FROM pg_stat_activity a WHERE a.pid IN (SELECT unnest(pg_blocking_pids(w.pid)) FROM pg_stat_activity w) AND cardinality(pg_blocking_pids(a.pid)) = 0;`
04. See which locks are held or awaited on a table:
    `SELECT pid, mode, granted FROM pg_locks WHERE relation = '<table>'::regclass;`
05. Watch a concurrent build, and see who it is waiting for:
    `SELECT pid, phase, current_locker_pid, blocks_done, blocks_total, tuples_done, tuples_total FROM pg_stat_progress_create_index;`
06. List invalid indexes:
    `SELECT c.relname, t.relname AS table, i.indisready FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid WHERE NOT i.indisvalid;`
07. Check a driver connection's transaction state: psycopg 3 `conn.info.transaction_status` (`IDLE`, `INTRANS`, `INERROR`); psycopg2 `conn.get_transaction_status()` (`0` idle, `2` in transaction, `3` in error). In `psql`, the default prompt shows `*` inside a transaction and `!` inside a failed one.
08. To see exactly what a client sends, run a test server with `-c log_statement=all` and read its log for `BEGIN`, `SAVEPOINT`, `COMMIT` and `ROLLBACK`. Set `log_lock_waits = on` to log every lock wait longer than `deadlock_timeout`.
09. See which rows a blocked multi-row `UPDATE` has already written and locked, and which rows are still free (this takes and releases a lock on the free rows):
    `SELECT id FROM <table> ORDER BY id FOR UPDATE SKIP LOCKED;`
10. Explain a `permission denied`, or access that should not exist. Check who you are, the effective privilege, then the memberships:
    `SELECT session_user, current_user;`
    `SELECT has_table_privilege('<role>', '<table>', 'SELECT'), has_any_column_privilege('<role>', '<table>', 'SELECT');`
    `SELECT roleid::regrole, inherit_option, set_option FROM pg_auth_members WHERE member = '<role>'::regrole;`

## References

- `references/transactions.md`: the server's transaction model, how drivers emulate "autocommit off", multi-statement strings, the aborted state and why the server waits for `ROLLBACK`, savepoints, and idle-in-transaction sessions, with measured results. Read it when a transaction behaves unexpectedly.
- `references/isolation-levels.md`: `READ COMMITTED` vs `REPEATABLE READ` vs `SERIALIZABLE` with concurrent sessions (non-repeatable reads, phantoms, when the snapshot is taken, `READ COMMITTED` re-checks returning `UPDATE 0`, lost update vs 40001, write skew, unexpected serialization failures), retrying the whole transaction, and setting the level from SQL, psycopg 3 and Django. Read it before choosing an isolation level, or when you see SQLSTATE 40001 or a concurrent update that silently did nothing.
- `references/row-locks.md`: what `FOR UPDATE` blocks and for how long, the lock outside a transaction, the lost-update race and its two fixes, `NOWAIT`, `SKIP LOCKED`, joins and `OF`, `FOR NO KEY UPDATE` with foreign keys, deadlocks, and finding the blocking session. Read it before writing lock-then-update code, or when sessions wait on each other.
- `references/uncommitted-writes-and-row-by-row-updates.md`: process A with an open transaction against process B with a plain `SELECT`, an autocommit `UPDATE`, a multi-row `UPDATE` with an `OR`, and `SELECT ... FOR UPDATE`: own-write visibility, how the waiting statement resumes (row by row, which rows are rechecked, rollback and cancel), the lock held from statement 12 of 40, lost updates with and without `FOR UPDATE`, `SKIP LOCKED` for `UPDATE`, and foreign keys against an uncommitted parent, as timelines with measured results. Read it when a statement waits, returns an old value, or updates fewer rows than expected.
- `references/lock-queue-and-timeouts.md`: the lock-queue outage (an `ALTER` waiting behind an idle-in-transaction reader blocks every new query), reading `pg_locks`, `pg_blocking_pids()` and `log_lock_waits`, cancel vs terminate, each timeout with its error text, SQLSTATE and effect on the session, `SET` vs `SET LOCAL`, the `lock_timeout` and retry pattern for DDL, and the table lock each common DDL takes. Read it before running DDL on a busy table, or when queries pile up behind a migration.
- `references/concurrent-indexes.md`: plain vs concurrent builds, lock modes, the build's phases and what blocks each, invalid indexes, `IF NOT EXISTS`, monitoring and repair. Read it before building an index on a busy table, or when a build hangs or fails.
- `references/roles-and-privileges.md`: roles from the beginning, with diagrams: role vs user vs group, `pg_roles` and the other catalog views, what each login error means, superuser, who can create roles, membership, `INHERIT` and `SET ROLE`, table and column grants, ownership, a read-only role recipe, audit queries, and recovering a server whose only superuser cannot log in. Read it to explain roles to someone, before creating or restricting a role, or when access is wrongly denied or allowed.
- `scripts/check_roles_and_privileges.py`: runs the 12 scenarios of that reference against a disposable server (`uv run scripts/check_roles_and_privileges.py --postgres <url>`).
- `scripts/check_row_by_row_update.py`: runs the 18 scenarios of that reference against a disposable server (`uv run scripts/check_row_by_row_update.py --postgres <url>`).
- For Django-specific behaviour (`atomic()`, `ATOMIC_REQUESTS`, migrations, `AddIndexConcurrently`, bulk operations), use the `django` skill.
