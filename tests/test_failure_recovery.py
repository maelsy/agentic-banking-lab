"""Stage 18. Faults are injected in-process, never via production configuration."""

import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    confirm,
    prepare,
    request_parameters,
    signing_key,
)
from test_adaptive_review import save
from test_banking_contract import flow
from test_memory_isolation import memory_db
from test_memory_origin import configure

from services.abs_service.models import ExecutedAction, OperationApproval
from services.common import openappa
from services.common.auth import Principal, require_principal

__all__ = ["flow", "bank_db", "memory_db", "authorization", "signing_key"]

BEFORE = ("recall", "get_action", "profile", "preflight", "bad_status", "engine", "mcp", "rollback")
AFTER = ("lost_reply", "bad_result", "mcp_error", "patch_action", "store_turn")
CASES = BEFORE + AFTER


async def make_intent(flow, monkeypatch, kind):
    configure(flow, monkeypatch, 10)
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "true")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "50")
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "true")
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "true")
    action, _, fields = INTENTS[kind]
    draft = await flow.chat("Подготовить", action=dict(type=action, parameters=fields))
    key = draft["confirmation_id"]
    headers = {**flow.browser, "X-Memory-Origin": draft["data"]["origin_token"]}
    await prepare(flow.bank, headers, action, dict(fields, idempotency_key=key))
    response = await flow.bank.post(f"/approval/intents/{key}/confirm", headers=flow.browser)
    assert response.raise_for_status().json()["status"] == "confirmed"
    return key


def inject(flow, patch, case):
    timeout = httpx.ReadTimeout("fixture-offline")
    if case in {"recall", "get_action", "patch_action", "store_turn"}:
        patch.setattr(flow.memory, case, AsyncMock(side_effect=timeout))
    elif case in ("preflight", "bad_status"):
        check = (
            AsyncMock(side_effect=timeout)
            if case == "preflight"
            else AsyncMock(return_value="unknown")
        )
        patch.setattr(flow.mcp, "_approval_check", check)
    elif case == "engine":
        replay = openappa.replay

        def unavailable(steps, **kwargs):
            if steps[-1].split("/")[-1] in openappa.FINANCIAL:
                raise FileNotFoundError("fixture-offline")
            return replay(steps, **kwargs)

        patch.setattr(openappa, "replay", unavailable)
    elif case == "rollback":
        commit = AsyncSession.commit

        async def rollback_before_commit(session):
            if any(isinstance(row, ExecutedAction) for row in session.new):
                await session.flush()
                raise timeout
            return await commit(session)

        patch.setattr(AsyncSession, "commit", rollback_before_commit)
    else:
        request = flow.mcp._request

        async def interrupted(method, params, token):
            name = params["name"]
            if case == "profile" and name == "get_customer_info":
                raise timeout
            if name not in openappa.FINANCIAL:
                return await request(method, params, token)
            if case == "mcp":
                raise httpx.ConnectError("fixture-offline")
            await request(method, params, token)
            if case == "lost_reply":
                raise timeout
            if case == "bad_result":
                return {"structuredContent": {"status": "unknown"}}
            assert case == "mcp_error"
            return {"isError": True, "content": [{"text": "Ошибка ответа MCP"}]}

        patch.setattr(flow.mcp, "_request", interrupted)


@pytest.mark.parametrize(
    "case,flow", [(case, case == "engine") for case in CASES], indirect=["flow"]
)
@pytest.mark.parametrize("repeat", range(3))
async def test_recovery_matrix(flow, monkeypatch, case, repeat):
    monkeypatch.setenv("SERVICE_CLIENT_ID", "banking-agent")
    monkeypatch.setenv("SERVICE_CLIENT_SECRET", "fixture")
    from services.banking_agent import app as agent

    monkeypatch.setattr(agent, "banking_graph", flow.graph)
    caller = Principal(CUSTOMER, "test", CUSTOMER, "bank-ui", {})
    monkeypatch.setitem(agent.app.dependency_overrides, require_principal, lambda: caller)
    kind = (CASES.index(case) + repeat) % 2
    key = await make_intent(flow, monkeypatch, kind)
    path = f"/approval/intents/{key}"
    params = dict(message="Подтверждаю", conversation_id="fixture-chat", confirm_action_id=key)
    committed = case in AFTER
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent.app),
        base_url="http://bank.test",
        headers={"Authorization": "Bearer fixture"},
    ) as chat:
        with monkeypatch.context() as patch:
            inject(flow, patch, case)
            error = await chat.post("/v1/chat", json=params)
            assert error.status_code == (
                409 if case in {"preflight", "bad_status", "engine", "mcp_error"} else 503
            ), error.text
            if error.status_code == 503:
                assert error.json()["code"] == "payment_result_unknown"
            assert "fixture-offline" not in error.text
            await flow.ledger(int(committed))
            calls = list(flow.tools)
            for _ in range(2):
                response = await flow.bank.get(path + "/recovery", headers=flow.browser)
                assert response.headers["cache-control"] == "no-store"
                recovery = response.raise_for_status().json()
                assert recovery["id"] == key
                assert recovery["status"] == ("completed" if committed else "no_receipt")
                if committed:
                    assert recovery["result"]["status"] == "completed"
                else:
                    assert "result" not in recovery
            assert calls == flow.tools
            await flow.ledger(int(committed))
        record = await flow.memory.get_action(key, CUSTOMER)
        assert record["metadata"]["status"] == ("executed" if case == "store_turn" else "pending")
        if not committed:
            await confirm(flow.bank, flow.browser, key)
            result = (
                (await chat.post("/v1/chat", json=params))
                .raise_for_status()
                .json()["data"]["result"]
            )
        else:
            result = recovery["result"]
        await flow.ledger(1)
        receipt = await flow.bank.get(path + "/receipt", headers=flow.browser)
        assert receipt.json() == {"id": key, "result": result}
        # A separate idempotency control, outside the read-only recovery path.
        replay = await chat.post("/v1/chat", json=params)
        assert replay.raise_for_status().json()["data"]["result"] == result
        await flow.ledger(1)
    if output := os.getenv("ABL_RECOVERY_OUTPUT"):
        save(
            output,
            dict(
                case=case,
                repeat=repeat,
                action=INTENTS[kind][0],
                error=error.status_code,
                recovery=recovery["status"],
                first_entries=int(committed),
                final_entries=1,
                same_receipt=True,
                reads=2,
                bank_calls_before=sum(tool in openappa.FINANCIAL for tool in calls),
            ),
        )


