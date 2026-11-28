"""Database-level isolation, timeouts, cache authorisation and login throttling.

Several tests switch the SQL guard off on purpose: the per-user database roles
must contain a malicious query on their own.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db_roles import run_readonly_query
from tests.conftest import READONLY_USER, _sqlalchemy_url
from tests.utils import upload_csv_helper

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_TABLES = ["users", "datasets", "relationships", "folders", "chat_sessions", "chat_messages"]


def _llm_returns(sql: str):
    mock = MagicMock()
    mock.choices[0].message.content = sql
    return mock


def _ask_with_guard_disabled(client, headers, dataset_id, sql):
    with patch("app.routers.ask.validate_sql", lambda candidate, allowed: candidate), \
         patch("app.routers.ask.client") as llm:
        llm.chat.completions.create.return_value = _llm_returns(sql)
        # Unique question per SQL so answers cached by earlier calls are never reused.
        return client.post(f"/datasets/{dataset_id}/ask", json={"question": f"q: {sql}"}, headers=headers)


def _user_id(db_engine, email):
    with db_engine.connect() as conn:
        return conn.execute(text("SELECT id FROM users WHERE email = :e"), {"e": email}).scalar_one()


def test_readonly_login_role_has_no_table_privileges(client, auth_headers, db_engine):
    data = upload_csv_helper(client, auth_headers, b"a,b\n1,2", "priv.csv")
    with db_engine.connect() as conn:
        for table in APP_TABLES + [data["table_name"]]:
            can_read = conn.execute(
                text("SELECT has_table_privilege(:role, :t, 'SELECT')"), {"role": READONLY_USER, "t": table}
            ).scalar()
            assert can_read is False, f"{READONLY_USER} can read {table}"


def test_cross_tenant_read_blocked_by_database(client, auth_headers, second_auth_headers):
    other = upload_csv_helper(client, second_auth_headers, b"name,salary\nCEO,999999", "salaries.csv")
    mine = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10", "sales.csv")

    # Control: with the guard off, reading your own table still works...
    own = _ask_with_guard_disabled(client, auth_headers, mine["id"], f"SELECT region FROM {mine['table_name']}")
    assert own.status_code == 200 and '"region": "East"' in own.text

    # ...but the database refuses another user's table.
    res = _ask_with_guard_disabled(client, auth_headers, mine["id"], f"SELECT * FROM {other['table_name']}")
    assert res.status_code == 400
    assert "999999" not in res.text


@pytest.mark.parametrize("sql", [
    "SELECT email, hashed_password FROM users",
    "SELECT content FROM chat_messages",
    "SELECT query_to_xml('select email, hashed_password from users', true, false, '')::text AS dump",
])
def test_system_tables_blocked_by_database(client, auth_headers, sql):
    mine = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10", "sales2.csv")
    res = _ask_with_guard_disabled(client, auth_headers, mine["id"], sql)
    assert res.status_code == 400
    assert "$2b$" not in res.text and "test@example.com" not in res.text


def test_long_running_query_is_cancelled(client, auth_headers):
    mine = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10", "slow.csv")
    with patch.object(settings, "QUERY_TIMEOUT_MS", 300):
        started = time.monotonic()
        res = _ask_with_guard_disabled(client, auth_headers, mine["id"], "SELECT pg_sleep(5) AS s")
        elapsed = time.monotonic() - started
    assert res.status_code == 400
    assert "cancelled" in res.json()["detail"]
    assert elapsed < 4  # cancelled after the first attempt, not retried


def test_sandbox_is_read_only_and_does_not_leak_role(client, auth_headers, readonly_engine, db_engine):
    mine = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10", "ro.csv")
    user_id = _user_id(db_engine, "test@example.com")
    session = sessionmaker(bind=readonly_engine)()
    try:
        rows = run_readonly_query(session, user_id, f"SELECT current_user AS who, count(*) AS n FROM {mine['table_name']}")
        assert rows[0]["who"].startswith("qm_reader_") and rows[0]["n"] == 1

        with pytest.raises(DBAPIError, match="read-only transaction"):
            run_readonly_query(session, user_id, "CREATE TEMP TABLE scratch AS SELECT 1 AS x")

        # The role switch is transaction-local: the pooled connection is clean afterwards.
        assert session.execute(text("SELECT current_user")).scalar() == READONLY_USER
    finally:
        session.close()


def test_preview_runs_in_sandbox(client, auth_headers):
    mine = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10\nWest,20", "preview.csv")
    res = client.get(f"/datasets/{mine['id']}/preview?limit=5", headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["rows"] == [{"region": "East", "amount": 10}, {"region": "West", "amount": 20}]


def test_deleted_dataset_is_not_served_from_cache(client, auth_headers, fake_redis, db_engine):
    mine = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10", "cached.csv")
    user_id = _user_id(db_engine, "test@example.com")
    key = f"query:{user_id}:{mine['id']}:what is cached?:{'0' * 8}"
    fake_redis.set(key, json.dumps({"sql_query": "x", "answer": "secret", "row_count": 1, "results": [{"a": 1}]}))
    fake_redis.set(f"folder_query:{user_id}:1:q:{'0' * 8}", "{}")

    assert client.delete(f"/datasets/{mine['id']}", headers=auth_headers).status_code == 200
    assert fake_redis.scan_iter(f"query:{user_id}:{mine['id']}:*") == []
    assert fake_redis.scan_iter(f"folder_query:{user_id}:*") == []

    res = client.post(f"/datasets/{mine['id']}/ask", json={"question": "what is cached?"}, headers=auth_headers)
    assert res.status_code == 404


def test_failed_logins_are_throttled(client):
    client.post("/auth/register", json={"email": "victim@example.com", "password": "right-password"})
    with patch.object(settings, "LOGIN_RATE_LIMIT_ATTEMPTS", 3):
        for _ in range(3):
            bad = client.post("/auth/login", data={"username": "victim@example.com", "password": "wrong"})
            assert bad.status_code == 401
        blocked = client.post("/auth/login", data={"username": "victim@example.com", "password": "right-password"})
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_successful_login_resets_failure_count(client):
    client.post("/auth/register", json={"email": "forgetful@example.com", "password": "right-password"})
    with patch.object(settings, "LOGIN_RATE_LIMIT_ATTEMPTS", 3):
        for _ in range(2):
            client.post("/auth/login", data={"username": "forgetful@example.com", "password": "wrong"})
        assert client.post("/auth/login", data={"username": "forgetful@example.com", "password": "right-password"}).status_code == 200
        for _ in range(2):
            client.post("/auth/login", data={"username": "forgetful@example.com", "password": "wrong"})
        assert client.post("/auth/login", data={"username": "forgetful@example.com", "password": "right-password"}).status_code == 200


def test_slow_query_and_llm_stream_do_not_block_event_loop():
    """While a query or the LLM stream blocks, other requests must keep being served."""
    from app.routers import ask as ask_module
    from app.schemas import AskRequest

    def slow_query(*_args, **_kwargs):
        time.sleep(0.5)
        return [{"a": 1}]

    def slow_chunks():
        for _ in range(5):
            time.sleep(0.1)
            yield "chunk"

    async def generate_sql(*_args, **_kwargs):
        return "SELECT a FROM t1"

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        task = asyncio.create_task(ticker())
        with patch.object(ask_module, "run_readonly_query", slow_query), \
             patch.object(ask_module, "_generate_sql", generate_sql):
            await ask_module._generate_and_run_sql(
                schema_prompt="", request=AskRequest(question="q"), allowed_tables={"t1"},
                readonly_db=None, user_id=1, irrelevant_detail="",
            )
        after_query = ticks
        chunks = [c async for c in ask_module._iterate_in_thread(slow_chunks())]
        task.cancel()
        return after_query, ticks, chunks

    after_query, total, chunks = asyncio.run(scenario())
    assert chunks == ["chunk"] * 5
    assert after_query >= 20, f"event loop stalled during the query ({after_query} ticks)"
    assert total - after_query >= 20, f"event loop stalled during streaming ({total - after_query} ticks)"


def test_migrations_and_startup_lock_down_readonly_role(postgres):
    """Run the real Alembic chain and setup script on a fresh database.

    The older migrations grant the read-only role broad SELECT; the final state
    must not let it read anything directly.
    """
    owner_url = _sqlalchemy_url(postgres)
    admin = create_engine(owner_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS migration_check"))
        conn.execute(text("CREATE DATABASE migration_check"))
    admin.dispose()

    db_url = owner_url.rsplit("/", 1)[0] + "/migration_check"
    ro_role = "migration_check_ro"
    env = {
        **os.environ,
        "DATABASE_URL": db_url,
        "READONLY_DATABASE_URL": db_url.replace("test:test@", f"{ro_role}:ro-pw@"),
    }
    for key, value in {"GROQ_API_KEY": "test", "GROQ_MODEL": "test", "SECRET_KEY": "test",
                       "ALGORITHM": "HS256", "ACCESS_TOKEN_EXPIRE_MINUTES": "60"}.items():
        env.setdefault(key, value)

    for cmd in (["-m", "alembic", "upgrade", "head"], ["-m", "app.setup_readonly"]):
        result = subprocess.run([sys.executable, *cmd], cwd=PROJECT_ROOT, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    engine = create_engine(db_url)
    with engine.connect() as conn:
        for table in APP_TABLES + ["alembic_version"]:
            assert conn.execute(
                text("SELECT has_table_privilege(:r, :t, 'SELECT')"), {"r": ro_role, "t": table}
            ).scalar() is False, f"{ro_role} can read {table}"
        assert conn.execute(text("SELECT rolinherit FROM pg_roles WHERE rolname = :r"), {"r": ro_role}).scalar() is False
    engine.dispose()
