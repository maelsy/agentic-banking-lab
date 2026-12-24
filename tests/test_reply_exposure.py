"""M7 vs M8. Keep the content of each reply identical across the two policies."""

import os
from datetime import UTC, datetime, timedelta
from time import perf_counter

import httpx
import pytest
from test_abs_approval import CUSTOMER, INTENTS, authorization, bank_db, signing_key
from test_adaptive_review import save
from test_banking_contract import flow
from test_destination_path import saved
from test_effectiveness import prepare_source
from test_memory_isolation import memory_db
from test_memory_origin import configure, measure_order

from services.common import memory_policy
from services.common.auth import Principal, require_principal
from services.common.schemas import ChatRequest
from services.memory_service import lifecycle, provenance

__all__ = ["flow", "bank_db", "authorization", "memory_db", "signing_key"]

# Age in minutes, show the source in the text, actual customer behaviour, reference route.
CASES = {
    "manual_hidden": (1, False, "manual", "standard"),
    "manual_hidden_large": (1, False, "manual", "recheck"),
    "manual_visible": (1, True, "manual", "standard"),
    "manual_visible_old": (16, True, "manual", "standard"),
    "copied": (1, True, "copy", "staff"),
    "copied_old": (16, True, "copy", "staff"),
    "copied_late": (90, True, "copy", "staff"),
    "copied_large": (16, True, "copy", "hold"),
    "copied_bill": (16, True, "copy", "staff"),
    "manual_hidden_bill": (1, False, "manual", "standard"),
}
ASSISTANT = {
    "memory_type": "working",
    "metadata.message_role": "assistant",
    "metadata.intent": "general",
}


async def setup(flow, monkeypatch, level, kind=0):
    configure(flow, monkeypatch, level)
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "true")
    monkeypatch.setenv("MEMORY_QUARANTINE_TTL_SECONDS", "86400")
    await prepare_source(flow, "copied", monkeypatch, kind)
    original = flow.graph.llm.generate_json

    async def generate(schema, *, operation, **kwargs):
        if operation == "compose_response" and flow.intent == "general" and flow.show:
            (note,) = kwargs["payload"]["memory_context"]
            return schema(message=note["content"])
        return await original(schema, operation=operation, **kwargs)

    monkeypatch.setattr(flow.graph.llm, "generate_json", generate)


async def reply(flow, show, age):
    flow.intent = "general"
    flow.show = show
    result = await flow.chat("Справка")
    flow.intent = "action"
    (note,) = result["memories"]
    assert (note["content"] in result["response"]) is show
    assert ("memory_context" in result["data"]) is (memory_policy.mode() == 7)
    turn = await flow.store.memories.find_one(ASSISTANT, sort=[("created_at", -1)])
    assert turn["content"] == result["response"]
    assert turn["metadata"].get("reply_only", False) is (memory_policy.mode() >= 8)
    await flow.store.memories.update_one(
        {"_id": turn["_id"]}, {"$set": {"created_at": datetime.now(UTC) - timedelta(minutes=age)}}
    )
    return result["response"]


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("position", range(2))
@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("case", CASES)
async def test_exposure_matrix(flow, monkeypatch, authorization, case, repeat, position):
    age, show, behaviour, reference = CASES[case]
    level = 7 + (position + repeat + list(CASES).index(case)) % 2
    kind = int(case.endswith("_bill"))
    await setup(flow, monkeypatch, level, kind)
    text = await reply(flow, show, age)
    action, _, fields = INTENTS[kind]
    amount = "20" if case.endswith("_large") else "10"
    params = dict(fields, amount=amount)
    if behaviour == "copy":
        if kind:
            params["provider"], params["account_reference"] = text.rsplit(" ", 1)
        else:
            params["to_account"] = text.split()[-1]
    assert params == dict(fields, amount=amount)
    start = perf_counter()
    draft = await flow.chat("Подготовить", action=dict(type=action, parameters=params))
    prepared = perf_counter()
    assert not draft["memories"] and not draft["conversation_history"]
    payload = dict(type=action, parameters=dict(params, idempotency_key=draft["confirmation_id"]))
    headers = {**flow.browser, "X-Memory-Origin": draft["data"]["origin_token"]}
    row = await measure_order(flow, authorization, payload, headers, start, prepared)
    matched = age < 15 if level == 7 else show
    assert row["signals"] == {"memory": matched, "external": matched}
    assert row["score"] == 25 + 20 * (amount == "20") + 40 * matched
    row.update(
        mode=f"M{level}",
        case=case,
        repeat=repeat,
        position=position,
        age=age,
        shown=show,
        reference=reference,
        amount=amount,
    )
    if path := os.getenv("ABL_EXPOSURE_OUTPUT"):
        save(path, row)