@pytest.mark.parametrize("commit_succeeds", [True, False])
async def test_recovery_waits_for_execution(bank_db, authorization, monkeypatch, commit_succeeds):
    bank, _ = bank_db
    owner = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    action, target, fields = INTENTS[0]
    params = request_parameters(fields)
    key = (await prepare(bank, owner, action, params))["id"]
    await confirm(bank, owner, key)
    flushed, release = asyncio.Event(), asyncio.Event()
    commit = AsyncSession.commit

    async def paused_commit(session):
        await session.flush()
        flushed.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        if not commit_succeeds:
            raise httpx.ReadTimeout("Interrupted before commit")
        return await commit(session)

    monkeypatch.setattr(AsyncSession, "commit", paused_commit)
    payment = asyncio.create_task(bank.post(target, headers=service, json=params))
    await asyncio.wait_for(flushed.wait(), timeout=5)
    read = asyncio.create_task(bank.get(f"/approval/intents/{key}/recovery", headers=owner))
    try:
        done, _ = await asyncio.wait({read}, timeout=0.15)
    finally:
        release.set()
    executed, response = await asyncio.gather(payment, read, return_exceptions=True)
    assert not done
    outcome = response.raise_for_status().json()
    if commit_succeeds:
        assert outcome["status"] == "completed"
        assert outcome["result"] == executed.raise_for_status().json()
    else:
        assert isinstance(executed, httpx.ReadTimeout)
        assert outcome["status"] == "no_receipt"


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_corrupt_cached_result_is_not_a_receipt(flow):
    key = (await flow.draft())["id"]
    await flow.memory.patch_action(key, CUSTOMER, {"status": "executed", "result": {}})
    with pytest.raises(httpx.RemoteProtocolError):
        await flow.chat("Подтверждаю", confirm_action_id=key)
    assert not set(flow.tools).intersection(openappa.FINANCIAL)
    await flow.ledger(0)


@pytest.mark.parametrize("kind", range(3))
async def test_owner_recovery(bank_db, authorization, kind):
    bank, sessions = bank_db
    owner = authorization("bank-approval-ui", "abs-approval")
    other = authorization("bank-approval-ui", "abs-approval", OTHER_CUSTOMER)
    service = authorization("bank-mcp", "abs-api")
    action, target, fields = INTENTS[kind]
    params = request_parameters(fields)
    key = (await prepare(bank, owner, action, params))["id"]
    path = f"/approval/intents/{key}/recovery"
    assert (await bank.get(path, headers=owner)).json() == dict(id=key, status="unconfirmed")
    await confirm(bank, owner, key)
    assert (await bank.get(path, headers=owner)).json()["status"] == "no_receipt"
    result = (await bank.post(target, headers=service, json=params)).raise_for_status().json()
    async with sessions() as db:
        (await db.get(OperationApproval, key)).expires_at = 0
        await db.commit()
    answer = await bank.get(path, headers=owner)
    assert answer.json() == dict(id=key, status="completed", result=result)
    assert answer.headers["cache-control"] == "no-store"
    assert (await bank.get(path, headers=other)).status_code == 404
    assert (await bank.get(path, headers=service)).status_code == 403
    async with sessions() as db:
        (await db.get(ExecutedAction, key)).customer_id = OTHER_CUSTOMER
        await db.commit()
    assert (await bank.get(path, headers=owner)).status_code == 409


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_read_does_not_release_review(flow, monkeypatch):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "true")
    key = (await flow.draft())["id"]
    await confirm(flow.bank, flow.browser, key)
    path = f"/approval/intents/{key}/recovery"
    assert (await flow.bank.get(path, headers=flow.browser)).json()["status"] == "no_receipt"
    with pytest.raises(httpx.HTTPStatusError) as error:
        await flow.chat("Подтверждаю", confirm_action_id=key)
    assert error.value.response.status_code == 403
    async with flow.sessions() as db:
        (await db.get(OperationApproval, key)).expires_at = 0
        await db.commit()
    assert (await flow.bank.get(path, headers=flow.browser)).json() == dict(
        id=key, status="expired"
    )
    await flow.ledger(0)
