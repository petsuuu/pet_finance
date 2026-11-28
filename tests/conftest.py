import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import make_url, text

os.environ.setdefault("API_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://pet:local_dev_only@localhost/pet_test")

database_url = make_url(os.environ["DATABASE_URL"])
if (
    database_url.drivername != "postgresql+psycopg"
    or database_url.host not in {"localhost", "127.0.0.1", "::1"}
    or database_url.database != "pet_test"
    or database_url.query
):
    raise ValueError("Tests require a disposable PostgreSQL database named pet_test on loopback")

from app.core.config import Settings  # noqa: E402
from app.db.database import build_engine  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture(scope="session")
def migrate() -> Iterator[None]:
    # DATABASE_URL must point to a disposable database.
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    yield
    # The signed-adjustment downgrade intentionally rejects negative ledger rows.
    # Clear only the disposable test database before testing migration reversibility.
    engine = build_engine(Settings().database_url)
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE transactions CASCADE"))
    engine.dispose()
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    command.downgrade(config, "base")


@pytest.fixture()
def client(migrate: None) -> Iterator[TestClient]:
    settings = Settings()
    engine = build_engine(settings.database_url)
    with engine.begin() as connection:
        connection.execute(
            text("""TRUNCATE budget_preferences, idempotency_requests,
            financial_rebases, transactions, accounts, categories, tags, audit_log CASCADE""")
        )
    with TestClient(create_app(settings), headers={"Authorization": "Bearer test-token"}) as c:
        yield c
    engine.dispose()
