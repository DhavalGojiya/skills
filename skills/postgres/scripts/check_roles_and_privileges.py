# /// script
# requires-python = ">=3.14"
# dependencies = ["psycopg[binary]>=3.3"]
# ///
"""Reproduce how PostgreSQL roles, logins, memberships and grants behave.

Every scenario prints what it observed and checks it, connecting as the role under
test. It creates roles, including superusers, and a second database, so use a
disposable server that asks for passwords, and connect as its bootstrap superuser:

    uv run scripts/check_roles_and_privileges.py --postgres postgresql://postgres:test@127.0.0.1:55433/postgres
"""

import argparse
import sys
from collections.abc import Callable

import psycopg
from psycopg.conninfo import make_conninfo

PASSWORD = "demo"
OTHER_DB = "demo_other"
FAILED = []


def check(ok: bool, text: str) -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {text}")
    if not ok:
        FAILED.append(text)


def connect(url: str, **overrides: str) -> psycopg.Connection:
    return psycopg.connect(make_conninfo(url, **overrides), autocommit=True)


def login(url: str, role: str, **overrides: str) -> psycopg.Connection:
    return connect(url, **{"user": role, "password": PASSWORD, **overrides})


def value(conn: psycopg.Connection, sql: str) -> object:
    return conn.execute(sql).fetchone()[0]


def outcome(conn: psycopg.Connection, sql: str) -> str:
    """Return 'ok', or the server's error message."""
    try:
        conn.execute(sql)
    except psycopg.Error as error:
        return error.diag.message_primary
    return "ok"


def login_error(url: str, role: str, password: str = PASSWORD) -> str:
    try:
        login(url, role, password=password).close()
    except psycopg.OperationalError as error:
        return str(error).split("FATAL:")[-1].strip().splitlines()[0]
    return "ok"


def expect(conn: psycopg.Connection, sql: str, wanted: str) -> None:
    role = value(conn, "SELECT current_user")
    got = outcome(conn, sql)
    check(got == wanted, f"{role}: {sql} -> {got}")


def clean(admin: psycopg.Connection) -> None:
    admin.execute("RESET ROLE")
    admin.execute(f"DROP DATABASE IF EXISTS {OTHER_DB}")
    roles = [
        row[0]
        for row in admin.execute(
            r"SELECT rolname FROM pg_roles WHERE rolname LIKE 'demo\_%'"
        )
    ]
    for role in roles:
        admin.execute(f"DROP OWNED BY {role} CASCADE")
    for role in roles:
        admin.execute(f"DROP ROLE {role}")
    admin.execute("DROP TABLE IF EXISTS account, secret, later CASCADE")


def reset(admin: psycopg.Connection) -> None:
    clean(admin)
    admin.execute(
        "CREATE TABLE account (id int, name text, api_key text);"
        "INSERT INTO account VALUES (1, 'Acme', 'key_123');"
        "CREATE TABLE secret (id int)"
    )


def make_login(admin: psycopg.Connection, role: str, options: str = "") -> None:
    admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}' {options}")


def scenario_users_are_roles(admin: psycopg.Connection, url: str) -> None:
    print("1. A user is a role with LOGIN; the old catalogs are live views")
    admin.execute("CREATE USER demo_user")
    admin.execute("CREATE GROUP demo_group")
    admin.execute("CREATE ROLE demo_role")
    flags = dict(
        admin.execute(
            r"SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname LIKE 'demo\_%'"
        ).fetchall()
    )
    check(
        flags == {"demo_user": True, "demo_group": False, "demo_role": False},
        f"rolcanlogin after CREATE USER / GROUP / ROLE: {flags}",
    )
    kinds = dict(
        admin.execute(
            "SELECT relname, relkind::text FROM pg_class WHERE relname IN"
            " ('pg_authid', 'pg_roles', 'pg_user', 'pg_shadow', 'pg_group')"
        ).fetchall()
    )
    check(
        kinds.pop("pg_authid") == "r" and set(kinds.values()) == {"v"},
        f"pg_authid is a table; {sorted(kinds)} are views",
    )
    in_user = "SELECT count(*) FROM pg_user WHERE usename = 'demo_user'"
    before = value(admin, in_user)
    admin.execute("ALTER ROLE demo_user NOLOGIN")
    after = value(admin, in_user)
    check(
        (before, after) == (1, 0),
        f"pg_user rows with LOGIN / NOLOGIN: {before}, {after}",
    )
    groups = value(
        admin,
        "SELECT count(*) FROM pg_group WHERE groname IN ('demo_group', 'demo_role')",
    )
    check(groups == 2, "pg_group lists every NOLOGIN role, even with no members")
    first = value(admin, "SELECT rolname FROM pg_roles WHERE oid = 10")
    check(
        first == value(admin, "SELECT session_user"), f"the role with OID 10 is {first}"
    )


