# /// script
# requires-python = ">=3.14"
# dependencies = ["psycopg[binary]>=3.3"]
# ///
"""Reproduce how PostgreSQL runs UPDATE, SELECT and SELECT FOR UPDATE against rows
another transaction has written but not committed.

Every scenario prints what it observed and checks it. Use a disposable database:

    uv run scripts/check_row_by_row_update.py --postgres postgresql://postgres:test@127.0.0.1:55433/postgres
"""

import argparse
import sys
import threading
import time

import psycopg

HOLD = 1.5
FAILED = []


def check(ok: bool, text: str) -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {text}")
    if not ok:
        FAILED.append(text)


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True)


def reset(conn: psycopg.Connection) -> None:
    """Eight rows in physical order; id 5 carries tag 'hot'."""
    conn.execute("DROP TABLE IF EXISTS child, parent, t")
    conn.execute("CREATE TABLE t (id int PRIMARY KEY, x int, y text, tag text)")
    conn.execute(
        "INSERT INTO t SELECT g, 0, 'orig', CASE WHEN g = 5 THEN 'hot' END FROM generate_series(1, 8) g"
    )


def column(conn: psycopg.Connection, sql: str) -> list:
    return [row[0] for row in conn.execute(sql).fetchall()]


class Background:
    """Run one statement on its own connection in a thread and record how it ended."""

    def __init__(self, url: str, sql: str, setup: tuple[str, ...] = ()) -> None:
        self.conn = connect(url)
        self.pid = self.conn.info.backend_pid
        self.sql = sql
        self.setup = setup
        self.rowcount = None
        self.rows = None
        self.error = None
        self.elapsed = None
        self.thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        for statement in self.setup:
            self.conn.execute(statement)
        started = time.monotonic()
        try:
            cursor = self.conn.execute(self.sql)
            self.rowcount = cursor.rowcount
            self.rows = cursor.fetchall() if cursor.description else None
        except psycopg.Error as error:
            self.error = error
        self.elapsed = time.monotonic() - started

    def start(self) -> "Background":
        self.thread.start()
        return self

    def waits_for_lock(self, probe: psycopg.Connection) -> bool:
        for _ in range(100):
            row = probe.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                (self.pid,),
            ).fetchone()
            if row and row[0] == "Lock":
                return True
            time.sleep(0.05)
        return False

    def finish(self) -> "Background":
        self.thread.join()
        self.conn.close()
        return self


def scenario_own_writes_visibility(url: str) -> None:
    print(
        "1. A transaction sees its own writes; other sessions see them only after COMMIT"
    )
    a, b = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    mine = a.execute("SELECT x FROM t WHERE id = 5").fetchone()[0]
    started = time.monotonic()
    other = b.execute("SELECT x FROM t WHERE id = 5").fetchone()[0]
    elapsed = time.monotonic() - started
    check(mine == 1, f"A reads its own uncommitted write: x = {mine}")
    check(
        other == 0 and elapsed < 0.5,
        f"B's plain SELECT returns at once ({elapsed:.3f}s) with the old x = {other}",
    )
    a.execute("COMMIT")
    after = b.execute("SELECT x FROM t WHERE id = 5").fetchone()[0]
    check(after == 1, f"B's next SELECT after A's COMMIT reads x = {after}")
    a.close()
    b.close()


def scenario_update_waits_for_commit(url: str) -> None:
    print(
        "2. A single autocommit UPDATE of a row held by an open transaction waits for that COMMIT"
    )
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(url, "UPDATE t SET x = 700 WHERE id = 5").start()
    check(b.waits_for_lock(probe), "B is waiting on a Lock wait event")
    time.sleep(HOLD)
    a.execute("COMMIT")
    b.finish()
    final = a.execute("SELECT x FROM t WHERE id = 5").fetchone()[0]
    check(b.elapsed >= HOLD, f"B returned only after A's COMMIT ({b.elapsed:.2f}s)")
    check(
        b.rowcount == 1 and final == 700,
        f"B updated the new version: rowcount {b.rowcount}, x = {final}",
    )
    a.close()
    probe.close()


