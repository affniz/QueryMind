"""Per-user database roles that sandbox LLM-generated queries.

Tenant isolation is enforced by Postgres, not by SQL inspection:

* The read-only *login* role (the user in READONLY_DATABASE_URL) holds no table
  privileges at all and does not inherit any.
* Every app user who owns datasets gets a NOLOGIN *reader* role,
  ``qm_reader_<database oid>_u<user id>``, with SELECT on exactly that user's
  dataset tables. The database OID keeps roles distinct when several QueryMind
  databases share one Postgres cluster (roles are cluster-wide).
* Each LLM query runs in a READ ONLY transaction that first switches to the
  caller's reader role and sets a statement timeout, all transaction-local, so
  nothing leaks to the next user of a pooled connection.

So even a query that slips past app/sql_guard.py can only read the caller's own
tables, cannot write, and cannot run for longer than QUERY_TIMEOUT_MS.
"""
import logging
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.config import settings

logger = logging.getLogger(__name__)

READER_ROLE_PREFIX = "qm_reader_"


class QuerySandboxError(RuntimeError):
    """The per-user sandbox could not be entered (role missing or misconfigured)."""


def readonly_login_role() -> Optional[str]:
    return make_url(settings.READONLY_DATABASE_URL).username


def owner_role() -> Optional[str]:
    return make_url(settings.DATABASE_URL).username


def _quote(conn: Connection, identifier: str) -> str:
    return conn.dialect.identifier_preparer.quote_identifier(identifier)


def _role_exists(conn: Connection, role: str) -> bool:
    return conn.execute(
        text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}
    ).first() is not None


def _database_oid(conn: Connection) -> int:
    return conn.execute(
        text("SELECT oid FROM pg_database WHERE datname = current_database()")
    ).scalar_one()


def reader_role_name(conn: Connection, user_id: int) -> str:
    return f"{READER_ROLE_PREFIX}{_database_oid(conn)}_u{int(user_id)}"


def ensure_reader_role(conn: Connection, user_id: int, login_role: Optional[str] = None) -> str:
    """Create the user's reader role if needed and let the login role SET ROLE to it.

    Must run on the owner (read-write) connection.
    """
    role = reader_role_name(conn, user_id)
    q_role = _quote(conn, role)
    conn.execute(text(f"""
        DO $$
        BEGIN
          CREATE ROLE {q_role} NOLOGIN;
        EXCEPTION WHEN duplicate_object OR unique_violation THEN
          NULL;
        END
        $$;
    """))
    conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {q_role}"))

    login = login_role or readonly_login_role()
    if login and _role_exists(conn, login):
        # Postgres 16+ lets a single membership be non-inheriting; older versions
        # rely on the login role itself being NOINHERIT (see lock_down_login_role).
        version = int(conn.execute(text("SHOW server_version_num")).scalar_one())
        options = " WITH INHERIT FALSE" if version >= 160000 else ""
        conn.execute(text(f"GRANT {q_role} TO {_quote(conn, login)}{options}"))
    else:
        logger.warning(
            "Read-only login role %r does not exist yet; %s was created without a "
            "membership grant. Run `python -m app.setup_readonly` once it exists.",
            login, role,
        )
    return role


def grant_dataset_table(
    conn: Connection, table_name: str, user_id: int, login_role: Optional[str] = None
) -> None:
    """Give the owning user's reader role SELECT on one dataset table."""
    role = ensure_reader_role(conn, user_id, login_role)
    conn.execute(text(f"GRANT SELECT ON TABLE {_quote(conn, table_name)} TO {_quote(conn, role)}"))


def lock_down_login_role(conn: Connection, login_role: Optional[str], owner: Optional[str]) -> None:
    """Strip every table privilege from the read-only login role."""
    if not login_role or login_role == owner:
        logger.warning(
            "READONLY_DATABASE_URL uses the same role as DATABASE_URL (%r). LLM queries "
            "are still confined to per-user reader roles, but set a separate read-only "
            "role for defence in depth.", owner,
        )
        return
    if not _role_exists(conn, login_role):
        logger.warning("Read-only login role %r does not exist; skipping lock-down.", login_role)
        return

    q_login = _quote(conn, login_role)
    db_name = conn.execute(text("SELECT current_database()")).scalar_one()
    conn.execute(text(f"ALTER ROLE {q_login} NOINHERIT"))
    conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {q_login}"))
    conn.execute(text(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {q_login}"))
    conn.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {q_login}"))
    conn.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM {q_login}"))
    conn.execute(text(f"GRANT CONNECT ON DATABASE {_quote(conn, db_name)} TO {q_login}"))
    conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {q_login}"))


def provision_readonly_access(
    conn: Connection, login_role: Optional[str] = None, owner: Optional[str] = None
) -> None:
    """Idempotently bring the database to the sandboxed state.

    Safe to run on every startup and from migrations.
    """
    login = login_role or readonly_login_role()
    owner = owner or owner_role()
    lock_down_login_role(conn, login, owner)

    rows = conn.execute(text(
        "SELECT user_id, table_name FROM datasets "
        "WHERE table_name <> '' AND to_regclass(quote_ident(table_name)) IS NOT NULL"
    )).all()
    for user_id, table_name in rows:
        grant_dataset_table(conn, table_name, user_id, login)


def run_readonly_query(
    session: Session, user_id: int, sql: str, params: Optional[dict[str, Any]] = None
) -> list[dict[str, Any]]:
    """Run `sql` as the user's reader role in a read-only, time-limited transaction.

    Raises QuerySandboxError if the sandbox cannot be entered; database errors
    from the query itself (including statement timeouts) propagate unchanged.
    """
    session.rollback()  # always start from a fresh transaction
    try:
        session.execute(text("SET TRANSACTION READ ONLY"))
        session.execute(
            text(
                "SELECT set_config('role', :prefix || oid || '_u' || :uid, true), "
                "set_config('statement_timeout', :timeout_ms, true) "
                "FROM pg_database WHERE datname = current_database()"
            ),
            {
                "prefix": READER_ROLE_PREFIX,
                "uid": str(int(user_id)),
                "timeout_ms": str(int(settings.QUERY_TIMEOUT_MS)),
            },
        )
    except DBAPIError as e:
        session.rollback()
        raise QuerySandboxError(
            f"Could not switch to the reader role for user {user_id}: {e.orig}"
        ) from e

    try:
        return [dict(row) for row in session.execute(text(sql), params or {}).mappings().all()]
    finally:
        session.rollback()
