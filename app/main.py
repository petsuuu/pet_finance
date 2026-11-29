from collections.abc import Iterator
from datetime import date
from secrets import compare_digest
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.database import build_engine
from app.schemas.inputs import (
    AccountCreate,
    AccountPatch,
    CategoryCreate,
    CategoryPatch,
    Kind,
    Status,
    TransactionAccountReassign,
    TransactionCreate,
    TransactionPatch,
)
from app.services.account_reassignment import reassign_pending_account
from app.services.agenda import agenda_router
from app.services.audit_snapshots import audit_snapshot_router
from app.services.budgets import budgets_router, ensure_current_budgets
from app.services.dashboard import dashboard_router
from app.services.data_quality import data_quality_router
from app.services.finance_rebase import finance_rebase_router
from app.services.imports import imports_router
from app.services.integrity_audit import integrity_router
from app.services.ledger import Ledger
from app.services.merchants import merchants_router
from app.services.payments import payment_router
from app.services.plans import plans_router
from app.services.reconciliation import (
    ReconciliationCommit,
    ReconciliationPreview,
)
from app.services.reconciliation import (
    commit as reconcile_commit,
)
from app.services.reconciliation import (
    preview as reconcile_preview,
)
from app.services.recurrences import lock
from app.services.schedules import schedules_router
from app.services.scoping import visible_account_ids
from app.services.spending import spending_router
from app.services.transfers import TransferCreate, transfer