def scenario_login_errors(admin: psycopg.Connection, url: str) -> None:
    print("2. What a failed login says")
    make_login(admin, "demo_ok")
    admin.execute(f"CREATE ROLE demo_nologin PASSWORD '{PASSWORD}'")
    admin.execute(f"CREATE ROLE demo_boss SUPERUSER NOLOGIN PASSWORD '{PASSWORD}'")
    make_login(admin, "demo_expired", "VALID UNTIL '2020-01-01'")
    failed = 'password authentication failed for user "{}"'.format
    refused = 'role "{}" is not permitted to log in'.format
    for label, role, password, wanted in (
        ("missing role", "demo_missing", PASSWORD, failed("demo_missing")),
        ("wrong password", "demo_ok", "wrong", failed("demo_ok")),
        ("expired password", "demo_expired", PASSWORD, failed("demo_expired")),
        ("NOLOGIN, right password", "demo_nologin", PASSWORD, refused("demo_nologin")),
        ("NOLOGIN, wrong password", "demo_nologin", "wrong", failed("demo_nologin")),
        ("SUPERUSER NOLOGIN", "demo_boss", PASSWORD, refused("demo_boss")),
    ):
        got = login_error(url, role, password)
        check(got == wanted, f"{label}: {got}")


def scenario_cluster_wide(admin: psycopg.Connection, url: str) -> None:
    print("3. Roles belong to the server, grants to one database")
    make_login(admin, "demo_reader")
    admin.execute("GRANT SELECT ON account TO demo_reader")
    admin.execute(f"CREATE DATABASE {OTHER_DB}")
    with connect(url, dbname=OTHER_DB) as other:
        other.execute("CREATE TABLE account (id int)")
    with login(url, "demo_reader") as conn:
        expect(conn, "SELECT id FROM account", "ok")
    with login(url, "demo_reader", dbname=OTHER_DB) as conn:
        print("  in the second database, with the same role:")
        expect(conn, "SELECT id FROM account", "permission denied for table account")


def scenario_who_creates_roles(admin: psycopg.Connection, url: str) -> None:
    print("4. Who can create and manage roles")
    make_login(admin, "demo_super", "SUPERUSER NOCREATEROLE")
    make_login(admin, "demo_plain")
    make_login(admin, "demo_creator", "CREATEROLE")
    with login(url, "demo_super") as conn:
        expect(conn, "CREATE ROLE demo_a", "ok")
    with login(url, "demo_plain") as conn:
        expect(conn, "CREATE ROLE demo_b", "permission denied to create role")
    with login(url, "demo_creator") as conn:
        expect(conn, "CREATE ROLE demo_c", "ok")
        expect(conn, "ALTER ROLE demo_c LOGIN", "ok")
        for option in ("SUPERUSER", "CREATEDB", "REPLICATION", "BYPASSRLS"):
            expect(
                conn, f"CREATE ROLE demo_d {option}", "permission denied to create role"
            )
        expect(conn, "ALTER ROLE demo_plain NOLOGIN", "permission denied to alter role")
        expect(
            conn,
            "GRANT SELECT ON account TO demo_c",
            "permission denied for table account",
        )


def scenario_membership(admin: psycopg.Connection, url: str) -> None:
    print("5. One role can be a member of several; privileges add up")
    admin.execute("CREATE ROLE demo_g1; CREATE ROLE demo_g2")
    make_login(admin, "demo_x")
    admin.execute("GRANT SELECT (id) ON account TO demo_g1")
    admin.execute("GRANT SELECT (name) ON account TO demo_g2")
    admin.execute("GRANT demo_g1, demo_g2 TO demo_x")
    with login(url, "demo_x") as conn:
        expect(conn, "SELECT id, name FROM account", "ok")
        expect(conn, "SELECT id FROM secret", "permission denied for table secret")
    expect(
        admin,
        "GRANT demo_x TO demo_g1",
        'role "demo_x" is a member of role "demo_g1"',
    )


