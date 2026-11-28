from decimal import Decimal
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from starlette.types import Message, Receive, Scope, Send

from app.core.config import Settings
from app.db.database import build_engine
from app.main import create_app


def test_account_and_audit_are_committed_before_http_201(migrate: None) -> None:
    settings = Settings()
    api = create_app(settings)
    observer = build_engine(settings.database_url)
    name = "Reconciliation response ordering"

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        async def check_persistence(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 201:
                with observer.connect() as connection:
                    account_id: UUID = connection.execute(
                        text("""SELECT account_id FROM account_balances
                            WHERE user_id = :owner AND name = :name AND active
                            AND include_in_summary AND current_balance = 100"""),
                        {"owner": settings.user_id, "name": name},
                    ).scalar_one()
                    assert (
                        connection.execute(
                            text("""SELECT count(*) FROM audit_log WHERE user_id = :owner
                            AND entity_id = :account AND entity_type = 'accounts'
                            AND action = 'CREATE'"""),
                            {"owner": settings.user_id, "account": account_id},
                        ).scalar_one()
                        == 1
                    )
            await send(message)

        await api(scope, receive, check_persistence)

    try:
        with TestClient(app, headers={"Authorization": "Bearer " + settings.api_token}) as client:
            response = client.post(
                "/api/v1/accounts", json={"name": name, "opening_balance": "100"}
            )
            assert response.status_code == 201
            preview = client.post(
                "/api/v1/reconciliation/preview",
                params={"include_hidden": False},
                json={
                    "account_id": response.json()["id"],
                    "observed_balance": "90",
                    "reason": "Synthetic statement",
                },
            )
            assert preview.status_code == 200, preview.text
            assert Decimal(str(preview.json()["recorded_balance"])) == 100
    finally:
        observer.dispose()


@pytest.mark.parametrize("observed", ["80.00", "120.00", "-20.00"])
def test_signed_reconciliation(client: TestClient, observed: str) -> None:
    account = client.post(
        "/api/v1/accounts", json={"name": "Test", "opening_balance": "100"}
    ).json()["id"]
    body = {"account_id": account, "observed_balance": observed, "reason": "Bank statement"}
    response = client.post("/api/v1/reconciliation/preview", json=body)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert Decimal(str(preview["difference"])) == Decimal(observed) - Decimal("100")
    assert Decimal(str(client.get("/api/v1/accounts").json()[0]["current_balance"])) == 100
    request = {
        **body,
        "expected_balance": "100",
        "preview_token": preview["preview_token"],
        "idempotency_key": "reconcile-test",
    }
    first = client.post("/api/v1/reconciliation/commit", json=request)
    assert first.status_code == 201, first.text
    replay = client.post("/api/v1/reconciliation/commit", json=request)
    assert replay.status_code == 201
    assert replay.json()["id"] == first.json()["id"]
    stale = client.post(
        "/api/v1/reconciliation/commit",
        json={**request, "idempotency_key": "another-key"},
    )
    assert stale.status_code == 409
    rows = client.get("/api/v1/transactions", params={"type": "ADJUSTMENT"}).json()
    assert len(rows) == 1
    assert Decimal(str(rows[0]["amount"])) == Decimal(observed) - Decimal("100")
    accounts = client.get("/api/v1/accounts").json()
    assert Decimal(str(accounts[0]["current_balance"])) == Decimal(observed)
    audit = client.get("/api/v1/audit/transactions").json()
    assert any(row["action"] == "RECONCILE" for row in audit)


def test_reconciliation_rejects_modified_preview_without_mutation(client: TestClient) -> None:
    account = client.post(
        "/api/v1/accounts", json={"name": "Protected", "opening_balance": "100"}
    ).json()["id"]
    body = {"account_id": account, "observed_balance": "80", "reason": "Statement"}
    preview = client.post("/api/v1/reconciliation/preview", json=body).json()
    request = {
        **body,
        "expected_balance": "100",
        "preview_token": preview["preview_token"],
        "idempotency_key": "protected-reconciliation",
    }
    before = client.get("/api/v1/accounts").json()
    history = client.get("/api/v1/audit/transactions").json()
    for changes in (
        {"observed_balance": "1"},
        {"reason": "Changed"},
        {"expected_balance": "99"},
        {"preview_token": "0" * 64},
    ):
        result = client.post("/api/v1/reconciliation/commit", json={**request, **changes})
        assert result.status_code == 409, result.text
    assert client.get("/api/v1/accounts").json() == before
    assert client.get("/api/v1/audit/transactions").json() == history
    assert client.get("/api/v1/transactions").json() == []
