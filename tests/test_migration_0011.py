from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import CheckViolation
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.database import build_engine


@pytest.fixture
def migration_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Config, Engine]]:
    url = make_url(Settings().database_url)
    name = f"pet_test_0011_{uuid4().hex}"
    admin = build_engine(url.render_as_string(hide_password=False))
    isolated_url = url.set(database=name).render_as_string(hide_password=False)
    engine = build_engine(isolated_url)
    config = Config("alembic.ini")
    try:
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
            try:
                monkeypatch.setenv("DATABASE_URL", isolated_url)
                command.upgrade(config, "0010")
                yield config, engine
            finally:
                engine.dispose()
                conn.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        admin.dispose()


def seed_ledger(conn: Connection) -> None:
    conn.execute(
        text("""INSERT INTO accounts (user_id, name, type, opening_balance,
                                      opening_balance_date, include_in_summary)
        SELECT id, 'Synthetic cash', 'CASH'::account_type, 100, DATE '2025-01-01', true
        FROM app_users
        UNION ALL
        SELECT id, 'Synthetic reserve', 'SAVINGS', 10, DATE '2025-01-01', false
        FROM app_users""")
    )
    conn.execute(
        text("""INSERT INTO transactions
        (user_id, account_id, target_account_id, type, status, description, amount,
         transaction_date, baseline_included, archived_at)
        SELECT a.user_id, a.id, CASE WHEN v.kind = 'TRANSFER' THEN b.id END,
               v.kind::transaction_type, v.status::transaction_status, v.label, v.amount,
               v.day::date, v.baseline, v.archived::timestamptz
        FROM accounts a JOIN accounts b ON b.user_id = a.user_id
        CROSS JOIN (VALUES
            ('INCOME', 'POSTED', 'Income', 30, '2025-01-02', false, NULL),
            ('EXPENSE', 'POSTED', 'Expense', 15, '2025-01-03', false, NULL),
            ('TRANSFER', 'POSTED', 'Transfer', 20, '2025-01-04', false, NULL),
            ('ADJUSTMENT', 'POSTED', 'Positive adjustment', 5, '2025-01-05', false, NULL),
            ('EXPENSE', 'POSTED', 'Archived', 99, '2025-01-06', false, '2025-01-08T10:00:00Z'),
            ('INCOME', 'POSTED', 'Baseline', 300, '2025-01-07', true, NULL),
            ('EXPENSE', 'POSTED', 'Before cutoff', 77, '2024-12-31', false, NULL),
            ('EXPENSE', 'PENDING', 'Pending', 100, '2025-01-08', false, NULL)
        ) AS v(kind, status, label, amount, day, baseline, archived)
        WHERE a.name = 'Synthetic cash' AND b.name = 'Synthetic reserve'""")
    )
    conn.execute(
        text("""INSERT INTO audit_log
        (user_id, entity_type, entity_id, action, actor, after_data)
        SELECT user_id, 'transactions', id, 'CREATE', 'synthetic',
               jsonb_build_object('amount', amount)
        FROM transactions WHERE description = 'Transfer'""")
    )

    conn.execute(
        text("""INSERT INTO idempotency_requests (user_id, key, payload_hash, transaction_id)
        SELECT user_id, 'migration-transfer', repeat('a', 64), id
        FROM transactions WHERE description = 'Transfer'""")
    )
    conn.execute(
        text("""INSERT INTO financial_rebases
        (user_id, batch_key, payload_hash, as_of_date, archived_at, result)
        SELECT id, 'synthetic-history', repeat('b', 64), DATE '2025-01-01',
               TIMESTAMPTZ '2025-01-08T10:00:00Z', '{"archived": 1}'::jsonb
        FROM app_users""")
    )