def scenario_inheritance(admin: psycopg.Connection, url: str) -> None:
    print("6. INHERIT, SET ROLE, and what is never inherited")
    admin.execute("CREATE ROLE demo_top CREATEDB; CREATE ROLE demo_mid")
    admin.execute("ALTER ROLE demo_top SET work_mem = '7MB'")
    admin.execute("GRANT SELECT ON account TO demo_top; GRANT demo_top TO demo_mid")
    for role in ("demo_auto", "demo_manual", "demo_noset"):
        make_login(admin, role)
    admin.execute("GRANT demo_mid TO demo_auto")
    admin.execute("GRANT demo_mid TO demo_manual WITH INHERIT FALSE")
    admin.execute("GRANT demo_mid TO demo_noset WITH SET FALSE")
    read = "SELECT id FROM account"
    with login(url, "demo_auto") as conn:
        expect(conn, read, "ok")
        expect(
            conn, f"CREATE DATABASE {OTHER_DB}", "permission denied to create database"
        )
        setting = value(conn, "SHOW work_mem")
        conn.execute("SET ROLE demo_top")
        after = value(conn, "SHOW work_mem")
        check(
            "7MB" not in (setting, after),
            f"demo_top's work_mem = 7MB: member sees {setting}, after SET ROLE {after}",
        )
        expect(conn, f"CREATE DATABASE {OTHER_DB}", "ok")
        expect(conn, f"DROP DATABASE {OTHER_DB}", "ok")
    with login(url, "demo_manual") as conn:
        expect(conn, read, "permission denied for table account")
        expect(conn, "SET ROLE demo_top", "ok")
        expect(conn, read, "ok")
        names = conn.execute("SELECT session_user, current_user").fetchone()
        check(
            names == ("demo_manual", "demo_top"),
            f"session_user, current_user = {names}",
        )
    with login(url, "demo_noset") as conn:
        expect(conn, read, "ok")
        expect(conn, "SET ROLE demo_mid", 'permission denied to set role "demo_mid"')


def scenario_no_deny(admin: psycopg.Connection, url: str) -> None:
    print("7. REVOKE removes only the grant it names; there is no deny")
    admin.execute("CREATE ROLE demo_g; GRANT SELECT ON account TO demo_g")
    make_login(admin, "demo_member")
    make_login(admin, "demo_all")
    make_login(admin, "demo_nobody")
    admin.execute("GRANT demo_g TO demo_member; GRANT pg_read_all_data TO demo_all")
    admin.execute("REVOKE ALL ON account FROM demo_member, demo_all, demo_nobody")
    for role in ("demo_member", "demo_all"):
        with login(url, role) as conn:
            expect(conn, "SELECT id FROM account", "ok")
    with login(url, "demo_nobody") as conn:
        expect(conn, "SELECT id FROM account", "permission denied for table account")
        admin.execute("GRANT SELECT ON account TO PUBLIC")
        print("  after GRANT SELECT ON account TO PUBLIC:")
        expect(conn, "SELECT id FROM account", "ok")


def scenario_ownership(admin: psycopg.Connection, url: str) -> None:
    print("8. An owner keeps control whatever is revoked")
    make_login(admin, "demo_owner")
    make_login(admin, "demo_helper")
    admin.execute("ALTER TABLE account OWNER TO demo_owner")
    admin.execute("REVOKE ALL ON account FROM demo_owner")
    admin.execute("GRANT demo_owner TO demo_helper")
    with login(url, "demo_owner") as conn:
        expect(conn, "TRUNCATE account", "permission denied for table account")
        expect(conn, "GRANT ALL ON account TO demo_owner", "ok")
        expect(conn, "TRUNCATE account", "ok")
        expect(conn, "ALTER TABLE account ADD COLUMN extra int", "ok")
    with login(url, "demo_helper") as conn:
        expect(conn, "DROP TABLE account", "ok")


def scenario_column_grants(admin: psycopg.Connection, url: str) -> None:
    print("9. Column grants, and the table-grant trap")
    denied = "permission denied for table account"
    make_login(admin, "demo_cols")
    make_login(admin, "demo_table")
    admin.execute("GRANT SELECT (id) ON account TO demo_cols")
    admin.execute("GRANT SELECT (name) ON account TO demo_cols")
    admin.execute("GRANT SELECT ON account TO demo_table")
    admin.execute("REVOKE SELECT (api_key) ON account FROM demo_table")
    with login(url, "demo_cols") as conn, login(url, "demo_table") as whole:
        expect(conn, "SELECT id, name FROM account", "ok")
        expect(conn, "SELECT count(*) FROM account", "ok")
        expect(conn, "SELECT * FROM account", denied)
        expect(conn, "SELECT id FROM account WHERE api_key = 'key_123'", denied)
        print("  whole-table grant, then REVOKE SELECT (api_key):")
        expect(whole, "SELECT api_key FROM account", "ok")
        admin.execute("ALTER TABLE account ADD COLUMN token text")
        admin.execute("ALTER TABLE account RENAME COLUMN name TO title")
        print("  after adding column token and renaming name to title:")
        expect(conn, "SELECT token FROM account", denied)
        expect(whole, "SELECT token FROM account", "ok")
        expect(conn, "SELECT title FROM account", "ok")
        admin.execute("REVOKE SELECT ON account FROM demo_cols")
        print("  after a table-level REVOKE SELECT:")
        expect(conn, "SELECT id FROM account", denied)


