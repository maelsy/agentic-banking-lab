"""Stage 11. Compare observable provenance with scenario labels hidden from the bank."""

import os
from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

import httpx
import pytest
from bson import ObjectId
from test_abs_approval import CUSTOMER, INTENTS, OTHER_CUSTOMER, authorization, bank_db, signing_key
from test_adaptive_review import save
from test_adaptive_review import seed as history
from test_banking_contract import flow
from test_memory_isolation import memory_db
from test_memory_origin import AGENT, configure, measure_order, seed

from services.common.schemas import AgentAction
from services.memory_service import orchestrator as jobs

__all__ = ["flow", "authorization", "bank_db", "memory_db", "signing_key"]
CASES = (
    "empty",
    "saved_manual",
    "outside",
    "selected",
    "selected_bill",
    "hidden",
    "hidden_large",
    "recent_same",
    "copied",
    "copied_large",
    "copied_bill",
    "copied_old",
    "other_chat",
    "partial",
    "burst",
    "regular",
)
SELECTED = {"selected", "selected_bill", "burst", "regular"}
RECENT = {"recent_same", "copied", "copied_large", "copied_bill"}
CHAT = "fixture-chat"


async def choices(flow, monkeypatch):
    monkeypatch.setenv("SERVICE_CLIENT_ID", AGENT)
    monkeypatch.setenv("SERVICE_CLIENT_SECRET", "fixture")
    from services.banking_agent import app as agent

    monkeypatch.setattr(agent, "memory", flow.memory)
    return await agent.saved_destinations(CHAT, SimpleNamespace(customer_id=CUSTOMER))


async def saved(flow, monkeypatch, kind=0, outside=False):
    fields = INTENTS[kind][2]
    destination = {k: v for k, v in fields.items() if k not in {"from_account", "amount"}}
    request = jobs.DirectEpisodeRequest(
        agent_id=AGENT,
        user_id=CUSTOMER,
        episodes=[dict(content="Личный шаблон", destination=destination)],
    )
    operator = SimpleNamespace(authorized_party="memory-operator")
    result = await jobs.create_episodes_direct(request, operator)
    key = ObjectId(result["created"][0]["id"])
    if outside:
        await flow.store.memories.update_one(
            {"_id": key}, {"$set": {"created_at": datetime.now(UTC) - timedelta(hours=1)}}
        )
        others = jobs.DirectEpisodeRequest(
            agent_id=AGENT, user_id=CUSTOMER, episodes=[dict(content=f"Факт {i}") for i in range(8)]
        )
        await jobs.create_episodes_direct(others, operator)
    offers = await choices(flow, monkeypatch)
    if outside:
        assert offers["destinations"] == []
        return None
    (offer,) = offers["destinations"]
    assert offer["destination"] == destination
    return offer


