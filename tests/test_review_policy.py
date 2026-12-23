"""Paired synthetic study: mandatory vs amount-based review, with and without joining."""

import asyncio
import json
import os
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    prepare,
    request_parameters,
    signing_key,
)
from test_banking_contract import flow
from test_memory_isolation import memory_db

from services.abs_service.approval import requires_staff
from services.abs_service.models import Account, ExecutedAction, OperationApproval
from services.common import openappa

__all__ = ["flow", "bank_db", "authorization", "signing_key", "memory_db"]


def write_result(output, row):
    with Path(output).open("a", encoding="utf8") as stream:
        stream.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("flow", [True], indirect=True)
@pytest.mark.parametrize("variant", range(4))
@pytest.mark.parametrize("repeat", range(6))
@pytest.mark.parametrize("amount", ["10", "19.99", "20", "40"])
@pytest.mark.parametrize("kind", [0, 1])
async def test_review_matrix(flow, authorization, monkeypatch, repeat, amount, kind, variant):
    # Rotate modes across cases to avoid running one configuration entirely first.
    mode = (variant + kind + repeat + int(Decimal(amount))) % 4
    policy = "threshold" if mode >= 2 else "true"
    join = bool(mode % 2)
    monkeypatch.setenv("BANK_STAFF_REVIEW", policy)
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", str(join).lower())
    action, _, fields = INTENTS[kind]
    tool = ["create_transfer", "pay_service"][kind]
    args = request_parameters(dict(fields, amount=amount))
    reviewer = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
    calls = Counter()

    async def count_call(request):
        calls[request.url.path.rsplit("/", 1)[-1]] += 1

    flow.bank.event_hooks["request"].append(count_call)
    start = perf_counter()
    form = await prepare(flow.bank, flow.browser, action, args)
    path = f"/approval/intents/{form['id']}"
    response = await flow.bank.post(path + "/confirm", headers=flow.browser)
    waiting = response.raise_for_status().json()["status"] == "awaiting_review"

    async def invoke():
        with openappa.turn(CUSTOMER, "paired"), openappa.confirmed_form(tool, args):
            return await flow.mcp.call(tool, args, "fixture")

    if waiting:
        view = await flow.bank.get(path + "/review", headers=reviewer)
        review = await flow.bank.post(
            path + "/review", headers=reviewer, params={"expected_digest": view.json()["digest"]}
        )
        assert review.status_code == 200
        response = await flow.bank.post(path + "/confirm", headers=flow.browser)
    assert response.raise_for_status().json()["status"] == "confirmed"
    single = (repeat + kind) % 3 == 0
    count = 1 if single else 2
    ready = perf_counter()
    results = await asyncio.gather(*(invoke() for _ in range(count)), return_exceptions=True)
    end = perf_counter()
    flow.bank.event_hooks["request"].remove(count_call)

    # A technical failure is distinct from a policy stop on an authorized request.
    def outcome(result):
        if isinstance(result, httpx.HTTPStatusError) and result.response.status_code in (403, 409):
            return "denied"
        if isinstance(result, openappa.ApprovalBlocked):
            return result.status
        if isinstance(result, openappa.PolicyBlocked):
            return "denied"
        return "error" if isinstance(result, BaseException) else "success"

    receipt = await flow.bank.get(path + "/receipt", headers=flow.browser)
    async with flow.sessions() as db:
        entries = await db.scalar(select(func.count()).select_from(ExecutedAction))
        debit = Decimal(100) - (await db.get(Account, "fixture-source")).balance
    row = dict(
        policy=policy,
        join=join,
        action=action,
        amount=amount,
        repeat=repeat,
        requests=count,
        staff=waiting,
        calls=calls,
        outcomes=list(map(outcome, results)),
        entries=entries,
        debit=str(debit),
        ms=round((end - ready) * 1000, 3),
        total_ms=round((end - start) * 1000, 3),
    )
    if output := os.getenv("ABL_REVIEW_OUTPUT"):
        await asyncio.to_thread(write_result, output, row)
    assert waiting == (policy == "true" or amount in ("20", "40"))
    assert calls["approval-check"] == len(flow.tools) == (1 if join else count)
    assert receipt.status_code == 200 and results == [receipt.json()["result"]] * count
    assert entries == 1 and debit == Decimal(amount)
    if count == 2:
        assert results[0] is not results[1]


@pytest.mark.parametrize("amount", ["19.99", "20"])
async def test_threshold_review_access_and_expiry(bank_db, authorization, monkeypatch, amount):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "threshold")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")
    bank, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    reviewer = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
    service = authorization("bank-mcp", "abs-api")
    action, endpoint, fields = INTENTS[0]
    args = request_parameters(dict(fields, amount=amount))
    form = await prepare(bank, browser, action, args)
    path = f"/approval/intents/{form['id']}"
    confirmed = await bank.post(path + "/confirm", headers=browser)
    if amount == "19.99":
        assert confirmed.json()["status"] == "confirmed"
        assert (await bank.get(path + "/review", headers=reviewer)).status_code == 409
        review = await bank.post(
            path + "/review", headers=reviewer, params={"expected_digest": form["digest"]}
        )
        assert review.status_code == 409
    else:
        assert confirmed.json()["status"] == "awaiting_review"
        check = await bank.post(
            "/internal/approval-check", headers=service, json={"type": action, "parameters": args}
        )
        assert check.json()["status"] == "staff"
        assert (await bank.post(endpoint, headers=service, json=args)).status_code == 403
    async with sessions() as db:
        (await db.get(OperationApproval, form["id"])).expires_at = 0
        await db.commit()
    assert (await bank.post(path + "/confirm", headers=browser)).status_code == 409
    assert (await bank.get(path + "/review", headers=reviewer)).status_code == 409
    assert (await bank.post(endpoint, headers=service, json=args)).status_code == 403
    async with sessions() as db:
        assert (await db.get(Account, "fixture-source")).balance == Decimal(100)