def scenario_update_recheck_fails(url: str) -> None:
    print("3. After the wait, the WHERE is re-evaluated on the newest row version")
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(url, "UPDATE t SET x = 700 WHERE id = 5 AND x = 0").start()
    check(b.waits_for_lock(probe), "B is waiting")
    a.execute("COMMIT")
    b.finish()
    final = a.execute("SELECT x FROM t WHERE id = 5").fetchone()[0]
    check(
        b.rowcount == 0 and final == 1,
        f"B's WHERE x = 0 no longer matches: rowcount {b.rowcount}, x = {final}",
    )
    a.close()
    probe.close()


def scenario_select_does_not_wait(url: str) -> None:
    print(
        "4. Plain SELECT does not wait; SELECT FOR UPDATE waits and returns the newest version"
    )
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    plain = Background(url, "SELECT x FROM t WHERE id = 5").start().finish()
    check(
        plain.elapsed < 0.5 and plain.rows == [(0,)],
        f"plain SELECT: {plain.elapsed:.3f}s, rows {plain.rows}",
    )
    locking = Background(url, "SELECT x FROM t WHERE id = 5 FOR UPDATE").start()
    check(locking.waits_for_lock(probe), "FOR UPDATE is waiting")
    time.sleep(HOLD)
    a.execute("COMMIT")
    locking.finish()
    check(
        locking.elapsed >= HOLD and locking.rows == [(1,)],
        f"FOR UPDATE returned after the COMMIT ({locking.elapsed:.2f}s) with the new x, rows {locking.rows}",
    )
    a.close()
    probe.close()


def scenario_multi_row_update(url: str) -> None:
    print(
        "5. A multi-row UPDATE blocks at the first locked row, having already written the rows before it"
    )
    a, probe, other = connect(url), connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(url, "UPDATE t SET y = 'b' WHERE x = 0 OR tag = 'hot'").start()
    check(b.waits_for_lock(probe), "B is waiting")
    free = column(other, "SELECT id FROM t ORDER BY id FOR UPDATE SKIP LOCKED")
    seen = column(other, "SELECT y FROM t WHERE y <> 'orig'")
    check(
        free == [6, 7, 8],
        f"rows still free for a third session: {free} (1 to 4 locked by B, 5 by A)",
    )
    check(
        seen == [], "no other session sees B's writes to rows 1 to 4 before B commits"
    )
    a.execute("COMMIT")
    b.finish()
    updated = column(a, "SELECT id FROM t WHERE y = 'b' ORDER BY id")
    check(
        b.rowcount == 8 and updated == list(range(1, 9)),
        f"OR branch tag = 'hot' still matched row 5 after A changed x: rowcount {b.rowcount}",
    )
    a.close()
    probe.close()
    other.close()


def scenario_recheck_covers_whole_where(url: str) -> None:
    print("6. Only the row A changed is re-evaluated, with the whole WHERE")
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(url, "UPDATE t SET y = 'b' WHERE x = 0").start()
    check(b.waits_for_lock(probe), "B is waiting")
    a.execute("COMMIT")
    b.finish()
    updated = column(a, "SELECT id FROM t WHERE y = 'b' ORDER BY id")
    check(
        b.rowcount == 7 and updated == [1, 2, 3, 4, 6, 7, 8],
        f"row 5 skipped, the other seven updated: rowcount {b.rowcount}",
    )
    a.close()
    probe.close()


def scenario_recheck_without_waiting(url: str) -> None:
    print(
        "7. A row committed by another transaction after B's snapshot is re-evaluated without any wait"
    )
    a, probe = connect(url), connect(url)
    reset(a)
    slow = "UPDATE t SET y = 'b' WHERE x = 0 AND (id <> 3 OR pg_sleep(2) IS NOT NULL)"
    b = Background(url, slow).start()
    time.sleep(0.7)
    a.execute("UPDATE t SET x = 1 WHERE id = 7")
    waited = probe.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
    ).fetchone()[0]
    b.finish()
    updated = column(a, "SELECT id FROM t WHERE y = 'b' ORDER BY id")
    check(waited == 0, "nothing waited on a lock")
    check(
        b.rowcount == 7 and 7 not in updated,
        f"row 7 was committed by A during B's statement, B's snapshot still matched it, and B skipped it: rowcount {b.rowcount}",
    )
    a.close()
    probe.close()


