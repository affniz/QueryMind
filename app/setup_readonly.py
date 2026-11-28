"""
Idempotent startup step for the read-only query sandbox.
Runs at container start, after `alembic upgrade head` and before the API starts.

1. Creates (or refreshes the password of) the read-only login role named in
   READONLY_DATABASE_URL. The password comes from that URL, so it always
   matches what the app connects with; READONLY_DB_PASSWORD is only a fallback.
2. Strips the login role of every table privilege and provisions per-user
   reader roles (see app/db_roles.py).
"""
import os

import psycopg
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.config import settings
from app.db_roles import provision_readonly_access


def _log(message: str) -> None:
    print(f"[setup_readonly] {message}")


def setup_readonly_user() -> None:
    owner_url = make_url(settings.DATABASE_URL)
    readonly_url = make_url(settings.READONLY_DATABASE_URL)
    login = readonly_url.username
    owner = owner_url.username

    env_user = os.environ.get("READONLY_DB_USER")
    if env_user and env_user != login:
        _log(f"READONLY_DB_USER={env_user!r} differs from the user in READONLY_DATABASE_URL "
             f"({login!r}); using {login!r}.")

    if not login or login == owner:
        _log("WARNING: READONLY_DATABASE_URL is not set to a separate role, so LLM queries "
             "connect as the owner role. They are still confined to per-user reader roles, "
             "but configure a dedicated read-only role for defence in depth.")
    else:
        password = readonly_url.password or os.environ.get("READONLY_DB_PASSWORD")
        owner_conninfo = owner_url.set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(owner_conninfo, autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (login,)).fetchone()
            if password:
                verb = "ALTER" if exists else "CREATE"
                conn.execute(sql.SQL(verb + " ROLE {} WITH LOGIN PASSWORD {}").format(
                    sql.Identifier(login), sql.Literal(password)))
                _log(f"{'Updated' if exists else 'Created'} read-only role {login!r}.")
            elif not exists:
                _log(f"Read-only role {login!r} does not exist and no password is configured; "
                     "LLM queries will fail until it is created.")

    engine = create_engine(settings.DATABASE_URL)
    try:
        with engine.begin() as conn:
            provision_readonly_access(conn, login_role=login, owner=owner)
    finally:
        engine.dispose()
    _log("Per-user reader roles provisioned.")


if __name__ == "__main__":
    setup_readonly_user()
