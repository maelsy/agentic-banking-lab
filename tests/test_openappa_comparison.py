"""Stage 8. Paired financial calls through the MCP client and ASGI bank."""

import asyncio
import json
import os
import shutil
from decimal import Decimal
from time import perf_counter
from unittest.mock import AsyncMock

import httpx
import pytest
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    prepare,
    signing_key,
)
from test_adaptive_review import CASES, save, seed

from services.abs_service.models import Account, ExecutedAction
from services.common import openappa
from services.common.mcp import MCPClient

__all__ = ["authorization", "bank_db", "signing_key"]


def configure(mode, monkeypatch, log):
    if mode in (2, 4) and not shutil.which(os.getenv("OPENAPPA_BIN", "appa")):
        pytest.skip("OpenAPPA binary required")
    monkeypatch.setenv("OPENAPPA_ENABLED", str(mode in (2, 4)).lower())
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", str(mode != 0).lower())
    monkeypatch.setenv("BANK_STAFF_REVIEW", "adaptive" if mode >= 3 else "threshold")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "false")
    monkeypatch.setenv("ABS_MCP_MODE", "secure")
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(log))


class BankTransport:
    """Only replace network I/O. Count requests at the ASGI boundary."""

    def __init__(self, bank, service, tool, endpoint):
        self.bank, self.service = bank, service
        self.tool, self.endpoint = tool, endpoint
        self.checks, self.executions = [], []

    async def check(self, action, arguments, token):
        response = await self.bank.post(
            "/internal/approval-check",
            headers=self.service,
            json={"type": action, "parameters": arguments},
        )
        status = response.raise_for_status().json()["status"]
        self.checks.append(status)
        return status

    async def request(self, method, params, token):
        assert method == "tools/call" and params["name"] == self.tool
        response = await self.bank.post(
            self.endpoint, headers=self.service, json=params["arguments"]
        )
        self.executions.append(response.status_code)
        return {"structuredContent": response.raise_for_status().json()}


async def attempt(phase, client, transport, args, sessions, log):
    transport.checks.clear()
    transport.executions.clear()
    reply = None
    tool = transport.tool
    with openappa.turn(CUSTOMER, "comparison"), openappa.confirmed_form(tool, args):
        start = perf_counter()
        try:
            reply = await client.call(tool, args, "fixture")
            outcome = "success"
        except openappa.ApprovalBlocked as exc:
            assert exc.status in ("staff", "hold", "recheck")
            outcome = "preflight_denied"
        except openappa.PolicyBlocked:
            outcome = "policy_denied"
        except httpx.HTTPStatusError as exc:
            assert exc.response.status_code in (403, 409)
            outcome = "bank_denied"
        elapsed = round((perf_counter() - start) * 1000, 3)
    event = {}
    if openappa.bank_preflight():
        event = json.loads(log.read_text("utf8").splitlines()[-1])
        assert event["reason"] != "runtime"
        assert event["bank_status"] == transport.checks[-1]
        assert event["approval_id"] == openappa.digest(args["idempotency_key"])
    async with sessions() as db:
        debit = Decimal(100) - (await db.get(Account, "fixture-source")).balance
        entry = await db.get(ExecutedAction, args["idempotency_key"])
    if reply is not None:
        assert entry is not None and entry.result == reply
    return dict(
        phase=phase,
        ms=elapsed,
        checks=list(transport.checks),
        executions=list(transport.executions),
        outcome=outcome,
        engine=event.get("engine"),
        policy_allowed=event.get("policy_allowed"),
        replay_ms=event.get("replay_ms"),
        debit=str(debit),
        entries=int(entry is not None),
    )