def create_app(settings: Settings) -> FastAPI:
    engine = build_engine(settings.database_url)
    api = FastAPI(title="Pet Finance", version="0.1.0")

    bearer = HTTPBearer(auto_error=False)

    def authorize(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if (
            not settings.api_token
            or credentials is None
            or not compare_digest(credentials.credentials, settings.api_token)
        ):
            raise HTTPException(401, "Invalid token")

    def ledger(_: Annotated[None, Depends(authorize)]) -> Iterator[Ledger]:
        with engine.begin() as connection:
            yield Ledger(connection, settings.user_id)

    # Finalize the transaction before sending a success response to the client.
    Service = Annotated[Ledger, Depends(ledger, scope="function")]

    @api.exception_handler(IntegrityError)
    async def integrity_error(request: Any, exc: IntegrityError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": "Database constraint conflict"})

    @api.get("/health")
    def health() -> dict[str, str]:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok"}

    @api.get("/api/v1/accounts")
    def accounts(service: Service) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in service.connection.execute(
                text(
                    "SELECT * FROM account_balances "
                    "WHERE user_id = :user AND active = true ORDER BY name"
                ),
                {"user": settings.user_id},
            ).mappings()
        ]

    @api.post("/api/v1/accounts", status_code=201)
    def create_account(body: AccountCreate, service: Service) -> dict[str, Any]:
        return service.create("accounts", body.model_dump())

    @api.patch("/api/v1/accounts/{identity}")
    def patch_account(identity: UUID, body: AccountPatch, service: Service) -> dict[str, Any]:
        data = body.model_dump(exclude_unset=True)
        if any(value is None for value in data.values()):
            raise HTTPException(422, "Fields cannot be null")
        return service.patch("accounts", identity, data)

    @api.get("/api/v1/categories")
    def categories(service: Service) -> list[dict[str, Any]]:
        table = service.table("categories")
        return [
            dict(row)
            for row in service.connection.execute(
                select(table).where(table.c.user_id == settings.user_id).order_by(table.c.name)
            ).mappings()
        ]

    @api.post("/api/v1/categories", status_code=201)
    def create_category(body: CategoryCreate, service: Service) -> dict[str, Any]:
        service.reference("categories", body.parent_id)
        return service.create("categories", body.model_dump())

    @api.patch("/api/v1/categories/{identity}")
    def patch_category(identity: UUID, body: CategoryPatch, service: Service) -> dict[str, Any]:
        data = body.model_dump(exclude_unset=True)
        if any(data.get(key) is None for key in body.model_fields_set & {"name", "active"}):
            raise HTTPException(422, "Fields cannot be null")
        if "parent_id" in body.model_fields_set:
            service.get("categories", identity)
            parent = body.parent_id
            visited = {identity}
            while parent is not None:
                if parent in visited:
                    raise HTTPException(422, "Category hierarchy cannot contain cycles")
                visited.add(parent)
                service.reference("categories", parent)
                parent = service.get("categories", parent)["parent_id"]
        return service.patch("categories", identity, data)

    @api.post("/api/v1/transactions", status_code=201)
    def create_transaction(body: TransactionCreate, service: Service) -> dict[str, Any]:
        result = service.transaction(body)
        if body.source in {"CHATGPT", "MANUAL"}:
            ensure_current_budgets(service)
        return result

    @api.post("/api/v1/reconciliation/preview")
    def preview_reconciliation(
        body: ReconciliationPreview, service: Service, include_hidden: bool = True
    ) -> dict[str, Any]:
        return reconcile_preview(service, body, settings.api_token, include_hidden=include_hidden)

    @api.post("/api/v1/reconciliation/commit", status_code=201)
    def commit_reconciliation(body: ReconciliationCommit, service: Service) -> dict[str, Any]:
        return reconcile_commit(service, body, settings.api_token)

    @api.post("/api/v1/transfers", status_code=201)
    def create_transfer(body: TransferCreate, service: Service) -> dict[str, Any]:
        return transfer(service, body)

    @api.get("/api/v1/transactions")
    def transactions(
        service: Service,
        start_date: date | None = None,
        end_date: date | None = None,
        account_id: UUID | None = None,
        category_id: UUID | None = None,
        status: Status | None = None,
        type: Kind | Literal["TRANSFER", "ADJUSTMENT"] | None = None,
        search: str | None = None,
        tag: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
        archive_mode: Literal["active", "archived", "all"] = "active",
        include_hidden: bool = True,
    ) -> list[dict[str, Any]]:
        table = service.table("transactions")
        query = select(table).where(table.c.user_id == settings.user_id)
        if not include_hidden:
            visible = visible_account_ids(service)
            query = query.where(
                table.c.account_id.in_(visible),
                or_(table.c.target_account_id.is_(None), table.c.target_account_id.in_(visible)),
            )
        if archive_mode == "active":
            query = query.where(table.c.archived_at.is_(None))
        elif archive_mode == "archived":
            query = query.where(table.c.archived_at.is_not(None))
        for key, value in {
            "account_id": account_id,
            "category_id": category_id,
            "status": status,
            "type": type,
        }.items():
            if value is not None:
                query = query.where(table.c[key] == value)
        if tag:
            links = service.table("transaction_tags")
            query = query.where(
                table.c.id.in_(select(links.c.transaction_id).where(links.c.tag_id == tag))
            )
        if start_date:
            query = query.where(table.c.transaction_date >= start_date)
        if end_date:
            query = query.where(table.c.transaction_date <= end_date)
        if search:
            query = query.where(table.c.description.icontains(search, autoescape=True))
        return [
            dict(row)
            for row in service.connection.execute(
                query.order_by(table.c.transaction_date.desc(), table.c.id)
                .limit(limit)
                .offset(offset)
            ).mappings()
        ]

    api.include_router(payment_router(ledger))

    @api.get("/api/v1/transactions/{identity}")
    def get_transaction(identity: UUID, service: Service) -> dict[str, Any]:
        return service.get("transactions", identity)

    @api.patch("/api/v1/transactions/{identity}")
    def patch_transaction(
        identity: UUID, body: TransactionPatch, service: Service
    ) -> dict[str, Any]:
        lock(service)
        if service.get("transactions", identity)["status"] == "CANCELLED":
            raise HTTPException(409, "Cancelled transactions cannot be edited")
        before = service.get("transactions", identity)
        if before["type"] in {"TRANSFER", "ADJUSTMENT"}:
            raise HTTPException(409, "Financial movements cannot be edited directly")
        if body.account_id is not None and body.account_id != before["account_id"]:
            if before.get("archived_at") is not None or before.get("baseline_included"):
                raise HTTPException(409, "Archived or baseline transactions cannot change accounts")
            if before["type"] != "EXPENSE":
                raise HTTPException(422, "Account reassignment supports expenses only")
            service.reference("accounts", body.account_id)
            source = service.get("accounts", before["account_id"])
            target = service.get("accounts", body.account_id)
            # Never turn an opening-balance historical item into a new debit.
            for account in (source, target):
                cutoff = account.get("opening_balance_date")
                if (
                    cutoff
                    and min(
                        before["transaction_date"],
                        body.transaction_date or before["transaction_date"],
                    )
                    < cutoff
                ):
                    raise HTTPException(409, "Account change crosses an opening balance cutoff")
        service.reference("categories", body.category_id)
        data = body.model_dump(exclude_unset=True)
        if all(before.get(key) == value for key, value in data.items()):
            return before
        return service.patch("transactions", identity, data)

    @api.post("/api/v1/transactions/{identity}/reassign-account")
    def reassign_transaction_account(
        identity: UUID, body: TransactionAccountReassign, service: Service
    ) -> dict[str, Any]:
        """Preview or atomically move pending envelope allocation; never alter paid amounts."""
        return reassign_pending_account(
            service,
            identity,
            body.target_account_id,
            apply_to_recurrence=body.apply_to_recurrence,
            preview=body.preview,
        )

    @api.post("/api/v1/transactions/{identity}/cancel")
    def cancel_transaction(identity: UUID, service: Service) -> dict[str, Any]:
        lock(service)
        before = service.get("transactions", identity)
        if before["status"] == "CANCELLED":
            return before
        if before["type"] in {"TRANSFER", "ADJUSTMENT"}:
            raise HTTPException(409, "Financial movements require a dedicated reversal")
        return service.patch("transactions", identity, {"status": "CANCELLED"})

    @api.get("/api/v1/audit/transactions")
    def audit(
        service: Service, limit: Annotated[int, Query(ge=1, le=500)] = 100
    ) -> list[dict[str, Any]]:
        table = service.table("audit_log")
        return [
            dict(row)
            for row in service.connection.execute(
                select(table)
                .where(table.c.user_id == settings.user_id)
                .order_by(table.c.id.desc())
                .limit(limit)
            ).mappings()
        ]

    api.include_router(audit_snapshot_router(ledger))
    api.include_router(integrity_router(ledger))
    api.include_router(imports_router(ledger))
    api.include_router(finance_rebase_router(ledger))
    api.include_router(dashboard_router(ledger))
    api.include_router(data_quality_router(ledger))
    api.include_router(agenda_router(ledger))
    api.include_router(budgets_router(ledger))
    api.include_router(spending_router(ledger))
    api.include_router(plans_router(ledger))
    api.include_router(merchants_router(ledger))
    api.include_router(schedules_router(ledger))
    if settings.mcp_public_url:
        from app.services.mcp_server import install_mcp

        install_mcp(api, settings, engine)
    return api


app = create_app(Settings())
