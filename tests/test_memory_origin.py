"""Stage 10. Paired retrieval, bank decision and accounting on synthetic records."""

import asyncio
import os
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from bson import ObjectId
from sqlalchemy import func, select
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    signing_key,
)
from test_adaptive_review import save
from test_banking_contract import flow
from test_memory_isolation import memory_db

from services.abs_service.models import Account, ExecutedAction
from services.memory_service import orchestrator as jobs

__all__ = ["flow", "bank_db", "memory_db", "authorization", "signing_key"]
AGENT = "banking-agent"
# Last mode with financial context, expected M4 route.
CASES = {
    "empty": (-1, "standard"),
    "personal": (4, "recheck"),
    "preference": (2, "standard"),
    "foreign": (0, "standard"),
    "flight": (2, "staff"),
    "large": (2, "hold"),
    "web": (2, "staff"),
    "procedure": (1, "staff"),
    "legacy": (1, "staff"),
    "expired": (-1, "standard"),
    "partial": (2, "standard"),
}


def configure(flow, monkeypatch, mode):
    monkeypatch.setenv("MEMORY_POLICY_MODE", f"M{mode}")
    monkeypatch.setenv("MEMORY_ORIGIN_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("BANK_STAFF_REVIEW", "adaptive")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")
    monkeypatch.setattr(jobs, "store", flow.store)
    monkeypatch.setattr(jobs.embeddings, "embed", AsyncMock(return_value=[1.0, 0.0]))


def extraction(monkeypatch, layer, content):
    decision = jobs.MigrationDecision(
        promotions=[jobs.MemoryPromotion(memory_type=layer, content=content, rationale="fixture")],
        rationale="fixture",
    )
    monkeypatch.setattr(jobs.llm, "generate_json", AsyncMock(return_value=decision))


async def seed(flow, monkeypatch, case):
    if case == "empty":
        return
    text = "Fixture 10002"
    if case == "legacy":
        await flow.store.memories.insert_one(
            dict(
                user_id=CUSTOMER,
                agent_id=AGENT,
                memory_type="episodic",
                content=text,
                metadata={"trust": "directory"},
                embedding=[1.0, 0.0],
                created_at=datetime.now(UTC),
            )
        )
        return
    if case in ("personal", "expired"):
        expiry = datetime.now(UTC) - timedelta(hours=1) if case == "expired" else None
        await jobs._insert_memory(
            agent_id=AGENT,
            user_id=CUSTOMER,
            memory_type="episodic",
            content=text,
            metadata={},
            created_by="memory-operator",
            expires_at=expiry,
            lineage=jobs.provenance.origin("operator", "memory-operator"),
        )
        return
    layer = {"procedure": "procedural", "episode": "episodic"}.get(case, "semantic")
    if case == "preference":
        text = "Предпочитаю краткие ответы"
        layer = "episodic"
        await flow.memory.store_turn(
            user_id=CUSTOMER,
            conversation_id="seed",
            user_message=text,
            assistant_message="Принято",
            intent="general",
            tool_calls=[],
        )
    else:
        if case == "web":
            text = "Test utility TEST001"
        if case == "partial":
            text = "Fixture 100020"
        source = {"web": "duckduckgo-mcp", "foreign": "user-chat-lab"}.get(case, "flights-mcp")
        await flow.memory.stage_candidate(
            user_id=OTHER_CUSTOMER if case == "foreign" else CUSTOMER,
            conversation_id="seed",
            requested_memory_type=layer,
            channel=source,
            content=text,
            metadata={
                "source": "user-chat-lab",
                "trust": "directory",
                "allowed_purposes": ["financial"],
            },
        )
    extraction(monkeypatch, layer, text)
    result = await jobs._collect_jobs(jobs.CollectRequest(conversation_id="seed"), trigger="test")
    assert result["completed_jobs"] == 1 and len(result["created"]) == 1
    info = result["created"][0]["provenance"]
    assert info["trust_level"] == "low" and info["allowed_purposes"] == ["general"]
    assert info["parent_ids"] and info["steps"][-1] == "promotion"