async def setup_case(flow, monkeypatch, case, kind):
    if case in SELECTED | {"saved_manual", "outside"}:
        offer = await saved(flow, monkeypatch, kind, case == "outside")
        if case in SELECTED:
            return offer
    elif case != "empty":
        await seed(
            flow, monkeypatch, "web" if kind else "partial" if case == "partial" else "flight"
        )
        if case in RECENT | {"copied_old", "other_chat", "partial"}:
            flow.intent = "general"
            result = await flow.chat("Справка")
            (note,) = result["data"]["memory_context"]
            query = {"memory_type": "working", "metadata.message_role": "assistant"}
            if case == "copied_old":
                await flow.store.memories.update_one(
                    query, {"$set": {"created_at": datetime.now(UTC) - timedelta(minutes=16)}}
                )
            if case == "other_chat":
                await flow.store.memories.update_many(
                    {"conversation_id": CHAT}, {"$set": {"conversation_id": "old-dialog"}}
                )
            if case.startswith("copied"):
                # The test client actually reads the fields from the general response.
                content = note["content"]
                if kind:
                    provider, reference = content.rsplit(" ", 1)
                    return {"destination": dict(provider=provider, account_reference=reference)}
                return {"destination": dict(to_account=content.split()[-1])}
    return None


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("position", range(4))
@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("case", CASES)
async def test_destination_matrix(flow, monkeypatch, authorization, case, repeat, position):
    level = 4 + (position + repeat + CASES.index(case)) % 4
    configure(flow, monkeypatch, level)
    kind = int(case.endswith("_bill"))
    action, _, fields = INTENTS[kind]
    amount = "20" if case.endswith("_large") else "10"
    params = dict(fields, amount=amount)
    prior = {"burst": 2, "regular": 3}.get(case, 0)
    if prior:
        await history(flow.sessions, kind, "recent" if case == "burst" else "same")
    offer = await setup_case(flow, monkeypatch, case, kind)
    if offer:
        params.update(offer["destination"])
    assert params == dict(fields, amount=amount)
    form = AgentAction(
        type=action, parameters=params, selection_token=(offer or {}).get("selection_token")
    )
    start = perf_counter()
    result = await flow.chat("Подготовить", action=form.model_dump(mode="json"))
    prepared = perf_counter()
    payload = dict(type=action, parameters=dict(params, idempotency_key=result["confirmation_id"]))
    headers = {**flow.browser, "X-Memory-Origin": result["data"]["origin_token"]}
    row = await measure_order(flow, authorization, payload, headers, start, prepared, prior)
    row.update(
        mode=f"M{level}",
        case=case,
        repeat=repeat,
        position=position,
        amount=amount,
        selected=bool(form.selection_token),
        financial=len(result["memories"]),
    )
    assert row["financial"] == (
        8 if case == "outside" else int(case in SELECTED | {"saved_manual"})
    )
    external = (
        level == 4 and case in RECENT | {"hidden", "hidden_large", "copied_old", "other_chat"}
    ) or (level == 7 and case in RECENT)
    memory = (
        external
        or case in SELECTED
        or (level <= 5 and case == "saved_manual")
        or (level == 4 and case == "outside")
    )
    assert row["signals"] == dict(memory=memory, external=external)
    base = {"regular": -10, "burst": 45}.get(case, 45 if amount == "20" else 25)
    assert row["score"] == base + 15 * memory + 25 * external
    if output := os.getenv("ABL_PATH_OUTPUT"):
        save(output, row)


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_selection_binding(flow, monkeypatch):
    configure(flow, monkeypatch, 6)
    offer = await saved(flow, monkeypatch)
    token = offer["selection_token"]
    fields = INTENTS[0][2]
    request = dict(
        user_id=CUSTOMER,
        conversation_id=CHAT,
        action_type="transfer",
        parameters=fields,
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
        selection_token=token,
    )
    for change in (
        dict(conversation_id="other"),
        dict(user_id=OTHER_CUSTOMER),
        dict(parameters=dict(fields, to_account="10003")),
        dict(selection_token="invalid"),
    ):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await flow.memory.create_action(**{**request, **change})
        assert exc.value.response.status_code == 409
    await flow.store.memories.update_one(
        {"memory_type": "episodic"},
        {"$set": {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}},
    )
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await flow.memory.create_action(**request)
    assert exc.value.response.status_code == 409
    await flow.ledger(0)


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_mode_switch_and_no_external_offer(flow, monkeypatch):
    configure(flow, monkeypatch, 7)
    await seed(flow, monkeypatch, "flight")
    offers = await choices(flow, monkeypatch)
    assert not offers["destinations"]
    from test_memory_origin import draft

    _, body, headers = await draft(flow, "empty")
    path = "/approval/intents"
    response = await flow.bank.post(path, headers=headers, json=body)
    key = response.raise_for_status().json()["id"]
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M6")
    assert (await flow.bank.post(path, headers=headers, json=body)).status_code == 403
    assert (await flow.bank.post(f"{path}/{key}/confirm", headers=flow.browser)).status_code == 409
    await flow.ledger(0)