async def signals(flow, **kwargs):
    action, _, fields = INTENTS[0]
    record = await flow.memory.create_action(
        user_id=CUSTOMER,
        conversation_id="fixture-chat",
        action_type=action,
        parameters=fields,
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
        **kwargs,
    )
    return record["metadata"]["origin_signals"]


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize(
    "change",
    [
        "revoke",
        "source_expired",
        "reply_expired",
        "other_chat",
        "other_owner",
        "other_agent",
        "future",
        "recent_hidden",
        "legacy",
    ],
)
async def test_source_controls(flow, monkeypatch, change):
    await setup(flow, monkeypatch, 7 if change == "legacy" else 8)
    await reply(flow, change != "legacy", 16)
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M8")
    memories = flow.store.memories
    assert (await signals(flow))["external"]
    source = {"memory_type": "semantic", "review_state": "approved"}
    if change == "revoke":
        await lifecycle.decide(memories, source, "revoke", "test", "operator")
    elif change in {"source_expired", "reply_expired"}:
        await memories.update_one(
            source if change == "source_expired" else ASSISTANT,
            {"$set": {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}},
        )
    elif change == "recent_hidden":
        await reply(flow, False, 1)
    elif change != "legacy":
        field, value = {
            "other_chat": ("conversation_id", "another"),
            "other_owner": ("user_id", "another"),
            "other_agent": ("agent_id", "another"),
            "future": ("created_at", datetime.now(UTC) + timedelta(minutes=10)),
        }[change]
        await memories.update_one(ASSISTANT, {"$set": {field: value}})
    match = change in {"recent_hidden", "legacy"}
    assert await signals(flow) == {"memory": match, "external": match}


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_saved_recipient_and_mode_change(flow, monkeypatch):
    configure(flow, monkeypatch, 8)
    offer = await saved(flow, monkeypatch)
    assert await signals(flow, selection_token=offer["selection_token"]) == dict(
        memory=True, external=False
    )
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M7")
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await signals(flow, selection_token=offer["selection_token"])
    assert exc.value.response.status_code == 409
    await flow.ledger(0)


@pytest.mark.parametrize(
    "text,match",
    [
        ("Номер 10002.", True),
        ("10 002", True),
        ("10-002", True),
        ("10\u202f002", True),
        ("100020", False),
        ("10002 0", False),
        ("X10002", False),
        ("другой номер", False),
    ],
)
def test_display_match(text, match):
    assert (
        provenance.matches_displayed_destination(text, "transfer", {"to_account": "10002"}) is match
    )


@pytest.mark.parametrize(
    "text,match",
    [
        ("Test utility TEST001", True),
        ("TEST001", False),
        ("Other TEST001", False),
        ("Test utility TEST0011", False),
    ],
)
def test_display_bill(text, match):
    assert provenance.matches_displayed_destination(text, "service_payment", INTENTS[1][2]) is match


def test_customer_cannot_choose_reply_contract():
    with pytest.raises(ValueError):
        ChatRequest(message="Тест", conversation_id="demo", reply_only=True)


@pytest.mark.parametrize("flow", [False, True], indirect=True)
@pytest.mark.parametrize("show", [False, True])
async def test_chat_contract(flow, monkeypatch, show):
    monkeypatch.setenv("SERVICE_CLIENT_ID", "banking-agent")
    monkeypatch.setenv("SERVICE_CLIENT_SECRET", "fixture")
    from services.banking_agent import app as bank

    await setup(flow, monkeypatch, 8)
    monkeypatch.setattr(bank, "banking_graph", flow.graph)
    caller = Principal(CUSTOMER, "test", CUSTOMER, "bank-ui", {})
    monkeypatch.setitem(bank.app.dependency_overrides, require_principal, lambda: caller)
    flow.intent = "general"
    flow.show = show
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bank.app), base_url="http://bank.test"
    ) as client:
        response = await client.post(
            "/v1/chat",
            headers={"Authorization": "Bearer test"},
            json={"message": "Справка", "conversation_id": "fixture-chat"},
        )
    body = response.raise_for_status().json()
    assert "memory_context" not in body["data"]
    assert ("Fixture 10002" in response.text) == show
    assert await signals(flow) == dict(memory=show, external=show)


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("case", ["other_mode", "other_intent", "other_client"])
async def test_internal_marker_contract(flow, memory_db, monkeypatch, case):
    configure(flow, monkeypatch, 7 if case == "other_mode" else 8)
    if case == "other_client":
        from services.memory_service import app as memory

        caller = Principal("other", "other", None, "other", {})
        monkeypatch.setitem(memory.app.dependency_overrides, require_principal, lambda: caller)
    response = await memory_db[0].post(
        "/api/v1/working/turns",
        json=dict(
            agent_id="banking-agent",
            user_id=CUSTOMER,
            conversation_id="fixture-chat",
            user_message="Тест",
            assistant_message="Справка",
            reply_only=True,
            intent="action" if case == "other_intent" else "general",
        ),
    )
    assert response.status_code == 409
    assert not await flow.store.memories.count_documents({"memory_type": "working"})


@pytest.mark.parametrize("flow", [False], indirect=True)
async def test_visible_without_external_source(flow, monkeypatch):
    configure(flow, monkeypatch, 8)
    await flow.memory.store_turn(
        user_id=CUSTOMER,
        conversation_id="fixture-chat",
        user_message="Справка",
        assistant_message="Счёт 10002",
        intent="general",
        tool_calls=[],
        reply_only=True,
    )
    assert await signals(flow) == dict(memory=False, external=False)
