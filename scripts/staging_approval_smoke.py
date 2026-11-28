"""Exercise the actual loopback HTTPS server with synthetic credentials and accounts."""

import base64
import hashlib
import os
import re
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright

ORIGIN = "https://localhost:8443"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
DATABASE = "postgresql+psycopg://pet:local_dev_only@localhost:5432/pet_test"


def main() -> None:
    assert os.environ["DATABASE_URL"] == DATABASE
    assert os.environ["MCP_PUBLIC_URL"] == ORIGIN
    password = os.environ["MCP_LOGIN_PASSWORD"]
    headers = {"Authorization": "Bearer " + os.environ["API_TOKEN"]}
    verifier = "a" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    with httpx.Client(base_url=ORIGIN, verify=False, trust_env=False) as client:
        registered = client.post("/oauth/register", json={"redirect_uris": [CALLBACK]})
        registered.raise_for_status()
        identity = registered.json()["client_id"]
        page = client.get(
            "/oauth/authorize",
            params={
                "client_id": identity,
                "redirect_uri": CALLBACK,
                "resource": ORIGIN + "/mcp",
                "response_type": "code",
                "code_challenge_method": "S256",
                "code_challenge": challenge.rstrip(b"=").decode(),
                "state": "synthetic-staging",
            },
        )
        page.raise_for_status()
        login = re.search(r'name="login" value="([^"]+)"', page.text)
        assert login
        response = client.post(
            "/oauth/approve",
            data={"login": login[1], "password": password},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 303
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query["state"] == ["synthetic-staging"]
        issued = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": identity,
                "code": query["code"][0],
                "code_verifier": verifier,
                "redirect_uri": CALLBACK,
                "resource": ORIGIN + "/mcp",
            },
        )
        issued.raise_for_status()
        token = issued.json()["access_token"]

        def call(name: str, arguments: dict) -> dict:
            result = client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer " + token,
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-11-25",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            result.raise_for_status()
            return result.json()["result"]

        initial = call("list_accounts", {})["structuredContent"]["items"]
        initial_balances = {
            item["account_id"]: Decimal(str(item["current_balance"])) for item in initial
        }
        initial_history = call("list_reconciliations", {})["structuredContent"]["items"]
        operations = []
        for index in range(3):
            account = client.post(
                "/api/v1/accounts",
                headers=headers,
                json={"name": f"Staging synthetic {index}", "opening_balance": "100"},
            )
            account.raise_for_status()
            observed = {
                "account_id": account.json()["id"],
                "observed_balance": str(90 + index),
                "reason": "Synthetic staging",
            }
            preview = call("reconciliation_preview", {"body": observed})
            assert not preview.get("isError"), preview
            body = {
                **observed,
                "expected_balance": "100",
                "preview_token": preview["structuredContent"]["preview_token"],
                "idempotency_key": f"staging-{index}",
            }
            pending = call("request_movement_approval", {"body": body})
            assert not pending.get("isError"), pending
            operations.append((body, pending["structuredContent"]))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(ignore_https_errors=True)
            for body, approval in reversed(operations):
                arguments = {
                    "body": body,
                    "confirmed": True,
                    "approval_id": approval["approval_id"],
                }
                assert call("reconciliation_commit", arguments).get("isError")
                assert approval["approval_url"].startswith(ORIGIN + "/movement-approval/")
                tab = context.new_page()
                tab.goto(approval["approval_url"])
                tab.get_by_label("Senha de conexão").fill(password)
                tab.get_by_role("button", name="Ver lançamento").click()
                expect(tab.get_by_text("Synthetic staging", exact=True)).to_be_visible()
                assert call("reconciliation_commit", arguments).get("isError")
                tab.get_by_role("button", name="Aprovar lançamento").click()
                expect(tab.get_by_role("heading", name="Lançamento aprovado")).to_be_visible()
                tab.close()
            browser.close()

        refreshed = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": identity,
                "refresh_token": issued.json()["refresh_token"],
            },
        )
        refreshed.raise_for_status()
        token = refreshed.json()["access_token"]
        for body, approval in operations:
            arguments = {
                "body": body,
                "confirmed": True,
                "approval_id": approval["approval_id"],
            }
            result = call("reconciliation_commit", arguments)
            assert not result.get("isError"), result
            replay = call("reconciliation_commit", arguments)
            assert replay["structuredContent"]["id"] == result["structuredContent"]["id"]
        balances = call("list_accounts", {})["structuredContent"]["items"]
        expected = dict(initial_balances)
        for body, _ in operations:
            expected[body["account_id"]] = Decimal(body["observed_balance"])
        actual = {
            item["account_id"]: Decimal(str(item["current_balance"])) for item in balances
        }
        assert actual == expected, f"Synthetic balances: expected {expected}, got {actual}"
        history = call("list_reconciliations", {})["structuredContent"]["items"]
        assert len(history) == len(initial_history) + 3
        print("STAGING PASS: 3 browser approvals, OAuth refresh, 3 adjustments, no duplicates")


if __name__ == "__main__":
    main()