def scenario_future_tables(admin: psycopg.Connection, url: str) -> None:
    print("10. ALL TABLES covers existing tables; default privileges cover later ones")
    make_login(admin, "demo_reader")
    with login(url, "demo_reader") as conn:
        admin.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO demo_reader")
        admin.execute("CREATE TABLE later (id int)")
        expect(conn, "SELECT id FROM secret", "ok")
        expect(conn, "SELECT id FROM later", "permission denied for table later")
        admin.execute("DROP TABLE later")
        admin.execute(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO demo_reader"
        )
        admin.execute("CREATE TABLE later (id int)")
        print("  after ALTER DEFAULT PRIVILEGES and recreating the table:")
        expect(conn, "SELECT id FROM later", "ok")


def scenario_read_only(admin: psycopg.Connection, url: str) -> None:
    print(
        "11. default_transaction_read_only is a default; missing grants are the limit"
    )
    make_login(admin, "demo_ro")
    admin.execute("ALTER ROLE demo_ro SET default_transaction_read_only = on")
    admin.execute("GRANT SELECT, INSERT ON account TO demo_ro")
    insert = "INSERT INTO account (id) VALUES (2)"
    with login(url, "demo_ro") as conn:
        expect(conn, insert, "cannot execute INSERT in a read-only transaction")
        expect(conn, "SET default_transaction_read_only = off", "ok")
        expect(conn, insert, "ok")
        admin.execute("REVOKE INSERT ON account FROM demo_ro")
        print("  after REVOKE INSERT:")
        expect(conn, insert, "permission denied for table account")
        expect(
            conn, "CREATE TABLE later (id int)", "permission denied for schema public"
        )


def scenario_nologin_superuser(admin: psycopg.Connection, url: str) -> None:
    print("12. A NOLOGIN superuser still works through its members")
    admin.execute("CREATE ROLE demo_boss SUPERUSER NOLOGIN")
    make_login(admin, "demo_dba")
    admin.execute("GRANT demo_boss TO demo_dba")
    with login(url, "demo_dba") as conn:
        expect(conn, "CREATE ROLE demo_new", "permission denied to create role")
        expect(conn, "SELECT id FROM secret", "permission denied for table secret")
        expect(conn, "SET ROLE demo_boss", "ok")
        expect(conn, "CREATE ROLE demo_new", "ok")
        expect(conn, "ALTER ROLE demo_boss LOGIN", "ok")
    bootstrap = value(admin, "SELECT quote_ident(session_user)")
    expect(
        admin, f"ALTER ROLE {bootstrap} NOSUPERUSER", "permission denied to alter role"
    )
    admin.execute("BEGIN")
    expect(admin, f"ALTER ROLE {bootstrap} NOLOGIN", "ok")
    admin.execute("ROLLBACK")
    check(
        value(admin, "SELECT rolcanlogin FROM pg_roles WHERE oid = 10"),
        "ALTER ROLE is transactional: ROLLBACK restored LOGIN",
    )


SCENARIOS: tuple[Callable[[psycopg.Connection, str], None], ...] = (
    scenario_users_are_roles,
    scenario_login_errors,
    scenario_cluster_wide,
    scenario_who_creates_roles,
    scenario_membership,
    scenario_inheritance,
    scenario_no_deny,
    scenario_ownership,
    scenario_column_grants,
    scenario_future_tables,
    scenario_read_only,
    scenario_nologin_superuser,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--postgres", required=True, help="URL of a disposable PostgreSQL server"
    )
    url = parser.parse_args().postgres
    with connect(url) as admin:
        print(value(admin, "SELECT version()"))
        print(f"psycopg {psycopg.__version__}\n")
        tables = value(
            admin, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
        )
        roles = value(
            admin,
            r"SELECT count(*) FROM pg_roles WHERE oid <> 10 AND rolname !~ '^pg_'",
        )
        if tables or roles or value(admin, "SELECT session_user::regrole::oid") != 10:
            sys.exit(
                "refusing to run: needs an empty server and its bootstrap superuser"
            )
        try:
            for scenario in SCENARIOS:
                reset(admin)
                scenario(admin, url)
                print()
        finally:
            clean(admin)
    print(f"{len(FAILED)} check(s) failed" if FAILED else "all checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