def scenario_other_outcomes(url: str) -> None:
    print("8. A rolls back, or B is cancelled while waiting")
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(url, "UPDATE t SET y = 'b' WHERE x = 0").start()
    check(b.waits_for_lock(probe), "B is waiting")
    a.execute("ROLLBACK")
    b.finish()
    check(
        b.rowcount == 8,
        f"A rolled back: B updated all eight rows, rowcount {b.rowcount}",
    )

    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = (
        Background(
            url,
            "UPDATE t SET y = 'b' WHERE x = 0",
            setup=("SET lock_timeout = '700ms'",),
        )
        .start()
        .finish()
    )
    a.execute("COMMIT")
    left = column(a, "SELECT count(*) FROM t WHERE y = 'b'")[0]
    check(
        b.error is not None and b.error.sqlstate == "55P03" and left == 0,
        f"B cancelled by lock_timeout (SQLSTATE {b.error and b.error.sqlstate}): its writes to rows 1 to 4 are gone, rows changed: {left}",
    )
    a.close()
    probe.close()


def scenario_savepoint_releases_locks(url: str) -> None:
    print("9. Row locks taken inside a rolled-back savepoint are released at once")
    a, b = connect(url), connect(url)
    b.execute("SET lock_timeout = '500ms'")
    reset(a)
    a.execute("BEGIN")
    a.execute("SAVEPOINT s")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    a.execute("ROLLBACK TO SAVEPOINT s")
    started = time.monotonic()
    b.execute("UPDATE t SET x = 700 WHERE id = 5")
    check(
        time.monotonic() - started < 0.4,
        "after ROLLBACK TO SAVEPOINT, B's UPDATE is not blocked although A's transaction is open",
    )
    a.execute("ROLLBACK")

    reset(a)
    a.execute("BEGIN")
    a.execute("SAVEPOINT s")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    a.execute("RELEASE SAVEPOINT s")
    try:
        b.execute("UPDATE t SET x = 700 WHERE id = 5")
        blocked = False
    except psycopg.errors.LockNotAvailable:
        blocked = True
    check(blocked, "after RELEASE SAVEPOINT, the lock stays until A's transaction ends")
    a.execute("ROLLBACK")
    a.close()
    b.close()


def scenario_skip_locked_in_update(url: str) -> None:
    print("10. UPDATE has no SKIP LOCKED; use a locking subquery to skip the held rows")
    a = connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = (
        Background(
            url,
            "UPDATE t SET y = 'b' WHERE id IN (SELECT id FROM t WHERE x = 0 FOR UPDATE SKIP LOCKED)",
        )
        .start()
        .finish()
    )
    check(
        b.elapsed < 0.5 and b.rowcount == 7,
        f"B updated the seven free rows without waiting: {b.elapsed:.3f}s, rowcount {b.rowcount}",
    )
    a.execute("ROLLBACK")
    a.close()


def scenario_foreign_key(url: str) -> None:
    print(
        "11. A foreign key check sees the parent row of the same transaction; other sessions do not"
    )
    a, b = connect(url), connect(url)
    a.execute("DROP TABLE IF EXISTS child, parent, t")
    a.execute("CREATE TABLE parent (id int PRIMARY KEY)")
    a.execute(
        "CREATE TABLE child (id serial PRIMARY KEY, parent_id int REFERENCES parent)"
    )
    a.execute("BEGIN")
    a.execute("INSERT INTO parent VALUES (1)")
    a.execute("INSERT INTO child (parent_id) VALUES (1)")
    check(True, "A inserted a child of its own uncommitted parent")
    started = time.monotonic()
    try:
        b.execute("INSERT INTO child (parent_id) VALUES (1)")
        sqlstate = None
    except psycopg.errors.ForeignKeyViolation as error:
        sqlstate = error.sqlstate
    elapsed = time.monotonic() - started
    check(
        sqlstate == "23503" and elapsed < 0.5,
        f"B does not wait for the uncommitted parent, it fails at once: SQLSTATE {sqlstate}, {elapsed:.3f}s",
    )
    a.execute("COMMIT")
    b.execute("INSERT INTO child (parent_id) VALUES (1)")
    check(True, "the same insert from B succeeds once A has committed")
    a.close()
    b.close()


