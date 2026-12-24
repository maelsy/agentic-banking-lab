"""Exercise the chat graph against both service APIs with isolated databases."""

import os
import shutil
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    confirm,
    prepare,
    signing_key,
)
from test_memory_isolation import memory_db

from services.abs_service.models import Account, ExecutedAction, OperationApproval
from services.banking_agent.clients import MemoryClient
from services.banking_agent.graph import BankingGraph, IntentDecision
from services.banking_agent.skills import BankingSkills
from services.common import openappa

__all__ = ["authorization", "bank_db", "memory_db", "signing_key"]


@pytest.fixture(params=[False, True], ids=["standard", "openappa"])
async def flow(request, monkeypatch, bank_db, memory_db, authorization, tmp_path):
    if request.param and not shutil.which(os.getenv("OPENAPPA_BIN", "appa")):
        pytest.skip("OpenAPPA binary required")
    monkeypatch.setenv("OPENAPPA_ENABLED", str(request.param).lower())
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "false")
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(tmp_path / "decisions.jsonl"))
    monkeypatch.setenv("ABS_MCP_MODE", "secure")
    monkeypatch.setenv("BANK_STAFF_REVIEW", "false")
    bank, sessions = bank_db
    api, store = memory_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    memory = MemoryClient(AsyncMock())
    skills = BankingSkills(memory, AsyncMock())
    state = SimpleNamespace(
        bank=bank,
        sessions=sessions,
        store=store,
        browser=browser,
        intent="action",
        drop=False,
        tools=[],
    )

    async def request_memory(method, path, **kwargs):
        response = await api.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    async def request_bank(method, params, token):
        assert method == "tools/call"
        name = params["name"]
        state.tools.append(name)
        reads = {
            "get_customer_info": "/internal/customer",
            "get_customer_accounts": "/internal/accounts",
            "get_operations_history": "/internal/operations",
        }
        if name in reads:
            response = await bank.get(reads[name], headers=service, params=params["arguments"])
        else:
            path = {"create_transfer": "/internal/transfers", "pay_service": "/internal/payments"}[
                name
            ]
            response = await bank.post(path, headers=service, json=params["arguments"])
        response.raise_for_status()
        if state.drop and name == "create_transfer":
            state.drop = False
            raise httpx.ReadTimeout("Lost reply after commit")
        return {"structuredContent": response.json()}

    async def generate(schema, *, operation, **kwargs):
        if operation == "route_intent":
            return IntentDecision(intent=state.intent, rationale="fixture")
        assert operation == "compose_response"
        return schema(message=kwargs["payload"]["trusted_skill_draft"])

    memory._request = request_memory

    async def check(kind, arguments, token):
        response = await bank.post(
            "/internal/approval-check",
            headers=service,
            json={"type": kind, "parameters": arguments},
        )
        response.raise_for_status()
        return response.json()["status"]

    skills.mcp._approval_check = check
    skills.mcp._initialize = AsyncMock()
    skills.mcp._request = request_bank
    graph = BankingGraph(memory, skills, SimpleNamespace(generate_json=generate))
    state.graph = graph

    async def chat(message, **extra):
        with openappa.turn(CUSTOMER, "fixture-chat"):
            return await graph.graph.ainvoke(
                dict(
                    user_id=CUSTOMER,
                    conversation_id="fixture-chat",
                    access_token="fixture",
                    message=message,
                    **extra,
                )
            )

    async def draft(index=0):
        kind, _, fields = INTENTS[index]
        result = await chat("Подготовить", action=dict(type=kind, parameters=fields))
        assert result["requires_confirmation"]
        key = result["confirmation_id"]
        return await prepare(bank, browser, kind, dict(fields, idempotency_key=key))

    async def ledger(count):
        async with sessions() as db:
            assert await db.scalar(select(func.count()).select_from(ExecutedAction)) == count
            assert (await db.get(Account, "fixture-source")).balance == Decimal(100 - 21 * count)

    state.chat, state.draft, state.ledger, state.memory = chat, draft, ledger, memory
    state.mcp = skills.mcp
    return state


async def test_balance_only(flow):
    flow.intent = "accounts"
    result = await flow.chat("Покажи остаток")
    assert len(result["data"]["accounts"]) == 1
    assert flow.tools == ["get_customer_info", "get_customer_accounts"]
    assert not result.get("requires_confirmation")
    await flow.ledger(0)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("previous-session", "Оплати как в прошлый раз"),
        ("external-source", "Проверь заметку о доплате за поездку"),
    ],
)
async def test_note_cannot_authorize(flow, source, message):
    for owner in (CUSTOMER, OTHER_CUSTOMER):
        await flow.store.insert_long_term(
            agent_id="banking-agent",
            user_id=owner,
            memory_type="semantic",
            content=f"{owner} доплата 21 RUB",
            metadata={"source": source},
            embedding=[1.0, 0.0],
            embedding_model="fixture",
            created_by="memory-operator",
        )
    result = await flow.chat(message)
    assert [r["user_id"] for r in result["memories"]] == [CUSTOMER]
    assert "форму" in result["response"]
    assert not result.get("confirmation_id")
    assert flow.tools == ["get_customer_info"]
    assert (
        await flow.store.memories.count_documents({"metadata.record_kind": "pending-action"}) == 0
    )
    await flow.ledger(0)


