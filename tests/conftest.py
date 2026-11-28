import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from testcontainers.postgres import PostgresContainer
from app.main import app
from app.config import settings
from app.database import Base, get_db, get_readonly_db
from app.db_roles import provision_readonly_access
from tests.utils import FakeRedis

READONLY_USER = "readonly_user"
READONLY_PASSWORD = "readonly_password"


def _sqlalchemy_url(postgres) -> str:
    return postgres.get_connection_url().replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)


def _readonly_url(postgres) -> str:
    return _sqlalchemy_url(postgres).replace("test:test@", f"{READONLY_USER}:{READONLY_PASSWORD}@")


@pytest.fixture(scope="session")
def postgres():
    with PostgresContainer("postgres:16") as pg:
        yield pg


@pytest.fixture(scope="session")
def db_engine(postgres):
    url = _sqlalchemy_url(postgres)
    engine = create_engine(url)
    Base.metadata.create_all(bind=engine)

    # Role provisioning reads the role names from settings, so point them at the
    # test database for the whole session.
    original_urls = (settings.DATABASE_URL, settings.READONLY_DATABASE_URL)
    settings.DATABASE_URL = url
    settings.READONLY_DATABASE_URL = _readonly_url(postgres)

    # Same setup as production: a login role with no table privileges of its own,
    # plus per-user reader roles (see app/db_roles.py).
    with engine.begin() as conn:
        conn.execute(text(f"""
            DO $$
            BEGIN
              IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '{READONLY_USER}') THEN
                CREATE ROLE {READONLY_USER} WITH LOGIN PASSWORD '{READONLY_PASSWORD}';
              END IF;
            END
            $$;
        """))
        provision_readonly_access(conn)

    yield engine
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
    settings.DATABASE_URL, settings.READONLY_DATABASE_URL = original_urls


@pytest.fixture(scope="session")
def readonly_engine(postgres):
    engine = create_engine(_readonly_url(postgres))
    yield engine
    engine.dispose()


@pytest.fixture
def fake_redis():
    """A fresh in-memory Redis per test, so caching and rate limiting are deterministic
    and the suite never touches a real Redis server."""
    fake = FakeRedis()
    with patch("app.cache.cache", fake), \
         patch("app.routers.ask.cache", fake), \
         patch("app.rate_limiter.cache", fake):
        yield fake


@pytest.fixture
def client(db_engine, readonly_engine, fake_redis):
    TestingSession = sessionmaker(bind=db_engine, autocommit=False, autoflush=False)
    ReadOnlyTestingSession = sessionmaker(bind=readonly_engine, autocommit=False, autoflush=False)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    def override_get_readonly_db():
        db = ReadOnlyTestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_readonly_db] = override_get_readonly_db
    with patch("app.routers.datasets.engine", db_engine):
        with TestClient(app) as test_client:
            yield test_client
    app.dependency_overrides.clear()


def _login(client, email: str, password: str) -> dict:
    client.post("/auth/register", json={"email": email, "password": password})
    response = client.post("/auth/login", data={"username": email, "password": password})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def auth_headers(client):
    return _login(client, "test@example.com", "testpassword")


@pytest.fixture
def second_auth_headers(client):
    return _login(client, "other@example.com", "otherpassword")