def scenario_statement_is_atomic(url: str) -> None:
    print(
        "12. One statement is all-or-nothing, but a failed INSERT still consumes sequence values"
    )
    a = connect(url)
    a.execute("DROP TABLE IF EXISTS child, parent, t")
    a.execute("CREATE TABLE t (id int PRIMARY KEY, n int)")
    a.execute("INSERT INTO t SELECT g, g FROM generate_series(1, 8) g")
    try:
        a.execute("UPDATE t SET n = 10 / (n - 3) + 100")
    except psycopg.errors.DivisionByZero:
        pass
    changed = column(a, "SELECT count(*) FROM t WHERE n > 8")[0]
    check(
        changed == 0,
        f"the UPDATE failed at n = 3 and none of the other rows changed: {changed}",
    )
    a.execute("DROP TABLE t")
    a.execute("CREATE TABLE t (id serial PRIMARY KEY, k int UNIQUE)")
    a.execute("INSERT INTO t (k) VALUES (1)")
    try:
        a.execute("INSERT INTO t (k) VALUES (1)")
    except psycopg.errors.UniqueViolation:
        pass
    a.execute("INSERT INTO t (k) VALUES (2)")
    ids = column(a, "SELECT id FROM t ORDER BY id")
    check(ids == [1, 3], f"the failed INSERT consumed id 2: ids {ids}")
    a.execute("DROP TABLE t")
    a.close()


def scenario_lock_lasts_whole_transaction(url: str) -> None:
    print(
        "13. A lock taken by statement 12 of 40 is held until the COMMIT, not until that statement ends"
    )
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    for _ in range(11):
        a.execute("SELECT 1")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    for _ in range(28):
        a.execute("SELECT 1")
    b = Background(url, "SELECT x FROM t WHERE id = 5 FOR UPDATE").start()
    check(
        b.waits_for_lock(probe),
        "after 28 more statements, FOR UPDATE on row 5 is still waiting",
    )
    other = Background(url, "SELECT x FROM t WHERE id = 6 FOR UPDATE").start().finish()
    check(
        other.elapsed < 0.5,
        f"FOR UPDATE on a different row is not blocked ({other.elapsed:.3f}s)",
    )
    a.execute("COMMIT")
    b.finish()
    check(b.rows == [(1,)], f"released by the COMMIT: rows {b.rows}")
    a.close()
    probe.close()


def scenario_for_update_rechecks_filter(url: str) -> None:
    print(
        "14. SELECT FOR UPDATE re-evaluates its WHERE on the newest version after the wait"
    )
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(url, "SELECT id FROM t WHERE id = 5 AND x = 0 FOR UPDATE").start()
    check(b.waits_for_lock(probe), "B is waiting")
    a.execute("COMMIT")
    b.finish()
    check(
        b.rows == [],
        f"A's commit made x = 1, so the row no longer qualifies: rows {b.rows}",
    )
    a.close()
    probe.close()


def scenario_lock_first_wins(url: str) -> None:
    print(
        "15. Whoever reaches row 5 first holds it: B's FOR UPDATE first makes A's multi-row UPDATE wait"
    )
    b, probe, other = connect(url), connect(url), connect(url)
    reset(b)
    b.execute("BEGIN")
    b.execute("SELECT 1 FROM t WHERE id = 5 FOR UPDATE")
    a = Background(url, "UPDATE t SET y = 'a' WHERE x = 0").start()
    check(
        a.waits_for_lock(probe), "the multi-row UPDATE is waiting for B's lock on row 5"
    )
    free = column(other, "SELECT id FROM t ORDER BY id FOR UPDATE SKIP LOCKED")
    check(
        free == [6, 7, 8], f"it already wrote and locked rows 1 to 4: free rows {free}"
    )
    b.execute("COMMIT")
    a.finish()
    check(
        a.rowcount == 8,
        f"after B's COMMIT it finished all eight rows: rowcount {a.rowcount}",
    )
    b.close()
    probe.close()
    other.close()