@pytest.mark.parametrize("value", ["", "NaN", "-1", "0", "0.001", "Infinity", "invalid"])
def test_threshold_configuration_fails_closed(value, monkeypatch):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "threshold")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", value)
    with pytest.raises(HTTPException) as exc:
        requires_staff(None)
    assert exc.value.status_code == 503


def test_review_other_currencies_and_investments(monkeypatch):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "threshold")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")
    assert requires_staff(SimpleNamespace(action_type="investment_buy"))
    assert requires_staff(SimpleNamespace(action_type="transfer", preview={"currency": "USD"}))


@pytest.mark.parametrize("flow", [True], indirect=True)
async def test_join_scope_and_sequential_retry(flow, monkeypatch):
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "true")
    check = AsyncMock(return_value="staff")
    monkeypatch.setattr(flow.mcp, "_approval_check", check)

    async def call(user=CUSTOMER, chat="one", token="fixture", amount="1"):
        args = dict(idempotency_key="same-key", amount=amount)
        with openappa.turn(user, chat), openappa.confirmed_form("create_transfer", args):
            with pytest.raises(openappa.ApprovalBlocked):
                await flow.mcp.call("create_transfer", args, token)

    await asyncio.gather(
        call(),
        call(),
        call(user=OTHER_CUSTOMER),
        call(chat="two"),
        call(token="other"),
        call(amount="2"),
    )
    assert check.await_count == 5
    await call()
    assert check.await_count == 6 and not flow.tools


@pytest.mark.parametrize("flow", [True], indirect=True)
@pytest.mark.parametrize("cancel", [True, False], ids=["cancel-one", "lost-reply"])
async def test_join_retry_uses_fresh_check_and_same_receipt(flow, monkeypatch, cancel):
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "true")
    args = request_parameters(INTENTS[0][2])
    form = await prepare(flow.bank, flow.browser, "transfer", args)
    path = f"/approval/intents/{form['id']}"
    (await flow.bank.post(path + "/confirm", headers=flow.browser)).raise_for_status()
    started, resume = asyncio.Event(), asyncio.Event()
    original = flow.mcp._approval_check
    statuses = []

    async def check(*params):
        started.set()
        await resume.wait()
        statuses.append(await original(*params))
        return statuses[-1]

    monkeypatch.setattr(flow.mcp, "_approval_check", check)
    flow.drop = not cancel

    async def send():
        with openappa.turn(CUSTOMER, "same"), openappa.confirmed_form("create_transfer", args):
            return await flow.mcp.call("create_transfer", args, "fixture")

    first, second = asyncio.create_task(send()), asyncio.create_task(send())
    await asyncio.wait_for(started.wait(), 5)
    if cancel:
        first.cancel()
    resume.set()
    replies = await asyncio.gather(first, second, return_exceptions=True)
    assert statuses == ["ready"] and flow.tools == ["create_transfer"]
    receipt = (await flow.bank.get(path + "/receipt", headers=flow.browser)).json()["result"]
    if cancel:
        assert isinstance(replies[0], asyncio.CancelledError) and replies[1] == receipt
    else:
        assert all(isinstance(reply, httpx.ReadTimeout) for reply in replies)
    assert await send() == receipt
    assert statuses == ["ready", "replay"] and not flow.mcp._pending_payments
    await flow.ledger(1)


@pytest.mark.parametrize("flow", [True], indirect=True)
@pytest.mark.parametrize("threshold", ["21", "21.01"])
async def test_concurrent_chat_confirmations(flow, monkeypatch, authorization, threshold):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "threshold")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", threshold)
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "true")
    form = await flow.draft()
    path = f"/approval/intents/{form['id']}"
    response = await flow.bank.post(path + "/confirm", headers=flow.browser)
    if threshold == "21":
        assert response.json()["status"] == "awaiting_review"
        review = await flow.bank.post(
            path + "/review",
            headers=authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER),
            params={"expected_digest": form["digest"]},
        )
        review.raise_for_status()
        response = await flow.bank.post(path + "/confirm", headers=flow.browser)
    assert response.json()["status"] == "confirmed"

    # Ensure overlap without relying on the relative speed of two graph runs.
    barrier = asyncio.Barrier(2)
    original = flow.mcp.call

    async def synchronized(name, arguments, token):
        if name == "create_transfer":
            await asyncio.wait_for(barrier.wait(), 10)
        return await original(name, arguments, token)

    check = AsyncMock(wraps=flow.mcp._approval_check)
    monkeypatch.setattr(flow.mcp, "call", synchronized)
    monkeypatch.setattr(flow.mcp, "_approval_check", check)
    replies = await asyncio.gather(
        *(flow.chat("Подтверждаю", confirm_action_id=form["id"]) for _ in range(2))
    )
    receipt = (await flow.bank.get(path + "/receipt", headers=flow.browser)).json()["result"]
    assert [reply["data"]["result"] for reply in replies] == [receipt, receipt]
    assert check.await_count == flow.tools.count("create_transfer") == 1
    metadata = (await flow.memory.get_action(form["id"], CUSTOMER))["metadata"]
    assert metadata["status"] == "executed" and metadata["result"] == receipt
    await flow.ledger(1)