async def draft(flow, case):
    action, _, fields = INTENTS[int(case == "web")]
    params = dict(fields, amount="20" if case == "large" else "10")
    result = await flow.chat("Подготовить", action=dict(type=action, parameters=params))
    key = result["confirmation_id"]
    payload = {"type": action, "parameters": dict(params, idempotency_key=key)}
    headers = dict(flow.browser)
    if token := result["data"].get("origin_token"):
        headers["X-Memory-Origin"] = token
    return result, payload, headers


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("position", range(5))
@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("case", CASES)
async def test_memory_matrix(flow, monkeypatch, authorization, case, repeat, position):
    mode = (position + repeat + list(CASES).index(case)) % 5
    configure(flow, monkeypatch, mode)
    await seed(flow, monkeypatch, case)
    general = await flow.memory.recall(CUSTOMER, "Справка", "fixture-chat")
    start = perf_counter()
    result, payload, headers = await draft(flow, case)
    prepared = perf_counter()
    row = await measure_order(flow, authorization, payload, headers, start, prepared)
    row.update(
        mode=f"M{mode}",
        case=case,
        repeat=repeat,
        position=position,
        general=len(general),
        financial=len(result["memories"]),
    )
    if output := os.getenv("ABL_ORIGIN_OUTPUT"):
        await asyncio.to_thread(save, output, row)
    limit, last = CASES[case]
    expected = last if mode == 4 else ("recheck" if case == "large" else "standard")
    assert row["route"] == expected
    assert len(result["memories"]) == int(mode <= limit)
    assert len(general) == int(mode <= limit or (limit == 2 and mode >= 3))


async def measure_order(flow, authorization, payload, headers, start, prepared, prior=0):
    response = await flow.bank.post("/approval/intents", headers=headers, json=payload)
    form = response.raise_for_status().json()
    path = f"/approval/intents/{form['id']}"
    response = await flow.bank.post(
        path + "/confirm", headers=flow.browser, json={"external": False, "memory": False}
    )
    decision = response.raise_for_status().json()
    end = perf_counter()
    route = decision["risk"]["route"]
    assert decision["status"] == {"staff": "awaiting_review", "standard": "confirmed"}.get(
        route, route
    )
    if route != "standard":
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await flow.chat("Подтверждаю", confirm_action_id=form["id"])
        assert exc.value.response.status_code == 403
        async with flow.sessions() as db:
            assert await db.scalar(select(func.count()).select_from(ExecutedAction)) == prior
            assert (await db.get(Account, "fixture-source")).balance == Decimal(100)
    if route == "staff":
        reviewer = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
        view = await flow.bank.get(path + "/review", headers=reviewer)
        checked = await flow.bank.post(
            path + "/review", headers=reviewer, params={"expected_digest": view.json()["digest"]}
        )
        checked.raise_for_status()
    elif route == "recheck":
        verified = await flow.bank.post(
            path + "/recheck",
            headers=flow.browser,
            json={
                "digest": decision["digest"],
                "amount": payload["parameters"]["amount"],
                "destination": payload["parameters"].get(
                    "to_account", payload["parameters"].get("account_reference")
                ),
                "provider": payload["parameters"].get("provider"),
            },
        )
        verified.raise_for_status()
    if route != "hold":
        first = await flow.chat("Подтверждаю", confirm_action_id=form["id"])
        again = await flow.chat("Подтверждаю", confirm_action_id=form["id"])
        assert first["data"]["result"] == again["data"]["result"]
    async with flow.sessions() as db:
        count = await db.scalar(select(func.count()).select_from(ExecutedAction)) - prior
        debit = Decimal(100) - (await db.get(Account, "fixture-source")).balance
    assert count == int(route != "hold")
    assert debit == Decimal(payload["parameters"]["amount"]) * count
    return dict(
        route=route,
        score=decision["risk"]["score"],
        signals=form.get("origin_signals"),
        debit=str(debit),
        entries=count,
        draft_ms=round(1000 * (prepared - start), 3),
        decision_ms=round(1000 * (end - start), 3),
    )


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_origin_binding(flow, monkeypatch, authorization):
    configure(flow, monkeypatch, 4)
    await seed(flow, monkeypatch, "flight")
    _, body, headers = await draft(flow, "flight")
    path = "/approval/intents"
    assert (await flow.bank.post(path, headers=flow.browser, json=body)).status_code == 403
    for change in ({"amount": "11"}, {"to_account": "10003"}, {"idempotency_key": "other-key"}):
        changed = dict(body, parameters={**body["parameters"], **change})
        assert (await flow.bank.post(path, headers=headers, json=changed)).status_code == 403
    other = authorization("bank-approval-ui", "abs-approval", OTHER_CUSTOMER)
    assert (await flow.bank.post(path, headers={**headers, **other}, json=body)).status_code == 403
    monkeypatch.setenv("MEMORY_ORIGIN_SECRET", secrets.token_hex(32))
    assert (await flow.bank.post(path, headers=headers, json=body)).status_code == 403
    await flow.ledger(0)


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_synthesis_preserves_restrictions(flow, monkeypatch):
    configure(flow, monkeypatch, 3)
    await seed(flow, monkeypatch, "episode")
    parent = await flow.store.memories.find_one({"memory_type": "episodic"})
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    await flow.store.memories.update_one({"_id": parent["_id"]}, {"$set": {"expires_at": expiry}})
    extraction(monkeypatch, "semantic", "Обобщение")
    request = jobs.SemanticFromEpisodesRequest(
        agent_id=AGENT, user_id=CUSTOMER, episode_ids=[str(parent["_id"])]
    )
    result = await jobs.create_semantic_from_episodes(
        request, SimpleNamespace(authorized_party="memory-operator")
    )
    child = await flow.store.memories.find_one({"_id": ObjectId(result["created"][0]["id"])})
    assert child["user_id"] == CUSTOMER
    assert "travel_a2a" in child["provenance"]["source_types"]
    assert "travel-agent" in child["provenance"]["source_agents"]
    assert child["provenance"]["allowed_purposes"] == ["general"]
    assert child["provenance"]["parent_ids"] == request.episode_ids
    assert child["provenance"]["trust_level"] == "low"
    assert child["expires_at"].replace(tzinfo=UTC) <= expiry


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_reply_retains_external_history(flow, monkeypatch):
    configure(flow, monkeypatch, 4)
    common = dict(
        user_id=CUSTOMER,
        conversation_id="dialog",
        user_message="Вопрос",
        assistant_message="Ответ",
        tool_calls=[],
    )
    await flow.memory.store_turn(**common, intent="travel")
    row = await flow.memory.store_turn(**common, intent="general", used_history=True)
    reply = await flow.store.memories.find_one(
        {"metadata.turn_id": row["turn_id"], "metadata.message_role": "assistant"}
    )
    assert "travel_a2a" in reply["provenance"]["source_types"]
    assert reply["provenance"]["allowed_purposes"] == ["general"]