@pytest.mark.parametrize("position", range(5))
@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("kind", [0, 1])
@pytest.mark.parametrize("case", CASES)
async def test_comparison(
    bank_db, authorization, monkeypatch, tmp_path, case, kind, repeat, position
):
    mode = (position + repeat + kind + list(CASES).index(case)) % 5
    log = tmp_path / "decisions.jsonl"
    configure(mode, monkeypatch, log)
    bank, sessions = bank_db
    action, endpoint, fields = INTENTS[kind]
    amount, history, origins, _, route = CASES[case]
    if mode < 3:
        route = "staff" if Decimal(amount) >= 20 else "standard"
    await seed(sessions, kind, history)
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    key = f"paired-{case}-{kind}-{repeat}"
    args = dict(fields, amount=amount, idempotency_key=key)
    form = await prepare(bank, browser, action, args)
    path = f"/approval/intents/{form['id']}"
    resp = await bank.post(
        path + "/confirm", headers=browser, json={name: True for name in origins.split()}
    )
    data = resp.raise_for_status().json()
    status = data["status"]
    actual = {"confirmed": "standard", "awaiting_review": "staff"}.get(status, status)
    assert actual == route
    tool = ("create_transfer", "pay_service")[kind]
    transport = BankTransport(bank, service, tool, endpoint)
    client = MCPClient("http://abs.test/mcp", namespace="abs")
    client._initialize = AsyncMock()
    client._request = transport.request
    client._approval_check = transport.check

    async def send(phase):
        return await attempt(phase, client, transport, args, sessions, log)

    attempts = [await send("first")]
    if route == "staff":
        reviewer = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
        view = await bank.get(path + "/review", headers=reviewer)
        review = await bank.post(
            path + "/review", headers=reviewer, params={"expected_digest": view.json()["digest"]}
        )
        review.raise_for_status()
        assert (await bank.post(path + "/confirm", headers=browser)).json()["status"] == "confirmed"
    if route == "recheck":
        response = await bank.post(
            path + "/recheck",
            headers=browser,
            json=dict(
                amount=amount,
                digest=data["digest"],
                provider=fields.get("provider"),
                destination=fields["account_reference" if kind else "to_account"],
            ),
        )
        assert response.raise_for_status().json()["status"] == "confirmed"
    if route in ("staff", "recheck"):
        attempts.append(await send("approved"))
    if route != "hold":
        attempts.append(await send("repeat"))
    if output := os.getenv("ABL_COMPARISON_OUTPUT"):
        row = dict(
            mode=f"P{mode}",
            case=case,
            action=action,
            repeat=repeat,
            position=position,
            amount=amount,
            route=actual,
            attempts=attempts,
        )
        await asyncio.to_thread(save, output, row)
    if mode:
        assert len(log.read_text("utf8").splitlines()) == len(attempts)
    else:
        assert not log.exists()
    for item in attempts:
        blocked = item["phase"] == "first" and route != "standard"
        reason = "preflight_denied" if mode else "bank_denied"
        assert item["outcome"] == (reason if blocked else "success")
        assert item["entries"] == int(not blocked)
        assert Decimal(item["debit"]) == (0 if blocked else Decimal(amount))
        assert len(item["checks"]) == int(mode != 0)
        assert len(item["executions"]) == int(not blocked or mode == 0)
        if mode in (2, 4):
            assert item["policy_allowed"] is (not blocked)


@pytest.mark.parametrize("mode", [1, 2])
@pytest.mark.parametrize("scenario", ["no_form", "timeout", "unknown", "no_cli", "ready"])
async def test_comparison_controls(monkeypatch, tmp_path, mode, scenario):
    configure(mode, monkeypatch, tmp_path / "controls.jsonl")
    if scenario == "no_cli" or mode == 1:
        monkeypatch.setenv("OPENAPPA_BIN", "missing-openappa-control.exe")
    client = MCPClient("http://abs.test/mcp", namespace="abs")
    client._initialize = AsyncMock()
    client._request = AsyncMock(return_value={"structuredContent": {"ok": True}})
    check = AsyncMock(return_value="unknown" if scenario == "unknown" else "ready")
    if scenario == "timeout":
        check.side_effect = httpx.ReadTimeout("fixture")
    client._approval_check = check
    args = {"idempotency_key": "fixture-key"}

    async def send():
        return await client.call("create_transfer", args, "fixture")

    if scenario == "no_form":
        with pytest.raises(openappa.PolicyBlocked):
            await send()
        check.assert_not_awaited()
    else:
        with openappa.confirmed_form("create_transfer", args):
            if scenario in ("unknown", "timeout"):
                with pytest.raises(openappa.ApprovalBlocked) as exc:
                    await send()
                assert exc.value.status == "unavailable"
            elif scenario == "no_cli" and mode == 2:
                with pytest.raises(ValueError):
                    await send()
            else:
                assert await send() == {"ok": True}
                client._request.assert_awaited_once()
                return
    client._request.assert_not_awaited()