def increment_race(url: str, select: str) -> tuple[int, int]:
    """Two sessions each read x, add one, write it back. Returns B's read and the final x."""
    a, b = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    b.execute("BEGIN")
    read_a = a.execute(select).fetchone()[0]
    read_b = []

    def second() -> None:
        read_b.append(b.execute(select).fetchone()[0])
        b.execute("UPDATE t SET x = %s WHERE id = 5", (read_b[0] + 1,))
        b.execute("COMMIT")

    thread = threading.Thread(target=second)
    thread.start()
    time.sleep(0.5)
    a.execute("UPDATE t SET x = %s WHERE id = 5", (read_a + 1,))
    a.execute("COMMIT")
    thread.join()
    final = a.execute("SELECT x FROM t WHERE id = 5").fetchone()[0]
    a.close()
    b.close()
    return read_b[0], final


def scenario_lost_update(url: str) -> None:
    print("16. Read, add one in the application, write: with and without FOR UPDATE")
    read, final = increment_race(url, "SELECT x FROM t WHERE id = 5")
    check(
        final == 1,
        f"plain SELECT: both read x = {read} and wrote 1, one increment lost, final x = {final}",
    )
    read, final = increment_race(url, "SELECT x FROM t WHERE id = 5 FOR UPDATE")
    check(
        final == 2,
        f"FOR UPDATE: B waited for A's COMMIT, read x = {read}, final x = {final}",
    )


def scenario_for_update_repeatable_read(url: str) -> None:
    print("17. At REPEATABLE READ the same wait ends in a serialization failure")
    a, probe = connect(url), connect(url)
    reset(a)
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    b = Background(
        url,
        "SELECT x FROM t WHERE id = 5 FOR UPDATE",
        setup=("BEGIN ISOLATION LEVEL REPEATABLE READ", "SELECT 1"),
    ).start()
    check(b.waits_for_lock(probe), "FOR UPDATE is waiting")
    a.execute("COMMIT")
    b.finish()
    check(
        b.error is not None and b.error.sqlstate == "40001",
        f"after A's COMMIT it fails with SQLSTATE {b.error and b.error.sqlstate} instead of returning the new row",
    )
    a.close()
    probe.close()


def scenario_for_update_nowait(url: str) -> None:
    print(
        "18. FOR UPDATE outside a transaction protects nothing; NOWAIT fails at once on a held row"
    )
    a, b = connect(url), connect(url)
    reset(a)
    a.execute("SELECT 1 FROM t WHERE id = 5 FOR UPDATE")
    started = time.monotonic()
    b.execute("UPDATE t SET x = 700 WHERE id = 5")
    check(
        time.monotonic() - started < 0.4,
        "a FOR UPDATE in autocommit mode already released its lock: B's UPDATE did not wait",
    )
    a.execute("BEGIN")
    a.execute("UPDATE t SET x = 1 WHERE id = 5")
    try:
        b.execute("SELECT x FROM t WHERE id = 5 FOR UPDATE NOWAIT")
        sqlstate = None
    except psycopg.errors.LockNotAvailable as error:
        sqlstate = error.sqlstate
    check(
        sqlstate == "55P03",
        f"NOWAIT against A's uncommitted UPDATE: SQLSTATE {sqlstate}",
    )
    a.execute("ROLLBACK")
    a.close()
    b.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--postgres", required=True, help="URL of a disposable PostgreSQL database"
    )
    url = parser.parse_args().postgres
    with connect(url) as conn:
        print(conn.execute("SELECT version()").fetchone()[0])
        print(f"psycopg {psycopg.__version__}\n")
    for scenario in (
        scenario_own_writes_visibility,
        scenario_update_waits_for_commit,
        scenario_update_recheck_fails,
        scenario_select_does_not_wait,
        scenario_multi_row_update,
        scenario_recheck_covers_whole_where,
        scenario_recheck_without_waiting,
        scenario_other_outcomes,
        scenario_savepoint_releases_locks,
        scenario_skip_locked_in_update,
        scenario_foreign_key,
        scenario_statement_is_atomic,
        scenario_lock_lasts_whole_transaction,
        scenario_for_update_rechecks_filter,
        scenario_lock_first_wins,
        scenario_lost_update,
        scenario_for_update_repeatable_read,
        scenario_for_update_nowait,
    ):
        scenario(url)
        print()
    with connect(url) as conn:
        conn.execute("DROP TABLE IF EXISTS child, parent, t")
    print(f"{len(FAILED)} check(s) failed" if FAILED else "all checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