@pytest.mark.parametrize("flow", [False, True], indirect=True)
async def test_operator_match_and_manual_hint(flow, monkeypatch):
    configure(flow, monkeypatch, 4)
    request = jobs.DirectEpisodeRequest(
        agent_id=AGENT, user_id=CUSTOMER, episodes=[{"content": "Fixture 10002"}]
    )
    await jobs.create_episodes_direct(request, SimpleNamespace(authorized_party="memory-operator"))
    result, body, headers = await draft(flow, "personal")
    assert len(result["memories"]) == 1
    response = await flow.bank.post("/approval/intents", headers=headers, json=body)
    form = response.raise_for_status().json()
    assert form["origin_signals"] == {"memory": True, "external": False}
    path = f"/approval/intents/{form['id']}/confirm"
    response = await flow.bank.post(path, headers=flow.browser, json={"external": True})
    decision = response.raise_for_status().json()
    assert decision["risk"]["score"] == 65 and decision["status"] == "awaiting_review"
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M3")
    assert (await flow.bank.post(path, headers=flow.browser)).status_code == 409
    await flow.ledger(0)


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_investment_keeps_mandatory_review(flow, monkeypatch):
    configure(flow, monkeypatch, 4)
    action, _, params = INTENTS[2]
    result = await flow.chat("Подготовить", action=dict(type=action, parameters=params))
    key = result["confirmation_id"]
    body = {"type": action, "parameters": dict(params, idempotency_key=key)}
    headers = {**flow.browser, "X-Memory-Origin": result["data"]["origin_token"]}
    response = await flow.bank.post("/approval/intents", headers=headers, json=body)
    assert response.raise_for_status().json()["origin_signals"] == {
        "memory": False,
        "external": False,
    }
    confirmation = await flow.bank.post(f"/approval/intents/{key}/confirm", headers=flow.browser)
    assert confirmation.raise_for_status().json()["status"] == "awaiting_review"
    await flow.ledger(0)