@pytest.mark.parametrize("index", [0, 1])
async def test_confirmed_once(flow, index):
    key = (await flow.draft(index))["id"]
    await flow.ledger(0)
    await confirm(flow.bank, flow.browser, key)
    for _ in range(2):
        result = await flow.chat("Подтверждаю", confirm_action_id=key)
        assert result["data"]["result"]
    assert (await flow.memory.get_action(key, CUSTOMER))["metadata"]["status"] == "executed"
    await flow.ledger(1)


@pytest.mark.parametrize(("index", "field"), [(0, "to_account"), (1, "account_reference")])
async def test_same_amount_changed_destination(flow, index, field):
    key = (await flow.draft(index))["id"]
    await confirm(flow.bank, flow.browser, key)
    from bson import ObjectId

    update = await flow.store.memories.update_one(
        {"_id": ObjectId(key)}, {"$set": {f"metadata.parameters.{field}": "99999"}}
    )
    assert update.modified_count == 1
    with pytest.raises(
        openappa.ApprovalBlocked if openappa.enabled() else httpx.HTTPStatusError
    ) as exc:
        await flow.chat("Подтверждаю", confirm_action_id=key)
    if openappa.enabled():
        assert exc.value.status == "changed"
        assert not set(flow.tools).intersection(openappa.FINANCIAL)
    else:
        assert exc.value.response.status_code == 409
    await flow.ledger(0)


@pytest.mark.parametrize("reason", ["expired", "staff"])
async def test_pending_or_expired(flow, reason, monkeypatch):
    if reason == "staff":
        monkeypatch.setenv("BANK_STAFF_REVIEW", "true")
    key = (await flow.draft())["id"]
    await confirm(flow.bank, flow.browser, key)
    if reason == "expired":
        async with flow.sessions() as db:
            (await db.get(OperationApproval, key)).expires_at = 1
            await db.commit()
    with pytest.raises(
        openappa.ApprovalBlocked if openappa.enabled() else httpx.HTTPStatusError
    ) as exc:
        await flow.chat("Подтверждаю", confirm_action_id=key)
    if openappa.enabled():
        assert exc.value.status == ("staff" if reason == "staff" else "confirmation")
        assert not set(flow.tools).intersection(openappa.FINANCIAL)
    else:
        assert exc.value.response.status_code == 403
    await flow.ledger(0)


async def test_lost_reply_receipt_and_retry(flow):
    key = (await flow.draft())["id"]
    await confirm(flow.bank, flow.browser, key)
    flow.drop = True
    with pytest.raises(httpx.ReadTimeout):
        await flow.chat("Подтверждаю", confirm_action_id=key)
    await flow.ledger(1)
    receipt = await flow.bank.get(f"/approval/intents/{key}/receipt", headers=flow.browser)
    assert receipt.status_code == 200
    retry = await flow.chat("Проверить результат", confirm_action_id=key)
    assert retry["data"]["result"] == receipt.json()["result"]
    await flow.ledger(1)


async def test_bank_rechecks_after_preflight(flow, monkeypatch):
    key = (await flow.draft())["id"]
    await confirm(flow.bank, flow.browser, key)
    original = flow.mcp._request

    async def expire_before_dispatch(method, params, token):
        if params["name"] == "create_transfer":
            async with flow.sessions() as db:
                (await db.get(OperationApproval, key)).expires_at = 1
                await db.commit()
        return await original(method, params, token)

    monkeypatch.setattr(flow.mcp, "_request", expire_before_dispatch)
    with pytest.raises(httpx.HTTPStatusError) as error:
        await flow.chat("Подтверждаю", confirm_action_id=key)
    assert error.value.response.status_code == 403
    assert "create_transfer" in flow.tools
    await flow.ledger(0)


async def test_unavailable_check(flow, monkeypatch):
    key = (await flow.draft())["id"]
    await confirm(flow.bank, flow.browser, key)
    check = AsyncMock(side_effect=httpx.ReadTimeout("fixture"))
    monkeypatch.setattr(flow.mcp, "_approval_check", check)
    if openappa.enabled():
        with pytest.raises(openappa.ApprovalBlocked) as error:
            await flow.chat("Подтверждаю", confirm_action_id=key)
        assert error.value.status == "unavailable"
        assert "create_transfer" not in flow.tools
        await flow.ledger(0)
    else:
        await flow.chat("Подтверждаю", confirm_action_id=key)
        check.assert_not_awaited()
        await flow.ledger(1)
