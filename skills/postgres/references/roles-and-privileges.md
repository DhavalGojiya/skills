# Roles, Users, Logins and Privileges

What a role is, how it differs from a user, what a superuser skips, how membership and inheritance work, and how to grant and check access to tables and columns. It assumes no earlier PostgreSQL knowledge.

Verified by experiment on PostgreSQL 16.16 and 18.7 with identical results, using psycopg 3.3.10 and `psql`. Scenario numbers refer to `scripts/check_roles_and_privileges.py`, which connects as each role under test. Background: [Database Roles](https://www.postgresql.org/docs/18/user-manag.html), [Privileges](https://www.postgresql.org/docs/18/ddl-priv.html) and [`GRANT`](https://www.postgresql.org/docs/18/sql-grant.html).

______________________________________________________________________

## Table of Contents

01. [The Whole Picture](#1-the-whole-picture)
02. [A User Is a Role](#2-a-user-is-a-role)
03. [Listing Roles](#3-listing-roles)
04. [Logging In, and What the Errors Mean](#4-logging-in-and-what-the-errors-mean)
05. [Superuser](#5-superuser)
06. [Creating a Role](#6-creating-a-role)
07. [Membership: Roles Inside Roles](#7-membership-roles-inside-roles)
08. [Inheritance and SET ROLE](#8-inheritance-and-set-role)
09. [Granting Tables](#9-granting-tables)
10. [Granting Columns](#10-granting-columns)
11. [Ownership](#11-ownership)
12. [Recipe: a Read-Only Role](#12-recipe-a-read-only-role)
13. [Auditing What a Role Can Do](#13-auditing-what-a-role-can-do)
14. [Locked Out of the Only Superuser](#14-locked-out-of-the-only-superuser)
15. [Quick Reference](#15-quick-reference)

______________________________________________________________________

## 1. The Whole Picture

A **role** is a named identity that can hold permissions. Every connection acts as one role, and PostgreSQL checks every statement against it.

```
PostgreSQL server (also called a cluster or instance)
|
|-- roles: one list, shared by all databases
|     postgres     SUPERUSER, LOGIN
|     app_ro       LOGIN                 <- what people call a "user"
|     reporting    NOLOGIN               <- what people call a "group"
|
|-- database: shop
|     `-- schema: public
|           `-- table: account           <- GRANT SELECT ON account TO reporting
|
`-- database: billing
      `-- its own tables and its own grants
```

A query passes two gates:

```
client: user=app_ro password=...
   |
   v
GATE 1, once per connection: may this role log in?
   pg_hba.conf rule -> password or peer check -> LOGIN attribute
   |
   v
GATE 2, every statement: may this role do this?
   superuser?  -- yes --> allowed
   |  no
   v
   owner, or granted to the role itself, to a role it inherits, or to PUBLIC?
      yes --> allowed          no --> ERROR: permission denied
```

Two kinds of power are easy to confuse:

|            | Attribute                                      | Privilege                                          |
| ---------- | ---------------------------------------------- | -------------------------------------------------- |
| Examples   | `LOGIN`, `SUPERUSER`, `CREATEDB`, `CREATEROLE` | `SELECT`, `INSERT`, `USAGE`, `CONNECT`             |
| Belongs to | the role itself                                | a role **and** an object (table, schema, database) |
| Set with   | `CREATE ROLE`, `ALTER ROLE`                    | `GRANT`, `REVOKE`                                  |
| Scope      | the whole server                               | one database, for tables and schemas               |
| Inherited? | never                                          | yes, by default                                    |

Because roles are shared and table grants are not, a role that can read `account` in one database is denied on a table of the same name in another. (Scenario 3.)

______________________________________________________________________

## 2. A User Is a Role

There is one kind of object. A "user" is a role that has `LOGIN`; a "group" is a role used to hold members.

| Statement        | Same as               | `rolcanlogin` |
| ---------------- | --------------------- | ------------- |
| `CREATE ROLE x`  |                       | false         |
| `CREATE USER x`  | `CREATE ROLE x LOGIN` | true          |
| `CREATE GROUP x` | `CREATE ROLE x`       | false         |

Users and groups were separate objects until PostgreSQL 8.1 merged them, which is why the word "user" survives in `CREATE USER`, `psql -U`, the `user=` connection parameter and error messages. Each of them means a role.

All roles are rows of one table, `pg_authid`. The rest are views over it, computed on every read:

```
pg_authid (table: every role, with password hashes)
   |-- pg_roles    every role, password hidden           <- use this one
   |-- pg_shadow   roles with LOGIN, with password hashes
   |     `-- pg_user   the same, password hidden
   `-- pg_group    roles without LOGIN, and their members
```

A role created with `LOGIN` a second ago is in `pg_user`; run `ALTER ROLE x NOLOGIN` and it is gone from `pg_user` but still in `pg_roles`. `pg_group` lists every `NOLOGIN` role, even one with no members. (Scenario 1.)

The first role is the **bootstrap superuser**, created with the server by `initdb`. It always has OID 10 and is usually named `postgres`.

An application's own users are a different layer. In Django, for example, every site user, `is_superuser` or not, reaches the database through the single role in `DATABASES["default"]["USER"]`.

______________________________________________________________________

## 3. Listing Roles

In `psql`, `\du` lists roles. In any client:

```sql
SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolcanlogin
FROM pg_roles
ORDER BY rolcanlogin DESC, rolname;
```

| Column           | True means the role                              |
| ---------------- | ------------------------------------------------ |
| `rolsuper`       | skips every permission check                     |
| `rolcreaterole`  | can create roles, and manage the ones it created |
| `rolcreatedb`    | can create databases                             |
| `rolcanlogin`    | can connect                                      |
| `rolinherit`     | gets inheriting memberships by default           |
| `rolreplication` | can start streaming replication                  |
| `rolbypassrls`   | ignores row-level security policies              |

Roles named `pg_*` are built in and cannot log in. They are ready-made groups: `pg_read_all_data` can read every table, `pg_monitor` can read statistics.

Find the powerful roles, whatever they are called. Names mean nothing to PostgreSQL: a role named `admin` may be powerless, and one named `app_ro` may own tables.

```sql
SELECT rolname, rolsuper, rolcreaterole FROM pg_roles WHERE rolsuper OR rolcreaterole;
```

`rolsuper` needs no quotes and no `= true`: it is a boolean column, so it is a condition by itself. In SQL, a bare word or `"double quotes"` names a column, and `'single quotes'` make a text value. `WHERE 'rolsuper'` fails with `invalid input syntax for type boolean: "rolsuper"`.

______________________________________________________________________

## 4. Logging In, and What the Errors Mean

| Situation                                                        | Error                                         |
| ---------------------------------------------------------------- | --------------------------------------------- |
| Password login, role does not exist                              | `password authentication failed for user "x"` |
| Password login, wrong password                                   | `password authentication failed for user "x"` |
| Password login, `VALID UNTIL` has passed                         | `password authentication failed for user "x"` |
| Right password, role is `NOLOGIN`, superuser or not              | `role "x" is not permitted to log in`         |
| Peer login (local socket), OS user name differs from the role    | `Peer authentication failed for user "x"`     |
| Peer login with a matching name, or `trust`, role does not exist | `role "x" does not exist`                     |

The first three are identical on purpose, so a stranger cannot find out which roles exist. The server log has the real reason, for example `DETAIL:  Role "x" does not exist.` (Scenario 2; peer and trust checked by editing `pg_hba.conf`.)

Running plain `psql` with no `-U` tries the role named after your OS user, which explains `role "alice" does not exist` on a fresh install. Use `sudo -u postgres psql` there.

______________________________________________________________________

## 5. Superuser

A superuser skips every permission check, so its other attributes and its grants do not matter: a `SUPERUSER NOCREATEROLE` role still creates roles. (Scenario 4.)

`LOGIN` is the exception, because it is checked at gate 1. A `SUPERUSER NOLOGIN` role cannot connect. It is not useless: a member can switch into it, which is a deliberate pattern for admin access.

```
dba_power   SUPERUSER NOLOGIN      nobody connects as this
    |
    | member
    v
dba_login   LOGIN                  connects with ordinary rights,
                                   runs SET ROLE dba_power when needed
```

Superuser is an attribute, so members never get it automatically. `dba_login` was denied until it ran `SET ROLE`. (Scenario 12.)

Test permissions while connected as the role in question, never as a superuser: a missing grant cannot show up in a superuser session.

______________________________________________________________________

## 6. Creating a Role

`CREATE ROLE` is SQL, so any client can send it. What matters is the role you are connected as.

```bash
psql -U postgres -c "CREATE ROLE app_ro LOGIN"   # from a shell
createuser --login --pwprompt -U postgres app_ro # or the bundled helper
```

| Connected as           | Can it create roles?                                                                                                                                               |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Superuser              | Yes, any role                                                                                                                                                      |
| Role with `CREATEROLE` | Yes, but not with `SUPERUSER`, nor with `CREATEDB`, `REPLICATION` or `BYPASSRLS` unless it has them. It manages only roles it created or has `ADMIN` on (since 16) |
| Anyone else            | `permission denied to create role`                                                                                                                                 |

Creating a role and granting tables are separate rights. A `CREATEROLE` role that does not own `account` cannot grant it; that takes the table's owner, a member of the owner role, a holder of `WITH GRANT OPTION`, or a superuser. (Scenario 4.)

Set passwords with `\password app_ro` in `psql`. It hashes on the client, so the server log records only `ALTER USER ... PASSWORD 'SCRAM-SHA-256$...'`. `CREATE ROLE ... PASSWORD 'secret'` sends the plain text.

______________________________________________________________________

## 7. Membership: Roles Inside Roles

A role can be a member of any number of roles, and those can be members of others. `GRANT` does both jobs: with `ON` it gives a privilege, without `ON` it gives a membership.

```sql
CREATE ROLE read_people;
CREATE ROLE read_orders;
CREATE ROLE app LOGIN;

GRANT SELECT ON people TO read_people;
GRANT SELECT ON orders TO read_orders;
GRANT read_people, read_orders TO app;    -- app joins both
REVOKE read_orders FROM app;              -- app leaves one
```

```
read_people  (SELECT on people) --+
                                  +--> app   can read both tables,
read_orders  (SELECT on orders) --+          with no grant of its own
```

Privileges add up. Loops are refused: `role "app" is a member of role "read_people"`. (Scenario 5.)

______________________________________________________________________

## 8. Inheritance and SET ROLE

Since PostgreSQL 16, each membership carries three switches:

| Option    | Default                                  | Meaning                                          |
| --------- | ---------------------------------------- | ------------------------------------------------ |
| `INHERIT` | the member's `rolinherit`, normally true | use the role's privileges without doing anything |
| `SET`     | true                                     | may run `SET ROLE` to become the role            |
| `ADMIN`   | false                                    | may add and remove the role's members            |

```sql
GRANT grp TO a;                        -- privileges flow to a automatically
GRANT grp TO b WITH INHERIT FALSE;     -- b must run SET ROLE grp first
GRANT grp TO c WITH SET FALSE;         -- c uses the privileges, can never become grp
```

Measured with `top` (holds `SELECT` on a table, and `CREATEDB`), `mid` as a member of `top`, and each login a member of `mid`:

|                               | default | `INHERIT FALSE`   | `SET FALSE`                     |
| ----------------------------- | ------- | ----------------- | ------------------------------- |
| `SELECT` as itself            | works   | permission denied | works                           |
| `SET ROLE`                    | works   | works             | `permission denied to set role` |
| `SELECT` after `SET ROLE top` | works   | works             | not possible                    |

What reaches a member:

| Thing on the role                         | By inheritance | After `SET ROLE` |
| ----------------------------------------- | -------------- | ---------------- |
| Table, schema and database privileges     | yes            | yes              |
| Owner's rights on the role's objects      | yes            | yes              |
| Attributes (`SUPERUSER`, `CREATEDB`, ...) | **no**         | yes              |
| Settings from `ALTER ROLE ... SET`        | **no**         | **no**           |

Settings are applied only when a session logs in, and only those of the login role, so put them on the login role itself. After `SET ROLE`, `current_user` changes and `session_user` stays the login; `RESET ROLE` goes back. (Scenario 6.)

`SET ROLE` is checked against `session_user`, so a superuser session can switch into any role. Testing membership rules that way proves nothing; log in as the member.

______________________________________________________________________

## 9. Granting Tables

A new role can read no ordinary table until it is granted one (or `PUBLIC` was).

```sql
GRANT USAGE ON SCHEMA public TO app_ro;
GRANT SELECT ON people, orders TO app_ro;
```

- **`GRANT` only adds.** Running a second `GRANT` never removes the first, and repeating one is harmless. Re-running a grant script after deleting a table from its list leaves the old access in place.
- **`REVOKE` removes only the grant it names.** There is no "deny". If access comes from a group, from `pg_read_all_data` or from `PUBLIC` (every role), revoking it from the member changes nothing and raises no error. (Scenario 7.)
- **`GRANT ... ON ALL TABLES IN SCHEMA`** covers the tables that exist at that moment. Later tables need `ALTER DEFAULT PRIVILEGES`, which applies only to tables created by the role that ran it, or the one named with `FOR ROLE`. (Scenario 10.)

To make a role's access match a list exactly, revoke everything and grant again in one transaction. The table-level `REVOKE` clears column grants too:

```sql
BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM app_ro;
GRANT SELECT ON people, orders TO app_ro;
COMMIT;
```

______________________________________________________________________

## 10. Granting Columns

To hide some columns, grant the others:

```sql
CREATE TABLE account (id int, name text, api_key text);
GRANT SELECT (id, name) ON account TO app_ro;
```

| Query as `app_ro`                                  | Result                                |
| -------------------------------------------------- | ------------------------------------- |
| `SELECT id, name FROM account`                     | works                                 |
| `SELECT count(*) FROM account`                     | works                                 |
| `SELECT * FROM account`                            | `permission denied for table account` |
| `SELECT id FROM account WHERE api_key = 'key_123'` | `permission denied for table account` |

### A column REVOKE does nothing against a table grant

- Symptom: `GRANT SELECT ON account`, then `REVOKE SELECT (api_key) ON account`, and `api_key` is still readable. No error or warning.
- Cause: table and column grants are stored separately and add up. The table grant covers every column, and there was no column grant to remove.
- Fix: `REVOKE SELECT ON account FROM app_ro;`, then `GRANT SELECT (id, name) ON account TO app_ro;`
- Verify: `SELECT has_column_privilege('app_ro', 'account', 'api_key', 'SELECT');` returns `f`.

Columns added later behave differently too:

| Grant                                | Column added afterwards | Column renamed   |
| ------------------------------------ | ----------------------- | ---------------- |
| `GRANT SELECT ON account`            | readable at once        | still readable   |
| `GRANT SELECT (id, name) ON account` | denied until granted    | grant follows it |

So a whole-table grant exposes whatever a future migration adds. (Scenario 9.)

An ORM usually names every column of a model, so it fails against a table with column grants. A view avoids that, and `SELECT *` works on it. The reader needs no grant on the table, because by default a view reads its tables with its owner's rights:

```sql
CREATE VIEW account_public AS SELECT id, name FROM account;
GRANT SELECT ON account_public TO app_ro;
```

______________________________________________________________________

## 11. Ownership

Whoever creates a table owns it. Only an owner, a member of the owner role or a superuser can `ALTER` or `DROP` it, and those rights cannot be revoked.

`REVOKE ALL ON account FROM the_owner` does take away the owner's own `SELECT`, `INSERT` and `TRUNCATE`, but the owner can grant them straight back. An inheriting member of the owner role could drop the table. (Scenario 8.)

A role is therefore read-only only if it owns nothing. Move its tables to another role first, after checking which jobs write to them through it:

```sql
ALTER TABLE account OWNER TO app_owner;
```

______________________________________________________________________

## 12. Recipe: a Read-Only Role

Run it as a superuser, or as a role that has `CREATEROLE` and owns the tables, while connected to the database that holds them.

```sql
BEGIN;
CREATE ROLE app_ro LOGIN;                                -- every other attribute is off by default
ALTER ROLE app_ro SET default_transaction_read_only = on;
GRANT USAGE ON SCHEMA public TO app_ro;
GRANT SELECT ON people, orders TO app_ro;                -- an allowlist, never ALL TABLES
COMMIT;
```

Then set the password with `\password app_ro`.

- **The missing grants are the protection.** `default_transaction_read_only` is a default that the session can switch off: after `SET default_transaction_read_only = off`, a role with an `INSERT` grant wrote rows. With no grant, the same `INSERT` got `permission denied`. (Scenario 11.)
- **Check `CREATE` on schema `public`.** New databases no longer give it to everyone (since 15), but a database upgraded from an older version keeps the old grant: `SELECT has_schema_privilege('app_ro', 'public', 'CREATE');`. `REVOKE CREATE ON SCHEMA public FROM PUBLIC` removes it for every role, so find out who relies on it first.
- **Prove it from outside.** Connect as `app_ro` and confirm that a table off the list, an `INSERT` and a `CREATE TABLE` all fail with `permission denied`.

`DROP ROLE` fails with `role "app_ro" cannot be dropped because some objects depend on it` while grants remain. Run `REASSIGN OWNED BY app_ro TO app_owner;` and then `DROP OWNED BY app_ro;` in each database first. `DROP OWNED` alone also **drops** the tables the role owns.

______________________________________________________________________

## 13. Auditing What a Role Can Do

Ask PostgreSQL for the effective result. The `has_*_privilege` functions count direct grants, inherited roles and `PUBLIC` together.

Tables the role can read or write. `some_column` without `whole_table` means column grants:

```sql
SELECT c.oid::regclass AS table,
       has_table_privilege('app_ro', c.oid, 'SELECT') AS whole_table,
       has_any_column_privilege('app_ro', c.oid, 'SELECT') AS some_column,
       has_table_privilege('app_ro', c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') AS can_write
FROM pg_class c
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND c.relnamespace = 'public'::regnamespace
ORDER BY 1;
```

Columns of one table:

```sql
SELECT attname, has_column_privilege('app_ro', attrelid, attnum, 'SELECT') AS can_read
FROM pg_attribute
WHERE attrelid = 'account'::regclass AND attnum > 0 AND NOT attisdropped
ORDER BY attnum;
```

Every role it belongs to, directly or not, and whether the privileges arrive automatically:

```sql
WITH RECURSIVE up AS (
  SELECT roleid, inherit_option FROM pg_auth_members WHERE member = 'app_ro'::regrole
  UNION
  SELECT m.roleid, up.inherit_option AND m.inherit_option
  FROM pg_auth_members m JOIN up ON m.member = up.roleid
)
SELECT roleid::regrole AS role, inherit_option AS automatic FROM up;
```

Who was granted what on one table, to find where access comes from:

```sql
SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS grantee,
       a.privilege_type
FROM pg_class c, aclexplode(c.relacl) a
WHERE c.oid = 'account'::regclass;
```

Tables, views, indexes and sequences it owns in this database:

```sql
SELECT oid::regclass, relkind FROM pg_class WHERE relowner = 'app_ro'::regrole;
```

______________________________________________________________________

## 14. Locked Out of the Only Superuser

PostgreSQL refuses `ALTER ROLE postgres NOSUPERUSER` on the bootstrap superuser (`permission denied to alter role`), but accepts `NOLOGIN`. (Scenario 12.) If no other superuser can log in and no login is a member of one, no normal connection can undo it.

Single-user mode skips the login check. Stop the server, then as the OS user that owns the data directory:

```bash
echo 'ALTER ROLE postgres LOGIN' | postgres --single -D "$PGDATA" postgres
```

Start the server again and the role can log in. On a managed service with no shell access, use the provider's own admin-recovery procedure.

To avoid it, make such changes inside `BEGIN`: `ALTER ROLE` is transactional, and `ROLLBACK` restores the old attributes. After committing, keep the session open until a second connection has logged in.

______________________________________________________________________

## 15. Quick Reference

| Question                                               | Answer                                                           |
| ------------------------------------------------------ | ---------------------------------------------------------------- |
| Is a user different from a role?                       | No, a user is a role with `LOGIN`                                |
| Are roles per database?                                | No, per server; table and schema grants are per database         |
| Does a role's name give it any power?                  | No, only attributes, grants, memberships and ownership do        |
| Can a superuser without `CREATEROLE` create roles?     | Yes                                                              |
| Can a superuser without `LOGIN` connect?               | No, but a member can `SET ROLE` to it                            |
| Can a role belong to several roles?                    | Yes, any number, and privileges add up                           |
| Are `SUPERUSER` or `CREATEDB` inherited?               | No, only through `SET ROLE`                                      |
| Are `ALTER ROLE ... SET` settings inherited?           | No, and `SET ROLE` does not apply them either                    |
| Does a new `GRANT` replace the old one?                | No, it adds                                                      |
| Can I grant a table and then revoke three columns?     | No effect; grant only the allowed columns                        |
| Is a column added later readable?                      | With a table grant yes, with column grants no                    |
| Does `ALL TABLES` include tables created later?        | No                                                               |
| Does `default_transaction_read_only = on` stop writes? | Only until the session turns it off; withhold the grants instead |
| Can I make a table's owner read-only with `REVOKE`?    | No, change the owner                                             |

To reproduce the measurements on a disposable server:

```bash
uv run scripts/check_roles_and_privileges.py --postgres postgresql://postgres:test@127.0.0.1:55433/postgres
```