def snapshot(conn: Connection) -> dict[str, list[Any]]:
    return {
        table: [tuple(row) for row in conn.execute(text(f"SELECT * FROM {table} ORDER BY 1"))]
        for table in (
            "accounts",
            "transactions",
            "audit_log",
            "account_balances",
            "idempotency_requests",
            "financial_rebases",
        )
    }


def balances(conn: Connection) -> list[tuple[str, Decimal]]:
    return [
        (row.name, row.current_balance)
        for row in conn.execute(
            text("SELECT name, current_balance FROM account_balances ORDER BY name")
        )
    ]


def insert_movement(conn: Connection, kind: str, amount: Decimal) -> None:
    conn.execute(
        text("""INSERT INTO transactions
            (user_id, account_id, type, status, description, amount, transaction_date)
            SELECT user_id, id, :kind, 'POSTED', 'Migration probe', :amount, DATE '2025-01-09'
            FROM accounts WHERE name = 'Synthetic cash'"""),
        {"kind": kind, "amount": amount},
    )


def assert_amount_rejected(conn: Connection, kind: str, amount: Decimal) -> None:
    with pytest.raises(IntegrityError) as error, conn.begin_nested():
        insert_movement(conn, kind, amount)
    assert isinstance(error.value.orig, CheckViolation)
    assert error.value.orig.diag.constraint_name == "transactions_amount_check"


def test_upgrade_and_compatible_downgrade_preserve_financial_history(
    migration_db: tuple[Config, Engine],
) -> None:
    config, engine = migration_db
    expected_balances = [
        ("Carteira", Decimal("0.00")),
        ("Synthetic cash", Decimal("100.00")),
        ("Synthetic reserve", Decimal("30.00")),
    ]
    with engine.begin() as conn:
        seed_ledger(conn)
        assert balances(conn) == expected_balances
        assert_amount_rejected(conn, "ADJUSTMENT", Decimal("-12.50"))
        original = snapshot(conn)

    command.upgrade(config, "0011")
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0011"
        assert snapshot(conn) == original
        assert_amount_rejected(conn, "ADJUSTMENT", Decimal("0"))
        assert_amount_rejected(conn, "INCOME", Decimal("-1"))
        assert_amount_rejected(conn, "EXPENSE", Decimal("-1"))

    command.downgrade(config, "0010")
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0010"
        assert snapshot(conn) == original
        assert balances(conn) == expected_balances
        assert_amount_rejected(conn, "ADJUSTMENT", Decimal("-12.50"))


def test_incompatible_downgrade_is_atomic_and_keeps_signed_history(
    migration_db: tuple[Config, Engine],
) -> None:
    config, engine = migration_db
    with engine.begin() as conn:
        seed_ledger(conn)
    command.upgrade(config, "0011")

    with engine.begin() as conn:
        insert_movement(conn, "ADJUSTMENT", Decimal("-12.50"))
        conn.execute(
            text("""INSERT INTO audit_log
            (user_id, entity_type, entity_id, action, actor, after_data)
            SELECT user_id, 'transactions', id, 'RECONCILE', 'synthetic',
                   jsonb_build_object('amount', amount)
            FROM transactions WHERE description = 'Migration probe'""")
        )
        assert balances(conn) == [
            ("Carteira", Decimal("0.00")),
            ("Synthetic cash", Decimal("87.50")),
            ("Synthetic reserve", Decimal("30.00")),
        ]
        original = snapshot(conn)

    with pytest.raises(IntegrityError) as error:
        command.downgrade(config, "0010")
    assert isinstance(error.value.orig, CheckViolation)
    assert error.value.orig.diag.constraint_name == "transactions_amount_check"

    with engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0011"
        assert snapshot(conn) == original
        assert_amount_rejected(conn, "ADJUSTMENT", Decimal("0"))
        assert_amount_rejected(conn, "EXPENSE", Decimal("-1"))
        insert_movement(conn, "ADJUSTMENT", Decimal("-1"))
        assert dict(balances(conn))["Synthetic cash"] == Decimal("86.50")
