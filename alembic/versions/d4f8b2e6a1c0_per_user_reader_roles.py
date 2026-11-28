"""per_user_reader_roles

Revision ID: d4f8b2e6a1c0
Revises: c7d2e4f1a9b3
Create Date: 2026-11-28 18:00:00.000000

Moves tenant isolation into Postgres. Earlier setups gave the read-only login
role SELECT on every table in the schema (users, chat_messages and every
user's dataset tables), so the SQL guard was the only thing keeping users
apart. This revision:

* strips all table privileges and default privileges from the read-only login
  role and makes it NOINHERIT;
* creates a NOLOGIN reader role per dataset owner with SELECT on only that
  user's dataset tables, and lets the login role SET ROLE to it.

See app/db_roles.py. The same provisioning runs at container start through
app/setup_readonly.py, so this is idempotent.
"""
from typing import Sequence, Union

from alembic import op

from app.db_roles import provision_readonly_access

revision: str = "d4f8b2e6a1c0"
down_revision: Union[str, Sequence[str], None] = "c7d2e4f1a9b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    provision_readonly_access(op.get_bind())


def downgrade() -> None:
    # Deliberately a no-op: downgrading would mean re-granting the read-only
    # role access to every tenant's data and the users table.
    pass
