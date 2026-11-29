"""Separate owner approval for MCP ledger transfers and balance adjustments."""

import logging
from html import escape
from secrets import compare_digest
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from mcp.server.auth.middleware.auth_context import get_access_token

from app.services.ledger import Ledger
from app.services.oauth import OwnerOAuth
from app.services.reconciliation import ReconciliationCommit
from app.services.transfers import TransferCreate

Movement = TransferCreate | ReconciliationCommit
APPROVAL_TTL = 600
SESSION_TTL = 30 * 86400
SESSION_COOKIE = "__Secure-pet_movement_session"
PATH = "/movement-approval"
LOGGER = logging.getLogger("uvicorn.error")
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "strict-origin",
    "X-Content-Type-Options": "nosniff",
}


def payload(body: Movement) -> dict[str, Any]:
    return {
        "kind": "transfer" if isinstance(body, TransferCreate) else "reconciliation",
        "body": body.model_dump(mode="json"),
    }


class MovementApproval:
    def __init__(self, oauth: OwnerOAuth):
        self.oauth = oauth

    def request(self, body: Movement) -> dict[str, str | int]:
        token = get_access_token()
        if token is None:
            raise ValueError("An authenticated MCP client is required")
        with self.oauth.engine.begin() as conn:
            self.oauth.rate_limit(conn, "movement_requests", 40)
            request_id = self.oauth.save(
                conn,
                "movement_pending",
                {**payload(body), "client_id": token.client_id},
                APPROVAL_TTL,
            )
        LOGGER.info("movement_approval event=request_created")
        return {
            "approval_id": request_id,
            "approval_url": f"{self.oauth.issuer}{PATH}/{request_id}",
            "expires_in": APPROVAL_TTL,
        }

    def verify(self, request_id: str, body: Movement) -> None:
        token = get_access_token()
        with self.oauth.engine.connect() as conn:
            record = self.oauth.load(conn, request_id, "movement_approved")
        if token is None:
            raise ValueError("Owner approval requires an authenticated MCP client")
        if record is None:
            with self.oauth.engine.connect() as conn:
                pending = self.oauth.load(conn, request_id, "movement_pending")
            if pending is not None and pending.get("client_id") == token.client_id:
                LOGGER.info("movement_approval event=commit_pending")
                raise ValueError("Owner approval is pending; finish both browser steps")
            raise ValueError("Owner approval is unavailable or expired; request a new approval")
        if record.get("client_id") != token.client_id:
            raise ValueError("Owner approval is unavailable or expired; request a new approval")
        expected = payload(body)
        if record.get("kind") != expected["kind"] or record.get("body") != expected["body"]:
            raise ValueError("Owner approval does not match the operation; keep original body")

    def router(self) -> APIRouter:
        router = APIRouter(include_in_schema=False)

        @router.get(PATH + "/{request_id}")
        def login(request: Request, request_id: str) -> HTMLResponse:
            LOGGER.info("movement_approval event=browser_opened")
            with self.oauth.engine.connect() as conn:
                record = self.oauth.load(conn, request_id, "movement_pending")
                session = self.oauth.load(
                    conn, request.cookies.get(SESSION_COOKIE, ""), "movement_session"
                )
            trusted = (
                record is not None
                and session is not None
                and session.get("client_id") == record.get("client_id")
            )
            password_field = (
                "<p>Sessão autenticada. Confira o lançamento.</p>"
                if trusted
                else '<label>Senha de conexão <input name="password" type="password" '
                'required autocomplete="current-password"></label>'
            )
            return HTMLResponse(
                f"""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
                <meta name="viewport" content="width=device-width,initial-scale=1">
                <title>Revisar lançamento no Pet Finance</title>
                <h1>Revisar lançamento no Pet Finance</h1>
                <p>Etapa 1 de 2: confirme sua sessão para ver os dados do lançamento.</p>
                <p>O lançamento só será autorizado na próxima tela.
                Se necessário, abra o link no Safari ou em outro navegador externo.</p>
                <form method="post" action="{PATH}/review">
                <input type="hidden" name="request_id" value="{escape(request_id)}">
                {password_field}
                <button type="submit">Ver lançamento</button></form></html>""",
                headers=HEADERS,
            )

        @router.post(PATH + "/review")
        def review(
            request: Request, request_id: str = Form(), password: str = Form(default="")
        ) -> HTMLResponse:
            if request.headers.get("origin") != self.oauth.issuer:
                LOGGER.warning("movement_approval event=origin_rejected")
                raise HTTPException(403, "Invalid approval origin")
            cookie = request.cookies.get(SESSION_COOKIE, "")
            with self.oauth.engine.connect() as conn:
                pending = self.oauth.load(conn, request_id, "movement_pending")
                session = self.oauth.load(conn, cookie, "movement_session")
            trusted = (
                pending is not None
                and session is not None
                and session.get("client_id") == pending.get("client_id")
            )
            if not trusted:
                with self.oauth.engine.begin() as conn:
                    self.oauth.rate_limit(conn, "login_attempt", 20)
                if not compare_digest(password.encode(), self.oauth.password.encode()):
                    LOGGER.warning("movement_approval event=password_rejected")
                    raise HTTPException(401, "Invalid connection password")
            new_session = None
            with self.oauth.engine.begin() as conn:
                record = self.oauth.load(conn, request_id, "movement_pending")
                if record is None:
                    LOGGER.info("movement_approval event=request_unavailable")
                    raise HTTPException(404, "Approval request unavailable")
                if not trusted:
                    new_session = self.oauth.save(
                        conn, "movement_session", {"client_id": record["client_id"]}, SESSION_TTL
                    )
                ledger = Ledger(conn, self.oauth.settings.user_id)
                body = record["body"]

                def account_label(field: str) -> str:
                    account = ledger.get("accounts", UUID(body[field]))
                    return f"{account['name']} ({account['currency_code']}, {account['id']})"

                if record["kind"] == "transfer":
                    title = "Registrar transferência já realizada"
                    lines = {
                        "Origem": account_label("account_id"),
                        "Destino": account_label("target_account_id"),
                        "Valor": body["amount"],
                        "Data": body["transaction_date"],
                        "Descrição": body["description"],
                    }
                else:
                    title = "Aplicar ajuste de conciliação"
                    lines = {
                        "Conta": account_label("account_id"),
                        "Saldo registrado esperado": body["expected_balance"],
                        "Saldo informado": body["observed_balance"],
                        "Motivo": body["reason"],
                    }
                review_id = self.oauth.save(
                    conn, "movement_review", {"request_id": request_id}, APPROVAL_TTL
                )
            LOGGER.info("movement_approval event=review_ready")
            details = "".join(
                f"<dt>{escape(label)}</dt><dd>{escape(value)}</dd>"
                for label, value in lines.items()
            )
            response = HTMLResponse(
                f"""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
                <meta name="viewport" content="width=device-width,initial-scale=1">
                <title>Autorizar lançamento no Pet Finance</title>
                <h1>{title}</h1><dl>{details}</dl>
                <p>Etapa 2 de 2: confira os dados e pressione Aprovar lançamento.</p>
                <form method="post" action="{PATH}">
                <input type="hidden" name="review_id" value="{escape(review_id)}">
                <button type="submit">Aprovar lançamento</button></form>
                <form method="post" action="{PATH}/logout">
                <button type="submit">Encerrar sessão</button></form></html>""",
                headers=HEADERS,
            )

            if new_session is not None:
                response.set_cookie(
                    SESSION_COOKIE,
                    new_session,
                    max_age=SESSION_TTL,
                    secure=True,
                    httponly=True,
                    samesite="strict",
                    path=PATH,
                )
            return response

        @router.post(PATH + "/logout")
        def logout(request: Request) -> HTMLResponse:
            if request.headers.get("origin") != self.oauth.issuer:
                raise HTTPException(403, "Invalid approval origin")
            with self.oauth.engine.begin() as conn:
                cookie = request.cookies.get(SESSION_COOKIE, "")
                if self.oauth.load(conn, cookie, "movement_session") is not None:
                    self.oauth.delete(conn, cookie)
            response = HTMLResponse("Sessão encerrada.", headers=HEADERS)
            response.delete_cookie(SESSION_COOKIE, path=PATH, secure=True, httponly=True)
            return response

        @router.post(PATH)
        def approve(request: Request, review_id: str = Form()) -> HTMLResponse:
            if request.headers.get("origin") != self.oauth.issuer:
                LOGGER.warning("movement_approval event=origin_rejected")
                raise HTTPException(403, "Invalid approval origin")
            with self.oauth.engine.begin() as conn:
                review = self.oauth.load(conn, review_id, "movement_review", lock=True)
                if review is None:
                    LOGGER.info("movement_approval event=review_unavailable")
                    raise HTTPException(404, "Approval review unavailable")
                request_id = review["request_id"]
                record = self.oauth.load(conn, request_id, "movement_pending", lock=True)
                if record is None:
                    LOGGER.info("movement_approval event=request_unavailable")
                    raise HTTPException(404, "Approval request unavailable")
                self.oauth.delete(conn, review_id)
                self.oauth.delete(conn, request_id)
                self.oauth.save(
                    conn,
                    "movement_approved",
                    {key: record[key] for key in ("kind", "body", "client_id")},
                    APPROVAL_TTL,
                    token=request_id,
                )
            LOGGER.info("movement_approval event=approved")
            return HTMLResponse(
                '<!doctype html><html lang="pt-BR"><meta charset="utf-8">'
                "<h1>Lançamento aprovado</h1><p>Volte ao chat para concluir o registro.</p></html>",
                headers=HEADERS,
            )

        return router
