# Uncommitted Writes and Row-by-Row Updates

What a second session sees, and waits for, when another transaction has written rows but not committed: a single `UPDATE`, a multi-row `UPDATE` with an `OR`, a plain `SELECT`, and `SELECT … FOR UPDATE`, with the other transaction committing, rolling back, or holding the row through 40 statements.

Verified by experiment on PostgreSQL 16.16 and 18.7 with identical results, using psycopg 3.3.10 as the client. Every scenario below is a numbered check in `scripts/check_row_by_row_update.py`; run it against a disposable database to reproduce them. The row-level rules are documented in [Explicit Locking](https://www.postgresql.org/docs/18/explicit-locking.html) and the `READ COMMITTED` recheck in [Transaction Isolation](https://www.postgresql.org/docs/18/transaction-iso.html#XACT-READ-COMMITTED).

______________________________________________________________________

## Table of Contents

01. [Setup and Names](#1-setup-and-names)
02. [One Statement Is Atomic](#2-one-statement-is-atomic)
03. [Own Writes Are Visible, Others' Are Not](#3-own-writes-are-visible-others-are-not)
04. [A Single UPDATE Meets a Held Row](#4-a-single-update-meets-a-held-row)
05. [A Multi-Row UPDATE Works Row by Row](#5-a-multi-row-update-works-row-by-row)
06. [Which Rows Are Re-Evaluated](#6-which-rows-are-re-evaluated)
07. [When the Other Transaction Rolls Back, or You Are Cancelled](#7-when-the-other-transaction-rolls-back-or-you-are-cancelled)
08. [Plain SELECT vs SELECT FOR UPDATE](#8-plain-select-vs-select-for-update)
09. [The Lock Lasts the Whole Transaction](#9-the-lock-lasts-the-whole-transaction)
10. [Read, Add One, Write: With and Without FOR UPDATE](#10-read-add-one-write-with-and-without-for-update)
11. [UPDATE Has No SKIP LOCKED](#11-update-has-no-skip-locked)
12. [Foreign Keys and Uncommitted Parents](#12-foreign-keys-and-uncommitted-parents)
13. [How This Was Verified](#13-how-this-was-verified)
14. [Quick Reference](#14-quick-reference)

______________________________________________________________________

## 1. Setup and Names

Process A holds an open transaction. Process B is the second session. The table has eight rows in physical order, `id` 1 to 8, with `x = 0`; row 5 also has `tag = 'hot'`.

```sql
CREATE TABLE t (id int PRIMARY KEY, x int, y text, tag text);
```

"Autocommit" below means B sends the statement with no `BEGIN`.

______________________________________________________________________

## 2. One Statement Is Atomic

Outside `BEGIN`, a statement runs in an implicit transaction: all rows change, or none do. A statement that fails halfway leaves nothing behind.

```sql
UPDATE t SET n = 10 / (n - 3) + 100;   -- ERROR: division by zero, at the row where n = 3
SELECT count(*) FROM t WHERE n > 8;    -- 0: the rows before it were not kept
```

Side effects outside the table are not undone. A failed `INSERT` still consumed its sequence value: after an insert that failed on a unique key, the next row got id 3, not 2. (Scenario 12.)

______________________________________________________________________

## 3. Own Writes Are Visible, Others' Are Not

An `UPDATE` inside a transaction runs at once and writes a new row version. That version belongs to A's transaction, so A sees it immediately and nobody else sees it until A's `COMMIT`.

```
A: BEGIN;
A: UPDATE t SET x = 1 WHERE id = 5;
A: SELECT x FROM t WHERE id = 5;     -- 1   (A's own write)
B: SELECT x FROM t WHERE id = 5;     -- 0   returned in 0.001 s, no wait
A: COMMIT;
B: SELECT x FROM t WHERE id = 5;     -- 1
```

Whether a version is visible depends on whether the transaction that wrote it has committed, not on whether the statement has finished. `COMMIT` changes one status for the whole transaction; the rows are not rewritten. (Scenario 1.)

______________________________________________________________________

## 4. A Single UPDATE Meets a Held Row

B's autocommit `UPDATE` of a row A has updated and not committed waits for A's transaction to end, however long ago A's statement finished.

```
A: BEGIN;
A: UPDATE t SET x = 1 WHERE id = 5;                     -- t = 0 s
B: UPDATE t SET x = 700 WHERE id = 5;                   -- t = 2.05 s, blocks (wait event Lock)
A: COMMIT;                                              -- B resumes
B: ...                                                  -- UPDATE 1, final x = 700
```

Measured: B returned 1.55 s after it started, exactly when A committed, and updated the new version.

After the wait, B re-evaluates its `WHERE` on the newest version of the row. A `WHERE` that no longer matches skips the row:

| B's statement                                 | After A set `x = 1` and committed |
| --------------------------------------------- | --------------------------------- |
| `UPDATE t SET x = 700 WHERE id = 5`           | `UPDATE 1`, `x = 700`             |
| `UPDATE t SET x = 700 WHERE id = 5 AND x = 0` | **`UPDATE 0`**, `x` stays 1       |

Check the row count; the second form is a compare-and-set. (Scenarios 2 and 3.)

______________________________________________________________________

## 5. A Multi-Row UPDATE Works Row by Row

PostgreSQL does not first pick the matching rows, then lock them all, then update them. It pulls rows from the scan one at a time and writes each as it reaches it. When it reaches a row another transaction holds, it waits there.

```
A: BEGIN; UPDATE t SET x = 1 WHERE id = 5;
B: UPDATE t SET y = 'b' WHERE x = 0 OR tag = 'hot';
```

```
rows 1-4   B writes each and locks it
row  5     held by A           B waits here
rows 6-8   not reached yet     untouched until the wait ends
```

A third session confirms it while B waits:

```sql
SELECT id FROM t ORDER BY id FOR UPDATE SKIP LOCKED;   -- 6, 7, 8
SELECT y FROM t WHERE y <> 'orig';                      -- no rows
```

- Rows 1 to 4 are locked by B, row 5 by A, so only 6 to 8 are free.
- B's writes to rows 1 to 4 are invisible to everyone else until B commits.
- B holds those four locks for as long as it waits, so anyone who needs rows 1 to 4 now waits behind B.
- Which rows are done before the wait depends on scan order (physical order for a sequential scan, index order for an index scan), not on the `WHERE`.
- When A commits, B continues with rows 6 to 8. Their `WHERE` is evaluated for the first time then, against the snapshot B took when the statement started, so A's commit changes nothing for them.

Whoever reaches a row first holds it. If B had run `SELECT … WHERE id = 5 FOR UPDATE` first, A's multi-row `UPDATE` would have written rows 1 to 4, then waited on row 5, and finished after B's `COMMIT` with all eight rows. (Scenarios 5 and 15.)

______________________________________________________________________

## 6. Which Rows Are Re-Evaluated

The recheck is not done for every row. It runs only for a row that another transaction changed after B's snapshot, and it evaluates the whole `WHERE`, including every branch of an `OR`.

| B's `WHERE`            | Row 5 after A set `x = 1` | Result                                       |
| ---------------------- | ------------------------- | -------------------------------------------- |
| `x = 0`                | no longer matches         | row 5 skipped: `UPDATE 7`                    |
| `x = 0 OR tag = 'hot'` | still matches by `tag`    | row 5 updated on its new version: `UPDATE 8` |

Rows nobody else touched are evaluated once, from the snapshot, with no recheck.

The recheck does not need a wait. If another transaction commits a change to a row after B's snapshot and before B reaches that row, B finds the version in its snapshot already replaced and rechecks the newest one, with no lock wait at all:

```
B: UPDATE t SET y = 'b' WHERE x = 0 AND (id <> 3 OR pg_sleep(2) IS NOT NULL);
A: UPDATE t SET x = 1 WHERE id = 7;     -- autocommit, while B sleeps on row 3
```

Measured: nothing waited on a lock, and B skipped row 7: `UPDATE 7`. (Scenarios 6 and 7.)

______________________________________________________________________

## 7. When the Other Transaction Rolls Back, or You Are Cancelled

| What happens while B waits on row 5             | Result for B                                                                          |
| ----------------------------------------------- | ------------------------------------------------------------------------------------- |
| A commits                                       | B rechecks row 5 on the new version (section 6) and continues                         |
| A rolls back                                    | B updates the original row, no recheck: `UPDATE 8`                                    |
| B hits `lock_timeout` (`55P03`) or is cancelled | the statement fails and its writes to rows 1 to 4 are discarded: no row has `y = 'b'` |

A's transaction is not affected by B in any case. Rolling back does not rewrite anything: the aborted transaction's row versions are simply ignored from then on, and vacuum removes them later. (Scenario 8.)

______________________________________________________________________

## 8. Plain SELECT vs SELECT FOR UPDATE

B reads row 5 while A holds an uncommitted update of it:

| B's statement                             | At once?      | Returns                                                                                  |
| ----------------------------------------- | ------------- | ---------------------------------------------------------------------------------------- |
| `SELECT x FROM t WHERE id = 5`            | yes (0.001 s) | the old value, `0`                                                                       |
| `SELECT x FROM t WHERE id = 5 FOR UPDATE` | no, waits     | after A's `COMMIT`, the **new** value, `1`                                               |
| `… WHERE id = 5 AND x = 0 FOR UPDATE`     | no, waits     | after A's `COMMIT`, **no row**: the newest version no longer matches                     |
| `… FOR UPDATE NOWAIT`                     | yes           | error `55P03`, `could not obtain lock on row in relation "t"`                            |
| `… FOR UPDATE` at `REPEATABLE READ`       | no, waits     | after A's `COMMIT`, error `40001`, `could not serialize access due to concurrent update` |

A plain `SELECT` takes no row lock, so it neither waits for A nor makes A wait. `FOR UPDATE` queues with the writers and, once it gets the row, reads the latest committed version rather than its snapshot. It is the one read that returns current data at `READ COMMITTED`.

`FOR UPDATE` in autocommit mode takes the lock and releases it when the statement ends, so B's next `UPDATE` did not wait. (Scenarios 4, 14, 17 and 18.)

______________________________________________________________________

## 9. The Lock Lasts the Whole Transaction

A's `UPDATE` was statement 12 of 40 inside one transaction. After the other 28 statements, B's `FOR UPDATE` on row 5 was still waiting; `FOR UPDATE` on row 6 returned at once (0.005 s). B returned only after A's `COMMIT`.

```
A: BEGIN
A: statements 1-11
A: statement 12   UPDATE ... WHERE id = 5     lock taken
A: statements 13-40                           lock held
A: COMMIT                                     lock released, B returns
```

A statement that touched row 5 and finished long ago still blocks B, so a long transaction blocks every writer of the rows it touched early. The exception is a savepoint:

| In A                                              | B's `UPDATE` of row 5 (`lock_timeout = 500ms`)    |
| ------------------------------------------------- | ------------------------------------------------- |
| `SAVEPOINT s; UPDATE …; ROLLBACK TO SAVEPOINT s;` | not blocked, though A's transaction is still open |
| `SAVEPOINT s; UPDATE …; RELEASE SAVEPOINT s;`     | blocked until A's transaction ends                |

(Scenarios 9 and 13.)

______________________________________________________________________

## 10. Read, Add One, Write: With and Without FOR UPDATE

Both processes read `x`, add one in application code, and write it back, starting from `x = 0`:

| Reads with                           | Final `x` | What happened                                                          |
| ------------------------------------ | --------- | ---------------------------------------------------------------------- |
| `SELECT x … WHERE id = 5`            | **1**     | both read 0 and wrote 1; one increment was lost                        |
| `SELECT x … WHERE id = 5 FOR UPDATE` | **2**     | the second read waited for the first `COMMIT`, then read 1 and wrote 2 |

Without the lock the snapshot read is correct as of its moment and wrong as a basis for a write. Take the lock in the same transaction as the write, or do the arithmetic in the statement (`UPDATE t SET x = x + 1 WHERE id = 5`). (Scenario 16.)

______________________________________________________________________

## 11. UPDATE Has No SKIP LOCKED

`UPDATE` always waits for a held row. To update only the free rows, choose them in a locking subquery:

```sql
UPDATE t SET y = 'b'
WHERE id IN (SELECT id FROM t WHERE x = 0 FOR UPDATE SKIP LOCKED);
```

With A holding row 5, this returned in 0.003 s with `UPDATE 7`. (Scenario 10.)

______________________________________________________________________

## 12. Foreign Keys and Uncommitted Parents

A transaction can insert a child of a parent row it inserted itself and has not committed: its foreign-key check sees its own write.

Another session cannot. Its check cannot see the uncommitted parent, so its child insert does **not** wait; it fails at once with `23503` (`foreign key violation`, 0.004 s), even if the parent's transaction commits a moment later. The same insert succeeds after that commit.

```
A: BEGIN; INSERT INTO parent VALUES (1); INSERT INTO child (parent_id) VALUES (1);   -- ok
B: INSERT INTO child (parent_id) VALUES (1);                                         -- ERROR 23503, at once
A: COMMIT;
B: INSERT INTO child (parent_id) VALUES (1);                                         -- ok
```

(Scenario 11.)

______________________________________________________________________

## 13. How This Was Verified

`scripts/check_row_by_row_update.py` runs 18 scenarios with two to three psycopg 3 sessions each. A waiting session is confirmed through `pg_stat_activity.wait_event_type = 'Lock'`; rows held by a session are found with `SELECT … FOR UPDATE SKIP LOCKED` from a third session. Every check passed on PostgreSQL 16.16 and 18.7.

```bash
uv run scripts/check_row_by_row_update.py --postgres postgresql://postgres:test@127.0.0.1:55433/postgres
```

______________________________________________________________________

## 14. Quick Reference

| Question                                                    | Answer                                                                           |
| ----------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Does a statement that fails halfway keep its earlier rows?  | No, one statement is all or nothing                                              |
| Does a failed `INSERT` give its sequence value back?        | No                                                                               |
| Does a transaction see its own uncommitted writes?          | Yes, from its next statement                                                     |
| Do other sessions?                                          | No, until `COMMIT`                                                               |
| Does a plain `SELECT` wait for an open writer?              | No, it returns the old committed version                                         |
| Does `SELECT … FOR UPDATE`?                                 | Yes, then it returns the newest version and re-checks its `WHERE`                |
| Does a multi-row `UPDATE` lock all its rows before writing? | No, one row at a time, in scan order; it waits at the first held row             |
| Which rows get the post-wait recheck?                       | Only rows another transaction changed after the snapshot, with the whole `WHERE` |
| Is a wait needed for the recheck?                           | No, a commit after the snapshot is enough                                        |
| How long is the lock from statement 12 of 40 held?          | Until the transaction ends, or until a `ROLLBACK TO SAVEPOINT` that undoes it    |
| Update only the rows nobody holds?                          | `WHERE id IN (SELECT id … FOR UPDATE SKIP LOCKED)`                               |
| Child insert for another session's uncommitted parent?      | Fails at once with `23503`; it does not wait                                     |
| Compare-and-set that cannot silently overwrite?             | `UPDATE … WHERE id = 5 AND x = 0`, then check the row count                      |
